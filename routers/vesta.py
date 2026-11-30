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

router = APIRouter(prefix="/api/v1/vesta", tags=["Vesta360 Spoke"])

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

def init_vesta_tables(database_url: Optional[str] = None):
    global _DATABASE_URL
    if database_url:
        _DATABASE_URL = database_url
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lip_vesta_devices (
                    device_id TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL REFERENCES lip_persons(person_id) ON DELETE CASCADE,
                    room TEXT NOT NULL,
                    sensor_type TEXT NOT NULL,
                    status TEXT DEFAULT 'online',
                    last_seen_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_vesta_devices_person ON lip_vesta_devices(person_id);")
        conn.commit()


def _score_severity(event_type: str, is_night: bool, metric_value: Optional[float]) -> str:
    et = event_type.lower().strip()
    if et in {"fall_detected", "sos_trigger", "smoke_alarm"}:
        return "critical"
    if et in {"prolonged_inactivity", "wandering_exit"} or (et == "door_open" and is_night):
        return "high"
    if et == "temperature_alert" and metric_value is not None and (metric_value < 16.0 or metric_value > 28.0):
        return "high"
    if et in {"night_movement", "bed_exit", "missed_routine"}:
        return "medium"
    return "info"


class VestaDeviceIn(BaseModel):
    device_id: str
    person_id: str
    room: str
    sensor_type: str


class VestaEventIn(BaseModel):
    person_id: str
    device_id: Optional[str] = None
    room: str
    event_type: str
    summary: str
    is_night: bool = False
    metric_value: Optional[float] = None
    payload: Dict[str, Any] = {}


@router.post("/devices")
def register_device(body: VestaDeviceIn):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM lip_persons WHERE person_id=%s", (body.person_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail=f"Unknown person_id: {body.person_id}")

            require_solid_consent(cur, body.person_id, "write:signals")
            cur.execute(
                """INSERT INTO lip_vesta_devices (device_id, person_id, room, sensor_type, last_seen_at)
                   VALUES (%s, %s, %s, %s, NOW())
                   ON CONFLICT (device_id) DO UPDATE SET
                     room=EXCLUDED.room,
                     sensor_type=EXCLUDED.sensor_type,
                     status='online',
                     last_seen_at=NOW()
                   RETURNING device_id, person_id, room, sensor_type, status, last_seen_at""",
                (body.device_id, body.person_id, body.room, body.sensor_type),
            )
            row = cur.fetchone()
        conn.commit()
    return row


@router.get("/persons/{person_id}/devices")
def list_person_devices(person_id: str):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT device_id, room, sensor_type, status, last_seen_at, created_at
                   FROM lip_vesta_devices
                   WHERE person_id=%s
                   ORDER BY room, device_id""",
                (person_id,),
            )
            return {"person_id": person_id, "devices": cur.fetchall()}


@router.post("/events")
def ingest_vesta_event(body: VestaEventIn):
    sid = f"sig_{uuid.uuid4().hex[:12]}"
    severity = _score_severity(body.event_type, body.is_night, body.metric_value)
    enriched_payload = {
        **body.payload,
        "device_id": body.device_id,
        "room": body.room,
        "is_night": body.is_night,
        "metric_value": body.metric_value,
    }
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM lip_persons WHERE person_id=%s", (body.person_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail=f"Unknown person_id: {body.person_id}")

            if body.device_id:
                cur.execute(
                    "UPDATE lip_vesta_devices SET last_seen_at=NOW(), status='online' WHERE device_id=%s AND person_id=%s",
                    (body.device_id, body.person_id),
                )

            require_solid_consent(cur, body.person_id, "write:signals")
            cur.execute(
                """INSERT INTO lip_signals (signal_id, person_id, source_client, signal_type, severity, summary, payload_json)
                   VALUES (%s, %s, 'vesta360', %s, %s, %s, %s::jsonb)
                   RETURNING signal_id, person_id, source_client, signal_type, severity, summary, payload_json, created_at""",
                (sid, body.person_id, body.event_type, severity, body.summary, json.dumps(enriched_payload)),
            )
            row = cur.fetchone()
        conn.commit()
    return row


@router.get("/persons/{person_id}/summary")
def get_vesta_summary(person_id: str, limit: int = 20):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT person_id, preferred_name FROM lip_persons WHERE person_id=%s", (person_id,))
            person = cur.fetchone()
            if not person:
                raise HTTPException(status_code=404, detail=f"Unknown person_id: {person_id}")

            cur.execute("SELECT device_id, room, sensor_type, status, last_seen_at FROM lip_vesta_devices WHERE person_id=%s", (person_id,))
            devices = cur.fetchall()

            cur.execute(
                """SELECT signal_id, signal_type, severity, summary, payload_json, created_at
                   FROM lip_signals
                   WHERE person_id=%s AND source_client='vesta360'
                   ORDER BY created_at DESC
                   LIMIT %s""",
                (person_id, limit),
            )
            events = cur.fetchall()
    return {"person": person, "device_count": len(devices), "devices": devices, "recent_events": events}