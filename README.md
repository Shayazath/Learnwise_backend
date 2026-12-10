# LearnYah — Local-first AI Study Assistant

A zero-paid-API starter project for learning AI engineering by building a useful study app.

## What works in this starter
- FastAPI backend with `/api/health`, `/api/chat`, `/api/documents`, `/api/quiz`
- Upload `.txt` and text-based `.pdf` study notes
- Local semantic retrieval with Sentence Transformers + FAISS
- Local LLM responses through Ollama
- Simple browser UI served by FastAPI
- SQLite persistence for document metadata
- Input validation, upload size limit, and basic tests

## Requirements
- Python 3.11+
- 16 GB RAM recommended
- Ollama: https://ollama.com/download

## 1. Install Ollama and download a model
Install Ollama, then run:

```bash
ollama pull qwen2.5:3b
```

Start Ollama if it is not already running. By default it listens on `http://localhost:11434`.

## 2. Set up the Python backend
From this folder:

Windows PowerShell:
```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --reload
```

macOS/Linux:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000. API documentation: http://127.0.0.1:8000/docs.

The first startup may download the embedding model `sentence-transformers/all-MiniLM-L6-v2` from Hugging Face. This is free, but requires internet for the initial download. After caching, embeddings run locally.

## Notes
- This starter is for local development, not production or unrestricted public deployment.
- Uploaded documents are stored in `data/uploads`; metadata and chunks are stored in SQLite.
- Only upload documents you have permission to use. Avoid uploading sensitive personal information.
- Scanned PDFs need OCR; this starter handles text-based PDFs.
- If Ollama or the model is unavailable, chat/quiz requests return a helpful error.
- The first version keeps conversation history in the browser only. Persistent user accounts and multi-user isolation are later milestones.


## Student registration and Workato

Registration and resend use an async PostgreSQL session and rate-limit code
issuance per email address via the resend cooldown. Verification locks the
pending record, commits failed attempts before returning an error, and consumes
the code in the same transaction that creates the student. Password hashing
and Brevo SMTP use worker threads. Keep the existing Windows Uvicorn command
with `--loop asyncio:SelectorEventLoop` on Python 3.13.

Set `WORKATO_ENABLED=true` and configure
`WORKATO_STUDENT_REGISTRATION_WEBHOOK_URL` in the backend environment to use the
existing Learnyah student registration recipe. `WORKATO_TIMEOUT` defaults to
10 seconds. The `name` data pill is already HTML-escaped. Insert it into the
Gmail HTML body as text without applying another escaping step. The event ID
also populates `X-Workato-Dedup` so Workato can suppress duplicate jobs for
the same registration.

FastAPI sends the webhook in a background task after the user transaction
commits. A 2xx with the standard acknowledgment or an empty body confirms
webhook receipt. Review Workato job history
for recipe execution and the Gmail action result. Tasks run inside the API
process. A crash or delivery failure can lose an event, and failed requests
receive no automatic retry. Durable delivery would store an outbox record
alongside the new user inside the same transaction, then use a worker to
publish and retry with the same event ID.


To run the auth integration tests, point `LEARNYAH_TEST_DATABASE_URL` at a
disposable local PostgreSQL database named `learnyah_test`, with a role that can
create schemas. Set `DATABASE_URL` to the same test URL and supply test-only
JWT and OTP keys. Each test creates and removes its own schema. SMTP and
Workato calls use mocks.

```powershell
python -m unittest discover -s tests -p test_async_auth.py -v
```
