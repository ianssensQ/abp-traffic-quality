"""Проходит сценарий VIDEO.md в браузере и пишет видео с подписями.

Запуск: сервер на localhost:8800, затем
    python scripts/record_video.py
Результат: data/video/kot_demo.webm (+ .mp4, если есть ffmpeg).
"""
import json
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.request

from playwright.sync_api import sync_playwright

BASE = "http://localhost:8800"
OUT = pathlib.Path(__file__).resolve().parents[1] / "data" / "video"
W, H = 1280, 800
PACE = float(sys.argv[1]) if len(sys.argv) > 1 else 1.0  # множитель пауз
LOG = []

OVERLAY = """
(() => {
 const draw = () => {
  const c = JSON.parse(localStorage.getItem('cap') || 'null');
  let el = document.getElementById('__cap');
  if (!c) { if (el) el.remove(); return; }
  if (!el) { el = document.createElement('div'); el.id='__cap'; document.body.appendChild(el); }
  el.style.cssText = 'position:fixed;left:0;right:0;bottom:0;z-index:99999;background:rgba(17,24,39,.93);color:#fff;'+
   'font:16px/1.45 system-ui,Segoe UI,sans-serif;padding:12px 24px;box-shadow:0 -4px 16px rgba(0,0,0,.25)';
  el.innerHTML = '<div style="font-weight:700;font-size:13px;letter-spacing:.04em;color:#93c5fd;text-transform:uppercase">'+
   c.n + '</div><div style="font-weight:600;font-size:18px">' + c.t + '</div><div style="opacity:.9">' + c.d + '</div>';
  document.body.style.paddingBottom = '130px';
 };
 window.__drawCap = draw;
 if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', draw); else draw();
})();
"""


def wait(page, s):
    page.wait_for_timeout(int(s * 1000 * PACE))


def say(page, n, t, d=""):
    LOG.append((n, t, d))
    page.evaluate("([c]) => { localStorage.setItem('cap', JSON.stringify(c)); window.__drawCap && window.__drawCap(); }",
                  [{"n": n, "t": t, "d": d}])
    wait(page, 2.5)


def go(page, path, s=1.5):
    page.goto(BASE + path)
    page.wait_for_load_state("networkidle")
    wait(page, s)


def click(page, loc, s=1.5):
    loc = loc.first
    loc.scroll_into_view_if_needed()
    loc.evaluate("e => { e.style.outline='3px solid #ef4444'; e.style.outlineOffset='2px'; }")
    wait(page, 0.9)
    loc.click()
    page.wait_for_load_state("networkidle")
    wait(page, s)


def link(page, text):
    return page.get_by_role("link", name=re.compile(text))


def btn(page, text):
    return page.get_by_role("button", name=re.compile(text))


def scroll(page, px=500, s=1.2):
    page.mouse.wheel(0, px)
    wait(page, s)


def role(page, name):
    sel = page.locator("#role")
    sel.evaluate("e => { e.style.outline='3px solid #ef4444'; }")
    wait(page, 0.6)
    with page.expect_navigation():
        sel.select_option(label=name)
    page.wait_for_load_state("networkidle")
    wait(page, 1)


def task(page, title):
    go(page, "/tasks?all=1", 1)
    click(page, page.locator(".todo li").filter(has_text=re.compile(title)).get_by_role("link", name="Открыть"))


def demo(page, label, s=2):
    go(page, "/demo", 0.8)
    click(page, btn(page, label), s)


def jump_to(page, dt):
    go(page, "/demo", 0.8)
    page.fill("input[name=to]", dt)
    click(page, page.locator("form:has(input[name=to]) button"), 2)


def card(page, title, html):
    if not page.url.startswith(BASE):  # подписи хранятся в localStorage сайта
        page.goto(BASE + "/demo")
    page.set_content(f"""<html><body style="margin:0;font:20px/1.5 system-ui,Segoe UI,sans-serif;background:#f8fafc;color:#111827">
    <div style="max-width:1100px;margin:60px auto"><h1 style="font-size:34px">{title}</h1>{html}</div></body></html>""")
    page.evaluate(OVERLAY)


