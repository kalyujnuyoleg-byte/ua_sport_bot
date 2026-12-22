#!/usr/bin/env python3
"""Бот спортивних новин України: читає RSS-стрічки і постить нове в Telegram-канал.

Без зовнішніх залежностей (тільки стандартна бібліотека Python 3.8+).

Запуск:
    python bot.py            # звичайний запуск (потрібні змінні середовища)
    python bot.py --check    # перевірити, які стрічки з feeds.txt відповідають
"""
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FEEDS_FILE = ROOT / "feeds.txt"
STATE_FILE = ROOT / "seen.json"

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
MAX_POSTS = int(os.environ.get("MAX_POSTS_PER_RUN", "15"))
MAX_AGE_HOURS = int(os.environ.get("MAX_AGE_HOURS", "48"))
ONLY_UKRAINIAN = os.environ.get("ONLY_UKRAINIAN", "0") == "1"
POST_ON_FIRST_RUN = os.environ.get("POST_ON_FIRST_RUN", "0") == "1"
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
SHOW_SOURCE = os.environ.get("SHOW_SOURCE", "0") == "1"
PAUSE_SECONDS = 3
SEEN_LIMIT = 3000
USER_AGENT = "Mozilla/5.0 (compatible; UaSportNewsBot/1.0)"


# ---------------------------------------------------------------- RSS / Atom

def local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def child(el, name):
    if el is None:
        return None
    for c in el:
        if local(c.tag) == name:
            return c
    return None


def children(el, name):
    return [c for c in el if local(c.tag) == name] if el is not None else []


def text_of(el):
    return (el.text or "").strip() if el is not None else ""


def parse_date(value):
    """Повертає unix-час або 0, якщо дату не вдалося розібрати."""
    value = (value or "").strip()
    if not value:
        return 0
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def find_image(entry):
    for c in entry:
        name = local(c.tag)
        url = c.get("url") or c.get("href") or ""
        ctype = (c.get("type") or "") + (c.get("medium") or "")
        if name == "enclosure" and ctype.startswith("image") and url:
            return url
        if name in ("content", "thumbnail") and url and (
            "image" in ctype or name == "thumbnail"
            or re.search(r"\.(jpe?g|png|webp)(\?|$)", url, re.I)
        ):
            return url
    return ""


def atom_link(entry):
    best = ""
    for c in children(entry, "link"):
        href = c.get("href", "")
        if c.get("rel", "alternate") == "alternate" and href:
            return href
        best = best or href
    return best


def parse_feed(data):
    """Повертає (назва_стрічки, [елементи]) для RSS 2.0 та Atom."""
    root = ET.fromstring(data)
    kind = local(root.tag)
    if kind == "rss":
        channel = child(root, "channel")
        feed_title = text_of(child(channel, "title"))
        entries = children(channel, "item")
    elif kind == "feed":
        feed_title = text_of(child(root, "title"))
        entries = children(root, "entry")
    else:
        raise ValueError("це не RSS/Atom")

    items = []
    for e in entries:
        title = text_of(child(e, "title"))
        if kind == "rss":
            link = text_of(child(e, "link"))
            guid = text_of(child(e, "guid"))
            body = text_of(child(e, "description")) or text_of(child(e, "encoded"))
            date = text_of(child(e, "pubDate")) or text_of(child(e, "date"))
        else:
            link = atom_link(e)
            guid = text_of(child(e, "id"))
            body = text_of(child(e, "summary")) or text_of(child(e, "content"))
            date = text_of(child(e, "published")) or text_of(child(e, "updated"))
        if not title or not (link or guid):
            continue
        items.append({
            "id": guid or link,
            "title": html.unescape(title),
            "link": link or guid,
            "summary": body,
            "image": find_image(e),
            "ts": parse_date(date),
        })
    return feed_title, items


# ------------------------------------------------------------------ helpers

def clean_text(raw, limit):
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",.;:- ") + "…"
    return text


def norm_title(title):
    return re.sub(r"[\W_]+", "", title.lower())


def looks_russian(text):
    """Є російські літери (ы э ъ ё) і немає українських (і ї є ґ)."""
    ru = re.search(r"[ыэъёЫЭЪЁ]", text)
    uk = re.search(r"[іїєґІЇЄҐ]", text)
    return bool(ru) and not uk


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return resp.read()


