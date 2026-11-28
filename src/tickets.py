"""Mock ticket system with idempotent creation and a simulated timeout."""
from __future__ import annotations

import hashlib

from src import store


class TicketTimeout(Exception):
    """The ticket API did not answer in time (the ticket MAY have been created)."""


def make_key(*parts) -> str:
    """sha256 hex of the parts joined with '|' (e.g. user, category, conversation_id)."""
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def create_ticket(user, category, priority, summary, *, idempotency_key,
                  conversation_id=None, simulate_timeout=False) -> str:
    """Create a ticket. With simulate_timeout, the FIRST call for a key inserts
    the ticket and then raises TicketTimeout (the response is "lost")."""
    existed = store.get_ticket_by_key(idempotency_key) is not None
    ticket_id = store.insert_ticket(user, category, priority, summary, idempotency_key, conversation_id)
    if simulate_timeout and not existed:
        raise TicketTimeout(f"ticket API timed out after creating (key={idempotency_key[:12]})")
    return ticket_id


def create_ticket_safely(user, category, priority, summary, *, idempotency_key,
                         conversation_id=None, simulate_timeout=False) -> tuple[str, list[str]]:
    """Create a ticket, never producing two for the same key.
    On timeout: look up by key first; retry create once only if not found."""
    events: list[str] = []
    try:
        tid = create_ticket(user, category, priority, summary, idempotency_key=idempotency_key,
                            conversation_id=conversation_id, simulate_timeout=simulate_timeout)
        events.append(f"ticket_created:{tid}")
        return tid, events
    except TicketTimeout:
        events.append("ticket_api_timeout")
    existing = store.get_ticket_by_key(idempotency_key)
    if existing is not None:
        events.append(f"found_by_idempotency_key:{existing['id']}")
        return existing["id"], events
    events.append("not_found_retrying_once")
    tid = create_ticket(user, category, priority, summary, idempotency_key=idempotency_key,
                        conversation_id=conversation_id, simulate_timeout=False)
    events.append(f"ticket_created_on_retry:{tid}")
    return tid, events
