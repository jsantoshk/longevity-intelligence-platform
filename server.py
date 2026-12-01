"""Serve the Longevity Intelligence Platform (LIP) API Gateway, Hybrid Router, and local AI engine."""

import json
import importlib.util
from fastapi.responses import HTMLResponse
import os
import sqlite3
import re
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import psycopg
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse
from falkordb import FalkorDB
from falkordb.node import Node
from pydantic import BaseModel
from schemas import MergedExtraction

from pipeline import (
    DATABASE_URL,
    FALKORDB_GRAPH,
    FALKORDB_HOST,
    FALKORDB_PORT,
    MAX_CHUNKS,
    OLLAMA_CHAT_URL,
    OLLAMA_MODEL,
    _named,
    chunk_text,
    document_exists,
    ensure_schema,
    extract_chunk,
    read_pdf,
    save_postgres,
    sha256_file,
    write_falkordb,
)

ROOT = Path(__file__).resolve().parent
DASHBOARD = ROOT / "longevity_intelligence_platform.html"
UPLOADS = ROOT / "docs" / "uploads"

# OpenAI-compatible local inference endpoint (works with Ollama today & vLLM in production)
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1").rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", OLLAMA_MODEL)
OLLAMA_EMBED_URL = os.getenv("OLLAMA_EMBED_URL", "http://localhost:11434/api/embed")
EMBED_MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")

# Optional frontier escalation keys for 20% hybrid reasoning
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY", "")
DEFAULT_DEV_KEY = "lip_dev_default_key"

STAGES = [
    "Receive",
    "Validate",
    "Fingerprint",
    "Deduplicate",
    "Parse",
    "Chunk",
    "Extract",
    "Normalize",
    "Store",
    "Graph",
    "Publish",
]

jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()
telemetry_lock = threading.Lock()
telemetry = {"calls": 0, "errors": 0, "total_ms": 0.0}


def _clean_doc_name(path_str: str) -> str:
    name = Path(path_str).name
    return re.sub(r"^[0-9a-f]{32}_", "", name)


def _ensure_vector_and_gateway_schema(conn) -> None:
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS document_chunks (
            id SERIAL PRIMARY KEY,
            document_sha256 TEXT NOT NULL REFERENCES documents(sha256) ON DELETE CASCADE,
            chunk_index INT NOT NULL,
            content TEXT NOT NULL,
            embedding vector(768) NOT NULL
        )
        """
    )
    conn.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS city TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS country TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS sector TEXT NOT NULL DEFAULT 'General'")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS api_clients (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            api_key TEXT NOT NULL UNIQUE,
            tier TEXT NOT NULL DEFAULT 'subscription',
            sector TEXT NOT NULL DEFAULT 'General',
            active BOOLEAN NOT NULL DEFAULT true,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS api_usage (
            id SERIAL PRIMARY KEY,
            client_id INT REFERENCES api_clients(id) ON DELETE SET NULL,
            endpoint TEXT NOT NULL,
            status_code INT NOT NULL,
            latency_ms DOUBLE PRECISION NOT NULL,
            tokens_saved INT NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    # Automatically migrate legacy starter key if present
    conn.execute(
        """
        UPDATE api_clients
        SET name = %s, api_key = %s, sector = %s
        WHERE api_key = 'lip_dev_seniorhub_key'
        """,
        ("LIP Default Client", DEFAULT_DEV_KEY, "General"),
    )
    count = conn.execute("SELECT count(*) FROM api_clients").fetchone()[0]
    if count == 0:
        conn.execute(
            """
            INSERT INTO api_clients (name, api_key, tier, sector)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (api_key) DO NOTHING
            """,
            ("LIP Default Client", DEFAULT_DEV_KEY, "subscription", "General"),
        )


_EMBED_CACHE: dict[str, list[float]] = {}

def _embed_text(text: str, prefix: str = "search_document: ") -> list[float] | None:
    key = f"{prefix}{text[:4000]}"
    if key in _EMBED_CACHE:
        return _EMBED_CACHE[key]
    try:
        res = httpx.post(
            OLLAMA_EMBED_URL,
            json={"model": EMBED_MODEL, "input": key, "keep_alive": "30m"},
            timeout=60,
        )
        res.raise_for_status()
        embeddings = res.json().get("embeddings") or []
        if embeddings:
            if len(_EMBED_CACHE) >= 256:
                _EMBED_CACHE.clear()
            _EMBED_CACHE[key] = embeddings[0]
            return embeddings[0]
        return None
    except Exception:
        return None


def _vec_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def _call_local_llm(system_prompt: str, user_prompt: str) -> str:
    """Call local SLM (uses native Ollama /api/chat for speed & keep_alive; falls back to OpenAI-compatible for vLLM)."""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    if "11434" in LLM_BASE_URL:
        ollama_host = LLM_BASE_URL.split("/v1")[0].rstrip("/")
        res = httpx.post(
            f"{ollama_host}/api/chat",
            json={
                "model": LLM_MODEL,
                "messages": messages,
                "stream": False,
                "think": False,
                "keep_alive": "30m",
                "options": {"temperature": 0.2, "num_predict": 700},
            },
            timeout=180,
        )
        res.raise_for_status()
        return res.json()["message"]["content"]

    res = httpx.post(
        f"{LLM_BASE_URL}/chat/completions",
        json={
            "model": LLM_MODEL,
            "messages": messages,
            "temperature": 0.2,
        },
        timeout=180,
    )
    res.raise_for_status()
    return res.json()["choices"][0]["message"]["content"]


def _call_frontier_llm(provider: str, system_prompt: str, user_prompt: str) -> tuple[str, str] | None:
    """Escalate pre-compressed evidence packet to Claude or Mistral (20% hybrid path)."""
    p = provider.lower().strip()
    if p == "claude" and ANTHROPIC_API_KEY:
        model = os.getenv("ANTHROPIC_MODEL", "claude-3-5-sonnet-latest")
        res = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model,
                "max_tokens": 1024,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            },
            timeout=90,
        )
        res.raise_for_status()
        return res.json()["content"][0]["text"], f"anthropic/{model}"

    if p == "mistral" and MISTRAL_API_KEY:
        model = os.getenv("MISTRAL_MODEL", "mistral-large-latest")
        res = httpx.post(
            "https://api.mistral.ai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {MISTRAL_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.2,
            },
            timeout=90,
        )
        res.raise_for_status()
        return res.json()["choices"][0]["message"]["content"], f"mistral/{model}"

    return None


def _stage_list() -> list[dict]:
    return [
        {"id": index + 1, "name": name, "state": "pending", "detail": ""}
        for index, name in enumerate(STAGES)
    ]


def _update(job_id: str, **fields) -> None:
    with jobs_lock:
        jobs[job_id].update(fields)


def _mark(job_id: str, index: int, state: str, detail: str = "") -> None:
    with jobs_lock:
        stage = jobs[job_id]["stages"][index]
        stage["state"] = state
        stage["detail"] = detail


def _job_snapshot(job_id: str) -> dict:
    with jobs_lock:
        job = jobs[job_id]
        return {
            "id": job_id,
            "status": job["status"],
            "filename": job["filename"],
            "error": job["error"],
            "duplicate": job["duplicate"],
            "sha256": job["sha256"],
            "counts": dict(job["counts"]),
            "stages": [dict(stage) for stage in job["stages"]],
        }


def _skip_rest(job_id: str, start: int, detail: str) -> None:
    for index in range(start, len(STAGES) - 1):
        _mark(job_id, index, "skipped", detail)
    _mark(job_id, len(STAGES) - 1, "done", detail)


def process_pdf(
    job_id: str,
    path: Path,
    city: str = "",
    country: str = "",
    sector: str = "General",
) -> None:
    try:
        _mark(job_id, 0, "done", _clean_doc_name(str(path)))
        data = path.read_bytes()
        ext = path.suffix.lower()
        _mark(job_id, 1, "active", f"Validating {ext or 'file'} format")
        if ext == ".pdf":
            if not data.startswith(b"%PDF"):
                raise ValueError("File is not a valid PDF")
            _mark(job_id, 1, "done", "PDF header confirmed")
        elif ext in (".xlsx", ".xlsm"):
            if not data.startswith(b"PK\x03\x04"):
                raise ValueError("File is not a valid Excel workbook")
            _mark(job_id, 1, "done", "Excel workbook confirmed")
        elif ext == ".csv":
            if not data.strip():
                raise ValueError("CSV file is empty")
            _mark(job_id, 1, "done", "CSV file confirmed")
        elif ext == ".docx":
            if not data.startswith(b"PK\x03\x04"):
                raise ValueError("File is not a valid Word document (.docx)")
            _mark(job_id, 1, "done", "Word document (.docx) confirmed")
        else:
            raise ValueError(f"Unsupported file type: {ext}")

        _mark(job_id, 2, "active", "Hashing file")
        digest = sha256_file(path)
        _update(job_id, sha256=digest)
        _mark(job_id, 2, "done", digest[:16])

        _mark(job_id, 3, "active", "Looking up SHA-256")
        with psycopg.connect(DATABASE_URL) as conn:
            ensure_schema(conn)
            _ensure_vector_and_gateway_schema(conn)
            if document_exists(conn, digest):
                _mark(job_id, 3, "done", "Duplicate found")
                _update(job_id, duplicate=True, status="done")
                _skip_rest(job_id, 4, "Already stored")
                return
            _mark(job_id, 3, "done", "New document")

            _mark(job_id, 4, "active", "Reading pages")
            page_count, text = read_pdf(path)
            if not text:
                raise ValueError("PDF has no extractable text")
            _mark(job_id, 4, "done", f"{page_count} pages")

            _mark(job_id, 5, "active", "Splitting text")
            chunks = chunk_text(text)[:MAX_CHUNKS]
            _mark(job_id, 5, "done", f"{len(chunks)} chunks")

            _mark(job_id, 6, "active", f"Ollama {OLLAMA_MODEL}")
            merged = MergedExtraction()
            with httpx.Client() as client:
                for index, chunk in enumerate(chunks, start=1):
                    _mark(job_id, 6, "active", f"Chunk {index}/{len(chunks)}")
                    merged.add(extract_chunk(client, chunk, index, len(chunks)))
            _mark(job_id, 6, "done", f"{len(chunks)} chunks extracted")

            _mark(job_id, 7, "active", "Deduplicating names")
            dimensions = _named(merged.dimensions)
            kpis = _named(merged.kpis)
            interventions = _named(merged.interventions)
            counts = {
                "dimensions": len(dimensions),
                "kpis": len(kpis),
                "interventions": len(interventions),
            }
            _update(job_id, counts=counts)
            _mark(
                job_id,
                7,
                "done",
                f"{counts['dimensions']} dimensions, {counts['kpis']} KPIs, "
                f"{counts['interventions']} interventions",
            )

            _mark(job_id, 8, "active", "Writing PostgreSQL & Vectors")
            save_postgres(conn, digest, path, page_count, merged)
            conn.execute(
                "UPDATE documents SET city = %s, country = %s, sector = %s WHERE sha256 = %s",
                (city.strip(), country.strip(), sector.strip() or "General", digest),
            )
            embedded_count = 0
            for idx, chunk in enumerate(chunks, start=1):
                vec = _embed_text(chunk, prefix="search_document: ")
                if vec:
                    conn.execute(
                        "INSERT INTO document_chunks (document_sha256, chunk_index, content, embedding) VALUES (%s, %s, %s, %s::vector)",
                        (digest, idx, chunk, _vec_literal(vec)),
                    )
                    embedded_count += 1
            _mark(job_id, 8, "done", f"Rows + {embedded_count} vectors")

            _mark(job_id, 9, "active", f"Graph {FALKORDB_GRAPH}")
            write_falkordb(digest, merged)
            _mark(job_id, 9, "done", "Approved nodes written")

            conn.commit()
            _mark(job_id, 10, "done", "Published to the dashboard")
            _update(job_id, status="done")
    except Exception as exc:
        _update(job_id, status="error", error=str(exc))
        with jobs_lock:
            for stage in jobs[job_id]["stages"]:
                if stage["state"] == "active":
                    stage["state"] = "error"
                    stage["detail"] = str(exc)
                    break


def _postgres_ok() -> dict:
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return {"ok": True, "database": "longevity_db"}
    except Exception as exc:
        return {"ok": False, "database": "longevity_db", "error": str(exc)}


def _falkordb_ok() -> dict:
    try:
        FalkorDB(host=FALKORDB_HOST, port=FALKORDB_PORT).select_graph(FALKORDB_GRAPH).query(
            "RETURN 1"
        )
        return {"ok": True, "graph": FALKORDB_GRAPH}
    except Exception as exc:
        return {"ok": False, "graph": FALKORDB_GRAPH, "error": str(exc)}


def _ollama_ok() -> dict:
    try:
        response = httpx.get("http://localhost:11434/api/tags", timeout=3)
        response.raise_for_status()
        names = [item.get("name", "") for item in response.json().get("models", [])]
        present = any(name == LLM_MODEL or name.startswith(f"{LLM_MODEL}-") for name in names)
        embed_present = any(name.startswith(EMBED_MODEL) for name in names)
        return {"ok": True, "model": LLM_MODEL, "installed": present, "embed_installed": embed_present}
    except Exception as exc:
        return {"ok": False, "model": LLM_MODEL, "error": str(exc)}


def _connect():
    conn = psycopg.connect(DATABASE_URL, connect_timeout=3)
    ensure_schema(conn)
    _ensure_vector_and_gateway_schema(conn)
    return conn


def _log_usage(client_id: int | None, endpoint: str, status_code: int, latency_ms: float, tokens_saved: int = 0) -> None:
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=2) as conn:
            conn.execute(
                """
                INSERT INTO api_usage (client_id, endpoint, status_code, latency_ms, tokens_saved)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (client_id, endpoint, status_code, latency_ms, tokens_saved),
            )
            conn.commit()
    except Exception:
        pass


