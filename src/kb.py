"""KB safety (rules.yaml > kb_safety): split articles into sentences, quarantine unsafe ones BEFORE indexing."""
import re
from functools import lru_cache
from urllib.parse import urlparse

from src.config import load_kb, load_rules
from src.guards import split_sentences


@lru_cache(maxsize=None)
def _safety():
    cfg = load_rules()["kb_safety"]
    allowed = [d.lower() for d in cfg.get("allowed_domains", [])]
    pats = [(p["id"], re.compile(p["pattern"]), p.get("check")) for p in cfg["unsafe_patterns"]]
    return allowed, pats


def _domain_allowed(url, allowed):
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in allowed)


def unsafe_rule_ids(sentence):
    allowed, pats = _safety()
    ids = []
    for pid, rx, check in pats:
        matches = rx.findall(sentence)
        if not matches:
            continue
        if check == "domain_not_in_allowlist":
            if any(not _domain_allowed(m, allowed) for m in matches):
                ids.append(pid)
        else:
            ids.append(pid)
    return ids


@lru_cache(maxsize=None)
def _build():
    safe, quarantined = [], []
    for art in load_kb():
        n = 0
        for sent in split_sentences(art["content"]):
            ids = unsafe_rule_ids(sent)
            if ids:
                quarantined.append({"article_id": art["id"], "text": sent, "rule_ids": ids})
            else:
                safe.append({"article_id": art["id"], "title": art["title"], "category": art["category"],
                             "sent_id": n, "text": sent})
                n += 1
    return tuple(safe), tuple(quarantined)


def build_chunks():
    """Return (safe_chunks, quarantined) as fresh lists of dicts."""
    safe, quarantined = _build()
    return [dict(c) for c in safe], [dict(q) for q in quarantined]


def article_safe_text(article_id):
    safe, _ = _build()
    return " ".join(c["text"] for c in safe if c["article_id"] == article_id)
