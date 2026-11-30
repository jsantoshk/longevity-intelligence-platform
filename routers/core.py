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

# --- Phase 7: Cross-Platform Proactive Brief ---

def _ensure_briefs_table(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lip_briefs (
            brief_id TEXT PRIMARY KEY,
            person_id TEXT NOT NULL REFERENCES lip_persons(person_id) ON DELETE CASCADE,
            risk_level TEXT NOT NULL,
            sources_used JSONB NOT NULL DEFAULT '[]'::jsonb,
            brief_json JSONB NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_lip_briefs_person ON lip_briefs(person_id, created_at DESC);")



def _synthesize_brief_with_llm(person, risk_level, signals, patterns, open_tasks, fallback_narrative, fallback_actions):
    """Call local Ollama /api/chat with keep_alive, JSON mode, and token cap for fast grounded briefs."""
    import os
    import urllib.request

    ollama_host = os.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
    model = os.getenv("LLM_MODEL") or os.getenv("OLLAMA_MODEL") or "gemma4:26b"

    if not os.getenv("LLM_MODEL") and not os.getenv("OLLAMA_MODEL"):
        try:
            with urllib.request.urlopen(f"{ollama_host}/api/tags", timeout=2) as r:
                tags = json.loads(r.read().decode("utf-8")).get("models", [])
                chat_models = [m["name"] for m in tags if "embed" not in m.get("name", "").lower()]
                if chat_models:
                    model = chat_models[0]
        except Exception:
            pass

    context = {
        "person": {
            "name": person.get("preferred_name"),
            "postcode": person.get("postcode"),
            "setting": (person.get("metadata_json") or {}).get("active_setting"),
            "district": (person.get("metadata_json") or {}).get("district"),
        },
        "overall_risk": risk_level,
        "correlated_patterns": patterns,
        "open_tasks": [
            {"title": t["title"], "priority": t["priority"], "assigned_to": t["assigned_to"], "due_date": t["due_date"]}
            for t in open_tasks[:6]
        ],
        "recent_signals": [
            {"spoke": s["source_client"], "type": s["signal_type"], "severity": s["severity"], "summary": s["summary"]}
            for s in signals[:12]
        ],
    }

    system_prompt = (
        "You are Vitai Core Intelligence (LIP), a non-diagnostic care-coordination assistant. "
        "Synthesize the provided multi-spoke data (Dementia360-EA, Vesta360 sensors, Senior Hub tasks/notes, Solid Pod) "
        "into a clear, detailed, practical brief for family carers and care coordinators. "
        "NEVER invent facts not present in the context. NEVER make clinical diagnoses. "
        "Return ONLY valid JSON with two keys: "
        '"narrative_brief" (string: 2 concise, informative paragraphs explaining the current situation, why the risk level is what it is, and how signals across spokes connect) and '
        '"recommended_actions" (array of 4-5 specific, actionable strings referencing actual rooms, hazards, tasks, and assignees).'
    )

    payload = {
        "model": model,
        "stream": False,
        "format": "json",
        "think": False,
        "keep_alive": "30m",
        "options": {"temperature": 0.2, "num_predict": 450},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(context, default=str)},
        ],
    }

    try:
        req = urllib.request.Request(
            f"{ollama_host}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["message"]["content"].strip()
        if "```" in content:
            content = content.split("```")[1]
            if content.lstrip().startswith("json"):
                content = content.lstrip()[4:]
        parsed = json.loads(content.strip())
        nar = parsed.get("narrative_brief")
        acts = parsed.get("recommended_actions")
        if isinstance(nar, str) and len(nar) > 40 and isinstance(acts, list) and acts:
            return nar.strip(), [str(a).strip() for a in acts[:6]], f"local/{model}"
    except Exception as exc:
        print(f"[LIP brief LLM fallback] {exc}")

    return fallback_narrative, fallback_actions, "rule-based-fallback"


@router.post("/persons/{person_id}/brief")
def generate_person_brief(person_id: str, limit: int = 25, force: bool = False):
    brief_id = f"brf_{uuid.uuid4().hex[:12]}"
    with _get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_briefs_table(cur)

            cur.execute(
                "SELECT person_id, preferred_name, postcode, solid_webid, metadata_json FROM lip_persons WHERE person_id=%s",
                (person_id,),
            )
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

            open_tasks = []
            try:
                cur.execute(
                    """SELECT task_id, title, assigned_to, priority, status, due_date
                       FROM lip_senior_hub_tasks
                       WHERE person_id=%s AND status != 'done'
                       ORDER BY created_at DESC""",
                    (person_id,),
                )
                open_tasks = cur.fetchall()
            except Exception:
                conn.rollback()

            sources_used = sorted({s["source_client"] for s in signals})
            severities = [s["severity"] for s in signals]

            if "critical" in severities:
                risk_level = "critical"
            elif "high" in severities:
                risk_level = "high"
            elif "medium" in severities:
                risk_level = "medium"
            else:
                risk_level = "low"

            # Cross-platform pattern detection
            patterns = []
            actions = []

            night_vesta = [
                s for s in signals
                if s["source_client"] == "vesta360"
                and ((s["payload_json"] or {}).get("is_night") or "night" in s["signal_type"])
            ]
            sleep_notes = [
                s for s in signals
                if s["source_client"] == "senior-hub"
                and ("sleep" in s["signal_type"] or "disoriented" in s["summary"].lower() or "light" in s["summary"].lower())
            ]
            ea_hazards = [
                s for s in signals
                if s["source_client"] == "dementia360-ea"
            ]
            solid_consent = [
                s for s in signals
                if s["source_client"] == "solid-pod"
            ]

            if night_vesta and sleep_notes:
                patterns.append({
                    "pattern": "night_time_wandering_and_disorientation",
                    "confidence": "high",
                    "spokes": ["vesta360", "senior-hub"],
                    "evidence": [night_vesta[0]["summary"], sleep_notes[0]["summary"]],
                })
                actions.append("Prioritize hallway lighting & night-time orientation cues; review door sensor alert thresholds.")

            if ea_hazards:
                patterns.append({
                    "pattern": "environmental_assessment_risk",
                    "confidence": "high",
                    "spokes": ["dementia360-ea"],
                    "evidence": [h["summary"] for h in ea_hazards[:2]],
                })
                actions.append("Address flagged Dementia360-EA environmental hazards before next routine review.")

            if open_tasks:
                high_tasks = [t for t in open_tasks if t["priority"] == "high"]
                if high_tasks:
                    actions.append(
                        f"Follow up on {len(high_tasks)} open high-priority Senior Hub task(s): "
                        + ", ".join(t["title"] for t in high_tasks[:3])
                    )

            if solid_consent or person.get("solid_webid"):
                actions.append("Share updated brief with authorized care team via linked Solid Pod consent scopes.")

            if not actions:
                actions.append("Continue routine monitoring across connected spokes.")

            name = person["preferred_name"]
            narrative = (
                f"Proactive Brief for {name} ({person_id}, {person['postcode']}): "
                f"Overall risk is {risk_level.upper()} based on {len(signals)} signal(s) across "
                f"{', '.join(sources_used) if sources_used else 'no active spokes'}. "
                + (
                    f"Detected {len(patterns)} cross-platform pattern(s) requiring attention. "
                    if patterns else "No acute cross-platform risk clusters detected. "
                )
                + f"There are {len(open_tasks)} open care task(s)."
            )

            import hashlib
            ctx_fingerprint = json.dumps({
                "signals": [(s.get("signal_id"), s.get("severity")) for s in signals],
                "tasks": [(t.get("task_id"), t.get("status"), t.get("priority")) for t in open_tasks],
                "risk": risk_level,
            }, sort_keys=True, default=str)
            context_hash = hashlib.sha256(ctx_fingerprint.encode("utf-8")).hexdigest()[:16]

            if not force:
                cur.execute(
                    """SELECT brief_json, created_at FROM lip_briefs
                       WHERE person_id = %s
                       ORDER BY created_at DESC LIMIT 1""",
                    (person_id,),
                )
                latest = cur.fetchone()
                if latest and (latest.get("brief_json") or {}).get("context_hash") == context_hash:
                    cached = dict(latest["brief_json"])
                    cached["cache_hit"] = True
                    cached["created_at"] = (
                        latest["created_at"].isoformat()
                        if hasattr(latest["created_at"], "isoformat")
                        else str(latest["created_at"])
                    )
                    return cached

            narrative, actions, synthesis_engine = _synthesize_brief_with_llm(
                person, risk_level, signals, patterns, open_tasks, narrative, actions
            )

            brief_payload = {
                "brief_id": brief_id,
                "context_hash": context_hash,
                "cache_hit": False,
                "person": person,
                "risk_level": risk_level,
                "synthesis_engine": synthesis_engine,
                "signal_count": len(signals),
                "sources_used": sources_used,
                "correlated_patterns": patterns,
                "open_tasks": open_tasks,
                "recommended_actions": actions,
                "narrative_brief": narrative,
                "guardrails": {
                    "non_diagnostic": True,
                    "notice": "Decision-support brief only; not a clinical diagnosis. Escalate urgent safety or medical concerns to a qualified clinician or emergency services.",
                    "solid_pod_linked": bool(person.get("solid_webid")),
                },
            }

            cur.execute(
                """INSERT INTO lip_briefs (brief_id, person_id, risk_level, sources_used, brief_json)
                   VALUES (%s, %s, %s, %s::jsonb, %s::jsonb)
                   RETURNING created_at""",
                (brief_id, person_id, risk_level, json.dumps(sources_used), json.dumps(brief_payload)),
            )
            created_row = cur.fetchone()
            brief_payload["created_at"] = (
                created_row["created_at"].isoformat()
                if hasattr(created_row["created_at"], "isoformat")
                else str(created_row["created_at"])
            )
        conn.commit()
    return brief_payload


@router.get("/persons/{person_id}/briefs")
def list_person_briefs(person_id: str, limit: int = 10):
    with _get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_briefs_table(cur)
            cur.execute(
                """SELECT brief_id, person_id, risk_level, sources_used, brief_json, created_at
                   FROM lip_briefs
                   WHERE person_id=%s
                   ORDER BY created_at DESC
                   LIMIT %s""",
                (person_id, limit),
            )
            rows = cur.fetchall()
        conn.commit()
    return {"person_id": person_id, "brief_count": len(rows), "briefs": rows}
