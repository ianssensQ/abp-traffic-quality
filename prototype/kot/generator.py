"""FT-01. Генератор искусственного мира.

Все названия вымышлены. Одинаковый seed даёт одинаковые данные.
Периоды: M-1 = октябрь 2026 (обучение ML), M = ноябрь 2026, M+1 = 1–20 декабря.
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta

import numpy as np

from . import db

SEED = 42
START = date(2026, 10, 1)
END = date(2026, 12, 20)
NETWORKS = {
    "A": {"name": "Сеть А", "model": "CPI", "rate": 60.0, "channel_mode": "bot"},
    "B": {"name": "Сеть Б", "model": "CPA", "rate": 500.0, "channel_mode": "reserve"},
}
SITES_A = [str(1000 + i) for i in range(1, 41)]
SITES_B = [str(2000 + i) for i in range(1, 31)]

# Сценарии месяца M (ноябрь). Ключ — площадка.
SCENARIOS_M = {
    "1007": ("S1", "click_injection", date(2026, 11, 5)),
    "1015": ("S2", "click_spam", date(2026, 11, 3)),
    "1022": ("S3", "bots", date(2026, 11, 6)),
    "1030": ("S6", "false_alarm", date(2026, 11, 1)),
    "2004": ("S4", "fake_orders", date(2026, 11, 4)),
    "2011": ("S5", "offgeo", date(2026, 11, 2)),
}
# Сценарии месяца M-1 (октябрь) — из них берётся разметка для ML.
SCENARIOS_M1 = {
    "1003": ("T1", "click_injection", date(2026, 10, 4)),
    "1011": ("T2", "click_spam", date(2026, 10, 8)),
    "1019": ("T3", "bots", date(2026, 10, 3)),
    "1026": ("T4", "click_injection", date(2026, 10, 15)),
    "2007": ("T5", "offgeo", date(2026, 10, 5)),
    "2015": ("T6", "fake_orders", date(2026, 10, 9)),
    "2021": ("T7", "bots", date(2026, 10, 12)),
}
BIG_SITE = "1007"


def daterange(a: date, b: date):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)


def scenario_for(site: str, d: date):
    table = SCENARIOS_M1 if d < date(2026, 11, 1) else SCENARIOS_M if d < date(2026, 12, 1) else {}
    sc = table.get(site)
    if sc and d >= sc[2]:
        return sc
    return None


WORLD_SCHEMA = """
CREATE TABLE w_site_day(date TEXT, network TEXT, site TEXT, clicks INT, installs INT, blocked INT, flagged INT,
    fast_ctit REAL, long_ctit REAL, d1 REAL, offgeo REAL, orders INT, PRIMARY KEY(date, network, site));
CREATE TABLE w_order(order_id TEXT PRIMARY KEY, date TEXT, network TEXT, site TEXT, amount REAL, geo_ok INT,
    crm_kind TEXT, crm_amount REAL);
