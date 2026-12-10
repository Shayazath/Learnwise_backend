import asyncio
import json
import logging
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import auth_routes, main
from app.config import OTP_MAX_ATTEMPTS
from app.db import Base, EmailVerification, User, get_async_db
from app.services.otp import otp_service
from app.services.workato import workato_service


TEST_DATABASE_URL = os.getenv("LEARNYAH_TEST_DATABASE_URL")
WEBHOOK = "https://workato.example/webhooks/test"
STUDENT = {
    "full_name": "A & <B>",
    "email": "student@example.com",
    "password": "example-password-123",
}
OTP = {"email": STUDENT["email"], "otp": "012345"}
EVENT = {
    "student_id": str(uuid4()),
    "full_name": STUDENT["full_name"],
    "email": STUDENT["email"],
    "registered_at": "2026-01-01T00:00:00+00:00",
}


class AsyncTestCase(unittest.IsolatedAsyncioTestCase):
    loop_factory = asyncio.SelectorEventLoop


class WorkatoTests(AsyncTestCase):
    async def test_webhook_acknowledgment_and_stable_deduplication(self):
        requests = []

        def receive(request):
            requests.append(request)
            return httpx.Response(200, json={"status": "ok"})

        with self.assertLogs("app.services.workato.workato_service", "INFO") as logs:
            async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
                with patch.multiple(
                    workato_service, WORKATO_ENABLED=True,
                    WORKATO_STUDENT_REGISTRATION_WEBHOOK_URL=WEBHOOK,
                ):
                    for _ in range(2):
                        self.assertTrue(await workato_service.trigger_student_registration(client, **EVENT))

        event_id = f"student_registered_{EVENT['student_id']}"
        for request in requests:
            self.assertEqual(request.headers["X-Workato-Dedup"], event_id)
            self.assertEqual(json.loads(request.content), {
                "event_id": event_id,
                "event_type": "student.registered",
                "student_id": EVENT["student_id"],
                "name": "A &amp; &lt;B&gt;",
                "email": STUDENT["email"],
                "registered_at": EVENT["registered_at"],
                "source": "learnyah",
            })
        self.assertNotIn(WEBHOOK, "\n".join(logs.output))

    async def test_workato_httpx_logging_filter_uses_normalized_url(self):
        url = httpx.URL("https://workato.example/webhooks/secret path")
        record = logging.LogRecord(
            "httpx", logging.INFO, "", 0, "HTTP Request: %s %s", ("POST", url), None
        )
        with patch.object(workato_service, "WORKATO_STUDENT_REGISTRATION_WEBHOOK_URL",
                          "https://workato.example/webhooks/secret path"):
            self.assertFalse(workato_service.redact_workato_requests(record))

    async def test_timeout_connection_and_http_errors(self):
        for result in (httpx.ReadTimeout, httpx.ConnectError, 302, 400, 401, 403, 409, 429, 500, 200):
            with self.subTest(result=result):
                def receive(request):
                    if isinstance(result, type):
                        raise result("Sensitive URL " + WEBHOOK, request=request)
                    return httpx.Response(result, text="Unexpected body")

                with self.assertLogs("app.services.workato.workato_service", "WARNING") as logs:
                    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
                        with patch.multiple(
                            workato_service, WORKATO_ENABLED=True,
                            WORKATO_STUDENT_REGISTRATION_WEBHOOK_URL=WEBHOOK,
                        ):
                            self.assertFalse(
                                await workato_service.trigger_student_registration(client, **EVENT)
                            )
                self.assertNotIn(WEBHOOK, "\n".join(logs.output))


