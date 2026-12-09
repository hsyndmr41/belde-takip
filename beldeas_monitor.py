"""
Belde A.S. (ik.beldeas.com) is ilani takip ve Telegram bildirim araci.

Ne yapar:
  - Gercek Chrome'u (headless) kullanarak ik.beldeas.com ilan sayfalarini acar.
    (Site bir WAF arkasinda oldugu icin normal istekler bloklaniyor; Chrome geciyor.)
  - Tabloyu ayristirir, daha once gorulen ilanlari seen_jobs.json'da tutar.
  - YENI ilan cikinca Telegram'a mesaj atar.

Kullanim:
  python beldeas_monitor.py              -> tek kontrol yapar (gorev zamanlayici bunu cagirir)
  python beldeas_monitor.py --show       -> su anki acik ilanlari listeler
  python beldeas_monitor.py --test-telegram   -> Telegram baglantisini test eder
  python beldeas_monitor.py --find-chat-id    -> sana yazan sohbetin chat_id'sini bulur
"""
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
STATE_FILE = BASE / "seen_jobs.json"
LOG_FILE = BASE / "monitor.log"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_URLS = [
    "https://ik.beldeas.com/jobs",
    "https://ik.beldeas.com/jobs?company=2",
    "https://ik.beldeas.com/jobs?company=2&department=1",
    "https://ik.beldeas.com/jobs?company=2&department=4",
    "https://ik.beldeas.com/jobs?company=2&department=5",
    "https://ik.beldeas.com/jobs?company=2&department=6",
]


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        if sys.stdout:
            print(line)
    except Exception:  # noqa: BLE001
        pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def load_config():
    if not CONFIG_FILE.exists():
        return {}
    with open(CONFIG_FILE, encoding="utf-8") as f:
        return json.load(f)


def load_state():
    """None dondurur -> dosya hic yok (ilk calistirma)."""
    if not STATE_FILE.exists():
        return None
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def wait_for_waf(page):
    for _ in range(30):
        t = page.title()
        if "Just a moment" not in t and "Checking" not in t and "Loading" not in t:
            return True
        time.sleep(2)
    return False


def collect_jobs(page, urls, delay):
    """Tum URL'leri gez, ilanlari id -> bilgi sozlugu olarak topla."""
    jobs = {}
    for url in urls:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            wait_for_waf(page)
            time.sleep(delay)
            try:
                page.wait_for_selector("#kt_ecommerce_products_table", timeout=15000)
            except Exception:  # noqa: BLE001
                pass

            rows = page.locator("#kt_ecommerce_products_table tbody tr")
            count = rows.count()
            found = 0
            for i in range(count):
                row = rows.nth(i)
                link = row.locator(
                    'a[data-kt-ecommerce-product-filter="product_name"]')
                if link.count() == 0:
                    continue  # "veri yok" satiri veya basliksiz satir
                link = link.first
                href = link.get_attribute("href") or ""
                m = re.search(r"/jobs/(\d+)", href)
                if not m:
                    continue
                job_id = m.group(1)
                cells = row.locator("td")

                def cell(k):
                    try:
                        if cells.count() > k:
                            return cells.nth(k).inner_text().strip()
                    except Exception:  # noqa: BLE001
                        pass
                    return ""

                jobs[job_id] = {
                    "id": job_id,
                    "title": link.inner_text().strip(),
                    "url": f"https://ik.beldeas.com/jobs/{job_id}",
                    "company": cell(2),
                    "department": cell(3),
                    "status": cell(4),
                }
                found += 1
            log(f"  {url} -> {found} ilan")
        except Exception as e:  # noqa: BLE001
            log(f"  HATA ({url}): {e!r}")
    return jobs


def launch_browser(p, headless, channel):
    """Once belirtilen Chrome kanalini dener, olmazsa Playwright'in gomulu
    chromium'unu kullanir (bulut/CI ortamlari icin)."""
    if channel:
        try:
            return p.chromium.launch(channel=channel, headless=headless)
        except Exception as e:  # noqa: BLE001
            log(f"'{channel}' kanali acilamadi ({e}); gomulu chromium deneniyor.")
    return p.chromium.launch(headless=headless)


