"""Same-origin browser endpoints. Files stay in the application volume."""
import hashlib
import logging
import os
import shutil
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import ValidationError

from . import storage
from .agents import provider_issue, provider_name
from .models import (
    MAX_BATCH_BYTES, MAX_FILE_BYTES, Decision, GenerationSpec, StoredGeneration, StoredUpload,
)
from .rag import uploads_directory
from .render import render

router = APIRouter()
logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
FILE_TYPES = {".pdf", ".md", ".txt"}


def same_origin(request: Request):
    origin = request.headers.get("origin")
    if request.headers.get("x-studyquiz") != "1" or (
        origin and origin != f"{request.url.scheme}://{request.headers.get('host')}"
    ):
        raise HTTPException(403, "Submit this action from the StudyQuiz page.")


def workflow_call(path, body, token=None):
    base = os.getenv("STUDYQUIZ_N8N_URL", "http://localhost:5678").rstrip("/")
    try:
        response = httpx.post(
            f"{base}/webhook/study-{path}", json=body, timeout=28,
            headers={"Authorization": f"Bearer {token or os.environ['SUBMIT_TOKEN']}"},
        )
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        logger.exception("n8n %s webhook unavailable", path)
        raise HTTPException(503, "n8n could not be reached. Try again once the workflow is ready.")
    if response.is_error:
        detail = payload.get("detail", "The workflow could not process this action.")
        if path == "decision" and response.status_code == 403:
            detail = "The teacher access token is incorrect."
        raise HTTPException(response.status_code if 400 <= response.status_code < 500 else 503, detail)
    return payload


def open_job(job_id):
    try:
        return storage.read(str(job_id))
    except KeyError:
        raise HTTPException(404, "That job could not be found.")


def start_job(job_id, retry=False):
    try:
        issue = provider_issue()
        if issue:
            raise HTTPException(503, issue)
        command = {"upload_job_id": str(job_id)}
        if retry:
            command["retry"] = True
        return workflow_call("generate", command)
    except HTTPException as exc:
        job = open_job(job_id)
        if job["status"] not in {"uploaded", "failed", "needs_evidence"}:
            return {"id": str(job_id), "status": job["status"]}
        logger.warning("Saved upload %s is awaiting a workflow retry: %s", job_id, exc.detail)
        return {"id": str(job_id), "status": "uploaded", "message": exc.detail}


def matches_uploads(stored, spec, uploads):
    if not isinstance(stored, StoredGeneration):
        return False
    if stored.model_dump(exclude={"documents"}) != spec.model_dump() or len(stored.documents) != len(uploads):
        return False
    for previous, (current, stream) in zip(stored.documents, uploads, strict=True):
        if current.name != previous.name:
            return False
        stream.seek(0)
        checksum = hashlib.file_digest(stream, "sha256").digest()
        stream.seek(0)
        with (uploads_directory() / str(previous.file_id)).open("rb") as saved:
            if checksum != hashlib.file_digest(saved, "sha256").digest():
                return False
    return True


def create_job(spec, uploads):
    destination = uploads_directory()
    destination.mkdir(parents=True, exist_ok=True)
    paths = []
    try:
        for document, stream in uploads:
            path = destination / str(document.file_id)
            with path.open("xb") as output:
                paths.append(path)
                shutil.copyfileobj(stream, output, length=1024 * 1024)
        generation = StoredGeneration(**spec.model_dump(), documents=[doc for doc, _ in uploads])
        storage.enqueue(generation, initial="uploaded")
    except Exception as exc:
        for path in paths:
            path.unlink(missing_ok=True)
        if not isinstance(exc, ValueError):
            raise
        if not matches_uploads(storage.get_request(str(spec.request_id)), spec, uploads):
            raise HTTPException(409, "This request ID already identifies a different submission.") from exc
    return start_job(spec.request_id)


@router.get("/", include_in_schema=False)
def home():
    return FileResponse(ROOT / "frontend" / "index.html")


