"""MailMomy Temp Mail Bot - PC version (single file, no pip install needed).

Provider: ONLY mailmomy.com public API (no key, no token, free).
Docs: https://mailmomy.com/api-docs

Run:  python bot.py     (BOT_TOKEN from .env file beside this file)
"""
import html
import json
import os
import random
import re
import sqlite3
import ssl
import string
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = "https://mailmomy.com"
HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "bot.db")
CHECK_EVERY = 12          # seconds between inbox checks
ACTIVE_MINUTES = 60       # auto-check inboxes used in last N minutes
DHAKA = timezone(timedelta(hours=6))


def load_env():
    env = {}
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    env.update({k: v for k, v in os.environ.items() if k in ("BOT_TOKEN", "ADMIN_ID", "CHANNEL", "BOT_USERNAME")})
    return env


ENV = load_env()
BOT_TOKEN = ENV.get("BOT_TOKEN", "")
ADMIN_ID = ENV.get("ADMIN_ID", "")
CHANNEL = ENV.get("CHANNEL", "")  # optional: @YourChannel - join check
BOT_USERNAME = ENV.get("BOT_USERNAME", "")

# ---------------- HTTP helpers ----------------

# Kichu PC te antivirus/proxy SSL certificate bodle dey, tai verify fail hole
# unverified diye abar try kori, na hole bot cholbei na.
_SSL_UNVERIFIED = ssl._create_unverified_context()


def urlopen_fallback(req, timeout=20):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except Exception as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e) or "SSL" in str(e):
            return urllib.request.urlopen(req, timeout=timeout, context=_SSL_UNVERIFIED)
        raise


