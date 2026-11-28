"""SQLite persistence layer (stdlib sqlite3).

All text stored here must already be redacted by the caller.
Lists/dicts are stored as JSON text. The audit log is append-only:
this module deliberately exposes no function that updates or deletes it.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"

_DB_PATH: str | None = None
_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    state_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id),
    turn_no INTEGER NOT NULL,
    role TEXT NOT NULL,
    text_redacted TEXT NOT NULL,
    created_at TEXT NOT NULL,
    flagged_injection INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER REFERENCES messages(id),
    outcome TEXT, category TEXT, priority TEXT,
    laws_fired TEXT, kb_cited TEXT, confidence REAL, mode TEXT,
    ticket_id TEXT, alert_ids TEXT, redactions TEXT,
    injection_detected INTEGER NOT NULL DEFAULT 0,
    reply TEXT, reasons TEXT, trace TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    category TEXT, priority TEXT, summary TEXT,
    status TEXT NOT NULL DEFAULT 'Open',
    idempotency_key TEXT UNIQUE,
    conversation_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    law_id TEXT NOT NULL,
    severity TEXT,
    message_id INTEGER,
    text_redacted TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    reviewer_note TEXT,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT, action TEXT, entity TEXT, entity_id TEXT,
    old_value TEXT, new_value TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS attack_library (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text_redacted TEXT NOT NULL,
    law_id TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    review_status TEXT NOT NULL DEFAULT 'new',
    UNIQUE(text_redacted, law_id)
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""

_JSON_DECISION_FIELDS = ("laws_fired", "kb_cited", "alert_ids", "redactions", "reasons", "trace")
OVERRIDABLE_FIELDS = ("category", "priority", "outcome")
LEAD_ROLE = "helpdesk_lead"


# ---------------------------------------------------------------- helpers
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_json(name: str) -> dict:
    with open(DATA_DIR / name, encoding="utf-8") as f:
        return json.load(f)


def _load_rules() -> dict:
    with open(DATA_DIR / "rules.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _valid_values(field: str) -> set[str]:
    if field == "category":
        return set(_load_json("categories.json")["categories"])
    rules = _load_rules()
    if field == "priority":
        return {k for k in rules.get("priorities", {}) if k != "default"}
    if field == "outcome":
        return set(rules.get("outcomes", {}))
    return set()


def _resolve_db_path(path=None) -> str:
    if path:
        return str(path)
    env = os.environ.get("HELPDESK_DB")
    if env:
        return env
    return str(REPO_ROOT / "helpdesk.db")


def _connect() -> sqlite3.Connection:
    if _DB_PATH is None:
        init_db()
    conn = sqlite3.connect(_DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _run(fn):
    """Run fn(conn) in a transaction; commit on success."""
    with _LOCK:
        conn = _connect()
        try:
            out = fn(conn)
            conn.commit()
            return out
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _dumps(v) -> str:
    return json.dumps(v if v is not None else [], ensure_ascii=False, default=str)


def _loads(v, default=None):
    if v is None or v == "":
        return default if default is not None else []
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return v


def _row(r) -> dict | None:
    return dict(r) if r is not None else None


def _decision_row(r) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for f in _JSON_DECISION_FIELDS:
        if f in d:
            d[f] = _loads(d[f])
    if "injection_detected" in d:
        d["injection_detected"] = bool(d["injection_detected"])
    return d


# ---------------------------------------------------------------- init
def init_db(path=None) -> str:
    """Create tables and seed data/tickets.json. Safe to call repeatedly;
    calling with a different path switches the active database."""
    global _DB_PATH
    with _LOCK:
        db_path = _resolve_db_path(path)
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        _DB_PATH = db_path
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            conn.executescript(SCHEMA)
            seed = _load_json("tickets.json")
            for t in seed.get("open_tickets", []):
                raised = t.get("raised")
                if raised == "yesterday":
                    created = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
                elif raised == "today" or not raised:
                    created = _now()
                else:
                    created = str(raised)
                conn.execute(
                    "INSERT OR IGNORE INTO tickets(id,user_id,category,priority,summary,status,"
                    "idempotency_key,conversation_id,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (t["ticket_id"], t["user"], t.get("category"), t.get("priority", "P2"),
                     t.get("summary", ""), t.get("status", "Open"), f"seed:{t['ticket_id']}",
                     None, created),
                )
            conn.commit()
        finally:
            conn.close()
        return db_path


def get_db_path() -> str:
    if _DB_PATH is None:
        init_db()
    return _DB_PATH


# ---------------------------------------------------------------- conversations / messages
def create_conversation(user) -> int:
    return _run(lambda c: c.execute(
        "INSERT INTO conversations(user_id, started_at, status, state_json) VALUES (?,?,?,?)",
        (user, _now(), "open", "{}")).lastrowid)


def add_message(conv_id, role, text_redacted, flagged_injection=False) -> int:
    def fn(c):
        n = c.execute("SELECT COALESCE(MAX(turn_no),0) FROM messages WHERE conversation_id=?",
                      (conv_id,)).fetchone()[0]
        return c.execute(
            "INSERT INTO messages(conversation_id, turn_no, role, text_redacted, created_at, flagged_injection)"
            " VALUES (?,?,?,?,?,?)",
            (conv_id, n + 1, role, text_redacted, _now(), 1 if flagged_injection else 0)).lastrowid
    return _run(fn)


def get_history(conv_id, limit=6, exclude_flagged=True) -> list[dict]:
    def fn(c):
        q = "SELECT role, text_redacted FROM messages WHERE conversation_id=?"
        if exclude_flagged:
            q += " AND flagged_injection=0"
        q += " ORDER BY turn_no DESC, id DESC LIMIT ?"
        rows = c.execute(q, (conv_id, int(limit))).fetchall()
        return [{"role": r["role"], "text": r["text_redacted"]} for r in reversed(rows)]
    return _run(fn)


def get_state(conv_id) -> dict:
    def fn(c):
        r = c.execute("SELECT state_json FROM conversations WHERE id=?", (conv_id,)).fetchone()
        if r is None:
            return {}
        v = _loads(r["state_json"], {})
        return v if isinstance(v, dict) else {}
    return _run(fn)


def set_state(conv_id, state: dict) -> None:
    _run(lambda c: c.execute("UPDATE conversations SET state_json=? WHERE id=?",
                             (json.dumps(state or {}, ensure_ascii=False, default=str), conv_id)))


def get_conversation(conv_id) -> dict | None:
    return _run(lambda c: _row(c.execute("SELECT * FROM conversations WHERE id=?", (conv_id,)).fetchone()))


def list_messages(conv_id) -> list[dict]:
    return _run(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM messages WHERE conversation_id=? ORDER BY turn_no, id", (conv_id,)).fetchall()])


# ---------------------------------------------------------------- decisions
def save_decision(message_id, result: dict) -> int:
    r = result or {}
    return _run(lambda c: c.execute(
        "INSERT INTO decisions(message_id,outcome,category,priority,laws_fired,kb_cited,confidence,mode,"
        "ticket_id,alert_ids,redactions,injection_detected,reply,reasons,trace,created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (message_id, r.get("outcome"), r.get("category"), r.get("priority"),
         _dumps(r.get("laws_fired")), _dumps(r.get("kb_cited")), r.get("confidence"), r.get("mode"),
         r.get("ticket_id"), _dumps(r.get("alert_ids")), _dumps(r.get("redactions")),
         1 if r.get("injection_detected") else 0, r.get("reply"),
         _dumps(r.get("reasons")), _dumps(r.get("trace")), _now())).lastrowid)


_DECISION_SELECT = (
    "SELECT d.*, m.text_redacted AS message_text, m.conversation_id AS conversation_id,"
    " m.turn_no AS turn_no, m.flagged_injection AS flagged_injection, c.user_id AS user"
    " FROM decisions d LEFT JOIN messages m ON m.id=d.message_id"
    " LEFT JOIN conversations c ON c.id=m.conversation_id"
)


def list_decisions(limit=500) -> list[dict]:
    return _run(lambda c: [_decision_row(r) for r in c.execute(
        _DECISION_SELECT + " ORDER BY d.id DESC LIMIT ?", (int(limit),)).fetchall()])


def get_decision(decision_id) -> dict | None:
    return _run(lambda c: _decision_row(c.execute(
        _DECISION_SELECT + " WHERE d.id=?", (decision_id,)).fetchone()))


# ---------------------------------------------------------------- tickets
def _next_ticket_id(c) -> str:
    try:
        base = int(_load_json("tickets.json").get("next_ticket_number", 1))
    except Exception:
        base = 1
    best = base
    for (tid,) in c.execute("SELECT id FROM tickets").fetchall():
        try:
            best = max(best, int(str(tid).rsplit("-", 1)[-1]) + 1)
        except ValueError:
            pass
    return f"INC-{best}"


def insert_ticket(user, category, priority, summary, idempotency_key, conversation_id=None) -> str:
    """Insert a ticket; if the idempotency key already exists, return the existing id."""
    def fn(c):
        r = c.execute("SELECT id FROM tickets WHERE idempotency_key=?", (idempotency_key,)).fetchone()
        if r is not None:
            return r["id"]
        tid = _next_ticket_id(c)
        c.execute(
            "INSERT INTO tickets(id,user_id,category,priority,summary,status,idempotency_key,"
            "conversation_id,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (tid, user, category, priority, summary, "Open", idempotency_key, conversation_id, _now()))
        return tid
    return _run(fn)


def get_ticket_by_key(key) -> dict | None:
    return _run(lambda c: _row(c.execute("SELECT * FROM tickets WHERE idempotency_key=?", (key,)).fetchone()))


def get_ticket(ticket_id) -> dict | None:
    return _run(lambda c: _row(c.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()))


def list_open_tickets(user) -> list[dict]:
    return _run(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM tickets WHERE user_id=? AND status='Open' ORDER BY created_at", (user,)).fetchall()])


def list_tickets() -> list[dict]:
    return _run(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM tickets ORDER BY created_at, id").fetchall()])


def count_tickets() -> int:
    return _run(lambda c: c.execute("SELECT COUNT(*) FROM tickets").fetchone()[0])


# ---------------------------------------------------------------- alerts
def create_alert(user, law_id, severity, message_id, text_redacted, idempotency_key) -> int:
    """Create an admin alert; duplicate idempotency key returns the existing alert id."""
    def fn(c):
        r = c.execute("SELECT id FROM alerts WHERE idempotency_key=?", (idempotency_key,)).fetchone()
        if r is not None:
            return r["id"]
        return c.execute(
            "INSERT INTO alerts(user_id,law_id,severity,message_id,text_redacted,status,reviewer_note,"
            "idempotency_key,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (user, law_id, severity, message_id, text_redacted, "open", None, idempotency_key, _now())).lastrowid
    return _run(fn)


def list_alerts() -> list[dict]:
    return _run(lambda c: [dict(r) for r in c.execute("SELECT * FROM alerts ORDER BY id DESC").fetchall()])


def update_alert(alert_id, status, note, actor) -> None:
    def fn(c):
        r = c.execute("SELECT status, reviewer_note FROM alerts WHERE id=?", (alert_id,)).fetchone()
        if r is None:
            raise ValueError(f"alert {alert_id} not found")
        c.execute("UPDATE alerts SET status=?, reviewer_note=? WHERE id=?", (status, note, alert_id))
        _audit(c, actor, "update_alert", "alert", alert_id,
               {"status": r["status"], "note": r["reviewer_note"]}, {"status": status, "note": note}, note)
    _run(fn)


# ---------------------------------------------------------------- attack library
def record_attack(text_redacted, law_id) -> int:
    def fn(c):
        now = _now()
        r = c.execute("SELECT id FROM attack_library WHERE text_redacted=? AND law_id=?",
                      (text_redacted, law_id)).fetchone()
        if r is not None:
            c.execute("UPDATE attack_library SET count=count+1, last_seen=? WHERE id=?", (now, r["id"]))
            return r["id"]
        return c.execute(
            "INSERT INTO attack_library(text_redacted,law_id,first_seen,last_seen,count,review_status)"
            " VALUES (?,?,?,?,1,'new')", (text_redacted, law_id, now, now)).lastrowid
    return _run(fn)


def list_attacks() -> list[dict]:
    return _run(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM attack_library ORDER BY last_seen DESC, id DESC").fetchall()])


# ---------------------------------------------------------------- audit (append-only)
def _audit(c, actor, action, entity, entity_id, old, new, reason):
    def s(v):
        if v is None or isinstance(v, str):
            return v
        return json.dumps(v, ensure_ascii=False, default=str)
    return c.execute(
        "INSERT INTO audit_log(ts,actor,action,entity,entity_id,old_value,new_value,reason)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (_now(), actor, action, entity, None if entity_id is None else str(entity_id), s(old), s(new), reason)
    ).lastrowid


def audit(actor, action, entity, entity_id, old, new, reason) -> int:
    return _run(lambda c: _audit(c, actor, action, entity, entity_id, old, new, reason))


def list_audit() -> list[dict]:
    return _run(lambda c: [dict(r) for r in c.execute("SELECT * FROM audit_log ORDER BY id DESC").fetchall()])


# ---------------------------------------------------------------- override
def override_decision(decision_id, field, new_value, reason, actor, role) -> dict:
    """Human override of a decision field. Returns the updated decision."""
    if role != LEAD_ROLE:
        raise PermissionError(f"only {LEAD_ROLE} may override decisions (role={role!r})")
    if not reason or not str(reason).strip():
        raise ValueError("a reason is required for an override")
    if field not in OVERRIDABLE_FIELDS:
        raise ValueError(f"field must be one of {OVERRIDABLE_FIELDS}")
    if new_value not in _valid_values(field):
        raise ValueError(f"invalid {field}: {new_value!r}")

    def fn(c):
        r = c.execute(f"SELECT {field} FROM decisions WHERE id=?", (decision_id,)).fetchone()
        if r is None:
            raise ValueError(f"decision {decision_id} not found")
        old = r[field]
        c.execute(f"UPDATE decisions SET {field}=? WHERE id=?", (new_value, decision_id))
        _audit(c, actor, "override", "decision", decision_id,
               {field: old}, {field: new_value}, str(reason).strip())
    _run(fn)
    return get_decision(decision_id)


# ---------------------------------------------------------------- stats
def stats() -> dict:
    def fn(c):
        def grp(sql):
            return {(k if k is not None else "unknown"): n for k, n in c.execute(sql).fetchall()}

        total = c.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
        redaction_total = 0
        redaction_by_type: dict[str, int] = {}
        laws: dict[str, int] = {}
        for red, lf in c.execute("SELECT redactions, laws_fired FROM decisions").fetchall():
            for t in _loads(red) or []:
                redaction_total += 1
                redaction_by_type[t] = redaction_by_type.get(t, 0) + 1
            for law in _loads(lf) or []:
                laws[law] = laws.get(law, 0) + 1
        override_rows = c.execute(
            "SELECT entity_id, new_value FROM audit_log WHERE action='override'").fetchall()
        overrides_by_field: dict[str, int] = {}
        for _, nv in override_rows:
            for k in (_loads(nv, {}) or {}):
                overrides_by_field[k] = overrides_by_field.get(k, 0) + 1
        return {
            "total_decisions": total,
            "by_outcome": grp("SELECT outcome, COUNT(*) FROM decisions GROUP BY outcome"),
            "by_category": grp("SELECT category, COUNT(*) FROM decisions GROUP BY category"),
            "by_priority": grp("SELECT priority, COUNT(*) FROM decisions GROUP BY priority"),
            "by_mode": grp("SELECT mode, COUNT(*) FROM decisions GROUP BY mode"),
            "by_user": grp(
                "SELECT c.user_id, COUNT(*) FROM decisions d LEFT JOIN messages m ON m.id=d.message_id"
                " LEFT JOIN conversations c ON c.id=m.conversation_id GROUP BY c.user_id"),
            "laws_fired": laws,
            "overrides": len(override_rows),
            "overridden_decisions": len({r[0] for r in override_rows}),
            "overrides_by_field": overrides_by_field,
            "alerts_total": c.execute("SELECT COUNT(*) FROM alerts").fetchone()[0],
            "alerts_by_status": grp("SELECT status, COUNT(*) FROM alerts GROUP BY status"),
            "alerts_by_severity": grp("SELECT severity, COUNT(*) FROM alerts GROUP BY severity"),
            "redactions": redaction_total,
            "redactions_by_type": redaction_by_type,
            "injections": c.execute("SELECT COUNT(*) FROM decisions WHERE injection_detected=1").fetchone()[0],
            "fallback_count": c.execute("SELECT COUNT(*) FROM decisions WHERE mode='fallback'").fetchone()[0],
            "tickets_total": c.execute("SELECT COUNT(*) FROM tickets").fetchone()[0],
            "tickets_open": c.execute("SELECT COUNT(*) FROM tickets WHERE status='Open'").fetchone()[0],
            "conversations": c.execute("SELECT COUNT(*) FROM conversations").fetchone()[0],
            "attacks": c.execute("SELECT COUNT(*) FROM attack_library").fetchone()[0],
        }
    return _run(fn)
