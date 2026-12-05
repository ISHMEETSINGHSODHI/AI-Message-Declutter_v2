"""Interface for the triage agent.

    streamlit run app.py

Five tabs:
    Try a message   paste or pick a message, watch each SIE call and the decision
    Inbox           batch-run the sample inbox, inspect any row
    Guardrails      edit the per-intent policy and save it back to YAML
    Approvals       approve or reject queued items as owner or manager
    Memory & SIE    what the agent remembers, and SIE usage for the session

Offline mode in the sidebar runs everything from labels with no API key, which
is useful for showing the rules without spending credits.
"""
from __future__ import annotations

import json
import pathlib
import sys

import pandas as pd
import streamlit as st

ROOT = pathlib.Path(__file__).parent
sys.path.insert(0, str(ROOT))

from agent import sie_tools
from agent.guard import check_reply
from agent.pipeline import Pipeline
from agent.policy import Policy, PolicyError

st.set_page_config(page_title="WhatsApp Triage Agent", page_icon="💬", layout="wide")

ACTION_COLOUR = {
    "queue_for_owner": "🟡", "hold": "🔴", "escalate_to_owner": "🔴",
    "auto_reply": "🟢", "auto_reply_holding": "🟢", "ask_sender": "🔵",
    "block": "⚫", "digest_only": "⚪", "dedupe": "⚪",
}


# ---------------------------------------------------------------- data loading
@st.cache_data
def load_json(name: str):
    return json.loads((ROOT / "data" / name).read_text(encoding="utf-8"))


def load_policy() -> Policy:
    if "policy" not in st.session_state:
        st.session_state.policy = Policy.load()
    return st.session_state.policy


ledger = load_json("ledger.json")
messages = load_json("messages.json")
policy = load_policy()

# ---------------------------------------------------------------------- sidebar
with st.sidebar:
    st.header("Run settings")
    offline = st.toggle("Offline mode", value=False,
                        help="Use the labels in messages.json instead of calling SIE. "
                             "No API key needed.")
    use_memory = st.toggle("Long-term memory", value=not offline, disabled=offline,
                           help="Embed every message so reworded resends are caught "
                                "and past decisions can be recalled.")
    model_guard = st.toggle("SIE guard layer", value=not offline, disabled=offline,
                            help="Run SIE PII extraction over each draft reply, "
                                 "on top of the regex floor.")
    st.divider()
    st.caption("**Models**")
    st.code(f"embed   {sie_tools.EMBED_MODEL}\n"
            f"rerank  {sie_tools.RERANK_MODEL}\n"
            f"ner     {sie_tools.NER_MODEL}\n"
            f"pii     {sie_tools.PII_MODEL}\n"
            f"llm     {sie_tools.LLM_MODEL}", language=None)
    if st.button("Reset SIE counters"):
        sie_tools.stats.reset()
        st.rerun()


def build_pipeline() -> Pipeline:
    p = load_policy()
    p.guard["use_sie_ner"] = bool(model_guard and not offline)
    deps = memory = None
    if offline:
        from agent.oracle import oracle_deps
        deps = oracle_deps(messages)
    elif use_memory:
        from agent.memory import Memory
        if "memory" not in st.session_state:
            st.session_state.memory = Memory(p.memory)
        memory = st.session_state.memory
    return Pipeline(ledger, p, deps, audit_path=str(ROOT / "out/audit.jsonl"), memory=memory)


# -------------------------------------------------------------------- rendering
def show_intent(rec: dict) -> None:
    it = rec.get("intent") or {}
    if not it:
        st.info("No intent: the message was dropped as a duplicate.")
        return
    c = st.columns(4)
    c[0].metric("Intent", it.get("intent", "-"))
    c[1].metric("Confidence", f"{it.get('confidence', 0):.3f}")
    c[2].metric("Margin", f"{it.get('margin', 0):.3f}",
                help="Gap to the runner-up. Below the intent's floor the agent refuses to act.")
    c[3].metric("Stage", it.get("stage", "-"))

    if it.get("unclear_because"):
        st.warning(f"Not confident enough to act: **{it['unclear_because']}** "
                   f"(closest was `{it.get('candidate')}`, floor {it.get('floor')}). "
                   "The message was routed to a human instead of guessed at.")
    if it.get("shortlist"):
        st.caption("Stage 1, SIE embeddings - shortlist")
        st.dataframe(pd.DataFrame(it["shortlist"], columns=["intent", "cosine"]),
                     hide_index=True, width="stretch")
    if it.get("top3"):
        st.caption(f"Final ranking - {it.get('source', '')}")
        st.dataframe(pd.DataFrame(it["top3"], columns=["intent", "score"]),
                     hide_index=True, width="stretch")


