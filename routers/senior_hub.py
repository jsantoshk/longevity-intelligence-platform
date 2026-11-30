import json
import os
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

try:
    import psycopg
    from psycopg.rows import dict_row
    _PG_DRIVER = "psycopg3"
except ImportError:
    import psycopg2
    import psycopg2.extras
    _PG_DRIVER = "psycopg2"

router = APIRouter(prefix="/api/v1/senior-hub", tags=["Senior Hub Spoke"])

_DATABASE_URL: Optional[str] = None


def _get_conn():
    dsn = _DATABASE_URL or os.environ.get("DATABASE_URL") or os.environ.get("LIP_DATABASE_URL") or "postgresql://localhost/lip"
    if _PG_DRIVER == "psycopg3":
        return psycopg.connect(dsn, row_factory=dict_row)
    return psycopg2.connect(dsn, cursor_factory=psycopg2.extras.RealDictCursor)



def require_solid_consent(cur, person_id: str, required_scope: str) -> None:
    """Enforce Solid Pod consent scopes when a pod is linked for person_id.
    Scopes follow '<action>:<resource>' (e.g., 'read:signals', 'write:signals', 'write:tasks', 'read:briefs').
    A wildcard scope '*' or '<action>:*' also satisfies the check.
    """
    cur.execute("SELECT consent_scopes FROM lip_solid_pods WHERE person_id = %s", (person_id,))
    row = cur.fetchone()
    if not row:
        return
    raw_scopes = row.get("consent_scopes") if isinstance(row, dict) else row[0]
    if isinstance(raw_scopes, str):
        try:
            scopes = json.loads(raw_scopes)
        except Exception:
            scopes = []
    else:
        scopes = list(raw_scopes or [])

    if "*" in scopes or required_scope in scopes:
        return
    action = required_scope.split(":", 1)[0] if ":" in required_scope else required_scope
    if f"{action}:*" in scopes:
        return

    raise HTTPException(
        status_code=403,
        detail={
            "error": "solid_pod_consent_denied",
            "person_id": person_id,
            "required_scope": required_scope,
            "granted_scopes": scopes,
        },
    )

def init_senior_hub_tables(database_url: Optional[str] = None):
    global _DATABASE_URL
    if database_url:
        _DATABASE_URL = database_url
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lip_senior_hub_tasks (
                    task_id TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL REFERENCES lip_persons(person_id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    assigned_to TEXT DEFAULT '',
                    priority TEXT DEFAULT 'medium',
                    status TEXT DEFAULT 'open',
                    due_date TEXT DEFAULT '',
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_sh_tasks_person ON lip_senior_hub_tasks(person_id, status);")
        conn.commit()


class CarerNoteIn(BaseModel):
    person_id: str
    author: str
    category: str = "observation"
    severity: str = "info"
    summary: str
    payload: Dict[str, Any] = {}


class CareTaskIn(BaseModel):
    person_id: str
    title: str
    assigned_to: str = ""
    priority: str = "medium"
    due_date: str = ""


class CareTaskUpdateIn(BaseModel):
    status: str


@router.post("/notes")
def add_carer_note(body: CarerNoteIn):
    sid = f"sig_{uuid.uuid4().hex[:12]}"
    enriched_payload = {
        **body.payload,
        "author": body.author,
        "category": body.category,
    }
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM lip_persons WHERE person_id=%s", (body.person_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail=f"Unknown person_id: {body.person_id}")

            require_solid_consent(cur, body.person_id, "write:signals")
            cur.execute(
                """INSERT INTO lip_signals (signal_id, person_id, source_client, signal_type, severity, summary, payload_json)
                   VALUES (%s, %s, 'senior-hub', %s, %s, %s, %s::jsonb)
                   RETURNING signal_id, person_id, source_client, signal_type, severity, summary, payload_json, created_at""",
                (sid, body.person_id, f"carer_{body.category}", body.severity, body.summary, json.dumps(enriched_payload)),
            )
            row = cur.fetchone()
        conn.commit()
    return row


@router.post("/tasks")
def create_care_task(body: CareTaskIn):
    tid = f"tsk_{uuid.uuid4().hex[:12]}"
    sid = f"sig_{uuid.uuid4().hex[:12]}"
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM lip_persons WHERE person_id=%s", (body.person_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail=f"Unknown person_id: {body.person_id}")

            require_solid_consent(cur, body.person_id, "write:tasks")
            cur.execute(
                """INSERT INTO lip_senior_hub_tasks (task_id, person_id, title, assigned_to, priority, due_date)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   RETURNING task_id, person_id, title, assigned_to, priority, status, due_date, created_at""",
                (tid, body.person_id, body.title, body.assigned_to, body.priority, body.due_date),
            )
            task = cur.fetchone()

            cur.execute(
                """INSERT INTO lip_signals (signal_id, person_id, source_client, signal_type, severity, summary, payload_json)
                   VALUES (%s, %s, 'senior-hub', 'care_task_created', %s, %s, %s::jsonb)""",
                (
                    sid,
                    body.person_id,
                    (body.priority or "medium").lower(),
                    f"Care task created: {body.title} (assigned to {body.assigned_to or 'unassigned'})",
                    json.dumps({"task_id": tid, "assigned_to": body.assigned_to, "priority": body.priority, "due_date": body.due_date}),
                ),
            )
        conn.commit()
    return task


@router.patch("/tasks/{task_id}")
def update_care_task(task_id: str, body: CareTaskUpdateIn):
    if body.status not in {"open", "in_progress", "done"}:
        raise HTTPException(status_code=400, detail="status must be one of: open, in_progress, done")
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE lip_senior_hub_tasks
                   SET status=%s, updated_at=NOW()
                   WHERE task_id=%s
                   RETURNING task_id, person_id, title, assigned_to, priority, status, due_date, updated_at""",
                (body.status, task_id),
            )
            task = cur.fetchone()
            if not task:
                raise HTTPException(status_code=404, detail=f"Unknown task_id: {task_id}")

            if body.status == "done":
                cur.execute(
                    """INSERT INTO lip_signals (signal_id, person_id, source_client, signal_type, severity, summary, payload_json)
                       VALUES (%s, %s, 'senior-hub', 'care_task_completed', 'info', %s, %s::jsonb)""",
                    (
                        f"sig_{uuid.uuid4().hex[:12]}",
                        task["person_id"],
                        f"Care task completed: {task['title']}",
                        json.dumps({"task_id": task_id, "assigned_to": task["assigned_to"]}),
                    ),
                )
        conn.commit()
    return task


@router.get("/persons/{person_id}/board")
def get_care_board(person_id: str, limit: int = 20):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT person_id, preferred_name FROM lip_persons WHERE person_id=%s", (person_id,))
            person = cur.fetchone()
            if not person:
                raise HTTPException(status_code=404, detail=f"Unknown person_id: {person_id}")

            cur.execute(
                """SELECT task_id, title, assigned_to, priority, status, due_date, created_at, updated_at
                   FROM lip_senior_hub_tasks
                   WHERE person_id=%s
                   ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'in_progress' THEN 1 ELSE 2 END, created_at DESC""",
                (person_id,),
            )
            tasks = cur.fetchall()

            cur.execute(
                """SELECT signal_id, signal_type, severity, summary, payload_json, created_at
                   FROM lip_signals
                   WHERE person_id=%s AND source_client='senior-hub'
                   ORDER BY created_at DESC
                   LIMIT %s""",
                (person_id, limit),
            )
            notes = cur.fetchall()
    return {"person": person, "task_count": len(tasks), "tasks": tasks, "recent_activity": notes}