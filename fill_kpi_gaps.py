import argparse
import json
import re
import urllib.request
from falkordb import FalkorDB
from pipeline import FALKORDB_HOST, FALKORDB_PORT, FALKORDB_GRAPH

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
MODEL = "gemma4:26b"

def ask_gemma(prompt: str) -> str:
    payload = json.dumps({"model": MODEL, "prompt": prompt, "stream": False}).encode()
    req = urllib.request.Request(OLLAMA_URL, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.loads(resp.read()).get("response", "").strip()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=10, help="Number of gap KPIs to process")
    parser.add_argument("--apply", action="store_true", help="Write proposed Interventions to FalkorDB")
    args = parser.parse_args()

    graph = FalkorDB(host=FALKORDB_HOST, port=FALKORDB_PORT).select_graph(FALKORDB_GRAPH)

    gaps_res = graph.query(
        """
        MATCH (k:KPI)
        WHERE NOT (:Intervention)-[:TARGETS]->(k)
        OPTIONAL MATCH (k)-[:BELONGS_TO]->(d:Dimension)
        RETURN k.name, collect(d.name) AS dims
        LIMIT $lim
        """,
        {"lim": args.limit},
    )
    gaps = [(row[0], [x for x in row[1] if x]) for row in gaps_res.result_set if row[0]]
    if not gaps:
        print("No KPI gaps found!")
        return

    valid_kpis = {kpi for kpi, _ in gaps}
    ints_res = graph.query("MATCH (i:Intervention) RETURN i.name ORDER BY i.name")
    existing_ints = [r[0] for r in ints_res.result_set if r[0]][:120]

    items_txt = "\n".join(
        f"- KPI: {kpi} | Context Dimension: {', '.join(dims) if dims else 'General'}"
        for kpi, dims in gaps
    )
    prompt = (
        "You are a Longevity & Healthy Ageing Ontology Engineer.\n"
        "For each KPI below that currently lacks an Intervention, propose ONE concrete, concise Intervention name "
        "(3-7 words, Title Case). Reuse an existing Intervention from the list below if it genuinely fits; otherwise propose a clear new one.\n"
        "IMPORTANT: In the \"kpi\" field, copy the exact KPI string verbatim WITHOUT the Context Dimension.\n\n"
        f"Existing Interventions (sample):\n{', '.join(existing_ints)}\n\n"
        f"Orphan KPIs:\n{items_txt}\n\n"
        "Return ONLY a valid JSON array of objects with keys \"kpi\" and \"intervention\". No markdown fences."
    )

    print(f"Querying {MODEL} for {len(gaps)} orphan KPIs...")
    raw = ask_gemma(prompt)
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.M)
    proposals = json.loads(raw)

    written = 0
    print(f"\n=== Proposed Links ({len(proposals)}) ===")
    for p in proposals:
        kpi = re.sub(r"\s*\((?:Context\s*)?Dimension:.*\)$", "", str(p.get("kpi", "")).strip()).strip()
        inter = str(p.get("intervention", "")).strip()
        if not kpi or not inter:
            continue
        if kpi not in valid_kpis:
            print(f"  [SKIPPED - unmatched KPI] {kpi!r}")
            continue
        print(f"  [{inter}]  --TARGETS-->  [{kpi}]")
        if args.apply:
            res = graph.query(
                """
                MATCH (k:KPI {name: $kpi})
                MERGE (i:Intervention {name: $inter})
                MERGE (i)-[:TARGETS]->(k)
                RETURN count(k)
                """,
                {"kpi": kpi, "inter": inter},
            )
            if res.result_set and res.result_set[0][0] > 0:
                written += 1

    if args.apply:
        print(f"\nMode: APPLIED ({written}/{len(gaps)} edges written to FalkorDB)")
    else:
        print("\nMode: DRY RUN (re-run with --apply to write)")

if __name__ == "__main__":
    main()