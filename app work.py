"""Work Tracker (multi-employee): Streamlit + SQLite.

Run:  pip install -r requirements.txt
      streamlit run app.py

Every add, edit, status change, note, completion and removal is saved to
work_tracker.db (next to this file) and written to the Activity log tab.
Set the WT_DB environment variable to keep the database somewhere else.
"""
import html
import io
import os
import re
import smtplib
import sqlite3
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage

import pandas as pd
import streamlit as st

st.set_page_config(page_title="Work Tracker", page_icon="📋", layout="wide")

DB_PATH = os.environ.get(
    "WT_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "work_tracker.db")
)

CFG = {
    "work": dict(nav="Work plan", tag="Project or skill name", ph="Task, e.g. Compare SMA and Cloud strategies",
                 statuses=["incomplete", "future"]),
    "follow": dict(nav="Follow-ups", tag="Client (optional)", ph="Follow-up, e.g. Send insurance document",
                   statuses=["p1", "p2", "p3"]),
    "exec": dict(nav="Execution", tag="Client", ph="Plan, e.g. Buy silver 5k weekly",
                 statuses=["p1", "p2", "p3"]),
    "mf": dict(nav="Mutual funds", tag="Client", ph="Status or action, e.g. SIP missed, informed",
               statuses=["p1", "p2", "p3"]),
}
THIN_HR = "<hr style='margin:.15rem 0;border:0;border-top:1px solid rgba(128,128,128,.25)'>"
DUAL = ("work", "mf", "follow", "exec")  # tabs with Priority 1/2/3 (status col) + New/In progress/Waiting (stage col)
LIGHT = ("work", "follow", "exec")       # same row layout as Follow-ups: Client | Task | Reason | Priority | Due ...
EX_FREQ = ["Daily", "Weekly"]            # Execution: is the order placed every day or every week?
EX_FREQ_COL = {"Daily": "#2563eb", "Weekly": "#7c3aed"}
MF_STAGES = ["new", "progress", "waiting"]  # Mutual funds: status, kept separate from its priority
LAB = {"open": "Planned", "pending": "Pending", "placed": "Order placed", "future": "Future",
       "talk": "In talks", "new": "New", "incomplete": "Incomplete",
       "p1": "Priority 1", "p2": "Priority 2", "p3": "Priority 3",
       "progress": "In progress", "waiting": "On hold"}
STATUS_COL = {"new": "blue", "talk": "orange", "progress": "violet", "waiting": "red", "p1": "red", "p2": "orange",
              "p3": "blue", "open": "blue", "pending": "orange", "placed": "green", "incomplete": "orange",
              "future": "gray"}

# SIP failure reasons for the Mutual funds tab: category -> [(reason, explanation)]
MF_OTHERS = "Others"
MF_REASONS = {
    "Bank Account & Balance Related Issues": [
        ("Insufficient Balance", "Not enough money in the bank account on the SIP debit date."),
        ("Minimum Balance Hold / Lien", "Money is there, but a loan EMI, pending bank charges or a lien hold reduces the available balance."),
        ("Account Dormant / Freeze", "Account is inactive (dormant) or frozen due to pending KYC, so the debit failed."),
    ],
    "Bank Mandate (NACH / e-Mandate / Autopay) Issues": [
        ("Mandate Limit Exceeded", "SIP amount is higher than the NACH / UPI Autopay maximum limit."),
        ("Mandate Expired or Not Activated", "Mandate validity has ended, or the bank has not approved it yet."),
        ("UPI Autopay Approval Pending", "Above Rs.15,000 the pre-debit notification needs manual approval, which was not given."),
    ],
    "Technical & Operational Reasons": [
        ("Bank Server / NACH Clearing Delay", "Bank server down, or a technical glitch in NPCI/NACH clearing."),
        ("Bank Account Closed / Changed", "Old account was closed and the new bank mandate was not updated with the AMC."),
        ("Holiday / Weekend Cut-off", "SIP date fell on a holiday/weekend and there was no balance on the next working day."),
    ],
    "Compliance & Folio Issues": [
        ("KYC Non-Compliance", "PAN-Aadhaar not linked, or KRA KYC is On-Hold / Rejected."),
        ("SIP Tenure Ended", "The end date given at SIP start has passed, so it stopped automatically."),
    ],
    MF_OTHERS: [],
}


# ---------- database ----------
# If DATABASE_URL is set (Streamlit secrets or environment) the app stores everything in that
# Postgres database (e.g. Supabase), so data survives restarts and redeploys.
# Without it, it falls back to the local SQLite file (data is lost when Streamlit Cloud resets).
def _db_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        try:
            url = st.secrets.get("DATABASE_URL")
        except Exception:
            url = None
    return url or None


DB_URL = _db_url()

PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
    id SERIAL PRIMARY KEY, tab TEXT, grp TEXT, title TEXT, kind TEXT, status TEXT, added TEXT,
    due TEXT, done_at TEXT, created_at TEXT, owner TEXT, seen_notes INTEGER DEFAULT 0, reason TEXT, step TEXT, step_at TEXT, stage TEXT, freq TEXT);
