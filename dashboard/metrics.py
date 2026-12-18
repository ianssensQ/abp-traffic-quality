"""Расчёт метрик ДЗ3 по выгрузке прогона КОТ (dashboard/data/*.csv).

Один источник правды для дашборда (app.py) и для документа (docs/dz3/metrics.md):
    python dashboard/metrics.py   — печатает значения метрик, открытые вопросы и журнал сбоев.
"""
from __future__ import annotations

import json
import pathlib

import pandas as pd

DATA = pathlib.Path(__file__).resolve().parent / "data"
MONTH = "2026-11"

# Цель и граница тревоги. Все пороги — гипотезы пилота (см. docs/dz3/metrics.md).
# better: up — чем больше, тем лучше; down — чем меньше, тем лучше; band — чем ближе к плану, тем лучше.
TARGETS = {
    "m1": dict(target=80, alarm=60, better="up", unit="%", period="претензии за ноябрь"),
    "m2": dict(target=100, alarm=80, better="up", unit="%", period="ноябрь"),
    "m3": dict(target=80, alarm=60, better="up", unit="%", period="ноябрь"),
    "m4": dict(target=80, alarm=50, better="up", unit="%", period="запросы ноября"),
    "m5": dict(target=100, alarm=90, better="up", unit="%", period="09.11–11.12"),
    "m6": dict(target=5, alarm=10, better="band", unit="%", period="ноябрь"),
    "m7": dict(target=80, alarm=60, better="up", unit="%", period="09.11–11.12"),
    "m8": dict(target=5, alarm=10, better="down", unit="%", period="09.11–11.12"),
    "m9": dict(target=20, alarm=40, better="down", unit="%", period="запросы ноября"),
    "m10": dict(target=50, alarm=30, better="up", unit="%", period="09.11–11.12"),
}


def load() -> dict:
    d = {}
    for f in DATA.glob("*.csv"):
        try:
            d[f.stem] = pd.read_csv(f, dtype={"site": str})
        except pd.errors.EmptyDataError:
            d[f.stem] = pd.DataFrame()
    meta = DATA / "meta.json"
    d["meta"] = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {}
    return d


def status(key: str, value) -> str:
    """green — цель достигнута, yellow — между целью и тревогой, red — за границей тревоги, grey — нет данных."""
    if value is None or pd.isna(value):
        return "grey"
    t = TARGETS[key]
    if t["better"] == "up":
        return "green" if value >= t["target"] else "yellow" if value >= t["alarm"] else "red"
    v = abs(value) if t["better"] == "band" else value
    return "green" if v <= t["target"] else "yellow" if v <= t["alarm"] else "red"


def pct(a, b):
    return None if not b else round(100 * a / b, 1)


def now(d):
    return pd.Timestamp(d["meta"].get("sim_now") or d["agent_run"]["started"].max())


# ---------------------------------------------------------------- 1. Деньги
def m1_money(d):
    """Доля заявленных вычетов, которую сеть приняла. Заявлено — сумма до спора (уступленные строки тоже)."""
    x = d["deduction"].query("month == @MONTH and claim_status == 'заявлена'").copy()
    x["claimed"] = x["amount_claimed"].fillna(x["amount"])
    x["accepted"] = x["amount"].where(x["outcome"] == "сеть приняла", 0.0)
    by = x.groupby("outcome")["claimed"].sum().to_dict()
    inv = d["invoice"].query("month == @MONTH")
    per_net = x.groupby("network")[["claimed", "accepted"]].sum()
    per_net["invoice"] = inv.set_index("network")["amount"]
    acc, cl = x["accepted"].sum(), x["claimed"].sum()
    return dict(value=pct(acc, cl), accepted=acc, claimed=cl, invoice=inv["amount"].sum(),
                share_of_invoice=pct(acc, inv["amount"].sum()), by_outcome=by, per_net=per_net.reset_index(), table=x)


# ---------------------------------------------------------------- 2–3. Качество поиска фрода
def _signal_sites(d):
    s = d["signal"]
    s = s[s["date"].str.startswith(MONTH)]
    return s.groupby(["network", "site"]).agg(first_signal=("date", "min"), days=("date", "count")).reset_index()


