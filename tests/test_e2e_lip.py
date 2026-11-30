import time
import uuid
import httpx
import pytest

BASE_URL = "http://127.0.0.1:8000"


@pytest.fixture(scope="module")
def client():
    with httpx.Client(base_url=BASE_URL, timeout=60.0) as c:
        yield c


@pytest.fixture(scope="module")
def test_person_id(client):
    pid = f"test_e2e_{uuid.uuid4().hex[:8]}"
    res = client.post(
        "/api/v1/core/persons",
        json={
            "person_id": pid,
            "preferred_name": "E2E Test Resident",
            "postcode": "RG40 3AB",
            "metadata": {"active_setting": "Care Home", "district": "Wokingham"},
        },
    )
    assert res.status_code in (200, 201), f"Failed to create test person: {res.text}"
    data = res.json()
    return data.get("person_id") or data.get("person", {}).get("person_id") or pid


def test_proxy_auth_blocks_unauthenticated_external(client):
    res = client.get(
        "/api/v1/core/persons",
        headers={"X-Forwarded-For": "203.0.113.10"},
    )
    assert res.status_code == 401


def test_local_read_endpoints_healthy(client):
    for path in (
        "/api/v1/core/persons",
        "/api/v1/core/persons/ea_dementia/briefs",
        "/api/v1/core/persons/ea_dementia/timeline",
        "/api/v1/vesta/persons/ea_dementia/summary",
        "/api/v1/senior-hub/persons/ea_dementia/board",
    ):
        res = client.get(path)
        assert res.status_code == 200, f"{path} failed: {res.status_code}"


def test_vesta360_device_and_event_ingestion(client, test_person_id):
    dev_id = f"dev_{uuid.uuid4().hex[:6]}"
    r_dev = client.post(
        "/api/v1/vesta/devices",
        json={
            "device_id": dev_id,
            "person_id": test_person_id,
            "room": "Hallway",
            "sensor_type": "door_contact",
        },
    )
    assert r_dev.status_code in (200, 201), r_dev.text

    r_evt = client.post(
        "/api/v1/vesta/events",
        json={
            "person_id": test_person_id,
            "device_id": dev_id,
            "room": "Hallway",
            "event_type": "door_open",
            "summary": "Front door opened at 02:45 AM",
            "is_night": True,
        },
    )
    assert r_evt.status_code in (200, 201), r_evt.text


def test_solid_pod_consent_blocks_then_allows_task(client, test_person_id):
    # 1. Link Solid Pod with read-only scope (no write:tasks)
    r_link = client.post(
        "/api/v1/solid/link",
        json={
            "person_id": test_person_id,
            "solid_webid": f"https://pod.example/{test_person_id}/profile/card#me",
            "pod_base_url": f"https://pod.example/{test_person_id}/",
            "consent_scopes": ["read:profile"],
        },
    )
    assert r_link.status_code in (200, 201), r_link.text

    # 2. Task creation should be blocked with 403
    r_blocked = client.post(
        "/api/v1/senior-hub/tasks",
        json={
            "person_id": test_person_id,
            "title": "Install motion-activated hallway light",
            "assigned_to": "Sarah",
            "priority": "high",
        },
    )
    assert r_blocked.status_code == 403, f"Expected 403, got {r_blocked.status_code}: {r_blocked.text}"
    assert r_blocked.json()["detail"]["error"] == "solid_pod_consent_denied"

    # 3. Expand consent scopes to allow write:tasks and write:signals
    r_expand = client.post(
        "/api/v1/solid/link",
        json={
            "person_id": test_person_id,
            "solid_webid": f"https://pod.example/{test_person_id}/profile/card#me",
            "pod_base_url": f"https://pod.example/{test_person_id}/",
            "consent_scopes": ["read:profile", "write:signals", "write:tasks"],
        },
    )
    assert r_expand.status_code in (200, 201), r_expand.text

    # 4. Task creation and carer note should now succeed
    r_task = client.post(
        "/api/v1/senior-hub/tasks",
        json={
            "person_id": test_person_id,
            "title": "Install motion-activated hallway light",
            "assigned_to": "Sarah",
            "priority": "high",
        },
    )
    assert r_task.status_code in (200, 201), r_task.text

    r_note = client.post(
        "/api/v1/senior-hub/notes",
        json={
            "person_id": test_person_id,
            "author": "Sarah",
            "category": "observation",
            "severity": "medium",
            "summary": "Resident woke disoriented near hallway at 2:45 AM",
        },
    )
    assert r_note.status_code in (200, 201), r_note.text


def test_brief_synthesis_and_context_hash_cache(client, test_person_id):
    # 1. Fresh synthesis
    r1 = client.post(f"/api/v1/core/persons/{test_person_id}/brief?force=true", json={})
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1.get("cache_hit") is False
    assert b1.get("narrative_brief")
    assert b1.get("recommended_actions")

    # 2. Cached repeat call (unchanged signals/tasks)
    t0 = time.perf_counter()
    r2 = client.post(f"/api/v1/core/persons/{test_person_id}/brief", json={})
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2.get("cache_hit") is True
    assert elapsed_ms < 500, f"Cached brief took too long: {elapsed_ms:.1f} ms"