@unittest.skipUnless(TEST_DATABASE_URL, "Set LEARNYAH_TEST_DATABASE_URL for PostgreSQL tests")
class AuthenticationTests(AsyncTestCase):
    async def asyncSetUp(self):
        url = make_url(TEST_DATABASE_URL)
        if url.host not in {"127.0.0.1", "::1", "localhost"} or url.database != "learnyah_test":
            self.fail("Use a dedicated local PostgreSQL database named learnyah_test")
        schema = f"test_{uuid4().hex}"
        engine = create_async_engine(
            url.set(drivername="postgresql+psycopg"),
            connect_args={"options": f"-c search_path={schema}"},
        )
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA {schema}"))
            await connection.run_sync(Base.metadata.create_all)

        async def drop_schema():
            async with engine.begin() as connection:
                await connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))

        self.addAsyncCleanup(drop_schema)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        self.events = []

        async def session_dependency():
            async with self.sessions() as session:
                yield session

        async def webhook(request):
            async with self.sessions() as session:
                self.assertIsNotNone(await session.scalar(select(User.id)))
                self.assertIsNone(await session.scalar(select(EmailVerification.id)))
            self.events.append(json.loads(request.content))
            return httpx.Response(503)

        workato_client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.MockTransport(webhook))
        )
        self.enterContext(patch.object(main.app.state, "http_client", workato_client, create=True))
        self.enterContext(patch.dict(main.app.dependency_overrides, {get_async_db: session_dependency}))
        self.enterContext(patch.object(auth_routes, "WORKATO_ENABLED", True))
        self.enterContext(patch.multiple(
            workato_service, WORKATO_ENABLED=True,
            WORKATO_STUDENT_REGISTRATION_WEBHOOK_URL=WEBHOOK,
        ))
        self.email = self.enterContext(patch.object(otp_service, "send_email"))
        self.enterContext(patch.object(otp_service, "generate_otp", return_value=OTP["otp"]))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://test",
        ))

    async def post(self, route, payload):
        return await self.client.post(f"/api/auth/{route}", json=payload)

    async def register(self):
        response = await self.post("register", STUDENT)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["email"], STUDENT["email"])
        self.assertEqual(self.events, [])

    async def test_registration_verification_login_and_health(self):
        self.assertEqual((await self.client.get("/api/health")).status_code, 200)
        self.assertEqual((await self.post("register", {**STUDENT, "password": "short"})).status_code, 422)
        await self.register()
        self.email.assert_called_once()
        self.assertEqual((await self.post("resend-otp", {"email": STUDENT["email"]})).status_code, 429)
        with self.assertLogs("app.services.workato.workato_service", "WARNING"):
            verified = await self.post("verify-email", OTP)
        self.assertEqual(verified.status_code, 200, verified.text)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0]["student_id"], verified.json()["user"]["id"])
        self.assertEqual((await self.post("register", STUDENT)).status_code, 409)
        self.assertEqual((await self.post("verify-email", OTP)).status_code, 400)

        self.assertEqual((await self.post("login", {**STUDENT, "password": "wrong"})).status_code, 401)
        login = await self.post("login", {**STUDENT, "rememberMe": True})
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.json()["expires_in"], 30 * 24 * 60 * 60)
        response = await self.client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"}
        )
        self.assertEqual(response.json(), verified.json()["user"])
        self.assertEqual((await self.client.get("/api/auth/me")).status_code, 401)

    async def test_profile_and_change_password_use_authenticated_session(self):
        await self.register()
        with self.assertLogs("app.services.workato.workato_service", "WARNING"):
            verified = await self.post("verify-email", OTP)
        headers = {"Authorization": f"Bearer {verified.json()['access_token']}"}
        profile = await self.client.put(
            "/api/auth/profile",
            json={"full_name": "Updated name", "email": STUDENT["email"]},
            headers=headers,
        )
        self.assertEqual(profile.status_code, 200, profile.text)
        self.assertEqual(profile.json()["full_name"], "Updated name")
        password = "new-example-password"
        changed = await self.client.put(
            "/api/auth/change-password",
            json={"current_password": STUDENT["password"], "new_password": password},
            headers=headers,
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual((await self.post("login", {**STUDENT, "password": password})).status_code, 200)

    async def test_attempts_committed_and_expiry_enforced(self):
        await self.register()
        for index in range(OTP_MAX_ATTEMPTS):
            wrong = await self.post("verify-email", {**OTP, "otp": "000000"})
            self.assertEqual(wrong.status_code, 400 if index < OTP_MAX_ATTEMPTS - 1 else 429)
        self.assertEqual((await self.post("verify-email", OTP)).status_code, 429)
        async with self.sessions.begin() as session:
            verification = await session.scalar(select(EmailVerification))
            self.assertEqual(verification.attempts, OTP_MAX_ATTEMPTS)
            verification.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            verification.last_sent_at = datetime.now(timezone.utc) - timedelta(days=1)
        expired = await self.post("verify-email", OTP)
        self.assertEqual(expired.status_code, 400)
        self.assertIn("expired", expired.json()["detail"])
        self.assertEqual((await self.post("resend-otp", {"email": STUDENT["email"]})).status_code, 200)

    async def test_concurrent_first_requests_and_verification(self):
        registrations = await asyncio.gather(*(self.post("register", STUDENT) for _ in range(2)))
        self.assertEqual(sorted(response.status_code for response in registrations), [202, 429])
        self.email.assert_called_once()
        with self.assertLogs("app.services.workato.workato_service", "WARNING"):
            verifications = await asyncio.gather(*(self.post("verify-email", OTP) for _ in range(2)))
        self.assertEqual(sorted(response.status_code for response in verifications), [200, 400])
        self.assertEqual(len(self.events), 1)

    async def test_failed_commit_rolls_back_user_and_otp_consumption(self):
        await self.register()
        with patch.object(AsyncSession, "commit", side_effect=RuntimeError("Commit failed")):
            failed = await self.post("verify-email", OTP)
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(self.events, [])
        async with self.sessions() as session:
            self.assertIsNone(await session.scalar(select(User.id)))
            self.assertIsNotNone(await session.scalar(select(EmailVerification.id)))
        with self.assertLogs("app.services.workato.workato_service", "WARNING"):
            self.assertEqual((await self.post("verify-email", OTP)).status_code, 200)

    async def test_failed_smtp_delivery_can_be_retried(self):
        self.email.side_effect = RuntimeError("SMTP refused the request")
        self.assertEqual((await self.post("register", STUDENT)).status_code, 500)
        self.email.side_effect = None
        await self.register()
