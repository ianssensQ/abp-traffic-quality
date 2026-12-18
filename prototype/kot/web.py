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
ROLES = {**agent.ROLE, "client": "Клиент"}  # клиент только смотрит свой отчёт, задач у него нет
LOCK = threading.RLock()  # одно изменение состояния за раз: двойной клик не запускает граф дважды


def locked(fn, *a):
    with LOCK:
        return fn(*a)


def ensure_world():
    ok = False
    if db.KOT_DB.exists() and db.WORLD_DB.exists():
        with db.kot() as con:
            ok = bool(db.one(con, "SELECT 1 FROM sqlite_master WHERE name='settings'")) and bool(db.one(con, "SELECT 1 FROM settings WHERE key='sim_now'"))
        if ok:  # мир старой версии (нет таблиц бэклога v1.5) — пересоздаём
            with db.world() as w:
                ok = bool(db.one(w, "SELECT 1 FROM sqlite_master WHERE name='w_partner_cfg'"))  # признак мира v1.5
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
    if role == "client":
        back = "/client"  # у клиента один экран
    elif back == "/client" or not back.startswith("/"):
        back = "/"
    r = RedirectResponse(back, status_code=303)
    r.set_cookie("role", role if role in ROLES else "buyer")
    return r


# ---------------- S-01 Сводка ----------------
@app.get("/", response_class=HTMLResponse)
def morning(request: Request):
    if request.cookies.get("role") == "client":
        return RedirectResponse("/client", status_code=303)
    ensure_world()
    with db.kot() as con:
        b = db.one(con, "SELECT * FROM brief ORDER BY date DESC LIMIT 1")
        day = b["date"] if b else None
        signals = db.rows(con, "SELECT * FROM signal WHERE date=? ORDER BY money_at_risk DESC", day) if day else []
        pf = rules.plan_fact(con, day) if day else None
        since = (db.now() - timedelta(hours=24)).strftime(db.TS)  # только свежие сбои, старые — в журнале загрузок
        errors = db.rows(con, "SELECT * FROM ingest_log WHERE status='ошибка' AND ts>=? ORDER BY ts DESC LIMIT 5", since)
        role = request.cookies.get("role", "buyer")
        tasks = db.rows(con, "SELECT * FROM task WHERE status='открыта' AND role=? ORDER BY id DESC", role)
        notes = db.rows(con, "SELECT * FROM notification WHERE to_role=? ORDER BY id DESC LIMIT 3", role)
        alerts = db.rows(con, "SELECT * FROM alert WHERE day=? ORDER BY id", day) if day else []
        partner = rules.partner_issues(con)
    return tpl.TemplateResponse(request, "morning.html", ctx(request, brief=json.loads(b["body"]) if b else None, b=b,
                                signals=signals, pf=pf, errors=errors, tasks=tasks, notes=notes, alerts=alerts, partner=partner))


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
    tid = form.get("tid")
    if not t or (tid and str(t["id"]) != tid):
        return _go(request, "/tasks?msg=already")  # форма устарела: эту задачу уже решили
    p = json.loads(t["payload"])
    role = request.cookies.get("role", "buyer")
    if role != t["role"]:  # решение принимает только роль, которой назначена задача (регламент Р2)
        return HTMLResponse(f"<div class='toast toast-error' role='alert'>Решает {ROLES[t['role']]}. "
                            f"Вы вошли как {ROLES.get(role, role)} — переключите роль в шапке.</div>", 403)
    allowed = {"approve_request": {"approve", "edit", "reject"}, "decide_reply": {"insist", "false_alarm", "escalate"},
               "clarify": {"wait", "disabled"}, "clarify_message": {"approve", "edit", "ignore"},
               "approve_claim": {"approve", "edit", "reject"}, "decide_dispute": {"decide"},
               "confirm_fact": {"confirm", "reject"}, "approve_recon": {"approve", "reject"},
               "approve_answer": {"approve", "edit", "reject"}, "event_note": {"note", "skip"}}[p["kind"]]
    if action not in allowed:  # FT-26: неизвестное действие не ломает граф
        return HTMLResponse(f"<div class='toast toast-error' role='alert'>Неизвестное действие «{action}». Доступно: {', '.join(sorted(allowed))}.</div>", 400)
    if action in ("reject", "false_alarm") and p["kind"] != "approve_recon" and not (form.get("comment") or "").strip():
        return HTMLResponse("<div class='toast toast-error' role='alert'>Укажите причину. Без неё агент не сможет учесть решение в похожих случаях.</div>", 400)
    text = (form.get("text") or "").replace("\r\n", "\n")
    if action == "approve" and text and p.get("draft") and text.strip() != p["draft"].strip():
        action = "edit"  # человек поправил текст и нажал «как есть» — правка не теряется
    if action == "approve" and p.get("blocked"):
        return HTMLResponse("<div class='toast toast-error' role='alert'>Отправка заблокирована: исправьте текст по замечаниям проверки.</div>", 400)
    if action == "note" and not text.strip():
        return HTMLResponse("<div class='toast toast-error' role='alert'>Напишите, что случилось, или нажмите «Пропустить».</div>", 400)
    value = {"action": action, "comment": form.get("comment", ""), "text": text if action in ("edit", "note") else None, "by": role}
    if p["kind"] == "decide_dispute":
        choices = {a["site"]: form.get(f"c_{a['site']}", a["recommendation"]) for a in p["analysis"]}
        if not set(choices.values()) <= {"keep", "concede", "partial"}:
            return HTMLResponse("<div class='toast toast-error' role='alert'>Неизвестное решение по площадке. Выберите из списка.</div>", 400)
        value = {"action": "decide", "by": role, "choices": choices,
                 "comments": {a["site"]: form.get(f"m_{a['site']}", "") for a in p["analysis"]}}
    done = await run_in_threadpool(locked, _resume_once, t["id"], thread, value)
    return _go(request, f"/tasks?done={thread}" if done else "/tasks?msg=already")