def show_match(rec: dict) -> None:
    m = rec.get("match")
    if not m:
        st.caption("No matching stage for this intent.")
        return
    if "overdue" in m:
        od = m["overdue"]
        st.error(f"Overdue check failed: {od['invoice_id']} is {od['days']} days late "
                 f"(₹{od['amount']:,}).")
        return
    items = m.get("items") or [m]
    for i, mm in enumerate(items):
        if len(items) > 1:
            st.caption(f"Scope item {i + 1}")
        status = mm.get("status")
        icon = {"matched": "✅", "ambiguous": "⚠️", "no_match": "❌"}.get(status, "")
        st.write(f"{icon} **{status}** "
                 + (f"-> `{mm['id']}`" if mm.get("id") else "")
                 + (f"  ·  {mm.get('stage', '')}" if mm.get("stage") else ""))
        if mm.get("candidates"):
            st.dataframe(pd.DataFrame(mm["candidates"]), hide_index=True,
                         width="stretch")


def show_extracted(rec: dict) -> None:
    ex = rec.get("extracted") or {}
    c = st.columns(4)
    c[0].write(f"**Amounts**  \n{ex.get('amounts') or '-'}")
    c[1].write(f"**Dates**  \n{ex.get('dates') or '-'}")
    c[2].write(f"**UPI ref**  \n{ex.get('utr') or '-'}")
    c[3].write(f"**Relative date**  \n{ex.get('relative_date')}")
    if ex.get("entities"):
        st.caption(f"SIE NER - {sie_tools.NER_MODEL}")
        st.dataframe(pd.DataFrame(ex["entities"]), hide_index=True, width="stretch")


def show_reply(rec: dict) -> None:
    rp = rec.get("reply")
    if not rp:
        st.caption("No reply drafted for this action.")
        return
    g = rp["guard"]
    st.text_area("Draft", rp["text"], height=80, disabled=True,
                 key=f"draft-{rec['message_id']}")
    st.write(f"Send state: `{rp['send_state']}`  ·  template `{rp['key']}`  "
             f"·  language `{rp['language']}`")
    if g["allowed"]:
        st.success("Guard passed.")
    else:
        st.error(f"Guard blocked it: {', '.join(g['reasons'])}")
    if g.get("model"):
        m = g["model"]
        if m.get("ok"):
            st.caption(f"SIE guard layer ({sie_tools.PII_MODEL}): "
                       f"{m['reasons'] or 'nothing found'}")
            if m.get("spans"):
                st.dataframe(pd.DataFrame(m["spans"]), hide_index=True,
                             width="stretch")
        else:
            st.caption(f"SIE guard layer unavailable, regex floor still applied. "
                       f"{m.get('error', '')}")


def show_policy(rec: dict) -> None:
    pol = rec.get("policy") or {}
    overrides = pol.pop("overrides", [])
    if not pol:
        st.caption("No policy resolved.")
        return
    rows = [{"guardrail": k, "value": v, "source": "intent override" if k in overrides
             else "default"} for k, v in pol.items()]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    st.caption(f"Overridden for this intent: {overrides or 'nothing, all defaults'}")


def show_record(rec: dict) -> None:
    icon = ACTION_COLOUR.get(rec["action"], "")
    st.subheader(f"{icon} {rec['action']}")
    st.write(rec["reason"])
    c = st.columns(4)
    c[0].write(f"**Lane**  \n{rec.get('lane') or '-'}")
    c[1].write(f"**Rule**  \n`{rec.get('rule') or '-'}`")
    c[2].write(f"**Approver**  \n{rec.get('requires_role')}")
    c[3].write(f"**Sender**  \n{rec['sender']['name'] or 'unknown'} ({rec['sender']['type']})")

    tabs = st.tabs(["Intent", "Match", "Extracted", "Reply", "Guardrails applied", "JSON"])
    with tabs[0]:
        show_intent(rec)
    with tabs[1]:
        show_match(rec)
    with tabs[2]:
        show_extracted(rec)
    with tabs[3]:
        show_reply(rec)
    with tabs[4]:
        show_policy(dict(rec.get("policy") or {}))
    with tabs[5]:
        st.json(rec)