def load_feeds():
    feeds = []
    for line in FEEDS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url, _, words = line.partition("|")
        keywords = [w.strip().lower() for w in words.split(",") if w.strip()]
        feeds.append((url.strip(), keywords))
    return feeds


def load_state():
    if not STATE_FILE.exists():
        return None
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def save_state(ids, titles):
    data = {"ids": ids[-SEEN_LIMIT:], "titles": titles[-SEEN_LIMIT:]}
    STATE_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8"
    )


# ----------------------------------------------------------------- Telegram

class TelegramError(Exception):
    def __init__(self, code, description):
        super().__init__(f"{code}: {description}")
        self.code = code


def tg(method, payload):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    body = urllib.parse.urlencode(payload).encode()
    for _ in range(3):
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, data=body), timeout=30
            ) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            try:
                info = json.loads(err.read() or b"{}")
            except ValueError:
                info = {}
            if err.code == 429:
                wait = info.get("parameters", {}).get("retry_after", 10)
                time.sleep(int(wait) + 1)
                continue
            raise TelegramError(err.code, info.get("description", "помилка"))
        except urllib.error.URLError as err:
            raise TelegramError(0, f"мережа: {type(err.reason).__name__}")
    raise TelegramError(429, "забагато запитів")


def translate_google(text):
    """Безкоштовний неофіційний переклад Google (без ключа)."""
    q = urllib.parse.urlencode({"client": "gtx", "sl": "auto", "tl": "uk",
                                "dt": "t", "q": text})
    data = json.loads(fetch("https://translate.googleapis.com/translate_a/single?" + q))
    return "".join(part[0] for part in data[0] if part and part[0]).strip()


