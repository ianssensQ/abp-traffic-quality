"""Дашборд ДЗ3: метрики процесса «Контроль качества трафика и сверка с сетями» с ИИ-агентом КОТ.

Локально:  streamlit run dashboard/app.py
Данные:    dashboard/data/*.csv (выгрузка prototype/scripts/metrics_export.py)
Методика:  docs/dz3/metrics.md
"""
import pathlib
import sys

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import metrics as M  # noqa: E402

st.set_page_config(page_title="КОТ · метрики процесса", page_icon="📊", layout="wide")

BLUE, ORANGE, GREY, LIGHT = "#257de0", "#f47230", "#666666", "#c9d9ef"
STATUS = {"green": ("#0aac23", "✅", "в норме"), "yellow": ("#fbb315", "⚠️", "внимание"),
          "red": ("#dc3c3d", "⛔", "тревога"), "grey": ("#9c9c9c", "—", "нет данных")}
METHOD = "https://github.com/ianssensQ/abp-traffic-quality/blob/prototype-tz/docs/dz3/metrics.md"
W = "stretch"

st.markdown("""<style>
.tile{border:1px solid #e5e7eb;border-left:6px solid var(--c);border-radius:8px;padding:10px 14px;background:#fff;margin-bottom:10px}
.tile .n{font-size:12px;color:#555;text-transform:uppercase;letter-spacing:.03em}
.tile .v{font-size:28px;font-weight:700;color:#191919;line-height:1.2}
.tile .s{font-size:13px;color:#333}
.tile .t{font-size:12px;color:#555}
.grp{font-weight:700;color:#191919;margin:6px 0 4px}
</style>""", unsafe_allow_html=True)


@st.cache_data
def data():
    d = M.load()
    return d, M.compute(d), M.freshness(d), M.journal(d), M.open_items(d)


d, R, F, J, OPEN = data()


def num(v, digits=1):
    return f"{v:,.{digits}f}".replace(",", " ").replace(".", ",")


def rub(v):
    return f"{v:,.0f} ₽".replace(",", " ")


def ddmm(ts):
    return pd.Timestamp(ts).strftime("%d.%m.%Y %H:%M") if ts else "—"


def tile(key, name, sub):
    t = M.TARGETS[key]
    v = R[key]["value"]
    color, icon, label = STATUS[M.status(key, v)]
    if t["better"] == "band":
        goal = f"цель: отклонение до ±{t['target']}%, тревога больше ±{t['alarm']}%"
        vv = "—" if v is None else ("+" if v > 0 else "") + num(v) + " %"
    else:
        sign, anti = ("≥", "<") if t["better"] == "up" else ("≤", ">")
        goal = f"цель {sign} {t['target']}%, тревога {anti} {t['alarm']}%"
        vv = "—" if v is None else num(v) + " %"
    st.markdown(f"""<div class="tile" style="--c:{color}"><div class="n">{key[1:]}. {name}</div>
    <div class="v">{vv}</div><div class="s">{icon} {label} · {sub}</div><div class="t">{goal} · период: {t['period']}</div></div>""",
                unsafe_allow_html=True)


def layout(fig, h=300, y="", cat=False):
    fig.update_layout(height=h, margin=dict(l=10, r=10, t=30, b=10), plot_bgcolor="#fff", paper_bgcolor="#fff",
                      legend=dict(orientation="h", y=1.14, x=0), yaxis_title=y, font=dict(color="#191919"))
    fig.update_yaxes(gridcolor="#eee", zeroline=False)
    fig.update_xaxes(showgrid=False, type="category" if cat else "-")
    return fig


def weeks(s):
    return "с " + pd.to_datetime(s).dt.strftime("%d.%m")


# ------------------------------------------------------------------ шапка
st.title("КОТ · контроль качества трафика и сверка с сетями")
st.caption(f"Процесс агентства с ИИ-агентом. Клиент — один рекламодатель; сеть A платит за установку, сеть B — за первый заказ. "
           f"Отчётный месяц — **ноябрь 2026**. Работа агента: **{ddmm(F['run_from'])} — {ddmm(F['sim_now'])}** (дата среза). "
           f"Данные трафика: {F['data_from']} — {F['data_to']}. Выгрузка: {ddmm(F['exported_at'])}. "
           f"Данные искусственные — месячный прогон прототипа. [Методика расчёта]({METHOD})")

