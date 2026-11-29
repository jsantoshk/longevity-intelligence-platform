import json
import os
import secrets
import uuid
from typing import Any, Dict

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

try:
    import psycopg
    from psycopg.rows import dict_row
    _PG_DRIVER = "psycopg3"
except ImportError:
    import psycopg2
    import psycopg2.extras
    _PG_DRIVER = "psycopg2"

router = APIRouter(prefix="/api/v1/core", tags=["LIP Core Hub"])

DEFAULT_CLIENTS = [
    ("dementia360-ea", "Dementia360-EA", "Environmental assessment & home safety spoke"),
    ("vesta360", "Vesta360", "Ambient sensing & home monitoring spoke"),
    ("senior-hub", "Senior Hub", "Care coordination & family/carer notes spoke"),
    ("solid-pod", "Solid Pod", "Decentralized personal data & WebID identity spoke"),
]


_DATABASE_URL = None

def _get_conn():
    dsn = _DATABASE_URL or os.environ.get("DATABASE_URL") or os.environ.get("LIP_DATABASE_URL") or "postgresql://localhost/lip"
    if _PG_DRIVER == "psycopg3":
        return psycopg.connect(dsn, row_factory=dict_row)
    return psycopg2.connect(dsn, cursor_factory=psycopg2.extras.RealDictCursor)


def init_core_tables(database_url: str = None):
    global _DATABASE_URL
    if database_url:
        _DATABASE_URL = database_url
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lip_clients (
                    client_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    api_key TEXT NOT NULL,
                    active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lip_persons (
                    person_id TEXT PRIMARY KEY,
                    preferred_name TEXT NOT NULL,
                    postcode TEXT DEFAULT '',
                    solid_webid TEXT DEFAULT '',
                    metadata_json JSONB DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lip_signals (
                    signal_id TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL REFERENCES lip_persons(person_id) ON DELETE CASCADE,
                    source_client TEXT NOT NULL REFERENCES lip_clients(client_id),
                    signal_type TEXT NOT NULL,
                    severity TEXT DEFAULT 'info',
                    summary TEXT NOT NULL,
                    payload_json JSONB DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_lip_signals_person ON lip_signals(person_id, created_at DESC);")

            for cid, name, desc in DEFAULT_CLIENTS:
                cur.execute(
                    """INSERT INTO lip_clients (client_id, name, description, api_key)
                       VALUES (%s, %s, %s, %s)
                       ON CONFLICT (client_id) DO NOTHING""",
                    (cid, name, desc, f"lip_{cid}_{secrets.token_hex(8)}"),
                )
        conn.commit()


class ClientIn(BaseModel):
    client_id: str
    name: str
    description: str = ""


class PersonIn(BaseModel):
    preferred_name: str
    postcode: str = ""
    solid_webid: str = ""
    metadata: Dict[str, Any] = {}


class SignalIn(BaseModel):
    person_id: str
    signal_type: str
    severity: str = "info"
    summary: str
    payload: Dict[str, Any] = {}


@router.get("/clients")
def list_clients():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT client_id, name, description, active, created_at FROM lip_clients ORDER BY client_id")
            return {"clients": cur.fetchall()}


@router.post("/clients")
def register_client(body: ClientIn):
    api_key = f"lip_{body.client_id}_{secrets.token_hex(12)}"
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO lip_clients (client_id, name, description, api_key)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (client_id) DO UPDATE SET name=EXCLUDED.name, description=EXCLUDED.description
                   RETURNING client_id, name, description, api_key, active""",
                (body.client_id, body.name, body.description, api_key),
            )
            row = cur.fetchone()
        conn.commit()
    return row


@router.get("/persons")
def list_persons():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT person_id, preferred_name, postcode, solid_webid, metadata_json, created_at FROM lip_persons ORDER BY created_at DESC")
            return {"persons": cur.fetchall()}


@router.post("/persons")
def create_person(body: PersonIn):
    pid = f"per_{uuid.uuid4().hex[:12]}"
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO lip_persons (person_id, preferred_name, postcode, solid_webid, metadata_json)
                   VALUES (%s, %s, %s, %s, %s::jsonb)
                   RETURNING person_id, preferred_name, postcode, solid_webid, metadata_json, created_at""",
                (pid, body.preferred_name, body.postcode, body.solid_webid, json.dumps(body.metadata)),
            )
            row = cur.fetchone()
        conn.commit()
    return row


@router.post("/signals")
def ingest_signal(body: SignalIn, x_lip_client: str = Header(default="dementia360-ea")):
    sid = f"sig_{uuid.uuid4().hex[:12]}"
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM lip_clients WHERE client_id=%s AND active=TRUE", (x_lip_client,))
            if not cur.fetchone():
                raise HTTPException(status_code=403, detail=f"Unregistered or inactive X-LIP-Client: {x_lip_client}")
            cur.execute("SELECT 1 FROM lip_persons WHERE person_id=%s", (body.person_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail=f"Unknown person_id: {body.person_id}")
            cur.execute(
                """INSERT INTO lip_signals (signal_id, person_id, source_client, signal_type, severity, summary, payload_json)
                   VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                   RETURNING signal_id, person_id, source_client, signal_type, severity, summary, payload_json, created_at""",
                (sid, body.person_id, x_lip_client, body.signal_type, body.severity, body.summary, json.dumps(body.payload)),
            )
            row = cur.fetchone()
        conn.commit()
    return row


@router.get("/persons/{person_id}/timeline")
def get_person_timeline(person_id: str, limit: int = 50):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT person_id, preferred_name, postcode, solid_webid, metadata_json FROM lip_persons WHERE person_id=%s", (person_id,))
            person = cur.fetchone()
            if not person:
                raise HTTPException(status_code=404, detail=f"Unknown person_id: {person_id}")
            cur.execute(
                """SELECT signal_id, source_client, signal_type, severity, summary, payload_json, created_at
                   FROM lip_signals
                   WHERE person_id=%s
                   ORDER BY created_at DESC
                   LIMIT %s""",
                (person_id, limit),
            )
            signals = cur.fetchall()
    return {"person": person, "signal_count": len(signals), "timeline": signals}