@router.get("/ui/settings")
def settings():
    return {
        "recipient": os.getenv("MAIL_TO"),
        "sender": os.getenv("MAIL_FROM"),
        "mail_mode": os.getenv("RECEIPT_PROVIDER", "mailpit"),
        "provider": provider_name(),
        "generation_issue": provider_issue(),
        "inbox_url": (os.getenv("STUDYQUIZ_INBOX_URL")
                      if os.getenv("RECEIPT_PROVIDER", "mailpit") == "mailpit" else None),
    }


@router.get("/ui/jobs")
def recent():
    return storage.recent()


@router.get("/ui/jobs/{job_id}")
def job(job_id: UUID):
    return open_job(job_id)


@router.post("/ui/jobs", status_code=202)
def upload(request: Request, topic: str = Form(...), question_count: int = Form(...),
           files: list[UploadFile] = File(...), request_id: UUID | None = Form(default=None)):
    same_origin(request)
    try:
        spec = GenerationSpec(request_id=request_id or uuid4(), topic=topic, question_count=question_count)
        docs = [StoredUpload(name=file.filename or "", file_id=uuid4()) for file in files]
    except ValidationError as exc:
        raise HTTPException(422, f"Check the topic, question count and filenames. {exc.errors()[0]['msg']}")
    if not 1 <= len(files) <= 6:
        raise HTTPException(422, "Upload between one and six course files.")
    total = 0
    names = set()
    for file, doc in zip(files, docs, strict=True):
        size = file.size or 0
        if size > MAX_FILE_BYTES:
            raise HTTPException(413, f"{doc.name} exceeds the 50 MB limit.")
        suffix = Path(doc.name).suffix.lower()
        if not size or suffix not in FILE_TYPES:
            raise HTTPException(422, f"{doc.name} must be a nonempty PDF, Markdown or UTF-8 text file.")
        if doc.name.casefold() in names:
            raise HTTPException(422, f"Rename the duplicate file {doc.name} before uploading.")
        names.add(doc.name.casefold())
        if suffix == ".pdf":
            prefix = file.file.read(1024)
            file.file.seek(0)
            if b"%PDF-" not in prefix:
                raise HTTPException(422, f"{doc.name} does not have a valid PDF header.")
        total += size
    if total > MAX_BATCH_BYTES:
        raise HTTPException(413, "The combined upload limit is 100 MB.")
    return create_job(spec, [(doc, file.file) for doc, file in zip(docs, files, strict=True)])


@router.post("/ui/sample", status_code=202)
def sample(request: Request):
    same_origin(request)
    spec = GenerationSpec(request_id=uuid4(), topic="Xylem, phloem, stomata and transpiration",
                          question_count=3)
    file = EXAMPLES / "plant-transport.md"
    document = StoredUpload(name=file.name, file_id=uuid4())
    with file.open("rb") as stream:
        return create_job(spec, [(document, stream)])


@router.post("/ui/jobs/{job_id}/start", status_code=202)
def retry(job_id: UUID, request: Request):
    same_origin(request)
    job = open_job(job_id)
    if job["status"] in {"failed", "needs_evidence"}:
        return start_job(job_id, retry=True)
    return start_job(job_id) if job["status"] == "uploaded" else {"id": str(job_id), "status": job["status"]}


@router.post("/ui/decision")
def decision(decision: Decision, request: Request, authorization: str = Header(default="")):
    same_origin(request)
    token = authorization.removeprefix("Bearer ").strip()
    if not authorization.startswith("Bearer ") or not token:
        raise HTTPException(403, "Enter the teacher access token.")
    return workflow_call("decision", decision.model_dump(mode="json"), token)


@router.get("/ui/jobs/{job_id}/download")
def download(job_id: UUID):
    job = open_job(job_id)
    if job["status"] != "approved":
        raise HTTPException(409, "Teacher approval is required before downloading the final guide.")
    return PlainTextResponse(render(job["result"]), media_type="text/markdown",
                             headers={"Content-Disposition": 'attachment; filename="study-guide.md"'})
