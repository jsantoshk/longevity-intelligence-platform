import os
import sys
import time
import httpx

BASE_URL = os.getenv("LIP_BASE_URL", "http://127.0.0.1:8000")
API_KEY = os.getenv("LIP_API_KEY", "")
PROFILES = ["ea_solo", "ea_discharge", "ea_isolation", "ea_mci", "ea_dementia"]


def headers() -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    if API_KEY:
        h["X-API-Key"] = API_KEY
    return h


def main() -> None:
    with httpx.Client(base_url=BASE_URL, headers=headers(), timeout=60.0) as client:
        print(f"=== LIP Colleague Walkthrough ({BASE_URL}) ===\n")

        # 1. Core & Spoke Health Across Seeded Profiles
        persons_res = client.get("/api/v1/core/persons")
        persons_res.raise_for_status()
        persons_data = persons_res.json()
        persons = persons_data if isinstance(persons_data, list) else persons_data.get("persons", [])
        known_ids = {p.get("person_id") for p in persons if isinstance(p, dict)}
        print(f"Persons in core: {len(known_ids)}")

        present_profiles = [pid for pid in PROFILES if pid in known_ids]
        print(f"Seeded Dementia360-EA profiles found: {present_profiles or 'none matching exact IDs'}\n")

        for pid in (present_profiles or list(known_ids)[:2]):
            print(f"--- Profile: {pid} ---")
            tl = client.get(f"/api/v1/core/persons/{pid}/timeline", params={"limit": 5})
            board = client.get(f"/api/v1/senior-hub/persons/{pid}/board", params={"limit": 5})
            vesta = client.get(f"/api/v1/vesta/persons/{pid}/summary", params={"limit": 5})
            print(f"  Timeline : {tl.status_code}")
            print(f"  CareBoard: {board.status_code}")
            print(f"  Vesta    : {vesta.status_code}")

        # 2. Brief Synthesis & Cache Check
        target = present_profiles[-1] if present_profiles else next(iter(known_ids), None)
        if not target:
            print("No person_id available to synthesize brief.")
            sys.exit(0)

        print(f"\n--- Brief Synthesis & Cache Check on '{target}' ---")
        t0 = time.perf_counter()
        b1 = client.post(f"/api/v1/core/persons/{target}/brief", params={"force": "true"}, json={})
        b1.raise_for_status()
        d1 = b1.json()
        print(f"  Fresh brief : {time.perf_counter() - t0:.2f}s | cache_hit={d1.get('cache_hit')}")

        t1 = time.perf_counter()
        b2 = client.post(f"/api/v1/core/persons/{target}/brief", json={})
        b2.raise_for_status()
        d2 = b2.json()
        print(f"  Cached brief: {(time.perf_counter() - t1) * 1000:.1f} ms | cache_hit={d2.get('cache_hit')}")

        # 3. Solid Pod Consent Enforcement, Ingest & JSON-LD Export
        print("\n--- Solid Pod Spoke Walkthrough ---")
        pods_res = client.get("/api/v1/solid/pods")
        pods_res.raise_for_status()
        print(f"  GET /api/v1/solid/pods : {pods_res.status_code}")

        # Create an isolated person so seeded profiles stay clean
        p_res = client.post(
            "/api/v1/core/persons",
            json={
                "preferred_name": "Solid Walkthrough Resident",
                "postcode": "RG40 3AB",
                "metadata": {"source": "demo_walkthrough"},
            },
        )
        p_res.raise_for_status()
        p_data = p_res.json()
        demo_pid = p_data.get("person_id") or p_data.get("person", {}).get("person_id")

        # Link Pod with read-only scope
        r_link = client.post(
            "/api/v1/solid/link",
            json={
                "person_id": demo_pid,
                "solid_webid": f"https://pod.example/{demo_pid}/profile/card#me",
                "pod_base_url": f"https://pod.example/{demo_pid}/",
                "consent_scopes": ["read:profile"],
            },
        )
        r_link.raise_for_status()
        print(f"  Link Pod (read-only)   : {r_link.status_code} ({demo_pid})")

        # Confirm unauthorized task write is blocked with 403
        r_blocked = client.post(
            "/api/v1/senior-hub/tasks",
            json={
                "person_id": demo_pid,
                "title": "Check hallway motion sensor battery",
                "assigned_to": "Carer Team",
                "priority": "medium",
            },
        )
        print(f"  Task without consent   : {r_blocked.status_code} (expected 403)")

        # Grant write scopes and retry
        r_grant = client.post(
            "/api/v1/solid/link",
            json={
                "person_id": demo_pid,
                "solid_webid": f"https://pod.example/{demo_pid}/profile/card#me",
                "pod_base_url": f"https://pod.example/{demo_pid}/",
                "consent_scopes": ["read:profile", "write:signals", "write:tasks"],
            },
        )
        r_grant.raise_for_status()

        r_allowed = client.post(
            "/api/v1/senior-hub/tasks",
            json={
                "person_id": demo_pid,
                "title": "Check hallway motion sensor battery",
                "assigned_to": "Carer Team",
                "priority": "medium",
            },
        )
        print(f"  Task after consent     : {r_allowed.status_code} (expected 200/201)")

        # Ingest a resource update from the Solid Pod
        r_ingest = client.post(
            f"/api/v1/solid/persons/{demo_pid}/ingest",
            json={
                "signal_type": "solid_pod_update",
                "severity": "info",
                "summary": "Medication schedule updated in resident Solid Pod",
                "resource_path": "/private/health/meds.ttl",
                "payload": {"source": "solid_pod"},
            },
        )
        print(f"  Pod resource ingest    : {r_ingest.status_code}")

        # Export JSON-LD snapshot for the seeded target profile
        r_export = client.get(f"/api/v1/solid/persons/{target}/export", params={"limit": 10})
        r_export.raise_for_status()
        export_keys = list(r_export.json().keys())[:5]
        print(f"  JSON-LD export ({target}): {r_export.status_code} | keys={export_keys}")

        print("\nWalkthrough complete.")


if __name__ == "__main__":
    main()