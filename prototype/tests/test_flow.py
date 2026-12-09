"""Сквозные тесты сценариев TO-BE на искусственных данных (заглушка LLM, без сети)."""
import json
from datetime import datetime

import pytest

from kot import agent, db, rag, rules, sim


def tasks():
    with db.kot() as con:
        return [(t["thread_id"], json.loads(t["payload"])) for t in db.rows(con, "SELECT * FROM task WHERE status='открыта'")]


def auto(overrides=None):
    """Люди принимают рекомендации агента (или решения из overrides)."""
    overrides = overrides or {}
    for th, p in tasks():
        if th in overrides:
            agent.resume(th, overrides[th]); continue
        k = p["kind"]
        if k in ("approve_request", "clarify_message", "approve_claim"):
            agent.resume(th, {"action": "approve"})
        elif k == "decide_reply":
            agent.resume(th, {"action": p["rec"]["recommendation"], "comment": "согласен с агентом"})
        elif k == "clarify":
            agent.resume(th, {"action": "wait"})
        elif k == "decide_dispute":
            agent.resume(th, {"action": "decide", "choices": {}})


def go(ts):
    sim.advance(datetime.strptime(ts, "%Y-%m-%d %H:%M"))
    auto()


@pytest.fixture(scope="module")
def month():
    sim.reset()
    sim.tick()
    first = {th: p for th, p in tasks()}
    auto()
    for ts in ["2026-11-09 19:05", "2026-11-10 09:00", "2026-11-10 15:00", "2026-11-12 09:00", "2026-11-13 12:00",
               "2026-11-16 09:00", "2026-11-16 13:00", "2026-11-17 09:00", "2026-11-20 09:00", "2026-12-01 09:00",
               "2026-12-07 12:00", "2026-12-08 15:00", "2026-12-10 16:00", "2026-12-11 17:00"]:
        go(ts)
    return first


def q(sql, *a):
    with db.kot() as con:
        return db.rows(con, sql, *a)


def test_ml_trained_on_previous_month(month):
    m = q("SELECT metrics FROM ml_model WHERE active=1")
    assert json.loads(m[0]["metrics"])["trained_on"] == "2026-10"


def test_morning_signals_and_routing(month):
    # S1 крупная площадка идёт руководителю (Р2), остальные — баеру
    assert month["site:A:1007"]["role"] == "head"
    assert month["site:B:2011"]["role"] == "buyer"
    assert {"site:A:1007", "site:A:1015", "site:A:1030", "site:B:2004", "site:B:2011"} <= set(month)


def test_brief_has_only_verified_numbers(month):
    b = json.loads(q("SELECT body FROM brief ORDER BY date LIMIT 1")[0]["body"])
    assert b["items"] and b.get("dropped", 0) == 0


def test_fact_journal_from_network_confirmations(month):
    sites = {(r["network"], r["site"]) for r in q("SELECT * FROM fact_journal")}
    assert ("A", "1007") in sites and ("A", "1022") in sites   # S1, S3
    assert ("B", "2004") in sites                              # S8: после эскалации
    assert ("A", "1015") not in sites                          # S2: сеть не подтвердила


def test_silent_network_escalated(month):
    notes = [n["text"] for n in q("SELECT text FROM notification WHERE to_role='head'")]
    assert any("Сеть B не подтвердила" in t for t in notes)


def test_false_alarm_saved_as_memory(month):
    d = q("SELECT * FROM decision WHERE object='A:1030' AND type='Ложная тревога'")
    assert d and d[0]["comment"]
    assert not q("SELECT 1 FROM signal WHERE site='1030' AND date>'2026-11-09'")  # повторно не тревожим


def test_unknown_site_message_asks_human_and_keeps_journal_clean(month):
    assert not q("SELECT 1 FROM fact_journal WHERE site='1099'")
    assert q("SELECT 1 FROM agent_run WHERE graph='clarify'")


def test_broken_crm_file_rejected(month):
    f = q("SELECT * FROM crm_file WHERE name LIKE '%_v1.csv'")[0]
    assert f["status"] == "отклонён" and "amount" in f["reason"]


def test_claim_sum_matches_code(month):
    c = q("SELECT * FROM claim WHERE network='B'")[0]
    total = sum(r["amount"] for r in q("SELECT amount FROM deduction WHERE network='B' AND month='2026-11'"))
    assert c["text"] and agent.rub(c["amount"]) in c["text"] or c["status"] == "итог спора"
    assert abs(c["amount"] - total) < 1


def test_dispute_uses_contract(month):
    steps = q("SELECT output FROM agent_step WHERE node LIKE 'analyze_objection_1022'")
    assert steps and "4.3" in steps[0]["output"]           # RAG нашёл пункт о двойном вычете
    d = q("SELECT outcome FROM deduction WHERE network='A' AND site='1015' AND reason LIKE 'Площадка целиком%'")
    assert d[0]["outcome"] == "уступили"                   # спам кликами не подходит под п. 4.2
    assert q("SELECT outcome FROM deduction WHERE network='A' AND site='1007' LIMIT 1")[0]["outcome"] == "сеть приняла"


def test_calendar_rule_differs_by_contract(month):
    t = " ".join(r["title"] for r in q("SELECT title FROM calendar_event WHERE kind='акт'"))
    assert "молчание означает согласие" in t and "бесспорную часть" in t


def test_rag_finds_clause():
    r = rag.search("можно ли заявить претензию после подписания акта", "B", k=1)
    assert r and r[0]["ref"] == "п. 6.1"


def test_ask_agent_routes_tools(month):
    r = agent.ask("A:1015", "Почему это фрод и что говорит договор?")
    assert "признаки площадки за 7 дней" in r["tools"] and "поиск по договору и регламенту" in r["tools"]
    assert "1015" in r["answer"]


def test_llm_broken_json_falls_back_to_numbers_only():
    db.set_setting("fault_llm", True)
    try:
        r = agent.ask("A:1007", "Сколько вычетов?")
        assert r["mode"] == "numbers_only" and r["answer"]
    finally:
        db.set_setting("fault_llm", False)


def test_tracker_down_does_not_stop_morning(month):
    from kot import ingest
    ingest.client.post("/fault/tracker/1")
    try:
        with db.kot() as con:
            con.execute("DELETE FROM brief WHERE date=(SELECT MAX(date) FROM brief)")
        sim.tick()
        b = json.loads(q("SELECT body FROM brief ORDER BY date DESC LIMIT 1")[0]["body"])
        assert any("трекер" in it["text"] for it in b["items"])
    finally:
        ingest.client.post("/fault/tracker/0")



def test_same_seed_same_world():
    from kot import generator
    a = generator.generate(7)
    b = generator.generate(7)
    assert a == b


def test_weekly_reconciliation_only_own_network(month):
    r = q("SELECT * FROM reconciliation")
    assert {x["network"] for x in r} == {"A", "B"}
    for x in r:
        other = "1" if x["network"] == "B" else "2"
        assert not any(line.startswith(other) for line in x["body"].splitlines()[1:])


def test_reset_twice_works():
    sim.reset(); agent.graphs(); sim.reset()
    assert q("SELECT value FROM settings WHERE key='sim_now'")
