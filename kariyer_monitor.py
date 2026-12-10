"""
Kariyer Kapisi (kariyerkapisi.gov.tr) - KOCAELI kamu ilan takip + Telegram bildirim.

Ne yapar:
  - Kariyer Kapisi'nin RESMI RSS akisini okur (tarayici gerekmez, saf HTTP).
  - Il filtresi = KOCAELI (il id = 612) -> sadece Kocaeli ile ilgili kamu ilanlari gelir.
  - Daha once gorulen ilanlari kariyer_seen.json'da tutar (ilk calistirma sessiz).
  - YENI ilan cikinca Telegram'a "Kariyer Kapisi - Kocaeli" basligiyla mesaj atar.

RSS yapisi (dogrulandi):
  https://kariyerkapisi.gov.tr/RSS?i=612
  Her <item>: <title>, <link> (IlanDetay?i=<uuid>), <category> (ilan turu), <pubDate>.

Kullanim:
  python kariyer_monitor.py                 -> tek kontrol yapar (zamanlayici bunu cagirir)
  python kariyer_monitor.py --show          -> su anki Kocaeli ilanlarini listeler
  python kariyer_monitor.py --test-telegram -> Telegram baglantisini test eder
  python kariyer_monitor.py --find-chat-id  -> sana yazan sohbetin chat_id'sini bulur
"""
import html
import json
import os
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
STATE_FILE = BASE / "kariyer_seen.json"
LOG_FILE = BASE / "monitor.log"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Kariyer Kapisi resmi RSS akisi. i=612 -> Il = KOCAELI.
# (Il id'leri https://api.kariyerkapisi.gov.tr/api/ortak/GetSehirList adresinden gelir.)
FEED_URL = "https://kariyerkapisi.gov.tr/RSS?i=612"


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] (kariyer) {msg}"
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


def _txt(el):
    return (el.text or "").strip() if el is not None else ""


def _fmt_date(raw):
    """'Thu, 03 Dec 2026 00:00:00 +0300' -> '03.12.2026'"""
    if not raw:
        return ""
    try:
        return parsedate_to_datetime(raw).strftime("%d.%m.%Y")
    except Exception:  # noqa: BLE001
        return raw


def fetch_feed(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=45) as resp:
        return resp.read()


def collect_jobs(url):
    """RSS akisindaki Kocaeli ilanlarini id -> bilgi sozlugu olarak topla."""
    raw = fetch_feed(url)
    root = ET.fromstring(raw)
    jobs = {}
    for item in root.iter("item"):
        link = _txt(item.find("link"))
        guid = _txt(item.find("guid")) or link
        title = _txt(item.find("title"))
        if not link:
            continue
        # guid/link -> https://kariyerkapisi.gov.tr/IlanDetay?i=<uuid> ; uuid'yi id yap.
        job_id = guid.rsplit("i=", 1)[-1] if "i=" in guid else guid
        jobs[job_id] = {
            "id": job_id,
            "title": title,
            "url": link,
            "category": _txt(item.find("category")),
            "date": _fmt_date(_txt(item.find("pubDate"))),
        }
    return jobs


def build_message(new_jobs):
    lines = ["🏛️ <b>Kariyer Kapısı · Kocaeli — yeni ilan!</b>", ""]
    for j in new_jobs:
        lines.append(f"📌 <b>{html.escape(j['title'])}</b>")
        if j["category"]:
            lines.append(f"🏷️ {html.escape(j['category'])}")
        if j["date"]:
            lines.append(f"📅 Yayın tarihi: {j['date']}")
        lines.append(f"🔗 {j['url']}")
        lines.append("")
    lines.append(f"<i>Kaynak: kariyerkapisi.gov.tr · {len(new_jobs)} yeni ilan</i>")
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
        tg_send(token, chat_id, "✅ Kariyer Kapısı (Kocaeli) takip botu testi başarılı. "
                                "Kocaeli ile ilgili yeni kamu ilanı çıkınca buraya haber vereceğim.")
        log("Test mesaji gonderildi.")
        return

    url = os.environ.get("KARIYER_FEED_URL", "").strip() or FEED_URL
    log(f"Kontrol basliyor... ({url})")
    try:
        jobs = collect_jobs(url)
    except Exception as e:  # noqa: BLE001
        log(f"RSS okunamadi: {e!r}")
        return

    log(f"Kariyer Kapisi/Kocaeli: {len(jobs)} acik ilan bulundu.")

    if "--show" in args:
        for j in jobs.values():
            log(f"  {j['title']} | {j['category']} | {j['date']}")
        if not jobs:
            log("  (su an Kocaeli ilani yok)")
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
        ", ".join(j["title"] for j in new_jobs))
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
