import hmac
import logging
import os
import threading
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import storage
from .agents import provider_issue
from .browser import router
from .delivery import check_pending
from .graph import workflow
from .models import MAX_BATCH_BYTES, Decision, Generation, StartGeneration

logger = logging.getLogger(__name__)


def process_jobs(stop):
    issue = provider_issue()
    if issue:
        logger.warning("%s Generation is paused.", issue)
        return
    while not stop.is_set():
        request = storage.claim()
        if request is None:
            stop.wait(0.7)
            continue
        try:
            result = {"request": request}
            phases = {"retrieve": "drafting", "generate": "reviewing", "inspect": "revising",
                      "revise": "reviewing"}
            for update in workflow.stream(result, stream_mode="updates"):
                for node, changes in update.items():
                    result.update(changes)
                    if node in phases and not result.get("issues"):
                        storage.progress(str(request.request_id), phases[node])
            storage.finish(str(request.request_id), result["status"], storage.snapshot(result))
        except Exception:
            logger.exception("Generation failed for %s", request.request_id)
            storage.finish(str(request.request_id), "failed", storage.snapshot({
                "request": request, "issues": ["Generation failed. Check the application logs and submit a new job."],
            }))


@asynccontextmanager
async def lifespan(_app):
    roles = [os.environ.get(name, "") for name in ("SUBMIT_TOKEN", "TEACHER_TOKEN", "AUTOMATION_TOKEN")]
    if len(set(roles)) != 3 or min(map(len, roles)) < 24:
        raise RuntimeError("Configure three distinct access tokens of at least 24 characters.")
    storage.initialize()
    stop = threading.Event()
    worker = threading.Thread(target=process_jobs, args=(stop,), daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()


app = FastAPI(title="StudyQuiz", lifespan=lifespan)
Auth = Annotated[str, Header(alias="Authorization")]
app.include_router(router)
app.mount("/assets", StaticFiles(directory=Path(__file__).resolve().parents[1] / "frontend"),
          name="frontend")


@app.middleware("http")
async def upload_size(request: Request, call_next):
    if request.method == "POST" and request.url.path == "/ui/jobs":
        content_length = request.headers.get("content-length")
        if not content_length or not content_length.isdecimal():
            return JSONResponse(status_code=411, content={"detail": "An upload size is required."})
        if int(content_length) > MAX_BATCH_BYTES + 1024 * 1024:
            return JSONResponse(status_code=413, content={"detail": "The combined upload limit is 100 MB."})
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, exc: RequestValidationError):
    errors = [{"field": ".".join(str(part) for part in error["loc"]), "message": error["msg"]}
              for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


def authorize(authorization, *roles):
    if not any(hmac.compare_digest(authorization.encode(), f"Bearer {os.environ[role]}".encode()) for role in roles):
        raise HTTPException(403, "Access denied.")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/generate", status_code=202)
def generate(request: Generation | StartGeneration, authorization: Auth = ""):
    authorize(authorization, "SUBMIT_TOKEN")
    issue = provider_issue()
    if issue:
        raise HTTPException(503, issue)
    if isinstance(request, StartGeneration):
        job_id = str(request.upload_job_id)
        try:
            return {"id": job_id, "status": storage.activate(job_id, retry=request.retry)}
        except KeyError as exc:
            raise HTTPException(404, "Uploaded course files were not found.") from exc
    if sum(len(doc.content) for doc in request.documents) > 13_333_340:
        raise HTTPException(413, "The total upload limit is 10 MB.")
    try:
        status = storage.enqueue(request)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"id": str(request.request_id), "status": status}


@app.post("/status")
def status(job_id: UUID, authorization: Auth = ""):
    authorize(authorization, "SUBMIT_TOKEN", "TEACHER_TOKEN")
    try:
        return storage.read(str(job_id))
    except KeyError as exc:
        raise HTTPException(404, "Job not found.") from exc


@app.post("/decision")
def decide(decision: Decision, authorization: Auth = ""):
    authorize(authorization, "TEACHER_TOKEN")
    try:
        status = storage.decide(decision)
    except KeyError as exc:
        raise HTTPException(404, "Job not found.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"id": str(decision.job_id), "status": status}


@app.post("/automation/deliver")
def deliver(authorization: Auth = ""):
    authorize(authorization, "AUTOMATION_TOKEN")
    return {"deliveries": check_pending()}
