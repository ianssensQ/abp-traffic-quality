"""Сквозные тесты сценариев TO-BE на искусственных данных (заглушка LLM, без сети)."""
import json
from datetime import datetime

import pytest

from kot import agent, db, rag, rules, sim


def tasks():
    with db.kot() as con:
        return [(t["thread_id"], json.loads(t["payload"])) for t in db.rows(con, "SELECT * FROM task WHERE status='открыта'")]


def auto(overrides=None):
    """Люди принимают рекомендации агента (или решения из overrides), пока задачи не кончатся."""
    overrides = overrides or {}
    for _ in range(5):
        todo = tasks()
        if not todo:
            return
        for th, p in todo:
            _decide(th, p, overrides)


ANSWER_LOG = []   # что видел человек на шаге «ответ сети в споре» по сети A
FOREIGN = "\n— площадка 2004: 5 шт."   # строка с площадкой чужой сети B


def _decide(th, p, overrides):
    if th in overrides:
        agent.resume(th, overrides[th]); return
    k = p["kind"]
    if k == "approve_answer" and th == "claim:A:2026-11":
        # человек дописывает площадку чужой сети → граф блокирует → человек убирает её → ответ уходит
        ANSWER_LOG.append({"blocked": p["blocked"], "issues": p["issues"]})
        if len(ANSWER_LOG) == 1:
            agent.resume(th, {"action": "edit", "text": p["draft"] + FOREIGN, "by": "head"})
        elif len(ANSWER_LOG) == 2:
            agent.resume(th, {"action": "approve", "by": "head"})           # попытка отправить заблокированное
        else:
            clean = p["draft"].replace(FOREIGN, "")
            agent.resume(th, {"action": "edit", "text": clean, "by": "head"})
        return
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
        agent.resume(th, {"action": "note", "text": f"Тестовая причина: {p['event']['title']}", "by": "buyer"})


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
               "2026-12-07 12:00", "2026-12-08 15:00", "2026-12-09 12:00", "2026-12-10 16:00", "2026-12-11 17:00"]:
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
    assert c["text"] and c["status"] == "итог спора"
    assert abs(c["amount"] - total) < 1                    # итог спора = сумма реестра
    assert q("SELECT 1 FROM agent_step WHERE node='check_claim'")  # сумму в тексте проверил код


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




def test_dispute_outcome_survives_daily_recompute(month):
    before = q("SELECT SUM(amount) a FROM deduction WHERE network='A'")[0]["a"]
    with db.kot() as con:
        rules.recompute_deductions(con)
    after = q("SELECT SUM(amount) a FROM deduction WHERE network='A'")[0]["a"]
    assert abs(before - after) < 1
    c = q("SELECT amount FROM claim WHERE network='A'")[0]["amount"]
    assert abs(c - after) < 1                              # претензия = реестр после спора


def test_fact_needs_buyer_confirmation(month):
    steps = [r["node"] for r in q("SELECT node FROM agent_step WHERE run_id=(SELECT id FROM agent_run WHERE title='Площадка A:1007')")]
    assert "решение человека (interrupt)" in steps and "journal" in steps
    assert steps.index("journal") > max(i for i, n in enumerate(steps) if n == "решение человека (interrupt)")


def test_big_site_disabled_notifies_account_manager(month):
    assert q("SELECT 1 FROM notification WHERE to_role='am' AND text LIKE '%1007%'")   # FT-08, S1


def test_reconciliation_sent_by_buyer_and_claimed(month):
    assert q("SELECT 1 FROM decision WHERE type='Сверка отправлена' AND author_role='buyer'")
    claim_ts = q("SELECT sent_ts FROM claim WHERE network='B'")[0]["sent_ts"]
    early = q("SELECT 1 FROM deduction WHERE network='B' AND claimed_ts < ?", claim_ts)
    assert early                                            # FT-12: часть причин заявлена до претензии


def test_answer_with_other_network_data_is_blocked(month):
    b_sites = [r["site"] for r in q("SELECT DISTINCT site FROM site_day WHERE network='B' LIMIT 10")]
    for s in b_sites:                                       # проверка находит каждую подложенную площадку сети B
        assert agent.foreign_sites(f"Площадка 1022: вычет оставляем. Площадка {s}: 12 шт.", "A") == [s]
    assert agent.foreign_sites("Претензия за 2026-11, итог 2010 ₽", "A") == []   # даты и суммы — не площадки
    # через граф: правка с чужой площадкой → блокировка → попытка отправить → всё ещё блок → исправление → отправлено
    assert ANSWER_LOG[0]["blocked"] is False
    assert ANSWER_LOG[1]["blocked"] is True and "2004" in ANSWER_LOG[1]["issues"][0]
    assert ANSWER_LOG[2]["blocked"] is True
    c = q("SELECT status FROM claim WHERE network='A'")[0]
    assert c["status"] == "итог спора"
    ans = [r["output"] for r in q("SELECT output FROM agent_step WHERE node='send_answer'")]
    assert ans


