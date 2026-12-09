"""FT-04, FT-05, FT-13. Правила: признаки площадок, план-факт, предварительный расчёт вычетов.

Пороги — настройки (раздел 5.6 ТЗ). Значения по умолчанию — допущения модели и открытые источники (F25, F26, D12, D17).
"""
from __future__ import annotations

import calendar
import json
from datetime import date, datetime, timedelta

from . import db

DEFAULTS = {
    "thr_fast_ctit": 0.30,      # доля установок с CTIT < 10 с (F25)
    "thr_long_ctit": 0.40,      # доля установок с CTIT 2–24 ч (F25)
    "thr_low_cr": 0.001,        # CR клик→установка ниже 0,1% (F26)
    "thr_high_cr": 0.04,        # высокий CR — слабый признак (F26)
    "thr_d1": 0.90,             # возврат D1 выше 90% — боты (F26)
    "thr_offgeo": 0.20,         # вне гео доставки (D12)
    "thr_crm_mismatch": 0.20,   # заказы нет в CRM или сумма не совпадает (F36)
    "thr_flags": 0.08,          # пометки антифрода — слабый признак
    "big_site_share": 0.20,     # крупная площадка (D17)
    "plan_lag": 0.10,           # отставание от плана
    "client_warn_share": 0.15,  # предупреждение клиента (D17)
    "client_warn_rub": 300000,
}
RATE = {"A": 60.0, "B": 500.0}
WHOLE = {"click_injection": "подмена клика", "bots": "боты", "click_spam": "спам кликами"}

LABELS = {
    "click_injection": ("Время от клика до установки меньше 10 секунд у {v:.0%} установок", "strong"),
    "click_spam": ("Конверсия клик→установка {v:.2%} при ровном CTIT 2–24 ч", "strong"),
    "bots": ("Возврат на следующий день {v:.0%} — так ведут себя боты", "strong"),
    "offgeo": ("Вне гео доставки {v:.0%} трафика", "strong"),
    "fake_orders": ("{v:.0%} заказов нет в CRM или сумма не совпадает", "strong"),
    "high_cr": ("Высокая конверсия клик→установка {v:.1%}", "weak"),
    "antifraud_flags": ("Пометки антифрода у {v:.0%} установок", "weak"),
}


def thr(key):
    return db.setting(key, DEFAULTS[key])


def site_features(con, network: str, site: str, end: str, days: int = 7) -> dict | None:
    start = (date.fromisoformat(end) - timedelta(days=days - 1)).isoformat()
    rs = db.rows(con, "SELECT * FROM site_day WHERE network=? AND site=? AND date BETWEEN ? AND ?", network, site, start, end)
    inst = sum(r["installs"] for r in rs)
    if inst < 20:
        return None
    clicks = sum(r["clicks"] for r in rs)
    w = lambda k: sum(r[k] * r["installs"] for r in rs) / inst
    f = {
        "network": network, "site": site, "from": start, "to": end, "days": len(rs),
        "installs": inst, "clicks": clicks, "blocked": sum(r["blocked"] for r in rs),
        "flagged": sum(r["flagged"] for r in rs), "orders": sum(r["orders"] for r in rs),
        "spend": round(sum(r["spend"] for r in rs), 0),
        "cr": inst / clicks if clicks else 0.0, "fast_ctit": w("fast_ctit"), "long_ctit": w("long_ctit"),
        "d1": w("d1"), "offgeo": w("offgeo"), "flag_share": sum(r["flagged"] for r in rs) / inst,
    }
    tot = db.one(con, "SELECT SUM(installs) s FROM site_day WHERE network=? AND date BETWEEN ? AND ?", network, start, end)["s"] or 1
    f["share"] = inst / tot
    f["crm_mismatch"], f["crm_checked"] = crm_mismatch(con, network, site, start, end)
    return f


def crm_mismatch(con, network, site, start, end):
    if network != "B":
        return 0.0, 0
    last = db.one(con, "SELECT MAX(substr(ts,1,10)) m FROM crm_order")["m"]
    if not last:
        return 0.0, 0
    rs = db.rows(con, """SELECT o.order_id, o.amount, c.amount AS crm_amount FROM orders o
        LEFT JOIN crm_order c ON c.order_id=o.order_id
        WHERE o.network=? AND o.site=? AND o.date BETWEEN ? AND ? AND o.date<=?""", network, site, start, end, last)
    if len(rs) < 5:
        return 0.0, len(rs)
    bad = sum(1 for r in rs if r["crm_amount"] is None or abs(r["crm_amount"] - r["amount"]) > 0.1 * r["amount"])
    return bad / len(rs), len(rs)