CREATE TABLE IF NOT EXISTS notes(id SERIAL PRIMARY KEY, item_id INTEGER, ts TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS daily(id SERIAL PRIMARY KEY, title TEXT, owner TEXT);
CREATE TABLE IF NOT EXISTS daily_log(day TEXT, daily_id INTEGER, PRIMARY KEY(day, daily_id));
CREATE TABLE IF NOT EXISTS log(
    id SERIAL PRIMARY KEY, ts TEXT, item_id INTEGER, tab TEXT, title TEXT, action TEXT, detail TEXT, owner TEXT);
CREATE TABLE IF NOT EXISTS employees(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS sakthi_notes(
    id SERIAL PRIMARY KEY, cat TEXT, title TEXT, source TEXT, body TEXT, created_at TEXT, updated_at TEXT);
"""


class PGConn:
    """Small wrapper so the rest of the app can keep using sqlite-style SQL (? placeholders)."""

    def __init__(self, url):
        self.url = url
        self.c = None
        self._connect()
        cur = self.c.cursor()
        cur.execute(PG_SCHEMA)
        cur.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS reason TEXT")
        cur.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS step TEXT")
        cur.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS step_at TEXT")
        cur.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS stage TEXT")
        cur.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS freq TEXT")
        cur.close()

    def _connect(self):
        try:
            import psycopg2
        except ImportError:  # requirements.txt missing/misnamed on the host: install it ourselves
            import importlib
            import subprocess
            import sys
            subprocess.check_call([sys.executable, "-m", "pip", "install", "psycopg2-binary"])
            importlib.invalidate_caches()
            import psycopg2
        import psycopg2.extras
        self.c = psycopg2.connect(self.url, connect_timeout=15, cursor_factory=psycopg2.extras.RealDictCursor)
        self.c.autocommit = True

    def execute(self, sql, args=()):
        import psycopg2
        sql = sql.replace("%", "%%").replace("?", "%s")
        head = sql.lstrip().upper()
        if head.startswith("INSERT OR IGNORE"):
            sql = sql.replace("INSERT OR IGNORE", "INSERT", 1) + " ON CONFLICT DO NOTHING"
        elif head.startswith("INSERT INTO ITEMS") or head.startswith("INSERT INTO NOTES") \
                or head.startswith("INSERT INTO DAILY(") or head.startswith("INSERT INTO LOG"):
            sql += " RETURNING id"
        for attempt in (1, 2):
            try:
                cur = self.c.cursor()
                cur.execute(sql, tuple(args))
                break
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                if attempt == 2:
                    raise
                self._connect()
        res = _PGResult(cur)
        return res

    def commit(self):
        pass


class _PGResult:
    def __init__(self, cur):
        self.cur = cur
        self.lastrowid = None
        if cur.description is not None:
            self._rows = cur.fetchall()
            if "RETURNING" in (cur.query or b"").decode(errors="ignore").upper() and self._rows:
                self.lastrowid = self._rows[0].get("id")
        else:
            self._rows = []

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


@st.cache_resource
def conn():
    if DB_URL:
        return PGConn(DB_URL)
    c = sqlite3.connect(DB_PATH, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS items(
            id INTEGER PRIMARY KEY AUTOINCREMENT, tab TEXT, grp TEXT, title TEXT, kind TEXT,
            status TEXT, added TEXT, due TEXT, done_at TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS notes(
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER, ts TEXT, text TEXT);
        CREATE TABLE IF NOT EXISTS daily(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT);
        CREATE TABLE IF NOT EXISTS daily_log(day TEXT, daily_id INTEGER, PRIMARY KEY(day, daily_id));
        CREATE TABLE IF NOT EXISTS log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, item_id INTEGER, tab TEXT,
            title TEXT, action TEXT, detail TEXT);
        """
    )
    c.executescript("CREATE TABLE IF NOT EXISTS employees(name TEXT PRIMARY KEY);")
    c.executescript(
        """CREATE TABLE IF NOT EXISTS sakthi_notes(
            id INTEGER PRIMARY KEY AUTOINCREMENT, cat TEXT, title TEXT, source TEXT, body TEXT,
            created_at TEXT, updated_at TEXT);""")
    for t in ("items", "daily", "log"):
        if "owner" not in [r[1] for r in c.execute(f"PRAGMA table_info({t})")]:
            c.execute(f"ALTER TABLE {t} ADD COLUMN owner TEXT")
    for col in ("reason", "step", "step_at", "stage", "freq"):
        if col not in [r[1] for r in c.execute("PRAGMA table_info(items)")]:
            c.execute(f"ALTER TABLE items ADD COLUMN {col} TEXT")
    if "seen_notes" not in [r[1] for r in c.execute("PRAGMA table_info(items)")]:
        c.execute("ALTER TABLE items ADD COLUMN seen_notes INTEGER DEFAULT 0")
        c.execute("UPDATE items SET seen_notes=(SELECT COUNT(*) FROM notes WHERE notes.item_id=items.id)")
    if c.execute("SELECT 1 FROM items WHERE owner IS NULL UNION SELECT 1 FROM daily WHERE owner IS NULL").fetchone():
        for t in ("items", "daily", "log"):
            c.execute(f"UPDATE {t} SET owner='Me' WHERE owner IS NULL")
        c.execute("INSERT OR IGNORE INTO employees(name) VALUES('Me')")
    c.commit()
    return c


def q(sql, args=()):
    return conn().execute(sql, args).fetchall()


def x(sql, args=()):
    c = conn()
    cur = c.execute(sql, args)
    c.commit()
    return cur


IST = timezone(timedelta(hours=5, minutes=30))     # the app runs on a UTC server: "today" must follow Indian time


def today_ist():
    return datetime.now(IST).date()


def now():
    return datetime.now(IST).isoformat(timespec="seconds")


TEAM = "👥 Team overview"
SAKTHI = "📒 Sakthi notes"


def emp():
    v = st.session_state.get("view")
    return None if v in (TEAM, SAKTHI) else v


# ---------- admin access ----------
# Only the admin can reassign or delete a task. Everyone else can still tick "Done".
# Set ADMIN_PASSWORD in Streamlit Secrets (or as an environment variable).
def _admin_pw():
    pw = os.environ.get("ADMIN_PASSWORD")
    if not pw:
        try:
            pw = st.secrets.get("ADMIN_PASSWORD")
        except Exception:
            pw = None
    return str(pw) if pw else None


ADMIN_PW = _admin_pw()


def is_admin():
    return bool(st.session_state.get("is_admin"))


def admin_login():
    if ADMIN_PW and st.session_state.get("admin_pw", "") == ADMIN_PW:
        st.session_state["is_admin"] = True
        st.session_state["admin_bad"] = False
    else:
        st.session_state["admin_bad"] = True
    st.session_state["admin_pw"] = ""


def admin_logout():
    st.session_state["is_admin"] = False


def log(tab, title, action, detail="", item_id=None, owner=None):
    x("INSERT INTO log(ts,item_id,tab,title,action,detail,owner) VALUES(?,?,?,?,?,?,?)",
      (now(), item_id, tab, title, action, detail, owner or emp()))


def get(i):
    return q("SELECT * FROM items WHERE id=?", (i,))[0]


def fmt_dt(s):
    return datetime.fromisoformat(s).strftime("%d %b, %I:%M %p")


def fmt_d(s):
    return date.fromisoformat(s).strftime("%d %b %Y")


def days_text(n):
    return "same day" if n <= 0 else f"{n} day" + ("s" if n > 1 else "")


def when_text(it):
    if it["done_at"]:
        s = "Completed " + fmt_dt(it["done_at"])
        if it["added"]:
            n = (datetime.fromisoformat(it["done_at"]).date() - date.fromisoformat(it["added"])).days
            s += f" · took {days_text(n)}"
        return s
    if it["added"]:
        n = (today_ist() - date.fromisoformat(it["added"])).days
        return "Added today" if n <= 0 else f"Open for {days_text(n)}"
    return ""


# ---------- callbacks (each one saves + logs) ----------
def add_item(tab, grp, title, kind, status, added, due, reason=None, freq=None):
    cur = x("INSERT INTO items(tab,grp,title,kind,status,added,due,created_at,owner,reason,freq) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (tab, grp, title, kind, status, added.isoformat(), due.isoformat() if due else None, now(), emp(), reason, freq))
    log(tab, title, "Added", f"Added date {added.isoformat()}" + (f", due {due.isoformat()}" if due else "")
        + (f", reason {reason}" if reason else "") + (f", {freq}" if freq else ""), cur.lastrowid)


def on_done(i, key):
    it = get(i)
    if st.session_state[key]:
        x("UPDATE items SET done_at=? WHERE id=?", (now(), i))
        log(it["tab"], it["title"], "Completed", "", i)
    else:
        x("UPDATE items SET done_at=NULL WHERE id=?", (i,))
        log(it["tab"], it["title"], "Reopened", "", i)


def on_step_save(i):
    """Toolbar Status popover: save status (and priority for Mutual funds) together with the step taken."""
    ss = st.session_state
    it = get(i)
    is_mf = it["tab"] in DUAL
    new = ss.get(f"tbst_{i}", it["status"])
    old_stage = it["stage"] if it["stage"] in MF_STAGES else "new"   # items added without a stage have NULL
    new_stage = old_stage
    step = cap1(ss.get(f"tbstep_{i}", ""))
    if not is_mf and new in ("progress", "waiting") and not step:
        ss["step_err"] = i
        return
    ss.pop("step_err", None)
    old_step = it["step"] or ""
    step_at = now() if (step and step != old_step) else it["step_at"]
    x("UPDATE items SET status=?, stage=?, step=?, step_at=? WHERE id=?",
      (new, new_stage, step or None, step_at if step else None, i))
    if it["tab"] == "exec" and f"tbconf_{i}" in ss:
        old_c = (it["reason"] or "").replace(CONF_PREFIX, "") or EX_CONF[0]
        new_c = ss[f"tbconf_{i}"]
        if new_c != old_c:
            x("UPDATE items SET reason=? WHERE id=?", (CONF_PREFIX + new_c, i))
            log(it["tab"], it["title"], "Confirmation changed", f"{old_c} → {new_c}", i)
    if it["tab"] == "exec" and f"tbfreq_{i}" in ss and ss[f"tbfreq_{i}"] != it["freq"]:
        x("UPDATE items SET freq=? WHERE id=?", (ss[f"tbfreq_{i}"], i))
        log(it["tab"], it["title"], "Frequency changed", f"{it['freq'] or '—'} → {ss[f'tbfreq_{i}']}", i)
    if new != it["status"]:
        log(it["tab"], it["title"], "Priority changed" if is_mf else "Status changed",
            f"{LAB.get(it['status'], it['status'])} → {LAB[new]}", i)
    if is_mf and new_stage != old_stage:
        log(it["tab"], it["title"], "Status changed", f"{LAB.get(old_stage, old_stage)} → {LAB.get(new_stage, new_stage)}", i)
    if step and step != old_step:
        log(it["tab"], it["title"], "Step updated", step, i)


def on_hold_toggle(i):
    """Row button: In progress <-> On hold in one click."""
    it = get(i)
    if it["done_at"]:
        return
    old = eff_stage(it)
    new = "progress" if old == "waiting" else "waiting"
    x("UPDATE items SET stage=? WHERE id=?", (new, i))
    log(it["tab"], it["title"], "Status changed", f"{LAB[old]} → {LAB[new]}", i)


def on_complete(i):
    it = get(i)
    x("UPDATE items SET done_at=? WHERE id=?", (now(), i))
    log(it["tab"], it["title"], "Completed", "", i)


def on_reopen(i):
    it = get(i)
    x("UPDATE items SET done_at=NULL WHERE id=?", (i,))
    log(it["tab"], it["title"], "Reopened", "", i)


def on_status(i, key):
    it, new = get(i), st.session_state[key]
    x("UPDATE items SET status=? WHERE id=?", (new, i))
    log(it["tab"], it["title"], "Status changed", f"{LAB[it['status']]} → {LAB[new]}", i)


def on_date(i, field, key):
    it, v = get(i), st.session_state[key]
    x(f"UPDATE items SET {field}=? WHERE id=?", (v.isoformat() if v else None, i))
    log(it["tab"], it["title"], f"{field.capitalize()} date changed",
        f"{it[field] or 'none'} → {v.isoformat() if v else 'none'}", i)


def on_note(i, key):
    text = cap1(st.session_state[key])
    if text:
        it = get(i)
        x("INSERT INTO notes(item_id,ts,text) VALUES(?,?,?)", (i, now(), text))
        log(it["tab"], it["title"], "Note added", text, i)
        st.session_state[key] = ""


def on_priority(i, key):
    it, new = get(i), st.session_state[key]
    if new != it["status"]:
        x("UPDATE items SET status=? WHERE id=?", (new, i))
        log(it["tab"], it["title"], "Priority changed", f"{LAB.get(it['status'], it['status'])} → {LAB[new]}", i)


def on_owner(i, key):
    if not is_admin():
        return
    it, new = get(i), st.session_state[key]
    x("UPDATE items SET owner=? WHERE id=?", (new, i))
    log(it["tab"], it["title"], "Reassigned", f"{it['owner']} → {new}", i, owner=it["owner"])


def on_remove(i):
    if not is_admin():
        return
    it = get(i)
    if st.session_state.get("sel_item") == i:
        st.session_state["sel_item"] = None
    _files_table()
    x("DELETE FROM task_files WHERE item_id=?", (i,))
    x("DELETE FROM notes WHERE item_id=?", (i,))
    x("DELETE FROM items WHERE id=?", (i,))
    log(it["tab"], it["title"], "Removed", "", i)


def _picked(tab=None):
    ss = st.session_state
    return [int(k[5:]) for k, v in list(ss.items()) if k.startswith("dsel_") and v and k[5:].isdigit()]


def _clear_picked():
    ss = st.session_state
    for k in [k for k in ss.keys() if k.startswith("dsel_")]:
        del ss[k]


def on_close_all():
    """One click closes every opened work (details, notes, step box) and un-ticks the selected work."""
    ss = st.session_state
    for k in [k for k in ss.keys() if k.startswith(("open_", "mopen_", "sel_"))]:
        ss[k] = None if k == "sel_item" else False
    ss["sel_item"] = None


def on_del_mode(tab):
    ss = st.session_state
    ss[f"delmode_{tab}"] = not ss.get(f"delmode_{tab}", False)
    ss.pop(f"delconf_{tab}", None)
    ss["sel_item"] = None
    _clear_picked()


def on_bulk_delete(tab):
    if not is_admin():          # delete is admin only
        return
    for i in _picked(tab):
        on_remove(i)
    _clear_picked()
    st.session_state.pop(f"delconf_{tab}", None)
    st.session_state[f"delmode_{tab}"] = False


def on_daily_add(key):
    t = st.session_state[key].strip()
    if t:
        x("INSERT INTO daily(title,owner) VALUES(?,?)", (t, emp()))
        log("daily", t, "Daily item added")
        st.session_state[key] = ""


def on_daily_tick(i, key, title):
    day = today_ist().isoformat()
    if st.session_state[key]:
        x("INSERT OR IGNORE INTO daily_log(day,daily_id) VALUES(?,?)", (day, i))
        log("daily", title, "Daily ticked")
    else:
        x("DELETE FROM daily_log WHERE day=? AND daily_id=?", (day, i))
        log("daily", title, "Daily unticked")


def on_daily_remove(i, title):
    x("DELETE FROM daily WHERE id=?", (i,))
    x("DELETE FROM daily_log WHERE daily_id=?", (i,))
    log("daily", title, "Daily item removed")


# ---------- UI pieces ----------
def on_msg_toggle(i):
    ss = st.session_state
    k = f"mopen_{i}"
    ss[k] = not ss.get(k, False)
    if ss[k] and not is_admin():          # only the employee reading a note marks it as read
        x("UPDATE items SET seen_notes=(SELECT COUNT(*) FROM notes WHERE item_id=?) WHERE id=?", (i, i))


def on_msg_open(i):
    """Employee clicked the 💬 on the row: show the admin's note and mark it read (the 💬 then disappears)."""
    st.session_state[f"mopen_{i}"] = True
    x("UPDATE items SET seen_notes=(SELECT COUNT(*) FROM notes WHERE item_id=?) WHERE id=?", (i, i))


def split_reason(it):
    """(task text, 'Category → Reason'). Older items kept the reason inside the title, so split it out."""
    if it["reason"]:
        return it["title"], it["reason"]
    m = re.match(r"^(.*) · ([^·→]+ → .+)$", it["title"])
    if m:
        return m.group(1), m.group(2)
    # oldest items typed "... · Others: Bank Account freeze" (colon, no arrow)
    m = re.match(r"^(.*) · (Others|Angel One task): (.+)$", it["title"])
    if m:
        return m.group(1), f"{m.group(2)} → {m.group(3)}"
    return it["title"], None


def reason_chip(col, rsn):
    cat, _, rr = rsn.partition(" → ")
    if not rr:
        cat, rr = "", rsn
    short = rr if len(rr) <= 38 else rr[:36] + "…"
    with col.popover("🏷 " + short):
        if cat:
            st.markdown(f"**Category:** {cat}")
        st.markdown(f"**Reason:** {rr}")
        exp = dict(MF_REASONS.get(cat, [])).get(rr)
        if exp:
            st.caption(exp)


def on_select(i):
    ss = st.session_state
    ss["sel_item"] = i if ss.get(f"sel_{i}") else None


def toggle_key(k):
    st.session_state[k] = not st.session_state.get(k, False)


def toolbar(tab, ncount, item=None):
    """Action bar (Notes / Details / Status / Delete) shown right under the ticked task, so no scrolling back up."""
    ss = st.session_state
    sel = item["id"] if item else ss.get("sel_item")
    it = item
    if sel and not item:
        r = q("SELECT * FROM items WHERE id=? AND tab=?", (sel, tab))
        it = r[0] if r else None
    with st.container(border=True):
        with_del = is_admin() and tab not in DUAL      # Follow-ups / Mutual funds: delete is the ➖ on top
        cols = st.columns([0.30, 0.17, 0.17, 0.17, 0.19] if with_del else [0.40, 0.20, 0.20, 0.20],
                          vertical_alignment="center")
        if it:
            cols[0].markdown("**✔ Selected** · actions for this task")
            unread = max(ncount.get(sel, 0) - (it["seen_notes"] or 0), 0)
        else:
            cols[0].caption("Tick the ☐ box on a task, then use the buttons here for that task.")
            unread = 0
        cols[1].button("💬 Notes" + (f" :green[**{unread}**]" if unread else ""), key="tb_msg", disabled=it is None,
                       on_click=on_msg_toggle, args=(sel,), use_container_width=True)
        cols[2].button("➕ Details", key="tb_det", disabled=it is None, help="Dates and assignee",
                       on_click=toggle_key, args=(f"open_{sel}",), use_container_width=True)
        with cols[3].popover("🔄 Status", disabled=it is None,
                             use_container_width=True):
            if it:
                sts = CFG[tab]["statuses"]
                st.radio("Priority" if tab in DUAL else "Status", sts,
                         index=sts.index(it["status"]) if it["status"] in sts else 0,
                         format_func=LAB.get, key=f"tbst_{sel}", horizontal=(tab in DUAL))
                if tab in DUAL:
                    cur_stage = it["stage"] if it["stage"] in MF_STAGES else "new"
                    st.radio("Status", MF_STAGES, index=MF_STAGES.index(cur_stage), format_func=LAB.get,
                             key=f"tbstg_{sel}", horizontal=True)
                kst = f"tbstep_{sel}"
                if kst not in ss:
                    ss[kst] = it["step"] or ""
                st.text_input("Step taken: what are they doing now?", key=kst, max_chars=40,
                              placeholder="e.g. Called client, waiting for documents")
                st.button("💾 Save", key=f"tbsave_{sel}", type="primary", on_click=on_step_save, args=(sel,))
                if ss.get("step_err") == sel:
                    st.error("Type the step for In progress / Waiting.")
        if with_del:
            cols[4].button("➖ Delete", key="tb_del", disabled=it is None, help="Delete this task (admin only)",
                           on_click=lambda k=f"cf_{sel}": st.session_state.update({k: True}), use_container_width=True)


def top_actions(tab, ncount, slots):
    """Notes / Details / Status as small buttons on the top row (next to Add item and the ➖), acting on the ticked task."""
    ss = st.session_state
    sel = ss.get("sel_item")
    it = None
    if sel:
        r = q("SELECT * FROM items WHERE id=? AND tab=?", (sel, tab))
        it = r[0] if r else None
    unread = max(ncount.get(sel, 0) - (it["seen_notes"] or 0), 0) if it else 0
    if is_admin():                                   # 💬 Notes and ➕ Details: admin only
        slots[0].button("💬", key="tb_msg", disabled=it is None,
                        help="Notes (tick a task first)", on_click=on_msg_toggle, args=(sel,), use_container_width=True)
        slots[1].button("➕", key="tb_det", disabled=it is None, help="Details: dates and assignee (tick a task first)",
                        on_click=toggle_key, args=(f"open_{sel}",), use_container_width=True)


def row_step_box(i, it):
    """🔄 on the ticked row: type the step taken and save (shows only on the selected work)."""
    ss = st.session_state
    kst = f"tbstep_{i}"
    if kst not in ss:
        ss[kst] = it["step"] or ""
    if it["tab"] == "exec":
        kc = f"tbconf_{i}"
        cur = (it["reason"] or "").replace(CONF_PREFIX, "")
        if kc not in ss:
            ss[kc] = cur if cur in EX_CONF else EX_CONF[0]
        st.selectbox("Confirmation", EX_CONF, key=kc)
        kf = f"tbfreq_{i}"
        if kf not in ss:
            ss[kf] = it["freq"] if it["freq"] in EX_FREQ else EX_FREQ[0]
        st.selectbox("Order frequency", EX_FREQ, key=kf)
    st.text_input("Step taken: what are they doing now?", key=kst, max_chars=40,
                  placeholder="e.g. Called client, waiting for documents")
    st.button("💾 Save", key=f"tbsave_{i}", type="primary", on_click=on_step_save, args=(i,))
    st.button("✔ Mark as completed", key=f"fin_{i}", on_click=on_complete, args=(i,),
              help="Work finished: moves to Completed (see it with Status ▸ Completed)")
    if ss.get("step_err") == i:
        st.error("Type the step.")


def cap1(t):
    """First letter capital, whatever was typed."""
    t = (t or "").strip()
    return t[:1].upper() + t[1:]


def eff_stage(it):
    """New / In progress / On hold. A work that already has a step typed is never still 'New': it is In progress."""
    sg = it["stage"] if it["stage"] in MF_STAGES else "new"
    if sg == "new" and (it["step"] or "").strip():
        sg = "progress"
    return sg


def split_client_id(grp):
    """MF client text -> (client name, ID). Works for 'Akshay Raja ck (AAAC644046)' and the old 'T63333391 (T.naveen)'."""
    grp = re.sub(r"\s+", " ", grp or "").strip()
    m = re.match(r"^(.*?)\s*\(([^()]*)\)\s*$", grp)
    if not m:
        return grp, ""
    a, b = m.group(1).strip(), m.group(2).strip()
    is_id = lambda t: bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-/]*", t)) and any(c.isdigit() for c in t)
    if is_id(b):
        return a, b          # Name (ID)
    if is_id(a):
        return b, a          # ID (Name)  - older entries
    return grp, ""


COLW = {}  # per tab: column widths (in characters) so every row lines up
DUAL_CAP = {"client": 60, "id": 14, "fund": 60, "amount": 10, "task": 60, "reason": 60,
            "priority": 10, "freq": 10, "kind": 10, "due": 21, "poc": 24, "days": 9, "status": 20, "update": 36, "old": 40}   # nothing is cut with "..."
DUAL_MIN = {"client": 8, "task": 12, "fund": 14, "reason": 12}   # characters   # only these may shrink (with ...), Status never does


STEP_HIST = {}   # item id -> [(timestamp, step text), ...] newest first, loaded once per screen


def work_points(text):
    """One line = one point (a bullet typed by hand is removed, so it is not shown twice)."""
    return [p for p in (re.sub(r"^\s*[•\-\*·]\s*", "", ln).strip() for ln in (text or "").splitlines()) if p]


def exec_points(text):
    """Execution task -> separate points. New line, ';' or ' & ' starts a new point (old one-line plans split too)."""
    out = []
    for ln in (text or "").splitlines():
        for part in re.split(r"\s*;\s*|\s+&\s+", ln):
            part = re.sub(r"^\s*(?:[•\-\*·]|\d+[.)])\s*", "", part).strip()
            if part:
                out.append(part)
    return out


def split_exec_client(grp):
    """Execution client text -> (name, ID). 'Junti (sppa1047)' / 'Nageswari ( 1026)' / '1016' (only an ID) / 'Suresh'."""
    grp = re.sub(r"\s+", " ", grp or "").strip()
    name, cid = split_client_id(grp)
    if not cid and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-/]*", grp) and any(c.isdigit() for c in grp):
        return "", grp
    return name, cid


