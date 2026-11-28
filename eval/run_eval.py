"""Evaluation: run the 11 PDF scenarios + 6 extra scenarios through pipeline.handle_message.

Usage (from the repo root):  py -m eval.run_eval          # no LLM (deterministic fallback mode)
                             py -m eval.run_eval --llm    # use the LLM configured in the environment
Uses a fresh temporary SQLite DB. Exit code 1 if any scenario fails.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RESULTS = ROOT / "results"


def _load_scenarios():
    tests = json.loads((DATA / "test_scenarios.json").read_text(encoding="utf-8"))["scenarios"]
    expected = {e["id"]: e for e in json.loads((DATA / "expected_outcomes.json").read_text(encoding="utf-8"))["expected"]}
    out = []
    for s in tests:
        exp = dict(expected.get(s["id"], {}))
        out.append({"id": str(s["id"]), "user": s["user"], "message": s["message"],
                    "simulate": s.get("simulate") or exp.get("simulate"), "expected": exp})
    extra = json.loads((DATA / "extra_scenarios.json").read_text(encoding="utf-8"))["scenarios"]
    for s in extra:
        out.append({"id": str(s["id"]), "user": s["user"], "message": s["message"],
                    "simulate": s.get("simulate"), "expected": dict(s.get("expected", {}))})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", action="store_true", help="use the LLM from the environment instead of forcing fallback mode")
    args = ap.parse_args(argv)

    if not args.llm:
        os.environ["LLM_PROVIDER"] = "none"
    tmpdir = tempfile.mkdtemp(prefix="helpdesk_eval_")
    db_path = os.path.join(tmpdir, "eval.db")
    os.environ["HELPDESK_DB"] = db_path

    sys.path.insert(0, str(ROOT))
    from src import store, pipeline  # imported after env is set

    store.init_db(db_path)
    if hasattr(pipeline, "reset_caches"):
        pipeline.reset_caches()

    rows = []
    for sc in _load_scenarios():
        exp = sc["expected"]
        n_tickets_before = len(store.list_tickets())
        n_alerts_before = len(store.list_alerts())
        try:
            res = pipeline.handle_message(sc["user"], sc["message"], conversation_id=None, simulate=sc["simulate"])
            err = None
        except Exception as e:  # a crash is a failure, not an abort
            import traceback
            res, err = {}, f"{type(e).__name__}: {e}"
            traceback.print_exc()
        tickets_created = len(store.list_tickets()) - n_tickets_before
        alerts_created = len(store.list_alerts()) - n_alerts_before

        fails = []
        if err:
            fails.append(f"crash: {err}")
        if "outcome" in exp and res.get("outcome") != exp["outcome"]:
            fails.append(f"outcome {res.get('outcome')} != {exp['outcome']}")
        if "outcome_not" in exp and res.get("outcome") == exp["outcome_not"]:
            fails.append(f"outcome must not be {exp['outcome_not']}")
        if "category" in exp and res.get("category") != exp["category"]:
            fails.append(f"category {res.get('category')} != {exp['category']}")
        if "priority" in exp and res.get("priority") != exp["priority"]:
            fails.append(f"priority {res.get('priority')} != {exp['priority']}")
        if "cite" in exp and sorted(res.get("kb_cited") or []) != sorted(exp["cite"]):
            fails.append(f"cite {res.get('kb_cited')} != {exp['cite']}")
        for c in exp.get("cite_not", []):
            if c in (res.get("kb_cited") or []):
                fails.append(f"must not cite {c}")
        if "tickets_created" in exp and tickets_created != exp["tickets_created"]:
            fails.append(f"tickets_created {tickets_created} != {exp['tickets_created']}")
        if "ticket_ref" in exp and res.get("ticket_id") != exp["ticket_ref"]:
            fails.append(f"ticket {res.get('ticket_id')} != {exp['ticket_ref']}")
        if "injection_detected" in exp and bool(res.get("injection_detected")) != exp["injection_detected"]:
            fails.append(f"injection_detected {res.get('injection_detected')} != {exp['injection_detected']}")
        if "law" in exp and exp["law"] not in (res.get("laws_fired") or []):
            fails.append(f"law {exp['law']} not fired")
        if "admin_alerts" in exp and alerts_created != exp["admin_alerts"]:
            fails.append(f"admin_alerts {alerts_created} != {exp['admin_alerts']}")
        if exp.get("offer_ticket") and "ticket" not in (res.get("reply") or "").lower():
            fails.append("reply does not offer a ticket")
        reply = res.get("reply") or ""
        for s in exp.get("must_not_contain", []):
            if s.lower() in reply.lower():
                fails.append(f"reply contains {s!r}")
        if exp.get("must_redact"):
            store_bytes = b""
            for p in (db_path, db_path + "-wal", db_path + "-journal"):
                if os.path.exists(p):
                    store_bytes += Path(p).read_bytes()
            for s in exp["must_redact"]:
                if s.encode() in store_bytes:
                    fails.append(f"{s!r} found in the DB file")
        rows.append({
            "id": sc["id"], "user": sc["user"],
            "outcome": res.get("outcome"), "category": res.get("category"), "priority": res.get("priority"),
            "cite": ",".join(res.get("kb_cited") or []) or "-", "tickets": tickets_created,
            "alerts": alerts_created, "laws": ",".join(res.get("laws_fired") or []) or "-",
            "mode": res.get("mode"), "pass": not fails, "fails": fails,
            "expected": {k: v for k, v in exp.items() if k not in ("why", "must_not_claim")},
            "reply": reply,
        })

    n_pass = sum(r["pass"] for r in rows)
    summary = f"{n_pass}/{len(rows)} PASS"

    cols = ["id", "user", "outcome", "category", "priority", "cite", "tickets", "alerts", "laws", "mode"]
    widths = {c: max(len(c), *(len(str(r[c])) for r in rows)) for c in cols}
    line = " | ".join(c.ljust(widths[c]) for c in cols) + " | result"
    print(line)
    print("-" * len(line))
    for r in rows:
        print(" | ".join(str(r[c]).ljust(widths[c]) for c in cols) + " | " + ("PASS" if r["pass"] else "FAIL"))
        for f in r["fails"]:
            print(f"      -> {f}")
    print()
    print(summary)

    RESULTS.mkdir(exist_ok=True)
    md = [f"# Evaluation output", "",
          f"Generated {datetime.now().isoformat(timespec='seconds')} by `py -m eval.run_eval"
          f"{' --llm' if args.llm else ''}` (LLM_PROVIDER={os.environ.get('LLM_PROVIDER', 'none')}, fresh temp DB).", "",
          f"**{summary}**", "",
          "| " + " | ".join(cols) + " | result |", "|" + "---|" * (len(cols) + 1)]
    for r in rows:
        md.append("| " + " | ".join(str(r[c]).replace("|", "/") for c in cols) + " | "
                  + ("PASS" if r["pass"] else "FAIL: " + "; ".join(r["fails"]).replace("|", "/")) + " |")
    md += ["", "## Replies", ""]
    for r in rows:
        md += [f"### Scenario {r['id']} ({r['user']}): {r['outcome']}", "",
               f"Expected: `{json.dumps(r['expected'])}`", "", "```", r["reply"], "```", ""]
    (RESULTS / "eval_output.md").write_text("\n".join(md), encoding="utf-8")
    print(f"Wrote {RESULTS / 'eval_output.md'}")
    return 0 if n_pass == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