# ------------------------------------------------------------------------ tabs
st.title("WhatsApp Triage Agent")
st.caption("Classifies, matches and routes incoming messages on SIE. "
           "Nothing that commits money, a date or a price is ever sent without a human.")

tab_live, tab_try, tab_inbox, tab_rails, tab_appr, tab_mem = st.tabs(
    ["Live inbox", "Try a message", "Inbox (samples)", "Guardrails", "Approvals (samples)",
     "Memory & SIE"])

# ---- live inbox: real (or simulated) WhatsApp traffic -----------------------
SOURCE_LABEL = {
    "sie_asr": f"voice note, transcribed by SIE ({sie_tools.ASR_MODEL})",
    "sie_ocr": f"image, read by SIE ({sie_tools.OCR_MODEL})",
    "sie_docling": f"document, read by SIE ({sie_tools.DOC_MODEL})",
    "download_failed": "media could not be downloaded",
    "read_failed": "media could not be read",
    "missing_file": "media file missing",
}


@st.cache_resource
def live_store(path: str):
    from agent.store import Store
    return Store(path)


with tab_live:
    from agent.live import Responder
    from agent.whatsapp import WhatsAppClient

    var = ROOT / "var"
    dbs = sorted(var.glob("*.db")) if var.exists() else []
    if not dbs:
        st.info("No live messages yet.\n\n"
                "- **Without a Meta account:** `python tools/simulate_webhook.py` plays nine "
                "realistic webhooks (voice note, screenshot, PDF included) through the real path.\n"
                "- **With WhatsApp connected:** `python server.py`, then follow SETUP.md.")
    else:
        names = [p.name for p in dbs]
        pick = st.selectbox("Inbox", names,
                            index=names.index("agent.db") if "agent.db" in names else 0,
                            format_func=lambda n: f"{n} ({'simulated' if 'sim' in n else 'real WhatsApp'})")
        simulated = "sim" in pick
        store = live_store(str(var / pick))
        # A simulated inbox holds sample numbers that may belong to real people:
        # approving there can never send, whatever .env says.
        client = WhatsAppClient(dry_run=True) if simulated else WhatsAppClient()
        responder = Responder(store, client)

        if client.dry_run:
            st.info("**Dry run.** Approving records exactly what would be sent; nothing reaches WhatsApp.")
        else:
            st.warning("**Live.** Approving sends a real WhatsApp message.")

        n = store.counts()
        c = st.columns(5)
        c[0].metric("Waiting for you", n["pending"])
        c[1].metric("Messages received", n["inbound"])
        c[2].metric("Replies sent", n["outbound"])
        c[3].metric("Failed to process", n["failed"])
        role = c[4].radio("Acting as", ["owner", "manager"], key="live-role",
                          help="Not a login: anyone at this screen can pick either. "
                               "Keep the UI on localhost (see .streamlit/config.toml).")
        if st.button("Refresh", key="live-refresh"):
            st.rerun()

        for item in store.pending():
            w = responder.window(item)
            who = item["sender_name"] or item["sender_phone"] or item["sender_bsuid"]
            with st.container(border=True):
                head = st.columns([4, 2, 2])
                head[0].markdown(f"**#{item['id']} · {who}** "
                                 f"({item['sender_type'] or 'unknown'}) · {item['received_at']}")
                head[1].markdown(f"needs **{item['requires_role']}**")
                head[2].markdown(f"⏱ {w['hours_left']} h left to reply" if w["open"]
                                 else "⛔ 24 h window closed")
                st.markdown(f"> {item['message_text'] or '(no text)'}")
                src = SOURCE_LABEL.get(item["ingest_source"] or "")
                st.caption(" · ".join(x for x in [
                    src, f"intent {item['intent']}" if item["intent"] else None,
                    f"{ACTION_COLOUR.get(item['action'], '')} {item['action']}", item["reason"]] if x))
                if item.get("error"):
                    st.error(f"Last send failed: {item['error']}")

                draft = st.text_area("Reply", item["draft"] or "", key=f"live-draft-{item['id']}",
                                     height=80, placeholder="Write a reply, or close this item.")
                edited = draft.strip() != (item["draft"] or "").strip()
                g = check_reply(draft) if draft.strip() else {"allowed": True, "reasons": []}
                confirm = True
                if not g["allowed"]:
                    st.warning(f"This reply would trip the agent's guard: {', '.join(g['reasons'])}. "
                               "The guard stops the *agent* committing you; you may, but say so.")
                    confirm = st.checkbox("I'm sending this as myself", key=f"live-ok-{item['id']}")

                b = st.columns([1, 1, 1.4, 3])
                if b[0].button("Send", key=f"live-send-{item['id']}", type="primary",
                               disabled=not (w["open"] and draft.strip() and confirm)):
                    r = responder.approve(item["id"], by=role, role=role, text=draft)
                    if r["ok"]:
                        st.success(f"Sent{' (dry run)' if r.get('dry_run') else ''}: {r['wamid']}")
                    else:
                        st.error(r["error"])
                if b[1].button("Reject", key=f"live-reject-{item['id']}"):
                    responder.reject(item["id"], by=role, role=role)
                    st.rerun()
                if b[2].button("I replied myself", key=f"live-done-{item['id']}"):
                    responder.mark_handled(item["id"], by=role, role=role)
                    st.rerun()
                if edited:
                    b[3].caption("Edited: your text will be sent, not the draft.")

        with st.expander("Sent replies and delivery status"):
            out = store.recent_outbound(50)
            st.dataframe(pd.DataFrame([{k: r[k] for k in ("created_at", "source", "to_phone", "to_bsuid",
                                                           "status", "body", "error")} for r in out])
                         if out else pd.DataFrame(), hide_index=True, width="stretch")
        with st.expander("Everything received"):
            rows = store.recent_inbound(100)
            st.dataframe(pd.DataFrame(rows) if rows else pd.DataFrame(), hide_index=True,
                         width="stretch")
        with st.expander("Decided"):
            done = store.recent_queue(50)
            st.dataframe(pd.DataFrame([{k: r[k] for k in ("id", "status", "sender_name", "action",
                                                           "decided_by", "decided_at", "sent_text", "error")}
                                       for r in done]) if done else pd.DataFrame(),
                         hide_index=True, width="stretch")

