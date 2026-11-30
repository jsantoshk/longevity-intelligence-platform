import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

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

router = APIRouter(prefix="/api/v1/solid", tags=["Solid Pod Spoke"])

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

def init_solid_tables(database_url: Optional[str] = None):
    global _DATABASE_URL
    if database_url:
        _DATABASE_URL = database_url
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lip_solid_pods (
                    person_id TEXT PRIMARY KEY REFERENCES lip_persons(person_id) ON DELETE CASCADE,
                    solid_webid TEXT NOT NULL,
                    pod_base_url TEXT NOT NULL,
                    consent_scopes JSONB DEFAULT '["read:profile", "write:signals"]'::jsonb,
                    last_synced_at TIMESTAMPTZ,
                    last_export_jsonld JSONB DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
        conn.commit()


class SolidLinkIn(BaseModel):
    person_id: str
    solid_webid: str
    pod_base_url: str
    consent_scopes: List[str] = ["read:profile", "write:signals"]


class SolidIngestIn(BaseModel):
    signal_type: str = "solid_pod_update"
    severity: str = "info"
    summary: str
    resource_path: str = "/private/health/notes.ttl"
    payload: Dict[str, Any] = {}


@router.get("/pods")
def list_linked_pods():
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.person_id, p.preferred_name, s.solid_webid, s.pod_base_url,
                       s.consent_scopes, s.last_synced_at, s.created_at
                FROM lip_solid_pods s
                JOIN lip_persons p ON p.person_id = s.person_id
                ORDER BY s.created_at DESC
            """)
            return {"pods": cur.fetchall()}


@router.post("/link")
def link_solid_pod(body: SolidLinkIn):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT person_id FROM lip_persons WHERE person_id=%s", (body.person_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail=f"Unknown person_id: {body.person_id}")

            cur.execute(
                "UPDATE lip_persons SET solid_webid=%s WHERE person_id=%s",
                (body.solid_webid, body.person_id),
            )
            cur.execute(
                """INSERT INTO lip_solid_pods (person_id, solid_webid, pod_base_url, consent_scopes)
                   VALUES (%s, %s, %s, %s::jsonb)
                   ON CONFLICT (person_id) DO UPDATE SET
                     solid_webid=EXCLUDED.solid_webid,
                     pod_base_url=EXCLUDED.pod_base_url,
                     consent_scopes=EXCLUDED.consent_scopes
                   RETURNING person_id, solid_webid, pod_base_url, consent_scopes, last_synced_at""",
                (body.person_id, body.solid_webid, body.pod_base_url.rstrip("/"), json.dumps(body.consent_scopes)),
            )
            row = cur.fetchone()
        conn.commit()
    return row


@router.post("/persons/{person_id}/ingest")
def ingest_from_pod(person_id: str, body: SolidIngestIn):
    sid = f"sig_{uuid.uuid4().hex[:12]}"
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT solid_webid, pod_base_url FROM lip_solid_pods WHERE person_id=%s", (person_id,))
            pod = cur.fetchone()
            if not pod:
                raise HTTPException(status_code=404, detail=f"No Solid Pod linked for person_id: {person_id}")

            enriched_payload = {
                **body.payload,
                "solid_webid": pod["solid_webid"],
                "pod_resource": f"{pod['pod_base_url']}/{body.resource_path.lstrip('/')}",
            }
            cur.execute(
                """INSERT INTO lip_signals (signal_id, person_id, source_client, signal_type, severity, summary, payload_json)
                   VALUES (%s, %s, 'solid-pod', %s, %s, %s, %s::jsonb)
                   RETURNING signal_id, person_id, source_client, signal_type, severity, summary, payload_json, created_at""",
                (sid, person_id, body.signal_type, body.severity, body.summary, json.dumps(enriched_payload)),
            )
            row = cur.fetchone()
        conn.commit()
    return row


@router.get("/persons/{person_id}/export")
def export_person_jsonld(person_id: str, limit: int = 50):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT person_id, preferred_name, postcode, solid_webid, metadata_json FROM lip_persons WHERE person_id=%s", (person_id,))
            person = cur.fetchone()
            if not person:
                raise HTTPException(status_code=404, detail=f"Unknown person_id: {person_id}")

            cur.execute("SELECT solid_webid, pod_base_url, consent_scopes FROM lip_solid_pods WHERE person_id=%s", (person_id,))
            pod = cur.fetchone()
            if not pod:
                raise HTTPException(status_code=404, detail=f"No Solid Pod linked for person_id: {person_id}")

            cur.execute(
                """SELECT signal_id, source_client, signal_type, severity, summary, payload_json, created_at
                   FROM lip_signals
                   WHERE person_id=%s
                   ORDER BY created_at DESC
                   LIMIT %s""",
                (person_id, limit),
            )
            signals = cur.fetchall()

            exported_at = datetime.now(timezone.utc).isoformat()
            jsonld = {
                "@context": {
                    "schema": "https://schema.org/",
                    "lip": "https://vitai.lip/vocab#",
                    "solid": "http://www.w3.org/ns/solid/terms#",
                },
                "@id": pod["solid_webid"],
                "@type": "schema:Person",
                "schema:name": person["preferred_name"],
                "schema:postalCode": person["postcode"],
                "solid:storage": pod["pod_base_url"],
                "lip:personId": person["person_id"],
                "lip:consentScopes": pod["consent_scopes"],
                "lip:exportedAt": exported_at,
                "lip:signals": [
                    {
                        "@id": f"{pod['pod_base_url']}/lip/signals/{s['signal_id']}",
                        "@type": "lip:Signal",
                        "lip:sourceClient": s["source_client"],
                        "lip:signalType": s["signal_type"],
                        "lip:severity": s["severity"],
                        "schema:description": s["summary"],
                        "schema:dateCreated": s["created_at"].isoformat() if hasattr(s["created_at"], "isoformat") else str(s["created_at"]),
                        "lip:payload": s["payload_json"],
                    }
                    for s in signals
                ],
            }

            cur.execute(
                "UPDATE lip_solid_pods SET last_synced_at=NOW(), last_export_jsonld=%s::jsonb WHERE person_id=%s",
                (json.dumps(jsonld), person_id),
            )
        conn.commit()
    return jsonld