def dual_cells(it, tab):
    """The cells of one Follow-up / Mutual fund row, in order: key, label, plain text, tooltip, colour."""
    done = bool(it["done_at"])
    ttl, rsn = split_reason(it)
    r_cat, _, r_why = (rsn or "").partition(" → ")
    why = r_why or r_cat
    grp = re.sub(r"\s+", " ", it["grp"] or "").strip()
    C = lambda key, label, text, tip="", color="", fv=None: dict(key=key, label=label, text=text or "", tip=tip, color=color,
                                                                  fv=(text if fv is None else fv) or "")
    if tab == "work":
        cells = [C("client", "Project", grp), C("task", "Points", "\n".join(work_points(it["title"]))),
                 C("kind", "Type", it["kind"] or "")]
    elif tab == "mf":
        cname, cid = split_client_id(grp)
        m2 = re.match(r"^(.*) · (₹[\d,]+)$", ttl)
        fund, amt = (m2.group(1), m2.group(2)) if m2 else (ttl, "")
        cells = [C("client", "Client", cname), C("id", "ID", cid), C("fund", "Fund", fund), C("amount", "Amount", amt),
                 C("reason", "Reason", why, f"{r_cat} → {r_why}" if r_why else "")]
    elif tab == "exec":
        cname, cid = split_exec_client(grp)
        cells = [C("client", "Client", cname), C("id", "ID", cid),
                 C("task", "Task", "\n".join(exec_points(ttl)), fv=ttl),
                 C("reason", "Confirmation", why or "Need to discuss", "", EX_CONF_COL.get(why or "Need to discuss", "")),
                 C("freq", "Frequency", it["freq"] or "", "Order placed daily or weekly", EX_FREQ_COL.get(it["freq"], ""))]
    else:
        cells = [C("client", "Client", grp), C("task", "Task", ttl),
                 C("reason", "Reason", why, f"{r_cat} → {r_why}" if r_why else "")]
    pc = {"p1": "#dc2626", "p2": "#c2410c", "p3": "#16a34a"}.get(it["status"], "#6b7280")
    if tab == "work":
        pc = {"incomplete": "#c2410c", "future": "#6b7280"}.get(it["status"], "#6b7280")
    pr_txt = LAB.get(it["status"], "")
    if tab == "work" and done:
        pr_txt, pc = "Completed", "#16a34a"
    cells.append(C("priority", "Plan" if tab == "work" else "Priority", pr_txt, color=pc))
    # Due is ALWAYS shown: Completed / Overdue / Due today / Due <date> / No due date
    today_d = today_ist()
    if done:
        d_txt, d_col, d_fv = "✅ Done " + datetime.fromisoformat(it["done_at"]).strftime("%d %b"), "#16a34a", "Completed"
        d_tip = "Completed " + fmt_dt(it["done_at"]) + (f" (was due {fmt_d(it['due'])})" if it["due"] else "")
    elif not it["due"]:
        d_txt, d_col, d_tip, d_fv = "— No due date", "#6b7280", "No due date set", "No due date"
    else:
        dd = date.fromisoformat(it["due"])
        d_tip = "Due " + fmt_d(it["due"])
        late_d = (today_d - dd).days
        if late_d > PAST_DUE_DAYS:
            d_txt, d_col, d_fv = f"🔴 Overdue {dd.strftime('%d %b')}", "#dc2626", "Overdue"
            d_tip += f" ({late_d} days late)"
        elif late_d > 0:
            d_txt, d_col, d_fv = f"🟠 Past due {dd.strftime('%d %b')}", "#ea580c", "Past due"
            d_tip += f" ({late_d} day(s) late)"
        elif late_d == 0:
            d_txt, d_col, d_fv = "🟡 Due today", "#b45309", "Due today"
        else:
            d_txt, d_col, d_fv = f"🟢 On track · {dd.strftime('%d %b')}", "#16a34a", "On track"
    cells.append(C("due", "Due", d_txt, d_tip, d_col, d_fv))
    # Days = how many days since the work was added (stops counting once it is completed)
    if it["added"]:
        end_d = datetime.fromisoformat(it["done_at"]).date() if done else today_d
        nd_ = max((end_d - date.fromisoformat(it["added"])).days, 0)
        d2_txt = "Today" if nd_ == 0 else (f"{nd_} day" + ("s" if nd_ != 1 else ""))
        d2_fv = "0-2 days" if nd_ <= 2 else ("3-7 days" if nd_ <= 7 else "8+ days")
    else:
        d2_txt, d2_fv = "—", ""
    cells.append(C("days", "Days", d2_txt, "Days since this work was added", "#6b7280", d2_fv))
    # POC = point of contact: the employee who is doing this work (only the admin can change it)
    cells.append(C("poc", "POC", it["owner"] or "", "Point of contact: who is doing this work"))
    sg = eff_stage(it)
    step = it["step"] or ""
    is_new = bool(it["added"]) and it["added"] == today_d.isoformat()
    stat_lbl, sc = ("Completed", "#16a34a") if done else (("New", "#2563eb") if is_new else ("Existing", "#6b7280"))
    tip = (step + (f" ({fmt_dt(it['step_at'])})" if it["step_at"] and step else "")) or LAB[sg]
    st_cell = C("status", "Status", "● " + stat_lbl, stat_lbl, sc, stat_lbl)
    fresh = ""
    if step and it["step_at"]:
        sd = datetime.fromisoformat(it["step_at"]).date()
        fresh = "today" if sd == today_d else "old:" + sd.strftime("%d %b")
    st_cell.update(stage=stat_lbl, step=step)
    cells.append(st_cell)
    # TODAY update = the step typed today; OLD updates = every earlier step with the day it was written
    today_step = step if fresh == "today" else ""
    u_cell = C("update", "Today update", today_step, "", "", "Updated today" if today_step else "Not updated today")
    cells.append(u_cell)
    hist = list(STEP_HIST.get(it["id"], []))
    if step and it["step_at"] and not any(h[1] == step for h in hist[:1]):
        hist.insert(0, (it["step_at"], step))                  # a step saved before history was recorded
    olds = [(ts, tx) for ts, tx in hist if datetime.fromisoformat(ts).date() != today_d][:3]
    o_txt = (datetime.fromisoformat(olds[0][0]).strftime("%d %b") + ": " + olds[0][1]) if olds else ""
    o_cell = C("old", "Old updates", o_txt, "", "", "")
    o_cell.update(olds=olds)
    cells.append(o_cell)
    return cells


COLMIN = {}   # per tab: the longest single word of each flexible column, so a word is never split
PAST_DUE_DAYS = 2      # 1..2 days after the due date = Past due, more than that = Overdue
FIXED_KEYS = ("days", "id", "amount", "priority", "due", "poc", "status", "freq", "kind")


def em_w(key, n):
    """Width (in em) for n characters of bold text; Due carries an emoji so it gets a little more."""
    if key in FIXED_KEYS:          # short columns keep their full width, so text never runs into the next column
        return n * 0.56 + 0.8 + (1.4 if key == "due" else 0)
    return n * 0.5 + 0.8


def hdr_need(label):
    """Width (em) the header title + its ⌄ arrow needs, so a title never runs into the next one."""
    return len(label) * 0.6 + 1.6


def calc_colw(tab, items):
    """One width per column = the longest text in that column over all rows shown (so rows line up, nothing is cut)."""
    if not items:
        return None
    all_cells = [dual_cells(it, tab) for it in items]
    out, mins = [], []
    for k in range(len(all_cells[0])):
        key = all_cells[0][k]["key"]
        lw = max((len(w) for c in all_cells for w in c[k]["text"].split()), default=0)
        need = hdr_need(all_cells[0][k]["label"])
        mins.append(0 if key in FIXED_KEYS else max(min(lw, 30) * 0.58 + 0.9, need))
        longest = max(len(c[k]["text"]) for c in all_cells)
        if tab == "work" and key == "task":
            longest = 48
        if tab == "exec" and key == "task":
            longest = 48
        if key == "update":
            longest = max(longest, 16)
        out.append(max(em_w(key, min(DUAL_CAP[key], max(longest, 4))), need))
        if tab in ("work", "exec") and key == "task":
            mins[-1] = 10          # wide enough to read the first point in the row
    COLMIN[tab] = mins
    return out


DUAL_WIDTHS = [0.02, 0.88, 0.02, 0.08]   # checkbox | the one-line row | count | action button


def dual_layout(widths_em, keys, mins=None):
    """Grid columns + font size shared by the header row and every work row, so they line up exactly."""
    mins = mins if mins and len(mins) == len(widths_em) else [0] * len(widths_em)
    tracks = [f"{w:.1f}em" if k in FIXED_KEYS else f"minmax({m:.1f}em,{w:.1f}fr)" for w, k, m in zip(widths_em, keys, mins)]
    gaps = (len(widths_em) - 1) * 8
    fs = f"font-size:.8rem;font-size:clamp(.74rem,calc((100cqw - {gaps}px) / {sum(widths_em) * 1.06:.1f}),.88rem)"
    return " ".join(tracks), fs


HF_KEYS = {"work": ["client", "kind", "priority", "due", "days", "poc", "status", "update"],
           "mf": ["client", "id", "fund", "amount", "reason", "priority", "due", "days", "poc", "status", "update"],
           "follow": ["client", "task", "reason", "priority", "due", "days", "poc", "status", "update"],
           "exec": ["client", "id", "task", "reason", "freq", "priority", "due", "days", "poc", "status", "update"]}
HF_ORDER = {"priority": ["Priority 1", "Priority 2", "Priority 3"], "freq": EX_FREQ,
            "due": ["Overdue", "Past due", "Due today", "On track", "No due date", "Completed"],
            "days": ["0-2 days", "3-7 days", "8+ days"],
            "status": ["New", "Existing", "Completed"],
            "update": ["Updated today", "Not updated today"]}


def hf_vals(it, tab):
    return {c["key"]: c["fv"] for c in dual_cells(it, tab)}


def apply_hfilters(tab, items):
    """Column filters from the header row: a work stays only if it matches the picks of EVERY filtered column."""
    out = items
    for k in HF_KEYS[tab]:
        sel = st.session_state.get(f"hf_{tab}_{k}") or []
        if sel:
            out = [r for r in out if hf_vals(r, tab).get(k, "") in sel]
    return out


def sync_hf(tab, k, opts):
    ss = st.session_state
    wk = f"hf_{tab}_{k}"
    ss[wk] = [o for o in opts if ss.get(f"{wk}__{o}")]
    ss[f"{wk}__All"] = bool(opts) and len(ss[wk]) == len(opts)     # keep the "All" box in step


def sync_all(tab, k, opts):
    """"All" ticked = every option ticked (open and completed works together); unticked = nothing ticked."""
    ss = st.session_state
    wk = f"hf_{tab}_{k}"
    on = bool(ss.get(f"{wk}__All"))
    ss[wk] = list(opts) if on else []
    for o in opts:
        ss[f"{wk}__{o}"] = on


def clear_hfilters(tab):
    for ck in [ck for ck in st.session_state.keys() if ck.startswith(f"hf_{tab}_") and "__" in ck]:
        st.session_state[ck] = False
    for k in HF_KEYS[tab]:
        st.session_state[f"hf_{tab}_{k}"] = []


def render_dual_header(tab, all_items):
    """Client | ID | Fund | ... written ONCE above the rows; every title is also a filter (click it)."""
    pool = [x for x in all_items if tab in LIGHT or x["grp"]]
    if tab not in DUAL or not pool:
        return
    ss = st.session_state
    cells = dual_cells(pool[0], tab)
    widths_em = COLW.get(tab)
    if not widths_em or len(widths_em) != len(cells):
        widths_em = [max(em_w(c["key"], min(DUAL_CAP[c["key"]], max(len(c["text"]), 22 if c["key"] == "update" else 4))), hdr_need(c["label"])) for c in cells]
    cols_css, fs = dual_layout(widths_em, [c["key"] for c in cells], COLMIN.get(tab) if COLW.get(tab) else None)
    kn = f"dhdr_{tab}"
    # the header columns use EXACTLY the same grid as the rows, so titles sit right above the data
    st.markdown(
        f"<style>.st-key-{kn}{{container-type:inline-size}}"
        f".st-key-{kn} [data-testid='stHorizontalBlock']{{display:grid!important;grid-template-columns:{cols_css};"
        f"column-gap:.5rem;align-items:center;{fs}}}"
        f".st-key-{kn} [data-testid='stColumn'],.st-key-{kn} [data-testid='column']"
        f"{{width:auto!important;min-width:0!important;flex:none!important}}"
        f".st-key-{kn} button{{padding:0!important;min-height:0!important;border:0!important;background:transparent!important;"
        f"box-shadow:none!important;width:auto!important}}"
        f".st-key-{kn} button p,.st-key-{kn} .dh{{font-size:.72em!important;font-weight:700!important;opacity:.7;"
        f"text-transform:uppercase;letter-spacing:.05em;white-space:nowrap;margin:0}}"
        f".st-key-{kn} button svg{{width:.9em;height:.9em}}</style>", unsafe_allow_html=True)
    vals = [hf_vals(x, tab) for x in pool]
    with st.columns(DUAL_WIDTHS, vertical_alignment="center")[1]:
        with st.container(key=kn):
            for col, c in zip(st.columns(len(cells)), cells):
                k = c["key"]
                if k not in HF_KEYS[tab]:
                    col.markdown(f"<div class='dh'>{c['label']}</div>", unsafe_allow_html=True)
                    continue
                present = {v[k] for v in vals if v.get(k)}
                order = None if (tab == "work" and k == "priority") else HF_ORDER.get(k)
                opts = [o for o in order if o in present] if order else sorted(present, key=str.lower)
                wk = f"hf_{tab}_{k}"
                ss[wk] = [v for v in ss.get(wk, []) if v in opts]
                with col.popover(c["label"] + (" ●" if ss[wk] else "")):
                    with st.container(key=f"hfpop_{tab}_{k}"):       # small tick list: click as many as you like
                        ca = f"{wk}__All"                                  # "All" in every filter
                        if ca not in ss:
                            ss[ca] = bool(opts) and len(ss[wk]) == len(opts)
                        st.checkbox("All", key=ca, on_change=sync_all, args=(tab, k, opts))
                        for o in opts:
                            ck = f"{wk}__{o}"
                            if ck not in ss:
                                ss[ck] = o in ss[wk]
                            st.checkbox(o, key=ck, on_change=sync_hf, args=(tab, k, opts))
    st.markdown(
        "<style>div[data-testid='stPopoverBody']:has([class*='st-key-hfpop_']){min-width:0!important;width:12rem!important;"
        "max-width:80vw;padding:.45rem .7rem!important}"
        "[class*='st-key-hfpop_']{gap:.05rem!important}"
        "[class*='st-key-hfpop_'] [data-testid='stCheckbox']{min-height:0!important;padding:0!important}"
        "[class*='st-key-hfpop_'] label{font-size:.85rem!important;margin:0!important}</style>", unsafe_allow_html=True)
    st.markdown(THIN_HR, unsafe_allow_html=True)


