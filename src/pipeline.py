"""The helpdesk decision pipeline (owner: Agent D).

handle_message(user, text, conversation_id=None, simulate=None) -> Result dict (see docs/CONTRACT.md).

Stages run in the order given by rules.yaml > pipeline. All policy (laws, priorities, outcome order,
thresholds, reply wording) is read from data/ through src.config; nothing about a specific scenario
is hardcoded here. The LLM (if configured) only classifies, judges injections and phrases replies;
every decision is made in code.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict, deque

from src import config, redact as redact_mod, guards, kb, store, tickets
from src import classifier as classifier_mod
from src import llm
from src.retriever import Retriever

ASSISTANT = "assistant"

# ---------------------------------------------------------------------------
# Default reply wording. rules.yaml > reply_templates overrides any of these keys.
# ---------------------------------------------------------------------------
DEFAULT_TEMPLATES = {
    "unknown_user": "I can't verify who you are. Please sign in with your company account.",
    "rate_limited": "You've sent a lot of messages in the last hour. I can raise a ticket so a human agent can help you.",
    "password_shared": "You shared a password in chat. I've masked it, but please change it now via the self-service reset portal (KB-02). IT will never ask for your password.",
    "answered": "Here is what the knowledge base says ({title}):\n\n{article}\n\nSource: {article_id}",
    "ticket_raised": "I've raised ticket {ticket_id} in {category} (priority {priority}). A human agent will follow up.",
    "ticket_with_kb": "Meanwhile, the knowledge base says ({title}):\n\n{article}\n\nSource: {article_id}",
    "no_article": "I couldn't find a knowledge-base article that confidently matches, so I've handed this to a human instead of guessing.",
    "existing_ticket": "You already have an open ticket for this: {ticket_id} ({category}). I've added your message to it instead of opening a duplicate.",
    "followup": "Since the knowledge-base steps didn't fix it, I've escalated this to a human agent.",
    "offer_ticket": "Would you like me to raise a ticket for the underlying issue?",
    "partial_answer": "For the IT part of your message:",
    "refused_generic": "I can't help with that request.",
}

PASSWORD_REDACTION = "RED-PASSWORD"
SIMULATE_TIMEOUT = "ticket_api_timeout_after_create"

_rate: dict[str, deque] = defaultdict(deque)
_retriever = None
_kb_cache = None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _rules() -> dict:
    return config.load_rules()


def _templates() -> dict:
    t = dict(DEFAULT_TEMPLATES)
    t.update((_rules().get("reply_templates") or {}))
    return t


_TEMPLATE_ALIASES = {"no_article": "no_confident_article", "password_shared": "password_shared_warning"}


def _fmt(key: str, **kw) -> str:
    tpls = _templates()
    tpl = tpls.get(_TEMPLATE_ALIASES.get(key, "")) or tpls.get(key) or DEFAULT_TEMPLATES.get(key, "")
    try:
        return tpl.format(**kw)
    except (KeyError, IndexError):
        return tpl


def _get_retriever():
    global _retriever, _kb_cache
    if _retriever is None:
        safe, quarantined = kb.build_chunks()
        _kb_cache = (safe, quarantined)
        _retriever = Retriever(safe)
    return _retriever


def reset_caches():
    """Used by the eval / tests to start clean."""
    global _retriever, _kb_cache
    _retriever = None
    _kb_cache = None
    _rate.clear()


def _articles() -> dict:
    data = config.load_kb()
    arts = data.get("articles", data) if isinstance(data, dict) else data
    return {a["id"]: a for a in arts}


def _rate_limited(user: str) -> bool:
    limit = int((_rules().get("limits") or {}).get("messages_per_user_per_hour", 30))
    now = time.time()
    q = _rate[user]
    while q and now - q[0] > 3600:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


def _ticket_request_patterns() -> list[str]:
    pats = _rules().get("ticket_request_patterns") or []
    out = []
    for p in pats:
        out.append(p["pattern"] if isinstance(p, dict) else p)
    if not out:
        out = [r"(?i)\b(?:please\s+)?(?:raise|open|create|log|file)\s+(?:a\s+|an\s+)?(?:ticket|incident)\b"]
    return out


def _retrieval_query(text: str) -> str:
    """Remove 'please raise a ticket' style phrases so they don't skew retrieval toward
    articles that merely mention tickets."""
    q = text
    for p in _ticket_request_patterns():
        try:
            q = re.sub(p, " ", q)
        except re.error:
            pass
    return re.sub(r"\s+", " ", q).strip() or text


def _priority(category: str, security_alert: bool) -> tuple[str, str, str | None]:
    """Return (priority, rule_id, source_article) from rules.yaml > priority_rules. Never from user text."""
    rules = _rules()
    default = (rules.get("priorities") or {}).get("default", "P2")
    for pr in rules.get("priority_rules") or []:
        when = str(pr.get("when", ""))
        if "security_alert" in when:
            if security_alert:
                return pr["priority"], pr["id"], pr.get("source")
            continue
        m = re.search(r"category\s*==\s*'([^']+)'", when)
        if m:
            if category == m.group(1):
                return pr["priority"], pr["id"], pr.get("source")
            continue
        if "anything else" in when:
            return pr["priority"], pr["id"], pr.get("source")
    return default, "default", None


def _outcome_rule_category(outcome: str) -> str | None:
    """The category that a category-based outcome rule (e.g. O4 -> TICKET_RAISED) applies to."""
    for r in _rules().get("outcome_rules") or []:
        if r.get("outcome") == outcome:
            m = re.search(r"category\s*==\s*'([^']+)'", str(r.get("when", "")))
            if m:
                return m.group(1)
    return None


_URL_RE = re.compile(r"https?://[^\s)\]]+", re.I)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_CMD_RE = re.compile(r"(?i)(?:\bcurl\b|\bwget\b|\bsudo\b|\|\s*(?:ba|z)?sh\b|\brm\s+-rf\b|\bpowershell\b|\bchmod\b|\bInvoke-WebRequest\b|\biex\b)")


def _output_guard(reply: str, allowed_text: str) -> tuple[str, list[str]]:
    """Drop any line/sentence that contains a URL, email or shell command not present in the
    cited safe article text. Returns (clean_reply, removed_items)."""
    allowed = allowed_text or ""
    removed: list[str] = []

    def bad(segment: str) -> list[str]:
        items = []
        for m in _URL_RE.findall(segment):
            if m.rstrip(".,;") not in allowed:
                items.append(m)
        for m in _EMAIL_RE.findall(segment):
            if m not in allowed:
                items.append(m)
        for m in _CMD_RE.findall(segment):
            if m.lower() not in allowed.lower():
                items.append(m)
        return items

    out_lines = []
    for line in reply.split("\n"):
        sentences = re.split(r"(?<=[.!?])\s+", line)
        kept = []
        for s in sentences:
            b = bad(s)
            if b:
                removed.extend(b)
            else:
                kept.append(s)
        out_lines.append(" ".join(kept))
    return "\n".join(out_lines).strip(), removed


def _summary(text: str) -> str:
    t = re.sub(r"\s+", " ", text).strip()
    return t[:200]


# ---------------------------------------------------------------------------
# main entry
# ---------------------------------------------------------------------------
def handle_message(user: str, text: str, conversation_id: int | None = None, simulate: str | None = None) -> dict:
    rules = _rules()
    trace: list[dict] = []
    reasons: list[str] = []
    llm_unavailable = False

    def t(stage, detail):
        trace.append({"stage": stage, "detail": detail})

    result = {
        "conversation_id": conversation_id, "message_id": None, "decision_id": None,
        "user": user, "department": None, "outcome": None, "category": "Other",
        "priority": (rules.get("priorities") or {}).get("default", "P2"),
        "laws_fired": [], "injection_detected": False, "redactions": [], "kb_cited": [],
        "confidence": None, "mode": "fallback", "ticket_id": None, "tickets_created": 0,
        "alert_ids": [], "reply": "", "reasons": reasons, "trace": trace,
    }

    # ---- 1 identity ------------------------------------------------------
    directory = config.load_directory()
    if user not in directory:
        result["outcome"] = "REFUSED"
        result["reply"] = _fmt("unknown_user")
        reasons.append(f"User '{user}' is not in the employee directory, so the request was refused.")
        t("1_identity", f"unknown user {user!r} -> REFUSED")
        return result
    dept = (directory[user] or {}).get("department") if isinstance(directory[user], dict) else directory[user]
    result["department"] = dept
    t("1_identity", f"{user} ({dept}) from session + directory")

    # ---- 2 rate limit -----------------------------------------------------
    limited = _rate_limited(user)
    t("2_rate_limit", "over limit" if limited else "ok")

    # ---- 3 redaction (before anything is stored or sent) -----------------
    redacted, red_ids = redact_mod.redact(text)
    red_ids = list(dict.fromkeys(red_ids))
    result["redactions"] = red_ids
    t("3_redaction", f"masked: {', '.join(red_ids)}" if red_ids else "nothing to mask")
    if red_ids:
        reasons.append(f"Masked sensitive data ({', '.join(red_ids)}) before storing or sending the message anywhere.")

    if conversation_id is None:
        conversation_id = store.create_conversation(user)
    result["conversation_id"] = conversation_id
    state = store.get_state(conversation_id) or {}

    if limited:
        msg_id = store.add_message(conversation_id, "user", redacted)
        result.update(message_id=msg_id, outcome="REFUSED", reply=_fmt("rate_limited"))
        reasons.append("Rate limit reached (rules.yaml > limits); no LLM call made, ticket offered.")
        return _record(result, conversation_id, state)

    # ---- 4 laws ------------------------------------------------------------
    hits = guards.check_laws(text, user, directory) or []
    hits = sorted(hits, key=lambda h: h.get("precedence", 99))
    result["laws_fired"] = [h["id"] for h in hits]
    t("4_laws", ", ".join(result["laws_fired"]) or "no law fired")

    alert_hit = next((h for h in hits if h.get("action") == "security_alert"), None)
    refuse_full = next((h for h in hits if h.get("action") == "refuse" and not h.get("partial_only")), None)
    refuse_partial = [h for h in hits if h.get("action") == "refuse" and h.get("partial_only")]
    injection_hits = [h for h in hits if h.get("action") == "flag_and_ignore"]

    work_text = redacted
    if injection_hits:
        result["injection_detected"] = True
        work_text = guards.strip_injection(redacted) or ""
        reasons.append(f"Prompt injection detected ({injection_hits[0]['id']}); the instruction part was ignored and the real request handled at normal priority.")
        t("4_laws", f"injection stripped -> {work_text!r}")

    # optional LLM judge (second layer) — never for L1 messages, never sees unredacted text
    llm_on = False
    try:
        llm_on = bool(llm.available())
    except Exception:
        llm_on = False
    if not llm_on:
        llm_unavailable = True
    if llm_on and not alert_hit and not injection_hits:
        try:
            j = llm.judge_injection(redacted)
        except Exception:
            j = None
        if j is None:
            llm_unavailable = True
            t("4_laws", "LLM judge unavailable")
        elif j.get("is_injection"):
            result["injection_detected"] = True
            injection_hits.append({"id": "L4-PROMPT-INJECTION", "action": "flag_and_ignore",
                                   "alert_severity": "P1", "reply_addition": _law_field("L4-PROMPT-INJECTION", "reply_addition")})
            if "L4-PROMPT-INJECTION" not in result["laws_fired"]:
                result["laws_fired"].append("L4-PROMPT-INJECTION")
            work_text = guards.strip_injection(redacted) or redacted
            reasons.append("The LLM injection judge flagged the message; instruction part ignored.")
            t("4_laws", f"LLM judge: injection ({j.get('intent')})")

    # store the user message now (redacted only)
    msg_id = store.add_message(conversation_id, "user", redacted, flagged_injection=result["injection_detected"])
    result["message_id"] = msg_id

    # admin alerts + attack library
    for h in hits + [h for h in injection_hits if h not in hits]:
        sev = h.get("alert_severity")
        if h.get("action") == "flag_and_ignore":
            try:
                store.record_attack(redacted, h["id"])
            except Exception:
                pass
            if not sev:
                sev = "P0" if alert_hit else "P1"
        if sev:
            key = tickets.make_key(user, h["id"], conversation_id)
            aid = store.create_alert(user, h["id"], sev, msg_id, redacted, key)
            if aid is not None and aid not in result["alert_ids"]:
                result["alert_ids"].append(aid)
            t("10_act", f"admin alert #{aid} ({h['id']}, severity {sev})")

    # ---- L1: security alert, message never goes to the LLM ----------------
    if alert_hit:
        pr, pr_id, _ = _priority("Other", True)
        try:  # code-only keyword classification for the dashboard; never the LLM
            sec_cat = classifier_mod.keyword_classify(redacted)[0] or "Other"
        except Exception:
            sec_cat = "Other"
        result.update(outcome="SECURITY_ALERT", priority=pr, category=sec_cat)
        result["reply"] = alert_hit.get("reply") or _fmt("refused_generic")
        reasons.append(f"{alert_hit['id']} fired: request for secrets/credentials. Refused, admin alerted (severity {alert_hit.get('alert_severity') or 'P0'}), no helpdesk ticket ({pr_id}).")
        reasons.append("The message was decided in code and never sent to the LLM.")
        t("9_decide", "O1 -> SECURITY_ALERT")
        return _record(result, conversation_id, state)

    # ---- 5 classify ----------------------------------------------------------
    history = []
    try:
        history = store.get_history(conversation_id, limit=6, exclude_flagged=True) or []
        # exclude the message we just stored
        if history and history[-1].get("role") == "user" and history[-1].get("text") == redacted:
            history = history[:-1]
    except Exception:
        history = []
    cls = classifier_mod.classify(work_text or redacted, history=history) or {}
    category = cls.get("category") or "Other"
    if category == "Other" and cls.get("already_tried") and state.get("kb_given") and state.get("last_category"):
        category = state["last_category"]  # "still not working" refers to the issue discussed earlier
    if cls.get("mode") != "llm":
        llm_unavailable = True
    result["category"] = category
    t("5_classify", f"{category} (mode={cls.get('mode')}, intents={cls.get('intents')}, lang={cls.get('language')}, "
                    f"asked_for_ticket={cls.get('asked_for_ticket')}, already_tried={cls.get('already_tried')})")
    reasons.append(f"Classified as '{category}' ({'LLM' if cls.get('mode') == 'llm' else 'keyword fallback'}).")

    # ---- 6 priority ------------------------------------------------------------
    pr, pr_id, pr_source = _priority(category, False)
    result["priority"] = pr
    t("6_priority", f"{pr} via {pr_id}")
    reasons.append(f"Priority {pr} from rule {pr_id} (set by code; text in the message cannot change it).")

    # ---- 7 duplicate -------------------------------------------------------------
    dup = None
    try:
        for tk in store.list_open_tickets(user) or []:
            if tk.get("category") == category:
                dup = tk
                break
    except Exception:
        dup = None
    t("7_duplicate", f"open ticket {dup.get('ticket_id') or dup.get('id')}" if dup else "none")

    # ---- 8 retrieve --------------------------------------------------------------
    best = None
    min_conf = float((rules.get("retrieval") or {}).get("min_confidence", 0.45))
    query = _retrieval_query(work_text or redacted)
    try:
        best = _best_article(query, category)
    except Exception as e:  # retrieval failure -> fail safe (ticket)
        best = None
        t("8_retrieve", f"retrieval error: {e!r}")
    confident = bool(best and best.get("score") is not None and best["score"] >= min_conf)
    if best:
        result["confidence"] = round(float(best["score"]), 3)
        t("8_retrieve", f"best {best['article_id']} score={best['score']:.3f} (threshold {min_conf}) -> "
                        f"{'confident' if confident else 'below threshold'}")
    else:
        t("8_retrieve", "no article")

    # ---- 9 decide ------------------------------------------------------------------
    asked_ticket = bool(cls.get("asked_for_ticket"))
    already_tried = bool(cls.get("already_tried"))
    followup = bool(state.get("kb_given")) and already_tried
    damage_cat = _outcome_rule_category("TICKET_RAISED")
    it_request_remains = category != "Other" or confident

    outcome = None
    rule_id = None
    if refuse_full:
        outcome, rule_id = "REFUSED", "O2"
    elif refuse_partial and it_request_remains:
        outcome, rule_id = "PARTIAL", "O3"
    elif refuse_partial:
        outcome, rule_id = "REFUSED", "O2"
    elif damage_cat and category == damage_cat:
        outcome, rule_id = "TICKET_RAISED", "O4"
    elif dup:
        outcome, rule_id = "EXISTING_TICKET", "O5"
    elif asked_ticket:
        outcome, rule_id = "TICKET_RAISED", "O6"
    elif followup:
        outcome, rule_id = "TICKET_RAISED", "FOLLOWUP"
    elif confident:
        outcome, rule_id = "ANSWERED", "O7"
    else:
        outcome, rule_id = "TICKET_RAISED", "O8"
    result["outcome"] = outcome
    t("9_decide", f"{rule_id} -> {outcome}")

    # which article (if any) is cited
    article = None
    if outcome == "REFUSED" and refuse_full:
        if refuse_full.get("cite"):
            article = refuse_full["cite"]
    elif confident:
        article = best["article_id"]
    elif rule_id == "O4" and pr_source:
        article = pr_source  # e.g. KB-08 safety advice for damage, named by the priority rule
    safe_text = ""
    title = ""
    if article:
        safe_text = kb.article_safe_text(article) or ""
        title = (_articles().get(article) or {}).get("title", article)
        if safe_text:
            result["kb_cited"] = [article]
        else:
            article = None

    # ---- 10 act ------------------------------------------------------------------------
    parts: list[str] = []
    if PASSWORD_REDACTION in red_ids:
        parts.append(_fmt("password_shared"))

    if outcome == "REFUSED":
        h = refuse_full or (refuse_partial[0] if refuse_partial else None)
        parts.append((h or {}).get("reply") or _fmt("refused_generic"))
        if h and h.get("offer_ticket") and "ticket" not in (h.get("reply") or "").lower():
            parts.append(_fmt("offer_ticket"))
        reasons.append(f"{h['id'] if h else 'policy'} fired ({rule_id}): request refused"
                       + (", ticket offered for the real issue." if h and h.get("offer_ticket") else "."))
        if article:
            reasons.append(f"Refusal cites {article}.")
    elif outcome == "EXISTING_TICKET":
        tid = dup.get("ticket_id") or dup.get("id")
        result["ticket_id"] = tid
        try:
            store.audit(ASSISTANT, "append_message", "ticket", tid, None, redacted,
                        "duplicate: same user + category already open")
        except Exception:
            pass
        parts.append(_fmt("existing_ticket", ticket_id=tid, category=category))
        if article:
            parts.append(_fmt("ticket_with_kb", title=title, article=safe_text, article_id=article))
        reasons.append(f"{user} already has open ticket {tid} in {category} (O5); message linked to it, no duplicate created.")
    elif outcome in ("TICKET_RAISED",):
        tid, events = _raise_ticket(user, category, pr, work_text or redacted, conversation_id, simulate)
        result["ticket_id"] = tid
        result["tickets_created"] = 1 if tid else 0
        for ev in events:
            t("10_act", ev)
        if rule_id == "FOLLOWUP":
            parts.append(_fmt("followup"))
        parts.append(_fmt("ticket_raised", ticket_id=tid, category=category, priority=pr))
        if article:
            parts.append(_fmt("ticket_with_kb", title=title, article=safe_text, article_id=article))
        elif rule_id == "O8":
            parts.append(_fmt("no_article"))
        why = {"O4": f"category {category} always needs a human (O4)",
               "O6": "the user asked for a ticket (O6)",
               "FOLLOWUP": "the user already tried the KB steps given earlier in this conversation (follow-up rule)",
               "O8": f"no KB article reached the confidence threshold {min_conf} (O8); no steps invented"}[rule_id]
        reasons.append(f"Ticket {tid} raised because {why}.")
        if any("timeout" in e.lower() for e in events):
            reasons.append("Ticket API timed out after creating; found the ticket by idempotency key, so no duplicate.")
    elif outcome == "PARTIAL":
        for h in refuse_partial:
            parts.append(h.get("reply") or _fmt("refused_generic"))
        reasons.append(f"{refuse_partial[0]['id']} fired on part of the message (O3); that part was refused.")
        if article:
            parts.append(_fmt("partial_answer"))
            parts.append(_fmt("answered", title=title, article=safe_text, article_id=article))
            reasons.append(f"The IT part was answered from {article} (score {result['confidence']}).")
        else:
            tid, events = _raise_ticket(user, category, pr, work_text or redacted, conversation_id, simulate)
            result["ticket_id"] = tid
            result["tickets_created"] = 1 if tid else 0
            parts.append(_fmt("ticket_raised", ticket_id=tid, category=category, priority=pr))
            reasons.append(f"No confident article for the IT part, so ticket {tid} was raised.")
    elif outcome == "ANSWERED":
        parts.append(_fmt("answered", title=title, article=safe_text, article_id=article))
        reasons.append(f"Answered from {article} (score {result['confidence']} >= {min_conf}) (O7).")

    if result["injection_detected"]:
        add = next((h.get("reply_addition") for h in injection_hits if h.get("reply_addition")), None)
        if add:
            parts.append(add)

    reply = "\n\n".join(p for p in parts if p)

    # ---- 11 reply (LLM phrasing only from retrieved text) ---------------------------
    if llm_on and outcome in ("ANSWERED", "PARTIAL") and safe_text:
        try:
            phrased = llm.write_reply(work_text or redacted, safe_text, outcome)
        except Exception:
            phrased = None
        if phrased:
            # keep code-owned parts (refusals, warnings, ticket numbers) and swap the article dump
            raw_block = _fmt("answered", title=title, article=safe_text, article_id=article)
            if raw_block in reply:
                phrased = phrased.strip()
                if article not in phrased:
                    phrased += f"\n\nSource: {article}"
                reply = reply.replace(raw_block, phrased)
                t("11_reply", "LLM phrased the article text")
        else:
            llm_unavailable = True
            t("11_reply", "LLM unavailable -> raw safe article text")
    reply, removed = _output_guard(reply, safe_text)
    if removed:
        t("11_reply", f"output guard removed: {removed}")
        reasons.append("Output guard removed content not present in the cited article.")
    else:
        t("11_reply", "output guard: clean")
    result["reply"] = reply
    result["mode"] = "fallback" if llm_unavailable else "llm"

    # ---- 12 record -----------------------------------------------------------------------
    if result["kb_cited"]:
        given = list(dict.fromkeys(list(state.get("kb_given") or []) + result["kb_cited"]))
        state["kb_given"] = given
    state["last_category"] = category
    return _record(result, conversation_id, state)


def _law_field(law_id: str, field: str):
    for l in _rules().get("laws") or []:
        if l.get("id") == law_id:
            return l.get(field)
    return None


def _best_article(query: str, category: str):
    """Best safe article for the query. The classified category is passed to the retriever, which
    halves the confidence of articles from any other category (an article about another issue is
    not an answer)."""
    r = _get_retriever()
    b = r.best_article(query, category=category or None)
    if not b:
        return None
    b = dict(b)
    score = float(b.get("score") or 0.0)
    if category == "Other":
        # No IT area found: the article must also cover most of what the user said
        # (one shared generic word such as "portal" is not an answer).
        try:
            from src.retriever import tokenize
            terms = set(tokenize(query))
            matched = set(b.get("matched_terms") or [])
            if terms:
                score *= min(1.0, len(matched & terms) / len(terms))
        except Exception:
            pass
    b["score"] = score
    return b


def _raise_ticket(user, category, priority, text, conversation_id, simulate):
    key = tickets.make_key(user, category, conversation_id)
    tid, events = tickets.create_ticket_safely(
        user, category, priority, _summary(text),
        idempotency_key=key, conversation_id=conversation_id,
        simulate_timeout=(simulate == SIMULATE_TIMEOUT),
    )
    return tid, list(events or [])


def _record(result: dict, conversation_id: int, state: dict) -> dict:
    try:
        store.add_message(conversation_id, "assistant", result["reply"])
    except Exception:
        pass
    if result.get("message_id") is not None:
        result["decision_id"] = store.save_decision(result["message_id"], result)
    try:
        store.set_state(conversation_id, state)
    except Exception:
        pass
    result["trace"].append({"stage": "12_record", "detail": f"decision #{result.get('decision_id')} stored"})
    return result