def ask(page, q):
    page.evaluate("document.querySelectorAll('details.ask').forEach(d => d.open = true)")
    inp = page.get_by_label("Вопрос агенту")
    inp.scroll_into_view_if_needed()
    inp.evaluate("e => { e.style.outline='3px solid #ef4444'; }")
    inp.type(q, delay=35)
    wait(page, 0.6)
    inp.press("Enter")
    page.wait_for_load_state("networkidle")
    page.locator("#answers > *").last.wait_for(timeout=180000)
    page.locator("#answers > *").last.scroll_into_view_if_needed()
    wait(page, 5)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    urllib.request.urlopen(urllib.request.Request(BASE + "/demo/reset", method="POST", data=b""), timeout=300).read()
    tests = (OUT / "pytest.txt").read_text(encoding="utf-8") if (OUT / "pytest.txt").exists() else "запустите pytest"
    with sync_playwright() as p:
        br = p.chromium.launch(channel="chrome", headless=True)
        ctx = br.new_context(viewport={"width": W, "height": H}, record_video_dir=str(OUT / "raw"),
                             record_video_size={"width": W, "height": H}, locale="ru-RU")
        ctx.add_init_script(OVERLAY)
        page = ctx.new_page()
        page.set_default_timeout(60000)

        # 1
        card(page, "КОТ — ИИ-агент контроля трафика и сверки с сетями", """
        <p>Прототип ДЗ2. Данные искусственные. Месяц: ноябрь 2026, две сети: A (CPI) и B (CPA).</p>
        <p><b>Агент делает рутину:</b> собирает данные, ищет фрод (правила + ML), пишет сетям, готовит сверку недели,
        считает вычеты, готовит претензию, разбирает возражения по договору (RAG).</p>
        <p><b>Человек решает:</b> отправлять ли сообщение, верен ли факт, ложная ли тревога, что уступить в споре.</p>
        <p>5 графов LangGraph: сводка → площадка → сверка недели → претензия и спор → уточнение. LLM не считает деньги: числа проверяет код.</p>""")
        say(page, "Шаг 1 · Схема", "Что делает агент и что решает человек",
            "Узлы графов повторяют шаги процесса TO-BE. Схема — в README и docs/diagrams/07_to_be.mmd.")
        wait(page, 4)

        # 2
        go(page, "/")
        say(page, "Шаг 2 · пн 09.11 09:00 · UA-менеджер", "Сводка",
            "Сверху — что сделать сегодня. Ниже план-факт и короткая сводка агента. Детали площадок — на вкладке «Площадки».")
        scroll(page, 450); scroll(page, 450); wait(page, 2)

        # 3
        go(page, "/", 0.5)
        say(page, "Шаг 3 · UA-менеджер", "Как агент собрал сводку", "Трассировка: код → правила + ML → LLM → проверка чисел кодом.")
        click(page, link(page, "как агент собрал сводку"), 2)
        scroll(page, 500); wait(page, 2)

        # 4
        role(page, "Руководитель закупки")
        say(page, "Шаг 4 · Руководитель", "Крупная площадка идёт руководителю",
            "1007 даёт больше 20% установок сети A. По регламенту Р2 решает руководитель. UA-менеджер эту задачу решить не может.")
        task(page, "Запрос сети A по площадке 1007")
        wait(page, 2)

        # 5
        say(page, "Шаг 5 · Руководитель", "Спросить агента",
            "Маршрутизатор выбирает инструменты по вопросу: признаки, ML, поиск по договору. Ответ собирает LLM.")
        ask(page, "почему это фрод и что говорит договор?")

        # 6
        say(page, "Шаг 6 · Руководитель", "Отправить запрос сети", "Без решения человека сообщение сети не уходит.")
        click(page, btn(page, "Отправить как есть"), 2)

        # 7
        role(page, "UA-менеджер")
        say(page, "Шаг 7 · UA-менеджер", "UA-менеджер отправляет остальные запросы", "Площадки 1030, 1015 (сеть A), 2004, 2011 (сеть B).")
        for site in ("1030", "1015", "2004", "2011"):
            task(page, f"Запрос сети . по площадке {site}")
            click(page, btn(page, "Отправить как есть"), 1.2)

        # 8
        say(page, "Шаг 8 · понедельник · UA-менеджер", "Сверка недели",
            "Агент собрал файл для каждой сети: только её трафик (Р1). UA-менеджер проверяет и отправляет. Причины получают статус «заявлена».")
        task(page, "Сверка недели для сети A")
        wait(page, 3)
        click(page, btn(page, "Отправить сети"), 1.5)
        task(page, "Сверка недели для сети B")
        click(page, btn(page, "Отправить сети"), 1.5)

        # 9
        demo(page, r"\+4 часа")
        say(page, "Шаг 9 · → 13:00 · UA-менеджер", "Сеть A подтвердила отключение 1007",
            "Агент распознал ответ и предлагает тип. Запись в журнал — только после подтверждения UA-менеджера (FT-10).")
        task(page, "Подтвердить факт: сеть A отключила 1007")
        wait(page, 3)
        click(page, btn(page, "Подтвердить и записать"), 1.5)
        go(page, "/journal", 3)

        # 10
        say(page, "Шаг 10 · 13:00 · UA-менеджер", "Ответ сети по 1030", "Сеть объясняет высокий CR. Агент советует «ложная тревога». Причина станет памятью агента.")
        task(page, "Ответ сети A по площадке 1030")
        wait(page, 2)
        page.fill("#comment", "Акция магазина, высокий CR объясним. Трафик чистый.")
        click(page, btn(page, "Согласиться: ложная тревога"), 2)

        # 11
        say(page, "Шаг 11 · 13:00 · UA-менеджер", "Ответ сети по 1015 без доводов", "Настаиваем. Агент готовит повторный запрос с цифрами.")
        task(page, "Ответ сети A по площадке 1015")
        wait(page, 2)
        click(page, btn(page, "Настаивать"), 1.5)
        task(page, "Запрос сети A по площадке 1015")
        wait(page, 2)
        click(page, btn(page, "Отправить как есть"), 1.5)

        # 12
        go(page, "/journal", 1)
        say(page, "Шаг 12 · 13:00 → 19:05", "Сеть B молчит", "Через 4 рабочих часа агент напомнил сети. В конце дня — эскалация руководителю (Р3).")
        wait(page, 2)
        demo(page, "Конец дня")
        role(page, "Руководитель закупки")
        go(page, "/tasks", 3)

        # 13
        role(page, "UA-менеджер")
        say(page, "Шаг 13 · → 12.11", "Три следующих утра", "Сигналы появляются, когда данных достаточно. 12.11 — новый сигнал 1022 (боты).")
        for _ in range(3):
            demo(page, "Следующее утро", 1.5)
        go(page, "/sites", 3)

        # 14
        jump_to(page, "2026-11-13T12:00")
        say(page, "Шаг 14 · 13.11 12:00 · UA-менеджер", "Неясное сообщение сети",
            "Сеть пишет про площадку 1099. Такой нет. Агент ничего не пишет в журнал и спрашивает человека (S15).")
        task(page, "Неясное сообщение сети A")
        wait(page, 3)
        click(page, btn(page, "Отправить вопрос сети"), 1.5)

        # 15
        jump_to(page, "2026-11-16T09:00")
        role(page, "Аккаунт-менеджер")
        say(page, "Шаг 15 · 16.11 09:00 · Аккаунт-менеджер", "Файлы CRM клиента",
            "Битый файл CRM отклонён с причиной (S13). Аккаунт-менеджер видит уведомление и просит клиента прислать файл заново.")
        go(page, "/month", 1)
        page.get_by_role("heading", name="Файлы CRM клиента").scroll_into_view_if_needed()
        wait(page, 4)

        # 16
        say(page, "Шаг 16 · Сбой источника", "Трекер недоступен", "Сводка честно говорит, каких данных нет. Система не падает (S14).")
        demo(page, "Сломать трекер")
        demo(page, "Пересобрать последнюю сводку")
        go(page, "/", 4)
        demo(page, "Починить трекер")
        demo(page, "Пересобрать последнюю сводку")

        # 17
        say(page, "Шаг 17 · Сбой LLM", "LLM отдаёт неверный JSON", "Агент повторяет запрос, затем отвечает в режиме «только цифры» (S16).")
        demo(page, "LLM отдаёт неверный JSON")
        go(page, "/signal/A/1007", 1)
        ask(page, "почему это фрод?")
        go(page, "/trace?graph=ask", 1)
        click(page, page.locator("main table a[href^='/trace/']"), 3)
        for d in page.locator("details.step.llm").all()[:1]:
            d.locator("summary").click()
        scroll(page, 300); wait(page, 2)
        demo(page, "Починить LLM")

        # 18
        jump_to(page, "2026-12-07T12:00")
        role(page, "Руководитель закупки")
        say(page, "Шаг 18 · 07.12 12:00 · Руководитель", "Претензия сети A",
            "Сумму весь месяц считал код. Агент написал текст со ссылками на договор и проверил сумму. Аккаунт-менеджер предупреждён (Р4).")
        task(page, "Претензия сети A")
        wait(page, 3)
        page.locator("textarea").first.evaluate("e => e.scrollTop = 400")
        wait(page, 2)
        click(page, btn(page, "Согласовать и отправить"), 2)

        # 19
        jump_to(page, "2026-12-08T15:00")
        say(page, "Шаг 19 · 08.12 15:00 · Руководитель", "Ответ сети на претензию",
            "1022: «двойной вычет» — агент находит п. 4.3, ошибки нет. 1015: п. 4.2 не покрывает спам — агент советует уступить.")
        task(page, "Ответ сети A на претензию")
        for d in page.locator("main .card details").all():
            d.evaluate("e => e.open = true")
        for _ in range(4):
            scroll(page, 400, 1.8)
        click(page, btn(page, "Принять решения"), 2)

        # 20
        say(page, "Шаг 20 · Руководитель", "Черновик ответа сети и проверка «только эта сеть»",
            "Добавим в текст площадку сети B. Проверка находит чужие данные и блокирует отправку. Убираем строку — ответ уходит.")
        task(page, "Ответ сети A на возражения")
        ta = page.locator("textarea#text")
        original = ta.input_value()
        ta.evaluate("e => e.style.outline='3px solid #ef4444'")
        ta.fill(original + "\n— площадка 2004: 5 шт.")
        wait(page, 1.5)
        click(page, btn(page, "Проверить и отправить с правкой"), 1.5)
        task(page, "Ответ сети A на возражения")
        page.get_by_text("Проверка не прошла").first.scroll_into_view_if_needed()
        wait(page, 4)
        page.locator("textarea#text").fill(original)
        click(page, btn(page, "Проверить и отправить с правкой"), 2)

        # 21
        jump_to(page, "2026-12-09T12:00")
        say(page, "Шаг 21 · 09.12", "Календарь и итоги спора",
            "Счёт сети B не пришёл к 8 числу — предупреждение (S10). Правило акта из договора: у A молчание = согласие (п. 5.1), у B — нет.")
        go(page, "/month", 4)
        page.get_by_role("heading", name="Реестр вычетов").scroll_into_view_if_needed()
        wait(page, 3)

        # 22
        say(page, "Шаг 22 · Итог", "Трассировка", "Все запуски агента: код, LLM, решения людей, события сети.")
        go(page, "/trace", 4)
        card(page, "Проверка: сквозные тесты", f"""<pre style="background:#111827;color:#d1fae5;padding:24px;border-radius:8px;font-size:18px">$ pytest -q
{tests}</pre><p>Что сделано и что дальше — в prototype/PLAN_FACT.md.</p>""")
        say(page, "Шаг 22 · Итог", "Тесты проходят", "Сценарий пройден от сигнала до ответа сети в споре.")
        wait(page, 4)

        vid = page.video.path()
        ctx.close(); br.close()
    webm = OUT / "kot_demo.webm"
    shutil.move(vid, webm)
    (OUT / "steps.json").write_text(json.dumps(LOG, ensure_ascii=False, indent=1), encoding="utf-8")
    ff = shutil.which("ffmpeg")
    if ff:
        subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(webm), "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-crf", "23", str(OUT / "kot_demo.mp4")], check=True)
    print("ok", webm)


if __name__ == "__main__":
    main()