def rule_hits(f: dict) -> list[dict]:
    hits = []
    def add(rule, value, thr_key):
        text, strength = LABELS[rule]
        hits.append({"rule": rule, "value": round(value, 4), "threshold": thr(thr_key), "strength": strength,
                     "text": text.format(v=value).replace(".", ",")})
    if f["fast_ctit"] > thr("thr_fast_ctit"):
        add("click_injection", f["fast_ctit"], "thr_fast_ctit")
    if f["long_ctit"] > thr("thr_long_ctit") and f["cr"] < thr("thr_low_cr"):
        add("click_spam", f["cr"], "thr_low_cr")
    if f["d1"] > thr("thr_d1"):
        add("bots", f["d1"], "thr_d1")
    if f["offgeo"] > thr("thr_offgeo"):
        add("offgeo", f["offgeo"], "thr_offgeo")
    if f["crm_mismatch"] > thr("thr_crm_mismatch"):
        add("fake_orders", f["crm_mismatch"], "thr_crm_mismatch")
    if f["cr"] > thr("thr_high_cr"):
        add("high_cr", f["cr"], "thr_high_cr")
    if f["flag_share"] > thr("thr_flags"):
        add("antifraud_flags", f["flag_share"], "thr_flags")
    return hits


def disabled_sites(con) -> set:
    return {(r["network"], r["site"]) for r in db.rows(con, "SELECT network, site FROM fact_journal WHERE fact_type='disabled'")}


def plan_fact(con, day: str) -> dict:
    """FT-04. План-факт на вчера и с начала месяца, линейный прогноз на конец месяца."""
    d = date.fromisoformat(day)
    m0 = d.replace(day=1).isoformat()
    dim = calendar.monthrange(d.year, d.month)[1]
    q = lambda sql, *a: db.one(con, sql, *a)
    fact = q("""SELECT SUM(CASE WHEN network='A' THEN installs-blocked ELSE 0 END) ia,
                SUM(CASE WHEN network='B' THEN orders ELSE 0 END) ob, SUM(spend) sp
                FROM site_day WHERE date BETWEEN ? AND ?""", m0, day)
    yday = q("""SELECT SUM(CASE WHEN network='A' THEN installs-blocked ELSE 0 END) ia,
                SUM(CASE WHEN network='B' THEN orders ELSE 0 END) ob, SUM(spend) sp FROM site_day WHERE date=?""", day)
    plan = q("SELECT SUM(installs_a) ia, SUM(orders_b) ob, SUM(budget) sp FROM media_plan WHERE date BETWEEN ? AND ?", m0, day)
    plan_m = q("SELECT SUM(installs_a) ia, SUM(orders_b) ob, SUM(budget) sp FROM media_plan WHERE date LIKE ?", day[:7] + "-%")
    plan_y = q("SELECT installs_a ia, orders_b ob, budget sp FROM media_plan WHERE date=?", day) or {"ia": 0, "ob": 0, "sp": 0}
    days = (d - d.replace(day=1)).days + 1
    out = []
    for key, title, unit in (("ia", "Установки, сеть A", "шт"), ("ob", "Первые заказы, сеть B", "шт"), ("sp", "Расход", "₽")):
        f, p = (fact[key] or 0), (plan[key] or 0)
        forecast = f / days * dim if days else 0
        dev = (f - p) / p if p else 0
        out.append({"key": key, "title": title, "unit": unit, "yesterday": yday[key] or 0, "plan_yesterday": plan_y[key] or 0,
                    "mtd": f, "plan_mtd": p, "dev": dev, "forecast": forecast, "plan_month": plan_m[key] or 0,
                    "lag": dev < -thr("plan_lag")})
    return {"day": day, "items": out}


EXTRA = " · дополнение"


