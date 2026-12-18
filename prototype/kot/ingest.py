"""FT-03, FT-11. Сбор данных из mock-API в хранилище КОТ. Ошибки источников не останавливают работу (FT-26)."""
from __future__ import annotations

import csv
import io
from datetime import date, timedelta

from fastapi.testclient import TestClient

from . import db
from .mock_api import mock

client = TestClient(mock, raise_server_exceptions=False)


def _log(con, day, source, status, detail=""):
    con.execute("INSERT INTO ingest_log VALUES (?,?,?,?,?)", (day, source, status, detail, db.now().strftime(db.TS)))


def get(path, **params):
    """Запрос к mock-API с одной повторной попыткой. Возвращает (данные, ошибка)."""
    last = None
    for _ in range(2):
        try:
            r = client.get("/" + path.lstrip("/"), params=params)
        except Exception as e:  # сеть, тайм-аут
            last = str(e)
            continue
        if r.status_code == 200:
            return r.json(), None
        last = f"{r.status_code}: {r.json().get('detail', '')}"
        if r.status_code == 404:
            break
    return None, last


def post(path, body):
    r = client.post("/" + path.lstrip("/"), json=body)
    if r.status_code != 200:
        raise RuntimeError(f"mock-API {path}: {r.status_code}")
    return r.json()


def ingest_day(day: str) -> dict:
    """Забрать данные за день. Повторный вызов безопасен (идемпотентно)."""
    out = {"day": day, "errors": []}
    rep, err = get("tracker/report", date=day)
    with db.kot() as con:
        if err:
            _log(con, day, "трекер", "ошибка", err)
            out["errors"].append(f"трекер: {err}")
        else:
            for r in rep["rows"]:
                rate = 60.0 if r["network"] == "A" else 500.0
                spend = (r["installs"] - r["blocked"]) * rate if r["network"] == "A" else r["orders"] * rate
                con.execute("INSERT OR REPLACE INTO site_day VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (day, r["network"], r["site"], r["clicks"], r["installs"], r["blocked"], r["flagged"],
                             r["fast_ctit"], r["long_ctit"], r["d1"], r["offgeo"], r["orders"], spend))
            _log(con, day, "трекер", "ok", f"{len(rep['rows'])} площадок")
    orders, err = get("tracker/orders", date=day)
    with db.kot() as con:
        if err:
            _log(con, day, "заказы", "ошибка", err)
            out["errors"].append(f"заказы: {err}")
        else:
            con.executemany("INSERT OR REPLACE INTO orders VALUES (?,?,?,?,?,?)",
                            [(o["order_id"], o["date"], o["network"], o["site"], o["amount"], o["geo_ok"]) for o in orders["rows"]])
    return out


def pull_partner_config() -> str | None:
    """BL-02. Настройки партнёров из трекера. Возвращает текст ошибки или None."""
    cfg, err = get("tracker/partner_config")
    if err:
        return f"настройки партнёров: {err}"
    with db.kot() as con:
        for c in cfg:
            con.execute("INSERT OR REPLACE INTO partner_cfg VALUES (?,?,?,?,?,?)",
                        (c["network"], c["click_window_d"], c["view_window_d"], c["reengage_window_d"], c["vta_share"], db.now().strftime(db.TS)))
    return None


def pull_crm() -> list[dict]:
    """FT-11. Принять новые файлы CRM. Битый файл отклоняется с понятной причиной (S13)."""
    inbox, err = get("crm/inbox")
    result = []
    if err:
        return [{"name": "-", "status": "ошибка", "reason": err}]
    with db.kot() as con:
        known = {r["name"] for r in db.rows(con, "SELECT name FROM crm_file")}
    for f in inbox:
        if f["name"] in known:
            continue
        data, err = get(f"crm/files/{f['name']}")
        status, reason, n = "принят", "", 0
        if err:
            status, reason = "ошибка", err
        else:
            rd = csv.DictReader(io.StringIO(data["csv"]))
            need = {"order_id", "ts", "amount"}
            missing = need - set(rd.fieldnames or [])
            rows = list(rd)
            ids = [r.get("order_id") for r in rows]
            if missing:
                status, reason = "отклонён", "нет столбцов: " + ", ".join(sorted(missing))
            elif len(ids) != len(set(ids)):
                status, reason = "отклонён", "повторяются order_id"
            else:
                with db.kot() as con:
                    con.executemany("INSERT OR REPLACE INTO crm_order VALUES (?,?,?,?)",
                                    [(r["order_id"], r["ts"], float(r["amount"]), f["name"]) for r in rows])
                n = len(rows)
        with db.kot() as con:
            con.execute("INSERT OR REPLACE INTO crm_file VALUES (?,?,?,?,?)", (f["name"], f["available"], status, reason, n))
            if status != "принят":
                con.execute("INSERT INTO notification(to_role, kind, text, ts, link) VALUES (?,?,?,?,?)",
                            ("am", "crm", f"Файл CRM {f['name']} {status}: {reason}. Клиенту отправлен запрос нового файла (служебное напоминание).",
                             db.now().strftime(db.TS), "/month"))
        result.append({"name": f["name"], "status": status, "reason": reason, "rows": n})
    return result


def pull_chat() -> list[dict]:
    """Новые сообщения сетей. Возвращает необработанные сообщения сети."""
    new = []
    for net in ("A", "B"):
        msgs, err = get(f"chat/{net}/messages", since=0)
        if err:
            continue
        with db.kot() as con:
            for m in msgs:
                if db.one(con, "SELECT 1 FROM net_message WHERE network=? AND msg_no=?", net, m["msg_no"]):
                    continue
                con.execute("INSERT INTO net_message(network, msg_no, ts, author, text, processed) VALUES (?,?,?,?,?,?)",
                            (net, m["msg_no"], m["ts"], m["author"], m["text"], 0 if m["author"] == "network" else 1))
                if m["author"] == "network":
                    new.append({"network": net, **m})
    return new


def pull_invoices(month: str = "2026-11") -> list[dict]:
    got = []
    for net in ("A", "B"):
        with db.kot() as con:
            if db.one(con, "SELECT 1 FROM invoice WHERE network=? AND month=?", net, month):
                continue
        inv, err = get(f"network/{net}/invoice", month=month)
        if inv:
            with db.kot() as con:
                con.execute("INSERT INTO invoice VALUES (?,?,?,?,?)", (net, month, inv["available"], inv["qty"], inv["amount"]))
            got.append(inv)
    return got


def load_reference():
    """Справочники: сети, план, документы для RAG."""
    plan, _ = get("plan")
    docs, _ = get("documents")
    with db.kot() as con:
        from .generator import NETWORKS
        for k, v in NETWORKS.items():
            con.execute("INSERT OR REPLACE INTO network VALUES (?,?,?,?,?)", (k, v["name"], v["model"], v["rate"], v["channel_mode"]))
        con.executemany("INSERT OR REPLACE INTO media_plan VALUES (?,?,?,?)",
                        [(p["date"], p["budget"], p["installs_a"], p["orders_b"]) for p in plan])
        con.execute("DELETE FROM doc_chunk")
        con.executemany("INSERT INTO doc_chunk(doc, network, clause, text) VALUES (?,?,?,?)",
                        [(d["doc"], d["network"], d["clause"], d["text"]) for d in docs])