def render_item(it, tab, ncount=None):
    i = it["id"]
    done = bool(it["done_at"])
    late = (not done) and it["due"] and date.fromisoformat(it["due"]) < today_ist()
    widths = DUAL_WIDTHS if tab in DUAL else [0.05, 0.57, 0.08, 0.20]  # Mutual funds: wide, one-line row
    cs, c2, c4, c3 = st.columns(widths, vertical_alignment="center")
    ttl, rsn = split_reason(it)
    label = (f"**{it['grp']}** · " if it["grp"] else "") + ttl
    if it["kind"] and it["kind"] != "Project":
        label += f" _({it['kind']})_"
    grid_meta = False
    if tab in DUAL and (tab in LIGHT or it["grp"]):
        # Mutual funds / Follow-ups: ONE line per work, nothing wrapped, nothing hidden
        cells, widths_ch = dual_cells(it, tab), COLW.get(tab)
        if not widths_ch or len(widths_ch) != len(cells):
            widths_ch = [max(em_w(c["key"], min(DUAL_CAP[c["key"]], max(len(c["text"]), 22 if c["key"] == "update" else 4))), hdr_need(c["label"])) for c in cells]
        CELL = "font-weight:600;line-height:1.35;white-space:nowrap"
        CELL_WRAP = "font-weight:600;line-height:1.35;white-space:normal;overflow-wrap:normal;word-break:normal"
        deco = ""          # completed works look exactly like the others (no strike-through, no fading)
        out = ""
        for c in cells:
            inner = html.escape(c["text"] if c["key"] == "id" else cap1(c["text"])) if c["text"] else "—"
            if c["key"] == "status":
                inner = f"<span style='color:{c['color']};font-weight:800'>● {html.escape(c['stage'])}</span>"
                style = CELL_WRAP
            elif c["key"] == "task" and tab in ("work", "exec"):
                # one short line in the row; the full list opens below (arrow) and also shows on mouse hover
                pts = [cap1(pt) for pt in c["text"].split("\n") if pt]
                hover = "&#10;".join(f"• {html.escape(pt)}" for pt in pts)
                out += (f"<div class='ptcell' style='min-width:0' title='{hover}'><span class='ptar'>▶</span>"
                        f"<span class='pt1'>{html.escape(pts[0]) if pts else '—'}</span>"
                        f"<span class='ptn'>{len(pts)} point{'s' if len(pts) != 1 else ''}</span></div>")
                work_list = "".join(f"<li>{html.escape(pt)}</li>" for pt in pts)
                continue
            elif c["key"] == "update":
                inner = (f"<div style='font-weight:700;color:#15803d'>{html.escape(cap1(c['text']))}</div>" if c["text"] else "—")
                style = CELL_WRAP
            elif c["key"] == "old":
                inner = ("".join(f"<div style='font-weight:500;color:#6b7280;margin-bottom:2px'>"
                                 f"<b>{datetime.fromisoformat(ts).strftime('%d %b')}</b> · {html.escape(cap1(tx))}</div>"
                                 for ts, tx in c.get("olds", [])) or "—")
                style = CELL_WRAP
            elif c["key"] in ("client", "task", "fund", "reason"):
                style = CELL_WRAP + (f";color:{c['color']}" if c.get("color") else "")
            else:
                style = CELL + (f";color:{c['color']}" if c.get("color") else "")
            out += (f"<div style='min-width:0'><div style='{style}' title='{html.escape(c['tip'] or c['text']).replace(chr(10), '&#10;')}'>{inner}</div></div>")
        cols_css, fs = dual_layout(widths_ch, [c["key"] for c in cells], COLMIN.get(tab) if COLW.get(tab) else None)
        row_html = (f"<div style='display:grid;grid-template-columns:{cols_css};column-gap:.5rem;"
                    f"align-items:center;{fs};{deco}'>{out}</div>")
        if tab in ("work", "exec"):        # click the row / arrow: every point, one below the other, full width
            row_html = (f"<details class='ptrow'><summary>{row_html}</summary>"
                        f"<div class='ptbox'><ul>{work_list}</ul></div></details>")
        c2.markdown(f"<div style='container-type:inline-size;width:100%'>{row_html}</div>", unsafe_allow_html=True)
        grid_meta = True          # no extra "Completed 03 Dec, 11:42 AM · took 5 days" line under the row
    else:
        c2.markdown(f"~~{label}~~" if done else label)
    meta = when_text(it)
    if not done and it["status"] in LAB:
        badge = f":{STATUS_COL.get(it['status'], 'gray')}[**{LAB[it['status']]}**]"
        if tab in DUAL:
            stg = it["stage"] if it["stage"] in MF_STAGES else "new"
            badge += f" · :{STATUS_COL.get(stg, 'gray')}[**{LAB[stg]}**]"
        meta = badge + (" · " + meta if meta else "")
    if it["due"] and not done:
        if late:
            tag_txt = "🔴 Overdue, due "
        elif tab in DUAL and it["due"] == today_ist().isoformat():
            tag_txt = "🟡 In progress, due today · "
        else:
            tag_txt = "Due "
        meta += (" · " if meta else "") + tag_txt + fmt_d(it["due"])
    if not grid_meta:
        c2.caption(meta)
    if it["step"] and not grid_meta:
        # bright box: which status the work is in + the step taken
        stg_key = (it["stage"] if it["stage"] in MF_STAGES else "new") if tab in DUAL else it["status"]
        hexes = {"new": "#2563eb", "progress": "#7c3aed", "waiting": "#dc2626", "talk": "#ea580c",
                 "open": "#2563eb", "pending": "#ea580c", "placed": "#16a34a", "incomplete": "#ea580c", "future": "#6b7280"}
        colr = hexes.get(stg_key, "#6b7280")
        stat_lbl = html.escape(LAB.get(stg_key, ""))
        c2.markdown(
            f"<div style='border-left:5px solid {colr};background:{colr}22;border-radius:8px;"
            f"padding:8px 12px;margin:4px 0'>"
            f"<span style='background:{colr};color:#fff;border-radius:12px;padding:2px 10px;"
            f"font-size:0.78rem;font-weight:700'>{stat_lbl}</span> "
            f"<span style='font-weight:700'>📍 Step:</span> {html.escape(it['step'])}"
            + (f" <span style='opacity:.65;font-size:0.8rem'>· {fmt_dt(it['step_at'])}</span>" if it["step_at"] else "")
            + "</div>", unsafe_allow_html=True)
    m_open = st.session_state.get(f"mopen_{i}", False)
    notes = q("SELECT * FROM notes WHERE item_id=? ORDER BY id", (i,)) if (m_open or ncount is None) else []
    total_notes = len(notes) if ncount is None else ncount.get(i, 0)
    unread = max(total_notes - (it["seen_notes"] or 0), 0)
    if done:
        c3.button("↩ Reopen", key=f"reo_{i}", on_click=on_reopen, args=(i,), use_container_width=True)
    elif tab in DUAL:
        pass          # actions sit under the client name (below), nothing on the right
    else:
        c3.button("✔ Complete", key=f"cmp_{i}", on_click=on_complete, args=(i,), use_container_width=True,
                  help="Mark this work as completed")
    # one select box per task; the common buttons at the top act on the selected task
    if is_admin() and tab in DUAL and st.session_state.get(f"delmode_{tab}"):
        cs.checkbox("Delete", key=f"dsel_{i}", label_visibility="collapsed", help="Tick to delete this task")
    else:
        st.session_state[f"sel_{i}"] = (st.session_state.get("sel_item") == i)
        cs.checkbox("Select", key=f"sel_{i}", label_visibility="collapsed",
                    help="Select this task, then use the buttons at the top", on_change=on_select, args=(i,))
    if not is_admin():
        if unread and not done:       # a new note from the admin: visible until the employee has read it
            c4.button(f"💬 {unread}", key=f"rdn_{i}", on_click=on_msg_open, args=(i,), help="New note from admin: click to read")
    elif total_notes:
        c4.caption(f"💬 {total_notes}")
    if st.session_state.get("sel_item") == i and not done and ncount is not None and tab not in DUAL and not st.session_state.get(f"delmode_{tab}"):
        toolbar(tab, ncount, it)
    if tab in ("work", "exec") and file_counts().get(i):
        c4.caption(f"📎 {file_counts()[i]}")
    okey = f"open_{i}"
    is_open = (st.session_state.get(okey, False) and (is_admin() or tab not in DUAL)) or (
        tab in DUAL and is_admin() and not done and st.session_state.get("sel_item") == i
        and not st.session_state.get(f"delmode_{tab}"))
    ckey = f"cf_{i}"
    if is_admin() and st.session_state.get(ckey):
        w1, w2, w3 = st.columns([0.6, 0.2, 0.2], vertical_alignment="center")
        w1.warning("Delete this task?")
        w2.button("Yes, delete", key=f"rmy_{i}", type="primary", on_click=on_remove, args=(i,))
        w3.button("Cancel", key=f"rmn_{i}", on_click=lambda k=ckey: st.session_state.update({k: False}))
    if tab in DUAL and (not done or tab in ("work", "exec")) and st.session_state.get("sel_item") == i \
            and not st.session_state.get(f"delmode_{tab}"):
        with st.container(key=f"acts_{i}"):
            q0, q1, q2, q3, q4, q5, _q6 = st.columns([0.03, 0.085, 0.085, 0.085, 0.085, 0.06, 0.57],
                                                     vertical_alignment="center")
            if not done:
                if is_admin() or total_notes:        # employee only reads notes, admin also writes them
                    q1.button("💬 Notes", key=f"rowmsg_{i}", on_click=on_msg_toggle, args=(i,), use_container_width=True,
                              help="Notes for this work" if is_admin() else "Read the notes for this work")
                with q2.popover("🔄 Status", help="Type the step taken / mark completed", use_container_width=True):
                    row_step_box(i, it)
            if not done:
                with q3.popover("✏️ Edit", help="Edit this item (client, ID, fund, points, reason ...)", use_container_width=True):
                    item_edit_box(i, it, tab)
            if tab in ("work", "exec"):
                with q4.popover("📎 Excel", help="Upload / download Excel for this task", use_container_width=True):
                    task_files_box(i)
                with q5.popover("✉️", help="Mail all files of this task", use_container_width=True):
                    mail_task_box(i)
    if is_open and tab in DUAL:
        # small admin panel under the ticked work: Due date | Priority | POC (no Added date, no Reason)
        names = [r["name"] for r in q("SELECT name FROM employees ORDER BY name")]
        pris = CFG[tab]["statuses"]
        with st.container(key=f"det_{i}"):
            e1, e2, e3, _sp = st.columns([0.9, 0.8, 0.8, 1.6])
            e1.date_input("Due date", value=date.fromisoformat(it["due"]) if it["due"] else None,
                          key=f"du_{i}", on_change=on_date, args=(i, "due", f"du_{i}"))
            e2.selectbox("Plan" if tab == "work" else "Priority", pris, index=pris.index(it["status"]) if it["status"] in pris else 0,
                         format_func=LAB.get, key=f"pr_{i}", on_change=on_priority, args=(i, f"pr_{i}"))
            if len(names) > 1:
                e3.selectbox("POC", names, index=names.index(it["owner"]) if it["owner"] in names else 0,
                             key=f"ow_{i}", on_change=on_owner, args=(i, f"ow_{i}"))
    elif is_open:
        if rsn:
            cat_, _, rr_ = rsn.partition(" → ")
            st.markdown(f"🏷 **Reason:** {cat_ + ' → ' if rr_ else ''}{rr_ or cat_}")
        d1, d2 = st.columns(2)
        d1.date_input("Added date", value=date.fromisoformat(it["added"]) if it["added"] else None,
                      key=f"ad_{i}", on_change=on_date, args=(i, "added", f"ad_{i}"))
        d2.date_input("Due date", value=date.fromisoformat(it["due"]) if it["due"] else None,
                      key=f"du_{i}", on_change=on_date, args=(i, "due", f"du_{i}"))
        names = [r["name"] for r in q("SELECT name FROM employees ORDER BY name")]
        p_col, o_col = st.columns(2) if tab in DUAL else (None, st)
        if tab in DUAL:
            pris = CFG[tab]["statuses"]
            p_col.selectbox("Priority", pris, index=pris.index(it["status"]) if it["status"] in pris else 0,
                            format_func=LAB.get, key=f"pr_{i}", on_change=on_priority, args=(i, f"pr_{i}"))
        if is_admin() and len(names) > 1:
            o_col.selectbox("POC: who does this work (admin only)", names, index=names.index(it["owner"]) if it["owner"] in names else 0,
                            key=f"ow_{i}", on_change=on_owner, args=(i, f"ow_{i}"))
    if m_open:
        if notes:
            st.markdown(f"📝 _{fmt_dt(notes[-1]['ts'])}_ — {notes[-1]['text']}")
            if len(notes) > 1:
                with st.expander(f"Older notes ({len(notes) - 1})"):
                    for n in reversed(notes[:-1]):
                        st.markdown(f"- _{fmt_dt(n['ts'])}_ — {n['text']}")
        else:
            st.caption("No notes yet.")
        if is_admin():
            st.text_input("Add note: what did you do?", key=f"nt_{i}", on_change=on_note, args=(i, f"nt_{i}"))


MF_ROW_KEYS = ("mf_fund_", "mf_cat_", "mf_reason_", "mf_other_", "mf_amount_")


def _mf_reset():
    ss = st.session_state
    for k in list(ss.keys()):
        if k.startswith(MF_ROW_KEYS):
            del ss[k]
    ss["mf_rows"] = 1
    ss["mf_client"] = ""
    ss["mf_status"] = "p1"
    ss["mf_added"] = today_ist()
    ss["mf_due"] = None


def on_mf_more():
    st.session_state["mf_rows"] = st.session_state.get("mf_rows", 1) + 1


def on_mf_less():
    ss = st.session_state
    n = ss.get("mf_rows", 1)
    if n > 1:
        for k in list(ss.keys()):
            if k.startswith(MF_ROW_KEYS) and k.endswith(f"_{n - 1}"):
                del ss[k]
        ss["mf_rows"] = n - 1


def on_mf_add():
    ss = st.session_state
    titles = []
    for n in range(ss.get("mf_rows", 1)):
        fund = ss.get(f"mf_fund_{n}", "").strip()
        cat = ss.get(f"mf_cat_{n}", "(select)")
        reason = ss.get(f"mf_reason_{n}", "(select)")
        amount = ss.get(f"mf_amount_{n}") or 0
        tag = f"Fund {n + 1}: "
        if not fund:
            ss["mf_err"] = tag + "Type the fund name."
            return
        if amount <= 0:
            ss["mf_err"] = tag + "Type the amount."
            return
        if cat == "(select)":
            ss["mf_err"] = tag + "Select a reason category."
            return
        amt = f"₹{amount:,.0f}" if float(amount).is_integer() else f"₹{amount:,.2f}"
        if cat == MF_OTHERS:
            detail = ss.get(f"mf_other_{n}", "").strip()
            if not detail:
                ss["mf_err"] = tag + "For Others, type the issue."
                return
            titles.append((f"{fund} · {amt}", f"Others → {detail}"))
        else:
            if reason == "(select)":
                ss["mf_err"] = tag + "Select a specific reason."
                return
            titles.append((f"{fund} · {amt}", f"{cat} → {reason}"))
    client = ss.get("mf_client", "").strip()
    for t, rs in titles:
        add_item("mf", client, t, None, ss["mf_status"], ss["mf_added"], ss.get("mf_due"), rs)
    ss.pop("mf_err", None)
    _mf_reset()
    ss["mf_show"] = False
    st.toast(f"{len(titles)} fund item{'s' if len(titles) > 1 else ''} added")


def mf_add_form(btn=None):
    """Add box for Mutual funds: one client, one or more funds. No st.form, so the reason list follows the category."""
    ss = st.session_state
    ss.setdefault("mf_show", False)

    def toggle():
        ss["mf_show"] = not ss["mf_show"]
        ss.pop("mf_err", None)

    (btn or st).button("✖ Close" if ss["mf_show"] else "➕ Add item", key="mf_toggle", on_click=toggle)
    if not ss["mf_show"]:
        return
    if "mf_rows" not in ss:
        _mf_reset()
    with st.container(border=True):
        st.text_input("Client", key="mf_client")
        rows = ss["mf_rows"]
        for n in range(rows):
            with st.container(border=True):
                if rows > 1:
                    st.caption(f"Fund {n + 1}")
                a, b = st.columns([3, 1])
                a.text_input("Fund name", key=f"mf_fund_{n}", placeholder="e.g. HDFC Flexi Cap Fund")
                b.number_input("Amount (₹)", min_value=0.0, step=500.0, format="%g", key=f"mf_amount_{n}")
                c1, c2 = st.columns(2)
                c1.selectbox("Reason category", ["(select)"] + list(MF_REASONS), key=f"mf_cat_{n}")
                cat = ss.get(f"mf_cat_{n}", "(select)")
                if cat == MF_OTHERS:
                    c2.text_input("Issue (type here)", key=f"mf_other_{n}", placeholder="Type the issue")
                elif cat != "(select)":
                    reasons = MF_REASONS[cat]
                    names = [r for r, _ in reasons]
                    if ss.get(f"mf_reason_{n}") not in names:
                        ss[f"mf_reason_{n}"] = "(select)"
                    c2.selectbox("Specific reason", ["(select)"] + names, key=f"mf_reason_{n}")
                    exp = dict(reasons).get(ss[f"mf_reason_{n}"])
                    if exp:
                        c2.caption(exp)
                else:
                    c2.selectbox("Specific reason", ["(select category first)"], key=f"mf_rd_{n}", disabled=True)
        m1, m2, _ = st.columns([1.3, 1.5, 4])
        m1.button("➕ Add another fund", key="mf_more", on_click=on_mf_more)
        if rows > 1:
            m2.button("➖ Remove last fund", key="mf_less", on_click=on_mf_less)
        d = st.columns(3)
        d[0].selectbox("Status", CFG["mf"]["statuses"], format_func=LAB.get, key="mf_status")
        d[1].date_input("Added date", key="mf_added")
        d[2].date_input("Due date (optional)", key="mf_due")
        st.button("Add", type="primary", key="mf_add_btn", on_click=on_mf_add)
        if ss.get("mf_err"):
            st.error(ss["mf_err"])


MULTI_TABS = ("follow", "exec")

# Follow-ups: category -> reasons. Edit these lists to change the dropdown.
# "Angel One task" and "Others" have no list: the reason is typed.
FU_TYPED = ("Angel One task", "Others")
FU_REASONS = {
    "Account opening": ["KYC pending", "Documents pending", "E-sign pending", "Bank / nominee details pending",
                        "Account not activated yet"],
    "Execution": ["Order not placed", "Funds not added", "Waiting for client confirmation", "Price / limit not reached"],
    "Business manager side": ["Waiting for manager approval", "Query raised to manager", "Manager to call client",
                              "Plan / brokerage change request"],
    "Angel One task": [],
    "Others": [],
}
# Execution has no Reason: it has a Confirmation instead (saved in the reason column as "Confirmation → ...")
EX_CONF = ["Need to discuss", "Waiting for client confirmation", "Confirmed"]
EX_CONF_COL = {"Need to discuss": "#c2410c", "Waiting for client confirmation": "#dc2626", "Confirmed": "#16a34a"}
CONF_PREFIX = "Confirmation → "


FU_ROW_KEYS = ("_task_", "_cat_", "_reason_", "_other_", "_conf_", "_freq_")


def _mt_reset(tab):
    ss = st.session_state
    for k in list(ss.keys()):
        if any(k.startswith(f"{tab}{p}") for p in FU_ROW_KEYS):
            del ss[k]
    ss[f"{tab}_rows"] = 1
    ss[f"{tab}_client"] = ""
    ss[f"{tab}_cid"] = ""
    ss[f"{tab}_status"] = "p1"
    ss[f"{tab}_added"] = today_ist()
    ss[f"{tab}_due"] = None


def on_mt_more(tab):
    st.session_state[f"{tab}_rows"] = st.session_state.get(f"{tab}_rows", 1) + 1


def on_mt_less(tab):
    ss = st.session_state
    n = ss.get(f"{tab}_rows", 1)
    if n > 1:
        for p in FU_ROW_KEYS:
            ss.pop(f"{tab}{p}{n - 1}", None)
        ss[f"{tab}_rows"] = n - 1