def _resume_once(task_id: int, thread: str, value: dict) -> bool:
    """Под блокировкой: задача всё ещё открыта → продолжаем граф. Двойной клик второй раз ничего не делает."""
    with db.kot() as con:
        if not db.one(con, "SELECT 1 FROM task WHERE id=? AND status='открыта'", task_id):
            return False
    agent.resume(thread, value)
    return True


def _go(request: Request, url: str):
    if request.headers.get("HX-Request"):
        return Response(status_code=200, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


# ---------------- S-02 Площадки (сигналы) ----------------
def _signals(con, network: str = "", status: str = ""):
    q = """SELECT s.* FROM signal s WHERE s.date=(SELECT MAX(date) FROM signal x WHERE x.network=s.network AND x.site=s.site)"""
    a = []
    if network:
        q += " AND s.network=?"; a.append(network)
    if status:
        q += " AND s.status=?"; a.append(status)
    return db.rows(con, q + " ORDER BY s.money_at_risk DESC", *a)


@app.get("/sites", response_class=HTMLResponse)
def sites(request: Request, network: str = "", status: str = ""):
    with db.kot() as con:
        rows = _signals(con, network, status)
        statuses = [r["status"] for r in db.rows(con, "SELECT DISTINCT status FROM signal ORDER BY status")]
    return tpl.TemplateResponse(request, "sites.html", ctx(request, rows=rows, network=network, status=status, statuses=statuses))


# ---------------- Внутренний API (ТЗ §5.5, только чтение + resume) ----------------
@app.get("/api/morning")
def api_morning():
    with db.kot() as con:
        b = db.one(con, "SELECT * FROM brief ORDER BY date DESC LIMIT 1")
        return {"date": b["date"] if b else None, "brief": json.loads(b["body"]) if b else None,
                "plan_fact": rules.plan_fact(con, b["date"]) if b else None}


@app.get("/api/signals")
def api_signals(network: str = "", status: str = ""):
    with db.kot() as con:
        return [dict(r) for r in _signals(con, network, status)]


@app.get("/api/tasks")
def api_tasks(role: str = "buyer"):
    with db.kot() as con:
        return [dict(r) for r in db.rows(con, "SELECT id, thread_id, graph, role, title, created FROM task WHERE status='открыта' AND role=?", role)]


@app.get("/api/runs/{rid}")
def api_run(rid: str):
    with db.kot() as con:
        return {"run": db.one(con, "SELECT * FROM agent_run WHERE id=?", rid),
                "steps": db.rows(con, "SELECT node, kind, input, output, ms, note FROM agent_step WHERE run_id=? ORDER BY id", rid)}


@app.get("/api/deductions")
def api_deductions(month: str = "2026-11"):
    with db.kot() as con:
        return [dict(r) for r in db.rows(con, "SELECT * FROM deduction WHERE month=? ORDER BY network, amount DESC", month)]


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


# ---------------- Отчёт клиента ----------------
@app.get("/client", response_class=HTMLResponse)
def client(request: Request):
    """Экран клиента (рекламодателя): план-факт, качество трафика, сколько не платим за фрод, что нужно от клиента."""
    with db.kot() as con:
        day = db.one(con, "SELECT MAX(date) d FROM site_day")["d"]
        pf = rules.plan_fact(con, day) if day else None
        month = day[:7] if day else ""
        n_sig = db.one(con, "SELECT COUNT(DISTINCT network||site) n FROM signal WHERE date LIKE ?", month + "%")["n"]
        facts = db.rows(con, "SELECT * FROM fact_journal ORDER BY confirmed_ts")
        ded = db.rows(con, """SELECT network, SUM(amount) amount, SUM(qty) qty,
            SUM(CASE WHEN claim_status='заявлена' THEN amount ELSE 0 END) claimed FROM deduction WHERE month=? GROUP BY network""", month)
        claims = {r["network"]: r for r in db.rows(con, "SELECT * FROM claim WHERE month=?", month)}
        crm = db.one(con, "SELECT * FROM crm_file ORDER BY received DESC LIMIT 1")
        prev = db.one(con, "SELECT MAX(month) m FROM deduction WHERE month<?", month)["m"]
        prev_ded = db.rows(con, "SELECT network, SUM(amount) amount FROM deduction WHERE month=? GROUP BY network", prev) if prev else []
        prev_claims = {r["network"]: r for r in db.rows(con, "SELECT * FROM claim WHERE month=?", prev)} if prev else {}
    since = (db.now() - timedelta(days=7)).strftime(db.TS)
    crm_ok = bool(crm and crm["status"] == "принят" and crm["received"] >= since)
    return tpl.TemplateResponse(request, "client.html", ctx(request, pf=pf, day=day, month=month, n_sig=n_sig, facts=facts,
                                ded=ded, claims=claims, crm=crm, crm_ok=crm_ok,
                                prev=prev, prev_ded=prev_ded, prev_claims=prev_claims))


@app.get("/plan", response_class=HTMLResponse)
def plan(request: Request):
    with db.kot() as con:
        day = db.one(con, "SELECT MAX(date) d FROM site_day")["d"]
        pf = rules.plan_fact(con, day) if day else None
        daily = db.rows(con, """SELECT s.date, SUM(CASE WHEN network='A' THEN installs-blocked ELSE 0 END) ia,
            SUM(CASE WHEN network='B' THEN orders ELSE 0 END) ob, p.installs_a pa, p.orders_b pb
            FROM site_day s LEFT JOIN media_plan p ON p.date=s.date WHERE s.date>=? GROUP BY s.date ORDER BY s.date DESC""",
                        (day[:7] + "-01") if day else "")
        events = {}
        for e in db.rows(con, "SELECT * FROM event_note WHERE date LIKE ? ORDER BY date, metric", (day[:7] + "-%") if day else ""):
            events.setdefault(e["date"], []).append(e)  # в один день может быть событие и по установкам, и по заказам
    return tpl.TemplateResponse(request, "plan.html", ctx(request, pf=pf, daily=daily, events=events))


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
def traces(request: Request, graph: str = ""):
    with db.kot() as con:
        runs = db.rows(con, """SELECT r.*, (SELECT COUNT(*) FROM agent_step s WHERE s.run_id=r.id) n,
            (SELECT COUNT(*) FROM agent_step s WHERE s.run_id=r.id AND s.kind='llm') nl FROM agent_run r
            WHERE (?='' OR r.graph=?) ORDER BY started DESC, rowid DESC LIMIT 80""", graph, graph)
    return tpl.TemplateResponse(request, "traces.html", ctx(request, runs=runs, graph=graph))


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
