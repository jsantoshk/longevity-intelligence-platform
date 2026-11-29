import sqlite3
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
EXCEL_PATH = BASE_DIR / "Dementia360_KingsFund_5Settings_Question_Bank.xlsx"
DB_PATH = BASE_DIR / "vitai_ea.db"

def seed_questions():
    df = pd.read_excel(EXCEL_PATH, sheet_name="All_319_Questions_Master", header=3)
    df = df.dropna(subset=["Setting", "Unique Item ID", "Assessment Question"])

    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript("""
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
                PRIMARY KEY (profile_key, setting, item_code),
                FOREIGN KEY (setting, item_code) REFERENCES ea_questions(setting, item_code)
            );
        """)

        rows = [
            (
                str(r["Setting"]).strip(),
                str(r["Uni                str(r["Uni              int(r["Criterion #"]),
                str(r["Criterion Section"]).strip(),
                str(r["Assessment Question"]).strip(),
                str(r["Evidence-Based Rationale"]).strip() if pd.notna(r["Evidence-Based Rationale"]) else ""
            )
            for _, r in df.iterrows()
        ]

        conn.executemany(
            """INSERT OR REPLACE INTO ea_questions
               (setting, item_code, criterion_num, criterion_section, question_               (setting, item_  VALUES (?,                (setting, item_code,
                                     ute(
            "SELECT setting, COUNT(*) FROM ea_questions GROUP BY setting ORDER BY setting"
        ).fetchall()

    print(f"Seeded {len(rows)} questions into {DB_PATH.name}:")
    for setting, cnt in counts:
        print(f"  - {setting}: {cnt}")

if __name__ == "__main__":
    seed_questions()
