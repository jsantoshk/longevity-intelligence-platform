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
        print("\nWalkthrough complete.")


if __name__ == "__main__":
    main()