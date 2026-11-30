# LIP (Vitai Core Intelligence) — Colleague Handoff & Spoke Contract

## 1. Architecture Overview
LIP acts as the central hub behind specialized spoke clients and UIs:
- **Core Hub (`/api/v1/core/*`, `/api/chat`, `/api/chat/stream`):** Person registry, signal ingestion, unified timelines, LLM brief synthesis (`gemma4:26b` via Ollama with context-hash caching), and SSE streaming chat.
- **Vesta360 Spoke (`/api/v1/vesta/*`):** Smart-home sensor device registration, event ingestion (`is_night`, `metric_value`, severity scoring), and room/event summaries.
- **Senior Hub Spoke (`/api/v1/senior-hub/*`):** Carer observation notes, care tasks (`open`/`done` status updates), and person care boards.
- **Solid Pod Spoke (`/api/v1/solid/*`):** WebID & Pod URL linking, `consent_scopes` (`read:profile`, `write:signals`, `write:tasks`, etc.), Pod data ingestion, and JSON-LD export.

## 2. Authentication & Consent Enforcement
- **Direct `localhost`:** Allowed for local development (`127.0.0.1`, `::1`, `localhost`) when not forwarded by a proxy (`X-Forwarded-For` / `X-Forwarded-Host`).
- **Proxied / External (e.g. ngrok) & Spoke Clients:** Require `X-API-Key` or `Authorization: Bearer <key>` (matching `LIP_API_KEY` or per-spoke keys `LIP_KEY_VESTA360`, `LIP_KEY_SENIOR_HUB`, `LIP_KEY_SOLID_POD`, `LIP_KEY_DEMENTIA360`) or an active `lip_session` cookie from `POST /api/auth/login`.
- **Solid Pod Scopes:** When a person has a linked Pod in `lip_solid_pods`, spoke writes check `consent_scopes` and return `403` (`solid_pod_consent_denied`) if the required scope (or `<action>:*` / `*`) is absent.

## 3. Core & Spoke API Contracts

### Core (`/api/v1/core`)
- `GET /api/v1/core/persons` — List persons.
- `POST /api/v1/core/persons` — Create person (`preferred_name`, `postcode`, `solid_webid`, `metadata`).
- `POST /api/v1/core/signals` — Ingest signal (`person_id`, `signal_type`, `severity`, `summary`, `payload`; optional `x-lip-client` header).
- `GET /api/v1/core/persons/{person_id}/timeline?limit=50` — Unified chronological signal/event history.
- `POST /api/v1/core/persons/{person_id}/brief?limit=25&force=false` — Synthesize or return cached multi-spoke brief (`cache_hit` boolean).
- `GET /api/v1/core/persons/{person_id}/briefs?limit=10` — List generated briefs.

### Vesta360 (`/api/v1/vesta`)
- `POST /api/v1/vesta/devices` — Register sensor (`device_id`, `person_id`, `room`, `sensor_type`).
- `GET /api/v1/vesta/persons/{person_id}/devices` — List devices for a person.
- `POST /api/v1/vesta/events` — Ingest sensor event (`person_id`, `device_id`, `room`, `event_type`, `summary`, `is_night`, `metric_value`, `payload`).
- `GET /api/v1/vesta/persons/{person_id}/summary?limit=20` — Vesta360 summary for a person.

### Senior Hub (`/api/v1/senior-hub`)
- `POST /api/v1/senior-hub/notes` — Add carer note (`person_id`, `author`, `category`, `severity`, `summary`, `payload`).
- `POST /api/v1/senior-hub/tasks` — Create care task (`person_id`, `title`, `assigned_to`, `priority`, `due_date`).
- `PATCH /api/v1/senior-hub/tasks/{task_id}` — Update task (`status`).
- `GET /api/v1/senior-hub/persons/{person_id}/board?limit=20` — Care board (tasks + notes).

### Solid Pod (`/api/v1/solid`)
- `GET /api/v1/solid/pods` — List linked Solid Pods.
- `POST /api/v1/solid/link` — Link/update Pod (`person_id`, `solid_webid`, `pod_base_url`, `consent_scopes`).
- `POST /api/v1/solid/persons/{person_id}/ingest` — Ingest Pod update (`signal_type`, `severity`, `summary`, `resource_path`, `payload`).
- `GET /api/v1/solid/persons/{person_id}/export?limit=50` — Export JSON-LD snapshot.

## 4. Running the Walkthrough
With the server running on `http://127.0.0.1:8000`, run:

    .venv/bin/python scripts/demo_walkthrough.py