#!/usr/bin/env python3
"""Submit, review and export a StudyQuiz job through its n8n workflow."""
import argparse
import json
import os
import secrets
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from studyquiz.render import render


def settings():
    config = {}
    env_file = Path(".env")
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                config[key.strip()] = value.strip().strip("\"'")
    return {**config, **os.environ}


def init():
    example = Path(__file__).with_name(".env.example").read_text()
    for name in ("SUBMIT_TOKEN", "TEACHER_TOKEN", "AUTOMATION_TOKEN"):
        example = example.replace(f"{name}=\n", f"{name}={secrets.token_urlsafe(32)}\n")
    descriptor = os.open(".env", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(example)
    print("Created .env with distinct submitter, teacher and automation tokens.")


def call(route, payload, role="SUBMIT_TOKEN", *, token=None):
    config = settings()
    token = config.get(role) if token is None else token
    if not token:
        raise ValueError(f"Set {role} or run cli.py init.")
    base_url = config.get("STUDYQUIZ_N8N_URL", f"http://127.0.0.1:{config.get('N8N_HOST_PORT', '5678')}")
    request = Request(f"{base_url.rstrip('/')}/webhook/study-{route}",
                      data=json.dumps(payload).encode(),
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                      method="POST")
    try:
        with urlopen(request, timeout=30) as response:
            return json.load(response)
    except HTTPError as exc:
        raise ValueError(f"HTTP {exc.code}: {exc.read().decode(errors='replace')}") from exc


def submit(args):
    if not 1 <= len(args.files) <= 6 or not 1 <= args.questions <= 10:
        raise ValueError("Provide 1–6 uploads and request 1–10 questions.")
    files = [Path(name) for name in args.files]
    sizes = [file.stat().st_size for file in files]
    if max(sizes) > 50_000_000 or sum(sizes) > 100_000_000:
        raise ValueError("Uploads may contain up to 50 MB per file and 100 MB total.")
    boundary = uuid4().hex
    body = bytearray()
    for key, value in (("topic", args.topic), ("question_count", args.questions),
                       ("request_id", args.request_id or uuid4())):
        body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    for file in files:
        filename = file.name.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")
        body.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="files"; '
                     f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode())
        with file.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                body.extend(chunk)
        body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode())
    config = settings()
    base_url = config.get("STUDYQUIZ_WEB_URL", f"http://127.0.0.1:{config.get('STUDYQUIZ_WEB_PORT', '8501')}")
    request = Request(f"{base_url.rstrip('/')}/ui/jobs", data=body, method="POST", headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}", "X-StudyQuiz": "1",
    })
    try:
        with urlopen(request, timeout=90) as response:
            return json.load(response)
    except HTTPError as exc:
        raise ValueError(f"HTTP {exc.code}: {exc.read().decode(errors='replace')}") from exc


def get_status(job_id, role="SUBMIT_TOKEN"):
    return call("status", {"job_id": str(job_id)}, role)


def wait(args):
    deadline = time.monotonic() + args.timeout
    while True:
        status = get_status(args.id)
        pending = {"queued", "running"}
        if args.receipt:
            if status["status"] == "approved":
                pending_delivery = {"queued", "submitting", "awaiting_receipt", "uncertain"}
                if status["delivery_status"] not in pending_delivery:
                    return status
            elif status["status"] not in pending | {"awaiting_teacher"}:
                return status
        elif status["status"] not in pending:
            return status
        if time.monotonic() >= deadline:
            raise ValueError(f"Timed out waiting for {args.id}. Last status: "
                             f"{status['status']} / {status['delivery_status']}")
        time.sleep(3)


def decision(args):
    return call("decision", {
        "job_id": str(args.id), "draft_digest": args.digest,
        "decision": args.command, "teacher": args.teacher, "comment": args.comment,
        "recipients": getattr(args, "to", None) or [],
    }, "TEACHER_TOKEN")


def preview(args):
    job = get_status(args.id, "TEACHER_TOKEN")
    if job["status"] != "awaiting_teacher":
        raise ValueError("This job is not awaiting a teacher decision. Check its status for details.")
    print(f"Draft digest {job['draft_digest']}\n")
    print(render(job["result"]))
    for warning in job["result"]["warnings"]:
        print(f"Source warning: {warning}")
    print("Evidence reviewed")
    for key, passage in job["result"]["evidence"].items():
        print(f"{key} | {passage['source']}, {passage['location']}\n{passage['text']}\n")


def export(args):
    job = get_status(args.id)
    if job["status"] != "approved":
        raise ValueError("Teacher approval is required to export a final copy.")
    with Path(args.output).open("x", encoding="utf-8") as file:
        file.write(render(job["result"]))
    print(f"Wrote {args.output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create a local .env with random tokens.")
    submission = commands.add_parser("submit")
    submission.add_argument("--topic", required=True)
    submission.add_argument("--questions", type=int, default=5)
    submission.add_argument("--request-id", type=UUID, help="Use the same ID to retry a submission.")
    submission.add_argument("files", nargs="+")
    for command in ("status", "wait", "preview", "approve", "reject", "export"):
        sub = commands.add_parser(command)
        sub.add_argument("id", type=UUID)
        if command == "wait":
            sub.add_argument("--receipt", action="store_true")
            sub.add_argument("--timeout", type=int, default=900)
        if command in {"approve", "reject"}:
            sub.add_argument("--digest", required=True)
            sub.add_argument("--teacher", required=True)
            sub.add_argument("--comment", default="")
        if command == "approve":
            sub.add_argument("--to", action="append", metavar="EMAIL",
                             help="Recipient address. Repeat to send to more than one person.")
        if command == "export":
            sub.add_argument("output")
    args = parser.parse_args()
    handlers = {
        "init": lambda _: init(), "submit": submit, "status": lambda a: get_status(a.id),
        "wait": wait, "preview": preview, "approve": decision, "reject": decision, "export": export,
    }
    try:
        result = handlers[args.command](args)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "wait":
            expected = result["delivery_status"] == "verified" if args.receipt else result["status"] in {
                "awaiting_teacher", "approved",
            }
            return 0 if expected else 1
        return 0
    except (OSError, ValueError, URLError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