CREATE TABLE w_crm_file(name TEXT PRIMARY KEY, available TEXT, content TEXT);
CREATE TABLE w_invoice(network TEXT, month TEXT, available TEXT, qty INT, amount REAL);
CREATE TABLE w_doc(doc TEXT, network TEXT, clause TEXT, text TEXT);
CREATE TABLE w_chat(id INTEGER PRIMARY KEY, network TEXT, ts TEXT, author TEXT, text TEXT);
CREATE TABLE w_disabled(network TEXT, site TEXT, ts TEXT);
CREATE TABLE w_label(month TEXT, network TEXT, site TEXT, label INT, reason TEXT);
CREATE TABLE w_plan(date TEXT PRIMARY KEY, budget REAL, installs_a INT, orders_b INT);
CREATE TABLE w_fault(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE w_partner_cfg(network TEXT PRIMARY KEY, click_window_d INT, view_window_d INT, reengage_window_d INT, vta_share REAL);
CREATE TABLE w_script(network TEXT, site TEXT, delay_h REAL, reply TEXT, disables INT, used INT DEFAULT 0);
"""

TRUTH_SCHEMA = """
CREATE TABLE truth(month TEXT, network TEXT, site TEXT, scenario TEXT, kind TEXT, is_fraud INT);
"""


def generate(seed: int = SEED) -> dict:
    rng = np.random.RandomState(seed)
    for p in (db.WORLD_DB, db.TRUTH_DB):
        if p.exists():
            p.unlink()
    w = db.connect(db.WORLD_DB)
    w.executescript(WORLD_SCHEMA)
    t = db.connect(db.TRUTH_DB)
    t.executescript(TRUTH_SCHEMA)

    base_a = {s: max(4, int(rng.lognormal(2.4, 0.6))) for s in SITES_A}
    base_a[BIG_SITE] = 230
    base_b = {s: max(3, int(rng.lognormal(2.3, 0.6))) for s in SITES_B}
    order_seq = 100000
    site_rows, order_rows = [], []

    for d in daterange(START, END):
        ds = d.isoformat()
        weekday_k = 0.9 if d.weekday() >= 5 else 1.0
        lag_b = 0.78 if date(2026, 11, 9) <= d < date(2026, 12, 1) else 1.0  # S9: отставание от плана
        for net, sites, base in (("A", SITES_A, base_a), ("B", SITES_B, base_b)):
            for s in sites:
                inst = int(rng.poisson(base[s] * weekday_k * (lag_b if net == "B" else 1.0)))
                cr = rng.uniform(0.008, 0.025)
                fast = rng.uniform(0.01, 0.06)
                long_ = rng.uniform(0.03, 0.09)
                d1 = rng.uniform(0.28, 0.46)
                offgeo = rng.uniform(0.0, 0.04)
                blocked_share = rng.uniform(0.0, 0.03)
                flag_share = rng.uniform(0.0, 0.03)
                order_rate = rng.uniform(0.18, 0.26)
                fake_share = 0.0
                sc = scenario_for(s, d)
                if sc:
                    kind = sc[1]
                    if kind == "click_injection":
                        fast, flag_share = rng.uniform(0.6, 0.75), rng.uniform(0.1, 0.16)
                        inst = int(inst * 1.3)
                    elif kind == "click_spam":
                        cr, long_ = rng.uniform(0.0002, 0.0005), rng.uniform(0.55, 0.7)
                    elif kind == "bots":
                        d1, blocked_share, order_rate = rng.uniform(0.95, 0.99), rng.uniform(0.25, 0.35), 0.0
                    elif kind == "false_alarm":
                        cr = rng.uniform(0.055, 0.065)
                    elif kind == "offgeo":
                        offgeo = rng.uniform(0.4, 0.5)
                    elif kind == "fake_orders":
                        fake_share = 0.55
                clicks = max(inst, int(inst / cr))
                blocked = int(inst * blocked_share)
                flagged = int(inst * flag_share)
                orders = int(rng.binomial(inst, order_rate)) if net == "B" else 0
                site_rows.append((ds, net, s, clicks, inst, blocked, flagged, round(fast, 3), round(long_, 3),
                                  round(d1, 3), round(offgeo, 3), orders))
                for _ in range(orders):
                    order_seq += 1
                    amount = round(float(rng.normal(1500, 400)), 0)
                    geo_ok = int(rng.rand() >= offgeo)
                    kind, crm_amount = "ok", amount
                    if fake_share and rng.rand() < fake_share:
                        if rng.rand() < 0.7:
                            kind, crm_amount = "missing", None
                        else:
                            kind, crm_amount = "amount_mismatch", round(amount * rng.uniform(0.3, 0.6), 0)
                    order_rows.append((f"O{order_seq}", ds, net, s, amount, geo_ok, kind, crm_amount))

    w.executemany("INSERT INTO w_site_day VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", site_rows)
    w.executemany("INSERT INTO w_order VALUES (?,?,?,?,?,?,?,?)", order_rows)

    # План: ровный по дням, кроме недели распродажи 23–29.11 (нелинейный план).
    for d in daterange(date(2026, 11, 1), date(2026, 12, 31)):
        k = 1.25 if date(2026, 11, 23) <= d <= date(2026, 11, 29) else 1.0
        inst_a = int(sum(base_a.values()) * 0.97 * k)
        ord_b = int(sum(base_b.values()) * 0.22 * k)
        w.execute("INSERT INTO w_plan VALUES (?,?,?,?)", (d.isoformat(), inst_a * 60 + ord_b * 500, inst_a, ord_b))

    # BL-02. Настройки партнёров в трекере. Сеть B: окно просмотра шире договора, повторное вовлечение без срока, много установок по показу.
    w.executemany("INSERT INTO w_partner_cfg VALUES (?,?,?,?,?)", [("A", 7, 0, 30, 0.0), ("B", 7, 7, 0, 0.42)])
    _crm_files(w)
    _invoices(w)
    _documents(w)
    _chat_history_and_scripts(w)
    _labels_and_truth(w, t)
    w.commit(); t.commit()
    stats = {"site_days": len(site_rows), "orders": len(order_rows)}
    w.close(); t.close()
    return stats


def _crm_files(w):
    """Файл CRM каждый понедельник 09:00 за прошлую неделю. Неделя 09–15.11 приходит битой (S13)."""
    monday = date(2026, 11, 2)
    while monday <= date(2026, 12, 14):
        start, end = monday - timedelta(days=7), monday - timedelta(days=1)
        rows = w.execute("SELECT order_id, date, amount, crm_kind, crm_amount FROM w_order "
                         "WHERE network='B' AND date BETWEEN ? AND ? ORDER BY order_id",
                         (start.isoformat(), end.isoformat())).fetchall()
        def build(broken: bool):
            buf = io.StringIO()
            wr = csv.writer(buf)
            wr.writerow(["order_id", "ts"] if broken else ["order_id", "ts", "amount"])
            for oid, ds, amount, kind, crm_amount in rows:
                if kind == "missing":
                    continue
                wr.writerow([oid, ds + " 12:00"] if broken else [oid, ds + " 12:00", crm_amount])
            return buf.getvalue()
        name = f"crm_{start.isoformat()}_{end.isoformat()}.csv"
        if start == date(2026, 11, 9):
            w.execute("INSERT INTO w_crm_file VALUES (?,?,?)", (name.replace(".csv", "_v1.csv"), f"{monday} 09:00", build(True)))
            w.execute("INSERT INTO w_crm_file VALUES (?,?,?)", (name.replace(".csv", "_v2.csv"), f"{monday + timedelta(days=1)} 12:00", build(False)))
        else:
            w.execute("INSERT INTO w_crm_file VALUES (?,?,?)", (name, f"{monday} 09:00", build(False)))
        monday += timedelta(days=7)


def _invoices(w):
    """Счета сетей за ноябрь. Сеть А считает установки без заблокированных. Сеть Б — все заказы. Счёт Б опаздывает (S10)."""
    qa = w.execute("SELECT SUM(installs-blocked) FROM w_site_day WHERE network='A' AND date LIKE '2026-11-%'").fetchone()[0]
    qb = w.execute("SELECT COUNT(*) FROM w_order WHERE network='B' AND date LIKE '2026-11-%'").fetchone()[0]
    w.execute("INSERT INTO w_invoice VALUES ('A','2026-11','2026-12-07 12:00',?,?)", (qa, qa * 60.0))
    w.execute("INSERT INTO w_invoice VALUES ('B','2026-11','2026-12-10 15:00',?,?)", (qb, qb * 500.0))


CONTRACT_COMMON = [
    ("1.1", "Предмет. Сеть привлекает пользователей мобильного приложения доставки «Пример». Агентство оплачивает только целевые действия без признаков фрода."),
    ("2.1", "База расчёта — данные независимого трекера атрибуции. Установки и события, заблокированные антифродом трекера, не атрибутируются Сети и в счёт не включаются."),
    ("3.1", "Сеть направляет отчёт и счёт за отчётный месяц до 8 числа следующего месяца."),
    ("3.2", "Агентство направляет претензию к счёту с расчётом вычетов до 15 числа следующего месяца. Ответ Сети на претензию — в течение 5 рабочих дней."),
    ("4.1", "Основания для вычета: пометки антифрода трекера; трафик площадки после письменного подтверждения её отключения; установки и заказы вне гео доставки; заказы, которых нет в CRM клиента или сумма которых не совпадает с CRM."),
    ("4.2", "Вычет по площадке целиком допускается, если поведение пользователей аномально: возврат на следующий день выше 90% или время от клика до установки меньше 10 секунд у большинства установок."),
    ("4.3", "Одна и та же установка не может быть вычтена дважды: если установка не вошла в счёт, по ней не заявляется вычет."),
    ("8.1", "Оплата Агентством согласованной суммы — в конце месяца, следующего за отчётным."),
]
CONTRACT_A = [
    ("5.1", "Если Сеть не ответила на претензию до 25 числа месяца, следующего за отчётным, претензия считается принятой (молчание означает согласие)."),
    ("6.1", "Претензия после подписания акта принимается только зачётом в счёт следующего месяца."),
    ("7.1", "Окно атрибуции: 7 дней после клика. Просмотры не атрибутируются."),
    ("9.1", "Канал подтверждений: общий чат Агентства и Сети с ботом Агентства. Подтверждение отключения площадки — сообщение в этом чате."),
]
CONTRACT_B = [
    ("5.1", "Если Сеть не ответила на претензию, акт подписывается на бесспорную часть суммы. Спорная часть переносится в следующий месяц."),
    ("6.1", "После подписания акта претензии по отчётному месяцу не принимаются."),
    ("7.1", "Окно атрибуции: 7 дней после клика и 1 день после просмотра."),
    ("9.1", "Канал подтверждений не согласован. Подтверждения приходят в личные сообщения менеджеру Агентства (резервный режим)."),
]
REGLAMENT = [
    ("Р1", "Сверка с каждой сетью на постоплате — раз в неделю. Каждой сети отправляются только её данные."),
    ("Р2", "Площадка, которая дала больше 20% установок сети за неделю, считается крупной. Решение по ней принимает руководитель закупки, аккаунт-менеджер получает уведомление."),
    ("Р3", "Подтверждение отключения площадки ждём 4 рабочих часа, затем напоминание. Нет подтверждения к концу рабочего дня — руководитель закупки пишет руководителю сети."),
    ("Р4", "Если расчёт вычетов больше 15% суммы к оплате или больше 300 тыс. руб., аккаунт-менеджер заранее предупреждает клиента."),
    ("Р5", "О фроде нужно заявить сети в течение отчётного месяца. Причина, впервые заявленная в конце месяца, чаще всего не принимается."),
    ("Р6", "Больше 3 раундов спора без итога или нет ответа сети 5 рабочих дней — спор ведёт руководитель закупки."),
    ("Р7", "Настройки сети в трекере проверяются раз в месяц: доля установок по показу не выше 30%, окно повторного вовлечения не больше 30 дней, окна атрибуции не шире договора."),
]


def _documents(w):
    for net, extra in (("A", CONTRACT_A), ("B", CONTRACT_B)):
        for clause, text in CONTRACT_COMMON + extra:
            w.execute("INSERT INTO w_doc VALUES (?,?,?,?)", (f"Договор с сетью {net}", net, clause, text))
    for clause, text in REGLAMENT:
        w.execute("INSERT INTO w_doc VALUES (?,?,?,?)", ("Регламент агентства (синтетический)", "", clause, text))


def _chat_history_and_scripts(w):
    # Ответы симулятора сети на запросы агентства: (сеть, площадка, задержка в часах, текст, отключает ли)
    scripts = [
        ("A", "1007", 2.0, "Площадку 1007 отключили в {t}. Трафик с неё больше не идёт.", 1),
        ("A", "1022", 1.5, "1022 отключили в {t}, это наш косяк.", 1),
        ("A", "1015", 3.0, "Посмотрели 1015, у партнёра всё нормально.", 0),
        ("A", "1015", 2.0, "По 1015 пока без изменений, партнёр говорит, что трафик живой.", 0),
        ("A", "1030", 2.5, "По 1030: это OEM-витрина, у неё высокий CR — 5,9%. Возврат на следующий день 41%, заказы в норме. Просим не отключать.", 0),
        ("A", "*", 3.0, "Приняли, проверим.", 0),
        ("B", "*", 9999.0, "", 0),  # S8: сеть B молчит
    ]
    for s in scripts:
        w.execute("INSERT INTO w_script(network, site, delay_h, reply, disables) VALUES (?,?,?,?,?)", s)
    # Самостоятельное сообщение сети про несуществующую площадку (S15)
    w.execute("INSERT INTO w_chat(network, ts, author, text) VALUES ('A','2026-11-13 11:05','network',"
              "'По площадке 1099 вопрос закрыли, отключили вчера.')")
    # Ответ сети B после эскалации руководителю сети (S8, выход из ожидания)
    w.execute("INSERT INTO w_chat(network, ts, author, text) VALUES ('B','2026-11-16 12:30','network',"
              "'Извините за задержку. Площадку 2004 отключили сегодня в 12:20.')")
    w.execute("INSERT INTO w_disabled VALUES ('B','2004','2026-11-16 12:20')")


def _labels_and_truth(w, t):
    for table, month in ((SCENARIOS_M1, "2026-10"), (SCENARIOS_M, "2026-11")):
        for site, (sc, kind, _) in table.items():
            net = "A" if site.startswith("1") else "B"
            fraud = int(kind != "false_alarm")
            t.execute("INSERT INTO truth VALUES (?,?,?,?,?,?)", (month, net, site, sc, kind, fraud))
            if month == "2026-10":
                w.execute("INSERT INTO w_label VALUES (?,?,?,?,?)", (month, net, site, fraud, f"итог спора: {kind}"))
        for net, sites in (("A", SITES_A), ("B", SITES_B)):
            for s in sites:
                if s not in table:
                    t.execute("INSERT INTO truth VALUES (?,?,?,?,?,?)", (month, net, s, "", "normal", 0))
                    if month == "2026-10":
                        w.execute("INSERT INTO w_label VALUES (?,?,?,?,?)", (month, net, s, 0, "итог спора: норма"))


if __name__ == "__main__":
    print(generate())