def require_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> dict:
    """Authenticate external/internal platform clients calling ring-fenced /api/v1/* routes."""
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header")
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT id, name, tier, sector FROM api_clients WHERE api_key = %s AND active = true",
                (x_api_key.strip(),),
            ).fetchone()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not row:
        raise HTTPException(status_code=403, detail="Invalid or inactive API key")
    return {"id": row[0], "name": row[1], "tier": row[2], "sector": row[3]}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    UPLOADS.mkdir(parents=True, exist_ok=True)
    try:
        with _connect() as conn:
            conn.commit()
    except Exception:
        pass
    yield


app = FastAPI(title="Longevity Intelligence Platform (LIP)", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def track_api_telemetry(request: Request, call_next):
    start = time.perf_counter()
    status = 200
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        status = 500
        raise
    finally:
        elapsed_ms = (time.perf_counter() - start) * 1000
        path = request.url.path
        if path.startswith("/api/"):
            with telemetry_lock:
                telemetry["calls"] += 1
                telemetry["total_ms"] += elapsed_ms
                if status >= 400:
                    telemetry["errors"] += 1
            if path.startswith("/api/v1/") and path not in ("/api/v1/clients", "/api/v1/usage"):
                tokens_saved = getattr(request.state, "tokens_saved", None)
                if tokens_saved is None:
                    tokens_saved = 12000 if ("search" in path or "reason" in path or "analyze" in path) else 0
                client_id = getattr(request.state, "client_id", None)
                _log_usage(client_id, path, status, elapsed_ms, tokens_saved if status < 400 else 0)
    return response


class ChatRequest(BaseModel):
    message: str
    channel: str = "web"
    agent_id: int | None = None


class ApprovalRequest(BaseModel):
    kind: str
    name: str
    sha256: str
    approved: bool


class ClientCreateRequest(BaseModel):
    name: str
    tier: str = "subscription"
    sector: str = "General"


class ReasonRequest(BaseModel):
    query: str
    mode: str = "local"  # "local" (80% default) or "hybrid" (20% frontier escalation)
    frontier_provider: str = "claude"  # "claude" or "mistral"
    city: str | None = None
    sector: str | None = None
    # Ephemeral SOLID-PODS personal context (processed in-memory only, never stored)
    user_context: dict[str, Any] | None = None


@app.get("/manifest.json")
def manifest():
    return FileResponse(ROOT / "manifest.json", media_type="application/manifest+json")

@app.get("/")
def serve_root():
    from fastapi.responses import HTMLResponse
    return HTMLResponse(Path("longevity_intelligence_v2.html").read_text())


@app.get("/api/health")
def health():
    return {
        "postgres": _postgres_ok(),
        "falkordb": _falkordb_ok(),
        "ollama": _ollama_ok(),
        "inference_backend": LLM_BASE_URL,
    }


def _semantic_search(
    query: str,
    limit: int = 5,
    city: str | None = None,
    sector: str | None = None,
) -> list[dict]:
    vec = _embed_text(query, prefix="search_query: ")
    if not vec:
        return []
    vec_str = _vec_literal(vec)
    clauses = []
    params: list = [vec_str]
    if city:
        clauses.append("LOWER(doc.city) = LOWER(%s)")
        params.append(city.strip())
    if sector:
        clauses.append("LOWER(doc.sector) = LOWER(%s)")
        params.append(sector.strip())
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.extend([vec_str, limit])

    try:
        with _connect() as conn:
            rows = conn.execute(
                f"""
                SELECT doc.path, c.chunk_index, c.content,
                       1 - (c.embedding <=> %s::vector) AS similarity,
                       doc.city, doc.country, doc.sector
                FROM document_chunks c
                JOIN documents doc ON doc.sha256 = c.document_sha256
                {where_sql}
                ORDER BY c.embedding <=> %s::vector
                LIMIT %s
                """,
                tuple(params),
            ).fetchall()
        return [
            {
                "document": _clean_doc_name(r[0]),
                "chunk": r[1],
                "content": r[2][:500],
                "score": round(float(r[3]), 3),
                "city": r[4],
                "country": r[5],
                "sector": r[6],
            }
            for r in rows
        ]
    except Exception:
        return []


@app.get("/api/search")
def search(
    q: str = Query(..., min_length=2),
    limit: int = 5,
    city: str | None = None,
    sector: str | None = None,
):
    """Semantic vector search across all ingested PDF chunks using pgvector."""
    results = _semantic_search(q, limit=min(limit, 20), city=city, sector=sector)
    return {"query": q, "model": EMBED_MODEL, "results": results}


# --- RING-FENCED COMMERCIAL GATEWAY (/api/v1/*) ---

@app.get("/api/v1/clients")
def list_clients():
    """List registered B2B/B2G API clients and their billing tiers."""
    try:
        with _connect() as conn:
            rows = conn.execute(
                """
                SELECT c.id, c.name, c.api_key, c.tier, c.sector, c.active, c.created_at,
                       COUNT(u.id) AS calls, COALESCE(SUM(u.tokens_saved), 0) AS tokens_saved
                FROM api_clients c
                LEFT JOIN api_usage u ON u.client_id = c.id
                GROUP BY c.id
                ORDER BY c.created_at DESC
                """
            ).fetchall()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "clients": [
            {
                "id": r[0],
                "name": r[1],
                "api_key_preview": r[2][:10] + "…" + r[2][-4:],
                "tier": r[3],
                "sector": r[4],
                "active": r[5],
                "created_at": r[6].isoformat(),
                "calls": r[7],
                "tokens_saved": r[8],
            }
            for r in rows
        ]
    }


@app.post("/api/v1/clients")
def create_client(body: ClientCreateRequest):
    """Mint a new X-API-Key for an internal or external platform client."""
    tier = body.tier if body.tier in ("subscription", "per_access") else "subscription"
    api_key = f"lip_{secrets.token_hex(16)}"
    try:
        with _connect() as conn:
            row = conn.execute(
                """
                INSERT INTO api_clients (name, api_key, tier, sector)
                VALUES (%s, %s, %s, %s)
                RETURNING id, created_at
                """,
                (body.name.strip(), api_key, tier, body.sector.strip() or "General"),
            ).fetchone()
            conn.commit()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "id": row[0],
        "name": body.name.strip(),
        "api_key": api_key,
        "tier": tier,
        "sector": body.sector.strip(),
        "created_at": row[1].isoformat(),
    }


@app.get("/api/v1/search")
def v1_search(
    request: Request,
    q: str = Query(..., min_length=2),
    limit: int = 5,
    city: str | None = None,
    sector: str | None = None,
    client: dict = Depends(require_api_key),
):
    """Ring-fenced semantic search endpoint for external platforms (requires X-API-Key)."""
    request.state.client_id = client["id"]
    results = _semantic_search(q, limit=min(limit, 20), city=city, sector=sector)
    return {
        "client": client["name"],
        "tier": client["tier"],
        "query": q,
        "model": EMBED_MODEL,
        "results": results,
    }


@app.post("/api/v1/reason")
def v1_reason(
    request: Request,
    body: ReasonRequest,
    client: dict = Depends(require_api_key),
):
    """80/20 Hybrid Reasoning Engine with stateless SOLID-PODS user_context injection."""
    request.state.client_id = client["id"]
    query = body.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query is empty")

    hits = _semantic_search(query, limit=4, city=body.city, sector=body.sector)
    ontology_ctx = _context()
    passages_txt = (
        "\n\n".join(
            f"[{h['document']} | chunk {h['chunk']} | match {h['score']}]\n{h['content']}"
            for h in hits
        )
        if hits
        else "No vector passages indexed yet."
    )

    solid_block = ""
    if body.user_context:
        solid_block = (
            "\n\nEphemeral User Context (from consented SOLID Pod — personalize guidance "
            "responsibly and do not fabricate clinical diagnoses):\n"
            + json.dumps(body.user_context, ensure_ascii=False)[:1500]
        )

    system_prompt = (
        "You are the Longevity Intelligence Platform (LIP) composite reasoning engine. "
        "Provide evidence-grounded, actionable guidance strictly using the approved ontology "
        "and retrieved passages below. Always cite exact source filenames in brackets—e.g. [report.pdf]. "
        "If ephemeral user context is supplied, tailor recommendations to it safely.\n\n"
        f"Approved Longevity Ontology:\n{ontology_ctx}\n\n"
        f"Top Semantic Passages:\n{passages_txt}"
        f"{solid_block}"
    )

    mode_requested = body.mode.lower().strip()
    mode_executed = "local"
    model_used = f"local/{LLM_MODEL}"
    fallback_note = ""

    try:
        if mode_requested == "hybrid":
            frontier = _call_frontier_llm(body.frontier_provider, system_prompt, query)
            if frontier:
                answer, model_used = frontier
                mode_executed = "hybrid"
            else:
                answer = _call_local_llm(system_prompt, query)
                fallback_note = f"Frontier key for '{body.frontier_provider}' not configured; executed locally."
        else:
            answer = _call_local_llm(system_prompt, query)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Inference error: {exc}") from exc

    tokens_saved = 45000 if mode_executed == "local" else 38000
    request.state.tokens_saved = tokens_saved

    return {
        "client": client["name"],
        "tier": client["tier"],
        "mode_requested": mode_requested,
        "mode_executed": mode_executed,
        "model_used": model_used,
        "fallback_note": fallback_note or None,
        "pii_stored": False,
        "solid_pod_context_used": bool(body.user_context),
        "evidence_hits": len(hits),
        "tokens_saved_estimate": tokens_saved,
        "answer": answer,
    }