def translate_claude(title, summary):
    """Якісніший переклад через Claude API, якщо задано ANTHROPIC_API_KEY."""
    prompt = (
        "Переклади український спортивний новинний текст з англійської на українську. "
        "Стиль: природна журналістська українська, імена боксерів та назви поясів "
        "залишай у загальноприйнятій транслітерації. Поверни тільки переклад: "
        "перший рядок — заголовок, порожній рядок, далі — текст (якщо він є).\n\n"
        f"{title}\n\n{summary}"
    )
    body = json.dumps({
        "model": os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5"),
        "max_tokens": 1000,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body,
        headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        out = json.load(resp)["content"][0]["text"].strip()
    head, _, rest = out.partition("\n")
    return head.strip(), rest.strip()


def translate_item(item):
    title = clean_text(item["title"], 250)
    summary = clean_text(item["summary"], 350)
    if summary and norm_title(summary) == norm_title(title):
        summary = ""
    if ANTHROPIC_KEY:
        try:
            return translate_claude(title, summary)
        except Exception as err:  # noqa: BLE001
            print(f"[!] Claude-переклад не вдався ({type(err).__name__}), пробую Google")
    t = translate_google(title)
    s = translate_google(summary) if summary else ""
    return t, s


def og_image(page_url):
    """Велика картинка зі сторінки статті (og:image / twitter:image)."""
    try:
        req = urllib.request.Request(page_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as resp:
            head = resp.read(400_000).decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return ""
    for tag in re.findall(r"<meta\b[^>]*>", head, re.I):
        if re.search(r'(?:property|name)=["\'](?:og:image|twitter:image)(?::src)?["\']', tag, re.I):
            m = re.search(r'content=["\']([^"\']+)["\']', tag, re.I)
            if m and m.group(1).startswith("http"):
                return html.unescape(m.group(1))
    return ""


def prepare(item):
    """Переклад + найкраща картинка. Кидає виняток, якщо переклад не вдався."""
    item["ua_title"], item["ua_summary"] = translate_item(item)
    if not item["ua_title"]:
        raise ValueError("порожній переклад")
    item["image"] = og_image(item["link"]) or item["image"]


def build_text(item):
    esc = lambda s: html.escape(s, quote=True)
    parts = [f"<b>{esc(item['ua_title'])}</b>"]
    if item["ua_summary"]:
        parts.append(esc(item["ua_summary"]))
    if SHOW_SOURCE:
        parts.append(f'<a href="{esc(item["link"])}">Джерело</a>')
    return "\n\n".join(parts)


def send_item(item):
    prepare(item)
    text = build_text(item)
    if item["image"]:
        try:
            tg("sendPhoto", {"chat_id": CHAT_ID, "photo": item["image"],
                             "caption": text, "parse_mode": "HTML"})
            return
        except TelegramError as err:
            if err.code in (401, 403, 404):
                raise
            # картинка не завантажилась — шлемо звичайним повідомленням
    tg("sendMessage", {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                       "disable_web_page_preview": "true"})


# --------------------------------------------------------------------- main

def check_feeds():
    ok = 0
    for url, _ in load_feeds():
        try:
            title, items = parse_feed(fetch(url))
            sample = items[0]["title"] if items else "—"
            print(f"[OK]   {url}\n       «{title}», елементів: {len(items)}, "
                  f"приклад: {sample[:70]}")
            ok += 1
        except Exception as err:  # noqa: BLE001
            print(f"[FAIL] {url}\n       {type(err).__name__}: {err}")
    print(f"\nПрацює стрічок: {ok}")
    return 0 if ok else 1


def main():
    if "--check" in sys.argv:
        return check_feeds()
    if not TOKEN or not CHAT_ID:
        print("Потрібні змінні TELEGRAM_BOT_TOKEN і TELEGRAM_CHAT_ID")
        return 1

    state = load_state()
    first_run = state is None
    ids = list((state or {}).get("ids", []))
    titles = list((state or {}).get("titles", []))
    seen_ids, seen_titles = set(ids), set(titles)

    candidates = []
    for url, keywords in load_feeds():
        try:
            feed_title, items = parse_feed(fetch(url))
        except Exception as err:  # noqa: BLE001
            print(f"[!] {url}: {type(err).__name__}: {err}")
            continue
        source = re.sub(r"^www\.", "", urllib.parse.urlparse(url).netloc)
        for it in items:
            if it["id"] in seen_ids:
                continue
            it["source"] = source
            it["keywords"] = keywords
            candidates.append(it)

    candidates.sort(key=lambda i: i["ts"])  # від старіших до новіших
    min_ts = time.time() - MAX_AGE_HOURS * 3600
    posted = 0
    fatal = False

    def mark(it):
        seen_ids.add(it["id"])
        ids.append(it["id"])
        nt = norm_title(it["title"])
        if nt not in seen_titles:
            seen_titles.add(nt)
            titles.append(nt)

    # при першому запуску лише запам'ятовуємо наявні новини
    only_remember = first_run and not POST_ON_FIRST_RUN
    if first_run and POST_ON_FIRST_RUN:
        candidates = candidates[-MAX_POSTS:]

    for it in candidates:
        if it["id"] in seen_ids:
            continue
        text_all = f"{it['title']} {clean_text(it['summary'], 600)}".lower()
        skip = (
            only_remember
            or (it["ts"] and it["ts"] < min_ts)
            or norm_title(it["title"]) in seen_titles
            or (it["keywords"] and not any(k in text_all for k in it["keywords"]))
            or (ONLY_UKRAINIAN and looks_russian(it["title"] + " " + it["summary"]))
        )
        if skip:
            mark(it)
            continue
        if posted >= MAX_POSTS:
            continue  # залишиться непрочитаним — підхопимо в наступному запуску
        try:
            send_item(it)
        except TelegramError as err:
            print(f"[!] Telegram: {err}")
            if err.code in (0, 401, 403, 404, 429):
                fatal = True  # проблема з токеном/каналом/мережею — далі немає сенсу
                break
            mark(it)  # проблемний пост пропускаємо, щоб не застрягти
            continue
        except Exception as err:  # noqa: BLE001  (переклад/мережа) — спробуємо наступного разу
            print(f"[!] Не вдалося підготувати «{it['title'][:50]}»: {type(err).__name__}: {err}")
            continue
        mark(it)
        posted += 1
        time.sleep(PAUSE_SECONDS)

    save_state(ids, titles)
    mode = "перший запуск (лише запам'ятав наявні)" if only_remember else f"опубліковано: {posted}"
    print(f"Готово, {mode}")
    return 1 if fatal else 0


if __name__ == "__main__":
    sys.exit(main())
