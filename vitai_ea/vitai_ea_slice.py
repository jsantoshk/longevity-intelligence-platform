import os
import re
import json
import sqlite3
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "vitai_ea.db"
PORT = 8001

SEED_PROFILES = [
    ("dementia", "Arthur", "RG40 3AB", "Wokingham / Finchampstead", "Care Home"),
    ("solo", "Maya", "GU15 2CD", "Camberley", "Housing"),
    ("discharge", "Eleanor", "RG41 1EF", "Wokingham West", "Housing"),
    ("isolation", "Samuel", "RG12 8GH", "Bracknell", "Garden"),
    ("mci", "Clara", "SL6 4JK", "Maidenhead", "Health Centre"),
]

SEED_POSTCODES = [
    ("RG40 3AB", "Wokingham / Finchampstead", json.dumps([
        {"type": "Council Grant", "name": "Wokingham Borough Council Safe-Home Lighting & Assisted Bin Grant", "detail": "Funds hallway dusk-to-dawn lighting and home safety adjustments."},
        {"type": "Community", "name": "Finchampstead Memory Cafe (0.6 miles)", "detail": "Thursdays 2:00 PM — peer social club for residents and carers."},
        {"type": "Pharmacy", "name": "Local Community Pharmacy Sleep & Medication Review", "detail": "Free evening medication and sleep-rhythm check."}
    ]), "Quiet semi-rural lane; low street lighting after 21:00."),
    ("GU15 2CD", "Camberley", json.dumps([
        {"type": "Utility Support", "name": "NHS & Utility Priority Services Register", "detail": "Free priority support during power, water, or heatwave events."},
        {"type": "Council Grant", "name": "Surrey Warm & Cool Homes Energy Grant", "detail": "Funding for blinds, ventilation, and thermal comfort upgrades."},
        {"type": "Community", "name": "Camberley Hydration & Summer Wellness Check-In", "detail": "Optional local wellness call service during warm spells."}
    ]), "South-facing urban apartment block; elevated afternoon heat retention."),
    ("RG41 1EF", "Wokingham West", json.dumps([
        {"type": "Home Adaptation", "name": "Volunteer Handrail & Night-Sensor Fitting Scheme", "detail": "Installs high-contrast handrails and extended bathroom light timers."},
        {"type": "NHS Clinic", "name": "NHS Steady Steps Fall-Prevention & Balance Clinic (1.1 miles)", "detail": "Post-discharge mobility and gait reassessment."},
        {"type": "Pharmacy", "name": "Pharmacist Evening Diuretic Timing Review", "detail": "Helps reduce nighttime bathroom trips."}
    ]), "Two-storey residential street; GP surgery 0.8 miles away."),
    ("RG12 8GH", "Bracknell", json.dumps([
        {"type": "Community", "name": "Bracknell Community Garden & Local History Tea Club (0.4 miles)", "detail": "Step-free community garden group."},
        {"type": "Transport", "name": "Keep Mobile Community Dial-a-Ride Minibus", "detail": "Door-to-door accessible local transport."},
        {"type": "Befriending", "name": "Age Concern Shared-Interest Volunteer Match", "detail": "Pairs residents with a local companion."}
    ]), "Good daytime bus link; quiet cul-de-sac."),
    ("SL6 4JK", "Maidenhead", json.dumps([
        {"type": "Pharmacy", "name": "Local Pharmacy Blister-Pack & Morning Sync (300m)", "detail": "Simplifies daily medication visibility and routine."},
        {"type": "NHS Clinic", "name": "Community Nurse Blood-Pressure & Anticoagulant Drop-In", "detail": "Low-clutter local clinical check-in."},
        {"type": "Community", "name": "Maidenhead Library Digital Companion & Memory Corner", "detail": "Quiet, dementia-friendly community space."}
    ]), "Town-centre residential zone; pharmacy within 300m."),
]

import uuid as _uuid
import psycopg
from psycopg.rows import dict_row as _dict_row

_PG_DSN = os.environ.get("DATABASE_URL") or os.environ.get("LIP_DATABASE_URL") or ""


def set_database_url(dsn: str):
    global _PG_DSN
    if dsn:
        _PG_DSN = dsn


def _translate_sql(sql: str) -> str:
    s = sql.replace("?", "%s")
    s = re.sub(r"\bprofiles\b", "ea_ui_profiles", s)
    s = re.sub(r"\bpostcode_resources\b", "ea_postcode_resources", s)
    s = re.sub(r"\bea_responses\b", "ea_ui_responses", s)
    s = re.sub(r"\bevent_logs\b", "ea_event_logs", s)
    s = re.sub(r"\bapp_state\b", "ea_app_state", s)
    if "INSERT OR IGNORE INTO ea_ui_profiles" in s:
        s = s.replace("INSERT OR IGNORE INTO", "INSERT INTO") + " ON CONFLICT (profile_key) DO NOTHING"
    elif "INSERT OR REPLACE INTO ea_postcode_resources" in s:
        s = s.replace("INSERT OR REPLACE INTO", "INSERT INTO") + (
            " ON CONFLICT (postcode) DO UPDATE SET "
            "district=EXCLUDED.district, resources_json=EXCLUDED.resources_json, env_note=EXCLUDED.env_note"
        )
    elif "INSERT OR REPLACE INTO ea_app_state" in s:
        s = s.replace("INSERT OR REPLACE INTO", "INSERT INTO") + (
            " ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value"
        )
    elif "INSERT OR REPLACE INTO ea_ui_responses" in s:
        s = s.replace("INSERT OR REPLACE INTO", "INSERT INTO") + (
            " ON CONFLICT (profile_key, setting, item_code) DO UPDATE SET "
            "score=EXCLUDED.score, note=EXCLUDED.note"
        )
    return s