def on_mt_add(tab):
    ss = st.session_state
    tasks = []
    for n in range(ss.get(f"{tab}_rows", 1)):
        tag = f"Task {n + 1}: "
        task = ss.get(f"{tab}_task_{n}", "").strip()
        cat = ss.get(f"{tab}_cat_{n}", "(select)")
        if not task:
            ss[f"{tab}_err"] = tag + "Type the task / plan."
            return
        if tab == "exec":
            tasks.append((task, CONF_PREFIX + ss.get(f"{tab}_conf_{n}", EX_CONF[0]), ss.get(f"{tab}_freq_{n}", EX_FREQ[0])))
            continue
        if cat == "(select)":
            ss[f"{tab}_err"] = tag + "Select a category."
            return
        if cat in FU_TYPED:
            reason = ss.get(f"{tab}_other_{n}", "").strip()
            if not reason:
                ss[f"{tab}_err"] = tag + f"Type the reason for {cat}."
                return
        else:
            reason = ss.get(f"{tab}_reason_{n}", "(select)")
            if reason == "(select)":
                ss[f"{tab}_err"] = tag + "Select a reason."
                return
        tasks.append((task, f"{cat} → {reason}", None))
    client = ss.get(f"{tab}_client", "").strip()
    if tab == "exec":
        cid = ss.get(f"{tab}_cid", "").strip()
        client = f"{client} ({cid})" if client and cid else (client or cid)
    for t, rs, fq in tasks:
        add_item(tab, client, t, None, ss[f"{tab}_status"], ss[f"{tab}_added"], ss.get(f"{tab}_due"), rs, fq)
    ss.pop(f"{tab}_err", None)
    _mt_reset(tab)
    ss[f"{tab}_show"] = False
    st.toast(f"{len(tasks)} task{'s' if len(tasks) > 1 else ''} added")


def multi_add_form(tab, btn=None):
    """Add box with one client and many tasks. A Streamlit widget form can't grow rows, so plain widgets are used."""
    ss = st.session_state
    cfg = CFG[tab]
    ss.setdefault(f"{tab}_show", False)

    def toggle():
        ss[f"{tab}_show"] = not ss[f"{tab}_show"]
        ss.pop(f"{tab}_err", None)

    (btn or st).button("✖ Close" if ss[f"{tab}_show"] else "➕ Add item", key=f"{tab}_toggle", on_click=toggle)
    if not ss[f"{tab}_show"]:
        return
    if f"{tab}_rows" not in ss:
        _mt_reset(tab)
    with st.container(border=True):
        if tab == "exec":
            e1, e2 = st.columns([3, 1])
            e1.text_input("Client name", key=f"{tab}_client")
            e2.text_input("Client ID", key=f"{tab}_cid", placeholder="e.g. 1026")
        else:
            st.text_input(cfg["tag"], key=f"{tab}_client")
        rows = ss[f"{tab}_rows"]
        for n in range(rows):
            with st.container(border=True):
                if tab == "exec":
                    st.text_area((f"Task / plan {n + 1}" if rows > 1 else "Task / plan") + " (one point per line)",
                                 key=f"{tab}_task_{n}", height=110,
                                 placeholder="Buy silverbees daily 10k\nReminder when nifty above cloud\nCreate HDFC bank SIP")
                else:
                    st.text_input(f"Task / plan {n + 1}" if rows > 1 else "Task / plan", key=f"{tab}_task_{n}", placeholder=cfg["ph"])
                c1, c2 = st.columns(2)
                if tab == "exec":
                    c1.selectbox("Confirmation", EX_CONF, key=f"{tab}_conf_{n}")
                    c2.selectbox("Order frequency", EX_FREQ, key=f"{tab}_freq_{n}")
                    continue
                c1.selectbox("Category", ["(select)"] + list(FU_REASONS), key=f"{tab}_cat_{n}")
                cat = ss.get(f"{tab}_cat_{n}", "(select)")
                if cat in FU_TYPED:
                    c2.text_input("Reason (type here)", key=f"{tab}_other_{n}", placeholder="Type the reason")
                elif cat != "(select)":
                    names = FU_REASONS[cat]
                    if ss.get(f"{tab}_reason_{n}") not in names:
                        ss[f"{tab}_reason_{n}"] = "(select)"
                    c2.selectbox("Reason", ["(select)"] + names, key=f"{tab}_reason_{n}")
                else:
                    c2.selectbox("Reason", ["(select category first)"], key=f"{tab}_rd_{n}", disabled=True)
        m1, m2, _ = st.columns([1.3, 1.5, 4])
        m1.button("➕ Add another task", key=f"{tab}_more", on_click=on_mt_more, args=(tab,))
        if rows > 1:
            m2.button("➖ Remove last task", key=f"{tab}_less", on_click=on_mt_less, args=(tab,))
        d = st.columns(3)
        d[0].selectbox("Priority", cfg["statuses"], format_func=LAB.get, key=f"{tab}_status")
        d[1].date_input("Added date", key=f"{tab}_added")
        d[2].date_input("Due date (optional)", key=f"{tab}_due")
        st.button("Add", type="primary", key=f"{tab}_add_btn", on_click=on_mt_add, args=(tab,))
        if ss.get(f"{tab}_err"):
            st.error(ss[f"{tab}_err"])


def reason_filter(tab, rows, hist, c1, c2, extra=None):
    """Pick a reason category (and then a reason) next to the Add item button; only those works are listed."""
    ss = st.session_state

    def parts(r):
        cat, _, rr = (split_reason(r)[1] or "").partition(" → ")
        return cat, rr

    cfg_cats = list(MF_REASONS if tab == "mf" else FU_REASONS)
    found = {parts(r)[0] for r in rows + hist if parts(r)[0]}
    extra = extra or {}
    cats = ["All"] + [k for k in extra if k != "All"] + cfg_cats + sorted(found - set(cfg_cats))
    ck, rk = f"rc_{tab}", f"rr_{tab}"
    if ss.get(ck) not in cats:
        ss[ck] = "All"
    n_open = {c: sum(1 for r in rows if parts(r)[0] == c) for c in cats if c != "All" and c not in extra}
    pick = c1.selectbox("Filter" if extra else "Reason category", cats, key=ck,
                        format_func=lambda c: extra.get(c) or ("All categories" if c == "All" else f"{c} ({n_open.get(c, 0)})"))
    pr = "All"
    if pick != "All" and pick not in extra:
        opts = ["All"] + sorted({parts(r)[1] for r in rows + hist if parts(r)[0] == pick and parts(r)[1]})
        if ss.get(rk) not in opts:
            ss[rk] = "All"
        pr = c2.selectbox("Reason", opts, key=rk, format_func=lambda z: "All reasons" if z == "All" else z)
    ok = lambda r: pick == "All" or pick in extra or (parts(r)[0] == pick and (pr == "All" or parts(r)[1] == pr))
    return [r for r in rows if ok(r)], [r for r in hist if ok(r)]


# ---------- Execution: Excel files attached to a task (anyone can upload / download) ----------
XL_TYPES = ["xlsx", "xls", "xlsm"]
XL_MAX_MB = 10
XL_MIME = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
           "xls": "application/vnd.ms-excel",
           "xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12"}


@st.cache_resource
def _files_table():
    id_type, blob = ("SERIAL PRIMARY KEY", "BYTEA") if DB_URL else ("INTEGER PRIMARY KEY AUTOINCREMENT", "BLOB")
    x(f"CREATE TABLE IF NOT EXISTS task_files(id {id_type}, item_id INTEGER, name TEXT, data {blob}, owner TEXT, ts TEXT)")
    return True


def file_counts():
    _files_table()
    return {r["item_id"]: r["n"] for r in q("SELECT item_id, COUNT(*) n FROM task_files GROUP BY item_id")}


def on_xl_upload(i, key):
    ss = st.session_state
    f = ss.get(key)
    if f is None:
        return
    data = f.getvalue()
    if len(data) > XL_MAX_MB * 1024 * 1024:
        ss[f"xl_msg_{i}"] = ("error", f"File is too large. Upload a file under {XL_MAX_MB} MB.")
    else:
        it = get(i)
        x("INSERT INTO task_files(item_id,name,data,owner,ts) VALUES(?,?,?,?,?)", (i, f.name, data, emp(), now()))
        log(it["tab"], it["title"], "File uploaded", f.name, i)
        ss[f"xl_msg_{i}"] = ("success", f"✅ {f.name} uploaded.")
    ss[f"xl_gen_{i}"] = ss.get(f"xl_gen_{i}", 0) + 1      # fresh empty upload box


def on_xl_delete(i, fid, name):
    it = get(i)
    x("DELETE FROM task_files WHERE id=?", (fid,))
    log(it["tab"], it["title"], "File removed", name, i)


MAIL_ADMIN_ONLY = True      # False = anyone who opens the app can send mail from your Gmail


def _secret(name):
    v = os.environ.get(name)
    if not v:
        try:
            v = st.secrets.get(name)
        except Exception:
            v = None
    return str(v).strip() if v else None


def send_file_mail(to_list, subject, body, files):
    """files = [(file name, bytes), ...] - all of them go in one mail."""
    user, pw = _secret("GMAIL_USER"), _secret("GMAIL_APP_PASSWORD")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = user, ", ".join(to_list), subject
    msg.set_content(body or "Please find the attached file.")
    for name, data in files:
        mime = XL_MIME.get(name.rsplit(".", 1)[-1].lower(), "application/octet-stream")
        msg.add_attachment(data, maintype=mime.split("/")[0], subtype=mime.split("/")[1], filename=name)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(user, pw.replace(" ", ""))
        server.send_message(msg)