# ------------------------------------------------------------------ общее состояние
st.subheader("Общее состояние процесса")
c = st.columns(4)
m4, m8 = R["m4"], R["m8"]
wk = m8["weekly"].sort_values("week")
last = f"последняя неделя {num(wk['share'].iloc[-1])}%, до неё {num(wk['share'].iloc[-2])}%" if len(wk) > 1 else ""
with c[0]:
    st.markdown('<div class="grp">Результат</div>', unsafe_allow_html=True)
    tile("m1", "Вычеты, принятые сетью", f"{rub(R['m1']['accepted'])} из {rub(R['m1']['claimed'])}")
    worst = R["m6"]["worst"]
    tile("m6", "План-факт медиаплана", f"хуже всего: {worst[0].lower() + worst[1:]}")
with c[1]:
    st.markdown('<div class="grp">Качество поиска фрода</div>', unsafe_allow_html=True)
    tile("m2", "Найдено площадок с фродом", f"{R['m2']['found']} из {R['m2']['total']}")
    tile("m3", "Точность сигналов", f"{R['m3']['tp']} из {R['m3']['total']} площадок — фрод")
with c[2]:
    st.markdown('<div class="grp">Скорость и сроки</div>', unsafe_allow_html=True)
    tile("m4", "Отключены за 24 часа", f"{m4['in_24h']} из {m4['requests']} площадок; не отключены {m4['requests'] - m4['confirmed']}")
    tile("m5", "Сверки и претензии в срок", f"{R['m5']['on_time']} из {R['m5']['total']}")
    tile("m9", "Площадки с эскалацией", f"{R['m9']['escalated']} из {R['m9']['sites']}: сеть молчала")
with c[3]:
    st.markdown('<div class="grp">Люди и агент</div>', unsafe_allow_html=True)
    tile("m7", "Черновики агента без правок", f"{R['m7']['drafts'] - R['m7']['edits']} из {R['m7']['drafts']}")
    tile("m8", "Запуски агента со сбоем", f"{m8['failed']} из {m8['runs']}; {last}")
    tile("m10", "Запуски без участия человека", f"{R['m10']['auto']} из {R['m10']['runs']}")

ACTION = {
    "m1": "Руководитель разбирает отказы сети по строкам претензии (вкладка «Деньги и план»).",
    "m2": "Аналитик смотрит пропущенные площадки и правила, которые не сработали.",
    "m3": "UA-менеджер разбирает ложные тревоги: менять правило или порог?",
    "m4": "Две площадки с фродом так и не отключены (таблица ниже). UA-менеджер и руководитель решают: эскалация, вычет или отключение в своём кабинете.",
    "m5": "Руководитель проверяет просроченную сверку или претензию.",
    "m6": "После отключения фродовых площадок объём упал. Аккаунт-менеджер обсуждает с клиентом новый план, UA-менеджер ищет чистый трафик на замену.",
    "m7": "Аналитик смотрит, что люди правят в черновиках агента, и меняет шаблон или промпт.",
    "m8": "Инженер открывает журнал на вкладке «Сбои агента»: этап, причина, повторяется ли.",
    "m9": "Руководитель договаривается с сетью о сроке ответа на запросы.",
    "m10": "Аналитик смотрит, какие решения людей можно отдать агенту.",
}
bad = sorted([(k, M.status(k, R[k]["value"])) for k in R if M.status(k, R[k]["value"]) in ("red", "yellow")],
             key=lambda x: (x[1] != "red", int(x[0][1:])))
st.subheader("Где нужно внимание человека")
if not bad:
    st.success("Все метрики в норме.")
for k, s in bad:
    _, icon, label = STATUS[s]
    st.markdown(f"{icon} **{label.capitalize()} · метрика {k[1:]}.** {ACTION[k]}")
for cause in m8["repeat"]:
    st.markdown(f"⛔ **Повторяющийся сбой:** «{cause}» больше 2 раз за неделю — задача инженеру.")
st.markdown(f"**Открытые вопросы на {ddmm(F['sim_now'])}**")
st.dataframe(OPEN.rename(columns={"what": "Что", "object": "Объект", "days": "Дней открыто", "role": "Кто решает",
                                  "next": "Что сделать"}), hide_index=True, width=W)

