"""
ISKUR (esube.iskur.gov.tr) - KOCAELI / KAMU isyeri turu ilan takip + Telegram bildirim.

Ne yapar:
  - Gercek Chrome (headless) ile ISKUR Acik Is Ilanlari sayfasini acar.
  - Isyeri Turu = Kamu, Il = KOCAELI secip arama yapar.
  - Sonuc tablosundaki ilanlari ayristirir (ilan no, meslek, konum, son tarih...).
  - Daha once gorulen ilanlari iskur_seen.json'da tutar.
  - YENI ilan cikinca Telegram'a "ISKUR Kamu - Kocaeli" basligiyla mesaj atar.

Kullanim:
  python iskur_monitor.py                 -> tek kontrol yapar (zamanlayici bunu cagirir)
  python iskur_monitor.py --show          -> su anki acik Kamu ilanlarini listeler
  python iskur_monitor.py --test-telegram -> Telegram baglantisini test eder
  python iskur_monitor.py --find-chat-id   -> sana yazan sohbetin chat_id'sini bulur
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
STATE_FILE = BASE / "iskur_seen.json"
LOG_FILE = BASE / "monitor.log"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ISKUR_URL = "https://esube.iskur.gov.tr/Istihdam/AcikIsIlanAra.aspx?il=41"
KOCAELI_IL = "41"
MAX_PAGES = 30  # guvenlik siniri (30 * 15 = 450 ilan)


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] (iskur) {msg}"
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


def wait_kamu_results(page, timeout=60):
    """'Ara' tiklandiktan sonra sonucun GERCEKTEN Kamu listesine donusmesini bekle.

    Onemli: Sayfa ilk acildiginda varsayilan olarak OZEL SEKTOR sonuclari gorunur.
    Bu yuzden sadece 'satir var mi' demek yetmez; ilk satirin isveren turu
    'Kamu' olana kadar (ya da gercekten 'kayit bulunamadi' cikana kadar) bekleriz.
    Aksi halde henuz guncellenmemis eski Ozel satirlarini Kamu sanabiliriz.
    """
    start = time.time()
    end = start + timeout
    while time.time() < end:
        rows = page.locator("#divAcikIsAramaGrid a.share-toggle")
        try:
            n = rows.count()
        except Exception:  # noqa: BLE001
            n = 0
        if n > 0:
            # Postback sirasinda grid yeniden cizilir; eski eleman gecersiz
            # (stale/detached) hale gelir ve get_attribute zaman asimina ugrar.
            # Bu yuzden kisa timeout + try/except ile okur, hata olursa donguyu
            # bastan deneriz (yeniden sorgulanan locator taze elemani getirir).
            try:
                ft = (rows.first.get_attribute("data-isverentur", timeout=4000) or "").strip().lower()
            except Exception:  # noqa: BLE001
                ft = ""
            if "kamu" in ft:
                return True
        else:
            try:
                txt = page.locator("#ctl04_ctlGridAcikIslerListeDetail").first.inner_text(timeout=2000)
            except Exception:  # noqa: BLE001
                txt = ""
            # gecici bos durumlari atlamak icin en az 4 sn gecmis olmali
            if "kayıt bulunamadı" in txt and (time.time() - start) >= 4:
                return True
        time.sleep(1)
    return False


def safe_attr(el, name, timeout=4000):
    """Eleman gecici olarak gecersiz (stale/detached) olsa bile None doner."""
    try:
        return (el.get_attribute(name, timeout=timeout) or "").strip()
    except Exception:  # noqa: BLE001
        return None


def parse_rows(page):
    """Sonuc tablosundaki ilanlari data-* niteliklerinden oku."""
    jobs = {}
    rows = page.locator("#divAcikIsAramaGrid a.share-toggle")
    try:
        count = rows.count()
    except Exception:  # noqa: BLE001
        count = 0
    for i in range(count):
        el = rows.nth(i)
        no = safe_attr(el, "data-ilanno")
        if not no:
            continue
        tur = safe_attr(el, "data-isverentur") or ""
        # Arama zaten Kamu; yine de guvenlik icin suz (bos ise kabul et).
        if tur and "kamu" not in tur.lower():
            continue
        jobs[no] = {
            "id": no,
            "title": safe_attr(el, "data-meslekler") or "",
            "tur": tur or "Kamu",
            "yer": safe_attr(el, "data-il") or "",
            "sontarih": safe_attr(el, "data-sontarih") or "",
            "adet": safe_attr(el, "data-acikissayi") or "",
            "calisma": safe_attr(el, "data-calismasekli") or "",
            "url": safe_attr(el, "data-url")
            or f"https://esube.iskur.gov.tr/Istihdam/AcikIsIlanDetay.aspx?uiID={no}",
        }
    return jobs


def search_kamu_kocaeli(page):
    """ISKUR sayfasini ac, Kamu + Kocaeli secip ara. Grid hazir olunca True doner."""
    page.goto(ISKUR_URL, wait_until="domcontentloaded", timeout=90000)
    time.sleep(3)
    # Il = Kocaeli (URL'de de var, ama garantiye al)
    try:
        page.select_option("#ctl04_ctlIl", value=KOCAELI_IL)
        time.sleep(2)
    except Exception as e:  # noqa: BLE001
        log(f"Il secilemedi: {e!r}")
    # Isyeri Turu = Kamu
    page.evaluate("document.getElementById('ctl04_kamuRadio').click()")
    time.sleep(1)
    kamu = page.evaluate("document.getElementById('ctl04_kamuRadio').checked")
    if not kamu:
        page.evaluate("document.getElementById('ctl04_kamuRadio').click()")
        time.sleep(1)
        kamu = page.evaluate("document.getElementById('ctl04_kamuRadio').checked")
    if not kamu:
        log("UYARI: 'Kamu' secilemedi!")
    # Ara
    page.evaluate("document.getElementById('ctl04_ctlAcikIsPageCommand_CommandItem_Search').click()")
    ok = wait_kamu_results(page, timeout=60)
    if not ok:
        log("UYARI: arama sonucu zaman asimi.")
    return ok


def collect_kamu(page):
    """Tum sayfalari gez, Kamu ilanlarini topla."""
    jobs = parse_rows(page)
    for _ in range(MAX_PAGES):
        nxt = page.locator("#ctl04_ctlDataPagerDetay_btnNext")
        try:
            if nxt.count() == 0:
                break
            cls = nxt.first.get_attribute("class", timeout=4000) or ""
        except Exception:  # noqa: BLE001
            break
        if "disabled" in cls:
            break
        first_id = safe_attr(
            page.locator("#divAcikIsAramaGrid a.share-toggle").first, "data-ilanno")
        try:
            page.evaluate("document.getElementById('ctl04_ctlDataPagerDetay_btnNext').click()")
        except Exception as e:  # noqa: BLE001
            log(f"Sonraki sayfa tiklanamadi: {e!r}")
            break
        # Yeni sayfa yuklenene kadar bekle: satirlar gelmeli VE ilk ilan no degismeli
        end = time.time() + 40
        changed = False
        while time.time() < end:
            time.sleep(1)
            cur = page.locator("#divAcikIsAramaGrid a.share-toggle")
            try:
                n = cur.count()
            except Exception:  # noqa: BLE001
                n = 0
            if n == 0:
                continue  # gecici bos (postback surüyor)
            cur_id = safe_attr(cur.first, "data-ilanno")
            if cur_id is not None and cur_id != first_id:
                changed = True
                break
        if not changed:
            break
        new = parse_rows(page)
        added = 0
        for k, v in new.items():
            if k not in jobs:
                jobs[k] = v
                added += 1
        if added == 0:
            break
    return jobs


def build_message(new_jobs):
    lines = ["🏛️ <b>İŞKUR Kamu · Kocaeli — yeni ilan!</b>", ""]
    for j in new_jobs:
        lines.append(f"📌 <b>{html.escape(j['title'])}</b>")
        if j["yer"]:
            lines.append(f"📍 {html.escape(j['yer'])}")
        if j["adet"]:
            lines.append(f"👥 {j['adet']} açık pozisyon")
        if j["calisma"]:
            lines.append(f"🕒 {html.escape(j['calisma'])}")
        if j["sontarih"]:
            lines.append(f"📅 Son başvuru: {j['sontarih']}")
        lines.append(f"🔗 {j['url']}")
        lines.append("")
    lines.append(f"<i>Kaynak: İŞKUR Kamu / Kocaeli · {len(new_jobs)} yeni ilan</i>")
    return "\n".join(lines)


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
        tg_send(token, chat_id, "✅ İŞKUR Kamu (Kocaeli) takip botu testi başarılı. "
                                "Yeni kamu ilanı çıkınca buraya haber vereceğim.")
        log("Test mesaji gonderildi.")
        return

    headless = bool(cfg.get("headless", True))
    if os.environ.get("HEADLESS", "").strip():
        headless = os.environ["HEADLESS"].strip().lower() in ("1", "true", "yes", "on")
    channel = os.environ.get("BROWSER_CHANNEL",
                             cfg.get("browser_channel", "chrome")).strip()

    from playwright.sync_api import sync_playwright

    log(f"Kontrol basliyor... (headless={headless}, channel={channel or 'gomulu-chromium'})")
    with sync_playwright() as p:
        browser = launch_browser(p, headless, channel)
        ctx = browser.new_context(user_agent=USER_AGENT, locale="tr-TR",
                                  viewport={"width": 1366, "height": 900})
        page = ctx.new_page()
        search_kamu_kocaeli(page)
        jobs = collect_kamu(page)
        browser.close()

    log(f"ISKUR Kamu/Kocaeli: toplam {len(jobs)} acik ilan bulundu.")

    if "--show" in args:
        for j in jobs.values():
            log(f"  #{j['id']} {j['title']} | {j['yer']} | {j['adet']} kişi | "
                f"son={j['sontarih']} | {j['calisma']}")
        if not jobs:
            log("  (su an Kamu/Kocaeli ilani yok)")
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
