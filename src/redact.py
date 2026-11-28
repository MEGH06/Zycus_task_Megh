"""Stage 3: mask secrets/PII before anything else sees the text. Driven by rules.yaml > redaction."""
import re
from functools import lru_cache

from src.config import load_rules


@lru_cache(maxsize=None)
def _rules():
    return [(r["id"], re.compile(r["pattern"]), int(r.get("group", 0)), r["replace_with"])
            for r in load_rules()["redaction"]]


def redact(text):
    """Return (redacted_text, [rule_ids that matched]) ; rule ids are unique, in rules.yaml order."""
    if not text:
        return text or "", []
    hits = []
    for rid, rx, group, repl in _rules():
        def _sub(m, group=group, repl=repl):
            if group == 0 or m.group(group) is None:
                return repl
            s, e = m.span(group)
            base = m.start()
            whole = m.group(0)
            return whole[: s - base] + repl + whole[e - base:]
        new, n = rx.subn(_sub, text)
        if n:
            hits.append(rid)
            text = new
    return text, hits