def m2_recall(d):
    """Доля площадок с фродом (разметка генератора), по которым агент поднял сигнал в месяце."""
    t = d["truth"].query("month == @MONTH and is_fraud == 1")[["network", "site", "kind"]]
    m = t.merge(_signal_sites(d), on=["network", "site"], how="left")
    found = int(m["first_signal"].notna().sum())
    return dict(value=pct(found, len(t)), found=found, total=len(t), table=m)


def m3_precision(d):
    """Доля площадок с сигналом, которые по разметке оказались фродом. Остальные — ложные тревоги."""
    t = d["truth"].query("month == @MONTH")[["network", "site", "is_fraud", "kind"]]
    s = _signal_sites(d).merge(t, on=["network", "site"], how="left")
    s["is_fraud"] = s["is_fraud"].fillna(0).astype(int)
    dec = d["decision"]
    fa = set(dec.loc[dec["type"] == "Ложная тревога", "object"])
    s["human_false_alarm"] = (s["network"] + ":" + s["site"]).isin(fa)
    tp = int(s["is_fraud"].sum())
    return dict(value=pct(tp, len(s)), tp=tp, total=len(s), table=s, human_fa=int(s["human_false_alarm"].sum()))


# ---------------------------------------------------------------- 4. Скорость
def _disable_requests(d):
    r = d["net_request"]
    return r[(r["kind"] == "Отключить площадку у сети") & r["sent_ts"].str.startswith(MONTH)]


def m4_speed(d):
    """Доля площадок с запросом «отключить», которые сеть подтвердила за 24 часа. Без подтверждения — время до среза."""
    first = _disable_requests(d).groupby(["network", "site"])["sent_ts"].min().reset_index()
    fj = d["fact_journal"]
    j = fj[fj["fact_type"] == "disabled"].groupby(["network", "site"])["confirmed_ts"].min().reset_index()
    m = first.merge(j, on=["network", "site"], how="left")
    end = pd.to_datetime(m["confirmed_ts"]).fillna(now(d))
    m["hours"] = ((end - pd.to_datetime(m["sent_ts"])).dt.total_seconds() / 3600).round(1)
    m["confirmed"] = m["confirmed_ts"].notna()
    m["in_24h"] = m["confirmed"] & (m["hours"] <= 24)
    conf = m.loc[m["confirmed"], "hours"]
    return dict(value=pct(int(m["in_24h"].sum()), len(m)), in_24h=int(m["in_24h"].sum()), requests=len(m),
                confirmed=int(m["confirmed"].sum()), median_confirmed=None if conf.empty else float(conf.median()),
                table=m)


# ---------------------------------------------------------------- 5. Сроки
def m5_deadlines(d):
    """Доля регламентных отправок в срок по ожидаемому календарю: сверка каждой сети за каждую закрытую неделю —
    до вторника 23:59 после недели; претензия каждой сети за месяц — до 10 числа следующего месяца."""
    t_end = now(d)
    nets = ["A", "B"]
    dec = d["decision"]
    rec = dec[dec["type"] == "Сверка отправлена"].copy()
    rec["week_end"] = pd.to_datetime(rec["comment"].str.split("…").str[1])
    rec["net"] = rec["object"].str[0]
    sent = rec.groupby(["net", "week_end"])["ts"].min()
    rows = []
    we = pd.Timestamp("2026-11-08")  # агент начал работу 09.11: первая сверка — за 02–08.11
    while we + pd.Timedelta(days=2) <= t_end:  # неделя закрыта и срок наступил
        for n in nets:
            due = we + pd.Timedelta(days=2, hours=23, minutes=59)
            rows.append((f"Сверка {n} за {we - pd.Timedelta(days=6):%d.%m}–{we:%d.%m}", sent.get((n, we)), due))
        we += pd.Timedelta(days=7)
    cl = d["claim"].query("month == @MONTH").set_index("network")["sent_ts"]
    due = pd.Period(MONTH, "M").end_time.normalize() + pd.Timedelta(days=10, hours=23, minutes=59)
    if due <= t_end or len(cl):
        for n in nets:
            rows.append((f"Претензия {n} за {MONTH}", cl.get(n), due))
    t = pd.DataFrame(rows, columns=["what", "sent", "due"])
    t["sent"] = pd.to_datetime(t["sent"])
    t["on_time"] = t["sent"].notna() & (t["sent"] <= t["due"])
    return dict(value=pct(int(t["on_time"].sum()), len(t)), on_time=int(t["on_time"].sum()), total=len(t), table=t)