def http_json(url, data=None, timeout=20):
    headers = {"User-Agent": "MailMomyBot/1.0", "Accept": "application/json"}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urlopen_fallback(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def button_style(text):
    """Telegram button colour: success=green, primary=blue, danger=red.
    Prottek button ei colour thakbe."""
    t = text.lower()
    # red: delete / off / ban / cancel
    if (text.startswith("OFF") or text.endswith(": OFF") or any(k in text for k in ("🗑", "🚫", "❌", "🔒"))
            or "delete" in t or ("ban" in t and "unban" not in t)):
        return "danger"
    # green: on / confirm / new / bonus / gift / lucky / spin / daily
    if (text.startswith("ON") or text.endswith(": ON") or "✅" in text or any(k in text for k in (
            "📧 New Mail", "🎁", "🎲", "🍀", "🎰", "🪙", "💎", "🏆", "🔥", "🎂"))):
        return "success"
    # baki shob blue
    return "primary"


def colour_buttons(markup):
    if not isinstance(markup, dict):
        return markup
    for key in ("inline_keyboard", "keyboard"):
        rows = markup.get(key)
        if not rows:
            continue
        new_rows = []
        for row in rows:
            new_row = []
            for btn in row:
                if isinstance(btn, dict) and "style" not in btn:
                    style = button_style(btn.get("text", ""))
                    if style:
                        btn = dict(btn, style=style)
                new_row.append(btn)
            new_rows.append(new_row)
        markup = dict(markup, **{key: new_rows})
    return markup


def tg(method, **params):
    if "reply_markup" in params:
        params["reply_markup"] = colour_buttons(params["reply_markup"])
    timeout = 45 if method == "getUpdates" else 20
    return http_json(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", params,
                     timeout=timeout)


def send(chat_id, text, keyboard=None, inline=None):
    # Jekhane user er input er opekkha, sekhane ❌ Cancel button auto ashbe
    if inline is None and keyboard and globals().get("PENDING", {}).get(chat_id):
        inline = [[{"text": "❌ Cancel", "callback_data": "cancel"}]]
        keyboard = None
    params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": True}
    if keyboard:
        if keyboard is KEYBOARD:
            keyboard = keyboard_for(chat_id)
        params["reply_markup"] = {"keyboard": keyboard, "resize_keyboard": True}
    if inline:
        params["reply_markup"] = {"inline_keyboard": inline}
    try:
        return tg("sendMessage", **params)
    except Exception as e:
        print("send error:", e)

def send_document(chat_id, filename, content_bytes, caption=""):
    boundary = "----MailMomyBoundary7MA4YWxk"
    parts = []
    for name, value in [("chat_id", str(chat_id)), ("caption", caption)]:
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                 f'name="document"; filename="{filename}"\r\n'
                 "Content-Type: text/plain\r\n\r\n".encode() + content_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urlopen_fallback(req, timeout=30) as r:
        return json.loads(r.read().decode())


# ---------------- MailMomy API ----------------

_domains = {"list": ["mailmomy.com"], "at": 0}


def active_domains():
    if time.time() - _domains["at"] > 3600:
        try:
            data = http_json(f"{BASE}/api/domains/active")
            if isinstance(data, dict):  # kokhono {"domains": [...]} ashle
                data = data.get("domains") or data.get("data") or []
            clean = []
            for d in data if isinstance(data, list) else []:
                d = str(d or "").strip().lower().lstrip("@")
                if (re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", d)
                        and "ip6" not in d and len(d) <= 50
                        and d not in clean):
                    clean.append(d)
            if clean:
                _domains["list"] = clean
                _domains["at"] = time.time()
        except Exception as e:
            print("domains error:", e)
    return _domains["list"]


FIRST_NAMES = ["ariful", "rakib", "tanvir", "shakib", "mehedi", "fahim", "nahid",
               "sumon", "rasel", "imran", "arif", "hasan", "kamrul", "shanto",
               "ripon", "sabbir", "tuhin", "emon", "jewel", "parvez", "nadim",
               "sajib", "rubel", "mamun", "sohel", "arifin", "tanisha", "priya",
               "nusrat", "farhana", "sharmin", "tasnim", "mim", "riya", "sumaiya"]


def make_username(style="mix"):
    if style == "english":
        return random.choice(FIRST_NAMES) + random.choice(FIRST_NAMES)[:4]
    if style == "number":
        return str(random.randint(10000000, 999999999))
    user = "".join(random.choices(string.ascii_lowercase, k=random.randint(6, 9)))
    return user + str(random.randint(10, 9999))


def new_address(domain=None, style="mix"):
    user = make_username(style)
    if not domain or domain == "auto":
        domain = random.choice(active_domains())
    return f"{user}@{domain}"


def delete_inbox(email):
    q = urllib.parse.urlencode({"to": email})
    req = urllib.request.Request(f"{BASE}/api/mail/delete?{q}", method="DELETE",
                                 headers={"User-Agent": "MailMomyBot/1.0"})
    with urlopen_fallback(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def fetch_messages(email, limit=20):
    q = urllib.parse.urlencode({"to": email, "page": 1, "limit": limit})
    data = http_json(f"{BASE}/api/mail/messages?{q}")
    return data.get("emails", []) if isinstance(data, dict) else []

# ---------------- Code / service extraction ----------------

SERVICES = [
    ("instagram", "Instagram"), ("facebook", "Facebook"), ("meta", "Meta"),
    ("google", "Google"), ("gmail", "Google"), ("telegram", "Telegram"),
    ("whatsapp", "WhatsApp"), ("tiktok", "TikTok"), ("twitter", "Twitter/X"),
    ("@x.com", "Twitter/X"), ("roblox", "Roblox"), ("garena", "Garena"), ("bkash", "bKash"), ("nagad", "Nagad"), ("microsoft", "Microsoft"), ("outlook", "Outlook"),
    ("hotmail", "Hotmail"), ("apple", "Apple"), ("amazon", "Amazon"),
    ("netflix", "Netflix"), ("discord", "Discord"), ("paypal", "PayPal"),
    ("binance", "Binance"), ("yahoo", "Yahoo"), ("linkedin", "LinkedIn"),
    ("snapchat", "Snapchat"), ("spotify", "Spotify"), ("github", "GitHub"),
]


def detect_service(sender, subject):
    """World er je service thekei mail ashuk, naam ber kore dibe."""
    sender = sender or ""
    hay = f"{sender} {subject}".lower()
    for key, name in SERVICES:
        if key in hay:
            return name
    # Display name: "Instagram <security@x.com>" / '"PayPal" <...>'
    m = re.match(r'\s*"?([^"<@]{2,40}?)"?\s*<', sender)
    if m:
        name = re.sub(r"\b(no[- ]?reply|noreply|support|team|notifications?)\b",
                      "", m.group(1), flags=re.I).strip(" -|")
        if len(name) >= 2:
            return name.title() if name.islower() or name.isupper() else name
    # Domain: security@mail.instagram.com -> Instagram
    m = re.search(r"@([\w.-]+)", sender)
    if m:
        parts = [p for p in m.group(1).split(".") if p not in
                 ("mail", "email", "smtp", "mx", "send", "notify", "notification",
                  "notifications", "no-reply", "noreply", "www", "com", "net",
                  "org", "io", "co", "app", "info", "me", "xyz", "online", "site")]
        if parts:
            name = max(parts, key=len)
            return name.replace("-", " ").title().replace(" ", "")
    return "Unknown"


def strip_html(text):
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def extract_code(subject, body_text):
    for text in (subject or "", body_text or ""):
        m = re.search(r"(?:code|otp|pin|verification|verify|confirm\w*)[^\d]{0,30}(\d{4,8})\b",
                      text, re.I)
        if m:
            return m.group(1)
        m = re.search(r"\b(\d{4,8})\b[^\n]{0,30}(?:code|otp|pin|verification)", text, re.I)
        if m:
            return m.group(1)
    for text in (subject or "", body_text or ""):
        m = re.search(r"\b(\d{6})\b", text)
        if m:
            return m.group(1)
    return None


def extract_link(body_html, body_text):
    m = re.search(r'href=["\'](https?://[^"\']+)["\']', body_html or "", re.I)
    if m and not re.search(r"unsubscribe|privacy|terms|logo|image|\.png|\.jpg", m.group(1), re.I):
        return html.unescape(m.group(1))
    m = re.search(r"https?://[^\s<>\"']+", body_text or "")
    return m.group(0) if m else None


# Premium format per service: icon + header line
SERVICE_THEMES = {
    "Instagram": ("📸", "💜📸 𝗜𝗻𝘀𝘁𝗮𝗴𝗿𝗮𝗺 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 📸💜"),
    "Facebook":  ("👍", "👍✨ 𝗙𝗮𝗰𝗲𝗯𝗼𝗼𝗸 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 ✨👍"),
    "Meta":      ("♾️", "♾️✨ 𝗠𝗲𝘁𝗮 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 ✨♾️"),
    "Google":    ("🔍", "🔍✨ 𝗚𝗼𝗼𝗴𝗹𝗲 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 ✨🔍"),
    "Telegram":  ("✈️", "✈️💙 𝗧𝗲𝗹𝗲𝗴𝗿𝗮𝗺 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💙✈️"),
    "WhatsApp":  ("💬", "💚💬 𝗪𝗵𝗮𝘁𝘀𝗔𝗽𝗽 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💬💚"),
    "TikTok":    ("🎵", "🎵🖤 𝗧𝗶𝗸𝗧𝗼𝗸 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 🖤🎵"),
    "Twitter/X": ("🐦", "🖤🐦 𝗧𝘄𝗶𝘁𝘁𝗲𝗿/𝗫 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 🐦🖤"),
    "Microsoft": ("🪟", "🪟💙 𝗠𝗶𝗰𝗿𝗼𝘀𝗼𝗳𝘁 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💙🪟"),
    "Outlook":   ("📘", "📘💙 𝗢𝘂𝘁𝗹𝗼𝗼𝗸 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💙📘"),
    "Hotmail":   ("📩", "📩🧡 𝗛𝗼𝘁𝗺𝗮𝗶𝗹 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 🧡📩"),
    "Apple":     ("🍎", "🍎🤍 𝗔𝗽𝗽𝗹𝗲 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 🤍🍎"),
    "Amazon":    ("📦", "📦🧡 𝗔𝗺𝗮𝘇𝗼𝗻 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 🧡📦"),
    "Netflix":   ("🎬", "🎬❤️ 𝗡𝗲𝘁𝗳𝗹𝗶𝘅 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 ❤️🎬"),
    "Discord":   ("🎮", "🎮💜 𝗗𝗶𝘀𝗰𝗼𝗿𝗱 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💜🎮"),
    "PayPal":    ("💳", "💳💙 𝗣𝗮𝘆𝗣𝗮𝗹 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💙💳"),
    "Binance":   ("🪙", "🪙💛 𝗕𝗶𝗻𝗮𝗻𝗰𝗲 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💛🪙"),
    "Yahoo":     ("💜", "💜📧 𝗬𝗮𝗵𝗼𝗼 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 📧💜"),
    "LinkedIn":  ("💼", "💼💙 𝗟𝗶𝗻𝗸𝗲𝗱𝗜𝗻 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💙💼"),
    "Snapchat":  ("👻", "👻💛 𝗦𝗻𝗮𝗽𝗰𝗵𝗮𝘁 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💛👻"),
    "Spotify":   ("🎧", "🎧💚 𝗦𝗽𝗼𝘁𝗶𝗳𝘆 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💚🎧"),
    "GitHub":    ("🐙", "🐙🖤 𝗚𝗶𝘁𝗛𝘂𝗯 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 🖤🐙"),
}
DEFAULT_THEME = ("✨", "✨📧 𝗡𝗲𝘄 𝗠𝗮𝗶𝗹 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 📧✨")


# --- Auto premium format for ANY service in the world ---
ICON_POOL = ["🌟", "💎", "🔥", "⚡", "🌈", "🎯", "🚀", "👑", "🏆", "💫",
             "🌍", "🔮", "🎪", "🧲", "🛡️", "🎁", "🌺", "🍀", "🦁", "🐯"]
COLOR_POOL = ["💜", "💙", "💚", "💛", "🧡", "❤️", "🖤", "🤍", "💖", "💙"]


def bold_unicode(text):
    """A-Z a-z 0-9 -> mathematical bold sans (premium look)."""
    out = []
    for ch in text:
        if "A" <= ch <= "Z":
            out.append(chr(0x1D5D4 + ord(ch) - 65))
        elif "a" <= ch <= "z":
            out.append(chr(0x1D5EE + ord(ch) - 97))
        elif "0" <= ch <= "9":
            out.append(chr(0x1D7EC + ord(ch) - 48))
        else:
            out.append(ch)
    return "".join(out)


def premium_theme(service):
    """Known service = fixed theme. New service = auto-add + auto premium theme."""
    if service in SERVICE_THEMES:
        icon, header = SERVICE_THEMES[service]
    else:
        h = sum(ord(c) for c in service.lower())
        icon = ICON_POOL[h % len(ICON_POOL)]
        color = COLOR_POOL[h % len(COLOR_POOL)]
        header = f"{color}{icon} {bold_unicode(service)} {bold_unicode('Premium')} {icon}{color}"
    # auto-add / count in DB (notun service hole nije nije add hobe)
    try:
        with db_lock:
            db.execute(
                "INSERT INTO services(name,icon,first_seen,count) VALUES(?,?,?,1) "
                "ON CONFLICT(name) DO UPDATE SET count=count+1",
                (service, icon, time.time()))
            db.commit()
    except Exception:
        pass
    return icon, header


def mail_card(email, mail, style='premium', tag=''):
    sender = mail.get("from", "")
    subject = mail.get("subject", "") or "(no subject)"
    body_html = mail.get("message", "") or ""
    body_text = mail.get("bodyText") or strip_html(body_html)
    service = detect_service(sender, subject)
    icon, header = premium_theme(service)
    code = extract_code(subject, body_text)
    link = extract_link(body_html, body_text)
    now = datetime.now(DHAKA).strftime("%d %b, %I:%M %p")
    if style == "minimal":
        lines = [f"{icon} {service}"]
        if code:
            lines.append(f"🔑 Code: <code>{code}</code>")
        lines += [f"📧 <code>{html.escape(email)}</code>",
                  f"📝 {html.escape(subject[:120])}"]
        return "\n".join(lines)
    lines = ([tag * 7] if tag else []) + [
        header,
        "━━━━━━━━━━━━━━",
        # Mail address highlighted on TOP - bulk e kon mail e code ashlo bujha jabe
        f"👉📧 𝗠𝗮𝗶𝗹: <code>{html.escape(email)}</code> 👈",
        "━━━━━━━━━━━━━━",
        f"{icon} 𝗦𝗲𝗿𝘃𝗶𝗰𝗲: <b>{html.escape(service)}</b>",
    ]
    if code:
        lines.append(f"🔑 𝗖𝗼𝗱𝗲: <code>{code}</code>  ⬅️ tap = copy")
    lines += [
        f"📨 𝗙𝗿𝗼𝗺: {html.escape(sender)}",
        f"📝 𝗦𝘂𝗯𝗷𝗲𝗰𝘁: {html.escape(subject[:120])}",
    ]
    if link:
        lines.append(f"🔗 𝗟𝗶𝗻𝗸: {html.escape(link[:200])}")
    lines += [f"🕐 𝗧𝗶𝗺𝗲: {now} (Dhaka)", "━━━━━━━━━━━━━━"]
    return "\n".join(lines)


# ---------------- Database ----------------

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db_lock = threading.Lock()
with db_lock:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS inboxes(
        email TEXT PRIMARY KEY, chat_id INTEGER, created REAL, last_used REAL);
    CREATE TABLE IF NOT EXISTS seen(mail_id TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS active(chat_id INTEGER PRIMARY KEY, email TEXT);
    CREATE TABLE IF NOT EXISTS settings(chat_id INTEGER PRIMARY KEY, domain TEXT);
    CREATE TABLE IF NOT EXISTS services(
        name TEXT PRIMARY KEY, icon TEXT, first_seen REAL, count INTEGER);
    CREATE TABLE IF NOT EXISTS users(
        chat_id INTEGER PRIMARY KEY, name TEXT, joined REAL, banned INTEGER DEFAULT 0,
        referred_by INTEGER, last_bonus TEXT);
    CREATE TABLE IF NOT EXISTS favorites(chat_id INTEGER, email TEXT,
        PRIMARY KEY(chat_id, email));
    CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS mail_cache(
        mail_id TEXT PRIMARY KEY, email TEXT, subject TEXT, body TEXT, at REAL);
    CREATE TABLE IF NOT EXISTS notes(email TEXT PRIMARY KEY, note TEXT);
    CREATE TABLE IF NOT EXISTS team(owner INTEGER, member INTEGER,
        PRIMARY KEY(owner, member));
    CREATE TABLE IF NOT EXISTS silent_queue(
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, text TEXT, at REAL);
    CREATE TABLE IF NOT EXISTS promo(code TEXT PRIMARY KEY, bonus INTEGER,
        used_by TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS codes(
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, email TEXT,
        code TEXT, service TEXT, at REAL);
    """)
    for col, ddl in [("style", "TEXT"), ("check_secs", "INTEGER"), ("card_style", "TEXT"),
                     ("pin", "TEXT"), ("lang", "TEXT"), ("auto_delete", "INTEGER"),
                     ("forward_id", "TEXT"), ("filter_service", "TEXT"),
                     ("last_lucky", "TEXT"), ("sched_time", "TEXT"),
                     ("sched_count", "INTEGER"), ("tag_color", "TEXT"),
                     ("auto_extend", "INTEGER"), ("daily_target", "INTEGER"),
                     ("target_done", "TEXT"), ("pinned_email", "TEXT"),
                     ("silent", "INTEGER"), ("theme", "TEXT"),
                     ("sched_days", "TEXT"), ("last_spin", "TEXT"),
                     ("fav_domains", "TEXT"), ("blocked_domains", "TEXT"),
                     ("mail_length", "TEXT"), ("num_start", "INTEGER"),
                     ("birthday", "TEXT"), ("streak", "INTEGER"),
                     ("last_day", "TEXT"), ("points", "INTEGER"),
                     ("real_email", "TEXT"), ("dice_day", "TEXT"),
                     ("dice_count", "INTEGER")]:
        try:
            db.execute(f"ALTER TABLE settings ADD COLUMN {col} {ddl}")
        except Exception:
            pass
    db.commit()


def save_inbox(chat_id, email):
    now = time.time()
    with db_lock:
        db.execute("INSERT OR REPLACE INTO inboxes VALUES(?,?,?,?)",
                   (email, chat_id, now, now))
        db.execute("INSERT OR REPLACE INTO active VALUES(?,?)", (chat_id, email))
        db.commit()


def touch(email):
    with db_lock:
        db.execute("UPDATE inboxes SET last_used=? WHERE email=?", (time.time(), email))
        db.commit()


def get_active(chat_id):
    with db_lock:
        row = db.execute("SELECT email FROM active WHERE chat_id=?", (chat_id,)).fetchone()
    return row[0] if row else None


def my_mails(chat_id, limit=10):
    with db_lock:
        rows = db.execute(
            "SELECT email FROM inboxes WHERE chat_id=? ORDER BY last_used DESC LIMIT ?",
            (chat_id, limit)).fetchall()
    return [r[0] for r in rows]

def save_code(chat_id, email, code, service):
    if not code:
        return
    with db_lock:
        db.execute("INSERT INTO codes(chat_id,email,code,service,at) VALUES(?,?,?,?,?)",
                   (chat_id, email, code, service, time.time()))
        db.commit()


def code_history(chat_id, email, limit=10):
    with db_lock:
        rows = db.execute(
            "SELECT code, service, at FROM codes WHERE chat_id=? AND email=? "
            "ORDER BY at DESC LIMIT ?", (chat_id, email, limit)).fetchall()
    return rows


def expiry_text(email):
    """Countdown of auto-check active window for this inbox."""
    with db_lock:
        row = db.execute("SELECT last_used FROM inboxes WHERE email=?", (email,)).fetchone()
    if not row:
        return ""
    left = int(row[0] + ACTIVE_MINUTES * 60 - time.time())
    if left <= 0:
        return "⏰ Active time shesh — 🔄 Refresh chaple abar 60 min active hobe"
    return f"⏰ Active ache aro {left // 60} min {left % 60} sec"


def get_domain(chat_id):
    with db_lock:
        row = db.execute("SELECT domain FROM settings WHERE chat_id=?", (chat_id,)).fetchone()
    return row[0] if row and row[0] else "auto"


def set_domain(chat_id, domain):
    # settings table e onek column ache (ALTER diye add kora), tai
    # column naam diye upsert korte hobe — VALUES(?,?) dile
    # "table settings has N columns but 2 values were supplied" error
    # hoye domain select chupchap fail korto (v6.3 fix).
    with db_lock:
        db.execute(
            "INSERT INTO settings(chat_id, domain) VALUES(?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET domain=excluded.domain",
            (chat_id, domain))
        db.commit()


def premium_card(title_icon, title, body_lines):
    return (f"{title_icon} {bold_unicode(title)} {title_icon}\n"
            "━━━━━━━━━━━━━━\n" + "\n".join(body_lines) + "\n━━━━━━━━━━━━━━")


def ensure_user(chat_id, name="", referred_by=None):
    with db_lock:
        row = db.execute("SELECT chat_id FROM users WHERE chat_id=?", (chat_id,)).fetchone()
        if not row:
            db.execute("INSERT INTO users(chat_id,name,joined,referred_by) VALUES(?,?,?,?)",
                       (chat_id, name, time.time(), referred_by))
            db.commit()
            return True
        if name:
            db.execute("UPDATE users SET name=? WHERE chat_id=?", (name, chat_id))
            db.commit()
    return False


def is_banned(chat_id):
    with db_lock:
        row = db.execute("SELECT banned FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    return bool(row and row[0])


def is_admin(chat_id):
    return ADMIN_ID and str(chat_id) == str(ADMIN_ID)


def maintenance_on():
    with db_lock:
        row = db.execute("SELECT value FROM state WHERE key='maintenance'").fetchone()
    return bool(row and row[0] == "1")


def set_state(key, value):
    with db_lock:
        db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, value))
        db.commit()


def get_setting(chat_id, col, default):
    with db_lock:
        row = db.execute(f"SELECT {col} FROM settings WHERE chat_id=?", (chat_id,)).fetchone()
    return row[0] if row and row[0] else default


def set_setting(chat_id, col, value):
    with db_lock:
        db.execute("INSERT OR IGNORE INTO settings(chat_id) VALUES(?)", (chat_id,))
        db.execute(f"UPDATE settings SET {col}=? WHERE chat_id=?", (value, chat_id))
        db.commit()


PENDING = {}  # chat_id -> action waiting for text input
_rate_hits = {}
_last_error_alert = [0]
UNLOCKED = set()  # PIN unlocked chat_ids (bot restart hole abar PIN lagbe)

# Prottek button er on/off switch (Admin Panel theke)
FEATURES = [
    ("new_mail", "📧 New Mail"), ("bulk", "📦 Bulk"),
    ("custom", "✏️ Custom Mail"), ("domain", "🌐 Domain"),
    ("inbox", "📥 Inbox/Refresh"), ("my_mails", "🗂 My Mails"),
    ("favorites", "⭐ Favorites"), ("last_code", "📌 Last Code"),
    ("stats", "📊 My Stats"), ("name_style", "🎲 Name Style"),
    ("check_time", "⏱ Check Time"), ("referral", "🔗 Referral"),
    ("daily_bonus", "🎁 Daily Bonus"), ("top_users", "🏆 Top Users"),
    ("delete_inbox", "🗑 Delete Inbox"), ("code_alert", "🔔 Code Alert"),
    ("services", "✨ Services List"), ("full_mail", "📎 Full Mail"),
    ("export_mails", "📤 Export Mails"), ("extend_time", "⏰ Extend Time"),
    ("card_style", "🎨 Card Style"), ("search_code", "🔍 Search Code"),
    ("mail_note", "🏷️ Mail Note"), ("copy_all", "📋 Copy All Bulk"),
    ("anti_spam", "🛡️ Anti-Spam Limit"), ("backup", "💾 Admin Backup"),
    ("daily_report", "📅 Daily Report"), ("pin_lock", "🔐 PIN Lock"),
    ("language", "🌍 Language"), ("auto_delete", "🧹 Auto Delete"),
    ("forward_code", "📨 Forward Code"), ("mail_reminder", "⏳ Mail Reminder"),
    ("service_filter", "🎯 Service Filter"), ("admin_chart", "📈 Admin Chart"),
    ("user_list", "👥 User List"), ("support", "💬 Support"),
    ("lucky_mail", "🎲 Lucky Mail"), ("same_mail", "🔁 Same Mail Again"),
    ("bulk_export", "📦 Bulk Export"), ("vip_level", "🏅 VIP Level"),
    ("gift_mail", "🎁 Gift Mail"), ("weekly_report", "📅 Weekly Report"),
    ("domain_alert", "🔔 Domain Alert"), ("domain_test", "🧪 Domain Test"),
    ("template_reply", "📋 Template Reply"), ("scheduled_bulk", "⏰ Scheduled Bulk"),
    ("tag_color", "🌈 Tag Color"), ("live_counter", "📊 Live Counter"),
    ("auto_extend", "🔄 Auto Extend"), ("admin_notice", "👑 Admin Notice"),
    ("daily_target", "🎯 Daily Target"), ("spin_bonus", "🎰 Spin Bonus"),
    ("weekly_champion", "🏆 Weekly Champion"), ("pin_mail", "📌 Pin Mail"),
    ("silent_hours", "🔕 Silent Hours"), ("forward_all", "📨 Forward All"),
    ("code_receipt", "🧾 Code Receipt"), ("team_mode", "👥 Team Mode"),
    ("theme_pack", "🎨 Theme Pack"), ("fast_check", "⏱️ Fast Check 5s"),
    ("weekly_schedule", "📦 Weekly Schedule"),
    ("username_ideas", "🔤 Username Ideas"),
    ("fav_domain", "🏷️ Fav Domain"),
    ("block_domain", "🚫 Block Domain"),
    ("mail_length", "📏 Mail Length"),
    ("number_mail", "🔢 Number Mail"),
    ("recycle_mail", "♻️ Recycle Mail"),
    ("triple_alert", "🔔 Triple Alert"),
    ("copy_both", "📋 Copy Mail:Code"),
    ("code_expiry", "⏳ Code Expiry"),
    ("multi_filter", "🎯 Multi Filter"),
    ("code_email", "📨 Code Email"),
    ("service_history", "🗂️ Service History"),
    ("birthday_bonus", "🎂 Birthday Bonus"),
    ("streak", "🔥 Streak"),
    ("achievement", "🏅 Achievement"),
    ("profile_card", "📸 Profile Card"),
    ("promo_code", "🎁 Promo Code"),
    ("points", "💎 Points"),
    ("sched_broadcast", "📢 Sched Broadcast"),
    ("word_filter", "🚫 Word Filter"),
    ("hourly_chart", "📊 Hourly Chart"),
    ("new_user_alert", "👥 New User Alert"),
    ("bot_lock", "🔒 Bot Lock"),
    ("clean_db", "🧹 Clean Database"),
    ("dice_game", "🎲 Dice Game"),
    ("coin_flip", "🪙 Coin Flip"),
    ("countdown", "📅 Countdown Event"),
    ("festival_theme", "🌙 Festival Theme"),
    ("daily_quote", "💌 Daily Quote"),
    ("monthly_champion", "🏆 Monthly Champion"),
    ("auto_backup", "💾 Auto Backup"), ("error_alert", "🚨 Error Alert"),
    ("rate_limit", "🛡️ Rate Limit"), ("welcome_bonus", "👋 Welcome Bonus"),
    ("admin_summary", "📊 Admin Summary"), ("restart_notice", "🔄 Restart Notice"),
]
BUTTON_FEATURE = {
    "📧 New Mail": "new_mail", "📦 Bulk": "bulk", "✏️ Custom Mail": "custom",
    "🌐 Domain": "domain", "📥 Inbox": "inbox", "🔄 Refresh": "inbox",
    "🗂 My Mails": "my_mails", "⭐ Favorites": "favorites",
    "📌 Last Code": "last_code", "📊 My Stats": "stats",
    "🎲 Name Style": "name_style", "⏱ Check Time": "check_time",
    "🔗 Referral": "referral", "🎁 Daily Bonus": "daily_bonus",
    "🏆 Top Users": "top_users", "🗑 Delete Inbox": "delete_inbox",
    "📎 Full Mail": "full_mail", "📤 Export Mails": "export_mails",
    "⏰ Extend Time": "extend_time", "🎨 Card Style": "card_style",
    "🔍 Search Code": "search_code", "🏷️ Mail Note": "mail_note",
    "🔐 PIN Lock": "pin_lock", "🌍 Language": "language",
    "🧹 Auto Delete": "auto_delete", "📨 Forward Code": "forward_code",
    "🎯 Service Filter": "service_filter", "💬 Support": "support",
    "🎲 Lucky Mail": "lucky_mail", "🔁 Same Mail": "same_mail",
    "🎁 Gift Mail": "gift_mail", "🧪 Domain Test": "domain_test",
    "⏰ Schedule Bulk": "scheduled_bulk", "🌈 Tag Color": "tag_color",
    "🔄 Auto Extend": "auto_extend", "🎯 Daily Target": "daily_target",
    "🎰 Spin Bonus": "spin_bonus", "📌 Pin Mail": "pin_mail",
    "🔕 Silent Hours": "silent_hours", "👥 Team Mode": "team_mode",
    "🧾 Code Receipt": "code_receipt", "🎨 Theme Pack": "theme_pack",
    "📦 Weekly Schedule": "weekly_schedule",
    "🔤 Username Ideas": "username_ideas",
    "🏷️ Fav Domain": "fav_domain",
    "🚫 Block Domain": "block_domain",
    "📏 Mail Length": "mail_length",
    "🔢 Number Mail": "number_mail",
    "♻️ Recycle Mail": "recycle_mail",
    "🗂️ Service History": "service_history",
    "🎂 Birthday": "birthday_bonus",
    "🔥 Streak": "streak",
    "🏅 Achievement": "achievement",
    "📸 Profile Card": "profile_card",
    "🎁 Promo Code": "promo_code",
    "💎 Points": "points",
    "🎲 Dice Game": "dice_game",
    "🪙 Coin Flip": "coin_flip",
    "💌 Daily Quote": "daily_quote",
    "📨 Code Email": "code_email",
}


DEFAULT_ON = {"new_mail", "bulk", "domain", "inbox", "my_mails"}


def feature_on(key):
    with db_lock:
        row = db.execute("SELECT value FROM state WHERE key=?",
                         (f"feature:{key}",)).fetchone()
    if row:
        return row[0] == "1"
    return key in DEFAULT_ON  # default: shudhu New Mail/Bulk/Domain/Inbox/My Mails ON


def feature_label(key):
    return dict(FEATURES).get(key, key)


# ---------------- Inbox checking ----------------

def check_inbox(chat_id, email, announce_empty=False):
    """Fetch messages; send card for each unseen one. Returns count sent."""
    try:
        mails = fetch_messages(email)
    except Exception as e:
        print("fetch error", email, e)
        return 0
    sent = 0
    for mail in reversed(mails):  # oldest first
        mid = str(mail.get("id") or f"{email}|{mail.get('subject')}|{mail.get('receivedAt')}")
        with db_lock:
            cur = db.execute("INSERT OR IGNORE INTO seen VALUES(?)", (mid,))
            db.commit()
            is_new = cur.rowcount > 0
        if is_new:
            body_text = mail.get("bodyText") or strip_html(mail.get("message", ""))
            with db_lock:
                db.execute("INSERT OR REPLACE INTO mail_cache VALUES(?,?,?,?,?)",
                           (mid, email, mail.get("subject", ""), body_text[:4000], time.time()))
                db.commit()
            code = extract_code(mail.get("subject", ""), body_text)
            save_code(chat_id, email, code,
                      detect_service(mail.get("from", ""), mail.get("subject", "")))
            # silent hours: raate queue, shokale summary
            hour = datetime.now(DHAKA).hour
            if (get_setting(chat_id, "silent", 0) and feature_on("silent_hours")
                    and (hour >= 23 or hour < 7)):
                with db_lock:
                    db.execute("INSERT INTO silent_queue(chat_id,text,at) VALUES(?,?,?)",
                               (chat_id, mail_card(email, mail), time.time()))
                    db.commit()
                sent += 1
                continue
            filt = get_setting(chat_id, "filter_service", "")
            service_name = detect_service(mail.get("from", ""), mail.get("subject", ""))
            if filt and feature_on("service_filter") and not any(
                    f.strip().lower() in service_name.lower()
                    for f in filt.split(",") if f.strip()):
                sent += 1
                continue
            if code and feature_on("code_alert"):
                send(chat_id, premium_card("🔔🔑", "Code Ashche!",
                     [f"👉📧 <code>{html.escape(email)}</code> 👈",
                      f"🔑 𝗖𝗼𝗱𝗲: <code>{code}</code>"]))
            # Format er niche inline copy button: real code + mail
            inline = []
            if code:
                inline.append([{"text": f"🔑 Copy Code: {code}",
                                "copy_text": {"text": code}}])
            inline.append([{"text": f"📧 Copy Mail: {email}",
                            "copy_text": {"text": email}}])
            try:
                res = tg("sendMessage", chat_id=chat_id, text=mail_card(email, mail, get_setting(chat_id, 'card_style', 'premium'), get_setting(chat_id, 'tag_color', '') if feature_on('tag_color') else ''),
                         parse_mode="HTML", disable_web_page_preview=True,
                         reply_markup={"inline_keyboard": inline})
                if not res.get("ok"):
                    raise RuntimeError(res)
            except Exception:
                send(chat_id, mail_card(email, mail, get_setting(chat_id, 'card_style', 'premium'), get_setting(chat_id, 'tag_color', '') if feature_on('tag_color') else ''))
            if code and feature_on("daily_target"):
                target = get_setting(chat_id, "daily_target", 0)
                today = datetime.now(DHAKA).strftime("%Y-%m-%d")
                if target and get_setting(chat_id, "target_done", "") != today:
                    with db_lock:
                        start = datetime.now(DHAKA).replace(hour=0, minute=0, second=0).timestamp()
                        today_codes = db.execute(
                            "SELECT COUNT(*) FROM codes WHERE chat_id=? AND at>?",
                            (chat_id, start)).fetchone()[0]
                    if today_codes >= target:
                        set_setting(chat_id, "target_done", today)
                        send(chat_id, premium_card("🎯🎉", "Target Complete Premium",
                             [f"🎉 Ajker target puron! 🔑 {today_codes}/{target} code",
                              "👑 Tumi ajker champion!"]))
            fwd = get_setting(chat_id, "forward_id", "")
            if fwd and feature_on("forward_code"):
                try:
                    send(int(fwd), premium_card("📨👑", "Forwarded Code Premium",
                         [f"👉📧 <code>{html.escape(email)}</code> 👈",
                          f"✨ Service: {html.escape(service_name)}",
                          f"🔑 Code: <code>{code or '-'}</code>"]))
                except Exception:
                    pass
            if feature_on("team_mode"):
                with db_lock:
                    members = db.execute("SELECT member FROM team WHERE owner=?",
                                         (chat_id,)).fetchall()
                for (member,) in members:
                    send(member, premium_card("👥👑", "Team Code Premium",
                         [f"👉📧 <code>{html.escape(email)}</code> 👈",
                          f"✨ Service: {html.escape(service_name)}",
                          f"🔑 Code: <code>{code or '-'}</code>"]))
            if feature_on("forward_all") and fwd and not code:
                try:
                    send(int(fwd), premium_card("📨👑", "Forwarded Mail Premium",
                         [f"👉📧 <code>{html.escape(email)}</code> 👈",
                          f"✨ Service: {html.escape(service_name)}",
                          f"📝 {html.escape(mail.get('subject','')[:100])}"]))
                except Exception:
                    pass
            if get_setting(chat_id, "auto_delete", 0) and feature_on("auto_delete"):
                try:
                    delete_inbox(email)
                except Exception:
                    pass
            sent += 1
    if announce_empty and sent == 0:
        send(chat_id, premium_card("📥💎", "Inbox Premium",
             [f"👉📧 <code>{html.escape(email)}</code> 👈",
              "Notun mail nai ekhono 📥",
              "Code pathiye 10-20 second opekkha koro, auto ashbe 🔑"]))
    return sent


_last_check = {}


def auto_checker():
    while True:
        try:
            cutoff = time.time() - ACTIVE_MINUTES * 60
            with db_lock:
                rows = db.execute(
                    "SELECT email, chat_id FROM inboxes WHERE last_used>?",
                    (cutoff,)).fetchall()
            now = time.time()
            for email, chat_id in rows:
                secs = get_setting(chat_id, "check_secs", CHECK_EVERY)
                if now - _last_check.get(email, 0) >= secs:
                    _last_check[email] = now
                    check_inbox(chat_id, email)
        except Exception as e:
            print("checker error:", e)
        time.sleep(5)

# ---------------- Bot UI ----------------

KEYBOARD = [
    [{"text": "📧 New Mail"}, {"text": "📦 Bulk"}],
    [{"text": "✏️ Custom Mail"}, {"text": "🌐 Domain"}],
    [{"text": "📥 Inbox"}, {"text": "🔄 Refresh"}],
    [{"text": "🗂 My Mails"}, {"text": "⭐ Favorites"}],
    [{"text": "📌 Last Code"}, {"text": "📊 My Stats"}],
    [{"text": "🎲 Name Style"}, {"text": "⏱ Check Time"}],
    [{"text": "🔗 Referral"}, {"text": "🎁 Daily Bonus"}],
    [{"text": "🏆 Top Users"}, {"text": "🗑 Delete Inbox"}],
    [{"text": "📎 Full Mail"}, {"text": "📤 Export Mails"}],
    [{"text": "⏰ Extend Time"}, {"text": "🎨 Card Style"}],
    [{"text": "🔍 Search Code"}, {"text": "🏷️ Mail Note"}],
    [{"text": "🔐 PIN Lock"}, {"text": "🌍 Language"}],
    [{"text": "🧹 Auto Delete"}, {"text": "📨 Forward Code"}],
    [{"text": "🎯 Service Filter"}, {"text": "💬 Support"}],
    [{"text": "🎲 Lucky Mail"}, {"text": "🔁 Same Mail"}],
    [{"text": "🎁 Gift Mail"}, {"text": "🧪 Domain Test"}],
    [{"text": "⏰ Schedule Bulk"}, {"text": "🌈 Tag Color"}],
    [{"text": "🔄 Auto Extend"}, {"text": "🎯 Daily Target"}],
    [{"text": "🎰 Spin Bonus"}, {"text": "📌 Pin Mail"}],
    [{"text": "🔕 Silent Hours"}, {"text": "👥 Team Mode"}],
    [{"text": "🧾 Code Receipt"}, {"text": "🎨 Theme Pack"}],
    [{"text": "📦 Weekly Schedule"}, {"text": "👑 Admin Panel"}],
    [{"text": "🔤 Username Ideas"}, {"text": "🏷️ Fav Domain"}],
    [{"text": "🚫 Block Domain"}, {"text": "📏 Mail Length"}],
    [{"text": "🔢 Number Mail"}, {"text": "♻️ Recycle Mail"}],
    [{"text": "🗂️ Service History"}, {"text": "📨 Code Email"}],
    [{"text": "🎂 Birthday"}, {"text": "🔥 Streak"}],
    [{"text": "🏅 Achievement"}, {"text": "📸 Profile Card"}],
    [{"text": "🎁 Promo Code"}, {"text": "💎 Points"}],
    [{"text": "🎲 Dice Game"}, {"text": "🪙 Coin Flip"}],
    [{"text": "💌 Daily Quote"}],
]

WELCOME = (
    "👑✨ 𝗠𝗮𝗶𝗹𝗠𝗼𝗺𝘆 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 𝗕𝗼𝘁 ✨👑\n"
    "━━━━━━━━━━━━━━\n"
    "💎 𝗪𝗲𝗹𝗰𝗼𝗺𝗲, 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 𝗨𝘀𝗲𝗿! 💎\n"
    "━━━━━━━━━━━━━━\n"
    "📧 <b>New Mail</b> — instant temp email\n"
    "📦 <b>Bulk</b> — ekshathe 100 ta porjonto mail\n"
    "🌐 <b>Domain</b> — Auto / nijer domain select\n"
    "📥 <b>Inbox</b> — code history + expiry timer\n"
    "🗑 <b>Delete Inbox</b> — ek tap e clean\n"
    "✏️ Custom Mail · ⭐ Favorites · 📌 Last Code\n"
    "📊 Stats · 🎲 Name Style · ⏱ Check Time\n"
    "🔗 Referral · 🎁 Daily Bonus · 🏆 Top Users\n"
    "━━━━━━━━━━━━━━\n"
    "🔑 Code ashle premium card e auto ashbe\n"
    "🌍 World er jekono service — auto detect\n"
    "🆓 100% Free — kono key/token lage na\n"
    "━━━━━━━━━━━━━━"
)


def keyboard_for(chat_id):
    """User shudhu ON feature er button dekhbe. Admin Panel shudhu admin dekhbe.
    Admin nije shob button dekhbe."""
    rows = []
    for row in KEYBOARD:
        kept = []
        for btn in row:
            text = btn["text"]
            if text == "👑 Admin Panel":
                if is_admin(chat_id):
                    kept.append(btn)
                continue
            feat = BUTTON_FEATURE.get(text)
            if feat and not feature_on(feat):
                continue
            kept.append(btn)
        if kept:
            rows.append(kept)
    return rows


def give_mails(chat_id, count):
    if feature_on("anti_spam") and not is_admin(chat_id):
        with db_lock:
            recent = db.execute(
                "SELECT COUNT(*) FROM inboxes WHERE chat_id=? AND created>?",
                (chat_id, time.time() - 3600)).fetchone()[0]
        if recent + count > 200:
            send(chat_id, premium_card("🛡️💎", "Anti-Spam Premium",
                 ["1 ghontay 200 mail er limit shesh 🛡️",
                  "Ektu pore abar try koro"]), keyboard=KEYBOARD)
            return
    emails = []
    domain = get_domain(chat_id)
    pool = active_domains()[:]
    if feature_on("block_domain"):
        blocked = [d.strip() for d in get_setting(chat_id, "blocked_domains", "").split(",") if d.strip()]
        pool = [d for d in pool if d not in blocked] or pool
    if feature_on("fav_domain"):
        favs = [d.strip() for d in get_setting(chat_id, "fav_domains", "").split(",") if d.strip()]
        pool = favs + [d for d in pool if d not in favs]
    random.shuffle(pool) if not get_setting(chat_id, "fav_domains", "") else None
    for i in range(count):
        if domain == "auto" and pool:
            email = new_address(pool[i % len(pool)], get_setting(chat_id, 'style', 'mix'))
        else:
            email = new_address(domain, get_setting(chat_id, 'style', 'mix'))
        user_part, dom_part = email.split("@", 1)
        if feature_on("mail_length"):
            length = get_setting(chat_id, "mail_length", "")
            if length == "short":
                user_part = user_part[:6]
            elif length == "long":
                user_part = user_part + "".join(random.choices(string.ascii_lowercase, k=6))
        if feature_on("number_mail") and get_setting(chat_id, "num_start", 0):
            user_part = str(random.randint(10, 99)) + user_part
        email = f"{user_part}@{dom_part}"
        save_inbox(chat_id, email)
        emails.append(email)
    domain = get_domain(chat_id)
    dom_label = "🤖 Auto" if domain == "auto" else f"🌐 {domain}"
    if count == 1:
        text = (
            "💎📧 𝗡𝗲𝘄 𝗠𝗮𝗶𝗹 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 📧💎\n"
            "━━━━━━━━━━━━━━\n"
            f"👉📧 𝗠𝗮𝗶𝗹: <code>{emails[0]}</code> 👈\n"
            "━━━━━━━━━━━━━━\n"
            f"🌐 𝗗𝗼𝗺𝗮𝗶𝗻: {dom_label}\n"
            f"⏰ 𝗔𝗰𝘁𝗶𝘃𝗲: {ACTIVE_MINUTES} min (Refresh = barbe)\n"
            "🔑 Code ashle auto premium card ashbe\n"
            "👆 Mail e tap korlei copy hobe\n"
            "━━━━━━━━━━━━━━"
        )
    else:
        listed = "\n".join(
            f"👉 {i+1}. <code>{e}</code>" for i, e in enumerate(emails))
        text = (
            f"👑📦 𝗕𝘂𝗹𝗸 {bold_unicode(str(count))} 𝗠𝗮𝗶𝗹 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 📦👑\n"
            "━━━━━━━━━━━━━━\n"
            f"{listed}\n"
            "━━━━━━━━━━━━━━\n"
            f"🌐 𝗗𝗼𝗺𝗮𝗶𝗻: {dom_label}\n"
            f"⏰ 𝗔𝗰𝘁𝗶𝘃𝗲: shob mail {ACTIVE_MINUTES} min\n"
            "🔑 Je mail ei code ashuk, upore sei mail\n"
            "    highlight kore premium card ashbe\n"
            "👆 Jekono mail e tap korlei copy\n"
            "━━━━━━━━━━━━━━"
        )
    # Prottek mail = inline button, click korlei copy (jotguloi nek, sob)
    inline = []
    if count > 1 and feature_on("copy_all"):
        inline.append([{"text": f"📋 Copy All {count} Mail",
                        "copy_text": {"text": "\n".join(emails)}}])
    inline += [[{"text": f"📋 {i+1}. {e}", "copy_text": {"text": e}}]
               for i, e in enumerate(emails)]
    if count > 1 and feature_on("bulk_export"):
        try:
            send_document(chat_id, f"bulk_{count}_mails.txt",
                          "\n".join(emails).encode(),
                          f"📦👑 Bulk Export Premium — {count} ta mail")
        except Exception:
            pass
    try:
        res = tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                 disable_web_page_preview=True,
                 reply_markup={"inline_keyboard": inline})
        if not res.get("ok"):
            raise RuntimeError(res)
    except Exception:
        send(chat_id, text, keyboard=KEYBOARD)


PAGE_SIZE = 14


def domain_menu(chat_id, page=0):
    domains = active_domains()
    current = get_domain(chat_id)
    pages = max(1, (len(domains) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = domains[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    auto_label = "🤖 Auto (default)" + (" ✅" if current == "auto" else "")
    inline = [[{"text": auto_label, "callback_data": "dom:auto"}]]
    for i in range(0, len(chunk), 2):
        row = []
        for d in chunk[i:i + 2]:
            label = ("✅ " if d == current else "") + d
            row.append({"text": label, "callback_data": f"dom:{d}"})
        inline.append(row)
    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Prev", "callback_data": f"dompage:{page-1}"})
    nav.append({"text": f"{page+1}/{pages}", "callback_data": "dompage:same"})
    if page < pages - 1:
        nav.append({"text": "Next ➡️", "callback_data": f"dompage:{page+1}"})
    inline.append(nav)
    inline.append([{"text": "🔍 Domain Search", "callback_data": "domsearch"},
                   {"text": "❌ Cancel", "callback_data": "cancel"}])
    now = "Auto (random)" if current == "auto" else current
    send(chat_id,
         "👑🌐 𝗗𝗼𝗺𝗮𝗶𝗻 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 🌐👑\n"
         "━━━━━━━━━━━━━━\n"
         f"✅ 𝗘𝗸𝗵𝗼𝗻 𝗮𝗰𝗵𝗲: <b>{html.escape(now)}</b>\n"
         "🤖 Auto = prottek mail e random domain\n"
         "👇 Niche theke domain select koro\n"
         "━━━━━━━━━━━━━━",
         inline=inline)


def inbox_view(chat_id):
    email = get_active(chat_id)
    if not email:
        send(chat_id, premium_card("📥💎", "Inbox Premium",
             ["Age 📧 New Mail chap diye ekta mail nao"]), keyboard=KEYBOARD)
        return
    touch(email)
    sent = check_inbox(chat_id, email)
    with db_lock:
        nrow = db.execute("SELECT note FROM notes WHERE email=?", (email,)).fetchone()
    hist = code_history(chat_id, email)
    lines = ["💎📥 𝗜𝗻𝗯𝗼𝘅 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 📥💎", "━━━━━━━━━━━━━━",
             f"👉📧 𝗠𝗮𝗶𝗹: <code>{html.escape(email)}</code> 👈",
             expiry_text(email)] + ([f"🏷️ Note: {html.escape(nrow[0])}"] if nrow else []) + ["━━━━━━━━━━━━━━"]
    if hist:
        lines.append("📜 𝗖𝗼𝗱𝗲 𝗛𝗶𝘀𝘁𝗼𝗿𝘆:")
        for code, service, at in hist:
            t = datetime.fromtimestamp(at, DHAKA).strftime("%I:%M %p")
            lines.append(f"🔑 <code>{code}</code> — {html.escape(service or '')} ({t})")
    else:
        lines.append("📜 Code history khali — ekhono kono code ashe nai.")
    if sent == 0:
        lines.append("\nNotun mail nai ekhono. Code pathiye ektu opekkha koro.")
    inline = [[{"text": "🗑 Delete Inbox", "callback_data": f"del:{email}"},
               {"text": "🔄 Refresh", "callback_data": "refresh"}]]
    send(chat_id, "\n".join(lines), inline=inline)


def bulk_menu(chat_id):
    inline = [
        [{"text": "📦 Bulk 2", "callback_data": "bulk:2"},
         {"text": "📦 Bulk 5", "callback_data": "bulk:5"},
         {"text": "📦 Bulk 10", "callback_data": "bulk:10"}],
        [{"text": "📦 Bulk 20", "callback_data": "bulk:20"},
         {"text": "📦 Bulk 50", "callback_data": "bulk:50"},
         {"text": "📦 Bulk 100", "callback_data": "bulk:100"}],
        [{"text": "❌ Cancel", "callback_data": "cancel"}],
    ]
    send(chat_id,
         "👑📦 𝗕𝘂𝗹𝗸 𝗠𝗮𝗶𝗹 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 📦👑\n"
         "━━━━━━━━━━━━━━\n"
         "💎 Koyta mail niba select koro\n"
         "🌍 Website e limit nai — boro bulk o hobe\n"
         "✏️ Nijer number: <code>bulk 30</code> likho\n"
         "━━━━━━━━━━━━━━",
         inline=inline)



# ---------------- Premium features ----------------

def channel_ok(chat_id):
    if not CHANNEL or is_admin(chat_id):
        return True
    try:
        res = tg("getChatMember", chat_id=CHANNEL, user_id=chat_id)
        status = res.get("result", {}).get("status", "")
        return status in ("member", "administrator", "creator")
    except Exception:
        return True  # check fail hole user atkabe na


def join_card(chat_id):
    ch = CHANNEL.lstrip("@")
    inline = [[{"text": "📢 Channel Join Koro", "url": f"https://t.me/{ch}"}],
              [{"text": "✅ Join Korechi", "callback_data": "joined"}]]
    send(chat_id, premium_card("📢👑", "Channel Join Premium",
         ["Bot use korte age channel join koro 👇",
          f"📢 Channel: @{ch}"]), inline=inline)


def vip_level(codes):
    if codes >= 500: return "💎 Diamond VIP"
    if codes >= 100: return "👑 Gold VIP"
    if codes >= 50: return "🥈 Silver VIP"
    if codes >= 10: return "🥉 Bronze VIP"
    return "🌱 Starter"


def stats_card(chat_id):
    with db_lock:
        mails = db.execute("SELECT COUNT(*) FROM inboxes WHERE chat_id=?", (chat_id,)).fetchone()[0]
        codes = db.execute("SELECT COUNT(*) FROM codes WHERE chat_id=?", (chat_id,)).fetchone()[0]
        favs = db.execute("SELECT COUNT(*) FROM favorites WHERE chat_id=?", (chat_id,)).fetchone()[0]
        refs = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=?", (chat_id,)).fetchone()[0]
        row = db.execute("SELECT joined FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    joined = datetime.fromtimestamp(row[0], DHAKA).strftime("%d %b %Y") if row else "-"
    send(chat_id, premium_card("📊💎", "My Stats Premium",
         [f"📧 𝗠𝗮𝗶𝗹 𝗡𝗶𝘆𝗲𝗰𝗵𝗼: {mails} ta",
          f"🔑 𝗖𝗼𝗱𝗲 𝗣𝗲𝘆𝗲𝗰𝗵𝗼: {codes} ta",
          f"⭐ 𝗙𝗮𝘃𝗼𝗿𝗶𝘁𝗲: {favs} ta",
          f"🔗 𝗥𝗲𝗳𝗲𝗿𝗿𝗮𝗹: {refs} jon",
          f"📅 𝗝𝗼𝗶𝗻𝗲𝗱: {joined}"] +
         ([f"🏅 𝗩𝗜𝗣 𝗟𝗲𝘃𝗲𝗹: {vip_level(codes)}"] if feature_on("vip_level") else [])),
         keyboard=KEYBOARD)


def last_code_card(chat_id):
    with db_lock:
        row = db.execute(
            "SELECT code, service, email, at FROM codes WHERE chat_id=? "
            "ORDER BY at DESC LIMIT 1", (chat_id,)).fetchone()
    if not row:
        send(chat_id, premium_card("📌💎", "Last Code Premium",
             ["Ekhono kono code ashe nai 🔑"]), keyboard=KEYBOARD)
        return
    code, service, email, at = row
    t = datetime.fromtimestamp(at, DHAKA).strftime("%d %b, %I:%M %p")
    inline = [[{"text": f"🔑 Copy Code: {code}", "copy_text": {"text": code}}],
              [{"text": f"📧 Copy Mail: {email}", "copy_text": {"text": email}}]]
    send(chat_id, premium_card("📌💎", "Last Code Premium",
         [f"👉📧 <code>{html.escape(email)}</code> 👈",
          f"✨ 𝗦𝗲𝗿𝘃𝗶𝗰𝗲: {html.escape(service or '')}",
          f"🔑 𝗖𝗼𝗱𝗲: <code>{code}</code>",
          f"🕐 𝗧𝗶𝗺𝗲: {t}"] +
         (["⏳ Warning: code ta purono, expire hoye thakte pare"]
          if feature_on("code_expiry") and time.time() - at > 600 else [])),
         inline=inline)


def favorites_card(chat_id):
    with db_lock:
        rows = db.execute("SELECT email FROM favorites WHERE chat_id=?", (chat_id,)).fetchall()
    if not rows:
        send(chat_id, premium_card("⭐💎", "Favorites Premium",
             ["Ekhono favorite nai ⭐",
              "🗂 My Mails theke ⭐ chap diye add koro"]), keyboard=KEYBOARD)
        return
    inline = []
    for (e,) in rows:
        inline.append([{"text": f"📋 {e}", "copy_text": {"text": e}}])
        inline.append([{"text": "✅ Use", "callback_data": f"use:{e}"},
                       {"text": "❌ Remove", "callback_data": f"unfav:{e}"}])
    send(chat_id, premium_card("⭐💎", "Favorites Premium",
         [f"⭐ Mot {len(rows)} ta favorite mail",
          "👇 Copy / Use / Remove"]), inline=inline)


def top_users_card(chat_id):
    with db_lock:
        rows = db.execute(
            "SELECT u.name, u.chat_id, COUNT(c.id) AS n FROM users u "
            "LEFT JOIN codes c ON c.chat_id=u.chat_id "
            "GROUP BY u.chat_id ORDER BY n DESC LIMIT 10").fetchall()
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, (name, cid, n) in enumerate(rows):
        medal = medals[i] if i < 3 else f"{i+1}."
        label = html.escape(name or f"User {str(cid)[-4:]}")
        you = " 👈 Tumi" if cid == chat_id else ""
        lines.append(f"{medal} {label} — 🔑 {n} code{you}")
    if not lines:
        lines = ["Ekhono user nai"]
    send(chat_id, premium_card("🏆👑", "Top Users Premium", lines), keyboard=KEYBOARD)


def referral_card(chat_id):
    botname = BOT_USERNAME or "tomar_bot"
    link = f"https://t.me/{botname}?start=ref_{chat_id}"
    with db_lock:
        refs = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=?", (chat_id,)).fetchone()[0]
    inline = [[{"text": "🔗 Copy Referral Link", "copy_text": {"text": link}}]]
    send(chat_id, premium_card("🔗👑", "Referral Premium",
         ["Bondhu ke invite koro 🎁",
          "Se join korlei tumi paba 📦 5 ta bonus mail!",
          f"👥 𝗧𝗼𝗺𝗮𝗿 𝗥𝗲𝗳𝗲𝗿𝗿𝗮𝗹: {refs} jon",
          f"🔗 <code>{link}</code>"]), inline=inline)


def daily_bonus(chat_id):
    today = datetime.now(DHAKA).strftime("%Y-%m-%d")
    with db_lock:
        row = db.execute("SELECT last_bonus FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    if row and row[0] == today:
        send(chat_id, premium_card("🎁💎", "Daily Bonus Premium",
             ["Ajker bonus neoa hoye geche ✅",
              "Kal abar esho 🎁"]), keyboard=KEYBOARD)
        return
    with db_lock:
        db.execute("UPDATE users SET last_bonus=? WHERE chat_id=?", (today, chat_id))
        db.commit()
    send(chat_id, premium_card("🎁👑", "Daily Bonus Premium",
         ["🎉 Ajker bonus: 📦 3 ta premium mail!"]))
    give_mails(chat_id, 3)



def admin_inline(maint=None):
    if maint is None:
        maint = "ON" if maintenance_on() else "OFF"
    inline = [
        [{"text": "📢 Broadcast", "callback_data": "adm:broadcast"}],
        [{"text": "🚫 Ban User", "callback_data": "adm:ban"},
         {"text": "✅ Unban User", "callback_data": "adm:unban"}],
        [{"text": f"🌙 Maintenance: {maint}", "callback_data": "adm:maint"}],
        [{"text": "🏆 Top Users", "callback_data": "adm:top"},
         {"text": "💾 Backup DB", "callback_data": "adm:backup"}],
        [{"text": "📈 Admin Chart", "callback_data": "adm:chart"},
         {"text": "👥 User List", "callback_data": "adm:users"}],
        [{"text": "👑📢 Admin Notice Set", "callback_data": "adm:notice"}],
        [{"text": "🎁 Promo Create", "callback_data": "adm:promo"},
         {"text": "📢 Sched Broadcast", "callback_data": "adm:schedb"}],
        [{"text": "📊 Hourly Chart", "callback_data": "adm:hourly"},
         {"text": "🔒 Bot Lock Toggle", "callback_data": "adm:botlock"}],
        [{"text": "🧹 Clean Database", "callback_data": "adm:cleandb"},
         {"text": "📅 Countdown Set", "callback_data": "adm:countdown"}],
        [{"text": "🎛️ ── Button On/Off Switch ──", "callback_data": "adm:noop"}],
        [{"text": "🔄 Switch Default Reset", "callback_data": "adm:resetswitch"}],
    ]
    for key, label in FEATURES:
        state = "ON" if feature_on(key) else "OFF"
        inline.append([{"text": f"{label}: {state}",
                        "callback_data": f"adm:toggle:{key}"}])
    return inline


def admin_panel(chat_id):
    if not is_admin(chat_id):
        inline = [[{"text": f"📋 Copy Amar ID: {chat_id}",
                    "copy_text": {"text": str(chat_id)}}]]
        send(chat_id, premium_card("👑🔒", "Admin Premium",
             ["Eta shudhu admin er jonno 🔒",
              f"Tomar Telegram ID: <code>{chat_id}</code>",
              ".env file e likho:",
              f"<code>ADMIN_ID={chat_id}</code>",
              "Tarpor bot restart koro"]), inline=inline)
        return
    with db_lock:
        users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        mails = db.execute("SELECT COUNT(*) FROM inboxes").fetchone()[0]
        codes = db.execute("SELECT COUNT(*) FROM codes").fetchone()[0]
        banned = db.execute("SELECT COUNT(*) FROM users WHERE banned=1").fetchone()[0]
    maint = "ON" if maintenance_on() else "OFF"
    inline = admin_inline(maint)
    send(chat_id, premium_card("👑💎", "Admin Panel Premium",
         [f"👥 𝗨𝘀𝗲𝗿: {users} jon",
          f"📧 𝗠𝗮𝗶𝗹: {mails} ta",
          f"🔑 𝗖𝗼𝗱𝗲: {codes} ta",
          f"🚫 𝗕𝗮𝗻𝗻𝗲𝗱: {banned} jon",
          f"🌙 𝗠𝗮𝗶𝗻𝘁𝗲𝗻𝗮𝗻𝗰𝗲: {maint}"]), inline=inline)


def full_mail_list(chat_id):
    email = get_active(chat_id)
    if not email:
        send(chat_id, premium_card("📎💎", "Full Mail Premium",
             ["Age ekta mail nao 📧"]), keyboard=KEYBOARD)
        return
    check_inbox(chat_id, email)
    with db_lock:
        rows = db.execute(
            "SELECT mail_id, subject FROM mail_cache WHERE email=? "
            "ORDER BY at DESC LIMIT 10", (email,)).fetchall()
    if not rows:
        send(chat_id, premium_card("📎💎", "Full Mail Premium",
             [f"👉📧 <code>{html.escape(email)}</code> 👈",
              "Ekhono kono mail ashe nai"]), keyboard=KEYBOARD)
        return
    inline = [[{"text": f"📩 {(subj or '(no subject)')[:40]}",
                "callback_data": f"full:{mid}"}] for mid, subj in rows]
    send(chat_id, premium_card("📎💎", "Full Mail Premium",
         [f"👉📧 <code>{html.escape(email)}</code> 👈",
          "👇 Pura mail porte click koro"]), inline=inline)


def export_mails(chat_id):
    mails = my_mails(chat_id, limit=500)
    if not mails:
        send(chat_id, premium_card("📤💎", "Export Premium",
             ["Export korar moto mail nai"]), keyboard=KEYBOARD)
        return
    content = "\n".join(mails).encode()
    try:
        send_document(chat_id, "my_mails.txt", content,
                      f"📤💎 Export Premium — {len(mails)} ta mail")
    except Exception:
        inline = [[{"text": "📋 Copy All Mail", "copy_text": {"text": "\n".join(mails)}}]]
        send(chat_id, premium_card("📤💎", "Export Premium",
             [f"📧 Mot {len(mails)} ta mail", "👇 Copy All chap dao"]), inline=inline)


def handle_message(msg):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    name = (msg.get("from") or {}).get("first_name", "")
    # referral join
    ref = None
    m = re.match(r"/start\s+ref_(\d+)", text)
    if m and int(m.group(1)) != chat_id:
        ref = int(m.group(1))
    is_new = ensure_user(chat_id, name, ref)
    if is_new and feature_on("welcome_bonus") and not is_admin(chat_id):
        def _welcome_bonus():
            send(chat_id, premium_card("👋🎉", "Welcome Bonus Premium",
                 ["🎉 Notun user hisebe 3 ta bonus mail pele 👇"]))
            give_mails(chat_id, 3)
        threading.Timer(2, _welcome_bonus).start()
    if feature_on("rate_limit") and not is_admin(chat_id):
        now_ts = time.time()
        hits = [t for t in _rate_hits.get(chat_id, []) if now_ts - t < 60]
        hits.append(now_ts)
        _rate_hits[chat_id] = hits
        if len(hits) > 30:
            if len(hits) == 31:
                send(chat_id, premium_card("🛡️💎", "Rate Limit Premium",
                     ["Ektu aste chapo 🛡️", "1 minute por abar try koro"]))
            return
    if is_new and ref:
        send(ref, premium_card("🎁🔗", "Referral Bonus Premium",
             ["🎉 Tomar invite e notun user join koreche!",
              "Bonus: 📦 5 ta premium mail 👇"]))
        give_mails(ref, 5)
    if is_banned(chat_id):
        send(chat_id, premium_card("🚫🔒", "Banned Premium",
             ["Tumi banned. Admin er sathe jogajog koro."]))
        return
    if maintenance_on() and not is_admin(chat_id):
        send(chat_id, premium_card("🌙👑", "Maintenance Premium",
             ["Bot ekhon maintenance e ache 🌙",
              "Ektu pore abar try koro ✨"]))
        return
    if not channel_ok(chat_id):
        join_card(chat_id)
        return
    # bot lock gate
    if feature_on("bot_lock") and not is_admin(chat_id):
        with db_lock:
            lock_row = db.execute("SELECT value FROM state WHERE key='bot_lock'").fetchone()
        if lock_row and lock_row[0] == "1":
            send(chat_id, premium_card("🔒💎", "Bot Locked Premium",
                 ["Bot ekhon shudhu admin er jonno 🔒"]))
            return
    # PIN lock gate
    pin = get_setting(chat_id, "pin", "")
    if pin and feature_on("pin_lock") and chat_id not in UNLOCKED:
        if PENDING.get(chat_id) == "pin_unlock" and text.strip() == pin:
            PENDING.pop(chat_id, None)
            UNLOCKED.add(chat_id)
            send(chat_id, premium_card("🔐✅", "Unlocked Premium",
                 ["PIN thik ache, welcome back 👑"]), keyboard=KEYBOARD)
        else:
            PENDING[chat_id] = "pin_unlock"
            send(chat_id, premium_card("🔐💎", "PIN Lock Premium",
                 ["Bot locked ache 🔐", "Tomar PIN likho"]))
        return
    # admin on/off switch check
    feat = BUTTON_FEATURE.get(text)
    if feat and not feature_on(feat) and not is_admin(chat_id):
        send(chat_id, premium_card("🔒💎", "Feature Off Premium",
             [f"{feature_label(feat)} ekhon bondho ache 🔒",
              "Admin on korlei abar cholbe ✨"]), keyboard=KEYBOARD)
        return
    # pending text input (custom mail / broadcast / ban / domain search)
    # Menu button chaple seta pending input hisebe nio na — pending
    # cancel kore button er kaj tai hobe (v6.3 fix: age 🌐 Domain /
    # 🗂 My Mails chapleo pending action e dhuke jeto).
    action = PENDING.pop(chat_id, None)
    is_menu_button = (text in BUTTON_FEATURE or text == "👑 Admin Panel"
                      or re.fullmatch(r"(?i)bulk\s+\d+", text)
                      or text.startswith("📦 Bulk "))
    if action and not text.startswith("/") and not is_menu_button:
        handle_pending(chat_id, action, text)
        return
    if text.startswith("/start") or text == "start":
        if get_setting(chat_id, "lang", "bn") == "en" and feature_on("language"):
            send(chat_id, premium_card("👑✨", "MailMomy Premium Bot",
                 ["💎 Welcome, Premium User! 💎",
                  "📧 New Mail · 📦 Bulk · 🌐 Domain",
                  "📥 Inbox · 🔑 Codes arrive automatically",
                  "🌍 Any service in the world — auto detect",
                  "🆓 100% Free — no key/token needed"]),
                 keyboard=KEYBOARD)
        else:
            extra = []
            if feature_on("admin_notice"):
                with db_lock:
                    nrow = db.execute("SELECT value FROM state WHERE key='notice'").fetchone()
                if nrow and nrow[0]:
                    extra.append(f"👑📢 Admin Notice: {html.escape(nrow[0])}")
            if feature_on("live_counter"):
                with db_lock:
                    u = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                    m = db.execute("SELECT COUNT(*) FROM inboxes").fetchone()[0]
                    c = db.execute("SELECT COUNT(*) FROM codes").fetchone()[0]
                extra.append(f"📊 Live: 👥 {u} user · 📧 {m} mail · 🔑 {c} code")
            welcome = WELCOME
            theme = get_setting(chat_id, "theme", "")
            if theme and feature_on("theme_pack"):
                welcome = welcome.replace("👑✨", theme).replace("✨👑", theme)
            if feature_on("streak"):
                today = datetime.now(DHAKA).strftime("%Y-%m-%d")
                yesterday = (datetime.now(DHAKA) - timedelta(days=1)).strftime("%Y-%m-%d")
                last_day = get_setting(chat_id, "last_day", "")
                if last_day != today:
                    streak = get_setting(chat_id, "streak", 0) + 1 if last_day == yesterday else 1
                    set_setting(chat_id, "streak", streak)
                    set_setting(chat_id, "last_day", today)
                    if streak % 7 == 0:
                        extra.append(f"🔥 {streak} din streak! Bonus mail pathano holo 🎁")
                        threading.Timer(2, lambda: give_mails(chat_id, 5)).start()
                extra.append(f"🔥 Streak: {get_setting(chat_id, 'streak', 1)} din")
            if feature_on("daily_quote"):
                quotes = ["💪 Chesta korlei sofol hoba", "🌟 Ajker din tai shera din",
                          "👑 Dhoirjo dhoro, fol ashbei", "🚀 Chhoto step, boro joy",
                          "💎 Nijer upor bissas rakho"]
                extra.append(quotes[datetime.now(DHAKA).timetuple().tm_yday % len(quotes)])
            if feature_on("countdown"):
                with db_lock:
                    crow = db.execute("SELECT value FROM state WHERE key='countdown'").fetchone()
                if crow and crow[0] and "|" in crow[0]:
                    label, date_str = crow[0].split("|", 1)
                    try:
                        target = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=DHAKA)
                        days = (target.date() - datetime.now(DHAKA).date()).days
                        if days >= 0:
                            extra.append(f"📅 {html.escape(label)}: aro {days} din baki")
                    except Exception:
                        pass
            if feature_on("festival_theme"):
                festivals = {"2026-03-20": "🌙 Eid Mubarak", "2026-05-27": "🌙 Eid Mubarak",
                             "2026-04-14": "🌸 Pohela Boishakh Shubheccha"}
                fest = festivals.get(datetime.now(DHAKA).strftime("%Y-%m-%d"))
                if fest:
                    extra.insert(0, fest)
            pinned = get_setting(chat_id, "pinned_email", "")
            if pinned and feature_on("pin_mail"):
                extra.insert(0, f"📌 Pinned: <code>{html.escape(pinned)}</code>")
            send(chat_id, welcome + ("\n" + "\n".join(extra) if extra else ""),
                 keyboard=KEYBOARD)
    elif text in ("📧 New Mail", "/new", "/newmail"):
        give_mails(chat_id, 1)
    elif text in ("📦 Bulk", "/bulk"):
        bulk_menu(chat_id)
    elif re.fullmatch(r"(?i)bulk\s+\d+", text) or text.startswith("📦 Bulk "):
        n = int(re.search(r"\d+", text).group())
        give_mails(chat_id, max(1, min(n, 100)))
    elif text in ("📥 Inbox", "🔄 Refresh", "/inbox"):
        inbox_view(chat_id)
    elif text in ("🗑 Delete Inbox", "/delete"):
        email = get_active(chat_id)
        if not email:
            send(chat_id, premium_card("🗑💎", "Delete Inbox Premium",
                 ["Age ekta mail nao, tarpor delete korte parba"]), keyboard=KEYBOARD)
        else:
            inline = [[{"text": "✅ Ha, delete koro", "callback_data": f"del:{email}"},
                       {"text": "❌ Na", "callback_data": "del:no"}]]
            send(chat_id, "🗑💎 𝗗𝗲𝗹𝗲𝘁𝗲 𝗜𝗻𝗯𝗼𝘅 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 💎🗑\n━━━━━━━━━━━━━━\n"
                          f"👉📧 <code>{html.escape(email)}</code> 👈\n"
                          "Shob message delete korbo?",
                 inline=inline)
    elif text in ("/services", "✨ Services"):
        with db_lock:
            rows = db.execute(
                "SELECT name, icon, count FROM services ORDER BY count DESC LIMIT 50"
            ).fetchall()
        if not rows:
            send(chat_id, premium_card("✨💎", "Services Premium",
                 ["Ekhono kono service er mail ashe nai",
                  "Mail ashlei auto add hoye jabe ✨"]), keyboard=KEYBOARD)
        else:
            listed = "\n".join(f"{icon} <b>{html.escape(name)}</b> — {cnt} mail"
                                for name, icon, cnt in rows)
            send(chat_id, f"👑✨ 𝗦𝗲𝗿𝘃𝗶𝗰𝗲𝘀 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 ({len(rows)}) ✨👑\n"
                          f"━━━━━━━━━━━━━━\n{listed}", keyboard=KEYBOARD)
    elif text in ("✏️ Custom Mail", "/custom"):
        PENDING[chat_id] = "custom"
        send(chat_id, premium_card("✏️💎", "Custom Mail Premium",
             ["Nijer pochonder username likho ✏️",
              "Example: <code>prime123</code>",
              "Shudhu a-z, 0-9, dot, underscore"]), keyboard=KEYBOARD)
    elif text in ("⭐ Favorites", "/fav"):
        favorites_card(chat_id)
    elif text in ("📌 Last Code", "/lastcode"):
        last_code_card(chat_id)
    elif text in ("📊 My Stats", "/stats"):
        stats_card(chat_id)
    elif text in ("🏆 Top Users", "/top"):
        top_users_card(chat_id)
    elif text in ("🔗 Referral", "/referral"):
        referral_card(chat_id)
    elif text in ("🎁 Daily Bonus", "/bonus"):
        daily_bonus(chat_id)
    elif text in ("👑 Admin Panel", "/admin"):
        admin_panel(chat_id)
    elif text in ("🎲 Name Style", "/style"):
        cur = get_setting(chat_id, "style", "mix")
        inline = [[{"text": ("✅ " if cur == "english" else "") + "🇬🇧 English Name",
                    "callback_data": "style:english"}],
                  [{"text": ("✅ " if cur == "number" else "") + "🔢 Number Name",
                    "callback_data": "style:number"}],
                  [{"text": ("✅ " if cur == "mix" else "") + "🎲 Mix (default)",
                    "callback_data": "style:mix"}]]
        send(chat_id, premium_card("🎲💎", "Name Style Premium",
             [f"Ekhon ache: <b>{cur}</b>", "👇 Style select koro"]), inline=inline)
    elif text in ("⏱ Check Time", "/checktime"):
        cur = get_setting(chat_id, "check_secs", CHECK_EVERY)
        options = (5, 10, 30, 60) if feature_on("fast_check") else (10, 30, 60)
        inline = [[{"text": ("✅ " if cur == n else "") + f"⏱ {n} second" + (" ⚡" if n == 5 else ""),
                    "callback_data": f"check:{n}"}] for n in options]
        send(chat_id, premium_card("⏱💎", "Check Time Premium",
             [f"Ekhon ache: <b>{cur} second</b>",
              "Koto second por por inbox check hobe"]), inline=inline)
    elif text in ("📎 Full Mail", "/full"):
        full_mail_list(chat_id)
    elif text in ("📤 Export Mails", "/export"):
        export_mails(chat_id)
    elif text in ("⏰ Extend Time", "/extend"):
        email = get_active(chat_id)
        if not email:
            send(chat_id, premium_card("⏰💎", "Extend Premium",
                 ["Age ekta mail nao 📧"]), keyboard=KEYBOARD)
        else:
            touch(email)
            send(chat_id, premium_card("⏰👑", "Extend Time Premium",
                 [f"👉📧 <code>{html.escape(email)}</code> 👈",
                  f"✅ Aro {ACTIVE_MINUTES} min active barano holo",
                  expiry_text(email)]), keyboard=KEYBOARD)
    elif text in ("🎨 Card Style", "/cardstyle"):
        cur = get_setting(chat_id, "card_style", "premium")
        inline = [[{"text": ("✅ " if cur == "premium" else "") + "👑 Premium Card",
                    "callback_data": "card:premium"}],
                  [{"text": ("✅ " if cur == "minimal" else "") + "✨ Minimal Card",
                    "callback_data": "card:minimal"}]]
        send(chat_id, premium_card("🎨💎", "Card Style Premium",
             [f"Ekhon ache: <b>{cur}</b>", "👇 Code card er style select koro"]),
             inline=inline)
    elif text in ("🔍 Search Code", "/search"):
        PENDING[chat_id] = "searchcode"
        send(chat_id, premium_card("🔍💎", "Search Code Premium",
             ["Service er naam ba code likho 🔍",
              "Example: <code>Instagram</code>"]), keyboard=KEYBOARD)
    elif text in ("🏷️ Mail Note", "/note"):
        email = get_active(chat_id)
        if not email:
            send(chat_id, premium_card("🏷️💎", "Mail Note Premium",
                 ["Age ekta mail nao 📧"]), keyboard=KEYBOARD)
        else:
            PENDING[chat_id] = "note"
            send(chat_id, premium_card("🏷️💎", "Mail Note Premium",
                 [f"👉📧 <code>{html.escape(email)}</code> 👈",
                  "Ei mail er jonno note likho 🏷️",
                  "Example: <code>FB ID 1 er mail</code>"]), keyboard=KEYBOARD)
    elif text in ("🔐 PIN Lock", "/pin"):
        pin = get_setting(chat_id, "pin", "")
        inline = [[{"text": "🔐 PIN Set / Change", "callback_data": "pin:set"}]]
        if pin:
            inline.append([{"text": "❌ PIN Remove", "callback_data": "pin:remove"}])
        send(chat_id, premium_card("🔐💎", "PIN Lock Premium",
             [f"PIN ekhon: <b>{'ON 🔒' if pin else 'OFF'}</b>",
              "PIN thakle bot restart er por PIN chara mail dekha jabe na"]),
             inline=inline)
    elif text in ("🌍 Language", "/language"):
        cur = get_setting(chat_id, "lang", "bn")
        inline = [[{"text": ("✅ " if cur == "bn" else "") + "🇧🇩 Bangla",
                    "callback_data": "lang:bn"},
                   {"text": ("✅ " if cur == "en" else "") + "🇬🇧 English",
                    "callback_data": "lang:en"}]]
        send(chat_id, premium_card("🌍💎", "Language Premium",
             [f"Ekhon ache: <b>{cur}</b>", "👇 Language select koro"]), inline=inline)
    elif text in ("🧹 Auto Delete", "/autodelete"):
        cur = get_setting(chat_id, "auto_delete", 0)
        set_setting(chat_id, "auto_delete", 0 if cur else 1)
        send(chat_id, premium_card("🧹💎", "Auto Delete Premium",
             [f"Auto Delete ekhon: <b>{'OFF' if cur else 'ON'}</b>",
              "ON thakle code ashar por inbox auto clean hobe"]),
             keyboard=KEYBOARD)
    elif text in ("📨 Forward Code", "/forward"):
        PENDING[chat_id] = "forward"
        cur = get_setting(chat_id, "forward_id", "")
        send(chat_id, premium_card("📨💎", "Forward Code Premium",
             [f"Ekhon forward ID: <b>{cur or 'nai'}</b>",
              "Je Telegram ID te code forward hobe seta likho",
              "Bondho korte likho: <code>off</code>"]), keyboard=KEYBOARD)
    elif text in ("🎯 Service Filter", "/filter"):
        PENDING[chat_id] = "filter"
        cur = get_setting(chat_id, "filter_service", "")
        send(chat_id, premium_card("🎯💎", "Service Filter Premium",
             [f"Ekhon filter: <b>{cur or 'sob service'}</b>",
              "Shudhu je service er alert chao tar naam likho",
              "Example: <code>Instagram</code> · Sob chaile: <code>all</code>"]),
             keyboard=KEYBOARD)
    elif text in ("💬 Support", "/support"):
        PENDING[chat_id] = "support"
        send(chat_id, premium_card("💬💎", "Support Premium",
             ["Admin ke ja bolte chao likho 💬"]), keyboard=KEYBOARD)
    elif text in ("🎲 Lucky Mail", "/lucky"):
        today = datetime.now(DHAKA).strftime("%Y-%m-%d")
        if get_setting(chat_id, "last_lucky", "") == today:
            send(chat_id, premium_card("🎲💎", "Lucky Mail Premium",
                 ["Ajker lucky mail neoa hoye geche ✅", "Kal abar esho 🎲"]),
                 keyboard=KEYBOARD)
        else:
            set_setting(chat_id, "last_lucky", today)
            email = f"lucky{random.randint(1000,9999)}@mailmomy.com"
            save_inbox(chat_id, email)
            inline = [[{"text": f"📋 Copy: {email}", "copy_text": {"text": email}}]]
            send(chat_id, premium_card("🎲👑", "Lucky Mail Premium",
                 ["🍀 Ajker special lucky mail!",
                  f"👉📧 <code>{email}</code> 👈",
                  f"⏰ Active: {ACTIVE_MINUTES} min"]), inline=inline)
    elif text in ("🔁 Same Mail", "/same"):
        email = get_active(chat_id)
        if not email:
            send(chat_id, premium_card("🔁💎", "Same Mail Premium",
                 ["Age ekta mail nao 📧"]), keyboard=KEYBOARD)
        else:
            touch(email)
            inline = [[{"text": f"📋 Copy: {email}", "copy_text": {"text": email}}]]
            send(chat_id, premium_card("🔁👑", "Same Mail Premium",
                 ["Ager mail tai abar active kore dilam ✅",
                  f"👉📧 <code>{html.escape(email)}</code> 👈",
                  expiry_text(email)]), inline=inline)
            check_inbox(chat_id, email)
    elif text in ("🎁 Gift Mail", "/gift"):
        PENDING[chat_id] = "gift"
        send(chat_id, premium_card("🎁💎", "Gift Mail Premium",
             ["Je user ke mail gift korba tar Telegram ID likho 🎁"]),
             keyboard=KEYBOARD)
    elif text in ("🧪 Domain Test", "/domtest"):
        PENDING[chat_id] = "domtest"
        send(chat_id, premium_card("🧪💎", "Domain Test Premium",
             ["Je domain test korba likho 🧪",
              "Example: <code>mailmomy.com</code>"]), keyboard=KEYBOARD)
    elif text in ("⏰ Schedule Bulk", "/schedule"):
        PENDING[chat_id] = "schedule"
        cur_t = get_setting(chat_id, "sched_time", "")
        cur_c = get_setting(chat_id, "sched_count", 0)
        send(chat_id, premium_card("⏰💎", "Schedule Bulk Premium",
             [f"Ekhon schedule: <b>{cur_t or 'nai'} · {cur_c} mail</b>",
              "Time + koyta mail likho ⏰",
              "Example: <code>21:30 10</code> · Bondho: <code>off</code>"]),
             keyboard=KEYBOARD)
    elif text in ("🌈 Tag Color", "/tagcolor"):
        cur = get_setting(chat_id, "tag_color", "")
        colors = ["💜", "💙", "💚", "💛", "🧡", "❤️", "🖤", "🤍"]
        inline = [[{"text": ("✅ " if cur == c else "") + c * 3,
                    "callback_data": f"tag:{c}"} for c in colors[i:i+4]]
                  for i in (0, 4)]
        inline.append([{"text": "❌ Color Off", "callback_data": "tag:off"}])
        send(chat_id, premium_card("🌈💎", "Tag Color Premium",
             ["Code card er upore je color line thakbe select koro 🌈"]),
             inline=inline)
    elif text in ("🔄 Auto Extend", "/autoextend"):
        cur = get_setting(chat_id, "auto_extend", 0)
        set_setting(chat_id, "auto_extend", 0 if cur else 1)
        send(chat_id, premium_card("🔄💎", "Auto Extend Premium",
             [f"Auto Extend ekhon: <b>{'OFF' if cur else 'ON'}</b>",
              "ON thakle active time nije nije barte thakbe"]),
             keyboard=KEYBOARD)
    elif text in ("🎯 Daily Target", "/target"):
        PENDING[chat_id] = "target"
        cur = get_setting(chat_id, "daily_target", 0)
        send(chat_id, premium_card("🎯💎", "Daily Target Premium",
             [f"Ekhon target: <b>{cur or 'nai'} code/day</b>",
              "Prottek din koyta code er target likho 🎯",
              "Example: <code>20</code>"]), keyboard=KEYBOARD)
    elif text in ("🎰 Spin Bonus", "/spin"):
        today = datetime.now(DHAKA).strftime("%Y-%m-%d")
        if get_setting(chat_id, "last_spin", "") == today:
            send(chat_id, premium_card("🎰💎", "Spin Bonus Premium",
                 ["Ajker spin neoa hoye geche ✅", "Kal abar spin koro 🎰"]),
                 keyboard=KEYBOARD)
        else:
            set_setting(chat_id, "last_spin", today)
            prize = random.choice([1, 2, 3, 3, 5, 5, 10])
            send(chat_id, premium_card("🎰👑", "Spin Bonus Premium",
                 ["🎰 Spin... 🎰 Spin... 🎰",
                  f"🎉 Tumi pele 📦 {prize} ta bonus mail!"]))
            give_mails(chat_id, prize)
    elif text in ("📌 Pin Mail", "/pinmail"):
        email = get_active(chat_id)
        if not email:
            send(chat_id, premium_card("📌💎", "Pin Mail Premium",
                 ["Age ekta mail nao 📧"]), keyboard=KEYBOARD)
        else:
            set_setting(chat_id, "pinned_email", email)
            send(chat_id, premium_card("📌👑", "Pin Mail Premium",
                 ["📌 Mail pin kore dilam:",
                  f"👉📧 <code>{html.escape(email)}</code> 👈",
                  "Welcome message e sobar upore dekhabe"]), keyboard=KEYBOARD)
    elif text in ("🔕 Silent Hours", "/silent"):
        cur = get_setting(chat_id, "silent", 0)
        set_setting(chat_id, "silent", 0 if cur else 1)
        send(chat_id, premium_card("🔕💎", "Silent Hours Premium",
             [f"Silent Hours ekhon: <b>{'OFF' if cur else 'ON'}</b>",
              "ON thakle raat 11ta - shokal 7ta alert bondho,",
              "shokale ekshathe summary ashbe 🌅"]), keyboard=KEYBOARD)
    elif text in ("👥 Team Mode", "/team"):
        PENDING[chat_id] = "team"
        with db_lock:
            members = db.execute("SELECT member FROM team WHERE owner=?", (chat_id,)).fetchall()
        send(chat_id, premium_card("👥💎", "Team Mode Premium",
             [f"👥 Team member: {len(members)} jon",
              "Je ID ke team e add korba likho 👥",
              "Se tomar code gulao dekhte parbe"]), keyboard=KEYBOARD)
    elif text in ("🧾 Code Receipt", "/receipt"):
        with db_lock:
            row = db.execute(
                "SELECT code, service, email, at FROM codes WHERE chat_id=? "
                "ORDER BY at DESC LIMIT 1", (chat_id,)).fetchone()
        if not row:
            send(chat_id, premium_card("🧾💎", "Code Receipt Premium",
                 ["Ekhono kono code ashe nai 🔑"]), keyboard=KEYBOARD)
        else:
            code, service, email, at = row
            t = datetime.fromtimestamp(at, DHAKA).strftime("%d %b %Y, %I:%M %p")
            inline = [[{"text": f"🔑 Copy Code: {code}", "copy_text": {"text": code}}]]
            send(chat_id, premium_card("🧾👑", "Code Receipt Premium",
                 [f"🧾 Receipt No: {int(at) % 100000}",
                  f"✨ Service: {html.escape(service or '')}",
                  f"📧 Mail: <code>{html.escape(email)}</code>",
                  f"🔑 Code: <code>{code}</code>",
                  f"🕐 Time: {t}",
                  "✅ Verified by MailMomy Premium"]), inline=inline)
    elif text in ("🎨 Theme Pack", "/theme"):
        cur = get_setting(chat_id, "theme", "")
        themes = [("👑✨", "👑 Royal"), ("🔥⚡", "🔥 Fire"),
                  ("🌊💙", "🌊 Ocean"), ("🌸💖", "🌸 Pink")]
        inline = [[{"text": ("✅ " if cur == t else "") + label,
                    "callback_data": f"theme:{t}"}] for t, label in themes]
        send(chat_id, premium_card("🎨💎", "Theme Pack Premium",
             ["Bot er theme select koro 🎨"]), inline=inline)
    elif text in ("📦 Weekly Schedule", "/weekschedule"):
        PENDING[chat_id] = "weekschedule"
        send(chat_id, premium_card("📦💎", "Weekly Schedule Premium",
             ["Din + time + koyta mail likho 📦",
              "Example: <code>Mon Wed Fri 21:30 10</code>",
              "Bondho: <code>off</code>"]), keyboard=KEYBOARD)
    elif text in ("🔤 Username Ideas", "/usernames"):
        style = get_setting(chat_id, "style", "mix")
        ideas = [make_username(style) for _ in range(10)]
        inline = [[{"text": f"📋 {u}", "copy_text": {"text": u}}] for u in ideas[:5]]
        send(chat_id, premium_card("🔤💎", "Username Ideas Premium",
             [f"👉 <code>{u}</code>" for u in ideas]), inline=inline)
    elif text in ("🏷️ Fav Domain", "/favdomain"):
        PENDING[chat_id] = "favdomain"
        cur = get_setting(chat_id, "fav_domains", "")
        send(chat_id, premium_card("🏷️💎", "Fav Domain Premium",
             [f"Ekhon favorite: <b>{cur or 'nai'}</b>",
              "Pochonder domain likho, comma diye koyekta o hobe",
              "Example: <code>mailmomy.com, metaimail.com</code>"]), keyboard=KEYBOARD)
    elif text in ("🚫 Block Domain", "/blockdomain"):
        PENDING[chat_id] = "blockdomain"
        cur = get_setting(chat_id, "blocked_domains", "")
        send(chat_id, premium_card("🚫💎", "Block Domain Premium",
             [f"Ekhon blocked: <b>{cur or 'nai'}</b>",
              "Je domain Auto te ashbe na likho 🚫"]), keyboard=KEYBOARD)
    elif text in ("📏 Mail Length", "/length"):
        cur = get_setting(chat_id, "mail_length", "")
        inline = [[{"text": ("✅ " if cur == v else "") + label,
                    "callback_data": f"len:{v}"}
                   for v, label in (("short", "📏 Short"), ("", "📏 Normal"), ("long", "📏 Long"))]]
        send(chat_id, premium_card("📏💎", "Mail Length Premium",
             ["Username koto boro hobe select koro 📏"]), inline=inline)
    elif text in ("🔢 Number Mail", "/nummail"):
        cur = get_setting(chat_id, "num_start", 0)
        set_setting(chat_id, "num_start", 0 if cur else 1)
        send(chat_id, premium_card("🔢💎", "Number Mail Premium",
             [f"Number Start ekhon: <b>{'OFF' if cur else 'ON'}</b>",
              "ON thakle mail number diye shuru hobe"]), keyboard=KEYBOARD)
    elif text in ("♻️ Recycle Mail", "/recycle"):
        with db_lock:
            row = db.execute(
                "SELECT email FROM inboxes WHERE chat_id=? ORDER BY created ASC LIMIT 1",
                (chat_id,)).fetchone()
        if not row:
            send(chat_id, premium_card("♻️💎", "Recycle Mail Premium",
                 ["Purono mail nai ♻️"]), keyboard=KEYBOARD)
        else:
            email = row[0]
            touch(email)
            try:
                delete_inbox(email)
            except Exception:
                pass
            inline = [[{"text": f"📋 Copy: {email}", "copy_text": {"text": email}}]]
            send(chat_id, premium_card("♻️👑", "Recycle Mail Premium",
                 ["♻️ Purono mail fresh kore dilam:",
                  f"👉📧 <code>{html.escape(email)}</code> 👈", expiry_text(email)]),
                 inline=inline)
    elif text in ("🗂️ Service History", "/services2"):
        with db_lock:
            rows = db.execute(
                "SELECT service, COUNT(*) FROM codes WHERE chat_id=? "
                "GROUP BY service ORDER BY COUNT(*) DESC LIMIT 15", (chat_id,)).fetchall()
        lines = [f"✨ {html.escape(svc or 'Unknown')}: 🔑 {n} code" for svc, n in rows] or ["Code nai"]
        send(chat_id, premium_card("🗂️💎", "Service History Premium", lines),
             keyboard=KEYBOARD)
    elif text in ("📨 Code Email", "/codeemail"):
        PENDING[chat_id] = "codeemail"
        cur = get_setting(chat_id, "real_email", "")
        send(chat_id, premium_card("📨💎", "Code Email Premium",
             [f"Ekhon email: <b>{cur or 'nai'}</b>",
              "Tomar asol email likho 📨",
              "Code card e email e pathanor button ashbe"]), keyboard=KEYBOARD)
    elif text in ("🎂 Birthday", "/birthday"):
        PENDING[chat_id] = "birthday"
        cur = get_setting(chat_id, "birthday", "")
        send(chat_id, premium_card("🎂💎", "Birthday Premium",
             [f"Ekhon birthday: <b>{cur or 'nai'}</b>",
              "Jonmodin likho 🎂 Example: <code>15-08</code>",
              "Oi din bonus mail paba 🎁"]), keyboard=KEYBOARD)
    elif text in ("🔥 Streak", "/streak"):
        send(chat_id, premium_card("🔥💎", "Streak Premium",
             [f"🔥 Tomar streak: {get_setting(chat_id, 'streak', 0)} din",
              "Prottek din /start dile streak barbe",
              "7 din hole 🎁 5 ta bonus mail"]), keyboard=KEYBOARD)
    elif text in ("🏅 Achievement", "/achieve"):
        with db_lock:
            mails = db.execute("SELECT COUNT(*) FROM inboxes WHERE chat_id=?", (chat_id,)).fetchone()[0]
            codes = db.execute("SELECT COUNT(*) FROM codes WHERE chat_id=?", (chat_id,)).fetchone()[0]
        badges = [(mails >= 10, "📧 First 10 Mail"), (mails >= 100, "📦 100 Mail"),
                  (mails >= 500, "👑 500 Mail"), (codes >= 10, "🔑 First 10 Code"),
                  (codes >= 100, "💎 100 Code"), (codes >= 500, "🏆 500 Code")]
        lines = [f"{'✅' if ok else '🔒'} {label}" for ok, label in badges]
        send(chat_id, premium_card("🏅💎", "Achievement Premium", lines), keyboard=KEYBOARD)
    elif text in ("📸 Profile Card", "/profile"):
        with db_lock:
            urow = db.execute("SELECT name, joined FROM users WHERE chat_id=?", (chat_id,)).fetchone()
            mails = db.execute("SELECT COUNT(*) FROM inboxes WHERE chat_id=?", (chat_id,)).fetchone()[0]
            codes = db.execute("SELECT COUNT(*) FROM codes WHERE chat_id=?", (chat_id,)).fetchone()[0]
        joined = datetime.fromtimestamp(urow[1], DHAKA).strftime("%d %b %Y") if urow else "-"
        send(chat_id, premium_card("📸👑", "Profile Card Premium",
             [f"👤 Name: {html.escape(urow[0] or 'User') if urow else 'User'}",
              f"🆔 ID: <code>{chat_id}</code>",
              f"🏅 Level: {vip_level(codes)}",
              f"📧 Mail: {mails} · 🔑 Code: {codes}",
              f"💎 Points: {get_setting(chat_id, 'points', 0)}",
              f"🔥 Streak: {get_setting(chat_id, 'streak', 0)} din",
              f"📅 Joined: {joined}"]), keyboard=KEYBOARD)
    elif text in ("🎁 Promo Code", "/promo"):
        PENDING[chat_id] = "promo"
        send(chat_id, premium_card("🎁💎", "Promo Code Premium",
             ["Promo code likho 🎁"]), keyboard=KEYBOARD)
    elif text in ("💎 Points", "/points"):
        pts = get_setting(chat_id, "points", 0)
        inline = [[{"text": "💎 100 Point = 5 Mail Redeem", "callback_data": "points:redeem"}]] if pts >= 100 else None
        send(chat_id, premium_card("💎👑", "Points Premium",
             [f"💎 Tomar points: {pts}",
              "🔑 Prottek code e +10 point",
              "100 point hole 5 ta bonus mail"]), keyboard=KEYBOARD, inline=inline)
    elif text in ("🎲 Dice Game", "/dice"):
        today = datetime.now(DHAKA).strftime("%Y-%m-%d")
        if get_setting(chat_id, "dice_day", "") != today:
            set_setting(chat_id, "dice_day", today)
            set_setting(chat_id, "dice_count", 0)
        count = get_setting(chat_id, "dice_count", 0)
        if count >= 5:
            send(chat_id, premium_card("🎲💎", "Dice Game Premium",
                 ["Ajker 5 bar khela shesh ✅ Kal abar 🎲"]), keyboard=KEYBOARD)
        else:
            set_setting(chat_id, "dice_count", count + 1)
            roll = random.randint(1, 6)
            if roll == 6:
                send(chat_id, premium_card("🎲🎉", "Dice Game Premium",
                     [f"🎲 Dice: {roll} — Jitecho! 🎉", "Bonus: 📦 3 ta mail 👇"]))
                give_mails(chat_id, 3)
            else:
                send(chat_id, premium_card("🎲💎", "Dice Game Premium",
                     [f"🎲 Dice: {roll}", "6 ashle 3 ta bonus mail",
                      f"Ajke baki: {4 - count} bar"]), keyboard=KEYBOARD)
    elif text in ("🪙 Coin Flip", "/coin"):
        PENDING[chat_id] = "coin"
        send(chat_id, premium_card("🪙💎", "Coin Flip Premium",
             ["Head na Tail? Likho: <code>head</code> / <code>tail</code>"]),
             keyboard=KEYBOARD)
    elif text in ("💌 Daily Quote", "/quote"):
        quotes = ["💪 Chesta korlei sofol hoba", "🌟 Ajker din tai shera din",
                  "👑 Dhoirjo dhoro, fol ashbei", "🚀 Chhoto step, boro joy",
                  "💎 Nijer upor bissas rakho", "🔥 Hara mano na, egiye jao"]
        send(chat_id, premium_card("💌👑", "Daily Quote Premium",
             [random.choice(quotes)]), keyboard=KEYBOARD)
    elif text in ("🌐 Domain", "/domain"):
        domain_menu(chat_id)
    elif text in ("🗂 My Mails", "/mails"):
        mails = my_mails(chat_id)
        if not mails:
            send(chat_id, premium_card("🗂💎", "My Mails Premium",
                 ["Ekhono kono mail nao nai", "📧 New Mail chapo"]), keyboard=KEYBOARD)
        else:
            inline = []
            for e in mails:
                inline.append([{"text": f"📧 {e}", "callback_data": f"use:{e}"},
                               {"text": "⭐", "callback_data": f"fav:{e}"}])
            send(chat_id, "💎🗂 𝗠𝘆 𝗠𝗮𝗶𝗹𝘀 𝗣𝗿𝗲𝗺𝗶𝘂𝗺 🗂💎\n━━━━━━━━━━━━━━\n👇 Jeta use korba tap koro:",
                 inline=inline)
    elif "@" in text and "." in text.split("@")[-1]:
        # user typed/pasted an address: watch it
        email = text.split()[0].strip().lower()
        save_inbox(chat_id, email)
        send(chat_id, "👀📧 𝗠𝗮𝗶𝗹 𝗪𝗮𝘁𝗰𝗵 𝗢𝗻 📧👀\n━━━━━━━━━━━━━━\n"
                      f"👉📧 <code>{html.escape(email)}</code> 👈\n"
                      "🔑 Code ashle premium card e auto ashbe", keyboard=KEYBOARD)
        check_inbox(chat_id, email)
    else:
        send(chat_id, WELCOME, keyboard=KEYBOARD)


def handle_pending(chat_id, action, text):
    if action == "custom":
        username = re.sub(r"[^a-z0-9._-]", "", text.lower().split("@")[0])
        if len(username) < 3:
            send(chat_id, premium_card("✏️⚠️", "Custom Mail Premium",
                 ["Username kompokkhe 3 character hote hobe"]), keyboard=KEYBOARD)
            return
        domain = get_domain(chat_id)
        if domain == "auto":
            domain = random.choice(active_domains())
        email = f"{username}@{domain}"
        save_inbox(chat_id, email)
        inline = [[{"text": f"📋 Copy: {email}", "copy_text": {"text": email}}]]
        send(chat_id, premium_card("✏️👑", "Custom Mail Premium",
             [f"👉📧 <code>{html.escape(email)}</code> 👈",
              f"⏰ 𝗔𝗰𝘁𝗶𝘃𝗲: {ACTIVE_MINUTES} min",
              "🔑 Code ashle premium card ashbe"]), inline=inline)
        check_inbox(chat_id, email)
    elif action == "broadcast" and is_admin(chat_id):
        with db_lock:
            rows = db.execute("SELECT chat_id FROM users WHERE banned=0").fetchall()
        sent = 0
        for (cid,) in rows:
            send(cid, premium_card("📢👑", "Announcement Premium", [html.escape(text)]))
            sent += 1
        send(chat_id, premium_card("📢✅", "Broadcast Done",
             [f"👥 {sent} jon user ke pathano hoyeche"]), keyboard=KEYBOARD)
    elif action in ("ban", "unban") and is_admin(chat_id):
        try:
            target = int(re.search(r"\d+", text).group())
        except Exception:
            send(chat_id, premium_card("👑⚠️", "Admin Premium",
                 ["User ID number likho"]), keyboard=KEYBOARD)
            return
        with db_lock:
            db.execute("UPDATE users SET banned=? WHERE chat_id=?",
                       (1 if action == "ban" else 0, target))
            db.commit()
        send(chat_id, premium_card("👑✅", "Admin Premium",
             [f"{'🚫 Banned' if action == 'ban' else '✅ Unbanned'}: {target}"]),
             keyboard=KEYBOARD)
    elif action == "searchcode":
        q = text.lower().strip()
        with db_lock:
            rows = db.execute(
                "SELECT code, service, email, at FROM codes WHERE chat_id=? AND "
                "(LOWER(service) LIKE ? OR code LIKE ?) ORDER BY at DESC LIMIT 15",
                (chat_id, f"%{q}%", f"%{q}%")).fetchall()
        if not rows:
            send(chat_id, premium_card("🔍💎", "Search Code Premium",
                 [f"'{html.escape(text)}' diye kono code pelam na"]),
                 keyboard=KEYBOARD)
            return
        lines = []
        for code, service, email, at in rows:
            t = datetime.fromtimestamp(at, DHAKA).strftime("%d %b %I:%M %p")
            lines.append(f"🔑 <code>{code}</code> — {html.escape(service or '')} ({t})")
            lines.append(f"   📧 <code>{html.escape(email)}</code>")
        send(chat_id, premium_card("🔍👑", "Search Result Premium", lines),
             keyboard=KEYBOARD)
    elif action == "note":
        email = get_active(chat_id)
        with db_lock:
            db.execute("INSERT OR REPLACE INTO notes VALUES(?,?)", (email, text[:100]))
            db.commit()
        send(chat_id, premium_card("🏷️✅", "Note Saved Premium",
             [f"👉📧 <code>{html.escape(email or '')}</code> 👈",
              f"🏷️ Note: {html.escape(text[:100])}"]), keyboard=KEYBOARD)
    elif action == "pin_set":
        pin = re.sub(r"\D", "", text)
        if len(pin) < 4:
            send(chat_id, premium_card("🔐⚠️", "PIN Lock Premium",
                 ["PIN kompokkhe 4 digit hote hobe"]), keyboard=KEYBOARD)
            return
        set_setting(chat_id, "pin", pin)
        UNLOCKED.add(chat_id)
        send(chat_id, premium_card("🔐✅", "PIN Set Premium",
             ["PIN set hoye geche 🔒",
              "Bot restart hole PIN diye unlock korte hobe"]), keyboard=KEYBOARD)
    elif action == "forward":
        if text.lower() == "off":
            set_setting(chat_id, "forward_id", "")
            send(chat_id, premium_card("📨✅", "Forward Off Premium",
                 ["Code forward bondho kore dilam"]), keyboard=KEYBOARD)
        else:
            fid = re.sub(r"\D", "", text)
            set_setting(chat_id, "forward_id", fid)
            send(chat_id, premium_card("📨✅", "Forward Set Premium",
                 [f"Code ekhon <b>{fid}</b> ID teo forward hobe"]), keyboard=KEYBOARD)
    elif action == "filter":
        val = "" if text.lower() == "all" else text.strip()
        set_setting(chat_id, "filter_service", val)
        send(chat_id, premium_card("🎯✅", "Filter Set Premium",
             [f"Ekhon alert ashbe: <b>{val or 'sob service'}</b>"]), keyboard=KEYBOARD)
    elif action == "support":
        if feature_on("word_filter") and any(
                w in text.lower() for w in ("spam", "scam", "hack", "password dao")):
            send(chat_id, premium_card("🚫💎", "Word Filter Premium",
                 ["Ei dhoroner message pathano jabe na 🚫"]), keyboard=KEYBOARD)
            return
        if ADMIN_ID:
            inline = None
            if feature_on("template_reply"):
                inline = [
                    [{"text": "📋 Dhonnobad, dekhtesi", "callback_data": f"tpl:{chat_id}:1"},
                     {"text": "📋 Ektu opekkha koro", "callback_data": f"tpl:{chat_id}:2"}],
                    [{"text": "📋 Somossa thik hoyeche", "callback_data": f"tpl:{chat_id}:3"},
                     {"text": "📋 Screenshot pathao", "callback_data": f"tpl:{chat_id}:4"}],
                ]
            send(int(ADMIN_ID), premium_card("💬👑", "Support Message Premium",
                 [f"👤 User ID: <code>{chat_id}</code>",
                  f"💬 {html.escape(text[:1000])}"]), inline=inline)
            send(chat_id, premium_card("💬✅", "Support Sent Premium",
                 ["Tomar message admin ke pathiye dilam ✅"]), keyboard=KEYBOARD)
        else:
            send(chat_id, premium_card("💬⚠️", "Support Premium",
                 ["Admin ID set kora nai"]), keyboard=KEYBOARD)
    elif action == "gift":
        try:
            target = int(re.search(r"\d+", text).group())
        except Exception:
            send(chat_id, premium_card("🎁⚠️", "Gift Mail Premium",
                 ["Sothik Telegram ID number likho"]), keyboard=KEYBOARD)
            return
        ensure_user(target)
        send(target, premium_card("🎁👑", "Gift Mail Premium",
             ["🎉 Keu tomake ekta premium mail gift koreche! 👇"]))
        give_mails(target, 1)
        send(chat_id, premium_card("🎁✅", "Gift Sent Premium",
             [f"✅ {target} ke mail gift pathano hoyeche"]), keyboard=KEYBOARD)
    elif action == "domtest":
        domain = text.strip().lower().split("@")[-1]
        t0 = time.time()
        try:
            fetch_messages(f"test12345@{domain}", limit=1)
            ms = int((time.time() - t0) * 1000)
            send(chat_id, premium_card("🧪✅", "Domain Test Premium",
                 [f"🌐 Domain: <b>{html.escape(domain)}</b>",
                  "✅ Kaj kore! Inbox check OK",
                  f"⚡ Speed: {ms} ms"]), keyboard=KEYBOARD)
        except Exception as e:
            send(chat_id, premium_card("🧪❌", "Domain Test Premium",
                 [f"🌐 Domain: <b>{html.escape(domain)}</b>",
                  "❌ Kaj kore na / slow",
                  f"Error: {html.escape(str(e)[:80])}"]), keyboard=KEYBOARD)
    elif action == "schedule":
        if text.lower() == "off":
            set_setting(chat_id, "sched_time", "")
            send(chat_id, premium_card("⏰✅", "Schedule Off Premium",
                 ["Scheduled bulk bondho kore dilam"]), keyboard=KEYBOARD)
        else:
            m = re.match(r"(\d{1,2}):(\d{2})\s+(\d+)", text.strip())
            if not m:
                send(chat_id, premium_card("⏰⚠️", "Schedule Bulk Premium",
                     ["Format: <code>21:30 10</code>"]), keyboard=KEYBOARD)
                return
            hh, mm, cnt = int(m.group(1)), int(m.group(2)), min(int(m.group(3)), 100)
            set_setting(chat_id, "sched_time", f"{hh:02d}:{mm:02d}")
            set_setting(chat_id, "sched_count", cnt)
            send(chat_id, premium_card("⏰✅", "Schedule Set Premium",
                 [f"👉 Prottek din <b>{hh:02d}:{mm:02d}</b> e 📦 {cnt} mail ashbe 👈"]),
                 keyboard=KEYBOARD)
    elif action == "target":
        try:
            n = int(re.search(r"\d+", text).group())
        except Exception:
            send(chat_id, premium_card("🎯⚠️", "Daily Target Premium",
                 ["Number likho, example: 20"]), keyboard=KEYBOARD)
            return
        set_setting(chat_id, "daily_target", n)
        send(chat_id, premium_card("🎯✅", "Target Set Premium",
             [f"👉 Daily target: 🔑 <b>{n} code</b> 👈",
              "Puron hole celebration message ashbe 🎉"]), keyboard=KEYBOARD)
    elif action == "notice" and is_admin(chat_id):
        set_state("notice", "" if text.lower() == "off" else text[:200])
        send(chat_id, premium_card("👑📢", "Admin Notice Premium",
             ["Notice set hoye geche ✅" if text.lower() != "off" else "Notice off ✅"]),
             keyboard=KEYBOARD)
    elif action == "team":
        try:
            member = int(re.search(r"\d+", text).group())
        except Exception:
            send(chat_id, premium_card("👥⚠️", "Team Mode Premium",
                 ["Sothik Telegram ID likho"]), keyboard=KEYBOARD)
            return
        ensure_user(member)
        with db_lock:
            db.execute("INSERT OR IGNORE INTO team VALUES(?,?)", (chat_id, member))
            db.commit()
        send(member, premium_card("👥👑", "Team Mode Premium",
             ["🎉 Tomake ekta team e add kora hoyeche!",
              "Ekhon theke team er code gula tumi o paba 🔑"]))
        send(chat_id, premium_card("👥✅", "Team Added Premium",
             [f"✅ {member} team e add hoyeche"]), keyboard=KEYBOARD)
    elif action == "weekschedule":
        if text.lower() == "off":
            set_setting(chat_id, "sched_days", "")
            send(chat_id, premium_card("📦✅", "Weekly Schedule Premium",
                 ["Weekly schedule bondho kore dilam"]), keyboard=KEYBOARD)
        else:
            m = re.match(r"([A-Za-z, ]+?)\s+(\d{1,2}):(\d{2})\s+(\d+)", text.strip())
            if not m:
                send(chat_id, premium_card("📦⚠️", "Weekly Schedule Premium",
                     ["Format: <code>Mon Wed Fri 21:30 10</code>"]), keyboard=KEYBOARD)
                return
            days = ",".join(d.strip().title()[:3] for d in re.split(r"[ ,]+", m.group(1)) if d.strip())
            set_setting(chat_id, "sched_days", days)
            set_setting(chat_id, "sched_time", f"{int(m.group(2)):02d}:{m.group(3)}")
            set_setting(chat_id, "sched_count", min(int(m.group(4)), 100))
            send(chat_id, premium_card("📦✅", "Weekly Schedule Premium",
                 [f"👉 {days} · {m.group(2)}:{m.group(3)} · 📦 {m.group(4)} mail 👈"]),
                 keyboard=KEYBOARD)
    elif action == "favdomain":
        set_setting(chat_id, "fav_domains", text.strip().lower())
        send(chat_id, premium_card("🏷️✅", "Fav Domain Premium",
             [f"👉 Favorite: {html.escape(text.strip())} 👈"]), keyboard=KEYBOARD)
    elif action == "blockdomain":
        set_setting(chat_id, "blocked_domains", text.strip().lower())
        send(chat_id, premium_card("🚫✅", "Block Domain Premium",
             [f"👉 Blocked: {html.escape(text.strip())} 👈"]), keyboard=KEYBOARD)
    elif action == "codeemail":
        set_setting(chat_id, "real_email", text.strip())
        send(chat_id, premium_card("📨✅", "Code Email Premium",
             [f"👉 Email set: {html.escape(text.strip())} 👈"]), keyboard=KEYBOARD)
    elif action == "birthday":
        m = re.match(r"(\d{1,2})-(\d{1,2})", text.strip())
        if not m:
            send(chat_id, premium_card("🎂⚠️", "Birthday Premium",
                 ["Format: <code>15-08</code>"]), keyboard=KEYBOARD)
            return
        set_setting(chat_id, "birthday", f"{int(m.group(1)):02d}-{int(m.group(2)):02d}")
        send(chat_id, premium_card("🎂✅", "Birthday Premium",
             ["🎂 Birthday set hoye geche, oi din bonus paba 🎁"]), keyboard=KEYBOARD)
    elif action == "promo":
        code_in = text.strip().upper()
        with db_lock:
            row = db.execute("SELECT bonus, used_by FROM promo WHERE code=?", (code_in,)).fetchone()
        if not row:
            send(chat_id, premium_card("🎁⚠️", "Promo Code Premium",
                 ["Promo code thik nai ❌"]), keyboard=KEYBOARD)
        elif str(chat_id) in (row[1] or "").split(","):
            send(chat_id, premium_card("🎁⚠️", "Promo Code Premium",
                 ["Ei promo tumi agei use korecho ✅"]), keyboard=KEYBOARD)
        else:
            with db_lock:
                db.execute("UPDATE promo SET used_by=? WHERE code=?",
                           ((row[1] + "," if row[1] else "") + str(chat_id), code_in))
                db.commit()
            send(chat_id, premium_card("🎁🎉", "Promo Code Premium",
                 [f"🎉 Promo kaj koreche! Bonus: 📦 {row[0]} mail 👇"]))
            give_mails(chat_id, row[0])
    elif action == "coin":
        guess = text.strip().lower()
        result = random.choice(["head", "tail"])
        if guess == result:
            send(chat_id, premium_card("🪙🎉", "Coin Flip Premium",
                 [f"🪙 {result.title()}! Jitecho 🎉", "Bonus: 📦 2 ta mail 👇"]))
            give_mails(chat_id, 2)
        else:
            send(chat_id, premium_card("🪙💎", "Coin Flip Premium",
                 [f"🪙 {result.title()} esheche", "Abar try koro 🪙"]), keyboard=KEYBOARD)
    elif action == "promo_create" and is_admin(chat_id):
        m = re.match(r"(\S+)\s+(\d+)", text.strip())
        if not m:
            send(chat_id, premium_card("🎁⚠️", "Promo Create Premium",
                 ["Format: <code>EID2026 10</code>"]), keyboard=KEYBOARD)
            return
        with db_lock:
            db.execute("INSERT OR REPLACE INTO promo(code,bonus) VALUES(?,?)",
                       (m.group(1).upper(), int(m.group(2))))
            db.commit()
        send(chat_id, premium_card("🎁✅", "Promo Create Premium",
             [f"👉 Promo: <code>{m.group(1).upper()}</code> = {m.group(2)} mail 👈"]),
             keyboard=KEYBOARD)
    elif action == "sched_broadcast" and is_admin(chat_id):
        m = re.match(r"(\d{1,2}):(\d{2})\s+(.+)", text.strip(), re.S)
        if not m:
            send(chat_id, premium_card("📢⚠️", "Sched Broadcast Premium",
                 ["Format: <code>21:30 Tomar message</code>"]), keyboard=KEYBOARD)
            return
        set_state("sched_broadcast", f"{int(m.group(1)):02d}:{m.group(2)}|{m.group(3)}")
        send(chat_id, premium_card("📢✅", "Sched Broadcast Premium",
             [f"👉 {m.group(1)}:{m.group(2)} e broadcast jabe 👈"]), keyboard=KEYBOARD)
    elif action == "countdown" and is_admin(chat_id):
        m = re.match(r"(.+?)\s+(\d{4}-\d{2}-\d{2})", text.strip())
        if not m:
            send(chat_id, premium_card("📅⚠️", "Countdown Premium",
                 ["Format: <code>Eid 2026-03-20</code>"]), keyboard=KEYBOARD)
            return
        set_state("countdown", f"{m.group(1)}|{m.group(2)}")
        send(chat_id, premium_card("📅✅", "Countdown Premium",
             [f"👉 {html.escape(m.group(1))}: {m.group(2)} 👈"]), keyboard=KEYBOARD)
    elif action == "domsearch":
        q = text.lower().strip()
        matches = [d for d in active_domains() if q in d][:14]
        if not matches:
            send(chat_id, premium_card("🌐🔍", "Domain Search Premium",
                 [f"'{html.escape(q)}' diye kono domain pelam na"]), keyboard=KEYBOARD)
            return
        inline = [[{"text": d, "callback_data": f"dom:{d}"}] for d in matches]
        send(chat_id, premium_card("🌐🔍", "Domain Search Premium",
             [f"🔍 {len(matches)} ta domain pelam", "👇 Select koro"]), inline=inline)


def handle_callback(cb):
    chat_id = cb["message"]["chat"]["id"]
    data = cb.get("data", "")
    if not data.startswith("adm:toggle:"):
        try:
            tg("answerCallbackQuery", callback_query_id=cb["id"])
        except Exception:
            pass
    if data == "cancel":
        PENDING.pop(chat_id, None)
        send(chat_id, premium_card("❌💎", "Cancel Premium",
             ["Thik ache, cancel kore dilam ✅",
              "👇 Menu theke abar select koro"]), keyboard=KEYBOARD)
    elif data.startswith("len:"):
        set_setting(chat_id, "mail_length", data[4:])
        send(chat_id, premium_card("📏✅", "Mail Length Premium",
             [f"👉 Length: {data[4:] or 'normal'} 👈"]), keyboard=KEYBOARD)
    elif data == "points:redeem":
        pts = get_setting(chat_id, "points", 0)
        if pts >= 100:
            set_setting(chat_id, "points", pts - 100)
            send(chat_id, premium_card("💎🎉", "Points Redeem Premium",
                 ["💎 100 point diye 5 ta mail nile 👇"]))
            give_mails(chat_id, 5)
    elif data.startswith("theme:"):
        theme = data[6:]
        set_setting(chat_id, "theme", theme)
        send(chat_id, premium_card("🎨✅", "Theme Set Premium",
             [f"👉 Theme: {theme} 👈", "/start dile notun theme dekhba"]),
             keyboard=KEYBOARD)
    elif data.startswith("tag:"):
        color = data[4:]
        set_setting(chat_id, "tag_color", "" if color == "off" else color)
        send(chat_id, premium_card("🌈✅", "Tag Color Set",
             [f"👉 Card color: <b>{color if color != 'off' else 'OFF'}</b> 👈"]),
             keyboard=KEYBOARD)
    elif data.startswith("tpl:") and is_admin(chat_id):
        _, target, num = data.split(":")
        replies = {"1": "Dhonnobad! Tomar somossa ta dekhtesi, ektu opekkha koro 🙏",
                   "2": "Ektu opekkha koro, khub taratari janacchi ⏳",
                   "3": "Somossa thik hoye geche, abar try koro ✅",
                   "4": "Somossar ekta screenshot pathao, dekhe bolchi 📸"}
        send(int(target), premium_card("💬👑", "Admin Reply Premium",
             [replies.get(num, "Dhonnobad!")]))
        send(chat_id, premium_card("📋✅", "Template Reply Premium",
             [f"✅ {target} ke reply pathano hoyeche"]), keyboard=KEYBOARD)
    elif data == "pin:set":
        PENDING[chat_id] = "pin_set"
        send(chat_id, premium_card("🔐💎", "PIN Lock Premium",
             ["Notun PIN likho (kompokkhe 4 digit) 🔐"]), keyboard=KEYBOARD)
    elif data == "pin:remove":
        set_setting(chat_id, "pin", "")
        send(chat_id, premium_card("🔐✅", "PIN Removed Premium",
             ["PIN remove kore dilam"]), keyboard=KEYBOARD)
    elif data.startswith("lang:"):
        lang = data[5:]
        set_setting(chat_id, "lang", lang)
        if lang == "en":
            send(chat_id, premium_card("🌍✅", "Language Set Premium",
                 ["Language set to <b>English</b> 🇬🇧",
                  "Welcome message will be in English now"]), keyboard=KEYBOARD)
        else:
            send(chat_id, premium_card("🌍✅", "Language Set Premium",
                 ["Language <b>Bangla</b> set holo 🇧🇩"]), keyboard=KEYBOARD)
    elif data.startswith("full:"):
        mid = data[5:]
        with db_lock:
            row = db.execute(
                "SELECT email, subject, body FROM mail_cache WHERE mail_id=?",
                (mid,)).fetchone()
        if row:
            email, subject, body = row
            send(chat_id, premium_card("📎👑", "Full Mail Premium",
                 [f"👉📧 <code>{html.escape(email)}</code> 👈",
                  f"📝 <b>{html.escape(subject or '')}</b>",
                  "━━━━━━━━━━━━━━",
                  html.escape((body or "")[:3000])]), keyboard=KEYBOARD)
    elif data.startswith("card:"):
        style = data[5:]
        set_setting(chat_id, "card_style", style)
        send(chat_id, premium_card("🎨✅", "Card Style Set",
             [f"👉 <b>{style}</b> card 👈",
              "Ekhon theke code ei style ei ashbe"]), keyboard=KEYBOARD)
    elif data == "joined":
        if channel_ok(chat_id):
            send(chat_id, WELCOME, keyboard=KEYBOARD)
        else:
            join_card(chat_id)
    elif data == "domsearch":
        PENDING[chat_id] = "domsearch"
        send(chat_id, premium_card("🌐🔍", "Domain Search Premium",
             ["Domain er naam likho 🔍", "Example: <code>mail</code>"]),
             keyboard=KEYBOARD)
    elif data.startswith("style:"):
        style = data[6:]
        set_setting(chat_id, "style", style)
        send(chat_id, premium_card("🎲✅", "Name Style Set",
             [f"👉 <b>{style}</b> 👈",
              f"Example: <code>{make_username(style)}@domain</code>"]),
             keyboard=KEYBOARD)
    elif data.startswith("check:"):
        secs = int(data[6:])
        set_setting(chat_id, "check_secs", secs)
        send(chat_id, premium_card("⏱✅", "Check Time Set",
             [f"👉 <b>{secs} second</b> por por inbox check hobe 👈"]),
             keyboard=KEYBOARD)
    elif data.startswith("fav:"):
        email = data[4:]
        with db_lock:
            db.execute("INSERT OR IGNORE INTO favorites VALUES(?,?)", (chat_id, email))
            db.commit()
        send(chat_id, premium_card("⭐✅", "Favorite Added",
             [f"👉📧 <code>{html.escape(email)}</code> 👈"]), keyboard=KEYBOARD)
    elif data.startswith("unfav:"):
        email = data[6:]
        with db_lock:
            db.execute("DELETE FROM favorites WHERE chat_id=? AND email=?", (chat_id, email))
            db.commit()
        favorites_card(chat_id)
    elif data.startswith("adm:") and is_admin(chat_id):
        act = data[4:]
        if act == "broadcast":
            PENDING[chat_id] = "broadcast"
            send(chat_id, premium_card("📢👑", "Broadcast Premium",
                 ["Shob user ke ja pathaba likho 📢"]), keyboard=KEYBOARD)
        elif act in ("ban", "unban"):
            PENDING[chat_id] = act
            send(chat_id, premium_card("👑🚫", "Admin Premium",
                 [f"{'Ban' if act == 'ban' else 'Unban'} korte user ID likho"]),
                 keyboard=KEYBOARD)
        elif act == "maint":
            set_state("maintenance", "0" if maintenance_on() else "1")
            admin_panel(chat_id)
        elif act == "top":
            top_users_card(chat_id)
        elif act == "backup":
            if feature_on("backup"):
                try:
                    with open(DB_PATH, "rb") as f:
                        send_document(chat_id, "bot_backup.db", f.read(),
                                      "💾👑 Backup Premium — bot database")
                except Exception as e:
                    send(chat_id, premium_card("💾⚠️", "Backup Premium",
                         [f"Backup hoyni: {html.escape(str(e)[:80])}"]), keyboard=KEYBOARD)
        elif act == "chart" and feature_on("admin_chart"):
            lines = []
            for d in range(6, -1, -1):
                start = time.time() - (d + 1) * 86400
                end = time.time() - d * 86400
                with db_lock:
                    m = db.execute("SELECT COUNT(*) FROM inboxes WHERE created>? AND created<=?",
                                   (start, end)).fetchone()[0]
                    c = db.execute("SELECT COUNT(*) FROM codes WHERE at>? AND at<=?",
                                   (start, end)).fetchone()[0]
                day = datetime.fromtimestamp(end, DHAKA).strftime("%d %b")
                bar = "█" * min(20, m)
                lines.append(f"{day}: 📧{m} 🔑{c} {bar}")
            send(chat_id, premium_card("📈👑", "Admin Chart Premium", lines),
                 keyboard=KEYBOARD)
        elif act == "users" and feature_on("user_list"):
            with db_lock:
                rows = db.execute(
                    "SELECT chat_id, name, banned FROM users ORDER BY joined DESC LIMIT 30"
                ).fetchall()
            lines = [f"{'🚫' if b else '👤'} {html.escape(name or 'User')} — <code>{cid}</code>"
                     for cid, name, b in rows] or ["User nai"]
            send(chat_id, premium_card("👥👑", "User List Premium", lines),
                 keyboard=KEYBOARD)
        elif act == "notice":
            PENDING[chat_id] = "notice"
            send(chat_id, premium_card("👑📢", "Admin Notice Premium",
                 ["Welcome message er upore je notice dekhabe likho 📢",
                  "Bondho korte: <code>off</code>"]), keyboard=KEYBOARD)
        elif act == "promo":
            PENDING[chat_id] = "promo_create"
            send(chat_id, premium_card("🎁👑", "Promo Create Premium",
                 ["Promo code + koyta mail likho 🎁",
                  "Example: <code>EID2026 10</code>"]), keyboard=KEYBOARD)
        elif act == "schedb":
            PENDING[chat_id] = "sched_broadcast"
            send(chat_id, premium_card("📢👑", "Sched Broadcast Premium",
                 ["Time + message likho 📢",
                  "Example: <code>21:30 Kal special offer!</code>"]), keyboard=KEYBOARD)
        elif act == "countdown":
            PENDING[chat_id] = "countdown"
            send(chat_id, premium_card("📅👑", "Countdown Premium",
                 ["Event naam + date likho 📅",
                  "Example: <code>Eid 2026-03-20</code>"]), keyboard=KEYBOARD)
        elif act == "hourly" and feature_on("hourly_chart"):
            lines = []
            for h in range(23, -1, -1):
                start = time.time() - (h + 1) * 3600
                end = time.time() - h * 3600
                with db_lock:
                    c = db.execute("SELECT COUNT(*) FROM codes WHERE at>? AND at<=?",
                                   (start, end)).fetchone()[0]
                label = datetime.fromtimestamp(end, DHAKA).strftime("%I %p")
                lines.append(f"{label}: 🔑{c} {'█' * min(20, c)}")
            send(chat_id, premium_card("📊👑", "Hourly Chart Premium", lines[-12:]),
                 keyboard=KEYBOARD)
        elif act == "botlock":
            with db_lock:
                row = db.execute("SELECT value FROM state WHERE key='bot_lock'").fetchone()
            new_val = "0" if row and row[0] == "1" else "1"
            set_state("bot_lock", new_val)
            send(chat_id, premium_card("🔒👑", "Bot Lock Premium",
                 [f"Bot Lock ekhon: <b>{'ON 🔒 shudhu admin' if new_val == '1' else 'OFF sobai parbe'}</b>"]),
                 keyboard=KEYBOARD)
        elif act == "cleandb" and feature_on("clean_db"):
            cutoff = time.time() - 30 * 86400
            with db_lock:
                n1 = db.execute("DELETE FROM codes WHERE at<?", (cutoff,)).rowcount
                n2 = db.execute("DELETE FROM mail_cache WHERE at<?", (cutoff,)).rowcount
                db.commit()
            send(chat_id, premium_card("🧹👑", "Clean Database Premium",
                 [f"🧹 Purono code clean: {n1} ta",
                  f"🧹 Purono mail cache clean: {n2} ta"]), keyboard=KEYBOARD)
        elif act == "resetswitch":
            with db_lock:
                db.execute("DELETE FROM state WHERE key LIKE 'feature:%'")
                db.commit()
            try:
                tg("editMessageReplyMarkup", chat_id=chat_id,
                   message_id=cb["message"]["message_id"],
                   reply_markup={"inline_keyboard": admin_inline()})
            except Exception:
                admin_panel(chat_id)
            send(chat_id, premium_card("🔄👑", "Switch Reset Premium",
                 ["Shob switch default hoye geche ✅",
                  "ON: 📧 New Mail · 📦 Bulk · 🌐 Domain · 📥 Inbox/Refresh · 🗂 My Mails",
                  "Baki shob OFF — nije ON kore nio"]), keyboard=KEYBOARD)
        elif act == "noop":
            pass
        elif act.startswith("toggle:"):
            key = act.split(":", 1)[1]
            new_on = not feature_on(key)
            set_state(f"feature:{key}", "1" if new_on else "0")
            label = dict(FEATURES).get(key, key)
            try:
                tg("answerCallbackQuery", callback_query_id=cb["id"],
                   text=f"{label}: {'ON' if new_on else 'OFF'} holo",
                   show_alert=False)
            except Exception:
                pass
            try:
                tg("editMessageReplyMarkup", chat_id=chat_id,
                   message_id=cb["message"]["message_id"],
                   reply_markup={"inline_keyboard": admin_inline()})
            except Exception:
                admin_panel(chat_id)
    elif data.startswith("bulk:"):
        give_mails(chat_id, max(1, min(int(data[5:]), 100)))
    elif data == "refresh":
        inbox_view(chat_id)
    elif data.startswith("del:"):
        target = data[4:]
        if target == "no":
            send(chat_id, premium_card("🗑✅", "Delete Cancel Premium",
                 ["Thik ache, delete kori nai ✅"]), keyboard=KEYBOARD)
        else:
            try:
                res = delete_inbox(target)
                n = res.get("deleted", 0) if isinstance(res, dict) else 0
                send(chat_id, "✅🗑 𝗗𝗲𝗹𝗲𝘁𝗲 𝗗𝗼𝗻𝗲 🗑✅\n━━━━━━━━━━━━━━\n"
                              f"👉📧 <code>{html.escape(target)}</code> 👈\n"
                              f"🧹 {n} ta message muche geche, inbox ekhon khali.",
                     keyboard=KEYBOARD)
            except Exception as e:
                send(chat_id, premium_card("🗑⚠️", "Delete Premium",
                     ["Delete hoyni, abar try koro"]), keyboard=KEYBOARD)
    elif data.startswith("dompage:"):
        arg = data.split(":", 1)[1]
        if arg != "same":
            domain_menu(chat_id, int(arg))
    elif data.startswith("dom:"):
        domain = data[4:].strip().lower()
        PENDING.pop(chat_id, None)
        set_domain(chat_id, domain)
        label = "🤖 Auto (random domain)" if domain == "auto" else f"🌐 {domain}"
        send(chat_id, "✅🌐 𝗗𝗼𝗺𝗮𝗶𝗻 𝗦𝗲𝘁 🌐✅\n━━━━━━━━━━━━━━\n"
                      f"👉 <b>{html.escape(label)}</b> 👈\n"
                      "Ekhon New Mail / Bulk e ei domain ei mail ashbe.",
             keyboard=KEYBOARD)
    elif data.startswith("use:"):
        email = data[4:]
        save_inbox(chat_id, email)
        send(chat_id, "✅📧 𝗔𝗰𝘁𝗶𝘃𝗲 𝗠𝗮𝗶𝗹 📧✅\n━━━━━━━━━━━━━━\n"
                      f"👉📧 <code>{html.escape(email)}</code> 👈\n"
                      "🔑 Code ashle premium card e auto ashbe", keyboard=KEYBOARD)
        check_inbox(chat_id, email)


def daily_report_loop():
    while True:
        try:
            now = datetime.now(DHAKA)
            today = now.strftime("%Y-%m-%d")
            with db_lock:
                row = db.execute("SELECT value FROM state WHERE key='last_report'").fetchone()
            if (feature_on("daily_report") and ADMIN_ID
                    and now.hour == 23 and now.minute >= 55
                    and (not row or row[0] != today)):
                set_state("last_report", today)
                with db_lock:
                    users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                    mails = db.execute("SELECT COUNT(*) FROM inboxes WHERE created>?",
                                       (time.time() - 86400,)).fetchone()[0]
                    codes = db.execute("SELECT COUNT(*) FROM codes WHERE at>?",
                                       (time.time() - 86400,)).fetchone()[0]
                send(int(ADMIN_ID), premium_card("📅👑", "Daily Report Premium",
                     [f"👥 Mot user: {users} jon",
                      f"📧 Aj mail neoa: {mails} ta",
                      f"🔑 Aj code ashche: {codes} ta"]))
        except Exception as e:
            print("report error:", e)
        time.sleep(60)


_reminded = set()


def reminder_loop():
    while True:
        try:
            if feature_on("mail_reminder"):
                now = time.time()
                with db_lock:
                    rows = db.execute(
                        "SELECT email, chat_id, last_used FROM inboxes "
                        "WHERE last_used>? AND last_used<?",
                        (now - ACTIVE_MINUTES * 60, now - (ACTIVE_MINUTES - 5) * 60)).fetchall()
                for email, chat_id, last_used in rows:
                    key = (email, int(last_used))
                    if key not in _reminded:
                        _reminded.add(key)
                        send(chat_id, premium_card("⏳💎", "Mail Reminder Premium",
                             [f"👉📧 <code>{html.escape(email)}</code> 👈",
                              "⏰ Active time shesh hote 5 min baki!",
                              "⏰ Extend Time chaple aro 60 min barbe"]))
        except Exception as e:
            print("reminder error:", e)
        time.sleep(60)


def extra_loops():
    """Weekly report + domain alert + scheduled bulk + auto extend."""
    while True:
        try:
            now = datetime.now(DHAKA)
            # scheduled bulk
            if feature_on("scheduled_bulk"):
                hhmm = now.strftime("%H:%M")
                with db_lock:
                    rows = db.execute(
                        "SELECT chat_id, sched_count, sched_days FROM settings WHERE sched_time=?",
                        (hhmm,)).fetchall()
                today_name = now.strftime("%a")
                rows = [(cid, cnt) for cid, cnt, days in rows
                        if not days or today_name in days]
                with db_lock:
                    last = db.execute("SELECT value FROM state WHERE key='sched_last'").fetchone()
                stamp = now.strftime("%Y-%m-%d ") + hhmm
                if rows and (not last or last[0] != stamp):
                    set_state("sched_last", stamp)
                    for cid, cnt in rows:
                        send(cid, premium_card("⏰👑", "Scheduled Bulk Premium",
                             [f"⏰ Schedule time hoyeche! 📦 {cnt or 5} mail 👇"]))
                        give_mails(cid, cnt or 5)
            # silent hours summary shokal 7 tay
            if feature_on("silent_hours") and now.hour == 7 and now.minute == 0:
                with db_lock:
                    queued = db.execute(
                        "SELECT id, chat_id, text FROM silent_queue ORDER BY id").fetchall()
                by_user = {}
                for qid, cid, qtext in queued:
                    by_user.setdefault(cid, []).append(qtext)
                for cid, texts in by_user.items():
                    send(cid, premium_card("🌅👑", "Silent Summary Premium",
                         [f"🔕 Raate {len(texts)} ta mail eshechilo 👇"]))
                    for qtext in texts[:10]:
                        send(cid, qtext)
                if queued:
                    with db_lock:
                        db.execute("DELETE FROM silent_queue")
                        db.commit()
            # weekly champion Sunday 21:00 (weekly report er sathe)
            if (feature_on("weekly_champion") and now.weekday() == 6
                    and now.hour == 21 and now.minute == 1):
                stamp = now.strftime("%Y-%W")
                with db_lock:
                    row = db.execute("SELECT value FROM state WHERE key='champ_last'").fetchone()
                if not row or row[0] != stamp:
                    set_state("champ_last", stamp)
                    with db_lock:
                        champ = db.execute(
                            "SELECT chat_id, COUNT(*) AS n FROM codes WHERE at>? "
                            "GROUP BY chat_id ORDER BY n DESC LIMIT 1",
                            (time.time() - 7 * 86400,)).fetchone()
                    if champ:
                        send(champ[0], premium_card("🏆👑", "Weekly Champion Premium",
                             [f"🎉 Tumi ei soptaher champion! 🔑 {champ[1]} code",
                              "Bonus: 📦 10 ta premium mail 👇"]))
                        give_mails(champ[0], 10)
            # birthday bonus
            if feature_on("birthday_bonus") and now.hour == 9 and now.minute == 0:
                stamp = now.strftime("%Y-%m-%d")
                with db_lock:
                    row = db.execute("SELECT value FROM state WHERE key='bday_last'").fetchone()
                if not row or row[0] != stamp:
                    set_state("bday_last", stamp)
                    today_bd = now.strftime("%d-%m")
                    with db_lock:
                        rows = db.execute(
                            "SELECT chat_id FROM settings WHERE birthday=?", (today_bd,)).fetchall()
                    for (cid,) in rows:
                        send(cid, premium_card("🎂🎉", "Birthday Bonus Premium",
                             ["🎂 Shubho Jonmodin! 🎉", "Bonus: 📦 10 ta premium mail 👇"]))
                        give_mails(cid, 10)
            # scheduled broadcast
            if feature_on("sched_broadcast"):
                with db_lock:
                    row = db.execute("SELECT value FROM state WHERE key='sched_broadcast'").fetchone()
                    last = db.execute("SELECT value FROM state WHERE key='schedb_last'").fetchone()
                if row and row[0] and "|" in row[0]:
                    btime, bmsg = row[0].split("|", 1)
                    stamp = now.strftime("%Y-%m-%d ") + btime
                    if now.strftime("%H:%M") == btime and (not last or last[0] != stamp):
                        set_state("schedb_last", stamp)
                        with db_lock:
                            users = db.execute("SELECT chat_id FROM users WHERE banned=0").fetchall()
                        for (cid,) in users:
                            send(cid, premium_card("📢👑", "Announcement Premium",
                                 [html.escape(bmsg)]))
            # monthly champion 1 tarikh raat 9ta
            if (feature_on("monthly_champion") and now.day == 1
                    and now.hour == 21 and now.minute == 0):
                stamp = now.strftime("%Y-%m")
                with db_lock:
                    row = db.execute("SELECT value FROM state WHERE key='mchamp_last'").fetchone()
                if not row or row[0] != stamp:
                    set_state("mchamp_last", stamp)
                    with db_lock:
                        champ = db.execute(
                            "SELECT chat_id, COUNT(*) AS n FROM codes WHERE at>? "
                            "GROUP BY chat_id ORDER BY n DESC LIMIT 1",
                            (time.time() - 30 * 86400,)).fetchone()
                    if champ:
                        send(champ[0], premium_card("🏆👑", "Monthly Champion Premium",
                             [f"🎉 Tumi masher champion! 🔑 {champ[1]} code",
                              "Bonus: 📦 20 ta premium mail 👇"]))
                        give_mails(champ[0], 20)
            # auto backup prottek din raat 11:50
            if (feature_on("auto_backup") and ADMIN_ID and now.hour == 23
                    and now.minute == 50):
                stamp = now.strftime("%Y-%m-%d")
                with db_lock:
                    row = db.execute("SELECT value FROM state WHERE key='backup_last'").fetchone()
                if not row or row[0] != stamp:
                    set_state("backup_last", stamp)
                    try:
                        with open(DB_PATH, "rb") as f:
                            data = f.read()
                        send_document(int(ADMIN_ID), f"backup_{stamp}.db", data,
                                      "💾👑 Auto Backup Premium — bot database")
                    except Exception as e:
                        error_alert("auto backup", e)
            # admin summary prottek raat 11:55
            if (feature_on("admin_summary") and ADMIN_ID and now.hour == 23
                    and now.minute == 55):
                stamp = now.strftime("%Y-%m-%d")
                with db_lock:
                    row = db.execute("SELECT value FROM state WHERE key='summary_last'").fetchone()
                if not row or row[0] != stamp:
                    set_state("summary_last", stamp)
                    with db_lock:
                        users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                        new_users = db.execute("SELECT COUNT(*) FROM users WHERE joined>?",
                                               (time.time() - 86400,)).fetchone()[0]
                        mails = db.execute("SELECT COUNT(*) FROM inboxes WHERE created>?",
                                           (time.time() - 86400,)).fetchone()[0]
                        codes = db.execute("SELECT COUNT(*) FROM codes WHERE at>?",
                                           (time.time() - 86400,)).fetchone()[0]
                    send(int(ADMIN_ID), premium_card("📊👑", "Admin Summary Premium",
                         [f"👥 Mot user: {users} jon (aj notun {new_users})",
                          f"📧 Aj mail: {mails} ta",
                          f"🔑 Aj code: {codes} ta"]))
            # auto extend
            if feature_on("auto_extend"):
                with db_lock:
                    rows = db.execute(
                        "SELECT i.email FROM inboxes i JOIN settings st "
                        "ON st.chat_id=i.chat_id WHERE st.auto_extend=1 "
                        "AND i.last_used>?", (time.time() - ACTIVE_MINUTES * 60,)).fetchall()
                for (email,) in rows:
                    touch(email)
            # domain alert (hourly check)
            if feature_on("domain_alert") and now.minute == 0:
                current = set(active_domains())
                with db_lock:
                    row = db.execute("SELECT value FROM state WHERE key='known_domains'").fetchone()
                known = set(json.loads(row[0])) if row else set()
                if known:
                    new_doms = sorted(current - known)
                    if new_doms and ADMIN_ID:
                        send(int(ADMIN_ID), premium_card("🔔👑", "Domain Alert Premium",
                             ["🌐 Notun domain add hoyeche:"] +
                             [f"👉 {d}" for d in new_doms[:10]]))
                set_state("known_domains", json.dumps(sorted(current)))
            # weekly report Sunday 21:00
            if feature_on("weekly_report") and now.weekday() == 6 and now.hour == 21 and now.minute == 0:
                stamp = now.strftime("%Y-%W")
                with db_lock:
                    row = db.execute("SELECT value FROM state WHERE key='weekly_last'").fetchone()
                if not row or row[0] != stamp:
                    set_state("weekly_last", stamp)
                    with db_lock:
                        users = db.execute("SELECT chat_id FROM users WHERE banned=0").fetchall()
                    for (cid,) in users:
                        with db_lock:
                            m = db.execute("SELECT COUNT(*) FROM inboxes WHERE chat_id=? AND created>?",
                                           (cid, time.time() - 7 * 86400)).fetchone()[0]
                            c = db.execute("SELECT COUNT(*) FROM codes WHERE chat_id=? AND at>?",
                                           (cid, time.time() - 7 * 86400)).fetchone()[0]
                        send(cid, premium_card("📅👑", "Weekly Report Premium",
                             [f"📧 Ei soptahe mail: {m} ta",
                              f"🔑 Ei soptahe code: {c} ta",
                              f"🏅 Level: {vip_level(c)}"]))
        except Exception as e:
            print("extra loop error:", e)
        time.sleep(60)


def error_alert(where, err):
    if not (ADMIN_ID and feature_on("error_alert")):
        return
    if time.time() - _last_error_alert[0] < 300:
        return
    _last_error_alert[0] = time.time()
    try:
        send(int(ADMIN_ID), premium_card("🚨👑", "Error Alert Premium",
             [f"⚠️ Bot e error hoyeche: {where}",
              f"🧾 {html.escape(str(err)[:200])}",
              "Bot cholche, chinta nai — check kore nio"]))
    except Exception:
        pass


def main():
    if not BOT_TOKEN or "tomar" in BOT_TOKEN:
        print("BOT_TOKEN nai! .env / Environment e BOT_TOKEN bosao (BotFather theke nao).")
        if os.isatty(0):
            input("Enter chap diye bondho koro...")
        return
    me = tg("getMe")["result"]
    # Telegram / menu command list
    try:
        tg("setMyCommands", commands=[
            {"command": "start", "description": "👑 Premium menu kholo"},
        ])
    except Exception as e:
        print("setMyCommands error:", e)
    print(f"Bot chalu: @{me.get('username')}  (provider: mailmomy.com only)")
    if ADMIN_ID and feature_on("restart_notice"):
        try:
            send(int(ADMIN_ID), premium_card("🔄👑", "Restart Notice Premium",
                 [f"✅ Bot abar chalu holo: @{me.get('username')}",
                  f"🕐 {datetime.now(DHAKA).strftime('%d %b, %I:%M %p')} (Dhaka)"]))
        except Exception:
            pass
    print("Bondho korte Ctrl+C chapo.")
    threading.Thread(target=auto_checker, daemon=True).start()
    threading.Thread(target=daily_report_loop, daemon=True).start()
    threading.Thread(target=reminder_loop, daemon=True).start()
    threading.Thread(target=extra_loops, daemon=True).start()
    # Render web service er jonno health server (PORT env thakle)
    port = os.environ.get("PORT")
    if port:
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Health(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"MailMomy Premium Bot cholche"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        threading.Thread(
            target=lambda: HTTPServer(("0.0.0.0", int(port)), Health).serve_forever(),
            daemon=True).start()
        print(f"Health server port {port} e cholche")
    offset = None
    while True:
        try:
            params = {"timeout": 30}
            if offset is not None:
                params["offset"] = offset
            updates = tg("getUpdates", **params).get("result", [])
            for upd in updates:
                offset = upd["update_id"] + 1
                try:
                    if "message" in upd:
                        handle_message(upd["message"])
                    elif "callback_query" in upd:
                        handle_callback(upd["callback_query"])
                except Exception as e:
                    print("handle error:", e)
                    error_alert("message handle", e)
        except KeyboardInterrupt:
            print("\nBondho kora holo.")
            return
        except Exception as e:
            print("poll error:", e)
            time.sleep(3)


if __name__ == "__main__":
    main()
