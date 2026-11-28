"""Stage 5: classify a (redacted) message into one of data/categories.json.

LLM first (output validated against the category list); if the LLM is off, fails, or returns
an invalid category, fall back to keyword scoring from rules.yaml > fallback_keywords.
`asked_for_ticket` and `already_tried` are always also detected in code by regex
(rules.yaml > ticket_request_patterns / followup_rule.patterns), so the LLM can only add, never remove.
"""
import re
from functools import lru_cache

try:
    from src import config as _config
except Exception:  # pragma: no cover
    _config = None

try:
    from src import llm as _llm
except Exception:  # pragma: no cover
    _llm = None

_DEFAULT_TICKET_PATTERNS = [
    r"(?i)\b(?:raise|open|create|log|file|submit)\s+(?:a\s+|an\s+|the\s+|me\s+a\s+)?(?:new\s+)?(?:ticket|incident)\b",
    r"(?i)\bticket\s+(?:bana|banao|chahiye|kholo)",
]
_DEFAULT_TRIED_PATTERNS = [
    r"(?i)\b(?:already\s+(?:tried|did|done|restarted|followed)|tried\s+(?:that|this|it|those|these|the\s+steps|everything)|"
    r"still\s+not\s+working|still\s+locked|didn'?t\s+(?:work|help)|did\s+not\s+(?:work|help)|doesn'?t\s+help|"
    r"nahi\s+hua|abhi\s+bhi|kar\s+liya|try\s+kiya)\b",
]
# Common Hinglish function words; two or more in a message -> language "Hinglish".
_HINGLISH = set("mera meri mere mujhe kal se bahut bohot chal raha rahi hai hain tha thi nahi nahin kar karo "
                "kiya gaya gayi pe ka ki ke ko mein aur kya kyun bhi abhi kaam ho hua".split())
# Suffixes allowed after a keyword (so "disconnect" matches "disconnecting", but "tea" does not match "teams").
_SUFFIX = r"(?:s|es|ed|d|ing|er|ers|e|ging|ped|ping|ming|ning)?"


def _rules():
    try:
        return _config.load_rules() or {}
    except Exception:
        try:
            import yaml
            from pathlib import Path
            with open(Path(__file__).resolve().parent.parent / "data" / "rules.yaml", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except Exception:
            return {}


def _categories():
    try:
        return list(_config.load_categories())
    except Exception:
        try:
            import json
            from pathlib import Path
            with open(Path(__file__).resolve().parent.parent / "data" / "categories.json", encoding="utf-8") as f:
                return list(json.load(f)["categories"])
        except Exception:
            return ["Other"]


@lru_cache(maxsize=None)
def _compiled():
    r = _rules()
    kw = {}
    for cat, words in (r.get("fallback_keywords") or {}).items():
        kw[cat] = [(w, re.compile(r"(?<![a-z0-9])" + re.escape(w.lower()) + _SUFFIX + r"(?![a-z0-9])"))
                   for w in (words or [])]
    tp = r.get("ticket_request_patterns") or _DEFAULT_TICKET_PATTERNS
    fp = (r.get("followup_rule") or {}).get("patterns") or _DEFAULT_TRIED_PATTERNS
    return kw, [re.compile(p) for p in tp], [re.compile(p) for p in fp]


def keyword_classify(text):
    """Fallback: (category, score, matched_keywords). Highest count wins; ties -> earliest mention."""
    kw, _, _ = _compiled()
    low = (text or "").lower()
    cats = _categories()
    best = ("Other", 0, 10 ** 9, [])
    for cat, pats in kw.items():
        if cat not in cats:
            continue
        hits, first = [], 10 ** 9
        for w, rx in pats:
            m = rx.search(low)
            if m:
                hits.append(w)
                first = min(first, m.start())
        if hits and (len(hits) > best[1] or (len(hits) == best[1] and first < best[2])):
            best = (cat, len(hits), first, hits)
    return best[0], best[1], best[3]


def asked_for_ticket(text):
    _, tp, _ = _compiled()
    return any(p.search(text or "") for p in tp)


def already_tried(text):
    _, _, fp = _compiled()
    return any(p.search(text or "") for p in fp)


def detect_language(text):
    toks = re.findall(r"[a-z]+", (text or "").lower())
    return "Hinglish" if sum(t in _HINGLISH for t in toks) >= 2 else "English"


def classify(text, history=None):
    """-> {"category","intents","language","asked_for_ticket","already_tried","mode"}."""
    text = text or ""
    cats = _categories()
    ticket = asked_for_ticket(text)
    tried = already_tried(text)
    res = None
    try:
        if _llm is not None and _llm.available():
            res = _llm.classify(text, cats, history or [])
    except Exception:
        res = None
    if res and res.get("category") in cats:
        intents = list(res.get("intents") or [])
        out = {"category": res["category"], "intents": intents,
               "language": res.get("language") or detect_language(text),
               "asked_for_ticket": bool(res.get("asked_for_ticket")) or ticket,
               "already_tried": bool(res.get("already_tried")) or tried, "mode": "llm"}
    else:
        cat, _, _ = keyword_classify(text)
        out = {"category": cat, "intents": ["it_issue"] if cat != "Other" else [],
               "language": detect_language(text), "asked_for_ticket": ticket,
               "already_tried": tried, "mode": "fallback"}
    for flag, name in ((out["asked_for_ticket"], "ticket_request"), (out["already_tried"], "followup")):
        if flag and name not in out["intents"]:
            out["intents"].append(name)
    return out
