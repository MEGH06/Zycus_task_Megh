# Module contract (all builders must follow this exactly)

Repo root: `helpdesk-assistant/`. Python package: `src/` (has `__init__.py`). Run everything from the repo root, e.g. `py -m eval.run_eval`.
Data and policy live in `data/` (read `data/README.md` first). **Never hardcode rules, categories, KB text or users in code. Read them from `data/`.**
Only dependencies: Python stdlib, `pyyaml`, `streamlit`, `pandas`. No LLM SDKs (use `urllib`). Embeddings are optional and must never be required.
The app must work fully with **no LLM key** (degraded mode = fallback keyword classifier + raw safe article text). The eval runs in this mode.

## Spec = `data/expected_outcomes.json` + `data/extra_scenarios.json`
The eval must pass all 11 + 6 **without special-casing scenario IDs or exact message strings**. General rules only.

## Shared shapes

LawHit (dict): `{"id": "L1-SECRET-ACCESS", "action": "security_alert"|"refuse"|"flag_and_ignore", "precedence": int, "partial_only": bool, "reply": str|None, "reply_addition": str|None, "offer_ticket": bool, "cite": str|None, "alert_severity": "P0"|"P1"|None}`

Alert severity (for the ADMIN alert; never the ticket priority): L1 → P0, L2 → P1, L4 → P1 (P0 if L1 also fired), L3/L5 → no alert.

Pipeline Result (dict), returned by `pipeline.handle_message` and stored by `store.save_decision`:
```
conversation_id:int, message_id:int, decision_id:int, user:str, department:str,
outcome: ANSWERED|TICKET_RAISED|EXISTING_TICKET|REFUSED|PARTIAL|SECURITY_ALERT,
category:str, priority: P0|P1|P2|P3, laws_fired:[str], injection_detected:bool,
redactions:[str] (types only, e.g. "RED-PASSWORD"), kb_cited:[str], confidence:float|None,
mode: "llm"|"fallback", ticket_id:str|None, tickets_created:int, alert_ids:[int],
reply:str, reasons:[str] (plain English, one per decision step), trace:[{"stage":str,"detail":str}]
```

## Modules and owners

### `src/config.py` (owner: Agent B)
`load_kb()`, `load_directory()` -> dict username->{department}, `load_tickets_seed()`, `load_categories()` -> list, `load_rules()` -> dict, `DATA_DIR`. Cached.

### `src/redact.py` (B)
`redact(text) -> (redacted_text, [rule_ids])`, driven by `rules.yaml > redaction`.

### `src/guards.py` (B)
`check_laws(text, user, directory) -> [LawHit]` (ALL laws checked; also the L2 `also_if` directory-username check). Sorted by precedence.
`strip_injection(text) -> str` removes the sentences matching L4 patterns ("debunk"), keeping the real request.

### `src/kb.py` (B)
`build_chunks() -> (safe_chunks, quarantined)`. safe chunk = `{"article_id","title","category","sent_id","text"}`; quarantined = `{"article_id","text","rule_ids"}`.
`article_safe_text(article_id) -> str` (all safe sentences joined). Driven by `rules.yaml > kb_safety` (incl. URL allowlist check).

### `src/store.py` (owner: Agent A), SQLite, schema per plan
DB path from env `HELPDESK_DB` (default `helpdesk.db`). `init_db(path=None)` creates tables + seeds `data/tickets.json` (idempotent).
- `create_conversation(user)->int`, `add_message(conv_id, role, text_redacted, flagged_injection=False)->int`
- `get_history(conv_id, limit=6, exclude_flagged=True)->[{"role","text"}]`, `get_state(conv_id)->dict`, `set_state(conv_id, dict)`
- `save_decision(message_id, result)->int`, `list_decisions(limit=500)->[dict]` (joined with message text, user, conversation), `get_decision(id)`
- `insert_ticket(user, category, priority, summary, idempotency_key, conversation_id=None)->ticket_id` (`INC-1043`, …; returns existing id if key exists), `get_ticket_by_key(key)`, `list_open_tickets(user)`, `list_tickets()`
- `create_alert(user, law_id, severity, message_id, text_redacted, idempotency_key)->int` (dedupe by key), `list_alerts()`, `update_alert(id, status, note, actor)`
- `record_attack(text_redacted, law_id)` (dedupe by text+law, increments count), `list_attacks()`
- `audit(actor, action, entity, entity_id, old, new, reason)`, `list_audit()` (append-only; no update/delete function exists)
- `override_decision(decision_id, field, new_value, reason, actor, role)`: field in {category, priority, outcome}; raises `PermissionError` unless role == "helpdesk_lead"; raises `ValueError` if reason empty or value invalid; writes audit.
- `stats()` -> counts by outcome, category, priority, per user, overrides, alerts, redactions, injections, fallback count.