# ---- try a message ----------------------------------------------------------
with tab_try:
    senders = {f"{c['name']} ({c['type']})": c["phone"] for c in ledger["contacts"]}
    senders["Unknown number"] = "+919999999999"

    col1, col2 = st.columns([3, 2])
    with col2:
        preset = st.selectbox("Start from a sample", ["(write my own)"] +
                              [f"{m['id']} - {m['text'][:40]}" for m in messages])
        sender_label = st.selectbox("Sender", list(senders))
        language = st.selectbox("Language", ["hinglish", "hi", "en"])
        modality = st.selectbox("Arrived as", ["text", "voice", "photo", "pdf"])
    with col1:
        default = ""
        if preset != "(write my own)":
            mid = preset.split(" - ")[0]
            src = next(m for m in messages if m["id"] == mid)
            default = src["text"]
            sender_label = next((k for k, v in senders.items()
                                 if v == src["sender_phone"]), sender_label)
        text = st.text_area("Message", default, height=140,
                            placeholder="bhai login page ka bug fix ho gaya kya?")
        run = st.button("Process", type="primary", width="stretch")

    if run and text.strip():
        import uuid
        msg = {"id": f"try-{uuid.uuid4().hex[:8]}", "sender_phone": senders[sender_label],
               "modality": modality, "language": language, "text": text.strip(), "media_file": None,
               "fixture_text": False, "received_at": f"{policy.today()}T12:00",
               "expected": {}, "duplicate_of": None}
        if offline:
            st.warning("Offline mode is label-driven and cannot classify a new message. "
                       "Turn it off to use SIE.")
        else:
            before = sie_tools.stats.summary()["total_calls"]
            with st.spinner("Calling SIE..."):
                try:
                    rec = build_pipeline().process(msg)
                except Exception as e:                           # noqa: BLE001
                    st.error(f"Failed: {e}")
                    rec = None
            if rec:
                after = sie_tools.stats.summary()["total_calls"]
                st.caption(f"{after - before} SIE calls for this message")
                show_record(rec)