# ------------------------------------------------------------------ вкладки
tab1, tab2, tab3, tab4, tab5 = st.tabs(["Деньги и план", "Качество поиска фрода", "Скорость и сроки", "Люди", "Сбои агента"])

with tab1:
    a, b = st.columns(2)
    with a:
        st.markdown("**1. Вычеты за ноябрь по сетям, ₽:** заявлено в претензии, принято сетью, цель — 80% заявленного")
        pn = R["m1"]["per_net"]
        fig = go.Figure()
        fig.add_bar(x=pn["network"], y=pn["claimed"], name="Заявлено", marker_color=LIGHT,
                    hovertemplate="Сеть %{x}: заявлено %{y:,.0f} ₽<extra></extra>")
        fig.add_bar(x=pn["network"], y=pn["accepted"], name="Принято сетью", marker_color=BLUE,
                    hovertemplate="Сеть %{x}: принято %{y:,.0f} ₽<extra></extra>")
        fig.add_scatter(x=pn["network"], y=pn["claimed"] * 0.8, mode="markers", name="Цель 80%",
                        marker=dict(symbol="line-ew-open", size=46, color="#191919", line=dict(width=2)),
                        hovertemplate="Цель: %{y:,.0f} ₽<extra></extra>")
        fig.update_layout(barmode="group", bargap=0.35, xaxis_title="сеть")
        st.plotly_chart(layout(fig, 320, "₽"), width=W)
        bo = R["m1"]["by_outcome"]
        share = R["m1"]["share_of_invoice"]
        st.caption(f"Сеть приняла {rub(bo.get('сеть приняла', 0))}; в споре, настаиваем — {rub(bo.get('настаиваем', 0))}; "
                   f"уступили — {rub(bo.get('уступили', 0))}. "
                   + (f"Принятое — {num(share)}% от счетов сетей ({rub(R['m1']['invoice'])})." if share is not None else "Счетов сетей ещё нет."))
    with b:
        line = st.selectbox("6. План-факт по дням, ноябрь", list(R["m6"]["table"]["line"]))
        row = R["m6"]["table"].set_index("line").loc[line]
        dd = R["m6"]["daily"]
        fig = go.Figure()
        fig.add_scatter(x=dd["date"], y=dd["plan_" + row["col"]], name="План", line=dict(color=GREY, width=2, dash="dash"),
                        hovertemplate="%{x}: план %{y:,.0f}<extra></extra>")
        fig.add_scatter(x=dd["date"], y=dd[row["col"]], name="Факт", line=dict(color=BLUE, width=2),
                        hovertemplate="%{x}: факт %{y:,.0f}<extra></extra>")
        for day, text, y in (("2026-11-09", "09.11 отключена A:1007", 1.0), ("2026-11-12", "12.11 отключена A:1022", 0.92),
                             ("2026-11-16", "16.11 отключена B:2004", 0.84)):
            fig.add_vline(x=day, line=dict(color="#aaa", width=1, dash="dot"))
            fig.add_annotation(x=day, y=y, yref="paper", text=text, showarrow=False, xanchor="left", bgcolor="rgba(255,255,255,.8)",
                               font=dict(size=10, color="#555"))
        st.plotly_chart(layout(fig, 320, row["unit"]), width=W)
        t = R["m6"]["table"].copy()
        t["Отклонение"] = t["dev"].map(lambda v: ("+" if v > 0 else "") + num(v) + " %")
        t["Статус"] = t["dev"].map(lambda v: " ".join(STATUS[M.status("m6", v)][1:]))
        st.dataframe(t.rename(columns={"line": "Строка плана", "fact": "Факт", "plan": "План", "unit": "Ед."})
                     [["Строка плана", "Факт", "План", "Ед.", "Отклонение", "Статус"]], hide_index=True, width=W)