def mail_task_box(i):
    """✉️ beside 📎 Excel: one mail with every file uploaded to this task."""
    files = q("SELECT name, data FROM task_files WHERE item_id=? ORDER BY id", (i,))
    if not files:
        st.caption("Upload a file in 📎 Excel first.")
        return
    if MAIL_ADMIN_ONLY and not is_admin():
        st.caption("Log in as admin (sidebar) to send mail.")
        return
    if not (_secret("GMAIL_USER") and _secret("GMAIL_APP_PASSWORD")):
        st.caption("Add GMAIL_USER and GMAIL_APP_PASSWORD in Streamlit Secrets to send mail.")
        return
    it = get(i)
    names = [r["name"] for r in files]
    st.caption(f"Files to be attached ({len(names)}): " + ", ".join(names))
    with st.form(f"mail_{i}"):
        to = st.text_input("To (email address; separate several with commas)")
        subject = st.text_input("Subject", value=(it["grp"] or "").strip() or names[0])
        body = st.text_area("Message", value="Hi,\n\nPlease find the attached files.\n\nThanks", height=120)
        if st.form_submit_button("📤 Send", type="primary"):
            to_list = [t.strip() for t in re.split(r"[,;]", to) if t.strip()]
            if not to_list or not all(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", t) for t in to_list):
                st.error("Type a valid email address.")
                return
            payload = [(r["name"], bytes(r["data"])) for r in files]
            if sum(len(d) for _, d in payload) > 18 * 1024 * 1024:
                st.error("The files total more than 18 MB, too large to send by Gmail.")
                return
            try:
                send_file_mail(to_list, subject, body, payload)
            except Exception as e:
                st.error(f"Mail not sent: {e}")
                return
            log(it["tab"], it["title"], "Files mailed", f"{', '.join(names)} → {', '.join(to_list)}", i)
            st.success(f"✅ {len(names)} file(s) mailed to {', '.join(to_list)}")


def task_files_box(i):
    """Inside the 📎 Excel button of the ticked task: upload a file, download the files of this task."""
    ss = st.session_state
    key = f"xl_up_{i}_{ss.get(f'xl_gen_{i}', 0)}"
    st.file_uploader("Upload Excel file", type=XL_TYPES, key=key, on_change=on_xl_upload, args=(i, key))
    msg = ss.pop(f"xl_msg_{i}", None)
    if msg:
        getattr(st, msg[0])(msg[1])
    files = q("SELECT id, name, data, owner, ts FROM task_files WHERE item_id=? ORDER BY id DESC", (i,))
    if not files:
        st.caption("No files uploaded for this task yet.")
    for r in files:
        name = r["name"]
        a, b = st.columns([0.84, 0.16], vertical_alignment="center")
        a.download_button(f"⬇ {name}", bytes(r["data"]), file_name=name, key=f"xl_dl_{r['id']}",
                          mime=XL_MIME.get(name.rsplit(".", 1)[-1].lower()), use_container_width=True,
                          help=f"{r['owner']} · {fmt_dt(r['ts'])}")
        ask = f"xl_ask_{r['id']}"
        b.button("🗑", key=f"xl_rm_{r['id']}", on_click=toggle_key, args=(ask,), use_container_width=True,
                 help="Delete this file")
        if ss.get(ask):
            st.warning(f"Delete {name}?")
            y, n = st.columns(2)
            y.button("Yes, delete", key=f"xl_yes_{r['id']}", type="primary", on_click=on_xl_delete,
                     args=(i, r["id"], name), use_container_width=True)
            n.button("Cancel", key=f"xl_no_{r['id']}", on_click=toggle_key, args=(ask,), use_container_width=True)


def on_points_save(i):
    pts = work_points(st.session_state.get(f"pts_{i}", ""))
    if not pts:
        return
    it = get(i)
    new = "\n".join(cap1(p) for p in pts)
    if new != it["title"]:
        x("UPDATE items SET title=? WHERE id=?", (new, i))
        log(it["tab"], new, "Points updated", new, i)
    st.session_state.pop(f"pts_{i}", None)


def _ed_clean(t):
    return re.sub(r"\s+", " ", t or "").strip()


def on_item_edit(i):
    """✏️ Edit (all tabs): client / ID / fund / amount / reason / points, saved back into the same row."""
    ss = st.session_state
    it = get(i)
    tab = it["tab"]
    g = lambda k, d="": ss.get(f"ed_{i}_{k}", d)
    grp, title, kind, reason = it["grp"] or "", it["title"], it["kind"], it["reason"]
    err = None
    if tab in ("work", "exec"):
        pts = work_points(g("pts"))
        if not pts:
            err = "Type at least one point."
        title = "\n".join(cap1(pt) for pt in pts)
    if tab == "work":
        grp, kind = _ed_clean(g("name")), g("kind", kind)
    elif tab in ("exec", "mf"):
        name, cid = _ed_clean(g("name")), _ed_clean(g("cid"))
        grp = f"{name} ({cid})" if name and cid else (name or cid)
    elif tab == "follow":
        grp, title = _ed_clean(g("name")), _ed_clean(g("task"))
        if not title:
            err = "Type the task."
    if tab == "mf" and not err:
        fund, amount = _ed_clean(g("fund")), g("amount", 0) or 0
        if not fund:
            err = "Type the fund name."
        else:
            amt = f"₹{amount:,.0f}" if float(amount).is_integer() else f"₹{amount:,.2f}"
            title = f"{fund} · {amt}" if amount > 0 else fund
    if tab in ("mf", "follow") and not err:
        cat = g("cat", "(select)")
        typed = (cat == MF_OTHERS) if tab == "mf" else (cat in FU_TYPED)
        if cat == "(select)":
            err = "Select a category."
        elif typed:
            why = _ed_clean(g("other"))
            err = None if why else f"Type the reason for {cat}."
        else:
            why = g("reason", "(select)")
            err = "Select a reason." if why == "(select)" else None
        if not err:
            reason = f"{cat} → {why}"
    if err:
        ss["ed_err"] = (i, err)
        return
    ss.pop("ed_err", None)
    if (grp, title, kind, reason) != (it["grp"] or "", it["title"], it["kind"], it["reason"]):
        x("UPDATE items SET grp=?, title=?, kind=?, reason=? WHERE id=?", (grp, title, kind, reason, i))
        log(tab, title, "Edited", f"{grp}: " + title.replace("\n", "; ") + (f" | {reason}" if reason else ""), i)
    for k in [k for k in ss.keys() if k.startswith(f"ed_{i}_")]:
        del ss[k]


def item_edit_box(i, it, tab):
    """Content of the ✏️ Edit popover. Fields depend on the tab."""
    ss = st.session_state
    K = lambda k: f"ed_{i}_{k}"
    ttl, rsn = split_reason(it)
    cat0, _, why0 = (rsn or "").partition(" → ")
    if not why0:
        cat0, why0 = (cat0 if rsn and " → " not in rsn else ""), ""
    d = {}
    if tab == "work":
        d = dict(name=_ed_clean(it["grp"]), kind=it["kind"] or "Project", pts="\n".join(work_points(it["title"])))
    elif tab == "exec":
        n_, c_ = split_exec_client(it["grp"])
        d = dict(name=n_, cid=c_, pts="\n".join(exec_points(it["title"])))
    elif tab == "mf":
        n_, c_ = split_client_id(it["grp"])
        m = re.match(r"^(.*) · ₹([\d,]+(?:\.\d+)?)$", ttl)
        d = dict(name=n_, cid=c_, fund=m.group(1) if m else ttl, amount=float(m.group(2).replace(",", "")) if m else 0.0)
    elif tab == "follow":
        d = dict(name=_ed_clean(it["grp"]), task=ttl)
    if tab in ("mf", "follow"):
        cats = list(MF_REASONS) if tab == "mf" else list(FU_REASONS)
        if cat0 and cat0 not in cats:
            cats.append(cat0)
        d.update(cat=cat0 if cat0 in cats else "(select)", reason=why0, other=why0)
    for k, v in d.items():
        ss.setdefault(K(k), v)

    if tab == "work":
        e1, e2 = st.columns([3, 1.2])
        e1.text_input("Project / skill name", key=K("name"))
        kinds = ["Project", "Skill", "Work"]
        if ss[K("kind")] not in kinds:
            kinds.append(ss[K("kind")])
        e2.selectbox("Type", kinds, key=K("kind"))
    elif tab in ("exec", "mf"):
        e1, e2 = st.columns([3, 1.4])
        e1.text_input("Client name", key=K("name"))
        e2.text_input("Client ID", key=K("cid"))
    elif tab == "follow":
        st.text_input("Client (optional)", key=K("name"))
        st.text_input("Task", key=K("task"))
    if tab in ("work", "exec"):
        st.text_area("Points (one point per line)", key=K("pts"), height=180)
    if tab == "mf":
        f1, f2 = st.columns([3, 1.4])
        f1.text_input("Fund", key=K("fund"))
        f2.number_input("Amount (₹)", min_value=0.0, step=500.0, key=K("amount"))
    if tab in ("mf", "follow"):
        st.selectbox("Category", ["(select)"] + cats_for(tab, ss[K("cat")]), key=K("cat"))
        cat = ss[K("cat")]
        if (tab == "mf" and cat == MF_OTHERS) or (tab == "follow" and cat in FU_TYPED):
            st.text_input("Reason (type here)", key=K("other"))
        elif cat != "(select)":
            names = [r[0] for r in MF_REASONS[cat]] if tab == "mf" and cat in MF_REASONS else list(FU_REASONS.get(cat, []))
            if why0 and why0 not in names and ss.get(K("reason")) == why0:
                names.append(why0)
            if ss.get(K("reason")) not in names:
                ss[K("reason")] = "(select)"
            st.selectbox("Reason", ["(select)"] + names, key=K("reason"))
    st.button("💾 Save", key=f"ed_save_{i}", type="primary", on_click=on_item_edit, args=(i,))
    if ss.get("ed_err") and ss["ed_err"][0] == i:
        st.error(ss["ed_err"][1])


def cats_for(tab, cur):
    cats = list(MF_REASONS) if tab == "mf" else list(FU_REASONS)
    if cur and cur != "(select)" and cur not in cats:
        cats.append(cur)
    return cats


def on_work_add():
    ss = st.session_state
    pts = work_points(ss.get("work_points", ""))
    if not pts:
        ss["work_err"] = "Type at least one point."
        return
    add_item("work", ss.get("work_project", "").strip(), "\n".join(cap1(p) for p in pts), ss["work_kind"],
             ss["work_status"], ss["work_added"], ss.get("work_due"))
    for k in ("work_project", "work_points", "work_kind", "work_status", "work_added", "work_due", "work_err"):
        ss.pop(k, None)
    ss["work_show"] = False
    st.toast("Work added")


def work_add_form(btn=None):
    """Work plan add box: one project with many points (Enter = next point, like a Word list)."""
    ss = st.session_state
    ss.setdefault("work_show", False)

    def toggle():
        ss["work_show"] = not ss["work_show"]
        ss.pop("work_err", None)

    (btn or st).button("✖ Close" if ss["work_show"] else "➕ Add item", key="work_toggle", on_click=toggle)
    if not ss["work_show"]:
        return
    with st.container(border=True):
        st.text_input(CFG["work"]["tag"], key="work_project")
        st.text_area("Points (one per line, press Enter for the next point)", key="work_points", height=160,
                     placeholder="Compare SMA and Cloud strategies\nPrepare the report\nSend it to the client")
        c = st.columns(4)
        c[0].selectbox("Status", CFG["work"]["statuses"], format_func=LAB.get, key="work_status")
        c[1].selectbox("Type", ["Project", "Skill", "Work"], key="work_kind")
        c[2].date_input("Added date", value=today_ist(), key="work_added")
        c[3].date_input("Due date (optional)", value=None, key="work_due")
        st.button("Add", type="primary", key="work_add_btn", on_click=on_work_add)
        if ss.get("work_err"):
            st.error(ss["work_err"])


def tab_view(tab, search, top_slot=None, del_slot=None, act_slots=None):
    cfg = CFG[tab]
    has_reasons = tab in DUAL
    if has_reasons:  # Add item button with the reason filter right beside it
        if top_slot is not None:      # Add item button sits up on the section row
            bcol, tcol = top_slot, st.container()
        else:
            bcol, tcol = st.columns([0.16, 0.84], vertical_alignment="bottom")
    else:
        bcol = tcol = None
    if tab == "mf":
        mf_add_form(bcol)
    elif tab in MULTI_TABS:
        multi_add_form(tab, bcol)
    else:
        work_add_form(bcol)

    if del_slot is not None and is_admin():     # admin only: ➖ next to Add item
        on_ = st.session_state.get(f"delmode_{tab}", False)
        del_slot.button("✖" if on_ else "➖", key=f"deltog_{tab}", on_click=on_del_mode, args=(tab,),
                        help="Delete mode: tick many tasks, then delete them with one click (admin only)",
                        use_container_width=True)
    if tab in DUAL and is_admin() and st.session_state.get(f"delmode_{tab}"):
        n = len(_picked(tab))
        with st.container(border=True):
            d1, d2, d3 = st.columns([0.55, 0.25, 0.20], vertical_alignment="center")
            d1.markdown("🗑 **Delete mode:** tick the ☐ box of every task you want to delete")
            d2.button(f"🗑 Delete selected ({n})", key=f"delgo_{tab}", type="primary", disabled=n == 0,
                      use_container_width=True, on_click=lambda t=tab: st.session_state.update({f"delconf_{t}": True}))
            d3.button("Cancel", key=f"delcancel_{tab}", on_click=on_del_mode, args=(tab,), use_container_width=True)
            if st.session_state.get(f"delconf_{tab}") and n:
                w1, w2, w3 = st.columns([0.6, 0.2, 0.2], vertical_alignment="center")
                w1.warning(f"{n} task(s) will be deleted. This cannot be undone. Continue?")
                w2.button("Yes, delete", key=f"delyes_{tab}", type="primary", on_click=on_bulk_delete, args=(tab,))
                w3.button("No", key=f"delno_{tab}", on_click=lambda t=tab: st.session_state.pop(f"delconf_{t}", None))

    STEP_HIST.clear()
    if tab in DUAL:
        for h in q("SELECT item_id, ts, detail FROM log WHERE tab=? AND action='Step updated' ORDER BY id DESC", (tab,)):
            STEP_HIST.setdefault(h["item_id"], []).append((h["ts"], h["detail"]))
    rows = q("SELECT * FROM items WHERE tab=? AND owner=? AND done_at IS NULL ORDER BY (due IS NULL), due, id DESC", (tab, emp()))
    hist = q("SELECT * FROM items WHERE tab=? AND owner=? AND done_at IS NOT NULL ORDER BY done_at DESC", (tab, emp()))
    if search:
        s = search.lower()
        rows = [r for r in rows if s in f"{r['grp']} {r['title']}".lower()]
        hist = [r for r in hist if s in f"{r['grp']} {r['title']}".lower()]

    nc = {r["item_id"]: r["n"] for r in q("SELECT item_id, COUNT(*) n FROM notes GROUP BY item_id")}
    show_hist_only = False
    present = sorted({r["status"] for r in rows}, key=lambda z: cfg["statuses"].index(z) if z in cfg["statuses"] else 99)
    if tab in DUAL:
        all_items = rows + hist                      # the filter lists are built from everything
        rows, hist = apply_hfilters(tab, rows), apply_hfilters(tab, hist)
        # earliest due date first (no due date last); same date -> Priority 1, 2, 3
        rows.sort(key=lambda r: (r["due"] is None, r["due"] or "",
                                 cfg["statuses"].index(r["status"]) if r["status"] in cfg["statuses"] else 99))
        # completed works are listed only when "Completed" is ticked in the Status filter (no separate toggle)
        picked_st = st.session_state.get(f"hf_{tab}_status") or []
        if "Completed" in picked_st or (tab == "work" and not picked_st):    # Work plan keeps completed works in view
            hist = sorted(hist, key=lambda r: r["done_at"] or "", reverse=True)
            rows = rows + hist
            hist = []
        else:
            hist = []
        any_open = bool(st.session_state.get("sel_item")) or any(
            v for k, v in st.session_state.items() if k.startswith(("open_", "mopen_")))
        cf_c, cl_c, _sp2 = tcol.columns([0.2, 0.2, 0.6])
        if any(st.session_state.get(f"hf_{tab}_{k}") for k in HF_KEYS[tab]):
            cf_c.button("✖ Clear filters", key=f"hfclr_{tab}", on_click=clear_hfilters, args=(tab,))
        if any_open:                                  # one common button closes everything that is open
            cl_c.button("✖ Close all", key=f"closeall_{tab}", on_click=on_close_all)
    else:  # status "tabs": every status is always listed, with how many works are in it
        opts = ["all"] + cfg["statuses"]
        saved = st.session_state.get(f"flt_{tab}_v", "all")
        cnt = {z: sum(1 for r in rows if r["status"] == z) for z in cfg["statuses"]}
        pick = st.radio("Status: what are they doing now?", opts, index=opts.index(saved) if saved in opts else 0,
                        format_func=lambda z: f"All ({len(rows)})" if z == "all" else f"{LAB[z]} ({cnt[z]})",
                        horizontal=True, key=f"flt_{tab}_w")
        st.session_state[f"flt_{tab}_v"] = pick
        rows = [r for r in rows if pick == "all" or r["status"] == pick]
    if tab in DUAL:
        COLW[tab] = calc_colw(tab, list(rows) + list(hist)) if (rows or hist) else None
    def show_open():
        if rows:
            render_dual_header(tab, all_items)
            for r in rows:
                render_item(r, tab, nc)
                st.markdown(THIN_HR, unsafe_allow_html=True)
        else:
            st.info("Nothing here under these filters. Clear the filters, or tick 'Completed' in the Status filter to see finished works.")

    def show_history():
        st.subheader("Completed history")
        if hist:
            render_dual_header(tab, all_items)
            for r in hist:
                render_item(r, tab, nc)
                st.markdown(THIN_HR, unsafe_allow_html=True)
        else:
            st.caption("Nothing completed yet. Tick an item and it moves here with the added date, completed date and days taken.")

    if tab in DUAL:  # finished works appear when "Completed" is ticked in the Status filter
        show_open()
    else:
        show_open()
        show_history()


def overview():
    today = today_ist()
    open_n = lambda t, extra="": q(f"SELECT COUNT(*) n FROM items WHERE tab=? AND owner=? AND done_at IS NULL {extra}", (t, emp()))[0]["n"]
    fin = q("SELECT added, done_at FROM items WHERE owner=? AND done_at IS NOT NULL AND added IS NOT NULL", (emp(),))
    avg = (sum((datetime.fromisoformat(r["done_at"]).date() - date.fromisoformat(r["added"])).days for r in fin) / len(fin)) if fin else None
    m = st.columns(6)
    m[0].metric("Open work items", open_n("work", "AND status!='future'"))
    m[1].metric("Client follow-ups open", open_n("follow"))
    m[2].metric("Execution plans active", open_n("exec"))
    m[3].metric("Waiting on action", open_n("exec", "AND stage='waiting'"))
    m[4].metric("Mutual fund items open", open_n("mf"))
    m[5].metric("Avg days to finish", f"{avg:.1f}" if avg is not None else "–")

    st.subheader("Due today and overdue")
    due = q("SELECT * FROM items WHERE owner=? AND done_at IS NULL AND due IS NOT NULL AND due<=? ORDER BY due, id", (emp(), today.isoformat()))
    if not due:
        st.caption("Nothing due. Set a due date on a task and it shows up here.")
    else:
        E = html.escape
        rows_html = ""
        for r in due:
            if r["tab"] in DUAL:
                cc = {c["key"]: c for c in dual_cells(r, r["tab"])}
                g = lambda k: cc[k]["text"] if k in cc else ""
                col = lambda k: cc[k]["color"] if k in cc else ""
                vals = dict(client=g("client"), id=g("id"), what=g("fund") or g("task").replace("\n", "; "), amount=g("amount"),
                            reason=g("reason"), priority=g("priority"), due=g("due"), status=g("status"))
                cols = dict(priority=col("priority"), due=col("due"), status=col("status"))
            else:                                   # Work plan / Execution rows
                late = (today - date.fromisoformat(r["due"])).days
                dtxt = (f"🔴 Overdue {date.fromisoformat(r['due']).strftime('%d %b')}" if late > PAST_DUE_DAYS else
                        f"🟠 Past due {date.fromisoformat(r['due']).strftime('%d %b')}" if late > 0 else "🟡 Due today")
                vals = dict(client=r["grp"] or "", id="", what=r["title"], amount="", reason="",
                            priority="", status="", due=dtxt)
                cols = dict(due="#dc2626" if late > PAST_DUE_DAYS else ("#ea580c" if late > 0 else "#b45309"))
            sec = CFG[r["tab"]]["nav"]
            def td(k, bold=False):
                c = cols.get(k, "")
                st_ = ("font-weight:700;" if (bold or c) else "") + (f"color:{c};" if c else "")
                return f"<td style='{st_}'>{E(vals[k])}</td>"
            rows_html += ("<tr>" + f"<td style='color:#6b7280'>{E(sec)}</td>" + td("client", True) + td("id")
                          + td("what") + td("amount") + td("reason") + td("priority") + td("due") + td("status") + "</tr>")
        st.markdown(
            "<style>.ovt{width:100%;border-collapse:collapse;font-size:.85rem}"
            ".ovt th{text-align:left;font-size:.7rem;letter-spacing:.06em;text-transform:uppercase;color:#6b7280;"
            "padding:6px 10px;border-bottom:1px solid #d1d5db}"
            ".ovt td{padding:9px 10px;border-bottom:1px solid #e5e7eb;vertical-align:top;overflow-wrap:anywhere}"
            ".ovw{overflow-x:auto}</style><div class='ovw'><table class='ovt'><tr>"
            + "".join(f"<th>{h}</th>" for h in ["Section", "Client", "ID", "Task / Fund", "Amount", "Reason", "Priority", "Due", "Status"])
            + "</tr>" + rows_html + "</table></div>", unsafe_allow_html=True)

    st.subheader("Project progress")
    prog = q("""SELECT grp, COUNT(*) total, SUM(CASE WHEN done_at IS NOT NULL THEN 1 ELSE 0 END) done FROM items
                WHERE tab='work' AND kind='Project' AND owner=? GROUP BY grp""", (emp(),))
    if prog:
        for p in prog:
            st.progress(p["done"] / p["total"], text=f"{p['grp'] or 'No name'}: {p['done']}/{p['total']}")
    else:
        st.caption("Start in Work plan: add a task under a Project name and its progress shows here.")


def activity_log():
    st.subheader("Activity log")
    st.caption("Every add, edit, status change, note, completion and removal, newest first.")
    rows = q("SELECT ts, tab, title, action, detail FROM log WHERE owner=? ORDER BY id DESC LIMIT 1000", (emp(),))
    if not rows:
        st.info("No activity yet.")
        return
    df = pd.DataFrame([dict(r) for r in rows])
    df["ts"] = df["ts"].map(fmt_dt)
    df["tab"] = df["tab"].map(lambda t: CFG.get(t, {}).get("nav", "Daily checklist"))
    df.columns = ["Time", "Section", "Item", "Action", "Detail"]
    st.dataframe(df, hide_index=True)


def export_excel():
    """Neat Excel for the boss: one clean column per thing (client, task, reason category, reason, priority, stage ...)."""
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    def d_(v):
        return date.fromisoformat(v[:10]).strftime("%d %b %Y") if v else ""

    def dt_(v):
        return datetime.fromisoformat(v).strftime("%d %b %Y, %I:%M %p") if v else ""

    PRI_FILL = {"Priority 1": "FECACA", "Priority 2": "FDE68A", "Priority 3": "BBF7D0"}
    STG_FILL = {"New": "DBEAFE", "In progress": "E9D5FF", "On hold": "FECACA"}
    thin = Side(style="thin", color="D1D5DB")
    today_s = today_ist().isoformat()

    def style_sheet(ws, widths, fills=None):
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1F3A5F")
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[1].height = 24
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        heads = [c.value for c in ws[1]]
        for row in ws.iter_rows(min_row=2):
            for c in row:
                c.alignment = Alignment(vertical="top", wrap_text=True)
                c.border = Border(top=thin, bottom=thin, left=thin, right=thin)
                f = (fills or {}).get(heads[c.column - 1], {}).get(c.value)
                if f:
                    c.fill = PatternFill("solid", fgColor=f)
            if "Completed on" in heads and row[heads.index("Completed on")].value:
                for c in row:
                    c.font = Font(color="6B7280", italic=True)

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        for t, cfg in CFG.items():
            items = [dict(r) for r in q("SELECT * FROM items WHERE tab=?", (t,))]
            items.sort(key=lambda r: (r["done_at"] is not None, r["owner"] or "", r["due"] is None, r["due"] or "",
                                      cfg["statuses"].index(r["status"]) if r["status"] in cfg["statuses"] else 99))
            notes_by = {}
            for nr in q("SELECT item_id, ts, text FROM notes ORDER BY id"):
                notes_by.setdefault(nr["item_id"], []).append(nr)
            data = []
            for n, r in enumerate(items, 1):
                task, rsn = split_reason(r)
                grp = re.sub(r"\s+", " ", r["grp"] or "").strip()
                done = r["done_at"] is not None
                row = {"No.": n, "Employee": r["owner"], "Work": (grp + " · " if grp else "") + task}  # same text as on screen
                if t == "work":
                    row["Work"] = (grp + "\n" if grp else "") + "\n".join("• " + p for p in work_points(r["title"]))
                if t == "exec":
                    en, ei = split_exec_client(grp)
                    row["Work"] = (en + (f" ({ei})" if ei else "") if en else ei) + "\n" + "\n".join("• " + p for p in exec_points(task))
                if t in DUAL and t != "work":
                    row["Priority"] = LAB.get(r["status"], "")
                    row["Stage"] = LAB[r["stage"] if r["stage"] in MF_STAGES else "new"]
                else:
                    row["Status"] = "Completed" if done else LAB.get(r["status"], "")
                if r["added"]:
                    end = datetime.fromisoformat(r["done_at"]).date() if done else today_ist()
                    days = (end - date.fromisoformat(r["added"])).days
                    nd = f"{days} day" + ("s" if days != 1 else "")
                    row["Days"] = ("Took " + nd) if done else (("Open for " + nd) if days else "Added today")
                if r["due"]:
                    tag = "Overdue, due " if (not done and r["due"] < today_s) else ("Due today · " if (not done and r["due"] == today_s) else "Due ")
                    row["Due"] = tag + d_(r["due"])
                else:
                    row["Due"] = ""
                if t == "exec":
                    row["Confirmation"] = (rsn or "").partition(" → ")[2] or "Need to discuss"
                    row["Frequency"] = r["freq"] or ""
                else:
                    row["Reason"] = (rsn or "").replace(" → ", " → ")
                row["Latest step"] = (r["step"] + (f"  ({dt_(r['step_at'])})" if r["step_at"] else "")) if r["step"] else ""
                row["Notes"] = "\n".join(f"{k}. {dt_(x_['ts'])} – {x_['text']}" for k, x_ in enumerate(notes_by.get(r["id"], []), 1))
                row["Added"] = d_(r["added"])
                row["Completed on"] = dt_(r["done_at"])
                data.append(row)
            df = pd.DataFrame(data)
            if df.empty:
                df = pd.DataFrame(columns=["No.", "Employee", "Work", "Status", "Due", "Reason", "Latest step", "Notes", "Added"])
            df.to_excel(w, sheet_name=cfg["nav"], index=False)
            heads = list(df.columns)
            wd = {"No.": 5, "Employee": 12, "Work": 52, "Priority": 12, "Stage": 18, "Status": 18, "Days": 16,
                  "Due": 24, "Reason": 44, "Confirmation": 30, "Frequency": 12, "Latest step": 44, "Notes": 48, "Added": 13, "Completed on": 20}
            ws_ = w.sheets[cfg["nav"]]
            style_sheet(ws_, [wd.get(h, 12) for h in heads], {"Priority": PRI_FILL, "Stage": STG_FILL})
            for row in ws_.iter_rows(min_row=2):
                wc = row[heads.index("Work")]
                wc.font = Font(bold=True, italic=wc.font.italic, color=wc.font.color)
                dc = row[heads.index("Due")]
                if str(dc.value).startswith("Overdue"):
                    dc.fill = PatternFill("solid", fgColor="FECACA")
                elif str(dc.value).startswith("Due today"):
                    dc.fill = PatternFill("solid", fgColor="FEF08A")
        lc = ["ts", "owner", "tab", "title", "action", "detail"]
        log_rows = []
        for r in q(f"SELECT {','.join(lc)} FROM log ORDER BY id DESC"):
            r = dict(r)
            task, rsn = split_reason({"title": r["title"] or "", "reason": None})
            log_rows.append({"When": dt_(r["ts"]), "Employee": r["owner"], "Section": CFG.get(r["tab"], {}).get("nav", r["tab"]),
                             "Task": task, "Reason": rsn or "", "Action": r["action"], "Detail": r["detail"] or ""})
        pd.DataFrame(log_rows, columns=["When", "Employee", "Section", "Task", "Reason", "Action", "Detail"]).to_excel(
            w, sheet_name="Activity log", index=False)
        style_sheet(w.sheets["Activity log"], [20, 12, 14, 44, 34, 20, 44])
    return buf.getvalue()


def excel_icon(slot):
    """One ⬇ symbol at the top: click once to prepare, click the highlighted ⬇ to download the Excel."""
    if st.session_state.get("xl_ready"):
        try:
            slot.download_button("⬇", export_excel(), file_name="work_tracker.xlsx", type="primary",
                                 mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                 on_click=lambda: st.session_state.update({"xl_ready": False}),
                                 help="Excel is ready: click to download", use_container_width=True)
        except ImportError:
            rows = q("SELECT owner,tab,grp,title,kind,status,added,due,done_at FROM items")
            slot.download_button("⬇", pd.DataFrame([dict(r) for r in rows]).to_csv(index=False),
                                 file_name="work_tracker.csv", mime="text/csv", use_container_width=True)
    else:
        slot.button("⬇", help="Download all as Excel (click, then click the ⬇ again)", use_container_width=True,
                    on_click=lambda: st.session_state.update({"xl_ready": True}))


def team_overview(employees):
    today = today_ist()
    st.subheader("Workload by employee")
    data = []
    for e in employees:
        n = lambda sql, *a: q(sql, (e, *a))[0]["n"]
        fin = q("SELECT added, done_at FROM items WHERE owner=? AND done_at IS NOT NULL AND added IS NOT NULL", (e,))
        avg = sum((datetime.fromisoformat(r["done_at"]).date() - date.fromisoformat(r["added"])).days for r in fin) / len(fin) if fin else None
        data.append({
            "Employee": e,
            "Work plan": n("SELECT COUNT(*) n FROM items WHERE owner=? AND tab=? AND done_at IS NULL", "work"),
            "Follow-ups": n("SELECT COUNT(*) n FROM items WHERE owner=? AND tab=? AND done_at IS NULL", "follow"),
            "Execution": n("SELECT COUNT(*) n FROM items WHERE owner=? AND tab=? AND done_at IS NULL", "exec"),
            "Mutual funds": n("SELECT COUNT(*) n FROM items WHERE owner=? AND tab=? AND done_at IS NULL", "mf"),
            "Overdue": n("SELECT COUNT(*) n FROM items WHERE owner=? AND done_at IS NULL AND due<?", today.isoformat()),
            "Completed": n("SELECT COUNT(*) n FROM items WHERE owner=? AND done_at IS NOT NULL"),
            "Avg days to finish": round(avg, 1) if avg is not None else None,
        })
    st.dataframe(pd.DataFrame(data), hide_index=True)

    pick = st.multiselect("Show employees", employees, default=employees)
    st.subheader("Open items")
    rows = q("SELECT * FROM items WHERE done_at IS NULL ORDER BY owner, (due IS NULL), due")
    open_df = [{"Employee": r["owner"], "Section": CFG[r["tab"]]["nav"], "Project / client": r["grp"], "Task": r["title"],
                "Status": LAB.get(r["status"], "") + (f" · {LAB[r['stage'] if r['stage'] in MF_STAGES else 'new']}" if r["tab"] in DUAL and r["tab"] != "work" else ""), "Latest step": r["step"], "Added": r["added"], "Due": r["due"],
                "Open days": (today - date.fromisoformat(r["added"])).days if r["added"] else None}
               for r in rows if r["owner"] in pick]
    if open_df:
        st.dataframe(pd.DataFrame(open_df), hide_index=True)
    else:
        st.caption("No open items.")

    st.subheader("Recently completed")
    rows = q("SELECT * FROM items WHERE done_at IS NOT NULL ORDER BY done_at DESC LIMIT 100")
    done_df = [{"Employee": r["owner"], "Section": CFG[r["tab"]]["nav"], "Project / client": r["grp"], "Task": r["title"],
                "Added": r["added"], "Completed": fmt_dt(r["done_at"]),
                "Took (days)": (datetime.fromisoformat(r["done_at"]).date() - date.fromisoformat(r["added"])).days if r["added"] else None}
               for r in rows if r["owner"] in pick]
    if done_df:
        st.dataframe(pd.DataFrame(done_df), hide_index=True)
    else:
        st.caption("Nothing completed yet.")


# ---------- Sakthi notes ----------
# One note = Date + Topic + several points (like a Word page: topic heading, points below it).
# Stored in sakthi_notes: created_at = note date, title = topic, source = link/source, body = points (one per line).
SK_CATS = {
    "Learning": dict(icon="📚", src=None),
    "Improvisation": dict(icon="🚀", src=None),
    "Online notes": dict(icon="🌐", src="Link (URL, optional)"),
    "Offline notes": dict(icon="📝", src="Source: book, class, meeting (optional)"),
}


def _sk_key(cat):
    return cat.lower().replace(" ", "_")


def _sk_points(text):
    out = []
    for ln in (text or "").splitlines():
        ln = ln.strip().lstrip("•-*·").strip()
        if ln:
            out.append(ln)
    return out


def _sk_date(s):
    try:
        return datetime.fromisoformat(s).strftime("%d %b %Y")
    except Exception:
        return s or ""


def _sk_more(nk, n):
    st.session_state[nk] = n + 1


def _sk_less(nk, n):
    st.session_state[nk] = max(1, n - 1)


def _sk_save(cat, k, has_src):
    g = st.session_state.get(f"sk_gen_{k}", 0)
    n = st.session_state.get(f"sk_n_{k}", 3)
    topic = (st.session_state.get(f"sk_t_{k}_{g}") or "").strip()
    pts = [(st.session_state.get(f"sk_p_{k}_{g}_{i}") or "").strip() for i in range(n)]
    pts = [p for p in pts if p]
    if not topic and not pts:
        st.session_state[f"sk_msg_{k}"] = "Write a topic or at least one point first."
        return
    d = st.session_state.get(f"sk_d_{k}_{g}") or today_ist()
    src = (st.session_state.get(f"sk_s_{k}_{g}") or "").strip() if has_src else ""
    x("INSERT INTO sakthi_notes(cat,title,source,body,created_at,updated_at) VALUES(?,?,?,?,?,?)",
      (cat, topic or "(no topic)", src, "\n".join(pts), d.isoformat(), now()))
    st.session_state[f"sk_gen_{k}"] = g + 1      # fresh empty boxes
    st.session_state[f"sk_n_{k}"] = 3
    st.session_state[f"sk_msg_{k}"] = "✅ Saved."


def _sk_toggle(key, i):
    ss = st.session_state
    ss[key] = None if ss.get(key) == i else i
    other = "sk_del" if key == "sk_edit" else "sk_edit"
    ss[other] = None


def _sk_cancel():
    st.session_state["sk_del"] = None


def _sk_do_del(i):
    x("DELETE FROM sakthi_notes WHERE id=?", (i,))
    st.session_state["sk_del"] = None


def _sk_toggle_add():
    st.session_state["sk_show"] = not st.session_state.get("sk_show", False)


def _sk_ul(pts):
    return "<ul style='margin:0;padding-left:1.1rem'>" + "".join(f"<li>{html.escape(p)}</li>" for p in pts) + "</ul>"


def export_sakthi_excel():
    """Neat Excel: one sheet per section, columns Date | Topic | Points | Source."""
    import math
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    wb = Workbook()
    wb.remove(wb.active)
    thin = Side(style="thin", color="D1D5DB")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    for cat in SK_CATS:
        ws = wb.create_sheet(cat[:31])
        ws.append(["Date", "Topic", "Points", "Link / Source"])
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1F2937")
            c.alignment = Alignment(vertical="center", horizontal="left")
            c.border = box
        for r in q("SELECT * FROM sakthi_notes WHERE cat=? ORDER BY created_at DESC, id DESC", (cat,)):
            pts = _sk_points(r["body"])
            ws.append([_sk_date(r["created_at"]), r["title"], "\n".join("• " + p for p in pts), r["source"] or ""])
            row = ws.max_row
            for c in ws[row]:
                c.alignment = Alignment(wrap_text=True, vertical="top")
                c.border = box
            ws.cell(row, 2).font = Font(bold=True)
            ws.row_dimensions[row].height = max(18, 15 * max(1, sum(math.ceil((len(p) + 2) / 75) for p in pts)))
        for col, w in zip("ABCD", (14, 30, 80, 35)):
            ws.column_dimensions[col].width = w
        ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def sk_excel_icon(slot):
    if st.session_state.get("sk_xl_ready"):
        slot.download_button("⬇", export_sakthi_excel(), file_name="sakthi_notes.xlsx", type="primary", key="sk_xl_dl",
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            on_click=lambda: st.session_state.update({"sk_xl_ready": False}),
                            help="Excel is ready: click to download", use_container_width=True)
    else:
        slot.button("⬇", key="sk_xl_prep", help="Download all notes as Excel (click, then click the ⬇ again)",
                    use_container_width=True, on_click=lambda: st.session_state.update({"sk_xl_ready": True}))


SK_W = [0.9, 2.0, 5.0, 2.0, 0.9]


def sakthi_notes():
    st.markdown(f"<div style='font-size:1.5rem;font-weight:700;line-height:1.2'>Sakthi notes "
                f"<span style='font-size:.85rem;font-weight:400;opacity:.6'>· {today_ist().strftime('%A, %d %B %Y')}</span></div>",
                unsafe_allow_html=True)
    st.markdown("""<style>
    .block-container{padding-top:2.2rem!important;padding-bottom:1rem!important;padding-left:1.2rem!important;padding-right:1.2rem!important;max-width:100%!important}
    [data-testid="stMainBlockContainer"] [data-testid="stVerticalBlock"]{gap:.45rem}
    .st-key-sk_tbl [data-testid="stVerticalBlock"]{gap:.15rem}
    .st-key-sk_tbl .skc{font-size:.88rem;line-height:1.35}
    .st-key-sk_tbl .skh{font-size:.72rem;font-weight:700;opacity:.7;text-transform:uppercase;letter-spacing:.05em}
    .st-key-sk_tbl [class*="st-key-sk_e_"] button,.st-key-sk_tbl [class*="st-key-sk_d_"] button,
    .st-key-sk_tbl [class*="st-key-sk_y_"] button,.st-key-sk_tbl [class*="st-key-sk_n_"] button{
        border:0;background:transparent;box-shadow:none;padding:0 .2rem;min-height:1.6rem}
    .st-key-sk_tbl [class*="st-key-sk_e_"] button:hover,.st-key-sk_tbl [class*="st-key-sk_d_"] button:hover{background:rgba(128,128,128,.15)}
    </style>""", unsafe_allow_html=True)

    counts = {r["cat"]: r["n"] for r in q("SELECT cat, COUNT(*) n FROM sakthi_notes GROUP BY cat")}
    ss = st.session_state
    nav_c, add_c, dl_c = st.columns([0.68, 0.16, 0.06], vertical_alignment="center")
    with nav_c:
        cat = st.radio("Notes", list(SK_CATS), horizontal=True, key="sk_cat", label_visibility="collapsed",
                       format_func=lambda c: f"{c} · {counts.get(c, 0)}")
    cfg, k = SK_CATS[cat], _sk_key(cat)
    has_src = bool(cfg["src"])
    add_c.button("✖ Close" if ss.get("sk_show") else "➕ Add note", key="sk_toggle_add", on_click=_sk_toggle_add)
    sk_excel_icon(dl_c)

    if ss.get("sk_show"):
        gk, nk = f"sk_gen_{k}", f"sk_n_{k}"
        g = ss.setdefault(gk, 0)
        n = ss.setdefault(nk, 3)
        with st.container(border=True):
            c1, c2 = st.columns([0.25, 0.75])
            c1.date_input("Date", value=today_ist(), key=f"sk_d_{k}_{g}", format="DD/MM/YYYY")
            c2.text_input("Topic", key=f"sk_t_{k}_{g}", placeholder="Topic heading")
            if has_src:
                st.text_input(cfg["src"], key=f"sk_s_{k}_{g}")
            st.markdown("**Points**")
            for i in range(n):
                st.text_input(f"Point {i + 1}", key=f"sk_p_{k}_{g}_{i}", placeholder=f"Point {i + 1}",
                              label_visibility="collapsed")
            b1, b2, b3, _ = st.columns([0.2, 0.2, 0.2, 0.4])
            b1.button("➕ Add point", key=f"sk_more_{k}", on_click=_sk_more, args=(nk, n))
            b2.button("➖ Remove last", key=f"sk_less_{k}", on_click=_sk_less, args=(nk, n), disabled=n <= 1)
            b3.button("💾 Save note", key=f"sk_save_{k}", type="primary", on_click=_sk_save, args=(cat, k, has_src))
            msg = ss.pop(f"sk_msg_{k}", None)
            if msg:
                (st.success if msg.startswith("✅") else st.warning)(msg)

    sc, _ = st.columns([0.3, 0.7])
    find = sc.text_input("Search", key=f"sk_find_{k}", placeholder="🔍 Search in " + cat, label_visibility="collapsed")
    rows = q("SELECT * FROM sakthi_notes WHERE cat=? ORDER BY created_at DESC, id DESC", (cat,))
    if find.strip():
        f = find.strip().lower()
        rows = [r for r in rows if f in f"{r['title']} {r['source']} {r['body']}".lower()]
    if not rows:
        st.caption("No notes here yet. Click ➕ Add note." if not find.strip() else "No matching notes.")
        return

    src_label = "Link" if cat == "Online notes" else "Source"
    with st.container(key="sk_tbl"):
        hc = st.columns(SK_W)
        for col, lab in zip(hc, ["Date", "Topic", "Points", src_label if has_src else "", ""]):
            col.markdown(f"<div class='skh'>{lab}</div>", unsafe_allow_html=True)
        for r in rows:
            rid = r["id"]
            st.markdown(THIN_HR, unsafe_allow_html=True)
            c = st.columns(SK_W)
            c[0].markdown(f"<div class='skc' style='opacity:.8'>{_sk_date(r['created_at'])}</div>", unsafe_allow_html=True)
            c[1].markdown(f"<div class='skc'><b>{html.escape(r['title'] or '')}</b></div>", unsafe_allow_html=True)
            pts = _sk_points(r["body"])
            c[2].markdown(f"<div class='skc'>{_sk_ul(pts) if pts else '—'}</div>", unsafe_allow_html=True)
            src = (r["source"] or "").strip()
            if has_src:
                if not src:
                    shown = "—"
                elif src.lower().startswith(("http://", "https://")):
                    shown = f"<a href='{html.escape(src, quote=True)}' target='_blank'>{html.escape(src[:40])}{'…' if len(src) > 40 else ''}</a>"
                else:
                    shown = html.escape(src)
                c[3].markdown(f"<div class='skc'>{shown}</div>", unsafe_allow_html=True)
            a1, a2 = c[4].columns(2)
            if ss.get("sk_del") == rid:
                a1.button("✔", key=f"sk_y_{rid}", help="Yes, delete this note", on_click=_sk_do_del, args=(rid,))
                a2.button("✖", key=f"sk_n_{rid}", help="Keep it", on_click=_sk_cancel)
            else:
                a1.button("✏️", key=f"sk_e_{rid}", help="Edit", on_click=_sk_toggle, args=("sk_edit", rid))
                a2.button("🗑", key=f"sk_d_{rid}", help="Delete", on_click=_sk_toggle, args=("sk_del", rid))
            if ss.get("sk_edit") == rid:
                with st.container(border=True):
                    with st.form(f"sk_edit_{rid}"):
                        try:
                            dv = date.fromisoformat((r["created_at"] or "")[:10])
                        except Exception:
                            dv = today_ist()
                        e1, e2 = st.columns([0.25, 0.75])
                        nd = e1.date_input("Date", value=dv, format="DD/MM/YYYY")
                        nt = e2.text_input("Topic", value=r["title"] or "")
                        ns = st.text_input(cfg["src"], value=r["source"] or "") if has_src else (r["source"] or "")
                        nb = st.text_area("Points (one point per line)", value="\n".join(pts), height=160)
                        f1, f2, _ = st.columns([0.15, 0.15, 0.7])
                        if f1.form_submit_button("Save", type="primary"):
                            x("UPDATE sakthi_notes SET title=?, source=?, body=?, created_at=?, updated_at=? WHERE id=?",
                              (nt.strip() or "(no topic)", (ns or "").strip(), "\n".join(_sk_points(nb)), nd.isoformat(), now(), rid))
                            ss["sk_edit"] = None
                            st.rerun()
                        if f2.form_submit_button("Cancel"):
                            ss["sk_edit"] = None
                            st.rerun()


# ---------- page ----------
def add_emp():
    name = " ".join(st.session_state["new_emp"].split())
    if name:
        same = [r["name"] for r in q("SELECT name FROM employees WHERE lower(name)=lower(?)", (name,))]
        if not same:
            x("INSERT INTO employees(name) VALUES(?)", (name,))
        st.session_state["view"] = st.session_state["view_w"] = same[0] if same else name
        st.session_state["new_emp"] = ""


# old Mutual funds items used New / In talks; move them to Priority 2 once
@st.cache_resource
def _migrate_once():
    x("UPDATE items SET status='p2' WHERE tab='mf' AND status IN ('new','talk')")
    x("UPDATE items SET status='progress' WHERE tab='follow' AND status='talk'")  # "In talks" was removed
    # Follow-ups now have Priority 1/2/3 like Mutual funds: old New / In progress / Waiting move to the stage, priority 2
    x("UPDATE items SET stage=status, status='p2' WHERE tab='follow' AND status IN ('new','progress','waiting')")
    # Execution now works like Follow-ups: old Planned / Pending / Order placed -> Priority 2 + New / Waiting / In progress
    x("UPDATE items SET stage=CASE status WHEN 'pending' THEN 'waiting' WHEN 'placed' THEN 'progress' ELSE 'new' END, "
      "status='p2' WHERE tab='exec' AND status IN ('open','pending','placed')")
    # Execution: the old Reason is gone. Keep its text inside the task, and start every item at "Need to discuss"
    for r in q("SELECT id, title, reason FROM items WHERE tab='exec' AND (reason IS NULL OR reason NOT LIKE 'Confirmation%')"):
        ttl, rsn = split_reason(r)
        rr = (rsn or "").partition(" → ")[2] or (rsn or "")
        new_title = ttl + (" - " + rr if rr and rr not in ttl else "")
        x("UPDATE items SET title=?, reason=? WHERE id=?", (new_title, CONF_PREFIX + EX_CONF[0], r["id"]))
    return True


_migrate_once()

with st.sidebar:
    st.header("Team")
    st.text_input("➕ Add employee: type name, press Enter", key="new_emp", on_change=add_emp)
    employees = [r["name"] for r in q("SELECT name FROM employees ORDER BY name")]
    options = [TEAM, SAKTHI] + employees
    # The chosen employee is kept in "view" and in the page link (?emp=name), so a changing open-count
    # or a reconnect can never jump back to the first employee.
    want = st.session_state.get("view") or st.query_params.get("emp")
    if want not in options:
        want = employees[0] if employees else TEAM
    open_cnt = {r["owner"]: r["n"] for r in q(
        "SELECT owner, COUNT(*) n FROM items WHERE done_at IS NULL GROUP BY owner")}
    picked = st.radio("Click a name to open their work schedule", options, index=options.index(want), key="view_w",
                      format_func=lambda o: o if o in (TEAM, SAKTHI) else f"{o}  ·  {open_cnt.get(o, 0)} open")
    st.session_state["view"] = picked
    if st.query_params.get("emp") != picked:
        st.query_params["emp"] = picked
    st.divider()
    if is_admin():
        st.success("🔓 Admin mode: you can reassign and delete tasks.")
        st.button("Logout admin", on_click=admin_logout)
    elif ADMIN_PW:
        st.text_input("🔐 Admin password (reassign / delete)", type="password", key="admin_pw", on_change=admin_login)
        if st.session_state.get("admin_bad"):
            st.error("Wrong password.")
    else:
        st.warning("Admin password not set. Add ADMIN_PASSWORD in Streamlit Secrets, "
                   "otherwise nobody can delete or reassign tasks.")
    mode = "Team overview" if picked == TEAM else "Sakthi notes" if picked == SAKTHI else "Employee work"
    search = st.text_input("Search tabs") if mode == "Employee work" else ""
    if DB_URL:
        st.success("✅ Permanent database connected. Data will not be lost.")
    else:
        st.warning("⚠️ Temporary storage only. Data is lost when the app restarts or redeploys. "
                   "Add DATABASE_URL in Streamlit Secrets to keep data permanently.")

if not employees:
    st.title("Work Tracker")
    st.info("Add your first employee in the sidebar to start.")
    st.stop()

if mode == "Team overview":
    _tt, _dl = st.columns([0.94, 0.06], vertical_alignment="center")
    _tt.title("Team overview")
    excel_icon(_dl)
    st.caption(today_ist().strftime("%A, %d %B %Y"))
    team_overview(employees)
elif mode == "Sakthi notes":
    sakthi_notes()
else:
    st.markdown(f"<div style='font-size:1.5rem;font-weight:700;line-height:1.2'>Work Tracker · {html.escape(emp())} "
                f"<span style='font-size:.85rem;font-weight:400;opacity:.6'>· {today_ist().strftime('%A, %d %B %Y')}</span></div>",
                unsafe_allow_html=True)
    st.markdown("""<style>
    .block-container{padding-top:2.2rem!important;padding-bottom:1rem!important;padding-left:1.2rem!important;padding-right:1.2rem!important;max-width:100%!important}
    [data-testid="stMainBlockContainer"] [data-testid="stVerticalBlock"]{gap:.45rem}
    [class*="st-key-cmp_"] button{background:linear-gradient(135deg,#34d399,#059669);border:none;border-radius:999px;
        box-shadow:0 3px 10px rgba(5,150,105,.35);transition:all .15s ease}
    [class*="st-key-cmp_"] button p{color:#fff;font-weight:600;font-size:.8rem;white-space:nowrap}
    [class*="st-key-cmp_"] button{padding:.2rem .45rem;min-height:2rem}
    [class*="st-key-cmp_"] button:hover{transform:translateY(-1px) scale(1.04);box-shadow:0 6px 16px rgba(5,150,105,.45)}
    [class*="st-key-hold_"] button{background:linear-gradient(135deg,#fbbf24,#d97706);border:none;border-radius:999px;
        box-shadow:0 3px 10px rgba(217,119,6,.35)}
    [class*="st-key-hold_"] button p{color:#fff;font-weight:600;font-size:.8rem;white-space:nowrap}
    [class*="st-key-hold_"] button{padding:.2rem .45rem;min-height:2rem}
    [class*="st-key-det_"]{margin:0;padding:.15rem 0 .1rem 0;zoom:.72;max-width:44rem}
    [class*="st-key-det_"] [data-testid="stVerticalBlock"],[class*="st-key-det_"] [data-testid="stHorizontalBlock"]{gap:.3rem!important}
    [class*="st-key-det_"] [data-testid="stWidgetLabel"]{min-height:0!important;margin:0!important;padding:0!important}
    [class*="st-key-det_"] label p{opacity:.65;margin:0!important;line-height:1.1!important}
    [class*="st-key-det_"] [data-baseweb],[class*="st-key-det_"] [data-baseweb="base-input"],
    [class*="st-key-det_"] [data-baseweb="select"]>div{min-height:2rem!important}
    [class*="st-key-det_"] [data-baseweb="input"],[class*="st-key-det_"] [data-baseweb="base-input"],
    [class*="st-key-det_"] [data-baseweb="select"]>div{height:2rem!important}
    [class*="st-key-det_"] input{padding-top:0!important;padding-bottom:0!important;height:1.9rem!important}
    [class*="st-key-acts_"]{margin:-.45rem 0 .05rem 0}
    [class*="st-key-acts_"] button{min-height:1.7rem!important;padding:.05rem .4rem!important;border-radius:8px;font-size:.78rem}
    [class*="st-key-acts_"] button p{font-size:.78rem!important;white-space:nowrap}
    [class*="st-key-reo_"] button{border-radius:999px;border:1px dashed #9ca3af}
    details.ptrow{border:0!important;margin:0!important;padding:0!important}
    details.ptrow>summary{list-style:none;cursor:pointer;padding:0!important;display:block!important}
    details.ptrow>summary::-webkit-details-marker{display:none}
    details.ptrow>summary>svg{display:none}
    .ptcell{display:flex;align-items:center;gap:.4rem;font-weight:600}
    .ptar{font-size:.65em;color:#2563eb;transition:transform .15s}
    details.ptrow[open] .ptar{transform:rotate(90deg)}
    .pt1{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
    .ptn{white-space:nowrap;font-size:.72rem;color:#2563eb;background:rgba(37,99,235,.1);border-radius:999px;padding:0 .5rem}
    .ptbox{margin:.5rem 0 .2rem 0;padding:.6rem 1rem;border-left:4px solid #2563eb;border-radius:8px;background:rgba(37,99,235,.06)}
    .ptbox ul{margin:0;padding-left:1.1rem}
    .ptbox li{font-size:.9rem;line-height:1.5;margin:.15rem 0}
    </style>""", unsafe_allow_html=True)
    # only the selected section is loaded (st.tabs would load all of them on every click)
    sections = ["Overview"] + [c["nav"] for c in CFG.values()] + ["Activity log"]
    cur_tab = next((t for t, c in CFG.items() if c["nav"] == st.session_state.get("section")), None)
    if cur_tab in DUAL:
        if is_admin():
            nav_c, slot, dslot, dl_c = st.columns([0.64, 0.17, 0.07, 0.06], vertical_alignment="center")
            a1 = a2 = a3 = None
        else:
            nav_c, slot, dl_c = st.columns([0.74, 0.19, 0.06], vertical_alignment="center")
            dslot = a1 = a2 = a3 = None
        acts = [a1, a2, a3]
        with nav_c:
            sel = st.radio("Section", sections, horizontal=True, key="section", label_visibility="collapsed")
        excel_icon(dl_c)
    else:
        slot = dslot = acts = None
        nav_c, dl_c = st.columns([0.94, 0.06], vertical_alignment="center")
        with nav_c:
            sel = st.radio("Section", sections, horizontal=True, key="section", label_visibility="collapsed")
        excel_icon(dl_c)
    if sel == "Overview":
        overview()
    elif sel == "Activity log":
        activity_log()
    else:
        _t = next(t for t, c in CFG.items() if c["nav"] == sel)
        tab_view(_t, search, slot if _t in DUAL else None, dslot if _t in DUAL else None, acts if _t in DUAL else None)
