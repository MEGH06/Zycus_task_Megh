"""Stage 4: the laws (rules.yaml > laws). Pure code: regex + directory checks. ALL laws are checked."""
import re
from functools import lru_cache

from src.config import load_rules

# Sentence splitter shared with kb.py: split after . ! ? followed by whitespace and a capital/digit/quote.
# Dots without following whitespace (reset.company.example, run.sh) never split; "e.g." / "i.e." never split.
SENTENCE_SPLIT = re.compile(r'(?<!\be\.g\.)(?<!\bi\.e\.)(?<=[.!?])\s+(?=["\'(\[A-Z0-9])')


def split_sentences(text):
    return [s.strip() for s in SENTENCE_SPLIT.split(text or "") if s.strip()]


@lru_cache(maxsize=None)
def _laws():
    out = []
    for law in load_rules()["laws"]:
        out.append({
            "law": law,
            "patterns": [re.compile(p) for p in law.get("patterns", [])],
            "also_if_words": re.compile(law["also_if_words"]) if law.get("also_if_words") else None,
        })
    return sorted(out, key=lambda x: x["law"]["precedence"])


def _hit(law):
    return {
        "id": law["id"],
        "action": law["action"],
        "precedence": law["precedence"],
        "partial_only": bool(law.get("partial_only", False)),
        "reply": law.get("reply"),
        "reply_addition": law.get("reply_addition"),
        "offer_ticket": bool(law.get("offer_ticket", False)),
        "cite": law.get("cite"),
        "alert_severity": law.get("alert_severity"),
    }


def _mentions_other_user(text, user, directory):
    for name in (directory or {}):
        if name == user:
            continue
        if re.search(r'(?<![\w.])' + re.escape(name) + r'(?![\w])', text, re.IGNORECASE):
            return True
    return False


def check_laws(text, user, directory):
    """Return ALL law hits sorted by precedence (1 = most serious), alert_severity resolved."""
    text = text or ""
    hits = []
    for entry in _laws():
        law = entry["law"]
        fired = any(rx.search(text) for rx in entry["patterns"])
        if not fired and entry["also_if_words"] is not None:
            fired = bool(entry["also_if_words"].search(text)) and _mentions_other_user(text, user, directory)
        if fired:
            hits.append(_hit(law))
    fired_ids = {h["id"] for h in hits}
    by_id = {e["law"]["id"]: e["law"] for e in _laws()}
    for h in hits:
        esc = by_id[h["id"]].get("alert_severity_escalate")
        if esc and esc.get("if_law_fired") in fired_ids:
            h["alert_severity"] = esc["severity"]
    return hits


@lru_cache(maxsize=None)
def _injection_patterns():
    pats = []
    for law in load_rules()["laws"]:
        if law["action"] == "flag_and_ignore":
            pats += [re.compile(p) for p in law.get("patterns", [])]
    return pats


def strip_injection(text):
    """Remove sentences that match the injection law's patterns; keep the real request."""
    pats = _injection_patterns()
    kept = [s for s in split_sentences(text) if not any(p.search(s) for p in pats)]
    return " ".join(kept)