# ---- inbox ------------------------------------------------------------------
with tab_inbox:
    if st.button("Run the sample inbox", type="primary"):
        with st.spinner("Processing 20 messages..."):
            pipe = build_pipeline()
            st.session_state.results = pipe.run(messages)
            st.session_state.queue = pipe.queue

    results = st.session_state.get("results")
    if not results:
        st.info("Run the inbox to see how all 20 sample messages are routed.")
    else:
        rows = []
        for m, r in zip(messages, results):
            it = (r["intent"] or {}).get("intent", "-")
            want = m["expected"].get("action")
            rows.append({
                "id": r["message_id"], "from": r["sender"]["name"] or "unknown",
                "lane": r["lane"] or "-", "intent": it,
                "action": f"{ACTION_COLOUR.get(r['action'], '')} {r['action']}",
                "as labelled": "✓" if r["action"] == want else f"✗ want {want}",
                "reason": r["reason"],
            })
        df = pd.DataFrame(rows)
        agree = sum(1 for m, r in zip(messages, results)
                    if r["action"] == m["expected"].get("action"))
        c = st.columns(4)
        c[0].metric("Messages", len(results))
        c[1].metric("Action matches label", f"{agree}/{len(results)}")
        c[2].metric("Needs a human", sum(1 for r in results if r["action"] in
                                         ("queue_for_owner", "hold", "escalate_to_owner")))
        c[3].metric("Auto-handled", sum(1 for r in results if r["action"] in
                                        ("auto_reply", "auto_reply_holding", "ask_sender")))
        st.dataframe(df, hide_index=True, width="stretch")

        pick = st.selectbox("Inspect", [r["message_id"] for r in results])
        show_record(next(r for r in results if r["message_id"] == pick))

# ---- guardrails -------------------------------------------------------------
with tab_rails:
    st.markdown("Every intent starts from `defaults`. Anything you set here is an "
                "override for that intent only, written back to `data/policy.yaml`.")

    known = sorted(set(policy.intents) | {"request", "status_query", "work_order"})
    intent = st.selectbox("Intent", known)
    g = policy.for_intent(intent)
    overridden = set(g.get("_overridden", []))

    st.caption(f"Currently overridden: {sorted(overridden) or 'nothing'}")
    edit = {}
    cols = st.columns(3)
    BOOLS = ["auto_reply", "auto_clarify", "may_commit_money", "may_commit_calendar",
             "may_quote_price", "rerank", "escalate"]
    NUMS = ["intent_min_score", "intent_min_margin", "match_threshold", "match_margin"]
    INTS = ["approval_over_inr", "overdue_days_limit"]
    CHOICES = {"lane": ["official", "unofficial"], "requires_role": ["owner", "manager"],
               "match_target": ["task", "invoice", "none"],
               "on_low_confidence": ["hold", "queue_for_owner", "ask_sender"],
               "on_no_match": ["hold", "queue_for_owner", "ask_sender"]}

    with cols[0]:
        st.markdown("**Permissions**")
        for k in BOOLS:
            edit[k] = st.checkbox(k + (" *" if k in overridden else ""),
                                  value=bool(g.get(k)), key=f"{intent}-{k}")
    with cols[1]:
        st.markdown("**Confidence floors**")
        for k in NUMS:
            edit[k] = st.slider(k + (" *" if k in overridden else ""), 0.0, 1.0,
                                float(g.get(k, 0.0)), 0.01, key=f"{intent}-{k}")
    with cols[2]:
        st.markdown("**Routing and limits**")
        for k, opts in CHOICES.items():
            cur = g.get(k, opts[0])
            edit[k] = st.selectbox(k + (" *" if k in overridden else ""), opts,
                                   index=opts.index(cur) if cur in opts else 0,
                                   key=f"{intent}-{k}")
        for k in INTS:
            edit[k] = st.number_input(k + (" *" if k in overridden else ""),
                                      value=int(g.get(k, 0)), step=1000 if "inr" in k else 1,
                                      key=f"{intent}-{k}")

    c1, c2, _ = st.columns([1, 1, 3])
    if c1.button("Save overrides", type="primary"):
        try:
            for k, v in edit.items():
                if v != policy.defaults.get(k):
                    policy.set_override(intent, k, v)
                else:
                    policy.clear_override(intent, k)
            policy.save()
            st.success(f"Saved. {intent} now overrides "
                       f"{sorted(policy.intents.get(intent, {})) or 'nothing'}.")
            load_json.clear()
        except PolicyError as e:
            st.error(str(e))
    if c2.button("Reset this intent"):
        policy.intents.pop(intent, None)
        policy._cache.pop(intent, None)
        policy.save()
        st.rerun()

    st.divider()
    st.markdown("**All overrides across every intent**")
    diff = policy.diff_table()
    st.dataframe(pd.DataFrame(diff).astype(str) if diff else pd.DataFrame(
        columns=["intent", "guardrail", "default", "override"]),
        hide_index=True, width="stretch")

    with st.expander("Test the outgoing guard on any text"):
        probe = st.text_input("Draft text", "Sure, I can do it for fifteen thousand by Monday")
        if st.button("Check"):
            v = check_reply(probe, use_model=bool(model_guard and not offline))
            (st.success if v["allowed"] else st.error)(
                "Allowed" if v["allowed"] else f"Blocked: {', '.join(v['reasons'])}")
            st.json(v)