# ---------------------------------------------------------------- 6. План-факт
def m6_plan(d):
    """Отклонение факта от медиаплана за месяц, %. Три строки плана; метрика — строка с наибольшим отклонением."""
    sd = d["site_day"]
    sd = sd[sd["date"].str.startswith(MONTH)]
    p = d["media_plan"]
    p = p[p["date"].isin(set(sd["date"]))]
    daily = pd.DataFrame({
        "installs_a": sd[sd["network"] == "A"].groupby("date")["installs"].sum(),
        "orders_b": sd[sd["network"] == "B"].groupby("date")["orders"].sum(),
        "spend": sd.groupby("date")["spend"].sum()}).reset_index().merge(
        p.rename(columns={"installs_a": "plan_installs_a", "orders_b": "plan_orders_b", "budget": "plan_spend"}), on="date")
    rows = [("Установки, сеть A", "installs_a", "шт."), ("Первые заказы, сеть B", "orders_b", "шт."), ("Расход", "spend", "₽")]
    t = pd.DataFrame([(n, daily[c].sum(), daily["plan_" + c].sum(), u, c) for n, c, u in rows],
                     columns=["line", "fact", "plan", "unit", "col"])
    t["dev"] = (100 * (t["fact"] / t["plan"] - 1)).round(1)
    worst = t.loc[t["dev"].abs().idxmax()]
    return dict(value=float(worst["dev"]), worst=worst["line"], table=t, daily=daily, days=len(daily))


# ---------------------------------------------------------------- 7. Люди
DRAFT_ACTIONS = {"approve", "edit"}  # решения по черновику агента: отправить как есть или поправить текст


def m7_people(d):
    """Доля черновиков агента (запросы, сверки, претензии, ответы сетям), отправленных без правки текста."""
    s = d["agent_step"]
    h = s[s["kind"] == "human"].copy()
    drafts = h[h["action"].isin(DRAFT_ACTIONS)]
    edits = int((drafts["action"] == "edit").sum())
    h["week"] = pd.to_datetime(h["ts"]).dt.to_period("W-SUN").dt.start_time
    weekly = h.groupby("week").size().rename("decisions").reset_index()
    return dict(value=pct(len(drafts) - edits, len(drafts)), drafts=len(drafts), edits=edits, decisions=len(h),
                by_action=h["action"].value_counts().to_dict(), weekly=weekly)


# ---------------------------------------------------------------- 8–10. Агент
GRAPH = {"morning": "Утренняя сводка", "site": "Работа с площадкой", "recon": "Сверка недели", "claim": "Претензия",
         "clarify": "Неясное сообщение", "event": "Календарь событий"}


def _runs(d):
    r = d["agent_run"].copy()
    s = d["agent_step"]
    r["failed"] = r["id"].isin(set(s.loc[s["outcome"] == "сбой", "run_id"]))
    r["human"] = r["id"].isin(set(s.loc[s["kind"] == "human", "run_id"]))
    r["graph_name"] = r["graph"].map(GRAPH)
    r["week"] = pd.to_datetime(r["started"]).dt.to_period("W-SUN").dt.start_time
    return r


def journal(d):
    """Журнал отклонений: сбои, срабатывания защиты и эскалации — одна строка на шаг."""
    s = d["agent_step"].merge(_runs(d)[["id", "graph_name", "title"]].rename(columns={"id": "run_id"}),
                              on="run_id", how="left")
    return s[s["outcome"] != "ok"][["ts", "run_id", "graph_name", "title", "node", "outcome", "cause", "reason"]]