class _PgConn:
    def __init__(self):
        self._conn = psycopg.connect(_PG_DSN, row_factory=_dict_row)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self._conn.commit()
        else:
            self._conn.rollback()
        self._conn.close()

    def execute(self, sql: str, params=()):
        cur = self._conn.cursor()
        pg_sql = _translate_sql(sql)
        cur.execute(pg_sql, params)
        # Mirror Dementia360-EA event logs into LIP Core lip_signals
        if "INSERT INTO ea_event_logs" in pg_sql and len(params) >= 3:
            try:
                _pid = f"ea_{params[1]}"
                cur.execute(
                    """INSERT INTO lip_signals (signal_id, person_id, source_client, signal_type, severity, summary, payload_json)
                       VALUES (%s, %s, 'dementia360-ea', 'ea_event', 'info', %s, '{}'::jsonb)
                       ON CONFLICT DO NOTHING""",
                    (f"sig_{_uuid.uuid4().hex[:12]}", _pid, str(params[2])),
                )
            except Exception:
                pass
        return cur

    def executemany(self, sql: str, seq):
        cur = self._conn.cursor()
        cur.executemany(_translate_sql(sql), seq)
        return cur

    def executescript(self, _script: str):
        cur = self._conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ea_ui_profiles (
                profile_key TEXT PRIMARY KEY,
                preferred_name TEXT NOT NULL,
                postcode TEXT NOT NULL,
                district TEXT NOT NULL,
                active_setting TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ea_postcode_resources (
                postcode TEXT PRIMARY KEY,
                district TEXT NOT NULL,
                resources_json TEXT NOT NULL,
                env_note TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ea_ui_responses (
                profile_key TEXT NOT NULL,
                setting TEXT NOT NULL,
                item_code TEXT NOT NULL,
                score INTEGER CHECK (score BETWEEN 1 AND 5 OR score IS NULL),
                note TEXT DEFAULT '',
                PRIMARY KEY (profile_key, setting, item_code)
            );
            CREATE TABLE IF NOT EXISTS ea_event_logs (
                id SERIAL PRIMARY KEY,
                timestamp TEXT NOT NULL,
                profile_key TEXT NOT NULL,
                summary TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ea_app_state (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        """)
        return cur

    def commit(self):
        self._conn.commit()


def get_db():
    return _PgConn()

def now_hms():
    return datetime.now(timezone.utc).strftime("%H:%M:%S")

def log_event(conn, profile_key, summary):
    conn.execute(
        "INSERT INTO event_logs (timestamp, profile_key, summary) VALUES (?, ?, ?)",
        (now_hms(), profile_key, summary)
    )

def init_db():
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS profiles (
                profile_key TEXT PRIMARY KEY,
                preferred_name TEXT NOT NULL,
                postcode TEXT NOT NULL,
                district TEXT NOT NULL,
                active_setting TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS postcode_resources (
                postcode TEXT PRIMARY KEY,
                district TEXT NOT NULL,
                resources_json TEXT NOT NULL,
                env_note TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ea_questions (
                setting TEXT NOT NULL,
                item_code TEXT NOT NULL,
                criterion_num INTEGER NOT NULL,
                criterion_section TEXT NOT NULL,
                question_text TEXT NOT NULL,
                rationale TEXT,
                PRIMARY KEY (setting, item_code)
            );
            CREATE TABLE IF NOT EXISTS ea_responses (
                profile_key TEXT NOT NULL,
                setting TEXT NOT NULL,
                item_code TEXT NOT NULL,
                score INTEGER CHECK (score BETWEEN 1 AND 5 OR score IS NULL),
                note TEXT DEFAULT '',
                PRIMARY KEY (profile_key, setting, item_code)
            );
            CREATE TABLE IF NOT EXISTS event_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                profile_key TEXT NOT NULL,
                summary TEXT NOT NULL
            );
        """)
        conn.executemany("INSERT OR IGNORE INTO profiles VALUES (?, ?, ?, ?, ?)", SEED_PROFILES)
        conn.executemany("INSERT OR REPLACE INTO postcode_resources VALUES (?, ?, ?, ?)", SEED_POSTCODES)
        for pk, pname, pcode, dist, aset in SEED_PROFILES:
            conn._conn.cursor().execute(
                """INSERT INTO lip_persons (person_id, preferred_name, postcode, metadata_json)
                   VALUES (%s, %s, %s, %s::jsonb)
                   ON CONFLICT (person_id) DO NOTHING""",
                (f"ea_{pk}", pname, pcode, json.dumps({"district": dist, "active_setting": aset, "source": "dementia360-ea"})),
            )

def get_profiles():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM profiles ORDER BY preferred_name").fetchall()
        settings = conn.execute(
            "SELECT setting, COUNT(*) as count FROM ea_questions GROUP BY setting ORDER BY setting"
        ).fetchall()
        return {
            "profiles": [dict(r) for r in rows],
            "settings": [dict(s) for s in settings]
        }


import os
import urllib.request
from urllib.parse import urlencode

LIP_API_BASE = os.environ.get("LIP_API_BASE", "http://127.0.0.1:8000").rstrip("/")


def _lip_request(method, path, payload=None, timeout=45):
    url = f"{LIP_API_BASE}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_or_create_lip_assessment(conn, profile_key, setting):
    state_key = f"lip_aid:{profile_key}:{setting}"
    row = conn.execute("SELECT value FROM app_state WHERE key=?", (state_key,)).fetchone()
    if row and row["value"]:
        return row["value"]
    prof = conn.execute("SELECT preferred_name, postcode FROM profiles WHERE profile_key=?", (profile_key,)).fetchone()
    res = _lip_request(
        "POST",
        "/api/ea/assessments",
        {
            "setting": setting,
            "resident_ref": prof["preferred_name"] if prof else profile_key,
            "space_label": f"{setting} ({prof['postcode']})" if prof else setting,
        },
        timeout=10,
    )
    aid = res["assessment_id"]
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (state_key, aid),
    )
    return aid


def _sync_responses_to_lip(conn, profile_key, setting, responses):
    try:
        aid = _get_or_create_lip_assessment(conn, profile_key, setting)
        _lip_request(
            "PUT",
            f"/api/ea/assessments/{aid}/responses",
            {
                "responses": [
                    {
                        "item_code": r["item_code"],
                        "score": r.get("score"),
                        "note": r.get("note", ""),
                    }
                    for r in responses
                ]
            },
            timeout=10,
        )
        return aid
    except Exception:
        return None


def _apply_lip_plan(plan, profile_key, setting):
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT value FROM app_state WHERE key=?",
                (f"lip_plan:{profile_key}:{setting}",),
            ).fetchone()
        if not row or not row["value"]:
            return plan
        lip_plan = json.loads(row["value"])
        if lip_plan.get("brief") and plan.get("vitaiBrief"):
            plan["vitaiBrief"]["summary"] = lip_plan["brief"]
            guardrails = lip_plan.get("applied_guardrails") or []
            if guardrails:
                badge = f"LIP Core Guardrails Applied: {', '.join(guardrails)}"
                recs = plan["vitaiBrief"].setdefault("recommendations", [])
                if badge not in recs:
                    recs.append(badge)
        plan["lipAssessmentId"] = lip_plan.get("assessment_id")
    except Exception:
        pass
    return plan

def get_questions(setting, profile_key):
    with get_db() as conn:
        resp_map = {
            r["item_code"]: {"score": r["score"], "note": r["note"] or ""}
            for r in conn.execute(
                "SELECT item_code, score, note FROM ea_responses WHERE profile_key=? AND setting=?",
                (profile_key, setting),
            ).fetchall()
        }
        try:
            lip_data = _lip_request("GET", f"/api/ea/items?{urlencode({'setting': setting})}", timeout=8)
            items = lip_data.get("items", [])
            if items:
                merged = []
                for it in items:
                    saved = resp_map.get(it["item_code"], {})
                    merged.append(
                        {
                            "item_code": it["item_code"],
                            "criterion_num": it["criterion_num"],
                            "criterion_section": it["domain"],
                            "question_text": it["question"],
                            "rationale": it.get("rationale", ""),
                            "score": saved.get("score"),
                            "note": saved.get("note", ""),
                        }
                    )
                return {"setting": setting, "profile": profile_key, "source": "lip_8000", "questions": merged}
        except Exception:
            pass

        rows = conn.execute(
            """SELECT q.item_code, q.criterion_num, q.criterion_section, q.question_text, q.rationale,
                      r.score, COALESCE(r.note, '') as note
               FROM ea_questions q
               LEFT JOIN ea_responses r
                 ON r.setting = q.setting AND r.item_code = q.item_code AND r.profile_key = ?
               WHERE q.setting = ?
               ORDER BY q.criterion_num, q.item_code""",
            (profile_key, setting)
        ).fetchall()
        return {"setting": setting, "profile": profile_key, "source": "sqlite_fallback", "questions": [dict(r) for r in rows]}

def save_responses(profile_key, setting, responses):
    with get_db() as conn:
        conn.execute("UPDATE profiles SET active_setting=? WHERE profile_key=?", (setting, profile_key))
        for item in responses:
            conn.execute(
                """INSERT INTO ea_responses (profile_key, setting, item_code, score, note)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(profile_key, setting, item_code)
                   DO UPDATE SET score=excluded.score, note=excluded.note""",
                (profile_key, setting, item["item_code"], item.get("score"), item.get("note", ""))
            )
        aid = _sync_responses_to_lip(conn, profile_key, setting, responses)
        profile = conn.execute("SELECT preferred_name FROM profiles WHERE profile_key=?", (profile_key,)).fetchone()
        suffix = f" (synced to LIP {aid})" if aid else " (local only)"
        log_event(conn, profile_key, f"[{profile['preferred_name']}] Saved {len(responses)} Dementia360-EA checklist items for {setting}{suffix}.")
    return _apply_lip_plan(get_action_plan(profile_key, setting), profile_key, setting)

def load_sample_scores(profile_key, setting):
    with get_db() as conn:
        questions = conn.execute(
            "SELECT item_code, criterion_num, question_text FROM ea_questions WHERE setting=? ORDER BY criterion_num, item_code",
            (setting,)
        ).fetchall()
        sample_pattern = [4, 5, 2, 4, 1, 5, 3, 4, 2, 5, 4, 4, 3, 5]
        for idx, q in enumerate(questions[:14]):
            sc = sample_pattern[idx % len(sample_pattern)]
            note = "Observed during walk-around — needs practical adjustment." if sc <= 2 else ""
            conn.execute(
                """INSERT INTO ea_responses (profile_key, setting, item_code, score, note)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(profile_key, setting, item_code)
                   DO UPDATE SET score=excluded.score, note=excluded.note""",
                (profile_key, setting, q["item_code"], sc, note)
            )
        profile = conn.execute("SELECT preferred_name FROM profiles WHERE profile_key=?", (profile_key,)).fetchone()
        log_event(conn, profile_key, f"[{profile['preferred_name']}] Loaded sample 14-item walk-around for {setting}.")
    return get_action_plan(profile_key, setting)

def build_vitai_brief(profile, setting, df_pct, scored_count, hazards, resources, env_note):
    name = profile["preferred_name"]
    pc = profile["postcode"]
    district = profile["district"]

    if scored_count == 0:
        return {
            "headline": f"Awaiting Walk-Around Data for {name} ({setting} | {pc})",
            "summary": f"Score items in Step 2 (or click 'Fill Sample Walk-Around') so Vitai Core Intelligence can correlate physical hazards with local support in {district}.",
            "recommendations": []
        }

    if not hazards:
        return {
            "headline": f"{name}'s {setting} Environment Scored {df_pct}% (No Critical Hazards)",
            "summary": f"Across {scored_count} scored items, no Score 1–2 spatial barriers were flagged. Local preventative community links in {pc} ({district}) remain available below.",
            "recommendations": [
                f"Preventative Link: Connect {name} with '{resources[0]['name']}' ({resources[0]['type']})."
            ] if resources else []
        }

    top = hazards[0]
    second = hazards[1] if len(hazards) > 1 else None
    hazard_codes = f"[{top['item_code']}]" + (f" and [{second['item_code']}]" if second else "")

    recs = []
    if len(resources) >= 1:
        recs.append(f"Primary Fix ({resources[0]['type']}): Use '{resources[0]['name']}' in {pc} to address {hazard_codes}.")
    if len(resources) >= 2:
        recs.append(f"Community & Clinical Support ({resources[1]['type']}): Pair the physical fix with '{resources[1]['name']}'.")

    return {
        "headline": f"Proactive EA + Postcode Synthesis: {name} ({setting} Index {df_pct}% | {pc})",
        "summary": (
            f"Vitai Core Intelligence analysed {scored_count} checklist items and flagged {len(hazards)} priority hazard(s), "
            f"led by [{top['item_code']}] (Score {top['score']}/5: {top['question']}). "
            f"Cross-referencing {pc} ({district}) public data — {env_note}"
        ),
        "recommendations": recs
    }

def run_discovery(profile_key, setting):
    plan = get_action_plan(profile_key, setting)
    with get_db() as conn:
        name = plan["profile"]["preferred_name"]
        pc = plan["profile"]["postcode"]
        h_count = len(plan["hazards"])
        top_code = plan["hazards"][0]["item_code"] if h_count else "NONE"

        all_resps = [
            dict(r)
            for r in conn.execute(
                "SELECT item_code, score, note FROM ea_responses WHERE profile_key=? AND setting=? AND score IS NOT NULL",
                (profile_key, setting),
            ).fetchall()
        ]
        lip_note = "local synthesis"
        aid = _sync_responses_to_lip(conn, profile_key, setting, all_resps) if all_resps else None
        if aid:
            try:
                lip_plan = _lip_request(
                    "POST",
                    f"/api/ea/assessments/{aid}/plan",
                    {"channel": "mobile", "run_discovery": True},
                    timeout=180,
                )
                conn.execute(
                    "INSERT INTO app_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (f"lip_plan:{profile_key}:{setting}", json.dumps(lip_plan)),
                )
                grs = ", ".join(lip_plan.get("applied_guardrails") or []) or "none"
                lip_note = f"LIP {aid} | guardrails: {grs}"
            except Exception as exc:
                lip_note = f"LIP fallback ({exc})"

        log_event(
            conn, profile_key,
            f"[Vitai Discovery - {name}] Synthesised {setting} (DF Index {plan['dfIndexPct']}%, {h_count} hazards, top: {top_code}) with {pc} local support [{lip_note}]."
        )
    return _apply_lip_plan(get_action_plan(profile_key, setting), profile_key, setting)

def get_action_plan(profile_key, setting):
    with get_db() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles WHERE profile_key=?", (profile_key,)).fetchone())
        pc_row = conn.execute("SELECT * FROM postcode_resources WHERE postcode=?", (profile["postcode"],)).fetchone()
        resources = json.loads(pc_row["resources_json"]) if pc_row else []
        env_note = pc_row["env_note"] if pc_row else ""

        total_q = conn.execute("SELECT COUNT(*) as c FROM ea_questions WHERE setting=?", (setting,)).fetchone()["c"]
        scored_rows = conn.execute(
            """SELECT r.item_code, r.score, r.note, q.criterion_num, q.criterion_section, q.question_text, q.rationale
               FROM ea_responses r
               JOIN ea_questions q ON r.setting = q.setting AND r.item_code = q.item_code
               WHERE r.profile_key = ? AND r.setting = ? AND r.score IS NOT NULL
               ORDER BY q.criterion_num, r.score ASC""",
            (profile_key, setting)
        ).fetchall()

        logs = [
            {"time": r["timestamp"], "summary": r["summary"]}
            for r in conn.execute("SELECT timestamp, summary FROM event_logs ORDER BY id DESC LIMIT 20").fetchall()
        ]

        if not scored_rows:
            brief = build_vitai_brief(profile, setting, 0, 0, [], resources, env_note)
            return {
                "profile": profile,
                "setting": setting,
                "totalQuestions": total_q,
                "scoredCount": 0,
                "dfIndexPct": 0,
                "overallMean": 0.0,
                "criteriaBreakdown": [],
                "hazards": [],
                "localResources": resources,
                "envNote": env_note,
                "vitaiBrief": brief,
                "decisionTrace": logs
            }

        scores = [r["score"] for r in scored_rows]
        mean_val = round(sum(scores) / len(scores), 2)
        df_pct = round(((mean_val - 1.0) / 4.0) * 100)

        crit_map = {}
        for r in scored_rows:
            cnum = r["criterion_num"]
            if cnum not in crit_map:
                crit_map[cnum] = {"num": cnum, "name": r["criterion_section"], "scores": []}
            crit_map[cnum]["scores"].append(r["score"])

        criteria_breakdown = []
        for cnum in sorted(crit_map.keys()):
            c = crit_map[cnum]
            c_mean = round(sum(c["scores"]) / len(c["scores"]), 2)
            c_pct = round(((c_mean - 1.0) / 4.0) * 100)
            criteria_breakdown.append({
                "num": cnum,
                "name": c["name"],
                "scored": len(c["scores"]),
                "mean": c_mean,
                "pct": c_pct
            })

        hazards = [
            {
                "item_code": r["item_code"],
                "criterion": r["criterion_section"],
                "score": r["score"],
                "question": r["question_text"],
                "note": r["note"],
                "rationale": r["rationale"]
            }
            for r in scored_rows if r["score"] <= 2
        ]

        brief = build_vitai_brief(profile, setting, df_pct, len(scored_rows), hazards, resources, env_note)

        return {
            "profile": profile,
            "setting": setting,
            "totalQuestions": total_q,
            "scoredCount": len(scored_rows),
            "dfIndexPct": df_pct,
            "overallMean": mean_val,
            "criteriaBreakdown": criteria_breakdown,
            "hazards": hazards,
            "localResources": resources,
            "envNote": env_note,
            "vitaiBrief": brief,
            "decisionTrace": logs
        }

HTML_PAGE = """<!doctype html>
<html lang="en-GB">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Dementia360-EA · VITAI — Elevating Life</title>
  <style>
    :root {
      --teal-dark: #003078;
      --teal-mid: #1d70b8;
      --teal-soft: #e8f1f8;
      --accent: #1d70b8;
      --accent-dark: #003078;
      --accent-soft: #e8f1f8;
      --bg: #f3f2f1;
      --surface: #ffffff;
      --surface-soft: #f8f8f8;
      --card: #ffffff;
      --ink: #0b0c0c;
      --text: #0b0c0c;
      --muted: #505a5f;
      --border: #d2d6da;
      --danger-bg: #ffe4e6;
      --danger-border: #fecdd3;
      --danger-text: #be123c;
      --ok-bg: #e6f4ec;
      --ok-text: #00703c;
      --shadow: 0 8px 28px rgba(11, 12, 12, 0.06);
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; background: var(--bg); color: var(--text); }

    .header {
      background: rgba(255, 255, 255, 0.92);
      backdrop-filter: blur(10px);
      -webkit-backdrop-filter: blur(10px);
      border-bottom: 1px solid var(--border);
      color: var(--ink);
      padding: 14px 28px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 14px;
      position: sticky;
      top: 0;
      z-index: 40;
    }
    .header-title h1 {
      margin: 0;
      font-size: 17px;
      font-weight: 800;
      letter-spacing: 0.03em;
      color: var(--accent-dark);
      text-transform: uppercase;
    }
    .header-title p {
      margin: 2px 0 0 0;
      font-size: 12px;
      font-weight: 500;
      color: var(--muted);
    }
    .header-actions {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    .header-badge {
      background: var(--accent-soft);
      color: var(--accent-dark);
      border: 1px solid #9cc3e4;
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
    }
    .nav-btn {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 7px 13px;
      border-radius: 10px;
      border: 1.5px solid var(--border);
      background: #ffffff;
      color: var(--ink);
      font-size: 13px;
      font-weight: 600;
      text-decoration: none;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .nav-btn:hover {
      border-color: #b1b4b6;
      background: var(--surface-soft);
    }
    .nav-btn-accent {
      background: var(--accent);
      border-color: var(--accent);
      color: #ffffff;
    }
    .nav-btn-accent:hover {
      background: var(--accent-dark);
      border-color: var(--accent-dark);
    }

    .stepper {
      max-width: 1080px; margin: 22px auto 0 auto; padding: 0 20px;
      display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px;
    }
    .step-tab {
      background: var(--card); border: 1.5px solid var(--border); border-radius: 10px;
      padding: 12px 16px; cursor: pointer; display: flex; align-items: center; gap: 12px; transition: all 0.15s ease;
    }
    .step-tab:hover { border-color: var(--teal-mid); }
    .step-tab.active { border-color: var(--teal-dark); background: var(--teal-soft); box-shadow: 0 3px 10px rgba(0, 112, 60, 0.12); }
    .step-num {
      width: 28px; height: 28px; border-radius: 50%; background: var(--border); color: var(--text);
      display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 13px; flex-shrink: 0;
    }
    .step-tab.active .step-num { background: var(--teal-dark); color: #fff; }
    .step-info strong { display: block; font-size: 13.5px; }
    .step-info span { font-size: 11.5px; color: var(--muted); }

    .container { max-width: 1080px; margin: 18px auto 48px auto; padding: 0 20px; }
    .panel { display: none; background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 24px; box-shadow: var(--shadow); }
    .panel.active { display: block; }
    .panel h2 { margin: 0 0 6px 0; font-size: 18px; color: var(--teal-dark); }
    .panel-sub { margin: 0 0 20px 0; font-size: 13.5px; color: var(--muted); }

    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }
    .field-group label { display: block; font-size: 12.5px; font-weight: 600; margin-bottom: 6px; color: var(--text); }
    select, input[type="text"] {
      width: 100%; padding: 9px 12px; border: 1px solid #cbd5e1; border-radius: 8px;
      font-size: 13.5px; background: #fff; color: var(--text);
    }
    .setting-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; margin-top: 8px; }
    .setting-card {
      border: 1.5px solid var(--border); border-radius: 10px; padding: 14px; cursor: pointer; text-align: center; background: #fff;
    }
    .setting-card:hover { border-color: var(--teal-mid); }
    .setting-card.selected { border-color: var(--teal-dark); background: var(--teal-soft); }
    .setting-card strong { display: block; font-size: 14px; color: var(--teal-dark); }
    .setting-card span { font-size: 12px; color: var(--muted); }

    .btn-row { display: flex; justify-content: space-between; align-items: center; margin-top: 22px; gap: 10px; flex-wrap: wrap; }
    button {
      padding: 9px 16px; border-radius: 8px; border: 1px solid #cbd5e1; background: #fff;
      color: var(--text); font-size: 13px; font-weight: 600; cursor: pointer;
    }
    button:hover { background: #f1f5f9; }
    button.primary { background: var(--teal-dark); color: #fff; border-color: var(--teal-dark); }
    button.primary:hover { background: var(--accent-dark); border-color: var(--accent-dark); }
    button.secondary { background: var(--teal-soft); color: var(--teal-dark); border-color: #9cc3e4; }
    button.voice { background: #00703c; color: #fff; border-color: #005a30; }
    button.voice:hover { background: #005a30; }

    .toolbar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 16px; padding-bottom: 14px; border-bottom: 1px solid var(--border); }
    .crit-pills { display: flex; flex-wrap: wrap; gap: 6px; }
    .crit-pill { padding: 6px 12px; border-radius: 999px; font-size: 12px; border: 1px solid var(--border); background: #fff; cursor: pointer; }
    .crit-pill.active { background: var(--teal-dark); color: #fff; border-color: var(--teal-dark); }

    .q-card { border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; margin-bottom: 10px; background: #fff; }
    .q-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }
    .q-text { flex: 1; min-width: 260px; font-size: 14px; line-height: 1.4; }
    .q-code { display: inline-block; background: var(--teal-soft); color: var(--teal-dark); font-weight: 700; font-size: 11.5px; padding: 2px 7px; border-radius: 4px; margin-right: 6px; }
    .score-group { display: flex; gap: 5px; }
    .score-btn {
      width: 36px; height: 34px; padding: 0; border-radius: 6px; font-size: 12.5px; font-weight: 600;
      border: 1px solid #cbd5e1; background: #f8fafc; color: var(--text);
    }
    .score-btn.na { width: 42px; font-size: 11px; }
    .score-btn.active-low { background: #dc2626; color: #fff; border-color: #b91c1c; }
    .score-btn.active-mid { background: #d97706; color: #fff; border-color: #b45309; }
    .score-btn.active-high { background: #00703c; color: #fff; border-color: #005a30; }
    .score-btn.active-na { background: #475569; color: #fff; border-color: #334155; }
    .q-meta { margin-top: 10px; display: flex; flex-direction: column; gap: 6px; }
    .q-note-input { padding: 7px 10px; font-size: 12.5px; border: 1px solid #e2e8f0; border-radius: 6px; }
    details.rationale { font-size: 12px; color: var(--muted); }
    details.rationale summary { cursor: pointer; color: var(--teal-mid); font-weight: 500; }

    /* Vitai Core Intelligence Card */
    .vitai-card {
      background: linear-gradient(180deg, #f4f8fc 0%, #ffffff 100%);
      border: 1.5px solid #9cc3e4; border-radius: 12px; padding: 18px 20px; margin-bottom: 22px;
    }
    .vitai-top { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 10px; }
    .vitai-badge { display: inline-flex; align-items: center; gap: 6px; background: var(--teal-dark); color: #fff; font-size: 11.5px; font-weight: 700; padding: 4px 10px; border-radius: 999px; letter-spacing: 0.3px; }
    .vitai-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
    .vitai-controls select { width: auto; padding: 6px 10px; font-size: 12px; }
    .vitai-controls button { padding: 6px 12px; font-size: 12px; }
    .vitai-headline { font-size: 15.5px; font-weight: 700; color: var(--teal-dark); margin: 0 0 6px 0; }
    .vitai-summary { font-size: 13.5px; color: #2b3035; line-height: 1.5; margin: 0 0 10px 0; }
    .vitai-recs { margin: 0; padding-left: 18px; font-size: 13px; color: #0b0c0c; line-height: 1.5; }
    .vitai-recs li { margin-bottom: 4px; }
    .voice-status { font-size: 11.5px; color: var(--muted); margin-top: 8px; }
    details.trace { margin-top: 12px; border-top: 1px solid #d2d6da; padding-top: 10px; font-size: 12px; }
    details.trace summary { cursor: pointer; color: var(--teal-mid); font-weight: 600; }
    .trace-box { background: #14171a; color: #e2e8f0; border-radius: 8px; padding: 10px 12px; margin-top: 8px; max-height: 160px; overflow-y: auto; font-family: Consolas, monospace; font-size: 11.5px; }
    .trace-line { margin-bottom: 4px; }

    .kpi-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; margin-bottom: 22px; }
    .kpi-box { background: #f8fafc; border: 1px solid var(--border); border-radius: 12px; padding: 16px; text-align: center; }
    .kpi-box .val { font-size: 28px; font-weight: 700; color: var(--teal-dark); }
    .kpi-box.danger { background: var(--danger-bg); border-color: var(--danger-border); }
    .kpi-box.danger .val { color: var(--danger-text); }
    .kpi-box .lbl { font-size: 12px; color: var(--muted); margin-top: 4px; }

    .section-title { font-size: 15px; font-weight: 700; color: var(--text); margin: 22px 0 10px 0; }
    .hazard-card {
      background: var(--danger-bg); border: 1px solid var(--danger-border); border-left: 4px solid #dc2626;
      border-radius: 8px; padding: 12px 14px; margin-bottom: 10px;
    }
    .hazard-card strong { color: var(--danger-text); font-size: 13.5px; }
    .hazard-card p { margin: 4px 0 0 0; font-size: 13px; color: #334155; }

    .resource-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
    .resource-card { background: var(--ok-bg); border: 1px solid #a7f3d0; border-radius: 10px; padding: 14px; }
    .resource-tag { display: inline-block; font-size: 11px; font-weight: 700; text-transform: uppercase; color: var(--ok-text); background: #d1fae5; padding: 2px 8px; border-radius: 999px; margin-bottom: 6px; }
    .resource-card h4 { margin: 0 0 4px 0; font-size: 14px; color: #064e3b; }
    .resource-card p { margin: 0; font-size: 12.5px; color: #065f46; line-height: 1.4; }

    .bar-row { margin-bottom: 10px; }
    .bar-label { display: flex; justify-content: space-between; font-size: 12.5px; margin-bottom: 4px; }
    .bar-track { height: 9px; background: #e2e8f0; border-radius: 999px; overflow: hidden; }
    .bar-fill { height: 100%; background: var(--teal-mid); border-radius: 999px; }

    @media (max-width: 760px) {
      .stepper, .grid-2, .kpi-grid { grid-template-columns: 1fr; }
    }
  
    .vitai-summary { font-size: 13.5px; line-height: 1.55; color: #1f2937; margin: 8px 0 12px; }
    .vitai-summary h4 { font-size: 14.5px; font-weight: 700; color: #003078; margin: 12px 0 4px; }
    .vitai-summary h4:first-child { margin-top: 2px; }
    .vitai-summary p { margin: 4px 0 8px; }
    .vitai-summary ul { margin: 4px 0 10px 18px; padding: 0; }
    .vitai-summary li { margin: 3px 0; }
    .vitai-summary hr { border: 0; border-top: 1px solid #d2d6da; margin: 10px 0; }
    .vitai-summary .safety-note { background: #fff7ed; border-left: 3px solid #ea580c; padding: 8px 10px; border-radius: 4px; font-size: 12.5px; color: #7c2d12; margin-top: 10px; }
  
/* LIP_UNIFIED_DROPDOWN */
select {
  appearance: none !important;
  -webkit-appearance: none !important;
  -moz-appearance: none !important;
  background-color: var(--surface, #ffffff) !important;
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 24 24' fill='none' stroke='%230b0c0c' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'/%3E%3C/svg%3E") !important;
  background-repeat: no-repeat !important;
  background-position: right 12px center !important;
  background-size: 15px 15px !important;
  padding: 8px 36px 8px 13px !important;
  line-height: 1.3 !important;
  vertical-align: middle !important;
  border: 1.5px solid var(--border, #d2d6da) !important;
  border-radius: 10px !important;
  color: var(--ink, #0b0c0c) !important;
  font-size: 13.5px !important;
  font-weight: 500 !important;
  cursor: pointer !important;
  transition: border-color 0.15s ease, box-shadow 0.15s ease, background-color 0.15s ease !important;
}
select:hover {
  border-color: #b1b4b6 !important;
  background-color: var(--surface-soft, #f8f8f8) !important;
}
select:focus {
  outline: none !important;
  border-color: var(--accent, #1d70b8) !important;
  box-shadow: 0 0 0 3px rgba(0, 112, 60, 0.14) !important;
}
html.coga-contrast select {
  background-color: #111111 !important;
  color: #ffffff !important;
  border-color: #facc15 !important;
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 24 24' fill='none' stroke='%23facc15' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'/%3E%3C/svg%3E") !important;
}

/* VITAI_CIVIC_THEME_START */
html:not(.coga-contrast) body {
  background: #f3f2f1;
  color: #0b0c0c;
}

/* Civic Blue top bars across all VITAI apps */
html:not(.coga-contrast) header,
html:not(.coga-contrast) .topbar,
html:not(.coga-contrast) .header {
  background: #1d70b8 !important;
  border-bottom: 4px solid #003078 !important;
  color: #ffffff !important;
  backdrop-filter: none !important;
  -webkit-backdrop-filter: none !important;
}

html:not(.coga-contrast) header .brand-wordmark-main,
html:not(.coga-contrast) .topbar .brand-wordmark-main,
html:not(.coga-contrast) .header-title h1 {
  color: #ffffff !important;
}

html:not(.coga-contrast) header .brand-wordmark-sub,
html:not(.coga-contrast) .topbar .brand-wordmark-sub,
html:not(.coga-contrast) .header-title p {
  color: rgba(255, 255, 255, 0.88) !important;
}

/* Header navigation buttons: crisp on blue, Civic Green on hover */
html:not(.coga-contrast) header .btn,
html:not(.coga-contrast) .topbar .btn,
html:not(.coga-contrast) .topbar .btn-ghost,
html:not(.coga-contrast) .header .nav-btn {
  background: rgba(255, 255, 255, 0.14) !important;
  border-color: rgba(255, 255, 255, 0.35) !important;
  color: #ffffff !important;
}

html:not(.coga-contrast) header .btn:hover,
html:not(.coga-contrast) .topbar .btn:hover,
html:not(.coga-contrast) .topbar .btn-ghost:hover,
html:not(.coga-contrast) .header .nav-btn:hover {
  background: #00703c !important;
  border-color: #005a30 !important;
  color: #ffffff !important;
}

html:not(.coga-contrast) .header .nav-btn-accent {
  background: #00703c !important;
  border-color: #005a30 !important;
  color: #ffffff !important;
}

html:not(.coga-contrast) .header .nav-btn-accent:hover {
  background: #005a30 !important;
  border-color: #004022 !important;
}

html:not(.coga-contrast) .header .header-badge {
  background: rgba(255, 255, 255, 0.18) !important;
  border-color: rgba(255, 255, 255, 0.38) !important;
  color: #ffffff !important;
}

html:not(.coga-contrast) header select,
html:not(.coga-contrast) .topbar select {
  background-color: #ffffff !important;
  color: #0b0c0c !important;
  border-color: rgba(255, 255, 255, 0.7) !important;
}

/* Primary action buttons: solid Civic Green */
html:not(.coga-contrast) .btn-primary,
html:not(.coga-contrast) button.primary {
  background: #00703c !important;
  border-color: #005a30 !important;
  color: #ffffff !important;
  box-shadow: 0 2px 0 #002d18 !important;
}

html:not(.coga-contrast) .btn-primary:hover,
html:not(.coga-contrast) button.primary:hover {
  background: #005a30 !important;
  border-color: #004022 !important;
  filter: none !important;
  transform: none !important;
}

/* Green hover highlights (replaces GOV.UK yellow hover) */
html:not(.coga-contrast) .btn:hover,
html:not(.coga-contrast) .btn-secondary:hover,
html:not(.coga-contrast) .btn-ghost:hover,
html:not(.coga-contrast) .nav-item:hover,
html:not(.coga-contrast) .sidebar a:hover,
html:not(.coga-contrast) .step-tab:hover,
html:not(.coga-contrast) .setting-card:hover,
html:not(.coga-contrast) .crit-pill:hover,
html:not(.coga-contrast) button:not(.primary):not(.voice):not(.score-btn):hover {
  background-color: #e6f4ec !important;
  border-color: #00703c !important;
  color: #005a30 !important;
}

html:not(.coga-contrast) main a:not(.btn):not(.nav-btn),
html:not(.coga-contrast) .card a:not(.btn):not(.nav-btn) {
  color: #1d70b8;
  text-decoration: underline;
  text-underline-offset: 3px;
}

html:not(.coga-contrast) main a:not(.btn):not(.nav-btn):hover,
html:not(.coga-contrast) .card a:not(.btn):not(.nav-btn):hover {
  background-color: #e6f4ec;
  color: #005a30;
  box-shadow: inset 0 -2px 0 #00703c;
}

/* Green keyboard focus ring */
html:not(.coga-contrast) :focus-visible,
html:not(.coga-contrast) input:focus,
html:not(.coga-contrast) textarea:focus,
html:not(.coga-contrast) select:focus {
  border-color: #00703c !important;
  outline-color: #00703c !important;
  box-shadow: 0 0 0 3px rgba(0, 112, 60, 0.22) !important;
}
/* VITAI_CIVIC_THEME_END */

/* VITAI_SHARP_BUTTONS_START */
/* Remove rounded corners on all buttons across the platform */
button,
.btn,
.nav-btn,
.score-btn,
.crit-pill,
a.btn,
a.nav-btn,
input[type="button"],
input[type="submit"],
[role="button"] {
  border-radius: 0 !important;
}

/* GOV.UK-style solid green AI Assistant button with sharp corners & white font */
html:not(.coga-contrast) .topbar .vitai-ai-btn,
html:not(.coga-contrast) header .vitai-ai-btn,
html:not(.coga-contrast) button.vitai-ai-btn,
html:not(.coga-contrast) a.vitai-ai-btn,
html:not(.coga-contrast) .vitai-ai-btn {
  background: #00703c !important;
  background-image: none !important;
  color: #ffffff !important;
  border: 0 !important;
  border-radius: 0 !important;
  box-shadow: 0 3px 0 #002d18 !important;
  font-weight: 700 !important;
  letter-spacing: 0.01em;
  transition: background-color 0.12s ease, transform 0.08s ease;
}

html:not(.coga-contrast) .vitai-ai-btn svg,
html:not(.coga-contrast) .vitai-ai-btn path,
html:not(.coga-contrast) .vitai-ai-btn circle,
html:not(.coga-contrast) .vitai-ai-btn line {
  color: #ffffff !important;
  stroke: #ffffff !important;
}

html:not(.coga-contrast) .topbar .vitai-ai-btn:hover,
html:not(.coga-contrast) header .vitai-ai-btn:hover,
html:not(.coga-contrast) button.vitai-ai-btn:hover,
html:not(.coga-contrast) a.vitai-ai-btn:hover,
html:not(.coga-contrast) .vitai-ai-btn:hover {
  background: #005a30 !important;
  background-image: none !important;
  color: #ffffff !important;
  border: 0 !important;
  box-shadow: 0 3px 0 #002d18 !important;
}

html:not(.coga-contrast) .vitai-ai-btn:active {
  transform: translateY(2px);
  box-shadow: 0 1px 0 #002d18 !important;
}
/* VITAI_SHARP_BUTTONS_END */

/* VITAI_SHARP_ALL_START */
:root {
  --radius: 0px !important;
}
*:not(.health-dot):not(.status-dot):not(.pulse-dot):not([class*="dot"]) {
  border-radius: 0 !important;
}
.health-dot,
.status-dot {
  border-radius: 50% !important;
}
/* VITAI_SHARP_ALL_END */
</style>
</head>
<body>
  <div class="header">
    <div class="header-title">
      <h1>VITAI &middot; Dementia360-EA</h1>
      <p>Elevating Life &bull; Vitality, Independence, Thriving, &amp; Ageing Intelligence &bull; University of Worcester 5-Setting Toolkit (319 Items)</p>
    </div>
    <div class="header-actions">
      <span class="header-badge" id="active-context-pill">Ready</span>
      <a class="nav-btn nav-btn-accent" href="/hub">&larr; LIP Hub</a>
      <a class="nav-btn" href="/">Main LIP</a>
    </div>
  </div>

  <div class="stepper">
    <div class="step-tab active" id="tab-1" onclick="goStep(1)">
      <div class="step-num">1</div>
      <div class="step-info"><strong>Resident &amp; Space</strong><span>Select person, postcode &amp; setting</span></div>
    </div>
    <div class="step-tab" id="tab-2" onclick="goStep(2)">
      <div class="step-num">2</div>
      <div class="step-info"><strong>Score the Space</strong><span>Walk-around checklist (1&ndash;5)</span></div>
    </div>
    <div class="step-tab" id="tab-3" onclick="goStep(3)">
      <div class="step-num">3</div>
      <div class="step-info"><strong>Vitai Action Plan</strong><span>Proactive brief, hazards &amp; grants</span></div>
    </div>
  </div>

  <div class="container">
    <!-- STEP 1 -->
    <div class="panel active" id="step-1">
      <h2>Step 1: Who and what are we assessing?</h2>
      <p class="panel-sub">Choose a resident profile (for local postcode matching) and the physical environment you are walking through.</p>

      <div class="grid-2">
        <div class="field-group">
          <label for="profile-select">Resident / Household</label>
          <select id="profile-select" onchange="onProfileChange()"></select>
        </div>
        <div class="field-group">
          <label>UK Postcode &amp; Area</label>
          <input type="text" id="postcode-display" readonly style="background:#f8fafc;" />
        </div>
      </div>

      <div class="field-group" style="margin-top: 20px;">
        <label>Physical Environment Setting (University of Worcester Toolkit)</label>
        <div class="setting-cards" id="setting-cards"></div>
      </div>

      <div class="btn-row">
        <span style="font-size:12.5px; color:var(--muted);">All scores and Vitai traces are saved locally to <code>vitai_ea.db</code>.</span>
        <button class="primary" onclick="goStep(2)">Start Walk-Around Checklist &rarr;</button>
      </div>
    </div>

    <!-- STEP 2 -->
    <div class="panel" id="step-2">
      <div class="toolbar">
        <div>
          <h2 id="step2-title" style="margin:0;">Step 2: Walk-Around Checklist</h2>
          <p class="panel-sub" style="margin:4px 0 0 0;">Score each item from <strong>1 (Barely met)</strong> to <strong>5 (Totally met)</strong>. Anything scored 1 or 2 is flagged as a hazard.</p>
        </div>
        <div style="display:flex; gap:8px;">
          <button class="secondary" onclick="fillSampleWalkaround()">Fill Sample Walk-Around</button>
          <button class="primary" onclick="saveAndViewPlan()">Save &amp; View Action Plan &rarr;</button>
        </div>
      </div>

      <div class="crit-pills" id="crit-pills"></div>
      <div id="questions-list" style="margin-top: 14px;">Loading checklist...</div>

      <div class="btn-row">
        <button onclick="goStep(1)">&larr; Back to Setup</button>
        <button class="primary" onclick="saveAndViewPlan()">Save &amp; View Action Plan &rarr;</button>
      </div>
    </div>

    <!-- STEP 3 -->
    <div class="panel" id="step-3">
      <div class="toolbar">
        <div>
          <h2 id="step3-title" style="margin:0;">Step 3: Vitai Action Plan</h2>
          <p class="panel-sub" id="step3-sub" style="margin:4px 0 0 0;">Plain-English synthesis of hazards found and matched local support.</p>
        </div>
        <div style="display:flex; gap:8px;">
          <button onclick="goStep(2)">Edit Scores</button>
          <button class="secondary" onclick="window.print()">Print / Save PDF</button>
        </div>
      </div>

      <!-- Vitai Core Intelligence Brief Card -->
      <div class="vitai-card">
        <div class="vitai-top">
          <span class="vitai-badge">Vitai Core Intelligence &bull; Proactive Brief</span>
          <div class="vitai-controls">
            <button class="primary" onclick="runDiscovery()">Run Discovery</button>
            <select id="uk-voice-gender">
              <option value="female">UK Female (en-GB)</option>
              <option value="male">UK Male (en-GB)</option>
            </select>
            <button class="voice" onclick="playTour()">Play Tour</button>
            <button onclick="stopTour()">Stop</button>
          </div>
        </div>
        <h3 class="vitai-headline" id="vitai-headline">Loading synthesis...</h3>
        <div class="vitai-summary" id="vitai-summary"></div>
        <ul class="vitai-recs" id="vitai-recs"></ul>
        <div class="voice-status" id="voice-status">Voice ready (en-GB)</div>
        <details class="trace">
          <summary>View Vitai Decision Trace (LIP PostgreSQL Log)</summary>
          <div class="trace-box" id="decision-trace"></div>
        </details>
      </div>

      <div class="kpi-grid">
        <div class="kpi-box">
          <div class="val" id="kpi-df">-</div>
          <div class="lbl">Dementia-Friendly Score</div>
        </div>
        <div class="kpi-box">
          <div class="val" id="kpi-scored">-</div>
          <div class="lbl">Checklist Items Scored</div>
        </div>
        <div class="kpi-box danger">
          <div class="val" id="kpi-hazards">-</div>
          <div class="lbl">Priority Hazards (Score 1&ndash;2)</div>
        </div>
      </div>

      <div class="section-title">1. Priority Hazards Found (Needs Attention)</div>
      <div id="hazards-list"></div>

      <div class="section-title">2. Matched Local Support &amp; Grants (<span id="res-postcode"></span>)</div>
      <p id="env-note" style="font-size:12.5px; color:var(--muted); margin:-4px 0 12px 0;"></p>
      <div class="resource-grid" id="resources-list"></div>

      <div class="section-title">3. Breakdown by Criteria</div>
      <div id="criteria-bars"></div>
    </div>
  </div>

<script>
let allProfiles = [];
let allSettings = [];
let activeProfileKey = "dementia";
let activeSetting = "Care Home";
let currentQuestions = [];
let activeCriterion = "ALL";
let localScores = {};

async function init() {
  const res = await fetch('/api/profiles');
  const data = await res.json();
  allProfiles = data.profiles;
  allSettings = data.settings;

  const sel = document.getElementById('profile-select');
  sel.innerHTML = allProfiles.map(p => `<option value="${p.profile_key}">${p.preferred_name} (${p.district})</option>`).join('');
  activeProfileKey = allProfiles[0].profile_key;
  activeSetting = allProfiles[0].active_setting;
  onProfileChange();
}

function onProfileChange() {
  activeProfileKey = document.getElementById('profile-select').value;
  const p = allProfiles.find(x => x.profile_key === activeProfileKey);
  if (p) {
    document.getElementById('postcode-display').value = `${p.postcode} — ${p.district}`;
    activeSetting = p.active_setting;
  }
  renderSettingCards();
  updateHeaderPill();
}

function renderSettingCards() {
  const container = document.getElementById('setting-cards');
  container.innerHTML = allSettings.map(s => `
    <div class="setting-card ${s.setting === activeSetting ? 'selected' : ''}" onclick="selectSetting('${s.setting}')">
      <strong>${s.setting}</strong>
      <span>${s.count} checklist items</span>
    </div>
  `).join('');
}

function selectSetting(setting) {
  activeSetting = setting;
  renderSettingCards();
  updateHeaderPill();
}

function updateHeaderPill() {
  const p = allProfiles.find(x => x.profile_key === activeProfileKey);
  if (p) {
    document.getElementById('active-context-pill').textContent = `${p.preferred_name} • ${activeSetting} • ${p.postcode}`;
  }
}

async function goStep(stepNum) {
  [1, 2, 3].forEach(n => {
    document.getElementById(`step-${n}`).classList.toggle('active', n === stepNum);
    document.getElementById(`tab-${n}`).classList.toggle('active', n === stepNum);
  });
  if (stepNum === 2) await loadChecklist();
  if (stepNum === 3) await loadActionPlan();
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

async function loadChecklist() {
  const p = allProfiles.find(x => x.profile_key === activeProfileKey);
  document.getElementById('step2-title').textContent = `Step 2: ${activeSetting} Checklist (${p.preferred_name})`;
  const res = await fetch(`/api/ea/questions?setting=${encodeURIComponent(activeSetting)}&profile=${encodeURIComponent(activeProfileKey)}`);
  const data = await res.json();
  currentQuestions = data.questions;
  localScores = {};
  currentQuestions.forEach(q => {
    if (q.score !== null || q.note) {
      localScores[q.item_code] = { score: q.score, note: q.note || "" };
    }
  });
  activeCriterion = "ALL";
  renderCriterionPills();
  renderQuestions();
}

function renderCriterionPills() {
  const crits = [...new Set(currentQuestions.map(q => q.criterion_num))].sort((a,b) => a - b);
  let html = `<button class="crit-pill ${activeCriterion === 'ALL' ? 'active' : ''}" onclick="setCriterion('ALL')">All (${currentQuestions.length})</button>`;
  crits.forEach(c => {
    const count = currentQuestions.filter(q => q.criterion_num === c).length;
    html += `<button class="crit-pill ${activeCriterion === c ? 'active' : ''}" onclick="setCriterion(${c})">Criterion ${c} (${count})</button>`;
  });
  document.getElementById('crit-pills').innerHTML = html;
}

function setCriterion(c) {
  activeCriterion = c;
  renderCriterionPills();
  renderQuestions();
}

function setScore(code, val) {
  if (!localScores[code]) localScores[code] = { score: null, note: "" };
  localScores[code].score = val;
  renderQuestions();
}

function setNote(code, text) {
  if (!localScores[code]) localScores[code] = { score: null, note: "" };
  localScores[code].note = text;
}

function renderQuestions() {
  const filtered = activeCriterion === "ALL" ? currentQuestions : currentQuestions.filter(q => q.criterion_num === activeCriterion);
  const container = document.getElementById('questions-list');
  container.innerHTML = filtered.map(q => {
    const cur = localScores[q.item_code] || { score: null, note: "" };
    const btns = [1, 2, 3, 4, 5, null].map(val => {
      let cls = "score-btn" + (val === null ? " na" : "");
      if (cur.score === val && (val !== null || localScores[q.item_code])) {
        if (val === null) cls += " active-na";
        else if (val <= 2) cls += " active-low";
        else if (val === 3) cls += " active-mid";
        else cls += " active-high";
      }
      const label = val === null ? "N/A" : val;
      return `<button type="button" class="${cls}" onclick="setScore('${q.item_code}', ${val})">${label}</button>`;
    }).join('');

    return `
      <div class="q-card">
        <div class="q-header">
          <div class="q-text"><span class="q-code">${q.item_code}</span>${q.question_text}</div>
          <div class="score-group">${btns}</div>
        </div>
        <div class="q-meta">
          <input class="q-note-input" type="text" placeholder="Optional note (e.g., 'Corridor is very dark after 6pm')..." value="${(cur.note || '').replace(/"/g, '&quot;')}" oninput="setNote('${q.item_code}', this.value)" />
          <details class="rationale">
            <summary>Why this matters (University of Worcester guidance)</summary>
            <p style="margin:6px 0 0 0; line-height:1.45;">${q.rationale || 'No rationale provided.'}</p>
          </details>
        </div>
      </div>`;
  }).join('');
}

async function fillSampleWalkaround() {
  await fetch('/api/ea/load-sample', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ profile: activeProfileKey, setting: activeSetting })
  });
  await goStep(3);
}

async function saveAndViewPlan() {
  const responses = Object.entries(localScores).map(([item_code, val]) => ({
    item_code, score: val.score, note: val.note
  }));
  await fetch('/api/ea/responses', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ profile: activeProfileKey, setting: activeSetting, responses })
  });
  await goStep(3);
}

async function runDiscovery() {
  const res = await fetch('/api/ea/discovery', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ profile: activeProfileKey, setting: activeSetting })
  });
  const d = await res.json();
  renderActionPlan(d);
}

async function loadActionPlan() {
  const res = await fetch(`/api/ea/action-plan?profile=${encodeURIComponent(activeProfileKey)}&setting=${encodeURIComponent(activeSetting)}`);
  const d = await res.json();
  renderActionPlan(d);
}

function formatVitaiMarkdown(raw) {
  if (!raw) return '';
  let text = String(raw)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');

  // Normalize inline separators and headings that arrive on a single line
  text = text
    .replace(/\\s+---\\s+/g, '\\n---\\n')
    .replace(/\\s+###\\s+/g, '\\n### ')
    .replace(/\\s+\\*\\s+\\*\\*/g, '\\n* **');

  const lines = text.split(/\\r?\\n/);
  let html = '';
  let inList = false;

  const fmtInline = (s) => s
    .replace(/\\*\\*([^*]+)\\*\\*/g, '<strong>$1</strong>')
    .replace(/\\*([^*]+)\\*/g, '<em>$1</em>');

  for (let line of lines) {
    line = line.trim();
    if (!line) continue;

    if (line === '---') {
      if (inList) { html += '</ul>'; inList = false; }
      html += '<hr />';
      continue;
    }

    if (line.startsWith('### ')) {
      if (inList) { html += '</ul>'; inList = false; }
      const title = line.slice(4).replace(/^\\*\\*|\\*\\*$/g, '').trim();
      html += `<h4>${fmtInline(title)}</h4>`;
      continue;
    }

    if (/^[-*]\\s+/.test(line)) {
      if (!inList) { html += '<ul>'; inList = true; }
      html += `<li>${fmtInline(line.replace(/^[-*]\\s+/, ''))}</li>`;
      continue;
    }

    if (inList) { html += '</ul>'; inList = false; }

    if (line.includes('[SAFETY]')) {
      html += `<div class="safety-note">${fmtInline(line)}</div>`;
    } else {
      html += `<p>${fmtInline(line)}</p>`;
    }
  }
  if (inList) html += '</ul>';
  return html;
}

function renderActionPlan(d) {
  document.getElementById('step3-title').textContent = `Action Plan: ${d.profile.preferred_name} — ${d.setting}`;
  document.getElementById('step3-sub').textContent = `Postcode: ${d.profile.postcode} (${d.profile.district})`;

  // Vitai Core Intelligence Card
  document.getElementById('vitai-headline').textContent = d.vitaiBrief.headline;
  document.getElementById('vitai-summary').innerHTML = formatVitaiMarkdown(d.vitaiBrief.summary);
  document.getElementById('vitai-recs').innerHTML = d.vitaiBrief.recommendations.map(r => `<li>${r}</li>`).join('');
  document.getElementById('decision-trace').innerHTML = d.decisionTrace.length
    ? d.decisionTrace.map(l => `<div class="trace-line"><strong>[${l.time}]</strong> ${l.summary}</div>`).join('')
    : '<div class="trace-line">No events logged yet. Click Run Discovery to log a synthesis.</div>';

  // KPIs
  document.getElementById('kpi-df').textContent = d.scoredCount ? `${d.dfIndexPct}%` : "Not scored";
  document.getElementById('kpi-scored').textContent = `${d.scoredCount} / ${d.totalQuestions}`;
  document.getElementById('kpi-hazards').textContent = d.hazards.length;
  document.getElementById('res-postcode').textContent = d.profile.postcode;
  document.getElementById('env-note').textContent = d.envNote ? `Local area note: ${d.envNote}` : "";

  const hList = document.getElementById('hazards-list');
  if (!d.scoredCount) {
    hList.innerHTML = `<p style="font-size:13px; color:var(--muted);">No items scored yet. Go back to Step 2 and score a few items (or click <strong>Fill Sample Walk-Around</strong>).</p>`;
  } else if (!d.hazards.length) {
    hList.innerHTML = `<p style="font-size:13px; color:var(--ok-text); font-weight:600;">No Score 1–2 hazards found in the items scored so far.</p>`;
  } else {
    hList.innerHTML = d.hazards.map(h => `
      <div class="hazard-card">
        <strong>[${h.item_code}] Score ${h.score}/5 &mdash; ${h.question}</strong>
        ${h.note ? `<p><em>Walk-around note:</em> ${h.note}</p>` : ''}
      </div>
    `).join('');
  }

  document.getElementById('resources-list').innerHTML = d.localResources.map(r => `
    <div class="resource-card">
      <span class="resource-tag">${r.type}</span>
      <h4>${r.name}</h4>
      <p>${r.detail}</p>
    </div>
  `).join('');

  document.getElementById('criteria-bars').innerHTML = d.criteriaBreakdown.length
    ? d.criteriaBreakdown.map(c => `
        <div class="bar-row">
          <div class="bar-label"><span>${c.name}</span><strong>${c.pct}% (${c.scored} scored)</strong></div>
          <div class="bar-track"><div class="bar-fill" style="width:${c.pct}%;"></div></div>
        </div>
      `).join('')
    : `<p style="font-size:13px; color:var(--muted);">Score items in Step 2 to see the 7-criteria breakdown.</p>`;
}

// British English Voice Tour
function getBritishVoice(gender) {
  if (!('speechSynthesis' in window)) return null;
  const uk = window.speechSynthesis.getVoices().filter(v => v.lang && v.lang.toLowerCase().replace('_','-').startsWith('en-gb'));
  if (!uk.length) return null;
  const hints = gender === 'male' ? ['male','daniel','george','oliver','arthur'] : ['female','serena','kate','martha','libby','sonia'];
  return uk.find(v => hints.some(h => v.name.toLowerCase().includes(h))) || uk[0];
}
function stopTour() {
  if ('speechSynthesis' in window) window.speechSynthesis.cancel();
  document.getElementById('voice-status').textContent = 'Tour stopped.';
}
async function playTour() {
  const voice = getBritishVoice(document.getElementById('uk-voice-gender').value);
  if (!voice) { alert('No en-GB voice found in this browser.'); return; }
  await runDiscovery();
  const headline = document.getElementById('vitai-headline').innerText;
  const summary = document.getElementById('vitai-summary').innerText;
  const recs = document.getElementById('vitai-recs').innerText;
  window.speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(`Vitai Core Intelligence brief. ${headline}. ${summary}. ${recs}`);
  u.voice = voice; u.lang = 'en-GB'; u.rate = 0.96;
  u.onstart = () => document.getElementById('voice-status').textContent = 'Speaking: ' + voice.name;
  u.onend = () => document.getElementById('voice-status').textContent = 'Finished (' + voice.name + ')';
  window.speechSynthesis.speak(u);
}

init();
</script>
</body>
</html>
"""

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, content_type, body_bytes):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body_bytes)))
        self.end_headers()
        self.wfile.write(body_bytes)

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/":
            self._send(200, "text/html; charset=utf-8", HTML_PAGE.encode("utf-8"))
        elif parsed.path == "/api/profiles":
            self._send(200, "application/json; charset=utf-8", json.dumps(get_profiles()).encode("utf-8"))
        elif parsed.path == "/api/ea/questions":
            setting = qs.get("setting", ["Care Home"])[0]
            profile = qs.get("profile", ["dementia"])[0]
            self._send(200, "application/json; charset=utf-8", json.dumps(get_questions(setting, profile)).encode("utf-8"))
        elif parsed.path == "/api/ea/action-plan":
            setting = qs.get("setting", ["Care Home"])[0]
            profile = qs.get("profile", ["dementia"])[0]
            self._send(200, "application/json; charset=utf-8", json.dumps(_apply_lip_plan(get_action_plan(profile, setting), profile, setting)).encode("utf-8"))
        else:
            self._send(404, "application/json", b'{"error":"not_found"}')

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if parsed.path == "/api/ea/responses":
            res = save_responses(data.get("profile", "dementia"), data.get("setting", "Care Home"), data.get("responses", []))
        elif parsed.path == "/api/ea/load-sample":
            res = load_sample_scores(data.get("profile", "dementia"), data.get("setting", "Care Home"))
        elif parsed.path == "/api/ea/discovery":
            res = run_discovery(data.get("profile", "dementia"), data.get("setting", "Care Home"))
        else:
            self._send(404, "application/json", b'{"error":"not_found"}')
            return
        self._send(200, "application/json; charset=utf-8", json.dumps(res).encode("utf-8"))

    def log_message(self, format, *args):
        return

