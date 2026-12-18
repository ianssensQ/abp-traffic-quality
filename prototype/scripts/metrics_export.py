"""Прогоняет месяц работы агента КОТ и выгружает таблицы для дашборда ДЗ3.

Запуск из prototype/:  python scripts/metrics_export.py
Результат: ../dashboard/data/*.csv. Мир свой (KOT_DATA=data/metrics_run), сервер и демо не трогает.
Люди в прогоне — правила ниже (как в тестах), плюс два сбоя: трекер 18.11 и LLM 24.11.
"""
import csv
import json
import os
import pathlib
import sys
from datetime import date, datetime, timedelta

ROOT = pathlib.Path(__file__).resolve().parents[1]
os.environ["KOT_DATA"] = str(ROOT / "data" / "metrics_run")
sys.path.insert(0, str(ROOT))
from kot import agent, db, ingest, sim  # noqa: E402

OUT = ROOT.parent / "dashboard" / "data"
FOREIGN = "\n— площадка 2004: 5 шт."
seen_answer = []


def open_tasks():
    with db.kot() as con:
        return [(t["thread_id"], json.loads(t["payload"])) for t in db.rows(con, "SELECT * FROM task WHERE status='открыта'")]


def decide(th, p):
    k = p["kind"]
    if k == "approve_answer" and th == "claim:A:2026-11":
        seen_answer.append(1)  # человек дописал чужую площадку → проверка блокирует → убрал
        if len(seen_answer) == 1:
            return agent.resume(th, {"action": "edit", "text": p["draft"] + FOREIGN, "by": "head"})
        return agent.resume(th, {"action": "edit", "text": p["draft"].replace(FOREIGN, ""), "by": "head"})
    if k == "confirm_fact":
        agent.resume(th, {"action": "confirm", "by": "buyer"})
    elif k in ("approve_request", "clarify_message", "approve_claim", "approve_recon", "approve_answer"):
        agent.resume(th, {"action": "approve"})
    elif k == "decide_reply":
        agent.resume(th, {"action": p["rec"]["recommendation"], "comment": "согласен с агентом"})
    elif k == "clarify":
        agent.resume(th, {"action": "wait"})
    elif k == "decide_dispute":
        agent.resume(th, {"action": "decide", "choices": {}})
    elif k == "event_note":
        agent.resume(th, {"action": "note", "text": f"Причина со слов UA-менеджера: {p['event']['title']}", "by": "buyer"})


def people():
    for _ in range(6):
        todo = open_tasks()
        if not todo:
            return
        for th, p in todo:
            decide(th, p)


def at(ts):
    sim.advance(ts)
    people()


def main():
    sim.reset()
    d = date(2026, 11, 9)
    while d <= date(2026, 12, 11):
        if d == date(2026, 11, 18):
            ingest.client.post("/fault/tracker/1")
        if d == date(2026, 11, 24):
            db.set_setting("fault_llm", True)
        for h, m in ((9, 0), (13, 0), (19, 5)):
            at(datetime(d.year, d.month, d.day, h, m))
        ingest.client.post("/fault/tracker/0")
        db.set_setting("fault_llm", False)
        d += timedelta(days=1)
    OUT.mkdir(parents=True, exist_ok=True)
    tables = ["site_day", "media_plan", "signal", "decision", "net_request", "fact_journal", "deduction", "claim",
              "invoice", "task", "agent_run", "agent_step", "ingest_log", "alert", "event_note", "notification"]
    with db.kot() as con:
        for t in tables:
            rows = db.rows(con, f"SELECT * FROM {t}")
            if t == "agent_step":  # исход шага по полному выходу, потом обрезаем вход и выход
                last = {}
                for r in rows:
                    r["outcome"], r["reason"], r["cause"] = step_outcome(r, last.get(r["run_id"]))
                    r["action"] = human_action(r) if r["kind"] == "human" else ""
                    last[r["run_id"]] = dict(r)
                for r in rows:
                    r["input"], r["output"] = (r["input"] or "")[:300], (r["output"] or "")[:300]
            write(t, rows)
    con = db.connect(db.TRUTH_DB)
    write("truth", db.rows(con, "SELECT * FROM truth WHERE month='2026-11'"))
    con.close()
    (OUT / "meta.json").write_text(json.dumps({"exported_at": datetime.now().strftime(db.TS), "sim_now": db.now().strftime(db.TS),
                                               "month": "2026-11", "seed": 42}, ensure_ascii=False), encoding="utf-8")
    print("ok", OUT)


def human_action(r):
    try:
        return (json.loads(r["output"] or "{}") or {}).get("action")
    except (ValueError, AttributeError):
        return None


def step_outcome(r, prev=None):
    """Исход шага: (исход, причина, класс причины). Разметка по правилам — после прогона, по полному выходу шага.

    сбой — агент не сделал работу полностью; защита — проверка остановила ошибку человека;
    эскалация — работа ушла человеку по правилу; ok — остальное.
    """
    try:
        o = json.loads(r["output"] or "{}")
    except ValueError:
        o = {}
    o = o if isinstance(o, dict) else {}
    note, node = r["note"] or "", r["node"]
    if r["kind"] == "llm" and note.startswith("СБОЙ LLM"):
        return "сбой", "LLM вернула неверный ответ → текст собран шаблоном", "LLM: неверный ответ"
    if node == "collect" and o.get("errors"):
        errs = [str(e) for e in o["errors"]]
        src = sorted({e.split(":")[0].strip() for e in errs})
        return "сбой", "ошибка источника: " + "; ".join(errs)[:140], "источник: " + ", ".join(src)
    if node == "degraded":
        return "сбой", "нет данных за день → сводка без цифр", "нет данных за день"
    issues = (o.get("data") or {}).get("issues") if node in ("check_answer", "check_claim") else None
    if issues:
        text = "; ".join(issues)[:140]
        if prev is not None and prev["kind"] == "human" and human_action(prev) == "edit":
            return "защита", "проверка остановила правку человека: " + text, "проверка: правка человека"
        return "сбой", "проверка заблокировала текст агента: " + text, "проверка: текст агента"
    dr = o.get("draft") or {}
    if node == "verify_numbers" and (dr.get("dropped") or dr.get("dropped_tone")):
        return "сбой", f"проверка убрала пункты сводки: цифры {dr.get('dropped', 0)}, тон {dr.get('dropped_tone', 0)}", "проверка: пункты сводки"
    if node == "tone_check":
        return "сбой", "в ответе агента приказ → заменён шаблоном", "проверка: тон"
    if node in ("remind", "escalate", "escalate_head"):
        return "эскалация", o.get("outcome", node), "сеть не ответила в срок" if node != "escalate_head" else "спор у руководителя"
    return "ok", "", ""


def write(name, rows):
    with open(OUT / f"{name}.csv", "w", newline="", encoding="utf-8") as f:
        if not rows:
            f.write("")
            return
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


if __name__ == "__main__":
    main()
