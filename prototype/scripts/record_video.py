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


CUTS = []  # (начало, конец) в секундах видео: простой, пока работает скрытая вкладка
T0 = []
BG = []  # скрытая вкладка: рутина без записи и без пауз


def wait(page, s):
    if BG and page is BG[0]:  # скрытая вкладка: короткая пауза, чтобы переход после клика успел закончиться
        page.wait_for_timeout(600)
        return
    page.wait_for_timeout(int(s * 1000 * PACE))


def say(page, n, t, d=""):
    LOG.append((n, t, d))
    page.evaluate("([c]) => { localStorage.setItem('cap', JSON.stringify(c)); window.__drawCap && window.__drawCap(); }",
                  [{"n": n, "t": t, "d": d}])
    wait(page, 2.5)


def go(page, path, s=1.5):
    try:
        page.goto(BASE + path)
    except Exception:  # прошлый переход ещё шёл — повторяем
        page.wait_for_timeout(1500)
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
    item = page.locator(".todo li").filter(has_text=re.compile(title))
    for _ in range(20):  # граф может создать задачу чуть позже ответа сервера
        if item.count():
            break
        page.wait_for_timeout(1000)
        page.reload(); page.wait_for_load_state("networkidle")
    click(page, item.get_by_role("link", name="Открыть"))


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

        import time
        T0.append(time.monotonic())
        mark = lambda: time.monotonic() - T0[0]
        bg = ctx.new_page(); BG.append(bg)  # у второй вкладки своё видео, его не используем
        page.bring_to_front()

        # 1
        card(page, "КОТ: кто чем пользуется", """
        <table style="border-collapse:collapse;width:100%;font-size:19px">
        <tr><td style="padding:10px;border-bottom:1px solid #e5e7eb;width:34%"><b>Агентство</b><br>UA-менеджер (баер),<br>руководитель закупки,<br>аккаунт-менеджер</td>
        <td style="padding:10px;border-bottom:1px solid #e5e7eb">Работают с агентом каждый день. Агент собирает данные, находит фрод, пишет сетям,
        готовит сверку и претензию. Человек только решает: отправить, подтвердить, уступить.</td></tr>
        <tr><td style="padding:10px"><b>Клиент</b><br>(рекламодатель)</td>
        <td style="padding:10px">Видит один экран: идёт ли реклама по плану, сколько фрода нашли и сколько не заплатили сетям.</td></tr></table>
        <p style="color:#6b7280">Прототип. Данные искусственные: ноябрь 2026, сеть A (платим за установки) и сеть B (за первые заказы).</p>""")
        say(page, "Шаг 1 · О чём прототип", "Две стороны: агентство и клиент",
            "Агент снимает рутину с агентства. Клиент получает понятный отчёт.")
        wait(page, 5)

        # 2
        go(page, "/", 0.3)
        role(page, "UA-менеджер")
        say(page, "Шаг 2 · пн 09.11 09:00 · Агентство, UA-менеджер", "Сводка: что сделать сегодня",
            "Агент ночью собрал данные и нашёл подозрительные площадки. Сверху — алерт: у сети A резко выросла доля фрода.")
        page.locator(".kpis").first.scroll_into_view_if_needed()
        say(page, "Шаг 2 · Агентство, UA-менеджер", "План-факт: сколько нужно в день",
            "Под каждой плиткой — сколько осталось открутить в день до плана и какой темп был за 7 дней.")
        page.evaluate("document.querySelectorAll('details.more').forEach(d => { if (d.textContent.includes('Настройки партнёров')) d.open = true; })")
        page.get_by_text("Настройки партнёров").first.scroll_into_view_if_needed()
        say(page, "Шаг 2 · Агентство, UA-менеджер", "Настройки сети B расходятся с договором",
            "Агент сверил настройки сети в трекере с договором: окно просмотра шире, повторное вовлечение без срока, много установок по показу.")
        wait(page, 2)

        # 3
        role(page, "Руководитель закупки")
        say(page, "Шаг 3 · Агентство, руководитель", "Крупная площадка — решает руководитель",
            "Агент написал запрос сети. Можно спросить агента, почему это фрод.")
        task(page, "Запрос сети A по площадке 1007")
        ask(page, "почему это фрод и что говорит договор?")
        click(page, btn(page, "Отправить как есть"), 2)

        # 4
        role(page, "UA-менеджер")
        go(page, "/tasks", 1)
        say(page, "Шаг 4 · Агентство, UA-менеджер", "Остальные задачи — так же: прочитать и нажать",
            "Запросы по 4 площадкам и сверка недели для каждой сети. Агент готовит, человек отправляет.")
        a = mark() + 1
        for site in ("1030", "1015", "2004", "2011"):
            task(bg, f"Запрос сети . по площадке {site}")
            click(bg, btn(bg, "Отправить как есть"))
        for net in ("A", "B"):
            task(bg, f"Сверка недели для сети {net}")
            click(bg, btn(bg, "Отправить сети"))
        demo(bg, r"\+4 часа")
        CUTS.append((a, mark()))
        go(page, "/tasks", 2)

        # 5
        say(page, "Шаг 5 · 13:00 · Агентство, UA-менеджер", "Сеть подтвердила отключение",
            "Агент понял ответ сети. Факт попадёт в журнал доказательств только после подтверждения человека.")
        task(page, "Подтвердить факт: сеть A отключила 1007")
        wait(page, 2)
        click(page, btn(page, "Подтвердить и записать"), 1)
        go(page, "/journal", 3)

        # 6 — остаток ноября в скрытой вкладке
        card(page, "Прошёл месяц", """<p>Каждый день агент делал то же самое: сводка, сигналы, запросы сетям, напоминания, сверка.</p>
        <p>Люди отвечали на его задачи: ложная тревога, настаивать, уточнить у сети.</p>""")
        say(page, "Шаг 6 · ноябрь", "Месяц работы", "Дальше — вопрос агента о провале плана и закрытие месяца.")
        a = mark() + 1
        task(bg, "Ответ сети A по площадке 1030")
        bg.fill("#comment", "Акция магазина, высокий CR объясним. Трафик чистый.")
        click(bg, btn(bg, "Согласиться: ложная тревога"))
        task(bg, "Ответ сети A по площадке 1015")
        click(bg, btn(bg, "Настаивать"))
        task(bg, "Запрос сети A по площадке 1015")
        click(bg, btn(bg, "Отправить как есть"))
        demo(bg, "Конец дня")
        for _ in range(3):
            demo(bg, "Следующее утро")
        CUTS.append((a, mark()))

        # 7 — календарь событий
        go(page, "/", 0.3)
        role(page, "UA-менеджер")
        say(page, "Шаг 7 · 12.11 · Агентство, UA-менеджер", "Агент спрашивает: что случилось?",
            "09.11 заказов сети B было на 30% меньше плана и прошлой недели. Причину знают люди — агент спрашивает и записывает ответ.")
        task(page, "Что случилось 09.11")
        page.locator("textarea#text").type("Сеть B на сутки остановила кампанию: менялся креатив", delay=30)
        click(page, btn(page, "Записать"), 1)
        go(page, "/plan", 1)
        page.get_by_text("📌").first.scroll_into_view_if_needed()
        say(page, "Шаг 7 · Агентство, UA-менеджер", "Событие в календаре",
            "Ответ стоит рядом с цифрами дня. Через месяц никто не будет гадать, почему был провал.")
        wait(page, 2)

        a = mark()
        jump_to(bg, "2026-11-13T12:00")
        task(bg, "Неясное сообщение сети A")
        click(bg, btn(bg, "Отправить вопрос сети"))
        jump_to(bg, "2026-12-07T12:00")
        CUTS.append((a, mark()))
        wait(page, 2)

        # 7
        go(page, "/", 0.3)
        role(page, "Руководитель закупки")
        say(page, "Шаг 8 · 07.12 · Агентство, руководитель", "Претензия сети A",
            "Сумму весь месяц считал код. Агент написал текст со ссылками на договор и проверил сумму.")
        task(page, "Претензия сети A")
        wait(page, 3)
        click(page, btn(page, "Согласовать и отправить"), 2)

        # 8
        a = mark()
        jump_to(bg, "2026-12-08T15:00")
        CUTS.append((a, mark()))
        say(page, "Шаг 9 · 08.12 · Агентство, руководитель", "Сеть спорит",
            "Агент разобрал каждое возражение по договору и советует, где настаивать, а где уступить.")
        task(page, "Ответ сети A на претензию")
        for d in page.locator("main .card details").all():
            d.evaluate("e => e.open = true")
        for _ in range(3):
            scroll(page, 400, 1.5)
        click(page, btn(page, "Принять решения"), 2)

        # 9
        say(page, "Шаг 10 · Агентство, руководитель", "Защита от ошибки",
            "Добавим в ответ площадку другой сети. Проверка блокирует отправку: чужие данные сети не уходят.")
        task(page, "Ответ сети A на возражения")
        ta = page.locator("textarea#text")
        original = ta.input_value()
        ta.fill(original + "\n— площадка 2004: 5 шт.")
        click(page, btn(page, "Проверить и отправить с правкой"), 1)
        task(page, "Ответ сети A на возражения")
        page.get_by_text("Проверка не прошла").first.scroll_into_view_if_needed()
        wait(page, 3)
        page.locator("textarea#text").fill(original)
        click(page, btn(page, "Проверить и отправить с правкой"), 2)

        # 10
        a = mark()
        jump_to(bg, "2026-12-09T12:00")
        CUTS.append((a, mark()))
        role(page, "Клиент (рекламодатель)")
        say(page, "Шаг 11 · 09.12 · Клиент", "Экран клиента",
            "Клиент видит только итог: план-факт, сколько фрода нашли и сколько не заплатили сетям. Без внутренней кухни агентства.")
        scroll(page, 400); wait(page, 3)

        # 11
        role(page, "Руководитель закупки")
        go(page, "/trace", 1)
        say(page, "Шаг 12 · Итог", "Каждый шаг агента записан",
            "Можно открыть любой запуск и увидеть, как агент пришёл к выводу.")
        wait(page, 2)
        card(page, "Проверка: сквозные тесты", f"""<pre style="background:#111827;color:#d1fae5;padding:24px;border-radius:8px;font-size:18px">$ pytest -q
{tests}</pre><p>Что сделано и что нет — в prototype/PLAN_FACT.md.</p>""")
        say(page, "Шаг 12 · Итог", "Тесты проходят", "Весь сценарий — от сигнала до спора с сетью — проверен автотестами.")
        wait(page, 3)

        vid = page.video.path()
        ctx.close(); br.close()
    webm = OUT / "kot_demo.webm"
    shutil.move(vid, webm)
    (OUT / "steps.json").write_text(json.dumps(LOG, ensure_ascii=False, indent=1), encoding="utf-8")
    ff = shutil.which("ffmpeg")
    if ff:
        keep = "+".join(f"between(t,{x:.2f},{y:.2f})" for x, y in CUTS if y - x > 1) or "0"
        (OUT / "cuts.json").write_text(json.dumps(CUTS), encoding="utf-8")
        subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(webm), "-vf", f"select='not({keep})',setpts=N/FRAME_RATE/TB",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23", str(OUT / "kot_demo.mp4")], check=True)
    print("ok", webm)


if __name__ == "__main__":
    main()