def test_double_submit_does_not_break_graph(month):
    from fastapi.testclient import TestClient
    from kot import web
    c = TestClient(web.app)
    c.cookies.set("role", "head")
    with db.kot() as con:
        con.execute("INSERT INTO task(thread_id, graph, role, title, payload, status, created, link) VALUES (?,?,?,?,?,?,?,?)",
                    ("claim:Z:dbl", "claim", "head", "тест", json.dumps({"kind": "approve_claim", "draft": "x"}), "закрыта", "2026-12-07 12:00", ""))
        tid = db.one(con, "SELECT MAX(id) i FROM task")["i"]
    r = c.post("/task/claim:Z:dbl", data={"action": "approve", "tid": str(tid)}, follow_redirects=False)
    assert r.status_code == 303 and "already" in r.headers["location"]   # уже решённая задача не продолжает граф
    assert web._resume_once(tid, "claim:Z:dbl", {"action": "approve"}) is False


def test_claimed_rows_frozen_and_growth_goes_to_addendum(month):
    # FT-12/13: заявленная строка не меняется задним числом; прирост уходит в следующую сверку строкой «дополнение»
    bodies = [r["body"] for r in q("SELECT body FROM reconciliation WHERE network='A' ORDER BY id")]
    assert any("1007;Площадка целиком" in b and "дополнение" not in b.split("1007;Площадка целиком")[1][:20] for b in bodies[:1])
    assert any("дополнение" in b for b in bodies[1:])
    assert not q("SELECT 1 FROM deduction WHERE claim_status='не заявлена' AND network='A'")   # к итогу всё заявлено

def test_late_invoice_warning(month):
    ev = q("SELECT * FROM calendar_event WHERE kind='просрочка'")
    assert ev and ev[0]["network"] == "B"                   # S10: счёт сети Б опоздал
    assert q("SELECT 1 FROM notification WHERE to_role='head' AND kind='срок'")


def test_web_rejects_wrong_role(month):
    from fastapi.testclient import TestClient
    from kot.web import app
    with db.kot() as con:
        con.execute("INSERT INTO task(thread_id, graph, role, title, payload, status, created, link) VALUES (?,?,?,?,?,?,?,?)",
                    ("claim:Z:test", "claim", "head", "тест", json.dumps({"kind": "approve_claim", "draft": "x"}), "открыта", "2026-12-07 12:00", ""))
    c = TestClient(app)
    c.cookies.set("role", "buyer")
    r = c.post("/task/claim:Z:test", data={"action": "approve"})
    assert r.status_code == 403
    with db.kot() as con:
        con.execute("DELETE FROM task WHERE thread_id='claim:Z:test'")


def test_rag_memory_is_per_network(month):
    with db.kot() as con:
        con.execute("INSERT INTO decision(object, type, author_role, ts, comment) VALUES ('B:2999','Ложная тревога','buyer','2026-11-20 10:00','уникальныйтекстсетиБ')")
    found = rag.search("уникальныйтекстсетиБ", "A", k=10, include_decisions=True)
    assert not any("уникальныйтекстсетиБ" in x["text"] for x in found)



def test_client_sees_only_own_report(month):
    """Клиент видит один экран: план-факт, фрод, сумму вычетов. Внутренние экраны агентства ему не показываются."""
    from fastapi.testclient import TestClient
    from kot.web import app
    c = TestClient(app)
    c.cookies.set("role", "client")
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/client"
    html = c.get("/client").text
    assert "Качество трафика" in html and "Не платим сетям за фрод" in html
    assert 'href="/tasks"' not in html and 'href="/trace"' not in html
    c.cookies.set("role", "buyer")
    assert 'href="/tasks"' in c.get("/").text



# ---------------- Бэклог из интервью (BL-01 — BL-06) ----------------

def test_agent_does_not_command(month):
    """BL-01. Приказ вместо вывода убирается из сводки; рекомендации и разборы спора без приказов."""
    bad = ["Партнёр плохой, стопай его срочно", "Отключите площадку 1007", "Остановите закупку", "Необходимо отключить площадку",
           "Требуется немедленное отключение", "Нужно стопнуть партнёра", "нужно выключить кампанию"]
    ok = ["Рекомендую повторить запрос: CR 0,03% при пороге 0,1%", "Просим отключить площадку сегодня", "Это не срочно",
          "Сеть ответила: «срочно разберёмся»", "Если подтвердится, нужно отключить площадку", "Решает руководитель закупки"]
    assert all(rules.tone_issues(t) for t in bad), [t for t in bad if not rules.tone_issues(t)]
    assert not any(rules.tone_issues(t) for t in ok), [t for t in ok if rules.tone_issues(t)]
    st = {"day": "2026-11-10", "data": {"signals": [], "plan": {"items": []}, "deductions": {"n": 0, "a": 0}},
          "draft": {"headline": "x", "items": [{"text": "Сеть A: надо отключить площадку немедленно", "numbers": [], "link": "/"},
                                               {"text": "Сеть A: площадка выглядит подозрительно, решает UA-менеджер", "numbers": [], "link": "/"}]}}
    out = agent.m_verify.__wrapped__(st) if hasattr(agent.m_verify, "__wrapped__") else agent.m_verify(st)
    assert len(out["draft"]["items"]) == 1 and out["draft"]["dropped_tone"] == 1
    for t in q("SELECT payload FROM task"):
        p = json.loads(t["payload"])
        texts = [p.get("rec", {}).get("text", "")] + [a.get("reasoning", "") for a in p.get("analysis", [])]
        assert not any(rules.tone_issues(x) for x in texts)