with tab2:
    a, b = st.columns(2)
    with a:
        st.markdown(f"**2. Площадки с фродом по разметке — нашёл ли агент** ({R['m2']['found']} из {R['m2']['total']})")
        t = R["m2"]["table"].copy()
        t["Найдена"] = t["first_signal"].notna().map({True: "✅ да", False: "⛔ нет"})
        st.dataframe(t.rename(columns={"network": "Сеть", "site": "Площадка", "kind": "Вид фрода",
                                       "first_signal": "Первый сигнал (дата данных)", "days": "Дней с сигналом"}),
                     hide_index=True, width=W)
    with b:
        st.markdown(f"**3. Площадки с сигналом — подтвердился ли фрод** ({R['m3']['tp']} из {R['m3']['total']})")
        t = R["m3"]["table"].copy()
        t["Итог"] = t["is_fraud"].map({1: "✅ фрод", 0: "⚠️ ложная тревога"})
        t["Человек отметил ложную тревогу"] = t["human_false_alarm"].map({True: "да", False: "—"})
        st.dataframe(t[["network", "site", "first_signal", "Итог", "Человек отметил ложную тревогу"]].rename(
            columns={"network": "Сеть", "site": "Площадка", "first_signal": "Первый сигнал"}), hide_index=True, width=W)
    st.caption("Разметка «фрод / не фрод» есть только в искусственных данных. В пилоте её заменят решения людей "
               "и ответы сетей: ложная тревога — решение UA-менеджера, фрод — запись в журнале доказательств или принятый вычет.")

with tab3:
    a, b = st.columns(2)
    with a:
        st.markdown("**4. Запрос сети «отключить площадку» → подтверждение, часы**")
        t = m4["table"].copy()
        t["Статус"] = [("✅ за 24 ч" if h <= 24 else "⚠️ дольше 24 ч") if ok else "⛔ не отключена"
                       for h, ok in zip(t["hours"], t["confirmed"])]
        t["confirmed_ts"] = t["confirmed_ts"].fillna("—")
        st.dataframe(t.rename(columns={"network": "Сеть", "site": "Площадка", "sent_ts": "Запрос отправлен",
                                       "confirmed_ts": "Сеть подтвердила", "hours": "Часов (до среза, если нет)"})
                     [["Сеть", "Площадка", "Запрос отправлен", "Сеть подтвердила", "Часов (до среза, если нет)", "Статус"]],
                     hide_index=True, width=W)
        med = m4["median_confirmed"]
        st.caption((f"Медиана по подтверждённым — {num(med)} ч. " if med is not None else "")
                   + f"9. Эскалация по {R['m9']['escalated']} из {R['m9']['sites']} площадок: сеть не ответила в срок, "
                   "агент напомнил и передал руководителю.")
    with b:
        st.markdown("**5. Регламентные отправки: сверка недели и претензия**")
        t = R["m5"]["table"].copy()
        t["Статус"] = t["on_time"].map({True: "✅ в срок", False: "⛔ просрочено"})
        t["sent"] = t["sent"].dt.strftime("%d.%m %H:%M").fillna("не отправлено")
        t["due"] = t["due"].dt.strftime("%d.%m %H:%M")
        st.dataframe(t.rename(columns={"what": "Что", "sent": "Отправлено", "due": "Срок"})[["Что", "Отправлено", "Срок", "Статус"]],
                     hide_index=True, width=W)

with tab4:
    a, b = st.columns(2)
    with a:
        st.markdown("**Решения людей по неделям** (неделя с понедельника)")
        w = R["m7"]["weekly"].sort_values("week")
        fig = go.Figure(go.Bar(x=weeks(w["week"]), y=w["decisions"], marker_color=BLUE,
                               hovertemplate="неделя %{x}: %{y} решений<extra></extra>"))
        st.plotly_chart(layout(fig, 280, "решений", cat=True), width=W)
        bg = R["m10"]["by_graph"]
        st.markdown(f"**10. Запуски без участия человека:** {R['m10']['auto']} из {R['m10']['runs']}")
        st.dataframe(bg.rename(columns={"graph_name": "Задача агента", "runs": "Запусков", "with_human": "С решением человека",
                                        "auto": "Без человека"}), hide_index=True, width=W)
    with b:
        st.markdown("**7. Все решения людей по видам.** Черновики агента — «отправить как есть» и «править текст»")
        names = {"approve": "отправить как есть", "confirm": "подтвердить факт", "note": "записать причину",
                 "decide": "решение по спору", "edit": "править текст", "false_alarm": "ложная тревога",
                 "insist": "настаивать", "escalate": "передать руководителю"}
        ba = pd.Series(R["m7"]["by_action"]).rename(index=names).sort_values()
        fig = go.Figure(go.Bar(x=ba.values, y=ba.index, orientation="h",
                               marker_color=[ORANGE if i == "править текст" else BLUE if i == "отправить как есть" else LIGHT
                                             for i in ba.index],
                               hovertemplate="%{y}: %{x}<extra></extra>"))
        fig.update_xaxes(dtick=5, title="решений")
        st.plotly_chart(layout(fig, 300, ""), width=W)
    st.caption("Люди в прогоне действуют по сценарию автотестов и принимают рекомендации агента. Поэтому доля без правок здесь высокая. "
               "В пилоте метрика 7 покажет, насколько черновики агента годятся без доработки.")

