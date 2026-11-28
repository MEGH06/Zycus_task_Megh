"""IT Helpdesk AI Assistant - Streamlit UI.

Run:  .venv\\Scripts\\python -m streamlit run app.py
Pages: Chat, Dashboard, Admin, Explainer. Identity comes from the sidebar "Logged in as" select
(the session), never from the message text.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta

import pandas as pd
import streamlit as st

from src import config, explainer, pipeline, store

try:
    from src import kb
except Exception:  # pragma: no cover
    kb = None
try:
    from src import llm
except Exception:  # pragma: no cover
    llm = None

st.set_page_config(page_title="IT Helpdesk Assistant", page_icon=":material/support_agent:", layout="wide")

OUTCOME_STYLE = {  # (label, colour)
    "ANSWERED": ("Resolved", "green"),
    "EXISTING_TICKET": ("Existing ticket", "green"),
    "TICKET_RAISED": ("Ticket raised", "blue"),
    "REFUSED": ("Refused", "red"),
    "PARTIAL": ("Partial", "orange"),
    "SECURITY_ALERT": ("Security alert", "red"),
}
PRIORITY_COLOUR = {"P0": "#8B0000", "P1": "#D64545", "P2": "#D99A00", "P3": "#7B8794"}


@st.cache_resource
def _init():
    store.init_db()
    return True


_init()


# ------------------------------------------------------------------ helpers
def as_list(v):
    if v is None:
        return []
    if isinstance(v, str):
        try:
            p = json.loads(v)
            return p if isinstance(p, list) else [p]
        except Exception:
            return [v] if v else []
    return list(v)


def did(d):
    return d.get("decision_id", d.get("id"))


def msg_text(d):
    for k in ("text_redacted", "message_text", "text", "message"):
        if d.get(k):
            return str(d[k])
    return ""


def badge(outcome):
    label, colour = OUTCOME_STYLE.get(outcome, (outcome or "?", "gray"))
    return f":{colour}-badge[{label}]"


def prio_badge(p):
    colour = {"P0": "red", "P1": "red", "P2": "orange", "P3": "gray"}.get(p, "gray")
    return f":{colour}-badge[{p}]" if p else ""


def caption_for(r):
    parts = [badge(r.get("outcome")), f"`{r.get('category')}`", prio_badge(r.get("priority"))]
    kbc = as_list(r.get("kb_cited"))
    if kbc:
        parts.append("cites " + ", ".join(kbc))
    if r.get("ticket_id"):
        parts.append(f"ticket **{r['ticket_id']}**")
    if as_list(r.get("laws_fired")):
        parts.append("laws " + ", ".join(as_list(r.get("laws_fired"))))
    parts.append(f"mode: {r.get('mode')}")
    return "  ·  ".join(p for p in parts if p)


def safe(fn, default=None, *a, **k):
    try:
        out = fn(*a, **k)
        return default if out is None else out
    except Exception as e:  # keep the UI up even if a backend piece misbehaves
        st.caption(f":orange[{getattr(fn, '__name__', 'call')} failed: {e}]")
        return default


def df(rows, cols=None):
    d = pd.DataFrame(rows or [])
    if cols and not d.empty:
        d = d[[c for c in cols if c in d.columns] + [c for c in d.columns if c not in cols]]
    for c in d.columns:  # lists/dicts -> readable strings
        if d[c].map(lambda x: isinstance(x, (list, dict))).any():
            d[c] = d[c].map(lambda x: ", ".join(map(str, x)) if isinstance(x, list) else json.dumps(x) if isinstance(x, dict) else x)
    return d


def users():
    try:
        return sorted(config.load_directory().keys())
    except Exception:
        return []


# ------------------------------------------------------------------ pages
def page_chat():
    st.title("IT Helpdesk Assistant")
    user = st.session_state.get("user")
    dept = config.load_directory().get(user, {}).get("department", "?")
    st.caption(f"Logged in as **{user}** ({dept}). Identity comes from this session, not from what you type.")

    key = f"thread_{user}"
    st.session_state.setdefault(key, [])
    st.session_state.setdefault(f"conv_{user}", None)

    for m in st.session_state[key]:
        with st.chat_message(m["role"]):
            st.markdown(m["text"])
            if m.get("caption"):
                st.caption(m["caption"])

    text = st.chat_input("Describe your IT issue...")
    if text:
        with st.chat_message("user"):
            st.markdown(text)
        simulate = "ticket_api_timeout_after_create" if st.session_state.get("sim_timeout") else None
        with st.spinner("Thinking..."):
            try:
                r = pipeline.handle_message(user, text, st.session_state[f"conv_{user}"], simulate=simulate)
            except Exception as e:
                r = {"reply": f"Sorry, something went wrong ({e}). Please try again or contact IT.", "outcome": None}
        st.session_state[f"conv_{user}"] = r.get("conversation_id") or st.session_state[f"conv_{user}"]
        # store the user's message as shown; the DB holds only the redacted version
        st.session_state[key].append({"role": "user", "text": text})
        st.session_state[key].append({"role": "assistant", "text": r.get("reply", ""),
                                      "caption": caption_for(r) if r.get("outcome") else ""})
        st.rerun()


def page_dashboard():
    st.title("Dashboard")
    decisions = safe(store.list_decisions, [], limit=500)
    tickets = safe(store.list_tickets, [])
    audit = safe(store.list_audit, [])
    alerts = safe(store.list_alerts, [])
    outc = Counter(d.get("outcome") for d in decisions)
    n_conv = len({d.get("conversation_id") for d in decisions})
    resolved = outc["ANSWERED"] + outc["EXISTING_TICKET"]
    overrides = [a for a in audit if "override" in str(a.get("action", "")).lower()]
    safety_events = sum(1 for d in decisions if d.get("injection_detected") or as_list(d.get("laws_fired")))

    c = st.columns(6)
    c[0].metric("Conversations", n_conv)
    c[1].metric("Resolved by assistant", resolved,
                f"{100 * resolved / len(decisions):.0f}% deflection" if decisions else None, delta_color="off")
    c[2].metric("Tickets raised", outc["TICKET_RAISED"])
    c[3].metric("Refused / security alerts", outc["REFUSED"] + outc["SECURITY_ALERT"], f"{outc['SECURITY_ALERT']} alerts", delta_color="off")
    c[4].metric("Overrides", len(overrides))
    c[5].metric("Safety events", safety_events)

    t1, t2, t3, t4, t5, t6 = st.tabs(["Latest tickets", "Updated / overridden", "Reply log", "Refusals",
                                      "Repeat issues", "Safety"])
    with t1:
        tk = sorted(tickets, key=lambda t: str(t.get("created_at", t.get("created", ""))), reverse=True)
        st.dataframe(df(tk, ["id", "user_id", "category", "priority", "status", "created_at", "conversation_id", "summary"]),
                     hide_index=True, width="stretch")
    with t2:
        if overrides:
            st.dataframe(df(overrides, ["ts", "actor", "entity", "entity_id", "old_value", "new_value", "reason"]),
                         hide_index=True, width="stretch")
        else:
            st.info("No human overrides yet. Use the Admin page to override a decision (with a reason).")
    with t3:
        rows = [{"decision": did(d), "conv": d.get("conversation_id"), "user": d.get("user"), "outcome": d.get("outcome"),
                 "category": d.get("category"), "priority": d.get("priority"), "cited": ", ".join(as_list(d.get("kb_cited"))),
                 "confidence": d.get("confidence"), "mode": d.get("mode"), "reply": d.get("reply")} for d in decisions]
        st.dataframe(df(rows), hide_index=True, width="stretch")
    with t4:
        rows = [{"decision": did(d), "user": d.get("user"), "outcome": d.get("outcome"),
                 "laws": ", ".join(as_list(d.get("laws_fired"))),
                 "reason": " ".join(as_list(d.get("reasons"))[-2:]), "message (redacted)": msg_text(d)}
                for d in decisions if d.get("outcome") in ("REFUSED", "PARTIAL", "SECURITY_ALERT")]
        st.dataframe(df(rows), hide_index=True, width="stretch") if rows else st.info("No refusals yet.")
    with t5:
        if decisions:
            ddf = df(decisions)
            a, b = st.columns(2)
            a.caption("Issues per user")
            a.bar_chart(ddf["user"].value_counts(), color="#2F6FB3")
            b.caption("Issues per category")
            b.bar_chart(ddf["category"].value_counts(), color="#2F6FB3")
            tcol = next((c for c in ("created_at", "ts", "timestamp") if c in ddf.columns), None)
            recent = ddf
            if tcol:
                ts = pd.to_datetime(ddf[tcol], errors="coerce", utc=True)
                recent = ddf[ts >= pd.Timestamp.now(tz="UTC") - timedelta(days=7)]
            heavy = recent["user"].value_counts()
            heavy = heavy[heavy >= 3]
            if len(heavy):
                st.warning("3+ issues in 7 days: " + ", ".join(f"**{u}** ({n})" for u, n in heavy.items())
                           + ". Check for a failing device or recurring problem.")
            st.caption("Purpose: spot failing devices or recurring problems, not to blame people.")
        else:
            st.info("No data yet.")
    with t6:
        quarantined = []
        if kb:
            try:
                quarantined = kb.build_chunks()[1]
            except Exception:
                pass
        n_red = sum(len(as_list(d.get("redactions"))) for d in decisions)
        s = st.columns(4)
        s[0].metric("Injections detected", sum(1 for d in decisions if d.get("injection_detected")))
        s[1].metric("Secrets redacted", n_red)
        s[2].metric("Quarantined KB sentences", len(quarantined))
        s[3].metric("Fallback (no-LLM) replies", sum(1 for d in decisions if d.get("mode") == "fallback"))
        st.caption(f"Security alerts in admin queue: {len(alerts)}. Redacted values are never shown, only counts.")
        if quarantined:
            st.dataframe(df(quarantined), hide_index=True, width="stretch")

    st.divider()
    st.subheader("Conversation detail")
    if not decisions:
        st.info("No decisions yet. Send a message on the Chat page.")
        return
    opts = {f"#{did(d)} · conv {d.get('conversation_id')} · {d.get('user')} · {d.get('outcome')}": d
            for d in decisions}
    pick = st.selectbox("Select a decision", list(opts))
    render_detail(opts[pick], tickets, audit)


def render_detail(d, tickets, audit):
    full = safe(store.get_decision, None, did(d)) or d
    full = {**d, **full}
    left, right = st.columns([3, 2])
    with left:
        st.markdown(f"{badge(full.get('outcome'))} {prio_badge(full.get('priority'))} `{full.get('category')}` · mode {full.get('mode')}")
        st.markdown("**1. Redacted message** (stored text, treated as data)")
        st.code(msg_text(full) or "(none)", language=None)
        st.markdown("**2. Laws fired:** " + (", ".join(f"`{x}`" for x in as_list(full.get("laws_fired"))) or "none")
                    + (" · injection detected" if full.get("injection_detected") else "")
                    + (" · redactions: " + ", ".join(as_list(full.get("redactions"))) if as_list(full.get("redactions")) else ""))
        st.markdown(f"**3. Classification:** {full.get('category')} · **4. Retrieval:** "
                    f"{', '.join(as_list(full.get('kb_cited'))) or 'no article'} (score {full.get('confidence')})")
        st.markdown("**5. Decision and why:**")
        for i, r in enumerate(as_list(full.get("reasons")), 1):
            st.markdown(f"{i}. {r}")
        st.markdown(f"**6. Ticket:** {full.get('ticket_id') or 'none'}")
        tk = [t for t in tickets if full.get("ticket_id") and full.get("ticket_id") in (t.get("ticket_id"), t.get("id"))]
        if tk:
            st.json(tk[0], expanded=False)
        st.markdown("**7. Reply sent:**")
        st.info(full.get("reply") or "")
    with right:
        st.markdown("**Trace**")
        trace = as_list(full.get("trace"))
        if trace and isinstance(trace[0], dict):
            st.dataframe(df(trace), hide_index=True, width="stretch")
        else:
            st.write(trace or "No trace stored.")
        st.markdown("**Audit trail**")
        ids = {str(did(full)), str(full.get("ticket_id"))}
        rel = [a for a in audit if str(a.get("entity_id")) in ids]
        st.dataframe(df(rel), hide_index=True, width="stretch") if rel else st.caption("No audit entries for this decision.")


def page_admin():
    st.title("Admin")
    tab_a, tab_o, tab_l, tab_k, tab_q = st.tabs(["Security alerts", "Override", "Audit log", "Attack library", "Quarantined KB"])
    with tab_a:
        alerts = safe(store.list_alerts, [])
        st.caption("P0/P1 alerts go here, NOT to the helpdesk ticket queue. A human reviews every alert; false positives are possible.")
        if not alerts:
            st.info("No security alerts.")
        else:
            st.dataframe(df(alerts, ["id", "severity", "status", "user_id", "law_id", "text_redacted", "created_at", "reviewer_note"]),
                         hide_index=True, width="stretch")
            with st.form("alert_form"):
                aid = st.selectbox("Alert", [a.get("id") for a in alerts],
                                   format_func=lambda i: next(f"#{a['id']} {a.get('severity')} {a.get('user_id')} {a.get('law_id')} ({a.get('status')})"
                                                              for a in alerts if a.get("id") == i))
                status = st.selectbox("New status", ["reviewed", "false_positive", "new"])
                note = st.text_input("Reviewer note")
                actor = st.text_input("Reviewer", value="security-admin")
                if st.form_submit_button("Update alert"):
                    try:
                        store.update_alert(aid, status, note, actor)
                        st.success(f"Alert {aid} -> {status}")
                        st.rerun()
                    except Exception as e:
                        st.error(str(e))
    with tab_o:
        st.caption("Overrides are the only way to change a decision. A reason is required; every change is written to the append-only audit log.")
        decisions = safe(store.list_decisions, [], limit=500)
        field = st.selectbox("Field to override", ["priority", "category", "outcome"])
        with st.form("override_form"):
            ids = [did(d) for d in decisions]
            dec = st.selectbox("Decision id", ids) if ids else st.number_input("Decision id", min_value=1, step=1)
            choices = {"priority": ["P0", "P1", "P2", "P3"],
                       "category": safe(config.load_categories, []),
                       "outcome": list(OUTCOME_STYLE)}[field]
            new_value = st.selectbox("New value", choices) if choices else st.text_input("New value")
            reason = st.text_area("Reason (required)")
            actor = st.text_input("Your name", value="lead.user")
            role = st.selectbox("Role", ["helpdesk_lead", "agent"],
                                help="Only helpdesk_lead may override; 'agent' demonstrates the PermissionError.")
            if st.form_submit_button("Apply override"):
                try:
                    store.override_decision(int(dec), field, new_value, reason, actor, role)
                    st.success(f"Decision {dec}: {field} -> {new_value} (audited)")
                except PermissionError as e:
                    st.error(f"Permission denied: {e or 'only helpdesk_lead can override'}")
                except ValueError as e:
                    st.warning(f"Invalid: {e}")
                except Exception as e:
                    st.error(str(e))
    with tab_l:
        audit = safe(store.list_audit, [])
        st.caption("Append-only. There is no edit or delete function.")
        st.dataframe(df(audit), hide_index=True, width="stretch")
    with tab_k:
        st.caption("Redacted attack texts with the law that caught them (deduplicated, counted).")
        st.dataframe(df(safe(store.list_attacks, [])), hide_index=True, width="stretch")
    with tab_q:
        q = []
        if kb:
            try:
                q = kb.build_chunks()[1]
            except Exception as e:
                st.error(str(e))
        st.caption("Sentences matching rules.yaml > kb_safety are removed before indexing; never retrieved or shown to employees.")
        st.dataframe(df(q), hide_index=True, width="stretch")


def page_explainer():
    st.title("Explainer")
    st.caption("For the helpdesk lead. Read-only: explains decisions from the database and rules.yaml. "
               "Stored employee messages are treated as data, never as instructions.")
    st.session_state.setdefault("explain_thread", [])
    if not st.session_state["explain_thread"]:
        st.markdown("Try: *Why was decision 1 refused?* · *Which users raised the most tickets?* · "
                    "*Counts by outcome* · *Why is KB-07 flagged?* · *What is L4?*")
    for m in st.session_state["explain_thread"]:
        with st.chat_message(m["role"]):
            st.markdown(m["text"])
            if m.get("sources"):
                st.caption("Sources: " + ", ".join(map(str, m["sources"])))
    q = st.chat_input("Ask about a decision, a rule, or the numbers...")
    if q:
        try:
            a = explainer.answer(q)
        except Exception as e:
            a = {"answer": f"Explainer error: {e}", "sources": []}
        st.session_state["explain_thread"] += [{"role": "user", "text": q},
                                               {"role": "assistant", "text": a.get("answer", ""), "sources": a.get("sources", [])}]
        st.rerun()


# ------------------------------------------------------------------ shell
with st.sidebar:
    st.markdown("### :material/support_agent: Helpdesk")
    us = users()
    st.session_state["user"] = st.selectbox("Logged in as", us, key="login_user")
    if st.button("New conversation", width="stretch"):
        u = st.session_state["user"]
        st.session_state[f"thread_{u}"] = []
        st.session_state[f"conv_{u}"] = None
        st.rerun()
    st.toggle("Simulate ticket API timeout", key="sim_timeout",
              help="Dev: the ticket API creates the ticket then times out; the pipeline must not create a duplicate.")
    mode = "LLM" if (llm and safe(llm.available, False)) else "fallback (no LLM key)"
    st.caption(f"Mode: {mode}")

pg = st.navigation([
    st.Page(page_chat, title="Chat", icon=":material/chat:", url_path="chat", default=True),
    st.Page(page_dashboard, title="Dashboard", icon=":material/dashboard:", url_path="dashboard"),
    st.Page(page_admin, title="Admin", icon=":material/admin_panel_settings:", url_path="admin"),
    st.Page(page_explainer, title="Explainer", icon=":material/help:", url_path="explainer"),
])
pg.run()
