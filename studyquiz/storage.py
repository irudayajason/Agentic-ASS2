import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from pydantic import TypeAdapter

from .models import Decision, Generation, StoredGeneration

JOB_REQUEST = TypeAdapter(Generation | StoredGeneration)


def now():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@contextmanager
def database():
    path = Path(os.getenv("STUDY_DB", "data/studyquiz.sqlite3"))
    with closing(sqlite3.connect(path, timeout=15)) as connection, connection:
        connection.row_factory = sqlite3.Row
        yield connection


def initialize():
    Path(os.getenv("STUDY_DB", "data/studyquiz.sqlite3")).parent.mkdir(parents=True, exist_ok=True)
    with database() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                request TEXT NOT NULL,
                submitted_at TEXT NOT NULL,
                result TEXT,
                draft_digest TEXT,
                decision TEXT,
                delivery_status TEXT,
                delivery_started_at TEXT,
                receipt TEXT
            );
        """)
        if "phase" not in {column["name"] for column in db.execute("PRAGMA table_info(jobs)")}:
            db.execute("ALTER TABLE jobs ADD COLUMN phase TEXT")
        db.execute("UPDATE jobs SET status='queued',phase=NULL WHERE status='running'")


def enqueue(request: Generation | StoredGeneration, initial="queued"):
    body = canonical(request.model_dump(mode="json"))
    with database() as db:
        db.execute("INSERT OR IGNORE INTO jobs (id,status,request,submitted_at) VALUES (?,?,?,?)",
                   (str(request.request_id), initial, body, now()))
        row = db.execute("SELECT request,status FROM jobs WHERE id=?", (str(request.request_id),)).fetchone()
        if row["request"] != body:
            raise ValueError("This request ID already identifies a different submission.")
        return row["status"]


def activate(job_id, retry=False):
    with database() as db:
        if retry:
            db.execute("""
                UPDATE jobs SET status='queued',phase=NULL,result=NULL,draft_digest=NULL
                WHERE id=? AND status IN ('failed','needs_evidence')
            """, (job_id,))
        else:
            db.execute("UPDATE jobs SET status='queued' WHERE id=? AND status='uploaded'", (job_id,))
        row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return row["status"]


def get_request(job_id):
    with database() as db:
        row = db.execute("SELECT request FROM jobs WHERE id=?", (job_id,)).fetchone()
    return JOB_REQUEST.validate_json(row["request"]) if row else None


def recent():
    with database() as db:
        rows = db.execute("""
            SELECT id,status,submitted_at,delivery_status,json_extract(request,'$.topic') AS topic
            FROM jobs ORDER BY submitted_at DESC LIMIT 12
        """).fetchall()
    return [dict(row) for row in rows]


def progress(job_id, phase):
    with database() as db:
        db.execute("UPDATE jobs SET phase=? WHERE id=? AND status='running'", (phase, job_id))


def claim():
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT id,request FROM jobs WHERE status='queued' ORDER BY submitted_at LIMIT 1").fetchone()
        if row:
            db.execute("UPDATE jobs SET status='running',phase='indexing' WHERE id=?", (row["id"],))
            return JOB_REQUEST.validate_json(row["request"])
    return None


def snapshot(state):
    items = state.get("items", {})
    corpus = {p.id: p for p in state.get("corpus", [])}
    cited = {key for item in items.values() for key in item.citations if key in corpus}
    cited.update(state.get("review_evidence", set()))
    return {
        "topic": state["request"].topic,
        "notes": [{"id": key, **item.model_dump()} for key, item in items.items() if key.startswith("N")],
        "questions": [{"id": key, **item.model_dump()} for key, item in items.items() if key.startswith("Q")],
        "evidence": {key: corpus[key].model_dump(exclude={"id"}) for key in sorted(cited)},
        "warnings": state.get("warnings", []),
        "issues": state.get("issues", []),
        "review_history": state.get("review_history", []),
    }


def finish(job_id, status, result):
    with database() as db:
        db.execute("UPDATE jobs SET status=?,result=?,draft_digest=?,phase=NULL WHERE id=? AND status='running'",
                   (status, canonical(result), digest(result) if status == "awaiting_teacher" else None, job_id))


def read(job_id):
    with database() as db:
        row = db.execute("""
            SELECT id,status,submitted_at,result,draft_digest,decision,delivery_status,receipt,phase,
                   json_extract(request,'$.topic') AS topic
            FROM jobs WHERE id=?
        """, (job_id,)).fetchone()
    if row is None:
        raise KeyError(job_id)
    return {
        "id": row["id"], "status": row["status"], "submitted_at": row["submitted_at"],
        "draft_digest": row["draft_digest"], "delivery_status": row["delivery_status"],
        "phase": row["phase"], "topic": row["topic"],
        **{key: json.loads(row[key]) if row[key] else None for key in ("result", "decision", "receipt")},
    }


def decide(decision: Decision):
    job_id = str(decision.job_id)
    record = decision.model_dump(mode="json")
    record["teacher"] = record["teacher"].strip()
    if not record["teacher"]:
        raise ValueError("Enter the teacher's name.")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status,draft_digest,decision FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise KeyError(job_id)
        if row["decision"]:
            previous = json.loads(row["decision"])
            if all(previous[key] == value for key, value in record.items()):
                return row["status"]
        if row["status"] != "awaiting_teacher" or decision.draft_digest != row["draft_digest"]:
            raise ValueError("This exact draft is not awaiting a teacher decision.")
        approved = decision.decision == "approve"
        status = "approved" if approved else "rejected"
        db.execute("UPDATE jobs SET status=?,decision=?,delivery_status=? WHERE id=?",
                   (status, canonical({**record, "decided_at": now()}),
                    "queued" if approved else None, job_id))
    return status


def pending_deliveries():
    with database() as db:
        return db.execute("""
            SELECT id, result, draft_digest, delivery_status, delivery_started_at
            FROM jobs WHERE status='approved'
            AND delivery_status IN ('queued','submitting','awaiting_receipt','uncertain')
            ORDER BY delivery_started_at NULLS FIRST LIMIT 12
        """).fetchall()


def transition_delivery(job_id, expected, state, receipt=None):
    with database() as db:
        return db.execute("""
            UPDATE jobs
            SET delivery_status=?, delivery_started_at=COALESCE(delivery_started_at,?),
                receipt=COALESCE(?, receipt)
            WHERE id=? AND status='approved' AND delivery_status=?
        """, (state, now(), canonical(receipt) if receipt else None, job_id, expected)).rowcount == 1