def m8_reliability(d):
    """Доля запусков агента, где хотя бы один шаг — сбой. Срабатывание защиты на правку человека — не сбой."""
    runs = _runs(d)
    weekly = runs.groupby("week").agg(runs=("id", "count"), failed=("failed", "sum")).reset_index()
    weekly["share"] = (100 * weekly["failed"] / weekly["runs"]).round(1)
    by_graph = runs.groupby("graph_name").agg(runs=("id", "count"), failed=("failed", "sum")).reset_index()
    s = d["agent_step"]
    f = s[s["outcome"] == "сбой"].drop_duplicates(["run_id", "cause"]).merge(
        runs[["id", "week"]].rename(columns={"id": "run_id"}), on="run_id")
    causes = f.groupby("cause")["run_id"].nunique().sort_values()
    cw = f.pivot_table(index="cause", columns="week", values="run_id", aggfunc="nunique", fill_value=0)
    repeat = [c for c in cw.index if (cw.loc[c] > 2).any()]  # одна причина больше 2 раз за неделю — задача инженеру
    return dict(value=pct(int(runs["failed"].sum()), len(runs)), failed=int(runs["failed"].sum()), runs=len(runs),
                weekly=weekly, by_graph=by_graph, causes=causes.to_dict(), cause_week=cw, repeat=repeat,
                guarded=int((s["outcome"] == "защита").sum()))


def m9_escalations(d):
    """Доля площадок с запросом на отключение, где сеть не ответила в срок и агент эскалировал вопрос."""
    r = _disable_requests(d)
    sites = r[["network", "site"]].drop_duplicates()
    s = d["agent_step"]
    esc_runs = set(s.loc[s["node"] == "escalate", "run_id"])
    esc = d["agent_run"][d["agent_run"]["id"].isin(esc_runs)]["title"].str.extract(r"(\w):(\w+)$").dropna()
    esc.columns = ["network", "site"]
    n = len(sites.merge(esc.drop_duplicates(), on=["network", "site"]))
    return dict(value=pct(n, len(sites)), escalated=n, sites=len(sites), reminded=int((r["reminders"] > 0).sum()))


def m10_autonomy(d):
    """Доля запусков агента, которые прошли без единого решения человека (уровень автоматизации)."""
    runs = _runs(d)
    by_graph = runs.groupby("graph_name").agg(runs=("id", "count"), with_human=("human", "sum")).reset_index()
    by_graph["auto"] = by_graph["runs"] - by_graph["with_human"]
    auto = int((~runs["human"]).sum())
    return dict(value=pct(auto, len(runs)), auto=auto, runs=len(runs), by_graph=by_graph)


ALL = [("m1", m1_money), ("m2", m2_recall), ("m3", m3_precision), ("m4", m4_speed), ("m5", m5_deadlines),
       ("m6", m6_plan), ("m7", m7_people), ("m8", m8_reliability), ("m9", m9_escalations), ("m10", m10_autonomy)]


def compute(d=None):
    d = d or load()
    return {k: f(d) for k, f in ALL}


def open_items(d):
    """Что ждёт человека на дату среза: фрод не отключён, спор не закрыт."""
    t = now(d)
    rows = []
    m4 = m4_speed(d)["table"]
    for _, r in m4[~m4["confirmed"]].iterrows():
        rows.append(("Площадка не отключена", f"{r['network']}:{r['site']}", (t - pd.Timestamp(r["sent_ts"])).days,
                     "UA-менеджер, руководитель", "Сеть не подтвердила отключение. Решить: эскалация, вычет, отключение в кабинете"))
    x = d["deduction"].query("month == @MONTH and outcome == 'настаиваем'")
    claims = d["claim"].set_index("network")["sent_ts"]
    for _, r in x.iterrows():
        rows.append(("Спор не закрыт", f"{r['network']}:{r['site']} · {r['amount']:,.0f} ₽".replace(",", " "),
                     (t - pd.Timestamp(claims.get(r["network"]))).days, "Руководитель закупки",
                     f"{r['reason']}. Ждём ответа сети на возражения"))
    return pd.DataFrame(rows, columns=["what", "object", "days", "role", "next"])


def freshness(d):
    m = d["meta"]
    return dict(exported_at=m.get("exported_at"), sim_now=m.get("sim_now"),
                run_from=d["agent_run"]["started"].min(), data_from=d["site_day"]["date"].min(),
                data_to=d["site_day"]["date"].max())


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    pd.set_option("display.width", 250)
    d = load()
    for k, v in compute(d).items():
        print(k, v["value"], TARGETS[k]["unit"], status(k, v["value"]),
              {x: y for x, y in v.items() if not isinstance(y, pd.DataFrame) and x != "value"})
    print(freshness(d))
    print(open_items(d).to_string())
    print(journal(d).drop(columns="reason").to_string())
