import json, random, re
from pathlib import Path

src = Path("lip_slm_training_data.jsonl")
out_dir = Path("slm_data")
out_dir.mkdir(exist_ok=True)


def fix_citation_parens(text: str) -> str:
    # Fix unclosed "(YYYY.pdf" -> "(YYYY).pdf" before closing bracket or end of string
    return re.sub(r"\(([^()\]]+?)\.pdf(?=\]|$)", r"(\1).pdf", text)


valid_rows, seen, skipped, fixed_count = [], set(), 0, 0
for i, line in enumerate(src.read_text().splitlines(), 1):
    line = line.strip()
    if not line:
        continue
    try:
        obj = json.loads(line)
        msgs = obj.get("messages", [])
        roles = [m.get("role") for m in msgs]
        if "user" not in roles or "assistant" not in roles:
            skipped += 1
            continue
        if any(not str(m.get("content", "")).strip() for m in msgs):
            skipped += 1
            continue

        for m in msgs:
            orig = m["content"]
            cleaned = fix_citation_parens(orig)
            if cleaned != orig:
                m["content"] = cleaned
                fixed_count += 1

        key = json.dumps(msgs, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        valid_rows.append(obj)
    except json.JSONDecodeError:
        skipped += 1

random.seed(42)
random.shuffle(valid_rows)
n = len(valid_rows)
n_train = int(n * 0.8)
n_valid = int(n * 0.1)

splits = {
    "train.jsonl": valid_rows[:n_train],
    "valid.jsonl": valid_rows[n_train:n_train + n_valid],
    "test.jsonl":  valid_rows[n_train + n_valid:],
}

for fname, rows in splits.items():
    (out_dir / fname).write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")

print(f"Valid unique: {n} | Fixed message fields: {fixed_count} | Skipped/invalid: {skipped}")
print(f"Splits -> train: {len(splits['train.jsonl'])}, valid: {len(splits['valid.jsonl'])}, test: {len(splits['test.jsonl'])}")