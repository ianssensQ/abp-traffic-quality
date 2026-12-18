"""Часы прототипа и пульт демо (FT-17). Время двигает человек: так сценарий месяца проходит за минуты."""
from __future__ import annotations

from datetime import datetime

from . import agent, db, generator, ingest, ml

START_AT = datetime(2026, 11, 9, 9, 0)


def reset(seed: int = generator.SEED) -> dict:
    agent.reset_graphs()
    for p in (db.CHECKPOINT_DB, db.KOT_DB):
        for suffix in ("", "-wal", "-shm"):
            f = p.with_name(p.name + suffix)
            if f.exists():
                f.unlink()
    stats = generator.generate(seed)
    with db.kot() as con:
        con.executescript(db.CORE_SCHEMA)
    db.set_now(START_AT)
    ingest.load_reference()
    model = ml.train("2026-10")
    return {"world": stats, "ml": model}


def tick() -> list[str]:
    """Обработать всё, что случилось к текущему времени."""
    log = []
    now = db.now()
    with db.kot() as con:
        has_brief = db.one(con, "SELECT 1 FROM brief WHERE date=?", (now.date().replace(day=now.day)).isoformat())
        last_brief = db.one(con, "SELECT MAX(date) d FROM brief")["d"]
    yday = (now.date().fromordinal(now.date().toordinal() - 1)).isoformat()
    if db.is_workday(now) and now.hour >= 9 and last_brief != yday and now.date() <= datetime(2026, 12, 21).date():
        agent.run_morning()
        log.append("утренний прогон")
    agent.dispatch_messages()
    agent.check_deadlines()
    if now >= datetime(2026, 12, 7, 12, 0):
        got = ingest.pull_invoices("2026-11")
        for inv in got:
            log.append(f"счёт сети {inv['network']}")
        with db.kot() as con:
            nets = [r["network"] for r in db.rows(con, "SELECT network FROM invoice WHERE month='2026-11'")]
        for n in nets:
            agent.start_claim(n)
        late_invoice_warning(nets)
    agent.dispatch_messages()
    return log


def late_invoice_warning(got: list[str], month: str = "2026-11"):
    """FT-14, S10: отчёт и счёт сети — до 8 числа. Не пришёл к началу 9-го рабочего утра → предупреждение и эскалация."""
    now = db.now()
    y, m = map(int, month.split("-"))
    nxt = datetime(y + (m == 12), m % 12 + 1, 1)
    if now < nxt.replace(day=9, hour=10):  # срок отчёта и счёта — до 8 числа следующего месяца (ТЗ FT-14)
        return
    for net in ("A", "B"):
        if net in got:
            continue
        with db.kot() as con:
            if db.one(con, "SELECT 1 FROM calendar_event WHERE network=? AND month=? AND kind='просрочка'", net, month):
                continue
            con.execute("INSERT INTO calendar_event(network, month, kind, title, due) VALUES (?,?,?,?,?)",
                        (net, month, "просрочка", f"Сеть {net} не прислала отчёт и счёт к 8 числу. Претензию нельзя собрать — срок 9–10 число под угрозой.",
                         now.strftime(db.TS)))
        agent.notify("head", "срок", f"Сеть {net}: нет счёта за {month} после 8 числа. Напишите сети, срок претензии — до 10 числа (резерв до 15).", "/month")
        agent.notify("buyer", "срок", f"Сеть {net}: счёт за {month} опаздывает. Запросите отчёт у сети.", "/month")


def advance(to: datetime) -> list[str]:
    db.set_now(to)
    return tick()