# --- AUTO_BRIEF_CACHE_AND_BG_REFRESH ---
import threading as _ea_threading
from datetime import datetime as _ea_dt, timezone as _ea_tz

def _ensure_brief_cache_table():
    with get_conn() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ea_brief_cache ("
            "cache_key TEXT PRIMARY KEY, "
            "payload_json TEXT NOT NULL, "
            "updated_at TEXT NOT NULL)"
        )
        conn.commit()

def _save_cached_brief(profile: str, setting: str, res: dict):
    try:
        _ensure_brief_cache_table()
        key = f"{profile}::{setting}"
        now = _ea_dt.now(_ea_tz.utc).isoformat()
        sql = (
            "INSERT INTO ea_brief_cache (cache_key, payload_json, updated_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT (cache_key) DO UPDATE SET "
            "payload_json = EXCLUDED.payload_json, updated_at = EXCLUDED.updated_at"
        )
        with get_conn() as conn:
            conn.execute(sql, (key, json.dumps(res), now))
            conn.commit()
    except Exception:
        pass

def _load_cached_brief(profile: str, setting: str):
    try:
        _ensure_brief_cache_table()
        key = f"{profile}::{setting}"
        with get_conn() as conn:
            row = conn.execute(
                "SELECT payload_json FROM ea_brief_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
        if row:
            raw = row["payload_json"] if isinstance(row, dict) else row[0]
            return json.loads(raw)
    except Exception:
        pass
    return None

_orig_run_discovery = run_discovery
def run_discovery(profile: str, setting: str):
    res = _orig_run_discovery(profile, setting)
    if isinstance(res, dict):
        _save_cached_brief(profile, setting, res)
    return res

_orig_apply_lip_plan = _apply_lip_plan
def _apply_lip_plan(plan: dict, profile: str, setting: str):
    out = _orig_apply_lip_plan(plan, profile, setting)
    cached = _load_cached_brief(profile, setting)
    if isinstance(out, dict) and isinstance(cached, dict):
        for field in ("proactive_brief", "brief", "synthesis", "vitai_brief", "summary"):
            if cached.get(field):
                out[field] = cached[field]
    return out

_orig_save_responses = save_responses
def save_responses(profile: str, setting: str, responses: list):
    res = _orig_save_responses(profile, setting, responses)
    _ea_threading.Thread(target=run_discovery, args=(profile, setting), daemon=True).start()
    return res

if __name__ == "__main__":
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Dementia360-EA + Vitai Core Intelligence running at http://127.0.0.1:{PORT}")
    server.serve_forever()