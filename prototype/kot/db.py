"""Хранилища прототипа.

world.db  — искусственный внешний мир (его читает только mock-API).
kot.db    — ядро КОТ: данные, реестр сверки, трасса агента.
truth.db  — правда генератора, только для метрик и тестов.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

DATA_DIR = Path(os.environ.get("KOT_DATA", Path(__file__).resolve().parent.parent / "data"))
WORLD_DB = DATA_DIR / "world.db"
KOT_DB = DATA_DIR / "kot.db"
TRUTH_DB = DATA_DIR / "truth.db"
CHECKPOINT_DB = DATA_DIR / "checkpoints.db"

TS = "%Y-%m-%d %H:%M"


def connect(path: Path) -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, check_same_thread=False, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


_MIGRATED = set()


def _migrate(con):
    """База версии до v1.5: добавить новые столбцы, не теряя данных."""
    if str(KOT_DB) in _MIGRATED:
        return
    for table, col in (("deduction", "amount_claimed REAL"), ("agent_step", "ts TEXT")):
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if cols and col.split()[0] not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
    _MIGRATED.add(str(KOT_DB))


@contextmanager
def kot():
    con = connect(KOT_DB)
    _migrate(con)
    try:
        yield con
        con.commit()
    finally:
        con.close()


@contextmanager
def world():
    con = connect(WORLD_DB)
    try:
        yield con
        con.commit()
    finally:
        con.close()


def rows(con, sql, *args):
    return [dict(r) for r in con.execute(sql, args).fetchall()]


def one(con, sql, *args):
    r = con.execute(sql, args).fetchone()
    return dict(r) if r else None


# ---------- время прототипа ----------

def now() -> datetime:
    with kot() as con:
        r = one(con, "SELECT value FROM settings WHERE key='sim_now'")
    return datetime.strptime(r["value"], TS)


def set_now(dt: datetime) -> None:
    with kot() as con:
        con.execute("INSERT OR REPLACE INTO settings(key,value,source) VALUES('sim_now',?,'clock')", (dt.strftime(TS),))


def setting(key: str, default=None):
    with kot() as con:
        r = one(con, "SELECT value FROM settings WHERE key=?", key)
    if r is None:
        return default
    try:
        return json.loads(r["value"])
    except (ValueError, TypeError):
        return r["value"]


def set_setting(key: str, value, source="пульт демо") -> None:
    with kot() as con:
        con.execute("INSERT OR REPLACE INTO settings(key,value,source) VALUES(?,?,?)",
                    (key, json.dumps(value, ensure_ascii=False), source))


def is_workday(d: datetime) -> bool:
    return d.weekday() < 5


def add_work_hours(start: datetime, hours: float) -> datetime:
    """Рабочие часы пн–пт 10:00–19:00 (допущение D17, настройка work_calendar)."""
    t = start
    left = hours * 60
    while left > 0:
        if not is_workday(t) or t.hour >= 19:
            t = (t + timedelta(days=1)).replace(hour=10, minute=0)
            continue
        if t.hour < 10:
            t = t.replace(hour=10, minute=0)
        end = t.replace(hour=19, minute=0)
        step = min(left, (end - t).total_seconds() / 60)
        t += timedelta(minutes=step)
        left -= step
    return t


def end_of_workday(t: datetime) -> datetime:
    while not is_workday(t):
        t = (t + timedelta(days=1)).replace(hour=10, minute=0)
    return t.replace(hour=19, minute=0)


def next_workday_start(t: datetime) -> datetime:
    t = (t + timedelta(days=1)).replace(hour=10, minute=0)
    while not is_workday(t):
        t += timedelta(days=1)
    return t


CORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS network(id TEXT PRIMARY KEY, name TEXT, model TEXT, rate REAL, channel_mode TEXT);
CREATE TABLE IF NOT EXISTS site_day(date TEXT, network TEXT, site TEXT, clicks INT, installs INT, blocked INT,
    flagged INT, fast_ctit REAL, long_ctit REAL, d1 REAL, offgeo REAL, orders INT, spend REAL,
    PRIMARY KEY(date, network, site));
CREATE TABLE IF NOT EXISTS orders(order_id TEXT PRIMARY KEY, date TEXT, network TEXT, site TEXT, amount REAL, geo_ok INT);
CREATE TABLE IF NOT EXISTS crm_order(order_id TEXT PRIMARY KEY, ts TEXT, amount REAL, file TEXT);
CREATE TABLE IF NOT EXISTS crm_file(name TEXT PRIMARY KEY, received TEXT, status TEXT, reason TEXT, rows INT);
CREATE TABLE IF NOT EXISTS media_plan(date TEXT PRIMARY KEY, budget REAL, installs_a INT, orders_b INT);
CREATE TABLE IF NOT EXISTS ingest_log(date TEXT, source TEXT, status TEXT, detail TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS signal(id INTEGER PRIMARY KEY, date TEXT, network TEXT, site TEXT, rules TEXT,
    risk REAL, top_features TEXT, money_at_risk REAL, action TEXT, status TEXT, assignee_role TEXT,
    UNIQUE(date, network, site));
CREATE TABLE IF NOT EXISTS decision(id INTEGER PRIMARY KEY, object TEXT, type TEXT, author_role TEXT, ts TEXT,
    comment TEXT, agent_run_id TEXT);
CREATE TABLE IF NOT EXISTS net_request(id INTEGER PRIMARY KEY, network TEXT, site TEXT, kind TEXT, text TEXT,
    sent_ts TEXT, deadline_ts TEXT, status TEXT, reminders INT DEFAULT 0, no_data_replies INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS net_message(id INTEGER PRIMARY KEY, network TEXT, msg_no INT, ts TEXT, author TEXT,
    text TEXT, request_id INT, processed INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS fact_journal(id INTEGER PRIMARY KEY, network TEXT, site TEXT, fact_type TEXT,
    confirmed_ts TEXT, msg_no INT, quote TEXT, author TEXT, agent_run_id TEXT);
CREATE TABLE IF NOT EXISTS deduction(id INTEGER PRIMARY KEY, network TEXT, month TEXT, site TEXT, reason TEXT,
    qty INT, amount REAL, basis TEXT, claim_status TEXT, claimed_ts TEXT, outcome TEXT, amount_claimed REAL,
    UNIQUE(network, month, site, reason));
CREATE TABLE IF NOT EXISTS reconciliation(id INTEGER PRIMARY KEY, network TEXT, week TEXT, sent_ts TEXT, rows INT, body TEXT);
CREATE TABLE IF NOT EXISTS invoice(network TEXT, month TEXT, received TEXT, qty INT, amount REAL, PRIMARY KEY(network, month));
CREATE TABLE IF NOT EXISTS claim(id INTEGER PRIMARY KEY, network TEXT, month TEXT, status TEXT, amount REAL,
    approved_by TEXT, sent_ts TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS calendar_event(id INTEGER PRIMARY KEY, network TEXT, month TEXT, kind TEXT, title TEXT,
    due TEXT, done_ts TEXT);
CREATE TABLE IF NOT EXISTS warning(id INTEGER PRIMARY KEY, network TEXT, ts TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS notification(id INTEGER PRIMARY KEY, to_role TEXT, kind TEXT, text TEXT, ts TEXT, link TEXT, read INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS doc_chunk(id INTEGER PRIMARY KEY, doc TEXT, network TEXT, clause TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS task(id INTEGER PRIMARY KEY, thread_id TEXT, graph TEXT, role TEXT, title TEXT,
    payload TEXT, status TEXT, created TEXT, link TEXT);
CREATE TABLE IF NOT EXISTS brief(date TEXT PRIMARY KEY, run_id TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS agent_run(id TEXT PRIMARY KEY, graph TEXT, started TEXT, mode TEXT, status TEXT, title TEXT);
CREATE TABLE IF NOT EXISTS agent_step(id INTEGER PRIMARY KEY, run_id TEXT, node TEXT, kind TEXT, input TEXT,
    output TEXT, ms INT, note TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS chat_turn(id INTEGER PRIMARY KEY, thread TEXT, role TEXT, text TEXT, ts TEXT, run_id TEXT);
CREATE TABLE IF NOT EXISTS partner_cfg(network TEXT PRIMARY KEY, click_window_d INT, view_window_d INT,
    reengage_window_d INT, vta_share REAL, ts TEXT);
CREATE TABLE IF NOT EXISTS alert(id INTEGER PRIMARY KEY, day TEXT, kind TEXT, network TEXT, to_role TEXT, channel TEXT,
    text TEXT, ts TEXT, UNIQUE(day, kind, network));
CREATE TABLE IF NOT EXISTS event_note(id INTEGER PRIMARY KEY, date TEXT, metric TEXT, title TEXT, fact REAL, plan REAL,
    text TEXT, author_role TEXT, ts TEXT, UNIQUE(date, metric));
CREATE TABLE IF NOT EXISTS ml_model(version INTEGER PRIMARY KEY, created TEXT, metrics TEXT, active INT, blob BLOB);
"""