def test_partner_settings_checked_against_contract(month):
    """BL-02. Настройки сети B в трекере расходятся с договором (п. 7.1) и регламентом; у сети A нарушений нет."""
    with db.kot() as con:
        issues = rules.partner_issues(con)
    kinds = {(i["network"], i["kind"]) for i in issues}
    assert kinds == {("B", "view_window"), ("B", "reengage"), ("B", "vta")}
    rows = q("SELECT day, kind FROM alert WHERE kind LIKE 'cfg_%' AND network='B' AND day='2026-11'")
    assert len(rows) == 3  # раз в месяц, без повторов каждое утро


def test_long_ctit_alone_is_not_fraud():
    """BL-03. Длинный CTIT без низкой конверсии — не спам кликами (VPN, сторонние магазины). С ней — сигнал с оговоркой."""
    base = {"fast_ctit": 0.02, "long_ctit": 0.6, "d1": 0.4, "offgeo": 0.0, "crm_mismatch": 0.0, "flag_share": 0.0}
    assert not [h for h in rules.rule_hits({**base, "cr": 0.015}) if h["rule"] == "click_spam"]
    hit = [h for h in rules.rule_hits({**base, "cr": 0.0003}) if h["rule"] == "click_spam"][0]
    assert "VPN" in hit["caveat"]


def test_alerts_fraud_spike_and_overspend(month):
    """BL-04. Всплеск пометок антифрода сети A после начала S1 даёт алерт; перерасход — по порогу настройки."""
    spikes = q("SELECT * FROM alert WHERE kind='fraud_spike'")
    assert spikes and all(a["network"] == "A" for a in spikes) and spikes[0]["day"] >= "2026-11-05"
    assert q("SELECT 1 FROM notification WHERE kind='алерт' AND to_role='buyer'")
    old = db.setting("alert_overspend")
    db.set_setting("alert_overspend", -0.5)
    try:
        with db.kot() as con:
            assert {a["network"] for a in rules.alerts(con, "2026-11-20") if a["kind"] == "overspend"} == {"A", "B"}
    finally:
        db.set_setting("alert_overspend", 0.10 if old is None else old)
    with db.kot() as con:
        assert not [a for a in rules.alerts(con, "2026-11-20") if a["kind"] == "overspend"]


def test_event_calendar_asks_once_per_jump(month):
    """BL-05. Агент спрашивает «что случилось» только при резком скачке; ответ записан и виден на план-факте."""
    ev = q("SELECT date, metric, text FROM event_note ORDER BY date")
    assert ("2026-11-11", "ia") in {(e["date"], e["metric"]) for e in ev}  # после отключения крупной площадки 1007
    per = {}
    for t in q("SELECT thread_id FROM task WHERE graph='event'"):
        _, d, k = t["thread_id"].split(":")
        per.setdefault(k, []).append(datetime.fromisoformat(d))
    for ds in per.values():
        ds.sort()
        assert all((b - a).days >= 7 for a, b in zip(ds, ds[1:]))
    assert len(ev) <= 4


def test_plan_need_per_day(month):
    """BL-06. Сколько осталось до плана и сколько нужно в день; прогноз по темпу 7 дней."""
    with db.kot() as con:
        pf = rules.plan_fact(con, "2026-11-20")
    for p in pf["items"]:
        assert p["days_left"] == 10
        assert p["remain"] == round(max(p["plan_month"] - p["mtd"], 0))
        assert abs(p["need_per_day"] - p["remain"] / 10) <= 1
        assert abs(p["forecast7"] - (p["mtd"] + p["pace7"] * 10)) <= 10  # pace7 округлён до целого


# Тесты ниже сбрасывают мир. Новые тесты с фикстурой month ставить ВЫШЕ этой строки.

def test_no_event_question_when_tracker_down():
    """BL-05 + S14. Нет данных трекера за день — агент не спрашивает «что случилось» (иначе ложные −100%)."""
    from kot import ingest
    sim.reset(); sim.tick()
    ingest.client.post("/fault/tracker/1")
    try:
        sim.advance(datetime(2026, 11, 10, 9, 0))
        assert not q("SELECT 1 FROM task WHERE graph='event' AND thread_id LIKE 'event:2026-11-09:%'")
        assert not q("SELECT 1 FROM alert WHERE day='2026-11-09'")
    finally:
        ingest.client.post("/fault/tracker/0")


def test_reset_twice_works():
    sim.reset(); agent.graphs(); sim.reset()
    assert q("SELECT value FROM settings WHERE key='sim_now'")
