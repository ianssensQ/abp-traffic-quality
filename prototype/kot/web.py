"""Интерфейс КОТ: FastAPI + Jinja2 + HTMX. Экраны S-01…S-12 (ТЗ §9) в упрощённом виде."""
from __future__ import annotations

import json
import threading
import traceback
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from fastapi.templating import Jinja2Templates

from . import agent, db, ingest, llm, rules, sim
from .mock_api import mock

BASE = Path(__file__).resolve().parent
from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app):
    ensure_world()
    yield


app = FastAPI(title="КОТ — прототип", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
app.mount("/mock", mock)
tpl = Jinja2Templates(directory=BASE / "templates")
tpl.env.filters["rub"] = agent.rub
tpl.env.filters["pct"] = agent.pct
tpl.env.filters["num"] = lambda x: f"{x:,.0f}".replace(",", " ") if isinstance(x, (int, float)) else x
tpl.env.filters["fromjson"] = lambda s: json.loads(s) if s else {}
ROLES = agent.ROLE
LOCK = threading.RLock()  # одно изменение состояния за раз: двойной клик не запускает граф дважды


def locked(fn, *a):
    with LOCK:
        return fn(*a)


def ensure_world():
    ok = False
    if db.KOT_DB.exists() and db.WORLD_DB.exists():
        with db.kot() as con:
            ok = bool(db.one(con, "SELECT 1 FROM sqlite_master WHERE name='settings'")) and bool(db.one(con, "SELECT 1 FROM settings WHERE key='sim_now'"))
    if not ok:
        sim.reset()
        sim.tick()


def ctx(request: Request, **kw):
    role = request.cookies.get("role", "buyer")
    with db.kot() as con:
        n_tasks = db.one(con, "SELECT COUNT(*) n FROM task WHERE status='открыта' AND role=?", role)["n"]
        n_notes = db.one(con, "SELECT COUNT(*) n FROM notification WHERE read=0 AND to_role=?", role)["n"]
        faults = [r["key"] for r in db.rows(con, "SELECT key FROM settings WHERE key LIKE 'fault_%' AND value='true'")]
    return {"request": request, "role": role, "roles": ROLES, "now": db.now(), "n_tasks": n_tasks, "n_notes": n_notes,
            "llm_mode": llm.mode(), "faults": faults, **kw}


@app.exception_handler(Exception)
async def on_error(request: Request, exc: Exception):
    """FT-26: понятная ошибка вместо падения. Детали — в трассе сервера."""
    traceback.print_exc()
    return HTMLResponse(f"<div class='toast toast-error' role='alert'>Ошибка: {type(exc).__name__}: {str(exc)[:200]}. "
                        f"Часть шагов могла выполниться — проверьте журнал и трассу. <a href='/'>На главную</a></div>", status_code=500)


@app.get("/role/{role}")
def set_role(role: str, back: str = "/"):
    r = RedirectResponse(back, status_code=303)
    r.set_cookie("role", role if role in ROLES else "buyer")
    return r


# ---------------- S-01 Утро ----------------
@app.get("/", response_class=HTMLResponse)
def morning(request: Request):
    ensure_world()
    with db.kot() as con:
        b = db.one(con, "SELECT * FROM brief ORDER BY date DESC LIMIT 1")
        day = b["date"] if b else None
        signals = db.rows(con, "SELECT * FROM signal WHERE date=? ORDER BY money_at_risk DESC", day) if day else []
        pf = rules.plan_fact(con, day) if day else None
        errors = db.rows(con, "SELECT * FROM ingest_log WHERE status='ошибка' ORDER BY ts DESC LIMIT 5")
        tasks = db.rows(con, "SELECT * FROM task WHERE status='открыта' ORDER BY id DESC")
        notes = db.rows(con, "SELECT * FROM notification ORDER BY id DESC LIMIT 8")
    return tpl.TemplateResponse(request, "morning.html", ctx(request, brief=json.loads(b["body"]) if b else None, b=b,
                                signals=signals, pf=pf, errors=errors, tasks=tasks, notes=notes))


# ---------------- S-02 Задачи ----------------
@app.get("/tasks", response_class=HTMLResponse)
def tasks(request: Request, all: int = 0):
    role = request.cookies.get("role", "buyer")
    with db.kot() as con:
        q = "SELECT * FROM task WHERE status='открыта'" + ("" if all else " AND role=?") + " ORDER BY id DESC"
        rows = db.rows(con, q, *([] if all else [role]))
        done = db.rows(con, "SELECT * FROM task WHERE status='закрыта' ORDER BY id DESC LIMIT 15")
        notes = db.rows(con, "SELECT * FROM notification WHERE to_role=? ORDER BY id DESC", role)
        con.execute("UPDATE notification SET read=1 WHERE to_role=?", (role,))
    return tpl.TemplateResponse(request, "tasks.html", ctx(request, tasks=rows, done=done, notes=notes, all=all))


@app.get("/task/{thread:path}", response_class=HTMLResponse)
def task(request: Request, thread: str):
    with db.kot() as con:
        t = db.one(con, "SELECT * FROM task WHERE thread_id=? ORDER BY id DESC LIMIT 1", thread)
    if not t:
        return HTMLResponse("<p>Задачи нет.</p>", 404)
    p = json.loads(t["payload"])
    run_id = None
    try:
        g = agent.graphs()[t["graph"]]
        run_id = g.get_state({"configurable": {"thread_id": thread}}).values.get("run_id")
    except Exception:
        pass
    return tpl.TemplateResponse(request, "task.html", ctx(request, t=t, p=p, run_id=run_id))


@app.post("/task/{thread:path}")
async def task_submit(request: Request, thread: str):
    form = await request.form()
    action = form.get("action")
    with db.kot() as con:
        t = db.one(con, "SELECT * FROM task WHERE thread_id=? AND status='открыта' ORDER BY id DESC LIMIT 1", thread)
    if not t:
        return _go(request, "/tasks?msg=already")  # повторная отправка формы — безопасно
    p = json.loads(t["payload"])
    allowed = {"approve_request": {"approve", "edit", "reject"}, "decide_reply": {"insist", "false_alarm", "escalate"},
               "clarify": {"wait", "disabled"}, "clarify_message": {"approve", "edit", "ignore"},
               "approve_claim": {"approve", "edit", "reject"}, "decide_dispute": {"decide"}}[p["kind"]]
    if action not in allowed:  # FT-26: неизвестное действие не ломает граф
        return HTMLResponse(f"<div class='toast toast-error' role='alert'>Неизвестное действие «{action}». Доступно: {', '.join(sorted(allowed))}.</div>", 400)
    if action in ("reject", "false_alarm") and not (form.get("comment") or "").strip():
        return HTMLResponse("<div class='toast toast-error' role='alert'>Укажите причину. Без неё агент не сможет учесть решение в похожих случаях.</div>", 400)
    value = {"action": action, "comment": form.get("comment", ""), "text": form.get("text") if action == "edit" else None}
    if p["kind"] == "decide_dispute":
        value = {"action": "decide", "choices": {a["site"]: form.get(f"c_{a['site']}", a["recommendation"]) for a in p["analysis"]},
                 "comments": {a["site"]: form.get(f"m_{a['site']}", "") for a in p["analysis"]}}
    await run_in_threadpool(locked, agent.resume, thread, value)
    return _go(request, f"/tasks?done={thread}")


def _go(request: Request, url: str):
    if request.headers.get("HX-Request"):
        return Response(status_code=200, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


# ---------------- S-03 Карточка площадки + вопрос агенту ----------------
@app.get("/signal/{net}/{site}", response_class=HTMLResponse)
def signal(request: Request, net: str, site: str):
    with db.kot() as con:
        sig = db.one(con, "SELECT * FROM signal WHERE network=? AND site=? ORDER BY date DESC LIMIT 1", net, site)
        last = db.one(con, "SELECT MAX(date) d FROM site_day WHERE network=? AND site=? AND installs>0", net, site)["d"]
        f = rules.site_features(con, net, site, last) if last else None
        hits = rules.rule_hits(f) if f else []
        days = db.rows(con, "SELECT * FROM site_day WHERE network=? AND site=? ORDER BY date DESC LIMIT 14", net, site)
        journal = db.rows(con, "SELECT * FROM fact_journal WHERE network=? AND site=?", net, site)
        reqs = db.rows(con, "SELECT * FROM net_request WHERE network=? AND site=? ORDER BY id", net, site)
        decisions = db.rows(con, "SELECT * FROM decision WHERE object=? ORDER BY id", f"{net}:{site}")
        msgs = db.rows(con, "SELECT * FROM net_message WHERE network=? AND text LIKE ? ORDER BY msg_no", net, f"%{site}%")
        chat = db.rows(con, "SELECT * FROM chat_turn WHERE thread=? ORDER BY id", f"{net}:{site}")
        ded = db.rows(con, "SELECT * FROM deduction WHERE network=? AND site=?", net, site)
    from . import ml
    risk = ml.score(f) if f else None
    th = f"site:{net}:{site}"
    try:
        st = agent.graphs()["site"].get_state({"configurable": {"thread_id": th}})
        run_id = st.values.get("run_id")
        nxt = list(st.next)
    except Exception:
        run_id, nxt = None, []
    return tpl.TemplateResponse(request, "signal.html", ctx(request, net=net, site=site, sig=sig, f=f, hits=hits, days=days,
                                journal=journal, reqs=reqs, decisions=decisions, msgs=msgs, chat=chat, ded=ded, risk=risk,
                                run_id=run_id, nxt=nxt))


@app.post("/ask/{obj:path}", response_class=HTMLResponse)
def ask(request: Request, obj: str, q: str = Form(...)):
    if not q.strip():
        return HTMLResponse("<div class='toast toast-error'>Напишите вопрос.</div>")
    r = locked(agent.ask, obj, q.strip())
    return tpl.TemplateResponse(request, "_answer.html", {"request": request, "q": q, "r": r})


# ---------------- S-06 Месяц: вычеты, претензии, календарь ----------------
@app.get("/month", response_class=HTMLResponse)
def month(request: Request):
    with db.kot() as con:
        ded = db.rows(con, "SELECT * FROM deduction WHERE month='2026-11' ORDER BY network, amount DESC")
        inv = db.rows(con, "SELECT * FROM invoice")
        claims = db.rows(con, "SELECT * FROM claim")
        cal = db.rows(con, "SELECT * FROM calendar_event ORDER BY due")
        crm = db.rows(con, "SELECT * FROM crm_file ORDER BY received")
        recon = db.rows(con, "SELECT * FROM reconciliation ORDER BY id DESC")
    tot = {}
    for d in ded:
        tot[d["network"]] = tot.get(d["network"], 0) + d["amount"]
    return tpl.TemplateResponse(request, "month.html", ctx(request, ded=ded, inv=inv, claims=claims, cal=cal, tot=tot, crm=crm, recon=recon))


@app.get("/plan", response_class=HTMLResponse)
def plan(request: Request):
    with db.kot() as con:
        day = db.one(con, "SELECT MAX(date) d FROM site_day")["d"]
        pf = rules.plan_fact(con, day) if day else None
        daily = db.rows(con, """SELECT s.date, SUM(CASE WHEN network='A' THEN installs-blocked ELSE 0 END) ia,
            SUM(CASE WHEN network='B' THEN orders ELSE 0 END) ob, p.installs_a pa, p.orders_b pb
            FROM site_day s LEFT JOIN media_plan p ON p.date=s.date WHERE s.date>=? GROUP BY s.date ORDER BY s.date DESC""",
                        (day[:7] + "-01") if day else "")
    return tpl.TemplateResponse(request, "plan.html", ctx(request, pf=pf, daily=daily))


# ---------------- Журнал ----------------
@app.get("/journal", response_class=HTMLResponse)
def journal(request: Request):
    with db.kot() as con:
        facts = db.rows(con, "SELECT * FROM fact_journal ORDER BY confirmed_ts")
        decisions = db.rows(con, "SELECT * FROM decision ORDER BY id DESC")
        reqs = db.rows(con, "SELECT * FROM net_request ORDER BY id DESC")
        msgs = db.rows(con, "SELECT * FROM net_message ORDER BY ts DESC, msg_no DESC LIMIT 40")
    return tpl.TemplateResponse(request, "journal.html", ctx(request, facts=facts, decisions=decisions, reqs=reqs, msgs=msgs))


# ---------------- S-10 Как думала система ----------------
@app.get("/trace", response_class=HTMLResponse)
def traces(request: Request):
    with db.kot() as con:
        runs = db.rows(con, """SELECT r.*, (SELECT COUNT(*) FROM agent_step s WHERE s.run_id=r.id) n,
            (SELECT COUNT(*) FROM agent_step s WHERE s.run_id=r.id AND s.kind='llm') nl FROM agent_run r ORDER BY started DESC, rowid DESC LIMIT 80""")
    return tpl.TemplateResponse(request, "traces.html", ctx(request, runs=runs))


@app.get("/trace/{rid}", response_class=HTMLResponse)
def trace(request: Request, rid: str):
    with db.kot() as con:
        run = db.one(con, "SELECT * FROM agent_run WHERE id=?", rid)
        steps = db.rows(con, "SELECT * FROM agent_step WHERE run_id=? ORDER BY id", rid)
    return tpl.TemplateResponse(request, "trace.html", ctx(request, run=run, steps=steps))


# ---------------- S-12 Пульт демо ----------------
@app.get("/demo", response_class=HTMLResponse)
def demo(request: Request, log: str = ""):
    with db.kot() as con:
        ml_ = db.one(con, "SELECT version, created, metrics FROM ml_model WHERE active=1")
        settings = db.rows(con, "SELECT * FROM settings ORDER BY key")
    return tpl.TemplateResponse(request, "demo.html", ctx(request, ml=ml_, settings=settings, log=log, defaults=rules.DEFAULTS))


JUMPS = {
    "h1": lambda n: n + timedelta(hours=1),
    "h4": lambda n: n + timedelta(hours=4),
    "eod": lambda n: n.replace(hour=19, minute=5),
    "next_morning": lambda n: db.next_workday_start(n).replace(hour=9),
    "close": lambda n: datetime(2026, 12, 7, 12, 0),
}


@app.post("/demo/time")
def demo_time(jump: str = Form(""), to: str = Form("")):
    n = db.now()
    try:
        target = datetime.strptime(to, "%Y-%m-%dT%H:%M") if to else JUMPS[jump](n)
    except (KeyError, ValueError):
        return RedirectResponse("/demo?log=Укажите дату и время или выберите кнопку перехода.", status_code=303)
    if target < n:
        return RedirectResponse("/demo?log=" + "Назад во времени нельзя: сбросьте мир.", status_code=303)
    # Идём по рабочим утрам, чтобы не пропустить ни одного дня
    with LOCK:
        t = n
        while True:
            nxt = db.next_workday_start(t).replace(hour=9)
            if nxt >= target:
                break
            sim.advance(nxt)
            t = nxt
        sim.advance(target)
    return RedirectResponse(f"/?moved=1", status_code=303)


@app.post("/demo/reset")
def demo_reset():
    with LOCK:
        sim.reset()
        sim.tick()
    return RedirectResponse("/", status_code=303)


@app.post("/demo/fault/{key}")
def demo_fault(key: str):
    if key == "tracker":
        cur = db.setting("fault_tracker", False)
        db.set_setting("fault_tracker", not cur)
        ingest.client.post(f"/fault/tracker/{'0' if cur else '1'}")
    elif key == "llm":
        db.set_setting("fault_llm", not db.setting("fault_llm", False))
    return RedirectResponse("/demo", status_code=303)


@app.post("/demo/llm/{m}")
def demo_llm(m: str):
    db.set_setting("llm_mode", m)
    return RedirectResponse("/demo", status_code=303)


@app.post("/demo/setting")
def demo_setting(key: str = Form(...), value: float = Form(...)):
    if key in rules.DEFAULTS:
        db.set_setting(key, value)
    return RedirectResponse("/demo", status_code=303)


@app.post("/demo/rerun")
def demo_rerun():
    with db.kot() as con:
        con.execute("DELETE FROM brief WHERE date=(SELECT MAX(date) FROM brief)")
    with LOCK:
        sim.tick()
    return RedirectResponse("/", status_code=303)