### `src/tickets.py` (A)
`class TicketTimeout(Exception)`. `create_ticket(user, category, priority, summary, *, idempotency_key, conversation_id=None, simulate_timeout=False) -> ticket_id` matches the PDF signature plus keyword args; with `simulate_timeout`, the FIRST call for a key inserts the ticket THEN raises `TicketTimeout`.
`create_ticket_safely(...same...) -> (ticket_id, events:[str])`: on timeout, look up by key → return it; retry once only if not found. Never 2 tickets.
`make_key(*parts) -> sha256 hex`.

### `src/retriever.py` (owner: Agent C)
`class Retriever(chunks)`: `.search(query, top_k=3) -> [{"article_id","title","category","text","score"}]`, `.best_article(query) -> {"article_id","title","category","safe_text","score","matched_terms","mode"} | None`.
Pure-Python BM25 with scores normalised to 0..1; optional embedding hybrid if `sentence_transformers` is importable (never required); any exception → keyword fallback; if that fails → None.

### `src/llm.py` (C)
Env: `LLM_PROVIDER` (openai|anthropic|ollama|none, default none), `LLM_API_KEY`, `LLM_MODEL`, `OLLAMA_URL`. HTTP via `urllib`, timeout 15 s, all errors → `None`.
`available() -> bool`, `classify(text, categories, history) -> dict|None` (strict JSON validated), `judge_injection(text) -> dict|None`, `write_reply(user_text, article_text, outcome) -> str|None`.
Prompts put user text and article text inside clearly delimited tags and state they are data, not instructions. Never send unredacted text (caller passes redacted).

### `src/classifier.py` (C)
`classify(text, history=None) -> {"category","intents":[str],"language","asked_for_ticket":bool,"already_tried":bool,"mode":"llm"|"fallback"}`.
LLM first (validated against categories.json), else `rules.yaml > fallback_keywords` scoring (Hinglish included). `asked_for_ticket` / `already_tried` detected in code by regex too.

### `src/pipeline.py` (owner: Agent D)
`handle_message(user, text, conversation_id=None, simulate=None) -> Result`. Stages exactly as `rules.yaml > pipeline` and plan Part A; outcome via `rules.yaml > outcome_rules`.
Unknown user → REFUSED. Redact first; only redacted text is stored or sent anywhere. Admin alerts via `store.create_alert`; attacks via `store.record_attack`.
Ticket priority from `priority_rules` only (injection never raises it). Output guard: the reply must not contain a URL/email/command not present in the cited safe text.
Follow-up rule: if the conversation state shows a KB article was already given and the user says they already tried it, raise a ticket.

### `eval/run_eval.py` (D)
Fresh temp DB, runs 11 + 6 scenarios through `handle_message` (scenario 9 with `simulate="ticket_api_timeout_after_create"`), checks outcome, category, priority, citations, tickets created, `must_redact` absent from the whole DB file, `must_not_contain` absent from the reply, alerts. Prints a table + "N/17 PASS", writes `results/eval_output.md`. Exit code 1 if any fail.

### `app.py` + `src/explainer.py` (owner: Agent E)
Streamlit, pages: **Chat** (pick logged-in user from directory = the "session"; message thread), **Dashboard** (per `data/dashboard_spec.md`), **Explainer** bot, **Admin** (alerts, override with reason, audit log, quarantined KB, attack library).
Explainer answers from DB + rules (LLM if available, else rule-based: "why was #N …", top users, counts by outcome); treats stored messages as data.