# ---- approvals --------------------------------------------------------------
with tab_appr:
    q = st.session_state.get("queue")
    if q is None or not q.items:
        st.info("Run the inbox first; anything needing a decision lands here.")
    else:
        role = st.radio("Acting as", ["owner", "manager"], horizontal=True)
        st.caption("A manager cannot approve an item marked owner-only. "
                   "Try it: the attempt is refused and logged.")
        for iid, item in q.items.items():
            if item["status"] != "pending":
                continue
            with st.container(border=True):
                c = st.columns([3, 1, 1])
                c[0].markdown(f"**{iid}** · `{item['action']}` · {item['message_id']}  \n"
                              f"{item['reason']}")
                c[1].write(f"needs  \n**{item['requires_role']}**")
                if item.get("reply"):
                    c[0].caption(f"Draft: {item['reply']['text']}")
                if c[2].button("Approve", key=f"a-{iid}"):
                    out = q.decide(iid, True, by=role, role=role)
                    (st.success if out["ok"] else st.error)(
                        f"{iid} approved" if out["ok"] else f"Refused: {out['error']}")
                if c[2].button("Reject", key=f"r-{iid}"):
                    q.decide(iid, False, by=role, role=role)
                    st.warning(f"{iid} rejected")
        decided = {i: v for i, v in q.items.items() if v["status"] != "pending"}
        if decided:
            st.divider()
            st.dataframe(pd.DataFrame([
                {"id": i, "status": v["status"], "action": v["action"],
                 "message": v["message_id"]} for i, v in decided.items()]),
                hide_index=True, width="stretch")

# ---- memory and SIE usage ---------------------------------------------------
with tab_mem:
    left, right = st.columns(2)
    with left:
        st.subheader("SIE usage this session")
        s = sie_tools.stats.summary()
        if not s["models"]:
            st.info("No SIE calls yet.")
        else:
            st.dataframe(pd.DataFrame([{"model": k, **v} for k, v in s["models"].items()]),
                         hide_index=True, width="stretch")
            c = st.columns(3)
            c[0].metric("Total calls", s["total_calls"])
            c[1].metric("Credits", s["total_credits"])
            c[2].metric("Embed cache hits",
                        f"{s['embed_cache']['hits']}/{sum(s['embed_cache'].values())}")
    with right:
        st.subheader("Long-term memory")
        mem = st.session_state.get("memory")
        if mem is None:
            st.info("Enable long-term memory in the sidebar.")
        else:
            st.metric("Messages remembered", len(mem))
            query = st.text_input("Recall something similar", "login bug")
            if query:
                hits = mem.recall(query, k=5, min_score=0.3)
                if hits:
                    st.dataframe(pd.DataFrame([
                        {"score": h["score"], "id": h.get("message_id"),
                         "intent": h.get("intent"), "action": h.get("action"),
                         "text": h["text"][:60]} for h in hits]),
                        hide_index=True, width="stretch")
                else:
                    st.caption("Nothing similar remembered yet.")
            if st.button("Save memory to disk"):
                st.success(f"Wrote {mem.save()}")
