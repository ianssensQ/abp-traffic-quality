"""ИИ-агент КОТ на LangGraph. Три графа и диалог.

morning  — утро: сбор, правила, ML, план-факт, сводка (навыки A, B, C, F).
recon    — сверка недели: файл сети → проверка «только эта сеть» → UA-менеджер отправляет (FT-12).
site     — площадка: запрос сети → подтверждение человека → ожидание → разбор ответа → журнал (навыки D, E, H).
claim    — закрытие месяца: расчёт → претензия с опорой на договор (RAG) → подтверждение → спор (навыки G, H).
clarify  — непонятное сообщение сети: агент задаёт уточняющий вопрос человеку.
event    — день резко ушёл от плана: агент спрашивает человека «что случилось» и пишет ответ в календарь (BL-05).
ask      — вопрос человека агенту по карточке (FT-27): маршрутизация на инструменты.

Правило: LLM и interrupt — в разных узлах. Узел с interrupt ничего не меняет в данных.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Literal, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel, Field

from . import db, ingest, ml, rag, rules
from .llm import call, trace

ROLE = {"buyer": "UA-менеджер", "head": "Руководитель закупки", "am": "Аккаунт-менеджер"}


def rub(x) -> str:
    return f"{x:,.0f}".replace(",", " ") + " ₽"


def lc(t: str) -> str:
    return t[:1].lower() + t[1:]


def num(x) -> str:
    return f"{x:,.0f}".replace(",", " ")


def pct(x) -> str:
    return f"{x * 100:.1f}".replace(".", ",") + "%"


class S(TypedDict, total=False):
    run_id: str
    day: str
    net: str
    site: str
    month: str
    signal: dict
    errors: list
    data: dict
    draft: dict
    decision: dict
    reply: dict
    cls: dict
    rec: dict
    round: int
    objections: list
    analysis: list
    outcome: str
    msg: dict


def new_run(graph: str, title: str) -> str:
    rid = f"{graph}-{uuid.uuid4().hex[:8]}"
    with db.kot() as con:
        con.execute("INSERT INTO agent_run VALUES (?,?,?,?,?,?)",
                    (rid, graph, db.now().strftime(db.TS), __import__("kot.llm", fromlist=["mode"]).mode(), "идёт", title))
    return rid


def code(name):
    """Кодовая нода: пишет вход и выход в трассу."""
    def deco(fn):
        def wrapped(state: S):
            t0 = time.time()
            out = fn(state) or {}
            trace(state.get("run_id", "-"), name, "code", {k: state.get(k) for k in ("net", "site", "day", "month") if state.get(k)},
                  out, int((time.time() - t0) * 1000))
            return out
        wrapped.__name__ = name
        return wrapped
    return deco


def notify(role, kind, text, link=""):
    with db.kot() as con:
        con.execute("INSERT INTO notification(to_role, kind, text, ts, link) VALUES (?,?,?,?,?)",
                    (role, kind, text, db.now().strftime(db.TS), link))


# =====================================================================
# 1. УТРО
# =====================================================================

class BriefItem(BaseModel):
    text: str = Field(description="Одна мысль, до 25 слов, по-русски")
    numbers: list[str] = Field(description="Числа из текста, ровно как в данных")
    link: str


class Brief(BaseModel):
    headline: str
    items: list[BriefItem]


@code("collect")
def m_collect(s: S):
    yday = (db.now().date() - timedelta(days=1))
    with db.kot() as con:
        last = db.one(con, "SELECT MAX(date) d FROM ingest_log WHERE source='трекер' AND status='ok'")["d"]
    d = min(date.fromisoformat(last) + timedelta(days=1), yday) if last else date(2026, 10, 26)
    errors = []
    while d <= yday:
        r = ingest.ingest_day(d.isoformat())
        errors += r["errors"]
        d += timedelta(days=1)
    e = ingest.pull_partner_config()
    if e and not any(x.startswith("трекер") for x in errors):  # трекер уже упал — вторую строку о нём не пишем
        errors.append(e)
    crm = ingest.pull_crm()
    for f in crm:
        if f["status"] != "принят":
            errors.append(f"CRM: файл {f['name']} {f['status']} — {f['reason']}")
    return {"day": yday.isoformat(), "errors": errors, "data": {"crm": crm}}


@code("detect")
def m_detect(s: S):
    day = s["day"]
    found = []
    with db.kot() as con:
        if not db.one(con, "SELECT 1 FROM site_day WHERE date=?", day):
            return {"data": {**s["data"], "signals": [], "no_data": True}}
        off = rules.disabled_sites(con)
        kept = {r["object"] for r in db.rows(con, "SELECT object FROM decision WHERE type='Ложная тревога'")}
        sites = db.rows(con, "SELECT DISTINCT network, site FROM site_day WHERE date=?", day)
        for x in sites:
            if (x["network"], x["site"]) in off:
                continue
            f = rules.site_features(con, x["network"], x["site"], day)
            if not f:
                continue
            hits = rules.rule_hits(f)
            risk = ml.score(f)
            strong = [h for h in hits if h["strength"] == "strong"]
            obj = f"{x['network']}:{x['site']}"
            if not strong and (obj in kept or not hits):
                continue
            if not strong and (risk["risk"] or 0) < 0.5 and not any(h["rule"] == "high_cr" for h in hits):
                continue
            action = "Отключить площадку у сети" if strong else "Запросить пояснение у сети"
            role = "head" if f["share"] > rules.thr("big_site_share") else "buyer"
            sig = {"date": day, "network": x["network"], "site": x["site"], "rules": hits, "risk": risk["risk"],
                   "top": risk["top"], "money": f["spend"], "action": action, "role": role, "share": f["share"],
                   "installs": f["installs"], "cr": f["cr"]}
            con.execute("""INSERT OR REPLACE INTO signal(date, network, site, rules, risk, top_features, money_at_risk, action, status, assignee_role)
                           VALUES (?,?,?,?,?,?,?,?,COALESCE((SELECT status FROM signal WHERE network=? AND site=? ORDER BY date DESC LIMIT 1),'новый'),?)""",
                        (day, x["network"], x["site"], json.dumps(hits, ensure_ascii=False), risk["risk"],
                         json.dumps(risk["top"], ensure_ascii=False), f["spend"], action, x["network"], x["site"], role))
            found.append(sig)
        rules.recompute_deductions(con)
    found.sort(key=lambda z: -z["money"])
    return {"data": {**s["data"], "signals": found}}


@code("plan_fact")
def m_plan(s: S):
    with db.kot() as con:
        pf = rules.plan_fact(con, s["day"])
        ded = db.one(con, "SELECT COALESCE(SUM(amount),0) a, COUNT(*) n FROM deduction WHERE month=?", s["day"][:7])
    return {"data": {**s["data"], "plan": pf, "deductions": ded}}


@code("alerts")
def m_alerts(s: S):
    """BL-02, BL-04, BL-05. Алерты (перерасход, всплеск фрода), настройки партнёров, дни с сильным отклонением от плана.
    Алерт уходит в почту/мессенджер (в прототипе — заглушка: запись в таблицу alert) и виден на Сводке."""
    day, sent, cfg_new = s["day"], [], {}
    if s["data"].get("no_data"):  # нет данных за вчера: не считаем ни алерты, ни события — иначе ложное «−100%»
        return {"data": {**s["data"], "alerts": [], "partner": [], "events": []}}
    with db.kot() as con:
        al = rules.alerts(con, day)
        cfg = rules.partner_issues(con)
        for a in al + [{**c, "kind": "cfg_" + c["kind"], "roles": ["head"], "link": "/"} for c in cfg]:
            key_day = day[:7] if a["kind"].startswith("cfg_") else day  # настройки партнёра — раз в месяц, алерты — раз в день
            cur = con.execute("INSERT OR IGNORE INTO alert(day, kind, network, to_role, channel, text, ts) VALUES (?,?,?,?,?,?,?)",
                              (key_day, a["kind"], a["network"], ",".join(a["roles"]), "почта (заглушка)", a["text"], db.now().strftime(db.TS)))
            if cur.rowcount and a["kind"].startswith("cfg_"):
                cfg_new.setdefault(a["network"], []).append(a["text"])
            elif cur.rowcount:
                sent.append(a)
        events = rules.plan_events(con, s["data"]["plan"])
    for a in sent:
        for r in a["roles"]:
            notify(r, "алерт", a["text"], a["link"])
    for net, texts in cfg_new.items():  # одно уведомление на сеть, а не на каждый пункт
        notify("head", "алерт", f"Сеть {net}: настройки в трекере расходятся с договором и регламентом — " + "; ".join(texts) + ".", "/")
    return {"data": {**s["data"], "alerts": al, "partner": cfg, "events": events}}


@code("weekly_reconciliation")
def m_weekly(s: S):
    """FT-12. По понедельникам агент готовит файл сверки для каждой сети. Отправляет UA-менеджер (граф recon)."""
    if db.now().weekday() != 0:
        return {}
    day = date.fromisoformat(s["day"])
    week = f"{(day - timedelta(days=6)).isoformat()}…{day.isoformat()}"
    started = [net for net in ("A", "B") if start_recon(net, week)]
    return {"outcome": f"файлы сверки подготовлены: {', '.join(started) or 'нет новых строк'}"}


def m_route(s: S):
    """Маршрутизация: нет данных за вчера → короткая сводка о сбое; иначе обычная."""
    return "degraded" if s["data"].get("no_data") else "brief"


def _brief_stub(s: S) -> dict:
    d = s["data"]
    items = []
    for e in s.get("errors", []):
        items.append({"text": f"Внимание: {e}. Сводка собрана без этих данных.", "numbers": [], "link": "/month" if e.startswith("CRM") else "/demo"})
    for z in d["signals"][:6]:
        main = z["rules"][0]["text"] if z["rules"] else "высокий риск по ML"
        who = ROLE[z["role"]]
        items.append({"text": f"Сеть {z['network']}, площадка {z['site']}: {lc(main)}. Под риском {rub(z['money'])} за 7 дней. Решает: {who}.",
                      "numbers": [rub(z["money"])], "link": f"/signal/{z['network']}/{z['site']}"})
    for a in d.get("alerts", []):
        items.append({"text": f"Алерт. {a['text']}", "numbers": [], "link": a["link"]})
    for p in d["plan"]["items"]:
        if p["lag"]:
            f_ = rub if p["key"] == "sp" else num
            need = f" Чтобы выйти на план, нужно {f_(p['need_per_day'])} в день; сейчас темп {f_(p['pace7'])} в день." if p["days_left"] else ""
            items.append({"text": f"{p['title']}: факт с начала месяца отстаёт от плана на {pct(-p['dev'])}. Прогноз на месяц — {num(p['forecast'])} при плане {num(p['plan_month'])}.{need}",
                          "numbers": [pct(-p["dev"])], "link": "/plan"})
    if d.get("partner"):
        nets = sorted({c["network"] for c in d["partner"]})
        items.append({"text": f"Настройки партнёров расходятся с договором: сеть {', '.join(nets)}, пунктов — {len(d['partner'])}. Основание — п. 7.1 договора и регламент Р7.",
                      "numbers": [], "link": "/"})
    if d["deductions"]["n"]:
        items.append({"text": f"Предварительный расчёт вычетов за месяц: {rub(d['deductions']['a'])}.", "numbers": [rub(d["deductions"]["a"])], "link": "/month"})
    n = len(d["signals"])
    return {"headline": f"Данные за {s['day'][8:10]}.{s['day'][5:7]}: сигналов по площадкам — {n}. План-факт и вычеты обновлены.", "items": items}


def m_brief(s: S):
    d = s["data"]
    facts = {"signals": [{k: z[k] for k in ("network", "site", "money", "action", "role")} | {"rule": z["rules"][0]["text"] if z["rules"] else ""}
                         for z in d["signals"]],
             "plan": d["plan"]["items"], "deductions": d["deductions"], "errors": s.get("errors", []),
             "alerts": d.get("alerts", []), "partner_settings": d.get("partner", [])}
    obj, meta = call(s["run_id"], "write_brief",
                     "Ты аналитик агентства мобильной рекламы. Пиши утреннюю сводку по-русски, коротко, одна мысль в пункте. "
                     "Используй только числа из данных. Не считай сам. Ссылки: /signal/<сеть>/<площадка>, /plan, /month. " + rules.FORMAT,
                     json.dumps(facts, ensure_ascii=False, default=str), Brief, lambda: _brief_stub(s), effort="medium")
    return {"draft": {**obj.model_dump(), "meta": meta}}


@code("verify_numbers")
def m_verify(s: S):
    """Каждое число в тексте должно быть в данных. Пункты с чужими числами убираем (защита от выдумки)."""
    norm = lambda t: re.sub(r"[\s  ]", "", t).replace(".", ",")
    allowed = norm(json.dumps(_brief_stub(s), ensure_ascii=False) + json.dumps(s["data"], ensure_ascii=False, default=str))
    items, dropped, tone = [], 0, 0
    for it in s["draft"]["items"]:
        nums = re.findall(r"\d[\d\s  ]*[,.]?\d*", it["text"])
        ok = all(norm(n) in allowed for n in nums if len(norm(n)) > 1)
        if ok and rules.tone_issues(it["text"]):  # BL-01: приказ вместо вывода — пункт убираем
            tone += 1
        elif ok:
            items.append(it)
        else:
            dropped += 1
    return {"draft": {**s["draft"], "items": items, "dropped": dropped, "dropped_tone": tone}}


@code("degraded")
def m_degraded(s: S):
    return {"draft": {"headline": f"Нет данных трекера за {s['day']}. Сводка не собрана.",
                      "items": [{"text": f"Источник: {e}. Повторим сбор при следующем запуске.", "numbers": [], "link": "/demo"} for e in s.get("errors", [])],
                      "meta": {"mode": "code"}}}


@code("save_brief")
def m_save(s: S):
    with db.kot() as con:
        con.execute("INSERT OR REPLACE INTO brief VALUES (?,?,?)", (s["day"], s["run_id"], json.dumps(s["draft"], ensure_ascii=False)))
    started = []
    for z in s["data"].get("signals", []):
        if start_site_case(z):
            started.append(f"{z['network']}:{z['site']}")
    asked = [e["key"] for e in s["data"].get("events", []) if start_event(s["day"], e)]
    return {"outcome": f"запущено дел по площадкам: {len(started)}; вопросов о событиях: {len(asked)}"}


def build_morning():
    g = StateGraph(S)
    g.add_node("collect", m_collect); g.add_node("detect", m_detect); g.add_node("plan_fact", m_plan)
    g.add_node("write_brief", m_brief); g.add_node("verify_numbers", m_verify); g.add_node("degraded", m_degraded)
    g.add_node("save_brief", m_save); g.add_node("weekly_reconciliation", m_weekly)
    g.add_edge(START, "collect"); g.add_edge("collect", "detect"); g.add_edge("detect", "weekly_reconciliation"); g.add_edge("weekly_reconciliation", "plan_fact")
    g.add_node("alerts", m_alerts); g.add_edge("plan_fact", "alerts")
    g.add_conditional_edges("alerts", m_route, {"brief": "write_brief", "degraded": "degraded"})
    g.add_edge("write_brief", "verify_numbers"); g.add_edge("verify_numbers", "save_brief"); g.add_edge("degraded", "save_brief")
    g.add_edge("save_brief", END)
    return g


# =====================================================================
# 2. ПЛОЩАДКА
# =====================================================================

class Draft(BaseModel):
    text: str = Field(description="Сообщение сети, 2–4 предложения, вежливо и по делу")
    numbers: list[str]


class ReplyCls(BaseModel):
    intent: Literal["confirmed_disabled", "refused", "objection", "unclear"]
    site: str = Field(description="Номер площадки, 4 цифры, например 1007")
    disabled_at: str = Field(description="Время отключения ЧЧ:ММ или пусто")
    quote: str = Field(description="Дословная цитата из сообщения сети")


class Rec(BaseModel):
    recommendation: Literal["insist", "false_alarm", "escalate"]
    text: str
    citations: list[str]


def _draft_stub(s: S) -> dict:
    z = s["signal"]
    rule = z["rules"][0]["text"] if z["rules"] else "аномальные показатели"
    if s.get("round", 1) > 1:
        return {"text": f"Повторно по площадке {z['site']}: {lc(rule)}. Это основание для вычета по договору. "
                        f"Просим отключить площадку сегодня и подтвердить в этом чате.", "numbers": []}
    if z["action"].startswith("Отключить"):
        return {"text": f"Коллеги, площадка {z['site']}: {lc(rule)} за 7 дней ({z['installs']} установок). "
                        f"Просим отключить площадку и подтвердить в этом чате время отключения.", "numbers": [str(z["installs"])]}
    return {"text": f"Коллеги, по площадке {z['site']} видим конверсию клик→установка {pct(z['cr'])} — заметно выше остальных. "
                    f"Поясните, пожалуйста, что это за источник трафика.", "numbers": [pct(z["cr"])]}


def s_draft(s: S):
    obj, meta = call(s["run_id"], "draft_request",
                     "Ты UA-менеджер агентства. Напиши короткое сообщение рекламной сети по-русски. Используй только факты и числа из данных.",
                     json.dumps({"signal": s["signal"], "round": s.get("round", 1)}, ensure_ascii=False, default=str),
                     Draft, lambda: _draft_stub(s), effort="low")
    return {"draft": obj.model_dump(), "round": s.get("round", 1)}


def s_approve(s: S):
    z = s["signal"]
    role = z["role"]
    d = interrupt({"kind": "approve_request", "role": role, "title": f"Запрос сети {z['network']} по площадке {z['site']}",
                   "draft": s["draft"]["text"], "signal": z})
    return {"decision": d}


def s_after_approve(s: S):
    return {"approve": "send", "edit": "send", "reject": "rejected"}[s["decision"]["action"]]


@code("send_request")
def s_send(s: S):
    z, d = s["signal"], s["decision"]
    text = d.get("text") or s["draft"]["text"]
    r = ingest.post(f"chat/{z['network']}/messages", {"text": text, "site": z["site"], "kind": "disable"})
    now = db.now()
    with db.kot() as con:
        con.execute("INSERT INTO net_request(network, site, kind, text, sent_ts, deadline_ts, status) VALUES (?,?,?,?,?,?,?)",
                    (z["network"], z["site"], z["action"], text, now.strftime(db.TS),
                     db.add_work_hours(now, 4).strftime(db.TS), "ждём ответа"))
        con.execute("UPDATE signal SET status='в работе' WHERE network=? AND site=?", (z["network"], z["site"]))
        con.execute("INSERT INTO decision(object, type, author_role, ts, comment, agent_run_id) VALUES (?,?,?,?,?,?)",
                    (f"{z['network']}:{z['site']}", "Запрос отправлен" if d["action"] == "approve" else "Запрос исправлен и отправлен",
                     d.get("by") or z["role"], now.strftime(db.TS), d.get("comment", ""), s["run_id"]))
    return {"outcome": f"отправлено, msg_no={r['msg_no']}"}


@code("rejected")
def s_rejected(s: S):
    z, d = s["signal"], s["decision"]
    with db.kot() as con:
        con.execute("UPDATE signal SET status='закрыт' WHERE network=? AND site=?", (z["network"], z["site"]))
        con.execute("INSERT INTO decision(object, type, author_role, ts, comment, agent_run_id) VALUES (?,?,?,?,?,?)",
                    (f"{z['network']}:{z['site']}", "Ложная тревога", d.get("by") or z["role"], db.now().strftime(db.TS),
                     d.get("comment") or "человек отклонил рекомендацию", s["run_id"]))
    return {"outcome": "закрыто как ложная тревога"}


def s_wait(s: S):
    ev = interrupt({"kind": "wait", "net": s["signal"]["network"], "site": s["signal"]["site"]})
    return {"reply": ev}


def s_after_wait(s: S):
    return {"reply": "classify", "reminder": "remind", "escalate": "escalate"}[s["reply"]["event"]]


@code("remind")
def s_remind(s: S):
    z = s["signal"]
    ingest.post(f"chat/{z['network']}/messages", {"text": f"Напоминаем про площадку {z['site']}: ждём подтверждения отключения."})
    with db.kot() as con:
        con.execute("UPDATE net_request SET reminders=reminders+1 WHERE network=? AND site=? AND status='ждём ответа'", (z["network"], z["site"]))
    return {"outcome": "напоминание отправлено"}


@code("escalate")
def s_escalate(s: S):
    z = s["signal"]
    with db.kot() as con:
        con.execute("UPDATE net_request SET status='эскалация' WHERE network=? AND site=? AND status='ждём ответа'", (z["network"], z["site"]))
    notify("head", "эскалация", f"Сеть {z['network']} не подтвердила отключение площадки {z['site']} до конца дня. "
                                f"Напишите руководителю сети (регламент Р3).", f"/signal/{z['network']}/{z['site']}")
    return {"outcome": "эскалация руководителю закупки"}


def _cls_stub(s: S) -> dict:
    t = s["reply"]["text"]
    sites = re.findall(r"\b(\d{4})\b", t)
    site = sites[0] if sites else ""
    tm = re.search(r"(\d{1,2}:\d{2})", t)
    if re.search(r"отключ", t, re.I) and not re.search(r"не отключ", t, re.I):
        return {"intent": "confirmed_disabled", "site": site, "disabled_at": tm.group(1) if tm else "", "quote": t}
    if re.search(r"просим не|OEM|витрин", t, re.I):
        return {"intent": "objection", "site": site, "disabled_at": "", "quote": t}
    if re.search(r"нормально|без изменений|живой", t, re.I):
        return {"intent": "refused", "site": site, "disabled_at": "", "quote": t}
    return {"intent": "unclear", "site": site, "disabled_at": "", "quote": t}


def s_classify(s: S):
    z = s["signal"]
    with db.kot() as con:
        con.execute("UPDATE net_request SET status='ответ получен' WHERE network=? AND site=? AND status IN ('ждём ответа','эскалация')",
                    (z["network"], z["site"]))
    obj, meta = call(s["run_id"], "classify_reply",
                     "Определи, что ответила рекламная сеть на запрос агентства. Цитата — дословно из сообщения.",
                     json.dumps({"request_site": s["signal"]["site"], "message": s["reply"]["text"]}, ensure_ascii=False),
                     ReplyCls, lambda: _cls_stub(s), effort="low")
    c = obj.model_dump()
    c["site"] = (re.findall(r"\d{4}", c["site"]) or [""])[0]
    if c["quote"] not in s["reply"]["text"]:  # цитата должна быть дословной
        c["quote"] = s["reply"]["text"]
    return {"cls": c}


def s_after_cls(s: S):
    c = s["cls"]
    if c["intent"] == "confirmed_disabled" and c["site"] == s["signal"]["site"]:
        return "confirm_fact"
    if c["intent"] == "unclear":
        return "ask_human"
    return "recommend"


def s_confirm_fact(s: S):
    """FT-10: агент предлагает тип ответа, UA-менеджер подтверждает. Только после этого — запись в журнал."""
    z, c = s["signal"], s["cls"]
    d = interrupt({"kind": "confirm_fact", "role": "buyer", "title": f"Подтвердить факт: сеть {z['network']} отключила {z['site']}",
                   "quote": c["quote"], "msg_no": s["reply"].get("msg_no"), "disabled_at": c["disabled_at"] or s["reply"]["ts"][11:16],
                   "signal": z})
    return {"decision": d}


def s_after_confirm(s: S):
    return "journal" if s["decision"]["action"] == "confirm" else "wait"


@code("journal")
def s_journal(s: S):
    z, c, m = s["signal"], s["cls"], s["reply"]
    day = m["ts"][:10]
    ts = f"{day} {c['disabled_at']}" if c["disabled_at"] else m["ts"]
    with db.kot() as con:
        con.execute("INSERT INTO fact_journal(network, site, fact_type, confirmed_ts, msg_no, quote, author, agent_run_id) VALUES (?,?,?,?,?,?,?,?)",
                    (z["network"], z["site"], "disabled", ts, m["msg_no"], c["quote"], "сеть", s["run_id"]))
        con.execute("UPDATE net_request SET status='подтверждено' WHERE network=? AND site=? AND status IN ('ждём ответа','эскалация','ответ получен')", (z["network"], z["site"]))
        con.execute("UPDATE signal SET status='закрыт' WHERE network=? AND site=?", (z["network"], z["site"]))
    if z.get("role") == "head":  # FT-08: крупная площадка отключена → аккаунт-менеджер знает
        notify("am", "крупная площадка", f"Сеть {z['network']} отключила крупную площадку {z['site']} ({pct(z.get('share', 0))} установок сети). "
                                         f"Объём закупки снизится — предупредите клиента.", f"/signal/{z['network']}/{z['site']}")
    return {"outcome": f"факт отключения записан в журнал: {ts}, сообщение №{m['msg_no']}"}


def _rec_stub(s: S, cites) -> dict:
    z, c = s["signal"], s["cls"]
    rnd = s.get("round", 1)
    if c["intent"] == "objection":
        return {"recommendation": "false_alarm",
                "text": f"Сеть объясняет высокую конверсию площадки {z['site']} типом источника. Других признаков фрода нет: "
                        f"только слабый признак (высокий CR). Рекомендую согласиться и закрыть как ложную тревогу. "
                        f"Решение сохраню: похожие сигналы будут ниже.",
                "citations": [x["ref"] for x in cites]}
    if rnd >= 2:
        return {"recommendation": "escalate",
                "text": f"Сеть второй раз не согласна по площадке {z['site']}. По регламенту спор без итога ведёт руководитель закупки. "
                        f"Рекомендую передать дело и учесть площадку в претензии месяца.", "citations": [x["ref"] for x in cites]}
    rule = z["rules"][0]["text"] if z["rules"] else ""
    return {"recommendation": "insist",
            "text": f"Сеть не согласна, но доводов нет. Наши данные: {lc(rule)}. Рекомендую повторить запрос с цифрами.",
            "citations": [x["ref"] for x in cites]}


def s_recommend(s: S):
    z = s["signal"]
    cites = rag.search(s["reply"]["text"] + " " + (z["rules"][0]["text"] if z["rules"] else ""), z["network"], k=2) + \
        [c for c in rag.search(f"площадка {z['site']} ложная тревога высокий CR", z["network"], include_decisions=True, k=3) if c["kind"] == "решение"][:1]
    obj, meta = call(s["run_id"], "recommend",
                     "Ты помогаешь UA-менеджеру решить, что делать с ответом сети. Опирайся на признаки и найденные пункты договора и прошлые решения. " + rules.FORMAT,
                     json.dumps({"signal": z, "reply": s["cls"], "round": s.get("round", 1), "found": cites}, ensure_ascii=False, default=str),
                     Rec, lambda: _rec_stub(s, cites), effort="medium")
    bad = rules.tone_issues(obj.text)
    if bad:  # BL-01: приказ вместо вывода — берём проверенный шаблон и пишем об этом в трассу и в карточку
        llm_rec = obj.recommendation
        obj = Rec(**_rec_stub(s, cites))
        trace(s["run_id"], "tone_check", "code", {"слова": bad, "решение LLM": llm_rec}, {"заменено шаблоном": obj.recommendation},
              note="ответ LLM отклонён: приказ вместо вывода")
        return {"rec": {**obj.model_dump(), "found": cites, "tone_replaced": bad}}
    return {"rec": {**obj.model_dump(), "found": cites}}


def s_decide(s: S):
    z = s["signal"]
    d = interrupt({"kind": "decide_reply", "role": z["role"] if s["rec"]["recommendation"] != "escalate" else "head",
                   "title": f"Ответ сети {z['network']} по площадке {z['site']}", "quote": s["cls"]["quote"], "rec": s["rec"], "signal": z})
    return {"decision": d}


def s_after_decide(s: S):
    a = s["decision"]["action"]
    return {"insist": "redraft", "false_alarm": "rejected", "escalate": "escalate_head"}[a]


@code("redraft")
def s_redraft(s: S):
    return {"round": s.get("round", 1) + 1}


@code("escalate_head")
def s_escalate_head(s: S):
    z = s["signal"]
    with db.kot() as con:
        con.execute("UPDATE net_request SET status='спор у руководителя' WHERE network=? AND site=?", (z["network"], z["site"]))
        con.execute("INSERT INTO decision(object, type, author_role, ts, comment, agent_run_id) VALUES (?,?,?,?,?,?)",
                    (f"{z['network']}:{z['site']}", "Передано руководителю", s["decision"].get("by") or "buyer", db.now().strftime(db.TS),
                     s["decision"].get("comment", "сеть не согласна два раза"), s["run_id"]))
    notify("head", "спор", f"Площадка {z['network']}:{z['site']}: сеть два раза не согласна. Площадка войдёт в претензию месяца.",
           f"/signal/{z['network']}/{z['site']}")
    return {"outcome": "передано руководителю закупки"}


def s_ask_human(s: S):
    d = interrupt({"kind": "clarify", "role": s["signal"]["role"], "title": f"Непонятный ответ сети {s['signal']['network']}",
                   "quote": s["reply"]["text"], "question": "Сеть ответила неясно. Считать площадку отключённой?"})
    return {"decision": d}


def s_after_ask(s: S):
    return {"disabled": "journal_manual", "wait": "wait"}.get(s["decision"]["action"], "wait")


@code("journal_manual")
def s_journal_manual(s: S):
    cls = {**s.get("cls", {}), "disabled_at": "", "quote": s["reply"]["text"]}
    return s_journal({**s, "cls": cls})


def build_site():
    g = StateGraph(S)
    for n, f in [("draft_request", s_draft), ("approve", s_approve), ("send_request", s_send), ("rejected", s_rejected),
                 ("wait", s_wait), ("remind", s_remind), ("escalate", s_escalate), ("classify_reply", s_classify),
                 ("journal", s_journal), ("recommend", s_recommend), ("decide", s_decide), ("redraft", s_redraft),
                 ("escalate_head", s_escalate_head), ("ask_human", s_ask_human), ("journal_manual", s_journal_manual),
                 ("confirm_fact", s_confirm_fact)]:
        g.add_node(n, f)
    g.add_edge(START, "draft_request"); g.add_edge("draft_request", "approve")
    g.add_conditional_edges("approve", s_after_approve, {"send": "send_request", "rejected": "rejected"})
    g.add_edge("send_request", "wait")
    g.add_conditional_edges("wait", s_after_wait, {"classify": "classify_reply", "remind": "remind", "escalate": "escalate"})
    g.add_edge("remind", "wait"); g.add_edge("escalate", "wait")
    g.add_conditional_edges("classify_reply", s_after_cls, {"confirm_fact": "confirm_fact", "ask_human": "ask_human", "recommend": "recommend"})
    g.add_conditional_edges("confirm_fact", s_after_confirm, {"journal": "journal", "wait": "wait"})
    g.add_edge("recommend", "decide")
    g.add_conditional_edges("decide", s_after_decide, {"redraft": "redraft", "rejected": "rejected", "escalate_head": "escalate_head"})
    g.add_edge("redraft", "draft_request")
    g.add_conditional_edges("ask_human", s_after_ask, {"journal_manual": "journal_manual", "wait": "wait"})
    for n in ("journal", "rejected", "escalate_head", "journal_manual"):
        g.add_edge(n, END)
    return g


# =====================================================================
# 3. НЕПОНЯТНОЕ СООБЩЕНИЕ СЕТИ (S15)
# =====================================================================

class Clarify(BaseModel):
    problem: str
    question_to_network: str


def c_analyze(s: S):
    m = s["msg"]
    site = (re.findall(r"\b(\d{4})\b", m["text"]) or ["?"])[0]
    with db.kot() as con:
        known = db.one(con, "SELECT 1 FROM site_day WHERE network=? AND site=? LIMIT 1", m["network"], site)
    stub = lambda: {"problem": (f"Сеть пишет про площадку {site}. У нас нет такой площадки в данных трекера и нет открытого запроса по ней."
                                if not known else f"Сеть пишет про площадку {site}, но открытого запроса по ней нет."),
                    "question_to_network": f"Уточните, пожалуйста, о какой площадке речь: {site} нет в нашем трекере. Возможно, опечатка в номере?"}
    obj, _ = call(s["run_id"], "analyze_message", "Сообщение сети не подходит ни к одному запросу. Объясни проблему и предложи уточняющий вопрос сети.",
                  json.dumps({"message": m, "site_known": bool(known)}, ensure_ascii=False), Clarify, stub, effort="low")
    return {"rec": obj.model_dump()}


def c_ask(s: S):
    d = interrupt({"kind": "clarify_message", "role": "buyer", "title": f"Неясное сообщение сети {s['msg']['network']}",
                   "quote": s["msg"]["text"], "problem": s["rec"]["problem"], "draft": s["rec"]["question_to_network"]})
    return {"decision": d}


@code("close_clarify")
def c_close(s: S):
    d = s["decision"]
    if d["action"] in ("approve", "edit"):
        ingest.post(f"chat/{s['msg']['network']}/messages", {"text": d.get("text") or s["rec"]["question_to_network"]})
        return {"outcome": "уточняющий вопрос отправлен сети, журнал не изменён"}
    return {"outcome": "сообщение отмечено как не требующее действий, журнал не изменён"}


def build_clarify():
    g = StateGraph(S)
    g.add_node("analyze_message", c_analyze); g.add_node("ask", c_ask); g.add_node("close_clarify", c_close)
    g.add_edge(START, "analyze_message"); g.add_edge("analyze_message", "ask"); g.add_edge("ask", "close_clarify"); g.add_edge("close_clarify", END)
    return g


# =====================================================================
# 3a. КАЛЕНДАРЬ СОБЫТИЙ (BL-05)
# =====================================================================

def e_ask(s: S):
    e, day = s["data"]["event"], s["day"]
    dd = f"{day[8:10]}.{day[5:7]}"
    word = "выше" if e["dev"] > 0 else "ниже"
    d = interrupt({"kind": "event_note", "role": "buyer", "title": f"Что случилось {dd}: {lc(e['title'])} {word} плана",
                   "event": e, "day": day,
                   "question": f"{e['title']} за {dd}: {num(e['fact'])} при плане {num(e['plan'])} ({'+' if e['dev'] > 0 else '−'}{pct(abs(e['dev']))}). "
                               f"За прошлые 7 дней в среднем было {num(e['week_avg'])} в день. "
                               f"Что произошло? Ответ попадёт в календарь событий рядом с план-фактом."})
    return {"decision": d}


@code("save_event")
def e_save(s: S):
    d, e = s["decision"], s["data"]["event"]
    if d["action"] != "note" or not (d.get("text") or "").strip():
        return {"outcome": "человек пропустил вопрос"}
    with db.kot() as con:
        con.execute("INSERT OR REPLACE INTO event_note(date, metric, title, fact, plan, text, author_role, ts) VALUES (?,?,?,?,?,?,?,?)",
                    (s["day"], e["key"], e["title"], e["fact"], e["plan"], d["text"].strip(), d.get("by") or "buyer", db.now().strftime(db.TS)))
    return {"outcome": "событие записано в календарь"}


def build_event():
    g = StateGraph(S)
    g.add_node("ask", e_ask); g.add_node("save_event", e_save)
    g.add_edge(START, "ask"); g.add_edge("ask", "save_event"); g.add_edge("save_event", END)
    return g


# =====================================================================
# 3b. ЕЖЕНЕДЕЛЬНАЯ СВЕРКА (FT-12)
# =====================================================================

def foreign_sites(text: str, net: str) -> list[str]:
    """Проверка «только данные этой сети» (Р1): номера площадок другой сети в тексте."""
    other = "B" if net == "A" else "A"
    with db.kot() as con:
        theirs = {r["site"] for r in db.rows(con, "SELECT DISTINCT site FROM site_day WHERE network=?", other)}
    clean = re.sub(r"\d{4}-\d{2}(-\d{2})?|\d{1,2}\.\d{2}\.\d{4}", " ", text)          # даты — не номера площадок
    clean = re.sub(r"\b\d{4}\s*(₽|руб|шт)", " ", clean)                                  # суммы и штуки
    return sorted({x for x in re.findall(r"\b(\d{4})\b", clean) if x in theirs})


@code("build_file")
def r_build(s: S):
    net = s["net"]
    with db.kot() as con:
        rows = db.rows(con, """SELECT site, reason, qty, amount, basis FROM deduction
                              WHERE network=? AND month=? AND claim_status='не заявлена' ORDER BY amount DESC""", net, s["month"])
        facts = db.rows(con, "SELECT site, confirmed_ts, msg_no FROM fact_journal WHERE network=?", net)
    body = "площадка;причина;шт.;сумма;основание" + chr(10) + chr(10).join(
        f"{r['site']};{r['reason']};{r['qty']};{r['amount']:.0f};" +
        next((f"отключение подтверждено {f['confirmed_ts']}, сообщение №{f['msg_no']}" for f in facts if f["site"] == r["site"]), r["basis"])
        for r in rows)
    return {"data": {"rows": [dict(r) for r in rows], "body": body, "total": sum(r["amount"] for r in rows)}}


@code("check_file")
def r_check(s: S):
    bad = foreign_sites(s["data"]["body"], s["net"])
    return {"data": {**s["data"], "issues": [f"в файле площадки другой сети: {', '.join(bad)}"] if bad else []}}


def r_approve(s: S):
    d = s["data"]
    v = interrupt({"kind": "approve_recon", "role": "buyer", "title": f"Сверка недели для сети {s["net"]}: строк — {len(d["rows"])}",
                   "draft": d["body"], "total": d["total"], "week": s["day"], "issues": d["issues"], "net": s["net"]})
    return {"decision": v}


@code("send_file")
def r_send(s: S):
    net, d = s["net"], s["data"]
    now = db.now().strftime(db.TS)
    ingest.post(f"network/{net}/reconciliation", {"title": f"Сверка {s["day"]}: строк — {len(d["rows"])}", "body": d["body"]})
    with db.kot() as con:
        con.execute("INSERT INTO reconciliation(network, week, sent_ts, rows, body) VALUES (?,?,?,?,?)", (net, s["day"], now, len(d["rows"]), d["body"]))
        for r in d["rows"]:
            con.execute("UPDATE deduction SET claim_status='заявлена', claimed_ts=? WHERE network=? AND month=? AND site=? AND reason=? AND claim_status='не заявлена'",
                        (now, net, s["month"], r["site"], r["reason"]))
        con.execute("INSERT INTO decision(object, type, author_role, ts, comment, agent_run_id) VALUES (?,?,?,?,?,?)",
                    (f"{net}:сверка", "Сверка отправлена", s["decision"].get("by") or "buyer", now, s["day"], s["run_id"]))
    return {"outcome": f"файл отправлен сети {net}, причины получили статус «заявлена»"}


def build_recon():
    g = StateGraph(S)
    g.add_node("build_file", r_build); g.add_node("check_file", r_check); g.add_node("approve", r_approve); g.add_node("send_file", r_send)
    g.add_edge(START, "build_file")
    g.add_conditional_edges("build_file", lambda s: "check" if s["data"]["rows"] else "empty", {"check": "check_file", "empty": END})
    g.add_edge("check_file", "approve")
    g.add_conditional_edges("approve", lambda s: "send" if s["decision"]["action"] == "approve" and not s["data"]["issues"] else "stop",
                            {"send": "send_file", "stop": END})
    g.add_edge("send_file", END)
    return g


# =====================================================================
# 4. ЗАКРЫТИЕ МЕСЯЦА И СПОР
# =====================================================================

class ClaimDraft(BaseModel):
    text: str
    citations: list[str]


class Objection(BaseModel):
    site: str
    network_position: str
    accepts: bool


class Objections(BaseModel):
    items: list[Objection]


class Analysis(BaseModel):
    site: str
    recommendation: Literal["keep", "concede", "partial"]
    reasoning: str
    citations: list[str]


@code("reconcile")
def k_reconcile(s: S):
    net, month = s["net"], s["month"]
    with db.kot() as con:
        rules.recompute_deductions(con, month)
        inv = db.one(con, "SELECT * FROM invoice WHERE network=? AND month=?", net, month)
        if net == "A":
            ours = db.one(con, "SELECT SUM(installs-blocked) q FROM site_day WHERE network='A' AND date LIKE ?", month + "-%")["q"]
        else:
            ours = db.one(con, "SELECT COUNT(*) q FROM orders WHERE network='B' AND date LIKE ?", month + "-%")["q"]
        ded = db.rows(con, "SELECT site, reason, qty, amount, basis FROM deduction WHERE network=? AND month=? ORDER BY amount DESC", net, month)
        journal = db.rows(con, "SELECT site, confirmed_ts, msg_no FROM fact_journal WHERE network=?", net)
    total = sum(d["amount"] for d in ded)
    share = total / inv["amount"] if inv["amount"] else 0
    warn = share > rules.thr("client_warn_share") or total > rules.thr("client_warn_rub")
    return {"data": {"invoice": inv, "ours_qty": ours, "deductions": ded, "total": total, "share": share, "warn_client": warn,
                     "journal": journal, "to_pay": inv["amount"] - total}}


@code("retrieve_contract")
def k_retrieve(s: S):
    net = s["net"]
    found = [rag.clause(net, c) for c in ("3.2", "4.1", "4.2", "4.3", "5.1", "6.1")]
    found += rag.search("вычет по площадке целиком основания претензия", net, k=2)
    seen, out = set(), []
    for f in found:
        if f and f["ref"] not in seen:
            seen.add(f["ref"]); out.append(f)
    return {"data": {**s["data"], "contract": out}}


def _claim_stub(s: S) -> dict:
    d = s["data"]
    lines = [f"— площадка {x['site']}: {lc(x['reason'])}, {x['qty']} шт., {rub(x['amount'])} ({x['basis']})" for x in d["deductions"][:12]]
    more = len(d["deductions"]) - 12
    return {"text": (f"Претензия к счёту сети {s['net']} за {s['month']}.\n"
                     f"Счёт: {d['invoice']['qty']} шт. на {rub(d['invoice']['amount'])}. По трекеру: {d['ours_qty']} шт.\n"
                     f"Просим исключить из оплаты {rub(d['total'])}:\n" + "\n".join(lines) +
                     (f"\n— и ещё {more} строк в приложении" if more > 0 else "") +
                     f"\nК оплате после вычетов: {rub(d['to_pay'])}.\nОснование: п. 4.1, 4.2 договора. Ответ просим в срок по п. 3.2."),
            "citations": ["п. 3.2", "п. 4.1", "п. 4.2"]}


def k_draft(s: S):
    d = s["data"]
    obj, meta = call(s["run_id"], "draft_claim",
                     "Ты руководитель закупки агентства. Составь претензию к счёту сети. Используй только числа из данных, ссылайся на пункты договора.",
                     json.dumps({k: d[k] for k in ("invoice", "ours_qty", "deductions", "total", "to_pay", "contract")}, ensure_ascii=False, default=str),
                     ClaimDraft, lambda: _claim_stub(s), effort="high")
    return {"draft": {**obj.model_dump(), "meta": meta}}


@code("check_claim")
def k_check(s: S):
    """Сумма в тексте должна совпасть с расчётом кода. Если нет — заменяем текст шаблоном."""
    d = s["data"]
    digits = re.sub(r"\D", "", s["draft"]["text"])
    if f"{d['total']:.0f}" not in digits:
        return {"draft": {**_claim_stub(s), "meta": {"mode": "numbers_only", "note": "сумма в тексте не совпала с расчётом"}}}
    return {}


@code("warn_client")
def k_warn(s: S):
    d = s["data"]
    if d["warn_client"]:
        notify("am", "клиент", f"Сеть {s['net']}: вычеты {rub(d['total'])} — это {pct(d['share'])} счёта. "
                               f"По регламенту Р4 предупредите клиента до отправки претензии.", "/month")
        return {"outcome": "аккаунт-менеджер уведомлён (Р4)"}
    return {"outcome": "порог Р4 не превышен"}


def k_approve(s: S):
    d = interrupt({"kind": "approve_claim", "role": "head", "title": f"Претензия сети {s['net']} за {s['month']}",
                   "draft": s["draft"]["text"], "total": s["data"]["total"], "share": s["data"]["share"]})
    return {"decision": d}


@code("send_claim")
def k_send(s: S):
    text = s["decision"].get("text") or s["draft"]["text"]
    r = ingest.post(f"network/{s['net']}/claims", {"title": f"Претензия за {s['month']}", "body": text})
    now = db.now()
    with db.kot() as con:
        con.execute("INSERT INTO claim(network, month, status, amount, approved_by, sent_ts, text) VALUES (?,?,?,?,?,?,?)",
                    (s["net"], s["month"], "отправлена", s["data"]["total"], "head", now.strftime(db.TS), text))
        con.execute("UPDATE deduction SET claim_status='заявлена', claimed_ts=COALESCE(claimed_ts, ?) WHERE network=? AND month=?",
                    (now.strftime(db.TS), s["net"], s["month"]))
        con.execute("INSERT INTO calendar_event(network, month, kind, title, due) VALUES (?,?,?,?,?)",
                    (s["net"], s["month"], "ответ", f"Ответ сети {s['net']} на претензию (п. 3.2)", db.add_work_hours(now, 45).strftime(db.TS)))
    return {"outcome": "претензия отправлена"}


def k_wait(s: S):
    ev = interrupt({"kind": "wait_claim", "net": s["net"]})
    return {"reply": ev}


def _obj_stub(s: S) -> dict:
    t = s["reply"]["text"]
    items = []
    for part in re.split(r"(?<=[.!?])\s+", t):
        for site in re.findall(r"\b(\d{4})\b", part):
            items.append({"site": site, "network_position": part.strip(), "accepts": bool(re.search(r"принимаем|согласны\b", part) and not re.search(r"не согласны", part))})
    return {"items": items}


def k_parse(s: S):
    obj, _ = call(s["run_id"], "parse_objections", "Разбери ответ сети на претензию по площадкам: позиция сети и принимает ли она вычет.",
                  s["reply"]["text"], Objections, lambda: _obj_stub(s), effort="medium")
    return {"objections": [o.model_dump() for o in obj.items]}


def _analysis_stub(s: S, o: dict, cites: list, ded: list) -> dict:
    site, pos = o["site"], o["network_position"]
    rows = [x for x in ded if x["site"] == site]
    if o["accepts"]:
        return {"site": site, "recommendation": "keep", "reasoning": "Сеть принимает вычет. Действий не нужно.", "citations": []}
    if re.search(r"второй раз|заблокированн", pos):
        return {"site": site, "recommendation": "keep",
                "reasoning": "Довод сети неверен: заблокированные установки уже исключены из нашего расчёта "
                             f"(вычет = установки − блокировки − пометки, {rows[0]['qty'] if rows else 0} шт.). Двойного вычета нет, п. 4.3 соблюдён. Вычет по п. 4.2: возврат D1 выше 90%.",
                "citations": [c["ref"] for c in cites]}
    if re.search(r"спам", pos):
        return {"site": site, "recommendation": "partial",
                "reasoning": "П. 4.2 разрешает вычет площадки целиком только при D1 выше 90% или CTIT меньше 10 секунд. Спам кликами под это не подходит, "
                             "а подтверждения отключения в журнале нет. Рекомендую уступить вычет целиком, оставить вычет по пометкам антифрода (п. 4.1) "
                             "и исключить площадку из закупки.",
                "citations": [c["ref"] for c in cites]}
    if re.search(r"CRM|выгрузк", pos):
        return {"site": site, "recommendation": "keep",
                "reasoning": "Довод о задержке выгрузки не подходит: мы сверяли только заказы за дни, которые уже есть в файлах CRM. "
                             "Заказы без пары в CRM за эти дни — основание по п. 4.1.",
                "citations": [c["ref"] for c in cites]}
    return {"site": site, "recommendation": "keep", "reasoning": "Новых фактов в ответе сети нет. Рекомендую оставить вычет.", "citations": [c["ref"] for c in cites]}


def k_analyze(s: S):
    out = []
    ded = s["data"]["deductions"]
    for o in s["objections"]:
        cites = rag.search(o["network_position"], s["net"], k=2)
        obj, _ = call(s["run_id"], f"analyze_objection_{o['site']}",
                      "Оцени возражение сети. Опирайся на найденные пункты договора и на расчёт. Рекомендуй: keep (оставить), concede (уступить), partial (частично). " + rules.FORMAT,
                      json.dumps({"objection": o, "deductions": [x for x in ded if x["site"] == o["site"]], "contract": cites}, ensure_ascii=False, default=str),
                      Analysis, lambda o=o, cites=cites: _analysis_stub(s, o, cites, ded), effort="high")
        res = obj.model_dump()
        bad = rules.tone_issues(res.get("reasoning", ""))
        if bad:  # BL-01
            res = {**_analysis_stub(s, o, cites, ded), "tone_replaced": bad}
            trace(s["run_id"], "tone_check", "code", {"площадка": o["site"], "слова": bad}, {"заменено шаблоном": res["recommendation"]},
                  note="ответ LLM отклонён: приказ вместо вывода")
        out.append({**res, "position": o["network_position"], "accepts": o["accepts"], "found": cites})
    return {"analysis": out}


def k_decide(s: S):
    d = interrupt({"kind": "decide_dispute", "role": "head", "title": f"Ответ сети {s['net']} на претензию", "analysis": s["analysis"]})
    return {"decision": d}


@code("finalize")
def k_finalize(s: S):
    net, month = s["net"], s["month"]
    choices = s["data"].get("choices", {})
    who = s["data"].get("by") or "head"
    with db.kot() as con:
        for a in s["analysis"]:
            ch = choices.get(a["site"], a["recommendation"])
            outcome = {"keep": "настаиваем", "concede": "уступили", "partial": "уступили частично"}[ch]
            if a.get("accepts") and ch == "keep":
                outcome = "сеть приняла"
            if ch == "concede":
                con.execute("UPDATE deduction SET outcome='уступили', amount_claimed=COALESCE(amount_claimed, amount), amount=0 WHERE network=? AND month=? AND site=?", (net, month, a["site"]))
            elif ch == "partial":
                con.execute("UPDATE deduction SET outcome='уступили', amount_claimed=COALESCE(amount_claimed, amount), amount=0 WHERE network=? AND month=? AND site=? AND reason LIKE 'Площадка целиком%'", (net, month, a["site"]))
                con.execute("UPDATE deduction SET outcome='настаиваем' WHERE network=? AND month=? AND site=? AND reason NOT LIKE 'Площадка целиком%'", (net, month, a["site"]))
            else:
                con.execute("UPDATE deduction SET outcome=? WHERE network=? AND month=? AND site=?", (outcome, net, month, a["site"]))
            con.execute("INSERT INTO decision(object, type, author_role, ts, comment, agent_run_id) VALUES (?,?,?,?,?,?)",
                        (f"{net}:{a['site']}", f"Спор: {outcome}", who, db.now().strftime(db.TS),
                         (s["data"].get("comments", {}) or {}).get(a["site"]) or a["reasoning"][:200], s["run_id"]))
            # дело по площадке закрыто итогом спора — старые задачи по нему больше не нужны
            con.execute("UPDATE task SET status='закрыта' WHERE thread_id=? AND status='открыта'", (f"site:{net}:{a['site']}",))
        con.execute("UPDATE deduction SET outcome='сеть приняла' WHERE network=? AND month=? AND outcome IS NULL", (net, month))
        total = db.one(con, "SELECT SUM(amount) a FROM deduction WHERE network=? AND month=?", net, month)["a"] or 0
        con.execute("UPDATE claim SET status='итог спора', amount=? WHERE network=? AND month=?", (total, net, month))
        silence = rag.clause(net, "5.1")
        after = rag.clause(net, "6.1")
        con.execute("INSERT INTO calendar_event(network, month, kind, title, due) VALUES (?,?,?,?,?)",
                    (net, month, "акт", f"Акт с сетью {net}. {silence['text']} ({silence['ref']})", "2026-12-25 19:00"))
        con.execute("INSERT INTO calendar_event(network, month, kind, title, due) VALUES (?,?,?,?,?)",
                    (net, month, "предупреждение", f"До подписи акта: {after['text']} ({after['ref']})", "2026-12-25 19:00"))
    return {"outcome": f"итог спора записан, сумма вычетов {rub(total)}; итоги станут разметкой для ML следующего месяца"}


class AnswerDraft(BaseModel):
    text: str = Field(description="Ответ сети на возражения, по-русски, по площадкам, с итоговой суммой")


def _expected_total(s: S, choices: dict) -> float:
    tot = 0.0
    for x in s["data"]["deductions"]:
        ch = choices.get(x["site"], "keep")
        if ch == "concede" or (ch == "partial" and x["reason"].startswith("Площадка целиком")):
            continue
        tot += x["amount"]
    return tot


def _answer_stub(s: S) -> dict:
    ch = s["data"]["choices"]
    lines = []
    for a in s["analysis"]:
        c = ch.get(a["site"], a["recommendation"])
        if c == "keep" and a.get("accepts"):
            lines.append(f"— площадка {a['site']}: спасибо, вычет принят.")
        elif c == "keep":
            lines.append(f"— площадка {a['site']}: вычет оставляем. {a['reasoning'].split('. ')[0]}.")
        elif c == "concede":
            lines.append(f"— площадка {a['site']}: согласны с вами, вычет снимаем.")
        else:
            lines.append(f"— площадка {a['site']}: снимаем вычет площадки целиком, оставляем вычет по пометкам антифрода (п. 4.1).")
    return {"text": f"Коллеги, ответ на возражения по претензии за {s['month']}:\n" + "\n".join(lines) +
                    f"\nИтог вычетов после разбора: {rub(s['data']['expected'])}. Просим подтвердить до 25 числа."}


def k_answer_draft(s: S):
    """E1: черновик ответа сети по решениям человека."""
    d = dict(s["data"])
    if "choices" not in d:
        d.update(choices=s["decision"].get("choices", {}), comments=s["decision"].get("comments", {}), by=s["decision"].get("by"))
        d["expected"] = _expected_total(s, d["choices"])
    s2 = {**s, "data": d}
    obj, _ = call(s["run_id"], "draft_answer",
                  "Напиши ответ рекламной сети на возражения по претензии. Только площадки и числа из данных этой сети. Итоговая сумма — ровно expected.",
                  json.dumps({"analysis": s["analysis"], "choices": d["choices"], "expected": d["expected"]}, ensure_ascii=False, default=str),
                  AnswerDraft, lambda: _answer_stub(s2), effort="high")
    return {"data": d, "draft": {"text": obj.text}, "round": s.get("round", 0) + 1}


@code("check_answer")
def k_answer_check(s: S):
    """E2 + E3: только данные этой сети; итоговая сумма совпадает с расчётом кода."""
    text = s["draft"]["text"]
    issues = []
    bad = foreign_sites(text, s["net"])
    if bad:
        issues.append(f"в тексте площадки другой сети: {', '.join(bad)} — уберите их (Р1)")
    if f"{s['data']['expected']:.0f}" not in re.sub(r"\D", "", text):
        issues.append(f"нет итоговой суммы {rub(s['data']['expected'])}, посчитанной кодом")
    return {"data": {**s["data"], "issues": issues}}


def k_answer_route(s: S):
    if not s["data"]["issues"]:
        return "send" if s["data"].get("edited") else "approve"
    return "redraft" if s.get("round", 1) < 2 and not s["data"].get("edited") else "approve"


def k_answer_approve(s: S):
    d = s["data"]
    v = interrupt({"kind": "approve_answer", "role": "head", "title": f"Ответ сети {s['net']} на возражения",
                   "draft": s["draft"]["text"], "issues": d["issues"], "blocked": bool(d["issues"]), "expected": d["expected"]})
    return {"decision": v}


def k_answer_after(s: S):
    v = s["decision"]
    if v["action"] == "reject":
        return "skip"  # человек решил не отвечать: статусы причин всё равно фиксируем
    if v["action"] == "edit" and v.get("text"):
        return "recheck"
    if v["action"] == "approve" and not s["data"]["issues"]:
        return "send"
    return "approve"  # отправка заблокирована, пока проверка не пройдёт


def k_answer_take_edit(s: S):
    return {"draft": {"text": s["decision"]["text"]}, "data": {**s["data"], "edited": True}}


@code("send_answer")
def k_answer_send(s: S):
    ingest.post(f"network/{s['net']}/claims", {"title": f"Ответ на возражения за {s['month']}", "body": s["draft"]["text"]})
    return {"outcome": "ответ на возражения отправлен сети"}


def build_claim():
    g = StateGraph(S)
    for n, f in [("reconcile", k_reconcile), ("retrieve_contract", k_retrieve), ("draft_claim", k_draft), ("check_claim", k_check),
                 ("warn_client", k_warn), ("approve", k_approve), ("send_claim", k_send), ("wait", k_wait),
                 ("parse_objections", k_parse), ("analyze", k_analyze), ("decide", k_decide), ("finalize", k_finalize),
                 ("draft_answer", k_answer_draft), ("check_answer", k_answer_check), ("approve_answer", k_answer_approve),
                 ("take_edit", k_answer_take_edit), ("send_answer", k_answer_send)]:
        g.add_node(n, f)
    seq = ["reconcile", "retrieve_contract", "draft_claim", "check_claim", "warn_client", "approve"]
    g.add_edge(START, seq[0])
    for a, b in zip(seq, seq[1:]):
        g.add_edge(a, b)
    g.add_conditional_edges("approve", lambda s: "send" if s["decision"]["action"] != "reject" else "stop", {"send": "send_claim", "stop": END})
    g.add_edge("send_claim", "wait"); g.add_edge("wait", "parse_objections"); g.add_edge("parse_objections", "analyze")
    g.add_edge("analyze", "decide"); g.add_edge("decide", "draft_answer"); g.add_edge("draft_answer", "check_answer")
    g.add_conditional_edges("check_answer", k_answer_route, {"send": "send_answer", "approve": "approve_answer", "redraft": "draft_answer"})
    g.add_conditional_edges("approve_answer", k_answer_after, {"recheck": "take_edit", "send": "send_answer", "approve": "approve_answer", "skip": "finalize"})
    g.add_edge("take_edit", "check_answer"); g.add_edge("send_answer", "finalize"); g.add_edge("finalize", END)
    return g


# =====================================================================
# Запуск графов, задачи людей, ожидания
# =====================================================================

_saver = None
GRAPHS = {}


def graphs():
    global _saver
    if not GRAPHS:
        _saver = SqliteSaver(sqlite3.connect(db.CHECKPOINT_DB, check_same_thread=False))
        GRAPHS.update({"morning": build_morning().compile(checkpointer=_saver), "site": build_site().compile(checkpointer=_saver),
                       "claim": build_claim().compile(checkpointer=_saver), "clarify": build_clarify().compile(checkpointer=_saver),
                       "recon": build_recon().compile(checkpointer=_saver), "event": build_event().compile(checkpointer=_saver)})
    return GRAPHS


def reset_graphs():
    global _saver
    GRAPHS.clear()
    if _saver is not None:
        try:
            _saver.conn.close()
        except Exception:
            pass
    _saver = None


def run(graph: str, thread: str, inp: Any, title: str = "") -> dict:
    g = graphs()[graph]
    cfg = {"configurable": {"thread_id": thread}}
    out = g.invoke(inp, cfg)
    ints = out.get("__interrupt__") or []
    with db.kot() as con:
        con.execute("UPDATE task SET status='закрыта' WHERE thread_id=? AND status='открыта'", (thread,))
        for it in ints:
            v = it.value
            if v["kind"].startswith("wait"):
                con.execute("UPDATE agent_run SET status='ждёт сеть' WHERE id=?", (out.get("run_id"),))
                continue
            con.execute("INSERT INTO task(thread_id, graph, role, title, payload, status, created, link) VALUES (?,?,?,?,?,?,?,?)",
                        (thread, graph, v["role"], v["title"], json.dumps(v, ensure_ascii=False, default=str), "открыта",
                         db.now().strftime(db.TS), f"/task/{thread}"))
            con.execute("UPDATE agent_run SET status='ждёт человека' WHERE id=?", (out.get("run_id"),))
        if not ints:
            con.execute("UPDATE agent_run SET status='завершён' WHERE id=?", (out.get("run_id"),))
    return out


def graph_of(thread: str) -> str:
    return {"site": "site", "claim": "claim", "recon": "recon", "morning": "morning", "event": "event"}.get(thread.split(":")[0], "clarify")


def waiting(thread: str) -> str | None:
    """Ждёт ли граф события сети (kind=wait…)."""
    g = graphs()[graph_of(thread)]
    st = g.get_state({"configurable": {"thread_id": thread}})
    for t in st.tasks:
        for i in t.interrupts:
            return i.value["kind"]
    return None


def resume(thread: str, value: dict):
    graph = graph_of(thread)
    st = graphs()[graph].get_state({"configurable": {"thread_id": thread}})
    rid = st.values.get("run_id", "-")
    who = "событие сети / таймер" if "event" in value else "решение человека (interrupt)"
    trace(rid, who, "human" if "event" not in value else "event", {"ждали": list(st.next)}, value)
    return run(graph, thread, Command(resume=value))


def start_site_case(sig: dict) -> bool:
    thread = f"site:{sig['network']}:{sig['site']}"
    st = graphs()["site"].get_state({"configurable": {"thread_id": thread}})
    if st.values:  # дело уже открыто или закрыто — не дублируем
        return False
    rid = new_run("site", f"Площадка {sig['network']}:{sig['site']}")
    run("site", thread, {"run_id": rid, "signal": sig, "round": 1})
    return True


def start_event(day: str, e: dict) -> bool:
    """BL-05. Не больше одного вопроса по метрике за 7 дней: агент не засыпает человека вопросами."""
    since = (date.fromisoformat(day) - timedelta(days=6)).isoformat()
    with db.kot() as con:
        for t in db.rows(con, "SELECT thread_id FROM task WHERE graph='event' AND thread_id LIKE ?", f"event:%:{e['key']}"):
            if t["thread_id"].split(":")[1] >= since:
                return False
    thread = f"event:{day}:{e['key']}"
    if graphs()["event"].get_state({"configurable": {"thread_id": thread}}).values:
        return False
    rid = new_run("event", f"Событие {day} {e['key']}")
    run("event", thread, {"run_id": rid, "day": day, "data": {"event": e}})
    return True


def start_recon(net: str, week: str, month: str = "2026-11") -> bool:
    thread = f"recon:{net}:{week[-10:]}"
    if graphs()["recon"].get_state({"configurable": {"thread_id": thread}}).values:
        return False
    rid = new_run("recon", f"Сверка {net} {week}")
    out = run("recon", thread, {"run_id": rid, "net": net, "month": month, "day": week})
    return bool(out.get("__interrupt__"))


def run_morning() -> dict:
    rid = new_run("morning", f"Сводка {db.now():%d.%m}")
    return run("morning", f"morning:{db.now():%Y-%m-%d}", {"run_id": rid})


def start_claim(net: str, month: str = "2026-11"):
    thread = f"claim:{net}:{month}"
    if graphs()["claim"].get_state({"configurable": {"thread_id": thread}}).values:
        return
    rid = new_run("claim", f"Претензия {net} {month}")
    run("claim", thread, {"run_id": rid, "net": net, "month": month})


def dispatch_messages():
    """Новые сообщения сетей → в нужный граф. Если запроса нет — граф уточнения (S15)."""
    for m in ingest.pull_chat():
        net = m["network"]
        if m["text"].startswith("Ответ на претензию") or m["text"].startswith("По претензии"):
            thread = f"claim:{net}:2026-11"
            if waiting(thread) == "wait_claim":
                resume(thread, {"event": "reply", **m})
            continue
        sites = re.findall(r"\b(\d{4})\b", m["text"])
        target = None
        for site in sites:
            th = f"site:{net}:{site}"
            if waiting(th) == "wait":
                target = th
                break
        if target:
            resume(target, {"event": "reply", **m})
        else:
            rid = new_run("clarify", f"Сообщение сети {net} №{m['msg_no']}")
            run("clarify", f"msg:{net}:{m['msg_no']}", {"run_id": rid, "msg": m})
        with db.kot() as con:
            con.execute("UPDATE net_message SET processed=1 WHERE network=? AND msg_no=?", (net, m["msg_no"]))


def check_deadlines():
    now = db.now()
    with db.kot() as con:
        reqs = db.rows(con, """SELECT * FROM net_request r WHERE status='ждём ответа'
                               AND id=(SELECT MAX(id) FROM net_request x WHERE x.network=r.network AND x.site=r.site)""")
    for r in reqs:
        th = f"site:{r['network']}:{r['site']}"
        if waiting(th) != "wait":
            continue
        sent = datetime.strptime(r["sent_ts"], db.TS)
        if now >= db.end_of_workday(sent) and now > datetime.strptime(r["deadline_ts"], db.TS):
            if r["reminders"] == 0:
                resume(th, {"event": "reminder"})
            resume(th, {"event": "escalate"})
        elif now >= datetime.strptime(r["deadline_ts"], db.TS) and r["reminders"] == 0:
            resume(th, {"event": "reminder"})


# =====================================================================
# 5. ВОПРОС АГЕНТУ (FT-27)
# =====================================================================

class Answer(BaseModel):
    answer: str
    used_tools: list[str]


TOOLS = {
    "features": "признаки площадки за 7 дней",
    "contract": "поиск по договору и регламенту",
    "similar": "похожие прошлые решения",
    "deductions": "расчёт вычетов",
    "journal": "журнал фактов",
}


def route_question(q: str) -> list[str]:
    """Маршрутизация вопроса на инструменты (код, без LLM)."""
    ql = q.lower()
    tools = []
    if re.search(r"почему|фрод|признак|риск|ctit|cr|конверс", ql):
        tools.append("features")
    if re.search(r"договор|пункт|можно ли|срок|молчан|акт|правил", ql):
        tools.append("contract")
    if re.search(r"похож|раньше|прошл|решени", ql):
        tools.append("similar")
    if re.search(r"вычет|сколько|сумм|деньг|₽|руб", ql):
        tools.append("deductions")
    if re.search(r"отключ|подтвержд|журнал", ql):
        tools.append("journal")
    return tools or ["features", "contract"]


def ask(obj: str, question: str) -> dict:
    """obj = 'A:1007' или 'claim:A'. Возвращает ответ с использованными инструментами."""
    rid = new_run("ask", f"Вопрос: {question[:40]}")
    net, site = (obj.split(":") + [""])[:2]
    tools = route_question(question)
    trace(rid, "route_question", "code", {"question": question}, {"tools": tools})
    results = {}
    with db.kot() as con:
        if "features" in tools and site.isdigit():
            last = db.one(con, "SELECT MAX(date) d FROM site_day WHERE network=? AND site=? AND installs>0", net, site)["d"]
            f = rules.site_features(con, net, site, last) if last else None
            if f:
                results["features"] = {"признаки": {k: round(v, 4) if isinstance(v, float) else v for k, v in f.items()},
                                       "правила": rules.rule_hits(f), "ml": ml.score(f)}
        if "deductions" in tools:
            results["deductions"] = db.rows(con, "SELECT site, reason, qty, amount, outcome FROM deduction WHERE network=?" +
                                            (" AND site=?" if site.isdigit() else ""), *([net, site] if site.isdigit() else [net]))
        if "journal" in tools:
            results["journal"] = db.rows(con, "SELECT site, confirmed_ts, msg_no, quote FROM fact_journal WHERE network=?" +
                                         (" AND site=?" if site.isdigit() else ""), *([net, site] if site.isdigit() else [net]))
    if "contract" in tools:
        hint = " ".join(h["text"] for h in results.get("features", {}).get("правила", []))
        results["contract"] = rag.search(question + " " + hint + " основания для вычета", net, k=3)
    if "similar" in tools:
        results["similar"] = [x for x in rag.search(question + " " + site, net, k=5, include_decisions=True) if x["kind"] == "решение"]
    trace(rid, "tools", "code", {"tools": tools}, results)

    def stub():
        parts = []
        if "features" in results:
            r = results["features"]
            hits = "; ".join(h["text"] for h in r["правила"]) or "правила не сработали"
            parts.append(f"Площадка {site}: {hits}. Риск ML {r['ml']['risk']}, главный вклад — {r['ml']['top'][0]['feature'] if r['ml']['top'] else '—'}.")
        elif "features" in tools:
            parts.append(f"По площадке {site or '—'} мало данных за 7 дней (меньше 20 установок) или площадка отключена.")
        if results.get("contract"):
            c = results["contract"][0]
            parts.append(f"{c['source']}, {c['ref']}: «{c['text']}»")
        if "similar" in results:
            parts.append("Похожие решения: " + ("; ".join(f"{x['ref']} — {x['text']}" for x in results["similar"][:2]) if results["similar"] else "пока нет."))
        if "deductions" in results:
            tot = sum(x["amount"] for x in results["deductions"])
            parts.append(f"Вычеты: строк — {len(results["deductions"])}, на сумму {rub(tot)}.")
        if "journal" in results:
            parts.append("Журнал: " + ("; ".join(f"{x['site']} отключена {x['confirmed_ts']} (сообщение №{x['msg_no']})" for x in results["journal"]) or "подтверждений нет."))
        return {"answer": " ".join(parts) or "Не нашёл данных для ответа. Уточните площадку или пункт договора.", "used_tools": tools}

    obj_, meta = call(rid, "answer", "Ответь на вопрос сотрудника агентства по-русски, коротко. Только по данным инструментов. Указывай источник. " + rules.FORMAT,
                      json.dumps({"question": question, "object": obj, "results": results}, ensure_ascii=False, default=str),
                      Answer, stub, effort="medium")
    bad = rules.tone_issues(obj_.answer)
    if bad:  # BL-01: в чате тоже без приказов
        obj_ = Answer(**stub())
        trace(rid, "tone_check", "code", {"слова": bad}, {"заменено шаблоном": True}, note="ответ LLM отклонён: приказ вместо вывода")
    with db.kot() as con:
        con.execute("INSERT INTO chat_turn(thread, role, text, ts, run_id) VALUES (?,?,?,?,?)", (obj, "user", question, db.now().strftime(db.TS), rid))
        con.execute("INSERT INTO chat_turn(thread, role, text, ts, run_id) VALUES (?,?,?,?,?)", (obj, "agent", obj_.answer, db.now().strftime(db.TS), rid))
        con.execute("UPDATE agent_run SET status='завершён' WHERE id=?", (rid,))
    return {"answer": obj_.answer, "tools": [TOOLS[t] for t in tools], "run_id": rid, "mode": meta["mode"]}
