"""FT-02. Искусственные внешние системы: трекер, антифрод, кабинет сети, CRM, чат с сетью, документы.

Mock-API отдаёт только то, что уже «случилось» по времени прототипа.
Форма ответов похожа на настоящие системы, но не копирует их.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from . import db

mock = FastAPI(title="КОТ mock-API (искусственные данные)")


def _fault(key: str) -> bool:
    with db.world() as w:
        r = db.one(w, "SELECT value FROM w_fault WHERE key=?", key)
    return bool(r and r["value"] == "1")


def _not_future(day: str):
    if day >= db.now().date().isoformat():
        raise HTTPException(404, "данных за этот день ещё нет")


@mock.get("/tracker/report")
def tracker_report(date: str):
    """Отчёт трекера по площадкам за день: клики, установки, блокировки, CTIT, возврат D1, гео."""
    if _fault("tracker"):
        raise HTTPException(503, "трекер недоступен")
    _not_future(date)
    with db.world() as w:
        rows = db.rows(w, "SELECT * FROM w_site_day WHERE date=?", date)
        disabled = {(r["network"], r["site"]): r["ts"] for r in db.rows(w, "SELECT * FROM w_disabled")}
    for r in rows:
        ts = disabled.get((r["network"], r["site"]))
        if ts and ts[:10] < date:  # площадку отключили раньше этого дня — трафика нет
            for k in ("clicks", "installs", "blocked", "flagged", "orders"):
                r[k] = 0
    return {"date": date, "rows": rows}


@mock.get("/tracker/partner_config")
def tracker_partner_config():
    """BL-02. Настройки партнёров в трекере: окна атрибуции, повторное вовлечение, доля установок по показу за 7 дней."""
    if _fault("tracker"):
        raise HTTPException(503, "трекер недоступен")
    with db.world() as w:
        return db.rows(w, "SELECT * FROM w_partner_cfg ORDER BY network")


@mock.get("/tracker/orders")
def tracker_orders(date: str):
    """Событие first_order с order_id и суммой (только сеть B)."""
    if _fault("tracker"):
        raise HTTPException(503, "трекер недоступен")
    _not_future(date)
    with db.world() as w:
        disabled = {(r["network"], r["site"]): r["ts"] for r in db.rows(w, "SELECT * FROM w_disabled")}
        rows = db.rows(w, "SELECT order_id, date, network, site, amount, geo_ok FROM w_order WHERE date=?", date)
    return {"date": date, "rows": [r for r in rows if not (disabled.get((r["network"], r["site"])) or "9999")[:10] < date]}


@mock.get("/crm/inbox")
def crm_inbox():
    with db.world() as w:
        return db.rows(w, "SELECT name, available FROM w_crm_file WHERE available<=? ORDER BY available",
                       db.now().strftime(db.TS))


@mock.get("/crm/files/{name}")
def crm_file(name: str):
    with db.world() as w:
        r = db.one(w, "SELECT content, available FROM w_crm_file WHERE name=?", name)
    if not r or r["available"] > db.now().strftime(db.TS):
        raise HTTPException(404, "файла нет")
    return {"name": name, "csv": r["content"]}


@mock.get("/network/{net}/invoice")
def invoice(net: str, month: str):
    """Счёт сети считается по её данным: без блокировок трекера, без трафика после отключения площадки.
    Сеть добавляет 1,5% сверху — техрасхождение, его видно в сверке «счёт против трекера»."""
    with db.world() as w:
        r = db.one(w, "SELECT * FROM w_invoice WHERE network=? AND month=?", net, month)
        if not r or r["available"] > db.now().strftime(db.TS):
            raise HTTPException(404, "счёта ещё нет")
        disabled = {r_["site"]: r_["ts"][:10] for r_ in db.rows(w, "SELECT * FROM w_disabled WHERE network=?", net)}
        if net == "A":
            rows = db.rows(w, "SELECT site, date, installs-blocked q FROM w_site_day WHERE network='A' AND date LIKE ?", month + "-%")
        else:
            rows = db.rows(w, "SELECT site, date, 1 q FROM w_order WHERE network='B' AND date LIKE ?", month + "-%")
    qty = sum(x["q"] for x in rows if not (x["site"] in disabled and x["date"] > disabled[x["site"]]))
    qty = int(round(qty * 1.015))
    rate = 60.0 if net == "A" else 500.0
    return {**r, "qty": qty, "amount": qty * rate}


@mock.get("/documents")
def docs():
    with db.world() as w:
        return db.rows(w, "SELECT * FROM w_doc")


@mock.get("/history/labels")
def labels(month: str):
    """Итоги спора прошлого месяца — разметка для ML (как реестр M-1)."""
    with db.world() as w:
        return db.rows(w, "SELECT * FROM w_label WHERE month=?", month)


@mock.get("/history/site_days")
def history(month: str):
    with db.world() as w:
        return db.rows(w, "SELECT * FROM w_site_day WHERE date LIKE ?", month + "-%")


@mock.get("/plan")
def plan():
    with db.world() as w:
        return db.rows(w, "SELECT * FROM w_plan")


class Msg(BaseModel):
    text: str
    site: str | None = None
    kind: str | None = None


@mock.get("/chat/{net}/messages")
def chat_get(net: str, since: int = 0):
    with db.world() as w:
        return db.rows(w, "SELECT id AS msg_no, ts, author, text FROM w_chat WHERE network=? AND id>? AND ts<=? ORDER BY id",
                       net, since, db.now().strftime(db.TS))


@mock.post("/chat/{net}/messages")
def chat_post(net: str, m: Msg):
    """Сообщение агентства сети. Симулятор сети планирует ответ по сценарию."""
    now = db.now()
    with db.world() as w:
        cur = w.execute("INSERT INTO w_chat(network, ts, author, text) VALUES (?,?,?,?)",
                        (net, now.strftime(db.TS), "agency", m.text))
        msg_no = cur.lastrowid
        if m.site:
            sc = db.one(w, "SELECT rowid, * FROM w_script WHERE network=? AND site=? AND used=0 ORDER BY rowid LIMIT 1", net, m.site) \
                or db.one(w, "SELECT rowid, * FROM w_script WHERE network=? AND site='*' LIMIT 1", net)
            if sc and sc["delay_h"] < 999:
                at = db.add_work_hours(now, sc["delay_h"])
                text = sc["reply"].replace("{t}", (at - timedelta(minutes=10)).strftime("%H:%M"))
                w.execute("INSERT INTO w_chat(network, ts, author, text) VALUES (?,?,?,?)", (net, at.strftime(db.TS), "network", text))
                if sc["site"] != "*":
                    w.execute("UPDATE w_script SET used=1 WHERE rowid=?", (sc["rowid"],))
                if sc["disables"]:
                    w.execute("INSERT INTO w_disabled VALUES (?,?,?)", (net, m.site, (at - timedelta(minutes=10)).strftime(db.TS)))
    return {"msg_no": msg_no, "ts": now.strftime(db.TS)}


class Doc(BaseModel):
    title: str
    body: str


@mock.post("/network/{net}/reconciliation")
def reconciliation(net: str, d: Doc):
    with db.world() as w:
        w.execute("INSERT INTO w_chat(network, ts, author, text) VALUES (?,?,?,?)",
                  (net, db.now().strftime(db.TS), "agency", f"[файл сверки] {d.title}"))
    return {"ok": True}


DISPUTE_REPLIES = {
    "A": ("Ответ на претензию за ноябрь. По 1007 вычет принимаем. По 1022 не согласны: заблокированные трекером "
          "установки в счёт не вошли, вычитать их второй раз нельзя. По 1015 не согласны: спам кликами не доказан, "
          "трафик живой. По пометкам антифрода — согласны."),
    "B": ("По претензии за ноябрь: заказы вне гео по 2011 принимаем. По 2004 не согласны: часть заказов могла не попасть "
          "в CRM из-за задержки выгрузки у клиента."),
}


@mock.post("/network/{net}/claims")
def claims(net: str, d: Doc):
    """Претензия к счёту. Симулятор сети отвечает через 1 рабочий день."""
    now = db.now()
    at = db.add_work_hours(now, 9)
    with db.world() as w:
        w.execute("INSERT INTO w_chat(network, ts, author, text) VALUES (?,?,?,?)",
                  (net, now.strftime(db.TS), "agency", f"[претензия] {d.title}"))
        w.execute("INSERT INTO w_chat(network, ts, author, text) VALUES (?,?,?,?)",
                  (net, at.strftime(db.TS), "network", DISPUTE_REPLIES[net]))
    return {"ok": True, "reply_expected": at.strftime(db.TS)}


@mock.post("/fault/{key}/{value}")
def set_fault(key: str, value: str):
    with db.world() as w:
        w.execute("INSERT OR REPLACE INTO w_fault VALUES (?,?)", (key, value))
    return {"key": key, "value": value}
