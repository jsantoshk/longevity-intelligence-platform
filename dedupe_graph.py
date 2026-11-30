import re
import sys
from collections import defaultdict
from falkordb import FalkorDB
from pipeline import FALKORDB_HOST, FALKORDB_PORT, FALKORDB_GRAPH

APPLY = "--apply" in sys.argv

def norm_key(name: str) -> str:
    s = name.lower().strip()
    s = s.replace("&", " and ")
    s = s.replace("-", "")  # "well-being" == "wellbeing"
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s

graph = FalkorDB(host=FALKORDB_HOST, port=FALKORDB_PORT).select_graph(FALKORDB_GRAPH)

def dedupe_label(label: str):
    res = graph.query(f"MATCH (n:{label}) OPTIONAL MATCH (n)-[r]-() RETURN n.name, count(r) AS deg")
    groups = defaultdict(list)
    for name, deg in res.result_set:
        if name:
            groups[norm_key(name)].append((deg, name))

    merges = []
    for key, items in groups.items():
        if len(items) < 2:
            continue
        # Winner: highest edge count, then shortest clean name
        items.sort(key=lambda x: (-x[0], len(x[1]), x[1]))
        winner_deg, winner = items[0]
        for dup_deg, dup in items[1:]:
            merges.append((dup, dup_deg, winner, winner_deg))

    print(f"\n=== {label}: {len(merges)} safe duplicate(s) ===")
    for dup, d_deg, win, w_deg in merges:
        print(f"  MERGE  {dup!r} ({d_deg} edges)  -->  {win!r} ({w_deg} edges)")
        if APPLY:
            if label == "Dimension":
                graph.query(
                    """
                    MATCH (dup:Dimension {name: $dup}), (win:Dimension {name: $win})
                    OPTIONAL MATCH (k:KPI)-[:BELONGS_TO]->(dup)
                    WITH dup, win, collect(k) AS kpis
                    FOREACH (k IN kpis | MERGE (k)-[:BELONGS_TO]->(win))
                    DETACH DELETE dup
                    """,
                    {"dup": dup, "win": win},
                )
            elif label == "KPI":
                graph.query(
                    """
                    MATCH (dup:KPI {name: $dup}), (win:KPI {name: $win})
                    OPTIONAL MATCH (dup)-[:BELONGS_TO]->(d:Dimension)
                    WITH dup, win, collect(d) AS dims
                    FOREACH (d IN dims | MERGE (win)-[:BELONGS_TO]->(d))
                    WITH dup, win
                    OPTIONAL MATCH (i:Intervention)-[:TARGETS]->(dup)
                    WITH dup, win, collect(i) AS ints
                    FOREACH (i IN ints | MERGE (i)-[:TARGETS]->(win))
                    DETACH DELETE dup
                    """,
                    {"dup": dup, "win": win},
                )
            elif label == "Intervention":
                graph.query(
                    """
                    MATCH (dup:Intervention {name: $dup}), (win:Intervention {name: $win})
                    OPTIONAL MATCH (dup)-[:TARGETS]->(k:KPI)
                    WITH dup, win, collect(k) AS kpis
                    FOREACH (k IN kpis | MERGE (win)-[:TARGETS]->(k))
                    DETACH DELETE dup
                    """,
                    {"dup": dup, "win": win},
                )

for lbl in ("Dimension", "KPI", "Intervention"):
    dedupe_label(lbl)

print("\nMode:", "APPLIED" if APPLY else "DRY RUN (no changes made; re-run with --apply to execute)")