@app.get("/api/v1/usage")
def v1_usage(request: Request, client: dict = Depends(require_api_key)):
    """Return persistent usage and frontier token cost savings for the authenticated client."""
    request.state.client_id = client["id"]
    try:
        with _connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*), COALESCE(AVG(latency_ms), 0), COALESCE(SUM(tokens_saved), 0)
                FROM api_usage
                WHERE client_id = %s
                """,
                (client["id"],),
            ).fetchone()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    tokens_saved = int(row[2])
    est_usd_saved = round((tokens_saved / 1_000_000) * 10.0, 4)
    return {
        "client": client["name"],
        "tier": client["tier"],
        "total_calls": row[0],
        "avg_latency_ms": round(float(row[1]), 1),
        "tokens_saved": tokens_saved,
        "est_frontier_cost_saved_usd": est_usd_saved,
    }


@app.get("/api/metrics")
def metrics():
    """Return stable LIP component health, maturity, and telemetry for web & mobile apps."""
    doc_count = page_count = dim_count = kpi_count = int_count = approved_count = 0
    edge_count = vector_count = client_count = total_tokens_saved = 0

    try:
        with _connect() as conn:
            doc_count, page_count = conn.execute(
                "SELECT count(*), COALESCE(sum(page_count), 0) FROM documents"
            ).fetchone()
            dim_count = conn.execute("SELECT count(*) FROM dimensions").fetchone()[0]
            kpi_count = conn.execute("SELECT count(*) FROM kpis").fetchone()[0]
            int_count = conn.execute("SELECT count(*) FROM interventions").fetchone()[0]
            vector_count = conn.execute("SELECT count(*) FROM document_chunks").fetchone()[0]
            client_count = conn.execute("SELECT count(*) FROM api_clients WHERE active = true").fetchone()[0]
            total_tokens_saved = conn.execute("SELECT COALESCE(SUM(tokens_saved), 0) FROM api_usage").fetchone()[0]
            approved_count = conn.execute(
                """
                SELECT
                    (SELECT count(*) FROM dimensions WHERE approved = true) +
                    (SELECT count(*) FROM kpis WHERE approved = true) +
                    (SELECT count(*) FROM interventions WHERE approved = true)
                """
            ).fetchone()[0]
    except Exception:
        pass

    try:
        selected = FalkorDB(host=FALKORDB_HOST, port=FALKORDB_PORT).select_graph(FALKORDB_GRAPH)
        res = selected.query("MATCH ()-[r]->() RETURN count(r)").result_set
        edge_count = int(res[0][0]) if res else 0
    except Exception:
        pass

    entities = dim_count + kpi_count + int_count
    coverage = round((approved_count / entities) * 100) if entities else 0
    est_tokens = int(page_count) * 450

    with telemetry_lock:
        calls = telemetry["calls"]
        avg_latency = round(telemetry["total_ms"] / calls) if calls else 0
        error_rate = round((telemetry["errors"] / calls) * 100, 1) if calls else 0.0

    ollama = _ollama_ok()
    models_count = (1 if ollama.get("installed") else 0) + (1 if ollama.get("embed_installed") else 0)

    ontology_pct = min(100, 20 + min(80, entities * 4)) if entities else 10
    corpus_pct = min(100, 20 + min(60, doc_count * 15) + (20 if vector_count > 0 else 0)) if doc_count else 10
    ai_pct = 70 if models_count >= 2 else (40 if ollama.get("ok") else 10)
    app_pct = 75 if (client_count > 0 and error_rate < 5.0 and doc_count > 0) else 40
    maturity = round((ontology_pct + corpus_pct + ai_pct + app_pct) / 4)

    return {
        "maturity": maturity,
        "ontology": {
            "entities": entities,
            "relationships": edge_count,
            "coverage": coverage,
            "roadmap": ontology_pct,
        },
        "corpus": {
            "documents": doc_count,
            "pages": page_count,
            "tokens": est_tokens,
            "vectors": vector_count,
            "avg_quality": coverage if entities else 0,
            "roadmap": corpus_pct,
        },
        "ai_layer": {
            "models": models_count,
            "active_model": LLM_MODEL,
            "embed_model": EMBED_MODEL,
            "evaluations": 1 if entities else 0,
            "avg_score": coverage if entities else 0,
            "roadmap": ai_pct,
        },
        "applications": {
            "api_calls": calls,
            "active_clients": client_count,
            "tokens_saved": int(total_tokens_saved),
            "avg_latency_ms": avg_latency,
            "error_rate": error_rate,
            "roadmap": app_pct,
        },
    }


@app.get("/api/extractions")
def extractions():
    query = """
        SELECT kind, name, detail, extra, approved, path, sha256
        FROM (
            SELECT 'Dimension' AS kind, d.name, d.description AS detail, '' AS extra,
                   d.approved, doc.path, doc.sha256
            FROM dimensions d
            JOIN documents doc ON doc.sha256 = d.document_sha256
            UNION ALL
            SELECT 'KPI', k.name, k.description, trim(both ' · ' FROM concat_ws(' · ', k.dimension, k.unit)),
                   k.approved, doc.path, doc.sha256
            FROM kpis k
            JOIN documents doc ON doc.sha256 = k.document_sha256
            UNION ALL
            SELECT 'Intervention', i.name, i.description, i.target_kpi,
                   i.approved, doc.path, doc.sha256
            FROM interventions i
            JOIN documents doc ON doc.sha256 = i.document_sha256
        ) rows
        ORDER BY kind, name
    """
    try:
        with _connect() as conn:
            rows = conn.execute(query).fetchall()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "items": [
            {
                "kind": row[0],
                "name": row[1],
                "detail": row[2],
                "extra": row[3],
                "approved": row[4],
                "document": _clean_doc_name(row[5]),
                "sha256": row[6],
            }
            for row in rows
        ]
    }


@app.post("/api/extractions/approve")
def toggle_approval(body: ApprovalRequest):
    table_map = {
        "Dimension": "dimensions",
        "KPI": "kpis",
        "Intervention": "interventions",
    }
    table = table_map.get(body.kind)
    if not table:
        raise HTTPException(status_code=400, detail="Invalid kind")

    try:
        with _connect() as conn:
            conn.execute(
                f"UPDATE {table} SET approved = %s WHERE document_sha256 = %s AND name = %s",
                (body.approved, body.sha256, body.name),
            )
            still_approved = conn.execute(
                f"SELECT count(*) FROM {table} WHERE name = %s AND approved = true",
                (body.name,),
            ).fetchone()[0]

            row = None
            if body.approved:
                if body.kind == "Dimension":
                    row = conn.execute(
                        "SELECT description FROM dimensions WHERE document_sha256 = %s AND name = %s",
                        (body.sha256, body.name),
                    ).fetchone()
                elif body.kind == "KPI":
                    row = conn.execute(
                        "SELECT dimension, unit, description FROM kpis WHERE document_sha256 = %s AND name = %s",
                        (body.sha256, body.name),
                    ).fetchone()
                elif body.kind == "Intervention":
                    row = conn.execute(
                        "SELECT target_kpi, description FROM interventions WHERE document_sha256 = %s AND name = %s",
                        (body.sha256, body.name),
                    ).fetchone()
            conn.commit()

        graph = FalkorDB(host=FALKORDB_HOST, port=FALKORDB_PORT).select_graph(FALKORDB_GRAPH)
        if not body.approved and still_approved == 0:
            graph.query(
                f"MATCH (n:{body.kind} {{name: $name}}) DETACH DELETE n",
                {"name": body.name},
            )
        elif body.approved and row is not None:
            if body.kind == "Dimension":
                graph.query(
                    "MERGE (d:Dimension {name: $name}) SET d.description = $desc, d.document_sha256 = $sha",
                    {"name": body.name, "desc": row[0], "sha": body.sha256},
                )
            elif body.kind == "KPI":
                dim, unit, desc = row
                graph.query(
                    "MERGE (k:KPI {name: $name}) SET k.dimension = $dim, k.unit = $unit, k.description = $desc, k.document_sha256 = $sha",
                    {"name": body.name, "dim": dim, "unit": unit, "desc": desc, "sha": body.sha256},
                )
                if dim.strip():
                    graph.query(
                        "MATCH (k:KPI {name: $kpi}), (d:Dimension {name: $dim}) MERGE (k)-[:BELONGS_TO]->(d)",
                        {"kpi": body.name, "dim": dim.strip()},
                    )
            elif body.kind == "Intervention":
                target_kpi, desc = row
                graph.query(
                    "MERGE (i:Intervention {name: $name}) SET i.target_kpi = $kpi, i.description = $desc, i.document_sha256 = $sha",
                    {"name": body.name, "kpi": target_kpi, "desc": desc, "sha": body.sha256},
                )
                if target_kpi.strip():
                    graph.query(
                        "MATCH (i:Intervention {name: $iv}), (k:KPI {name: $kpi}) MERGE (i)-[:TARGETS]->(k)",
                        {"iv": body.name, "kpi": target_kpi.strip()},
                    )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return {"ok": True, "approved": body.approved}


@app.get("/api/documents")
def documents():
    query = """
        SELECT doc.sha256, doc.path, doc.page_count, doc.created_at,
               doc.city, doc.country, doc.sector,
               (SELECT count(*) FROM dimensions d WHERE d.document_sha256 = doc.sha256),
               (SELECT count(*) FROM kpis k WHERE k.document_sha256 = doc.sha256),
               (SELECT count(*) FROM interventions i WHERE i.document_sha256 = doc.sha256)
        FROM documents doc
        ORDER BY doc.created_at DESC
    """
    try:
        with _connect() as conn:
            rows = conn.execute(query).fetchall()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "documents": [
            {
                "sha256": row[0],
                "name": _clean_doc_name(row[1]),
                "pages": row[2],
                "created_at": row[3].isoformat(),
                "city": row[4],
                "country": row[5],
                "sector": row[6],
                "dimensions": row[7],
                "kpis": row[8],
                "interventions": row[9],
            }
            for row in rows
        ]
    }


@app.delete("/api/documents/{sha256}")
def delete_document(sha256: str):
    """Remove a document and its nodes from PostgreSQL and FalkorDB."""
    try:
        with _connect() as conn:
            conn.execute("DELETE FROM documents WHERE sha256 = %s", (sha256,))
            conn.commit()
        graph = FalkorDB(host=FALKORDB_HOST, port=FALKORDB_PORT).select_graph(FALKORDB_GRAPH)
        graph.query("MATCH (n {document_sha256: $sha}) DETACH DELETE n", {"sha": sha256})
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"ok": True}


def _node_payload(node: Node) -> dict:
    labels = node.labels or ["Entity"]
    properties = {}
    for key, value in (node.properties or {}).items():
        if isinstance(value, bytes):
            value = value.decode()
        properties[str(key)] = value
    return {
        "id": node.id,
        "label": labels[0],
        "name": str(properties.get("name") or node.id),
        "properties": properties,
    }


@app.get("/api/graph")
def graph():
    try:
        selected = FalkorDB(host=FALKORDB_HOST, port=FALKORDB_PORT).select_graph(FALKORDB_GRAPH)
        nodes: dict[int, dict] = {}
        for row in selected.query("MATCH (n) RETURN n").result_set:
            if isinstance(row[0], Node):
                payload = _node_payload(row[0])
                nodes[payload["id"]] = payload
        edges = []
        for row in selected.query("MATCH (a)-[r]->(b) RETURN a, r, b").result_set:
            source, relation, target = row
            if not isinstance(source, Node) or not isinstance(target, Node):
                continue
            edges.append(
                {
                    "source": source.id,
                    "target": target.id,
                    "type": getattr(relation, "relation", str(relation)),
                }
            )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"nodes": list(nodes.values()), "edges": edges}


@app.post("/api/upload")
async def upload(
    file: UploadFile = File(...),
    city: str = Form(default=""),
    country: str = Form(default=""),
    sector: str = Form(default="General"),
):
    name = Path(file.filename or "report.pdf").name
    if not name.lower().endswith((".pdf", ".docx", ".xlsx", ".xlsm", ".csv")):
        raise HTTPException(status_code=400, detail="Upload a PDF, Word (.docx), Excel (.xlsx), or CSV file")
    job_id = uuid.uuid4().hex
    path = UPLOADS / f"{job_id}_{name}"
    path.write_bytes(await file.read())
    with jobs_lock:
        jobs[job_id] = {
            "status": "running",
            "filename": name,
            "error": "",
            "duplicate": False,
            "sha256": "",
            "counts": {"dimensions": 0, "kpis": 0, "interventions": 0},
            "stages": _stage_list(),
        }
    _mark(job_id, 0, "active", name)
    threading.Thread(
        target=process_pdf,
        args=(job_id, path, city, country, sector),
        daemon=True,
    ).start()
    return {"job_id": job_id}


@app.get("/api/jobs/{job_id}")
def job(job_id: str):
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
    return _job_snapshot(job_id)


def _context() -> str:
    try:
        with _connect() as conn:
            rows = conn.execute(
                """
                SELECT 'Dimension' AS kind, d.name, '' AS link, d.description, doc.path
                FROM dimensions d
                JOIN documents doc ON doc.sha256 = d.document_sha256
                WHERE d.approved = true
                UNION ALL
                SELECT 'KPI', k.name, k.dimension, k.description, doc.path
                FROM kpis k
                JOIN documents doc ON doc.sha256 = k.document_sha256
                WHERE k.approved = true
                UNION ALL
                SELECT 'Intervention', i.name, i.target_kpi, i.description, doc.path
                FROM interventions i
                JOIN documents doc ON doc.sha256 = i.document_sha256
                WHERE i.approved = true
                ORDER BY kind, name
                LIMIT 60
                """
            ).fetchall()
    except Exception as exc:
        return f"Stored extractions are unavailable: {exc}"
    if not rows:
        return "No approved extractions are stored yet."
    lines = [
        f"[{_clean_doc_name(path)}] {kind}: {name}"
        + (f" (linked to: {link})" if link else "")
        + f" — {description}"
        for kind, name, link, description, path in rows
    ]
    return "\n".join(lines)



class GuardrailPayload(BaseModel):
    name: str
    rule_type: str = "policy"
    rule_text: str
    enabled: bool = True


_CHANNEL_INSTRUCTIONS = {
    "web": "",
    "mobile": (
        "Channel format (Mobile App): Keep paragraphs concise and scannable with short bullet points "
        "and clear next steps suitable for a phone screen."
    ),
    "whatsapp": (
        "Channel format (WhatsApp): Write in a warm, conversational messaging style. Use short paragraphs, "
        "simple bullet points, and avoid wide Markdown tables."
    ),
    "email": (
        "Channel format (Email): Format as a ready-to-send email starting with 'Subject: ...', "
        "followed by a polite greeting, structured body, and a clear sign-off."
    ),
    "sms": (
        "Channel format (SMS): Reply in plain text only (no Markdown, no asterisks, no bullet symbols). "
        "Keep the entire reply concise—under 320 characters if possible."
    ),
}


def _ensure_guardrails_schema(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lip_guardrails (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            rule_type TEXT NOT NULL DEFAULT 'policy',
            rule_text TEXT NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    count = conn.execute("SELECT COUNT(*) FROM lip_guardrails").fetchone()[0]
    if count == 0:
        conn.cursor().executemany(
            "INSERT INTO lip_guardrails (name, rule_type, rule_text, enabled) VALUES (%s, %s, %s, %s)",
            [
                (
                    "No Clinical Diagnosis",
                    "safety",
                    "Never diagnose medical conditions or prescribe medication; advise consulting a qualified clinician for personal medical decisions.",
                    True,
                ),
                (
                    "Plain-English Clarity",
                    "tone",
                    "Use clear, everyday language and avoid internal technical jargon like graph nodes, vectors, or chunks.",
                    True,
                ),
                (
                    "Transparent Sourcing",
                    "grounding",
                    "Never fabricate document names or statistics. Clearly distinguish indexed report evidence from general best practice.",
                    True,
                ),
            ],
        )
    conn.commit()


def _get_active_guardrails() -> list[dict]:
    try:
        with _connect() as conn:
            _ensure_guardrails_schema(conn)
            rows = conn.execute(
                "SELECT id, name, rule_type, rule_text FROM lip_guardrails WHERE enabled = TRUE ORDER BY id ASC"
            ).fetchall()
            return [
                {"id": r[0], "name": r[1], "rule_type": r[2], "rule_text": r[3]}
                for r in rows
            ]
    except Exception:
        return []


@app.get("/static/lip_admin_omni.js")
def serve_admin_omni_js():
    js_path = ROOT / "static" / "lip_admin_omni.js"
    if not js_path.exists():
        raise HTTPException(status_code=404, detail="lip_admin_omni.js not found")
    return FileResponse(js_path, media_type="application/javascript")


@app.get("/api/admin/guardrails")
def list_guardrails(page: int = 1, page_size: int = 10, q: str = ""):
    page = max(1, page)
    page_size = max(1, min(100, page_size))
    offset = (page - 1) * page_size
    search = f"%{q.strip()}%"
    with _connect() as conn:
        _ensure_guardrails_schema(conn)
        if q.strip():
            total = conn.execute(
                "SELECT COUNT(*) FROM lip_guardrails WHERE name ILIKE %s OR rule_text ILIKE %s OR rule_type ILIKE %s",
                (search, search, search),
            ).fetchone()[0]
            rows = conn.execute(
                """
                SELECT id, name, rule_type, rule_text, enabled, created_at
                FROM lip_guardrails
                WHERE name ILIKE %s OR rule_text ILIKE %s OR rule_type ILIKE %s
                ORDER BY id DESC LIMIT %s OFFSET %s
                """,
                (search, search, search, page_size, offset),
            ).fetchall()
        else:
            total = conn.execute("SELECT COUNT(*) FROM lip_guardrails").fetchone()[0]
            rows = conn.execute(
                """
                SELECT id, name, rule_type, rule_text, enabled, created_at
                FROM lip_guardrails
                ORDER BY id DESC LIMIT %s OFFSET %s
                """,
                (page_size, offset),
            ).fetchall()
    return {
        "items": [
            {
                "id": r[0],
                "name": r[1],
                "rule_type": r[2],
                "rule_text": r[3],
                "enabled": r[4],
                "created_at": r[5].isoformat() if r[5] else None,
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total + page_size - 1) // page_size),
    }


@app.post("/api/admin/guardrails")
def create_guardrail(body: GuardrailPayload):
    if not body.name.strip() or not body.rule_text.strip():
        raise HTTPException(status_code=400, detail="Name and rule_text are required")
    with _connect() as conn:
        _ensure_guardrails_schema(conn)
        row = conn.execute(
            """
            INSERT INTO lip_guardrails (name, rule_type, rule_text, enabled)
            VALUES (%s, %s, %s, %s)
            RETURNING id, name, rule_type, rule_text, enabled, created_at
            """,
            (body.name.strip(), body.rule_type.strip() or "policy", body.rule_text.strip(), body.enabled),
        ).fetchone()
        conn.commit()
    return {
        "id": row[0],
        "name": row[1],
        "rule_type": row[2],
        "rule_text": row[3],
        "enabled": row[4],
        "created_at": row[5].isoformat() if row[5] else None,
    }


@app.put("/api/admin/guardrails/{guardrail_id}")
def update_guardrail(guardrail_id: int, body: GuardrailPayload):
    with _connect() as conn:
        _ensure_guardrails_schema(conn)
        row = conn.execute(
            """
            UPDATE lip_guardrails
            SET name = %s, rule_type = %s, rule_text = %s, enabled = %s
            WHERE id = %s
            RETURNING id, name, rule_type, rule_text, enabled, created_at
            """,
            (body.name.strip(), body.rule_type.strip() or "policy", body.rule_text.strip(), body.enabled, guardrail_id),
        ).fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=404, detail="Guardrail not found")
    return {
        "id": row[0],
        "name": row[1],
        "rule_type": row[2],
        "rule_text": row[3],
        "enabled": row[4],
        "created_at": row[5].isoformat() if row[5] else None,
    }


@app.delete("/api/admin/guardrails/{guardrail_id}")
def delete_guardrail(guardrail_id: int):
    with _connect() as conn:
        _ensure_guardrails_schema(conn)
        deleted = conn.execute(
            "DELETE FROM lip_guardrails WHERE id = %s RETURNING id", (guardrail_id,)
        ).fetchone()
        conn.commit()
    if not deleted:
        raise HTTPException(status_code=404, detail="Guardrail not found")
    return {"deleted": True, "id": guardrail_id}


class UserPayload(BaseModel):
    name: str
    email: str
    role: str = "viewer"
    status: str = "active"


class PersonaPayload(BaseModel):
    name: str
    tone: str = "warm, practical"
    system_instructions: str


class AgentPayload(BaseModel):
    name: str
    model: str = LLM_MODEL
    persona_id: int | None = None
    status: str = "active"


def _ensure_rbac_schema(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lip_users (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL DEFAULT 'viewer',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lip_personas (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            tone TEXT NOT NULL DEFAULT 'warm, practical',
            system_instructions TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lip_agents (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT 'gemma4:26b',
            persona_id INTEGER REFERENCES lip_personas(id) ON DELETE SET NULL,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    cur = conn.cursor()
    if conn.execute("SELECT COUNT(*) FROM lip_users").fetchone()[0] == 0:
        cur.executemany(
            "INSERT INTO lip_users (name, email, role, status) VALUES (%s, %s, %s, %s)",
            [
                ("Platform Admin", "admin@lip.local", "admin", "active"),
                ("Policy Analyst", "analyst@lip.local", "editor", "active"),
            ],
        )
    if conn.execute("SELECT COUNT(*) FROM lip_personas").fetchone()[0] == 0:
        cur.executemany(
            "INSERT INTO lip_personas (name, tone, system_instructions) VALUES (%s, %s, %s)",
            [
                (
                    "Longevity Advisor",
                    "Warm, plain-English, practical",
                    "Give clear, encouraging, step-by-step guidance tailored to healthy ageing and community well-being.",
                ),
                (
                    "Policy Strategist",
                    "Executive, structured, evidence-led",
                    "Prioritize municipal benchmarks, measurable KPIs, budget trade-offs, and phased implementation plans.",
                ),
            ],
        )
    if conn.execute("SELECT COUNT(*) FROM lip_agents").fetchone()[0] == 0:
        p_rows = conn.execute("SELECT id, name FROM lip_personas ORDER BY id ASC").fetchall()
        p1 = p_rows[0][0] if len(p_rows) > 0 else None
        p2 = p_rows[1][0] if len(p_rows) > 1 else p1
        cur.executemany(
            "INSERT INTO lip_agents (name, model, persona_id, status) VALUES (%s, %s, %s, %s)",
            [
                ("LIP Core Advisor", LLM_MODEL, p1, "active"),
                ("AFI Policy Agent", LLM_MODEL, p2, "active"),
            ],
        )
    conn.commit()


def _get_agent_persona(agent_id: int | None) -> dict | None:
    if not agent_id:
        return None
    try:
        with _connect() as conn:
            _ensure_rbac_schema(conn)
            row = conn.execute(
                """
                SELECT a.id, a.name, p.name, p.tone, p.system_instructions
                FROM lip_agents a
                LEFT JOIN lip_personas p ON a.persona_id = p.id
                WHERE a.id = %s AND a.status = 'active'
                """,
                (agent_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "agent_id": row[0],
                "agent_name": row[1],
                "persona_name": row[2],
                "tone": row[3],
                "system_instructions": row[4],
            }
    except Exception:
        return None


@app.get("/static/lip_rbac.js")
def serve_rbac_js():
    js_path = ROOT / "static" / "lip_rbac.js"
    if not js_path.exists():
        raise HTTPException(status_code=404, detail="lip_rbac.js not found")
    return FileResponse(js_path, media_type="application/javascript")


# --- USERS CRUD ---
@app.get("/api/admin/users")
def list_users(page: int = 1, page_size: int = 10, q: str = ""):
    page, page_size = max(1, page), max(1, min(100, page_size))
    offset, search = (page - 1) * page_size, f"%{q.strip()}%"
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        if q.strip():
            total = conn.execute(
                "SELECT COUNT(*) FROM lip_users WHERE name ILIKE %s OR email ILIKE %s OR role ILIKE %s",
                (search, search, search),
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT id, name, email, role, status, created_at FROM lip_users WHERE name ILIKE %s OR email ILIKE %s OR role ILIKE %s ORDER BY id DESC LIMIT %s OFFSET %s",
                (search, search, search, page_size, offset),
            ).fetchall()
        else:
            total = conn.execute("SELECT COUNT(*) FROM lip_users").fetchone()[0]
            rows = conn.execute(
                "SELECT id, name, email, role, status, created_at FROM lip_users ORDER BY id DESC LIMIT %s OFFSET %s",
                (page_size, offset),
            ).fetchall()
    return {
        "items": [{"id": r[0], "name": r[1], "email": r[2], "role": r[3], "status": r[4], "created_at": r[5].isoformat() if r[5] else None} for r in rows],
        "total": total, "page": page, "page_size": page_size, "total_pages": max(1, (total + page_size - 1) // page_size),
    }


@app.post("/api/admin/users")
def create_user(body: UserPayload):
    if not body.name.strip() or not body.email.strip():
        raise HTTPException(status_code=400, detail="Name and email are required")
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        try:
            row = conn.execute(
                "INSERT INTO lip_users (name, email, role, status) VALUES (%s, %s, %s, %s) RETURNING id, name, email, role, status, created_at",
                (body.name.strip(), body.email.strip().lower(), body.role.strip() or "viewer", body.status.strip() or "active"),
            ).fetchone()
            conn.commit()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not create user: {exc}") from exc
    return {"id": row[0], "name": row[1], "email": row[2], "role": row[3], "status": row[4], "created_at": row[5].isoformat() if row[5] else None}


@app.put("/api/admin/users/{user_id}")
def update_user(user_id: int, body: UserPayload):
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        row = conn.execute(
            "UPDATE lip_users SET name=%s, email=%s, role=%s, status=%s WHERE id=%s RETURNING id, name, email, role, status, created_at",
            (body.name.strip(), body.email.strip().lower(), body.role.strip() or "viewer", body.status.strip() or "active", user_id),
        ).fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    return {"id": row[0], "name": row[1], "email": row[2], "role": row[3], "status": row[4], "created_at": row[5].isoformat() if row[5] else None}


@app.delete("/api/admin/users/{user_id}")
def delete_user(user_id: int):
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        row = conn.execute("DELETE FROM lip_users WHERE id=%s RETURNING id", (user_id,)).fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    return {"deleted": True, "id": user_id}


# --- PERSONAS CRUD ---
@app.get("/api/admin/personas")
def list_personas(page: int = 1, page_size: int = 10, q: str = ""):
    page, page_size = max(1, page), max(1, min(100, page_size))
    offset, search = (page - 1) * page_size, f"%{q.strip()}%"
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        if q.strip():
            total = conn.execute(
                "SELECT COUNT(*) FROM lip_personas WHERE name ILIKE %s OR tone ILIKE %s OR system_instructions ILIKE %s",
                (search, search, search),
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT id, name, tone, system_instructions, created_at FROM lip_personas WHERE name ILIKE %s OR tone ILIKE %s OR system_instructions ILIKE %s ORDER BY id DESC LIMIT %s OFFSET %s",
                (search, search, search, page_size, offset),
            ).fetchall()
        else:
            total = conn.execute("SELECT COUNT(*) FROM lip_personas").fetchone()[0]
            rows = conn.execute(
                "SELECT id, name, tone, system_instructions, created_at FROM lip_personas ORDER BY id DESC LIMIT %s OFFSET %s",
                (page_size, offset),
            ).fetchall()
    return {
        "items": [{"id": r[0], "name": r[1], "tone": r[2], "system_instructions": r[3], "created_at": r[4].isoformat() if r[4] else None} for r in rows],
        "total": total, "page": page, "page_size": page_size, "total_pages": max(1, (total + page_size - 1) // page_size),
    }


@app.post("/api/admin/personas")
def create_persona(body: PersonaPayload):
    if not body.name.strip() or not body.system_instructions.strip():
        raise HTTPException(status_code=400, detail="Name and system_instructions are required")
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        row = conn.execute(
            "INSERT INTO lip_personas (name, tone, system_instructions) VALUES (%s, %s, %s) RETURNING id, name, tone, system_instructions, created_at",
            (body.name.strip(), body.tone.strip() or "warm, practical", body.system_instructions.strip()),
        ).fetchone()
        conn.commit()
    return {"id": row[0], "name": row[1], "tone": row[2], "system_instructions": row[3], "created_at": row[4].isoformat() if row[4] else None}


@app.put("/api/admin/personas/{persona_id}")
def update_persona(persona_id: int, body: PersonaPayload):
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        row = conn.execute(
            "UPDATE lip_personas SET name=%s, tone=%s, system_instructions=%s WHERE id=%s RETURNING id, name, tone, system_instructions, created_at",
            (body.name.strip(), body.tone.strip() or "warm, practical", body.system_instructions.strip(), persona_id),
        ).fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=404, detail="Persona not found")
    return {"id": row[0], "name": row[1], "tone": row[2], "system_instructions": row[3], "created_at": row[4].isoformat() if row[4] else None}


@app.delete("/api/admin/personas/{persona_id}")
def delete_persona(persona_id: int):
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        row = conn.execute("DELETE FROM lip_personas WHERE id=%s RETURNING id", (persona_id,)).fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=404, detail="Persona not found")
    return {"deleted": True, "id": persona_id}


# --- AGENTS CRUD ---
@app.get("/api/admin/agents")
def list_agents(page: int = 1, page_size: int = 10, q: str = ""):
    page, page_size = max(1, page), max(1, min(100, page_size))
    offset, search = (page - 1) * page_size, f"%{q.strip()}%"
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        if q.strip():
            total = conn.execute(
                "SELECT COUNT(*) FROM lip_agents WHERE name ILIKE %s OR model ILIKE %s OR status ILIKE %s",
                (search, search, search),
            ).fetchone()[0]
            rows = conn.execute(
                """
                SELECT a.id, a.name, a.model, a.persona_id, p.name, a.status, a.created_at
                FROM lip_agents a LEFT JOIN lip_personas p ON a.persona_id = p.id
                WHERE a.name ILIKE %s OR a.model ILIKE %s OR a.status ILIKE %s
                ORDER BY a.id DESC LIMIT %s OFFSET %s
                """,
                (search, search, search, page_size, offset),
            ).fetchall()
        else:
            total = conn.execute("SELECT COUNT(*) FROM lip_agents").fetchone()[0]
            rows = conn.execute(
                """
                SELECT a.id, a.name, a.model, a.persona_id, p.name, a.status, a.created_at
                FROM lip_agents a LEFT JOIN lip_personas p ON a.persona_id = p.id
                ORDER BY a.id DESC LIMIT %s OFFSET %s
                """,
                (page_size, offset),
            ).fetchall()
    return {
        "items": [{"id": r[0], "name": r[1], "model": r[2], "persona_id": r[3], "persona_name": r[4], "status": r[5], "created_at": r[6].isoformat() if r[6] else None} for r in rows],
        "total": total, "page": page, "page_size": page_size, "total_pages": max(1, (total + page_size - 1) // page_size),
    }


@app.post("/api/admin/agents")
def create_agent(body: AgentPayload):
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="Agent name is required")
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        row = conn.execute(
            "INSERT INTO lip_agents (name, model, persona_id, status) VALUES (%s, %s, %s, %s) RETURNING id, name, model, persona_id, status, created_at",
            (body.name.strip(), body.model.strip() or LLM_MODEL, body.persona_id, body.status.strip() or "active"),
        ).fetchone()
        conn.commit()
    return {"id": row[0], "name": row[1], "model": row[2], "persona_id": row[3], "status": row[4], "created_at": row[5].isoformat() if row[5] else None}


@app.put("/api/admin/agents/{agent_id}")
def update_agent(agent_id: int, body: AgentPayload):
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        row = conn.execute(
            "UPDATE lip_agents SET name=%s, model=%s, persona_id=%s, status=%s WHERE id=%s RETURNING id, name, model, persona_id, status, created_at",
            (body.name.strip(), body.model.strip() or LLM_MODEL, body.persona_id, body.status.strip() or "active", agent_id),
        ).fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"id": row[0], "name": row[1], "model": row[2], "persona_id": row[3], "status": row[4], "created_at": row[5].isoformat() if row[5] else None}


@app.delete("/api/admin/agents/{agent_id}")
def delete_agent(agent_id: int):
    with _connect() as conn:
        _ensure_rbac_schema(conn)
        row = conn.execute("DELETE FROM lip_agents WHERE id=%s RETURNING id", (agent_id,)).fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"deleted": True, "id": agent_id}


class KbFolderPayload(BaseModel):
    name: str
    description: str = ""


class KbAssignPayload(BaseModel):
    folder_id: int | None = None


def _ensure_kb_schema(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lip_kb_folders (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lip_kb_doc_folders (
            document_sha256 TEXT PRIMARY KEY,
            folder_id INTEGER REFERENCES lip_kb_folders(id) ON DELETE SET NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    if conn.execute("SELECT COUNT(*) FROM lip_kb_folders").fetchone()[0] == 0:
        cur = conn.cursor()
        cur.executemany(
            "INSERT INTO lip_kb_folders (name, description) VALUES (%s, %s)",
            [
                ("Policy & Strategy", "National and municipal healthy ageing frameworks."),
                ("Clinical & Ageing", "Longevity research, care models, and clinical guidelines."),
                ("Municipal Benchmarks", "City-level KPIs, AFI reports, and implementation playbooks."),
            ],
        )
    conn.commit()


@app.get("/static/lip_kb.js")
def serve_kb_js():
    js_path = ROOT / "static" / "lip_kb.js"
    if not js_path.exists():
        raise HTTPException(status_code=404, detail="lip_kb.js not found")
    return FileResponse(js_path, media_type="application/javascript")


@app.get("/api/admin/kb/folders")
def list_kb_folders():
    with _connect() as conn:
        _ensure_kb_schema(conn)
        rows = conn.execute(
            """
            SELECT f.id, f.name, f.description, f.created_at,
                   COUNT(m.document_sha256) AS doc_count
            FROM lip_kb_folders f
            LEFT JOIN lip_kb_doc_folders m ON m.folder_id = f.id
            GROUP BY f.id
            ORDER BY f.name ASC
            """
        ).fetchall()
        total_docs = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        assigned_docs = conn.execute(
            "SELECT COUNT(*) FROM lip_kb_doc_folders WHERE folder_id IS NOT NULL"
        ).fetchone()[0]
    return {
        "folders": [
            {
                "id": r[0],
                "name": r[1],
                "description": r[2],
                "created_at": r[3].isoformat() if r[3] else None,
                "doc_count": r[4],
            }
            for r in rows
        ],
        "total_docs": total_docs,
        "unfiled_docs": max(0, total_docs - assigned_docs),
    }


@app.post("/api/admin/kb/folders")
def create_kb_folder(body: KbFolderPayload):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Folder name is required")
    with _connect() as conn:
        _ensure_kb_schema(conn)
        try:
            row = conn.execute(
                "INSERT INTO lip_kb_folders (name, description) VALUES (%s, %s) RETURNING id, name, description, created_at",
                (name, body.description.strip()),
            ).fetchone()
            conn.commit()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not create folder: {exc}") from exc
    return {"id": row[0], "name": row[1], "description": row[2], "created_at": row[3].isoformat() if row[3] else None, "doc_count": 0}


@app.put("/api/admin/kb/folders/{folder_id}")
def update_kb_folder(folder_id: int, body: KbFolderPayload):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Folder name is required")
    with _connect() as conn:
        _ensure_kb_schema(conn)
        try:
            row = conn.execute(
                "UPDATE lip_kb_folders SET name=%s, description=%s WHERE id=%s RETURNING id, name, description, created_at",
                (name, body.description.strip(), folder_id),
            ).fetchone()
            conn.commit()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not update folder: {exc}") from exc
    if not row:
        raise HTTPException(status_code=404, detail="Folder not found")
    return {"id": row[0], "name": row[1], "description": row[2], "created_at": row[3].isoformat() if row[3] else None}


@app.delete("/api/admin/kb/folders/{folder_id}")
def delete_kb_folder(folder_id: int):
    with _connect() as conn:
        _ensure_kb_schema(conn)
        row = conn.execute("DELETE FROM lip_kb_folders WHERE id=%s RETURNING id", (folder_id,)).fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=404, detail="Folder not found")
    return {"deleted": True, "id": folder_id}


@app.get("/api/admin/kb/documents")
def list_kb_documents(page: int = 1, page_size: int = 20, q: str = "", folder_id: str = ""):
    page, page_size = max(1, page), max(1, min(100, page_size))
    offset = (page - 1) * page_size
    where_clauses = []
    params = []

    if folder_id == "unfiled":
        where_clauses.append("m.folder_id IS NULL")
    elif folder_id.isdigit():
        where_clauses.append("m.folder_id = %s")
        params.append(int(folder_id))

    if q.strip():
        like = f"%{q.strip()}%"
        where_clauses.append("(doc.path ILIKE %s OR COALESCE(doc.city,'') ILIKE %s OR COALESCE(doc.country,'') ILIKE %s OR COALESCE(doc.sector,'') ILIKE %s)")
        params.extend([like, like, like, like])

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    with _connect() as conn:
        _ensure_kb_schema(conn)
        total = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM documents doc
            LEFT JOIN lip_kb_doc_folders m ON m.document_sha256 = doc.sha256
            {where_sql}
            """,
            tuple(params),
        ).fetchone()[0]

        rows = conn.execute(
            f"""
            SELECT doc.sha256, doc.path, doc.page_count, doc.created_at,
                   doc.city, doc.country, doc.sector,
                   m.folder_id, f.name,
                   (SELECT count(*) FROM dimensions d WHERE d.document_sha256 = doc.sha256),
                   (SELECT count(*) FROM kpis k WHERE k.document_sha256 = doc.sha256),
                   (SELECT count(*) FROM interventions i WHERE i.document_sha256 = doc.sha256)
            FROM documents doc
            LEFT JOIN lip_kb_doc_folders m ON m.document_sha256 = doc.sha256
            LEFT JOIN lip_kb_folders f ON f.id = m.folder_id
            {where_sql}
            ORDER BY doc.created_at DESC
            LIMIT %s OFFSET %s
            """,
            tuple(params + [page_size, offset]),
        ).fetchall()

    return {
        "items": [
            {
                "sha256": r[0],
                "name": _clean_doc_name(r[1]),
                "pages": r[2],
                "created_at": r[3].isoformat() if r[3] else None,
                "city": r[4],
                "country": r[5],
                "sector": r[6],
                "folder_id": r[7],
                "folder_name": r[8],
                "dimensions": r[9],
                "kpis": r[10],
                "interventions": r[11],
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total + page_size - 1) // page_size),
    }


@app.put("/api/admin/kb/documents/{sha256}/folder")
def assign_kb_document_folder(sha256: str, body: KbAssignPayload):
    with _connect() as conn:
        _ensure_kb_schema(conn)
        if body.folder_id is None:
            conn.execute("DELETE FROM lip_kb_doc_folders WHERE document_sha256 = %s", (sha256,))
        else:
            conn.execute(
                """
                INSERT INTO lip_kb_doc_folders (document_sha256, folder_id, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (document_sha256)
                DO UPDATE SET folder_id = EXCLUDED.folder_id, updated_at = NOW()
                """,
                (sha256, body.folder_id),
            )
        conn.commit()
    return {"sha256": sha256, "folder_id": body.folder_id}


@app.get("/static/lip_dashboard.js")
def serve_dashboard_js():
    js_path = ROOT / "static" / "lip_dashboard.js"
    if not js_path.exists():
        raise HTTPException(status_code=404, detail="lip_dashboard.js not found")
    return FileResponse(js_path, media_type="application/javascript")


@app.get("/api/admin/analytics")
def get_admin_analytics():
    with _connect() as conn:
        _ensure_kb_schema(conn)
        doc_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        total_pages = conn.execute("SELECT COALESCE(SUM(page_count), 0) FROM documents").fetchone()[0]
        dim_count = conn.execute("SELECT COUNT(*) FROM dimensions").fetchone()[0]
        kpi_count = conn.execute("SELECT COUNT(*) FROM kpis").fetchone()[0]
        int_count = conn.execute("SELECT COUNT(*) FROM interventions").fetchone()[0]

        folder_count = conn.execute("SELECT COUNT(*) FROM lip_kb_folders").fetchone()[0]
        filed_docs = conn.execute("SELECT COUNT(*) FROM lip_kb_doc_folders WHERE folder_id IS NOT NULL").fetchone()[0]

        gr_total = conn.execute("SELECT COUNT(*) FROM lip_guardrails").fetchone()[0]
        gr_active = conn.execute("SELECT COUNT(*) FROM lip_guardrails WHERE enabled = TRUE").fetchone()[0]

        user_count = conn.execute("SELECT COUNT(*) FROM lip_users").fetchone()[0]
        persona_count = conn.execute("SELECT COUNT(*) FROM lip_personas").fetchone()[0]
        agent_total = conn.execute("SELECT COUNT(*) FROM lip_agents").fetchone()[0]
        agent_active = conn.execute("SELECT COUNT(*) FROM lip_agents WHERE status = 'active'").fetchone()[0]

        folder_breakdown = conn.execute(
            """
            SELECT f.name, COUNT(m.document_sha256) AS cnt
            FROM lip_kb_folders f
            LEFT JOIN lip_kb_doc_folders m ON m.folder_id = f.id
            GROUP BY f.id, f.name
            ORDER BY cnt DESC, f.name ASC
            """
        ).fetchall()

        recent_docs = conn.execute(
            """
            SELECT doc.path, doc.page_count, doc.created_at, COALESCE(f.name, 'Unfiled')
            FROM documents doc
            LEFT JOIN lip_kb_doc_folders m ON m.document_sha256 = doc.sha256
            LEFT JOIN lip_kb_folders f ON f.id = m.folder_id
            ORDER BY doc.created_at DESC
            LIMIT 6
            """
        ).fetchall()

    return {
        "knowledge": {
            "documents": doc_count,
            "total_pages": total_pages,
            "folders": folder_count,
            "filed_documents": filed_docs,
            "unfiled_documents": max(0, doc_count - filed_docs),
        },
        "graph": {
            "dimensions": dim_count,
            "kpis": kpi_count,
            "interventions": int_count,
        },
        "governance": {
            "guardrails_active": gr_active,
            "guardrails_total": gr_total,
            "agents_active": agent_active,
            "agents_total": agent_total,
            "personas": persona_count,
            "users": user_count,
        },
        "folder_breakdown": [{"name": r[0], "count": r[1]} for r in folder_breakdown],
        "recent_documents": [
            {
                "name": _clean_doc_name(r[0]),
                "pages": r[1] or 0,
                "created_at": r[2].isoformat() if r[2] else None,
                "folder": r[3],
            }
            for r in recent_docs
        ],
    }


class EaAssessmentCreate(BaseModel):
    setting: str
    resident_ref: str = ""
    space_label: str = ""
    agent_id: int | None = None


class EaResponseItem(BaseModel):
    item_code: str
    score: int | None = None
    note: str = ""


class EaResponsesUpdate(BaseModel):
    responses: list[EaResponseItem]


class EaPlanRequest(BaseModel):
    channel: str = "mobile"
    agent_id: int | None = None
    run_discovery: bool = True


def _ensure_ea_schema(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ea_questions (
            setting TEXT NOT NULL,
            item_code TEXT NOT NULL,
            criterion_num INTEGER NOT NULL,
            criterion_section TEXT NOT NULL,
            question_text TEXT NOT NULL,
            rationale TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (setting, item_code)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ea_assessments (
            id TEXT PRIMARY KEY,
            setting TEXT NOT NULL,
            resident_ref TEXT NOT NULL DEFAULT '',
            space_label TEXT NOT NULL DEFAULT '',
            agent_id INTEGER,
            plan_json JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ea_responses (
            assessment_id TEXT NOT NULL REFERENCES ea_assessments(id) ON DELETE CASCADE,
            setting TEXT NOT NULL,
            item_code TEXT NOT NULL,
            score INTEGER CHECK (score BETWEEN 1 AND 5 OR score IS NULL),
            note TEXT NOT NULL DEFAULT '',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (assessment_id, setting, item_code),
            FOREIGN KEY (setting, item_code) REFERENCES ea_questions(setting, item_code)
        )
        """
    )

    existing_count = conn.execute("SELECT COUNT(*) FROM ea_questions").fetchone()[0]
    sqlite_path = ROOT / "vitai_ea" / "vitai_ea.db"
    if existing_count == 0 and sqlite_path.exists():
        sc = sqlite3.connect(str(sqlite_path))
        try:
            q_rows = sc.execute(
                """
                SELECT setting, item_code, criterion_num, criterion_section,
                       question_text, COALESCE(rationale, '')
                FROM ea_questions
                ORDER BY setting, criterion_num, item_code
                """
            ).fetchall()
        finally:
            sc.close()

        if q_rows:
            cur = conn.cursor()
            cur.executemany(
                """
                INSERT INTO ea_questions
                    (setting, item_code, criterion_num, criterion_section, question_text, rationale)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (setting, item_code) DO NOTHING
                """,
                q_rows,
            )
    conn.commit()



_vitai_ea_mod = None


def _get_vitai_ea():
    global _vitai_ea_mod
    if _vitai_ea_mod is None:
        mod_path = ROOT / "vitai_ea" / "vitai_ea_slice.py"
        spec = importlib.util.spec_from_file_location("vitai_ea_slice", str(mod_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.set_database_url(DATABASE_URL)
        mod.init_db()
        _vitai_ea_mod = mod
    return _vitai_ea_mod


from routers.core import router as core_router, init_core_tables
init_core_tables(DATABASE_URL)
app.include_router(core_router)
from routers.solid import router as solid_router, init_solid_tables
init_solid_tables(DATABASE_URL)
app.include_router(solid_router)
from routers.vesta import router as vesta_router, init_vesta_tables
init_vesta_tables(DATABASE_URL)
app.include_router(vesta_router)
from routers.senior_hub import router as senior_hub_router, init_senior_hub_tables
init_senior_hub_tables(DATABASE_URL)
app.include_router(senior_hub_router)

@app.get("/senior-hub", response_class=HTMLResponse)
def senior_hub_demo():
    return HTMLResponse(Path("senior_hub.html").read_text(encoding="utf-8"))

@app.get("/vesta", response_class=HTMLResponse)
def vesta360_demo():
    return HTMLResponse(Path("vesta360.html").read_text(encoding="utf-8"))

@app.get("/hub", response_class=HTMLResponse)
def unified_lip_hub():
    return HTMLResponse(Path("lip_hub.html").read_text(encoding="utf-8"))

@app.get("/ea", response_class=HTMLResponse)
def ea_ui_page():
    return HTMLResponse(_get_vitai_ea().HTML_PAGE)


@app.get("/api/profiles")
def ea_ui_profiles():
    return _get_vitai_ea().get_profiles()


@app.get("/api/ea/questions")
def ea_ui_questions(setting: str = "Care Home", profile: str = "dementia"):
    return _get_vitai_ea().get_questions(setting, profile)


@app.get("/api/ea/action-plan")
def ea_ui_action_plan(setting: str = "Care Home", profile: str = "dementia"):
    mod = _get_vitai_ea()
    return mod._apply_lip_plan(mod.get_action_plan(profile, setting), profile, setting)


@app.post("/api/ea/responses")
def ea_ui_save_responses(body: dict):
    return _get_vitai_ea().save_responses(
        body.get("profile", "dementia"),
        body.get("setting", "Care Home"),
        body.get("responses", []),
    )


@app.post("/api/ea/load-sample")
def ea_ui_load_sample(body: dict):
    return _get_vitai_ea().load_sample_scores(
        body.get("profile", "dementia"),
        body.get("setting", "Care Home"),
    )


@app.post("/api/ea/discovery")
def ea_ui_discovery(body: dict):
    return _get_vitai_ea().run_discovery(
        body.get("profile", "dementia"),
        body.get("setting", "Care Home"),
    )

@app.get("/api/ea/settings")
def ea_settings():
    with _connect() as conn:
        _ensure_ea_schema(conn)
        rows = conn.execute(
            """
            SELECT setting, COUNT(*) AS item_count
            FROM ea_questions
            GROUP BY setting
            ORDER BY setting ASC
            """
        ).fetchall()
    return {
        "settings": [{"setting": r[0], "count": r[1]} for r in rows],
        "total_items": sum(r[1] for r in rows),
    }


@app.get("/api/ea/items")
def ea_items(setting: str = "", search: str = "", domain: str = ""):
    where = []
    params = []
    if setting.strip():
        where.append("setting = %s")
        params.append(setting.strip())
    if domain.strip():
        where.append("criterion_section ILIKE %s")
        params.append(f"%{domain.strip()}%")
    if search.strip():
        like = f"%{search.strip()}%"
        where.append("(item_code ILIKE %s OR criterion_section ILIKE %s OR question_text ILIKE %s OR rationale ILIKE %s)")
        params.extend([like, like, like, like])
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    with _connect() as conn:
        _ensure_ea_schema(conn)
        rows = conn.execute(
            f"""
            SELECT setting, item_code, criterion_num, criterion_section, question_text, rationale
            FROM ea_questions
            {where_sql}
            ORDER BY setting ASC, criterion_num ASC, item_code ASC
            """,
            tuple(params),
        ).fetchall()
    return {
        "items": [
            {
                "setting": r[0],
                "item_code": r[1],
                "criterion_num": r[2],
                "domain": r[3],
                "question": r[4],
                "rationale": r[5],
            }
            for r in rows
        ],
        "total": len(rows),
    }


@app.post("/api/ea/assessments")
def ea_create_assessment(body: EaAssessmentCreate):
    setting = body.setting.strip()
    if not setting:
        raise HTTPException(status_code=400, detail="setting is required")
    assessment_id = f"ea_{uuid.uuid4().hex[:12]}"
    with _connect() as conn:
        _ensure_ea_schema(conn)
        valid = conn.execute("SELECT 1 FROM ea_questions WHERE setting = %s LIMIT 1", (setting,)).fetchone()
        if not valid:
            raise HTTPException(status_code=404, detail=f"Unknown setting: {setting}")
        row = conn.execute(
            """
            INSERT INTO ea_assessments (id, setting, resident_ref, space_label, agent_id)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING id, setting, resident_ref, space_label, agent_id, created_at
            """,
            (assessment_id, setting, body.resident_ref.strip(), body.space_label.strip(), body.agent_id),
        ).fetchone()
        conn.commit()
    return {
        "assessment_id": row[0],
        "setting": row[1],
        "resident_ref": row[2],
        "space_label": row[3],
        "agent_id": row[4],
        "created_at": row[5].isoformat() if row[5] else None,
    }


@app.put("/api/ea/assessments/{assessment_id}/responses")
def ea_save_responses(assessment_id: str, body: EaResponsesUpdate):
    with _connect() as conn:
        _ensure_ea_schema(conn)
        assess = conn.execute("SELECT id, setting FROM ea_assessments WHERE id = %s", (assessment_id,)).fetchone()
        if not assess:
            raise HTTPException(status_code=404, detail="Assessment not found")
        setting = assess[1]
        saved = 0
        for item in body.responses:
            code = item.item_code.strip()
            if not code:
                continue
            conn.execute(
                """
                INSERT INTO ea_responses (assessment_id, setting, item_code, score, note, updated_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (assessment_id, setting, item_code)
                DO UPDATE SET score = EXCLUDED.score, note = EXCLUDED.note, updated_at = NOW()
                """,
                (assessment_id, setting, code, item.score, item.note.strip()),
            )
            saved += 1
        conn.execute("UPDATE ea_assessments SET updated_at = NOW() WHERE id = %s", (assessment_id,))
        conn.commit()
    return {"assessment_id": assessment_id, "saved_count": saved}


@app.post("/api/ea/assessments/{assessment_id}/plan")
def ea_generate_plan(assessment_id: str, body: EaPlanRequest):
    with _connect() as conn:
        _ensure_ea_schema(conn)
        assess = conn.execute(
            "SELECT id, setting, resident_ref, space_label, agent_id FROM ea_assessments WHERE id = %s",
            (assessment_id,),
        ).fetchone()
        if not assess:
            raise HTTPException(status_code=404, detail="Assessment not found")

        setting = assess[1]
        resident_ref = assess[2]
        space_label = assess[3]
        effective_agent_id = body.agent_id if body.agent_id is not None else assess[4]

        resp_rows = conn.execute(
            """
            SELECT r.item_code, r.score, r.note, q.criterion_section, q.question_text, q.rationale
            FROM ea_responses r
            JOIN ea_questions q ON q.setting = r.setting AND q.item_code = r.item_code
            WHERE r.assessment_id = %s
            ORDER BY q.criterion_num ASC, r.item_code ASC
            """,
            (assessment_id,),
        ).fetchall()

        guardrail_rows = conn.execute(
            "SELECT name, rule_text FROM lip_guardrails WHERE enabled = TRUE ORDER BY id ASC"
        ).fetchall()

        persona_prompt = ""
        agent_name = "LIP Core Advisor"
        if effective_agent_id is not None:
            ag = conn.execute(
                """
                SELECT a.name, p.system_prompt
                FROM lip_agents a
                LEFT JOIN lip_personas p ON p.id = a.persona_id
                WHERE a.id = %s
                """,
                (effective_agent_id,),
            ).fetchone()
            if ag:
                agent_name = ag[0]
                persona_prompt = ag[1] or ""

    low_items = [
        {
            "item_code": r[0],
            "score": r[1],
            "note": r[2],
            "domain": r[3],
            "question": r[4],
            "rationale": r[5],
        }
        for r in resp_rows
        if r[1] is not None and r[1] <= 2
    ]

    scored = [r[1] for r in resp_rows if r[1] is not None]
    mean_score = round(sum(scored) / len(scored), 2) if scored else None
    overall_pct = int(round((mean_score / 5.0) * 100)) if mean_score is not None else 0

    prompt_parts = [
        f"You are {agent_name} generating a Dementia360-EA environmental action plan for {setting}.",
        f"Resident reference: {resident_ref or 'Unspecified'}. Space: {space_label or 'General'}.",
        f"Channel format: {body.channel}.",
    ]
    if persona_prompt:
        prompt_parts.append(f"Persona instructions: {persona_prompt}")
    if guardrail_rows:
        rules_str = "; ".join(f"{g[0]}: {g[1]}" for g in guardrail_rows)
        prompt_parts.append(f"Mandatory guardrails: {rules_str}")
    prompt_parts.append("Priority low-scoring items (score <= 2): " + json.dumps(low_items[:12]))
    prompt_parts.append(
        "Provide a clear, practical proactive brief and prioritized environmental adjustments using British English (en-GB)."
    )

    brief_text = ""
    if body.run_discovery:
        try:
            chat_res = chat(
                ChatRequest(
                    message="\\n".join(prompt_parts),
                    channel=body.channel,
                    agent_id=effective_agent_id,
                )
            )
            brief_text = chat_res.get("reply", "") if isinstance(chat_res, dict) else ""
        except Exception as exc:
            brief_text = f"Summary generated from {len(low_items)} priority items (fallback mode: {exc})."

    if not brief_text:
        if low_items:
            top_domains = ", ".join(sorted({x["domain"] for x in low_items}))
            brief_text = (
                f"Assessment for {setting} ({space_label or 'space'}) identified {len(low_items)} priority items "
                f"across {top_domains}. Address low-scoring cues first to reduce confusion and support independence."
            )
        else:
            brief_text = (
                f"Assessment for {setting} ({space_label or 'space'}) recorded {len(resp_rows)} responses "
                f"with no low-scoring items (score <= 2) flagged."
            )

    actions = [
        {
            "item_code": x["item_code"],
            "domain": x["domain"],
            "score": x["score"],
            "recommendation": x["note"] or x["rationale"] or x["question"],
        }
        for x in low_items
    ]

    trace = {
        "setting": setting,
        "agent_id": effective_agent_id,
        "agent_name": agent_name,
        "channel": body.channel,
        "responses_evaluated": len(resp_rows),
        "priority_count": len(low_items),
        "mean_score": mean_score,
        "overall_pct": overall_pct,
        "applied_guardrails": [g[0] for g in guardrail_rows],
    }

    plan_payload = {
        "brief": brief_text,
        "actions": actions,
        "applied_guardrails": [g[0] for g in guardrail_rows],
        "voice_lang": "en-GB",
        "trace": trace,
    }

    with _connect() as conn:
        conn.execute(
            """
            UPDATE ea_assessments
            SET plan_json = %s::jsonb, agent_id = COALESCE(%s, agent_id), updated_at = NOW()
            WHERE id = %s
            """,
            (json.dumps(plan_payload), effective_agent_id, assessment_id),
        )
        conn.commit()

    return {"assessment_id": assessment_id, **plan_payload}


@app.get("/api/ea/assessments/{assessment_id}")
def ea_get_assessment(assessment_id: str):
    with _connect() as conn:
        _ensure_ea_schema(conn)
        assess = conn.execute(
            """
            SELECT id, setting, resident_ref, space_label, agent_id, plan_json, created_at, updated_at
            FROM ea_assessments
            WHERE id = %s
            """,
            (assessment_id,),
        ).fetchone()
        if not assess:
            raise HTTPException(status_code=404, detail="Assessment not found")
        resp_rows = conn.execute(
            """
            SELECT r.item_code, r.score, r.note, r.updated_at, q.criterion_section, q.question_text
            FROM ea_responses r
            LEFT JOIN ea_questions q ON q.setting = r.setting AND q.item_code = r.item_code
            WHERE r.assessment_id = %s
            ORDER BY q.criterion_num ASC NULLS LAST, r.item_code ASC
            """,
            (assessment_id,),
        ).fetchall()

    plan_obj = assess[5] if isinstance(assess[5], dict) else (json.loads(assess[5]) if assess[5] else None)
    return {
        "assessment": {
            "id": assess[0],
            "setting": assess[1],
            "resident_ref": assess[2],
            "space_label": assess[3],
            "agent_id": assess[4],
            "created_at": assess[6].isoformat() if assess[6] else None,
            "updated_at": assess[7].isoformat() if assess[7] else None,
        },
        "responses": [
            {
                "item_code": r[0],
                "score": r[1],
                "note": r[2],
                "updated_at": r[3].isoformat() if r[3] else None,
                "domain": r[4],
                "question": r[5],
            }
            for r in resp_rows
        ],
        "plan": plan_obj,
        "trace": (plan_obj or {}).get("trace"),
    }


from fastapi.responses import StreamingResponse as _LipStreamingResponse

def _stream_local_llm(system_prompt: str, user_prompt: str):
    """Stream tokens from local Ollama /api/chat as raw text chunks."""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    ollama_host = LLM_BASE_URL.split("/v1")[0].rstrip("/")
    with httpx.stream(
        "POST",
        f"{ollama_host}/api/chat",
        json={
            "model": LLM_MODEL,
            "messages": messages,
            "stream": True,
            "think": False,
            "keep_alive": "30m",
            "options": {"temperature": 0.2, "num_predict": 700},
        },
        timeout=180,
    ) as res:
        res.raise_for_status()
        for line in res.iter_lines():
            if not line:
                continue
            chunk = json.loads(line)
            tok = (chunk.get("message") or {}).get("content", "")
            if tok:
                yield tok
            if chunk.get("done"):
                break


@app.post("/api/chat/stream")
def chat_stream(body: ChatRequest):
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Message is empty")

    channel = (body.channel or "web").strip().lower()
    if channel not in _CHANNEL_INSTRUCTIONS:
        channel = "web"

    active_guardrails = _get_active_guardrails()
    guardrail_txt = ""
    if active_guardrails:
        rules = "\n".join(f"- [{g['rule_type'].upper()}] {g['name']}: {g['rule_text']}" for g in active_guardrails)
        guardrail_txt = f"\n\nActive Guardrails (MUST FOLLOW):\n{rules}"

    channel_txt = f"\n\n{_CHANNEL_INSTRUCTIONS[channel]}" if _CHANNEL_INSTRUCTIONS[channel] else ""
    agent_ctx = _get_agent_persona(body.agent_id)
    persona_txt = ""
    if agent_ctx and agent_ctx.get("system_instructions"):
        persona_txt = f"\n\nActive Agent Persona ({agent_ctx['persona_name']}| Tone: {agent_ctx['tone']}):\n{agent_ctx['system_instructions']}"

    raw_hits = _semantic_search(message, limit=6)
    hits = [h for h in raw_hits if float(h.get("score") or 0) >= 0.65]
    passages = (
        "\n\n".join(
            f"[{h['document']} | chunk {h['chunk']} | match {h['score']}]\n{h['content']}"
            for h in hits
        )
        if hits
        else ""
    )
    system_prompt = (
        "You are the Longevity Intelligence Platform (LIP) advisor—warm, clear, practical, and easy to talk to.\n\n"
        "How to respond:\n"
        "1. Everyday & general questions: If the user asks a casual, general-knowledge, or non-longevity question, "
        "answer naturally and helpfully in plain English. Do NOT force longevity facts or document citations where they don't belong.\n"
        "2. Longevity, ageing, policy, housing, care, or community questions: Synthesize the reference material below "
        "into a comprehensive, usable solution—not just a list of citations. Give concrete steps, practical recommendations, "
        "and clear ways to measure success in plain, human language (avoid internal jargon like 'graph nodes', 'extractions', or 'chunks').\n"
        "3. Grounding & citations: When you draw on a specific benchmark, metric, or intervention from the reference material, "
        "include the exact document name in brackets (e.g., [report.pdf]) naturally as supporting proof. "
        "Never invent a document name or attribute a fact to the wrong file.\n\n"
        + (f"Reference Material (use ONLY if directly relevant):\n{passages}" if passages else "No reference documents are relevant to this message—reply naturally and conversationally without citing any PDFs.") + f"{guardrail_txt}{channel_txt}{persona_txt}"
    )

    def event_gen():
        try:
            for tok in _stream_local_llm(system_prompt, message):
                yield f"data: {json.dumps({'token': tok})}\n\n"
            yield f"data: {json.dumps({'done': True, 'semantic_hits': len(hits), 'model': LLM_MODEL})}\n\n"
        except Exception as exc:
            yield f"data: {json.dumps({'error': str(exc)})}\n\n"

    return _LipStreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/chat")
def chat(body: ChatRequest):
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Message is empty")

    channel = (body.channel or "web").strip().lower()
    if channel not in _CHANNEL_INSTRUCTIONS:
        channel = "web"

    active_guardrails = _get_active_guardrails()
    guardrail_txt = ""
    if active_guardrails:
        rules = "\n".join(f"- [{g['rule_type'].upper()}] {g['name']}: {g['rule_text']}" for g in active_guardrails)
        guardrail_txt = f"\n\nActive Guardrails (MUST FOLLOW):\n{rules}"

    channel_txt = f"\n\n{_CHANNEL_INSTRUCTIONS[channel]}" if _CHANNEL_INSTRUCTIONS[channel] else ""
    agent_ctx = _get_agent_persona(body.agent_id)
    persona_txt = ""
    if agent_ctx and agent_ctx.get("system_instructions"):
        persona_txt = f"\n\nActive Agent Persona ({agent_ctx['persona_name']} | Tone: {agent_ctx['tone']}):\n{agent_ctx['system_instructions']}"

    raw_hits = _semantic_search(message, limit=6)
    hits = [h for h in raw_hits if float(h.get("score") or 0) >= 0.65]
    passages = (
        "\n\n".join(
            f"[{h['document']} | chunk {h['chunk']} | match {h['score']}]\n{h['content']}"
            for h in hits
        )
        if hits
        else ""
    )
    system_prompt = (
        "You are the Longevity Intelligence Platform (LIP) advisor—warm, clear, practical, and easy to talk to.\n\n"
        "How to respond:\n"
        "1. Everyday & general questions: If the user asks a casual, general-knowledge, or non-longevity question, "
        "answer naturally and helpfully in plain English. Do NOT force longevity facts or document citations where they don't belong.\n"
        "2. Longevity, ageing, policy, housing, care, or community questions: Synthesize the reference material below "
        "into a comprehensive, usable solution—not just a list of citations. Give concrete steps, practical recommendations, "
        "and clear ways to measure success in plain, human language (avoid internal jargon like 'graph nodes', 'extractions', or 'chunks').\n"
        "3. Grounding & citations: When you draw on a specific benchmark, metric, or intervention from the reference material, "
        "include the exact document name in brackets (e.g., [report.pdf]) naturally as supporting proof. "
        "Never invent a document name or attribute a fact to the wrong file. If the reference material doesn't cover part of a longevity question, "
        "you may still give sound general guidance while clearly noting what comes from general best practice vs. the indexed reports."
        f"{persona_txt}{guardrail_txt}{channel_txt}\n\n"
        f"Reference knowledge base:\n{_context()}\n\n"
        f"Relevant report passages:\n{passages}"
    )
    try:
        reply = _call_local_llm(system_prompt, message)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "reply": reply,
        "model": LLM_MODEL,
        "semantic_hits": len(hits),
        "channel": channel,
        "applied_guardrails": [g["name"] for g in active_guardrails],
        "agent_name": agent_ctx["agent_name"] if agent_ctx else None,
        "persona_name": agent_ctx["persona_name"] if agent_ctx else None,
    }

    # --- SPRINT 3: GAP & POLICY INTELLIGENCE + SLM TRAINING EXPORT ---

class GapAnalysisRequest(BaseModel):
    entity_name: str  # e.g., "Cardiff City Council" or "Oakwood Care Group"
    sector: str = "Local Government"
    city: str = ""
    country: str = ""
    current_state: str = ""  # Summary of current infrastructure, metrics, or services
    challenges: list[str] = []  # e.g., ["high fall rates", "social isolation"]
    mode: str = "local"  # "local" or "hybrid"
    frontier_provider: str = "claude"


@app.post("/api/v1/analyze/gaps")
def v1_analyze_gaps(
    request: Request,
    body: GapAnalysisRequest,
    client: dict = Depends(require_api_key),
):
    """Compare a client's profile against the global LIP corpus to output structured gap & policy intelligence."""
    request.state.client_id = client["id"]
    search_query = " ".join(
        filter(None, [body.sector, body.city, body.current_state, " ".join(body.challenges)])
    ).strip() or "age-friendly healthy ageing policy interventions"

    hits = _semantic_search(search_query, limit=6)
    ontology_ctx = _context()
    passages_txt = (
        "\n\n".join(
            f"[{h['document']} | chunk {h['chunk']} | match {h['score']}]\n{h['content']}"
            for h in hits
        )
        if hits
        else "No vector passages indexed yet."
    )

    system_prompt = (
        "You are the Longevity Intelligence Platform (LIP) Gap & Policy Analysis Engine. "
        "Analyze the client profile against the approved global longevity ontology and corpus passages below. "
        "Return ONLY valid JSON with exactly these four keys:\n"
        '  "key_gaps": [{"gap": str, "evidence": str, "source": str}],\n'
        '  "priority_interventions": [{"intervention": str, "target_kpi": str, "expected_impact": str, "source": str}],\n'
        '  "service_opportunities": [{"opportunity": str, "target_group": str, "rationale": str}],\n'
        '  "policy_recommendations": [{"recommendation": str, "level": str, "source": str}]\n'
        "Cite exact source filenames from the provided context. Do not wrap the JSON in markdown fences.\n\n"
        f"Approved Longevity Ontology:\n{ontology_ctx}\n\n"
        f"Relevant Global Corpus Passages:\n{passages_txt}"
    )

    user_prompt = (
        f"Entity: {body.entity_name}\n"
        f"Sector: {body.sector}\n"
        f"Location: {body.city}, {body.country}\n"
        f"Current State: {body.current_state or 'Not specified'}\n"
        f"Reported Challenges: {', '.join(body.challenges) if body.challenges else 'General age-friendliness assessment'}"
    )

    mode_requested = body.mode.lower().strip()
    mode_executed = "local"
    model_used = f"local/{LLM_MODEL}"

    try:
        if mode_requested == "hybrid":
            frontier = _call_frontier_llm(body.frontier_provider, system_prompt, user_prompt)
            if frontier:
                raw_output, model_used = frontier
                mode_executed = "hybrid"
            else:
                raw_output = _call_local_llm(system_prompt, user_prompt)
        else:
            raw_output = _call_local_llm(system_prompt, user_prompt)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Gap analysis error: {exc}") from exc

    # Parse structured JSON cleanly (strip markdown fences if the model adds them)
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_output.strip(), flags=re.IGNORECASE)
    try:
        structured = json.loads(cleaned)
    except Exception:
        structured = {"raw_analysis": raw_output}

    tokens_saved = 55000 if mode_executed == "local" else 46000
    request.state.tokens_saved = tokens_saved

    return {
        "client": client["name"],
        "entity_analyzed": body.entity_name,
        "sector": body.sector,
        "mode_executed": mode_executed,
        "model_used": model_used,
        "evidence_hits": len(hits),
        "tokens_saved_estimate": tokens_saved,
        "analysis": structured,
    }


@app.get("/api/v1/export/jsonl", response_class=PlainTextResponse)
def v1_export_jsonl(request: Request, client: dict = Depends(require_api_key)):
    """Export all human-approved ontology items as instruction/response JSONL for SLM LoRA fine-tuning."""
    request.state.client_id = client["id"]
    try:
        with _connect() as conn:
            rows = conn.execute(
                """
                SELECT 'Dimension' AS kind, d.name, d.description, '' AS extra, doc.path
                FROM dimensions d
                JOIN documents doc ON doc.sha256 = d.document_sha256
                WHERE d.approved = true
                UNION ALL
                SELECT 'KPI', k.name, k.description, concat_ws(' | ', k.dimension, k.unit), doc.path
                FROM kpis k
                JOIN documents doc ON doc.sha256 = k.document_sha256
                WHERE k.approved = true
                UNION ALL
                SELECT 'Intervention', i.name, i.description, i.target_kpi, doc.path
                FROM interventions i
                JOIN documents doc ON doc.sha256 = i.document_sha256
                WHERE i.approved = true
                ORDER BY kind, name
                """
            ).fetchall()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    lines = []
    for kind, name, desc, extra, path in rows:
        doc_name = _clean_doc_name(path)
        record = {
            "messages": [
                {
                    "role": "system",
                    "content": "You are the Longevity Intelligence Platform (LIP) SLM. Provide evidence-grounded longevity guidance with source citations.",
                },
                {
                    "role": "user",
                    "content": f"Explain the longevity {kind.lower()} '{name}' and its role in healthy ageing.",
                },
                {
                    "role": "assistant",
                    "content": f"{name} ({kind}): {desc}"
                    + (f" Linked context: {extra}." if extra else "")
                    + f" [{doc_name}]",
                },
            ]
        }
        lines.append(json.dumps(record, ensure_ascii=False))

    return PlainTextResponse(
        content="\n".join(lines) + ("\n" if lines else ""),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="lip_slm_training_data.jsonl"'},
    )



@app.get("/logo.png")
def serve_logo_png():
    from fastapi.responses import Response
    p = Path("LIP_logo.png") if Path("LIP_logo.png").exists() else Path("logo.png")
    if not p.exists():
        return Response(status_code=404)
    return Response(content=p.read_bytes(), media_type="image/png")


# === LIP_API_KEY_AUTH ===
import os as _lip_os
import hmac as _lip_hmac
import secrets as _lip_secrets
from fastapi import Request as _LipRequest
from fastapi.responses import JSONResponse as _LipJSONResponse, HTMLResponse as _LipHTMLResponse

def _load_lip_api_key() -> str:
    k = _lip_os.environ.get("LIP_API_KEY")
    if k:
        return k.strip()
    env_p = Path(".env")
    if env_p.exists():
        for line in env_p.read_text().splitlines():
            if line.startswith("LIP_API_KEY="):
                return line.split("=", 1)[1].strip()
    return ""

_LIP_API_KEY = _load_lip_api_key()
_LIP_SESSIONS: set[str] = set()


@app.post("/api/auth/login")
async def lip_demo_login(request: _LipRequest):
    body = await request.json()
    u = str(body.get("username", "")).strip()
    p = str(body.get("password", ""))
    if u == "admin" and p == "longevity2026":
        token = _lip_secrets.token_urlsafe(32)
        _LIP_SESSIONS.add(token)
        resp = _LipJSONResponse({"ok": True, "user": u})
        resp.set_cookie("lip_session", token, httponly=True, samesite="lax", max_age=86400)
        return resp
    return _LipJSONResponse({"ok": False, "detail": "Invalid credentials"}, status_code=401)

@app.post("/api/auth/logout")
async def lip_demo_logout(request: _LipRequest):
    tok = request.cookies.get("lip_session")
    if tok:
        _LIP_SESSIONS.discard(tok)
    resp = _LipJSONResponse({"ok": True})
    resp.delete_cookie("lip_session")
    return resp

def _load_spoke_keys() -> dict[str, str]:
    """Load optional per-spoke API keys from env or .env."""
    env_map = {}
    env_p = Path(".env")
    if env_p.exists():
        for line in env_p.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env_map[k.strip()] = v.strip()
    spokes = {
        "vesta360": _lip_os.environ.get("LIP_KEY_VESTA360") or env_map.get("LIP_KEY_VESTA360", ""),
        "senior-hub": _lip_os.environ.get("LIP_KEY_SENIOR_HUB") or env_map.get("LIP_KEY_SENIOR_HUB", ""),
        "solid-pod": _lip_os.environ.get("LIP_KEY_SOLID_POD") or env_map.get("LIP_KEY_SOLID_POD", ""),
        "dementia360-ea": _lip_os.environ.get("LIP_KEY_DEMENTIA360") or env_map.get("LIP_KEY_DEMENTIA360", ""),
    }
    return {k: v for k, v in spokes.items() if v}

_LIP_SPOKE_KEYS = _load_spoke_keys()
_SPOKE_ALLOWED_PREFIXES = {
    "vesta360": ("/api/v1/vesta/", "/api/v1/core/signals"),
    "senior-hub": ("/api/v1/senior-hub/", "/api/v1/core/signals", "/api/v1/core/persons"),
    "solid-pod": ("/api/v1/solid/", "/api/v1/core/persons"),
    "dementia360-ea": ("/api/v1/core/", "/api/ea/"),
}

@app.middleware("http")
async def lip_api_key_guard(request: _LipRequest, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in ("/api/health", "/api/auth/login", "/api/auth/logout"):
        if request.method == "OPTIONS":
            return await call_next(request)

        req_key = request.headers.get("X-API-Key", "").strip()
        if not req_key:
            auth_hdr = request.headers.get("Authorization", "")
            if auth_hdr.lower().startswith("bearer "):
                req_key = auth_hdr[7:].strip()

        sess = request.cookies.get("lip_session", "")
        key_ok = bool(_LIP_API_KEY and req_key and _lip_hmac.compare_digest(req_key, _LIP_API_KEY))
        sess_ok = bool(sess and sess in _LIP_SESSIONS)

        # Direct localhost only — never trust 127.0.0.1 if forwarded by ngrok or a reverse proxy
        is_proxied = bool(request.headers.get("x-forwarded-for") or request.headers.get("x-forwarded-host"))
        is_local = (not is_proxied) and bool(request.client and request.client.host in ("127.0.0.1", "::1", "localhost"))

        if key_ok or sess_ok or is_local:
            request.state.auth_actor = "admin" if (key_ok or sess_ok) else "local"
            return await call_next(request)

        # Check per-spoke API keys
        if req_key:
            for spoke_name, spoke_secret in _LIP_SPOKE_KEYS.items():
                if _lip_hmac.compare_digest(req_key, spoke_secret):
                    allowed = _SPOKE_ALLOWED_PREFIXES.get(spoke_name, ())
                    if any(path.startswith(pref) for pref in allowed):
                        request.state.auth_actor = spoke_name
                        return await call_next(request)
                    return _LipJSONResponse(
                        {"detail": f"Forbidden: spoke '{spoke_name}' is not authorized for {path}"},
                        status_code=403,
                    )

        return _LipJSONResponse(
            {"detail": "Unauthorized. Provide a valid X-API-Key / Bearer token or sign in."},
            status_code=401,
        )
    return await call_next(request)

class V2NlQaRequest(BaseModel):
    question: str
    context: str = ""


@app.post("/api/v2/nl-qa")
def v2_nl_qa(req: V2NlQaRequest):
    import urllib.request, json as _json
    prompt = (
        "You are the Longevity Intelligence Platform (LIP) advisor. Speak in clear, natural, everyday language—avoid robotic or overly technical phrasing.\n"
        "- If the question is general or conversational, answer it directly and helpfully.\n"
        "- If the question relates to longevity, healthy ageing, services, policy, or community planning, use the context below to give a "
        "practical, well-structured, usable solution (clear actions, why they work, and how to track progress) rather than just repeating labels.\n"
        "- Ground specific recommendations in the provided context where relevant, and be transparent if you add general practical advice beyond the context.\n\n"
        f"Context:\n{req.context}\n\nQuestion: {req.question}"
    )
    payload = _json.dumps({
        "model": os.getenv("LIP_GEMMA_MODEL", "gemma4:26b"),
        "prompt": prompt,
        "stream": False,
    }).encode("utf-8")
    try:
        req_obj = urllib.request.Request(
            os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/generate"),
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_obj, timeout=120) as resp:
            out = _json.loads(resp.read().decode("utf-8"))
            return {"answer": out.get("response", "").strip()}
    except Exception as exc:
        return {"answer": f"Graph-grounded matches are highlighted above. (Local Gemma server not reachable: {exc})"}

