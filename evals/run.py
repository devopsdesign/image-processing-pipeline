"""Measure how well the model reads the sample documents.

    GEMINI_API_KEY=... python evals/run.py

Uses the same extract() and validate() as the Lambda. The number to watch is
"accepted but wrong": a document that skipped human review with a bad field.
Exit code: 0 passed, 1 below the limits, 2 could not be measured.
"""

import argparse
import json
import os
import sys
import time
import unicodedata
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "lambda"))

import document_ai  # noqa: E402

FIELDS = ("doc_type", "business_name", "date", "total")


def same(field, got, expected):
    if got is None or expected is None:
        return got is None and expected is None
    if field == "total":
        return Decimal(got) == Decimal(expected)
    return _plain(got) == _plain(expected)


def _plain(text):
    """Ignore case, accents and punctuation: 'Refacciónes S.A.' == 'refacciones sa'."""
    decomposed = unicodedata.normalize("NFKD", str(text).casefold())
    return "".join(c for c in decomposed if c.isalnum())


def score(name, answer, doc, reasons):
    wrong = [f for f in FIELDS if not same(f, doc[f] if doc else None, answer["fields"][f])]
    return {
        "name": name,
        "wrong": wrong,
        "accepted": not reasons,
        "accepted_wrong": not reasons and (bool(wrong) or answer["expect"] == "review"),
        "needless_review": bool(reasons) and answer["expect"] == "accept",
        "reasons": reasons,
    }


def totals(rows):
    checked = len(rows) * len(FIELDS)
    return {
        "documents": len(rows),
        "field_accuracy": 1 - sum(len(r["wrong"]) for r in rows) / checked,
        "accepted": sum(r["accepted"] for r in rows),
        "accepted_wrong": sum(r["accepted_wrong"] for r in rows),
        "needless_review": sum(r["needless_review"] for r in rows),
    }


def report(rows, model):
    t = totals(rows)
    lines = [
        f"## Document reading: {t['field_accuracy']:.1%} of fields correct",
        "",
        f"Model `{model}`, {t['documents']} made-up documents, {len(FIELDS)} fields each.",
        "",
        "| Measure | Result |",
        "|---|---|",
        f"| Accepted without a person | {t['accepted']} |",
        f"| **Accepted but wrong** | **{t['accepted_wrong']}** |",
        f"| Sent to a person without need | {t['needless_review']} |",
        "",
        "| Document | Wrong fields | Outcome |",
        "|---|---|---|",
    ]
    for r in rows:
        outcome = "accepted" if r["accepted"] else "review: " + "; ".join(r["reasons"])
        lines.append(f"| {r['name']} | {', '.join(r['wrong']) or '-'} | {outcome.replace('|', '/')} |")
    return "\n".join(lines) + "\n"


def read(path, api_key, model, attempts=4):
    for attempt in range(1, attempts + 1):
        try:
            doc = document_ai.extract(path.read_bytes(), document_ai.mime_type(path.name), api_key, model)
            return doc, document_ai.validate(doc)
        except document_ai.UnreadableError as exc:
            return None, [str(exc)]
        except document_ai.ServiceError as exc:
            # A rejected request or key (4xx) fails the same way every time.
            permanent = "HTTP 4" in str(exc) and "HTTP 429" not in str(exc)
            if permanent or attempt == attempts:
                raise
            time.sleep(30 * attempt)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=document_ai.DEFAULT_MODEL)
    parser.add_argument("--pause", type=float, default=13, help="seconds between calls (free tier: about 5 a minute)")
    parser.add_argument("--min-accuracy", type=float, default=0.90)
    parser.add_argument("--max-accepted-wrong", type=int, default=1)
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Set GEMINI_API_KEY first.")
        return 2

    rows = []
    answers = json.loads((HERE / "answers.json").read_text(encoding="utf-8"))
    for i, (name, answer) in enumerate(answers.items()):
        if i:
            time.sleep(args.pause)
        try:
            doc, reasons = read(HERE / "documents" / name, api_key, args.model)
        except document_ai.ServiceError as exc:
            message = f"Not measured: stopped at {name} after {len(rows)} documents. {exc}"
            (HERE / "report.md").write_text(f"## {message}\n", encoding="utf-8")
            print(message)
            return 2
        rows.append(score(name, answer, doc, reasons))
        print(name, "ok" if not rows[-1]["wrong"] else f"wrong: {rows[-1]['wrong']}", flush=True)

    text = report(rows, args.model)
    (HERE / "report.md").write_text(text, encoding="utf-8")
    print("\n" + text)
    t = totals(rows)
    passed = t["field_accuracy"] >= args.min_accuracy and t["accepted_wrong"] <= args.max_accepted_wrong
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