def tg_send(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    req = urllib.request.Request(url, data=data)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def build_message(new_jobs):
    lines = ["🔔 <b>Yeni iş ilanı yayınlandı!</b>", ""]
    for j in new_jobs:
        lines.append(f"📌 <b>{html.escape(j['title'])}</b>")
        if j["company"]:
            lines.append(f"🏢 {html.escape(j['company'])}")
        if j["department"]:
            lines.append(f"🏷️ {html.escape(j['department'])}")
        lines.append(f"🔗 {j['url']}")
        lines.append("")
    lines.append(f"<i>Kaynak: ik.beldeas.com · {len(new_jobs)} yeni ilan</i>")
    return "\n".join(lines)


def find_chat_id(token):
    if not token:
        log("config.json icinde telegram_bot_token bos.")
        return
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    with urllib.request.urlopen(url, timeout=30) as r:
        data = json.loads(r.read().decode("utf-8"))
    found = set()
    for upd in data.get("result", []):
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat", {})
        cid = chat.get("id")
        if cid and cid not in found:
            found.add(cid)
            name = " ".join(str(chat.get(k, "")) for k in ("first_name", "last_name")).strip()
            log(f"chat_id = {cid}   ({name} @{chat.get('username', '')})")
    if not found:
        log("Sonuc yok. Telegram'da botuna bir mesaj yazip tekrar calistir.")


def main():
    args = sys.argv[1:]
    cfg = load_config()
    token = (os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
             or str(cfg.get("telegram_bot_token", "")).strip())
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID", "").strip()
               or str(cfg.get("telegram_chat_id", "")).strip())

    if "--find-chat-id" in args:
        find_chat_id(token)
        return

    if "--test-telegram" in args:
        if not (token and chat_id):
            log("Once config.json'a telegram_bot_token ve telegram_chat_id gir.")
            return
        tg_send(token, chat_id, "✅ Belde iş ilanı takip botu testi başarılı. "
                                "Yeni ilan çıkınca buraya haber vereceğim.")
        log("Test mesaji gonderildi.")
        return

    urls = cfg.get("watch_urls") or DEFAULT_URLS
    headless = bool(cfg.get("headless", True))
    if os.environ.get("HEADLESS", "").strip():
        headless = os.environ["HEADLESS"].strip().lower() in ("1", "true", "yes", "on")
    channel = os.environ.get("BROWSER_CHANNEL",
                             cfg.get("browser_channel", "chrome")).strip()
    delay = float(cfg.get("request_delay_seconds", 2))

    from playwright.sync_api import sync_playwright

    log(f"Kontrol basliyor... (headless={headless}, channel={channel or 'gomulu-chromium'})")
    with sync_playwright() as p:
        browser = launch_browser(p, headless, channel)
        ctx = browser.new_context(user_agent=USER_AGENT, locale="tr-TR",
                                  viewport={"width": 1366, "height": 900})
        page = ctx.new_page()
        jobs = collect_jobs(page, urls, delay)
        browser.close()

    log(f"Toplam {len(jobs)} acik ilan bulundu.")

    if "--show" in args:
        for j in jobs.values():
            log(f"  #{j['id']} {j['title']} | {j['company']} | {j['department']} | {j['status']}")
        return

    seen = load_state()
    first_run = seen is None
    if first_run:
        seen = {}

    new_jobs = [j for jid, j in jobs.items() if jid not in seen]
    for jid, j in jobs.items():
        seen.setdefault(jid, j)
    save_state(seen)

    if first_run and not cfg.get("notify_on_first_run", False):
        log(f"Ilk calistirma: {len(new_jobs)} ilan kaydedildi (bildirim gonderilmedi).")
        return

    if not new_jobs:
        log("Yeni ilan yok.")
        return

    log(f"!!! {len(new_jobs)} YENI ILAN: " +
        ", ".join(f"#{j['id']} {j['title']}" for j in new_jobs))
    if token and chat_id:
        try:
            tg_send(token, chat_id, build_message(new_jobs))
            log("Telegram bildirimi gonderildi.")
        except Exception as e:  # noqa: BLE001
            log(f"Telegram gonderim hatasi: {e!r}")
    else:
        log("UYARI: telegram_bot_token/chat_id bos; bildirim gonderilemedi.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log(f"BEKLENMEYEN HATA: {e!r}")
        sys.exit(1)
