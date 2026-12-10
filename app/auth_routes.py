from datetime import datetime, timezone
import traceback

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Request,
    HTTPException,
    Response,
    status,
)
from fastapi.concurrency import run_in_threadpool
from google.auth import exceptions as google_auth_errors
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.auth import (
    get_db,
    get_current_user,
    hash_password,
    verify_password,
    create_access_token,
    clear_auth_cookie,
)
from app.config import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    GOOGLE_CLIENT_ID,
    OTP_EXPIRE_MINUTES,
    WORKATO_ENABLED,
)
from app.db import User, get_async_db
from app.schemas import (
    RegisterRequest,
    LoginRequest,
    GoogleLoginRequest,
    UserResponse,
    ProfileUpdateRequest,
    ChangePasswordRequest,
    VerifyEmailRequest,
    ResendOTPRequest,
    ForgotPasswordRequest,
    VerifyResetOTPRequest,
    ResetPasswordRequest,
)
from app.services.otp.otp_service import (
    send_registration_otp,
    verify_registration_otp,
    send_password_reset_otp,
    verify_password_reset_otp,
    complete_password_reset,
)

from app.services.workato.workato_service import trigger_student_registration

router = APIRouter(
    prefix="/api/auth",
    tags=["Authentication"],
)


@router.post(
    "/register",
    status_code=status.HTTP_202_ACCEPTED,
)
async def register(
    payload: RegisterRequest,
    db: AsyncSession = Depends(get_async_db),
):
    email = str(payload.email).strip().lower()
    full_name = payload.full_name.strip()

    if len(full_name) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Full name must contain at least 2 characters.",
        )

    if await db.scalar(select(User.id).where(User.email == email)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    await db.rollback()  # Release the read connection before hashing.
    password_hash = await run_in_threadpool(hash_password, payload.password)

    await send_registration_otp(
        db=db,
        email=email,
        full_name=full_name,
        password_hash=password_hash,
    )

    return {
        "message": "Verification code sent to your email address.",
        "email": email,
        "expires_in": OTP_EXPIRE_MINUTES * 60,
    }


@router.post("/login")
async def login(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_async_db),
):
    email = str(payload.email).strip().lower()

    user = await db.scalar(select(User).where(User.email == email))
    if user:
        db.expunge(user)
    await db.rollback()

    if not user or not user.password_hash or not await run_in_threadpool(
        verify_password, payload.password, user.password_hash
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    token = create_access_token(
        user.id,
        remember_me=payload.rememberMe,
    )

    expires_in = (
        30 * 24 * 60 * 60
        if payload.rememberMe
        else ACCESS_TOKEN_EXPIRE_MINUTES * 60
    )

    return {
        "access_token": token,
        "expires_in": expires_in,
        "token_type": "bearer",
        "user": UserResponse.model_validate(user),
    }


def google_registration_email(claims: dict) -> str:
    try:
        email = TypeAdapter(EmailStr).validate_python(claims.get("email")).lower()
    except ValidationError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google did not provide a valid email address.",
        ) from None

    # Google is authoritative for Gmail and verified Workspace addresses.
    hosted_domain = claims.get("hd")
    if len(email) > 255 or (
        not email.endswith("@gmail.com")
        and not (isinstance(hosted_domain, str) and hosted_domain)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Use email registration to verify this address directly.",
        )

    return email


@router.post("/google")
async def login_with_google(
    payload: GoogleLoginRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_async_db),
):
    try:
        if not GOOGLE_CLIENT_ID:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Google sign-in is not configured.",
            )

        try:
            claims = await run_in_threadpool(
                id_token.verify_oauth2_token,
                payload.credential,
                GoogleRequest(),
                GOOGLE_CLIENT_ID,
            )
        except google_auth_errors.TransportError:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Google sign-in is temporarily unavailable.",
            ) from None
        except (ValueError, google_auth_errors.GoogleAuthError):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Google sign-in credential.",
            ) from None

        google_sub = claims.get("sub")
        if (
            not isinstance(google_sub, str)
            or not 1 <= len(google_sub) <= 255
            or claims.get("email_verified") is not True
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="A verified Google identity is required.",
            )
        google_match = User.google_sub == google_sub
        user_query = select(User).where(google_match)
        email_error = None
        try:
            email = google_registration_email(claims)
        except HTTPException as exc:
            # Registration email requirements do not apply to linked Google users.
            email_error = exc
        else:
            user_query = (
                select(User)
                .where(google_match | (User.email == email))
                .order_by(google_match.desc().nulls_last())
                .limit(1)
            )

        user = await db.scalar(user_query)
        if user is None:
            if email_error is not None:
                raise email_error

            name = claims.get("name")
            full_name = name.strip()[:100] if isinstance(name, str) else ""
            user = User(
                full_name=full_name if len(full_name) >= 2 else "LearnYah user",
                email=email,
                google_sub=google_sub,
            )
            db.add(user)

            try:
                await db.commit()
            except IntegrityError as exc:
                await db.rollback()
                if getattr(exc.orig, "sqlstate", None) != "23505":
                    raise
                user = await db.scalar(user_query)
            else:
                if WORKATO_ENABLED:
                    background_tasks.add_task(
                        trigger_student_registration,
                        request.app.state.http_client,
                        student_id=str(user.id),
                        full_name=user.full_name,
                        email=user.email,
                        registered_at=datetime.now(timezone.utc).isoformat(),
                    )

        if user is None or user.google_sub != google_sub:
            if user and user.password_hash and not user.google_sub:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "password_sign_in_required", "email": email},
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists. Sign in using your existing method.",
            )

        return {
            "access_token": create_access_token(user.id),
            "expires_in": ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            "token_type": "bearer",
            "user": UserResponse.model_validate(user),
        }
    except HTTPException:
        raise
    except Exception as exc:
        traceback.print_exc()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred during Google sign-in.",
        ) from exc