with tab5:
    a, b = st.columns(2)
    with a:
        st.markdown("**8. Доля запусков со сбоем по неделям, %** — цель 5%, тревога 10%")
        w = m8["weekly"].sort_values("week")
        fig = go.Figure(go.Bar(x=weeks(w["week"]), y=w["share"], marker_color=STATUS["red"][0],
                               customdata=w[["failed", "runs"]],
                               hovertemplate="неделя %{x}: %{y}% (%{customdata[0]} из %{customdata[1]})<extra></extra>"))
        fig.add_hline(y=5, line=dict(color="#0aac23", dash="dash", width=1.5), annotation_text="цель 5%", annotation_position="top left")
        fig.add_hline(y=10, line=dict(color="#dc3c3d", dash="dash", width=1.5), annotation_text="тревога 10%", annotation_position="top left")
        st.plotly_chart(layout(fig, 300, "% запусков", cat=True), width=W)
    with b:
        st.markdown("**Причины сбоев по неделям** (запусков; больше 2 за неделю — повторяющийся сбой)")
        cw = m8["cause_week"].copy()
        cw.columns = ["с " + pd.Timestamp(x).strftime("%d.%m") for x in cw.columns]
        cw.index.name = "Причина"
        st.dataframe(cw.style.map(lambda v: "background-color:#fde2e2" if v > 2 else ""), width=W)
        bg = m8["by_graph"].copy()
        bg["Доля сбоев"] = (100 * bg["failed"] / bg["runs"]).round(1).map(num) + " %"
        st.dataframe(bg.rename(columns={"graph_name": "Задача агента", "runs": "Запусков", "failed": "Со сбоем"}),
                     hide_index=True, width=W)

    st.markdown("**Журнал отклонений агента** — шаги из журнала `agent_step` (экран «Как думал агент» в прототипе) с исходом не «ok»")
    kinds = st.multiselect("Исход", ["сбой", "защита", "эскалация"], default=["сбой", "защита", "эскалация"])
    f = J[J["outcome"].isin(kinds)]
    st.dataframe(f.rename(columns={"ts": "Время", "run_id": "Запуск", "graph_name": "Задача", "title": "Объект", "node": "Этап",
                                   "outcome": "Исход", "cause": "Причина", "reason": "Подробно"}), hide_index=True, width=W)
    st.markdown("**Разбор одного случая: все шаги запуска**")
    runs = list(dict.fromkeys(J.loc[J["outcome"].isin(["сбой", "защита"]), "run_id"]))
    lab = J[J["outcome"] != "эскалация"].drop_duplicates("run_id").set_index("run_id")
    rid = st.selectbox("Запуск", runs, format_func=lambda r: f"{lab.loc[r, 'ts']} · {lab.loc[r, 'title']} · {lab.loc[r, 'cause']}")
    steps = d["agent_step"].query("run_id == @rid")[["ts", "node", "kind", "action", "outcome", "reason", "ms", "note"]].fillna("")
    st.dataframe(steps.rename(columns={"ts": "Время", "node": "Этап", "kind": "Тип", "action": "Решение человека", "outcome": "Исход",
                                       "reason": "Причина", "ms": "мс", "note": "Заметка"}), hide_index=True, width=W)
    st.caption("Исход размечается при выгрузке по правилам из методики. Сбой — агент не сделал работу полностью: источник с ошибкой, "
               "LLM вернула неверный ответ, проверка остановила текст агента. Защита — проверка остановила ошибку человека, "
               "в метрику 8 не входит. Эскалация — работа ушла человеку по правилу (сеть не ответила в срок).")

st.divider()
st.caption("Источник: prototype/scripts/metrics_export.py → dashboard/data/*.csv. Расчёт: dashboard/metrics.py. "
           "Пороги целей и тревоги — гипотезы пилота.")
