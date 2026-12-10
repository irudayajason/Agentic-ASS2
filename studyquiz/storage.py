import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from .models import Decision, Generation, StoredGeneration, normalize_recipients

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
            CREATE TABLE IF NOT EXISTS email_deliveries (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(id),
                sender TEXT NOT NULL,
                recipient TEXT NOT NULL,
                delivery_status TEXT NOT NULL,
                delivery_started_at TEXT,
                receipt TEXT,
                UNIQUE (job_id, recipient)
            );
            CREATE INDEX IF NOT EXISTS pending_email_deliveries
            ON email_deliveries(delivery_status, delivery_started_at);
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
        deliveries = db.execute("""
            SELECT sender,recipient,delivery_status,receipt
            FROM email_deliveries WHERE job_id=? ORDER BY rowid
        """, (job_id,)).fetchall()
    if row is None:
        raise KeyError(job_id)
    delivery_items = [{**dict(item), "receipt": json.loads(item["receipt"]) if item["receipt"] else None}
                      for item in deliveries]
    return {
        "id": row["id"], "status": row["status"], "submitted_at": row["submitted_at"],
        "draft_digest": row["draft_digest"], "delivery_status": row["delivery_status"],
        "phase": row["phase"], "topic": row["topic"],
        **{key: json.loads(row[key]) if row[key] else None for key in ("result", "decision")},
        "deliveries": delivery_items,
        "receipt": delivery_items[0]["receipt"] if len(delivery_items) == 1 else
                   json.loads(row["receipt"]) if row["receipt"] else None,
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
            same_decision = all(previous.get(key) == value for key, value in record.items()
                                if key != "recipients")
            same_recipients = not record["recipients"] or previous.get("recipients") == record["recipients"]
            if same_decision and same_recipients:
                return row["status"]
        if row["status"] != "awaiting_teacher" or decision.draft_digest != row["draft_digest"]:
            raise ValueError("This exact draft is not awaiting a teacher decision.")
        approved = decision.decision == "approve"
        status = "approved" if approved else "rejected"
        if approved:
            default_inbox = os.getenv("MAIL_TO", "").strip()
            recipients = normalize_recipients(record["recipients"] or ([default_inbox] if default_inbox else []))
            if not recipients:
                raise ValueError("Enter at least one email recipient.")
            try:
                sender = normalize_recipients([os.getenv("MAIL_FROM", "")])[0]
            except ValueError as exc:
                raise ValueError("Configure a valid MAIL_FROM address for the sender.") from exc
            record["recipients"] = recipients
            db.executemany("""
                INSERT INTO email_deliveries (id,job_id,sender,recipient,delivery_status)
                VALUES (?,?,?,?,'queued')
            """, [(str(uuid4()), job_id, sender, recipient) for recipient in recipients])
        else:
            record["recipients"] = []
        db.execute("UPDATE jobs SET status=?,decision=?,delivery_status=? WHERE id=?",
                   (status, canonical({**record, "decided_at": now()}),
                    "queued" if approved else None, job_id))
    return status


def pending_deliveries():
    with database() as db:
        return db.execute("""
            SELECT j.id, j.result, j.draft_digest, e.id AS target_id, e.sender, e.recipient,
                   e.delivery_status, e.delivery_started_at
            FROM email_deliveries AS e JOIN jobs AS j ON j.id=e.job_id
            WHERE j.status='approved'
            AND e.delivery_status IN ('queued','submitting','awaiting_receipt','uncertain')
            UNION ALL
            SELECT j.id, j.result, j.draft_digest, NULL, NULL, NULL,
                   j.delivery_status, j.delivery_started_at
            FROM jobs AS j WHERE j.status='approved'
            AND j.delivery_status IN ('queued','submitting','awaiting_receipt','uncertain')
            AND NOT EXISTS (SELECT 1 FROM email_deliveries WHERE job_id=j.id)
            ORDER BY delivery_started_at NULLS FIRST LIMIT 12
        """).fetchall()


def transition_delivery(job_id, expected, state, receipt=None, *, target_id=None):
    with database() as db:
        params = (state, now(), canonical(receipt) if receipt else None)
        if target_id is None:
            return db.execute("""
                UPDATE jobs
                SET delivery_status=?, delivery_started_at=COALESCE(delivery_started_at,?),
                    receipt=COALESCE(?, receipt)
                WHERE id=? AND status='approved' AND delivery_status=?
            """, (*params, job_id, expected)).rowcount == 1

        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("""
            UPDATE email_deliveries
            SET delivery_status=?, delivery_started_at=COALESCE(delivery_started_at,?),
                receipt=COALESCE(?, receipt)
            WHERE id=? AND job_id=? AND delivery_status=?
        """, (*params, target_id, job_id, expected)).rowcount
        if not changed:
            return False
        states = {row["delivery_status"] for row in db.execute(
            "SELECT delivery_status FROM email_deliveries WHERE job_id=?", (job_id,),
        )}
        if states == {"verified"}:
            summary = "verified"
        elif states & {"queued", "submitting", "awaiting_receipt", "uncertain"}:
            summary = "awaiting_receipt"
        elif "needs_delivery_review" in states:
            summary = "needs_delivery_review"
        else:
            summary = "sent_unverified"
        db.execute("UPDATE jobs SET delivery_status=? WHERE id=?", (summary, job_id))
        return True