def recompute_deductions(con, month: str = "2026-11") -> int:
    """FT-13. Предварительный расчёт вычетов месяца по правилам договора (п. 4.1, 4.2)."""
    end = min(db.now().date() - timedelta(days=1), date.fromisoformat(month + "-01").replace(day=28) + timedelta(days=4))
    end = min(end, (date.fromisoformat(month + "-01") + timedelta(days=32)).replace(day=1) - timedelta(days=1)).isoformat()
    m0 = month + "-01"
    keep = {(r["network"], r["site"], r["reason"]): r for r in db.rows(con, "SELECT * FROM deduction WHERE month=?", month)}
    new = {}

    cols = ("network", "month", "site", "reason", "qty", "amount", "basis", "claim_status", "claimed_ts", "outcome")

    def put(net, site, reason, qty, basis):
        """Заявленная сети строка заморожена. Прирост после заявления — отдельная строка «дополнение» для следующей сверки."""
        base = keep.get((net, site, reason))
        extra_reason = reason + EXTRA
        extra = keep.get((net, site, extra_reason))
        if base and (base["outcome"] or base["claim_status"] == "заявлена"):
            frozen = dict(base)
            if extra and extra["claim_status"] == "заявлена" and not base["outcome"]:
                frozen["qty"] += extra["qty"]; frozen["amount"] += extra["amount"]  # дополнение тоже заявлено — сливаем
                extra = None
            new[(net, site, reason)] = tuple(frozen[c] for c in cols)
            if frozen["outcome"]:
                return
            more = int(qty) - frozen["qty"]
            if more > 0:
                new[(net, site, extra_reason)] = (net, month, site, extra_reason, more, more * RATE[net], basis,
                                                  "не заявлена", None, None)
            return
        if qty <= 0:
            return
        new[(net, site, reason)] = (net, month, site, reason, int(qty), qty * RATE[net], basis,
                                    (base or {}).get("claim_status") or "не заявлена", (base or {}).get("claimed_ts"), (base or {}).get("outcome"))

    for r in db.rows(con, "SELECT network, site, SUM(flagged) f FROM site_day WHERE date BETWEEN ? AND ? AND network='A' GROUP BY network, site", m0, end):
        put("A", r["site"], "Пометки антифрода", r["f"], "п. 4.1; отчёт антифрода трекера")
    # Площадка целиком при аномальном поведении (п. 4.2) — по сигналам сильного признака
    for s in db.rows(con, "SELECT network, site, MIN(date) d0, rules FROM signal WHERE date BETWEEN ? AND ? GROUP BY network, site", m0, end):
        rules = {h["rule"] for h in json.loads(s["rules"])}
        whole = rules & {"click_injection", "bots", "click_spam"}
        if s["network"] == "A" and whole:
            start = (date.fromisoformat(s["d0"]) - timedelta(days=6)).isoformat()
            q = db.one(con, "SELECT SUM(installs) i, SUM(blocked) b, SUM(flagged) f FROM site_day WHERE network='A' AND site=? AND date BETWEEN ? AND ?",
                       s["site"], max(start, m0), end)
            rule = sorted(whole)[0]
            put("A", s["site"], f"Площадка целиком: {WHOLE[rule]}", (q["i"] or 0) - (q["b"] or 0) - (q["f"] or 0),
                f"п. 4.2; сигналы с {s['d0']}; журнал фактов")
    for r in db.rows(con, """SELECT o.site, SUM(CASE WHEN c.order_id IS NULL OR ABS(c.amount-o.amount)>0.1*o.amount THEN 1 ELSE 0 END) bad
            FROM orders o LEFT JOIN crm_order c ON c.order_id=o.order_id
            WHERE o.network='B' AND o.date BETWEEN ? AND ? AND o.date<=(SELECT MAX(substr(ts,1,10)) FROM crm_order) GROUP BY o.site""", m0, end):
        put("B", r["site"], "Заказ нет в CRM или сумма не совпадает", r["bad"], "п. 4.1; файлы CRM клиента")
    for r in db.rows(con, "SELECT site, SUM(1-geo_ok) n FROM orders WHERE network='B' AND date BETWEEN ? AND ? GROUP BY site", m0, end):
        put("B", r["site"], "Заказ вне гео доставки", r["n"], "п. 4.1; гео из трекера")
    for key, old in keep.items():  # итог спора и заявленные строки, которые правило больше не даёт, тоже не теряем
        if key not in new and (old["outcome"] or (old["claim_status"] == "заявлена" and not key[2].endswith(EXTRA))):
            new[key] = tuple(old[c] for c in cols)
    con.execute("DELETE FROM deduction WHERE month=?", (month,))
    con.executemany("INSERT INTO deduction(network, month, site, reason, qty, amount, basis, claim_status, claimed_ts, outcome) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)", list(new.values()))
    return len(new)