@router.post("/verify-email")
async def verify_email(
    payload: VerifyEmailRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_async_db),
):
    email = str(payload.email).strip().lower()

    try:
        verification = await verify_registration_otp(
            db=db,
            email=email,
            otp=payload.otp,
        )

        if not verification.full_name or not verification.password_hash:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid registration verification request.",
            )

        if await db.scalar(select(User.id).where(User.email == email)):
            await db.delete(verification)
            await db.commit()

            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists.",
            )

        user = User(
            full_name=verification.full_name,
            email=email,
            password_hash=verification.password_hash,
        )

        db.add(user)
        await db.delete(verification)
        await db.flush()
        registered_at = datetime.now(timezone.utc).isoformat()
        await db.commit()

    except IntegrityError as exc:
        await db.rollback()
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        ) from None

    if WORKATO_ENABLED:
        background_tasks.add_task(
            trigger_student_registration,
            request.app.state.http_client,
            student_id=str(user.id),
            full_name=user.full_name,
            email=user.email,
            registered_at=registered_at,
        )

    token = create_access_token(user.id)

    return {
        "message": "Email verified and account created successfully.",
        "user": UserResponse.model_validate(user),
        "access_token": token,
        "expires_in": ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }


@router.post("/resend-otp")
async def resend_otp(
    payload: ResendOTPRequest,
    db: AsyncSession = Depends(get_async_db),
):
    email = str(payload.email).strip().lower()

    await send_registration_otp(db=db, email=email)

    return {
        "message": "A new verification code has been sent.",
        "email": email,
        "expires_in": OTP_EXPIRE_MINUTES * 60,
    }


@router.post("/forgot-password")
def forgot_password(
    payload: ForgotPasswordRequest,
    db: Session = Depends(get_db),
):
    email = str(payload.email).strip().lower()

    user = (
        db.query(User)
        .filter(User.email == email)
        .first()
    )

    # Always return the same response to prevent email enumeration.
    if user:
        send_password_reset_otp(
            db=db,
            user=user,
        )

    return {
        "message": "If an account exists with this email, a password reset code has been sent.",
        "email": email,
        "expires_in": 300,
    }


@router.post("/verify-reset-otp")
def verify_reset_otp(
    payload: VerifyResetOTPRequest,
    db: Session = Depends(get_db),
):
    email = str(payload.email).strip().lower()

    reset_token = verify_password_reset_otp(
        db=db,
        email=email,
        otp=payload.otp,
    )

    return {
        "message": "OTP verified successfully.",
        "reset_token": reset_token,
        "expires_in": 600,
    }


@router.post("/reset-password")
def reset_password(
    payload: ResetPasswordRequest,
    db: Session = Depends(get_db),
):
    email = str(payload.email).strip().lower()

    complete_password_reset(
        db=db,
        email=email,
        reset_token=payload.reset_token,
        new_password=payload.new_password,
    )

    return {
        "message": "Your password has been reset successfully. Please log in with your new password."
    }


@router.get("/me", response_model=UserResponse)
async def get_me(
    current_user: User = Depends(get_current_user),
):
    return current_user


@router.put("/profile", response_model=UserResponse)
async def update_profile(
    payload: ProfileUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    email = str(payload.email).strip().lower()
    full_name = payload.full_name.strip()

    if len(full_name) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Full name must contain at least 2 characters.",
        )

    existing_user = await db.scalar(
        select(User.id).where(User.email == email, User.id != current_user.id)
    )

    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email address is already associated with another account.",
        )

    current_user.full_name = full_name
    current_user.email = email

    try:
        await db.commit()

    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email address is already in use.",
        )

    return current_user


@router.put("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    if not current_user.password_hash or not await run_in_threadpool(
        verify_password,
        payload.current_password,
        current_user.password_hash,
    ):
        if current_user.google_sub:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Your account is linked to Google sign-in. Use Google to change your password.",
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your current password is incorrect.",
        )

    if payload.current_password == payload.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your new password must be different from your current password.",
        )

    current_user.password_hash = await run_in_threadpool(
        hash_password, payload.new_password,
    )

    await db.commit()

    # Issue a fresh access token after changing the password.
    token = create_access_token(current_user.id)

    return {
        "message": "Password changed successfully.",
        "access_token": token,
        "expires_in": ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }


@router.post("/logout")
def logout(response: Response):
    clear_auth_cookie(response)

    return {
        "message": "Logged out successfully."
    }
