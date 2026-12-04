#!/usr/bin/env python3
"""
Ban / Unban / Verified Monitor - Telegram bot (with admin panel + subscriptions)

Watch modes
  !banwatch <user>     valid  -> watch until BANNED   -> notify -> remove -> stop
  !unbanwatch <user>   banned -> watch until VALID    -> notify -> remove -> stop
  !verifywatch <user>  valid, not verified -> watch until VERIFIED -> notify -> remove -> stop
  (also /banwatch, /unbanwatch, /verifywatch)

Access
  Only the admin and users with an active subscription can use the bot.
  The admin gets a "👑 Admin Panel" button (nobody else sees it) to add / extend /
  remove subscribers and set their duration (e.g. 12h, 7d, 2w, 1m, 30, lifetime).
"""
import asyncio
import itertools
import json
import logging
import os
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
BOT_TOKEN = os.getenv("BOT_TOKEN", "8740346244:AAEKm2W1B1zJaIy4ighlKERqtxPqEqKNcLI")
ADMIN_ID = int(os.getenv("ADMIN_ID", "5064633880"))
PLATFORM = os.getenv("PLATFORM", "instagram").lower()         # instagram | tiktok
CHECK_INTERVAL = float(os.getenv("CHECK_INTERVAL", "300"))  # seconds between cycles
CONCURRENCY = int(os.getenv("CONCURRENCY", "25"))          # parallel checks
RETRIES = int(os.getenv("RETRIES", "6"))                   # tries per check, each on a fresh proxy IP
TZ = ZoneInfo(os.getenv("BOT_TZ", "UTC"))                  # e.g. Asia/Amman
DB_PATH = os.getenv("DB_PATH", "monitor.db")
# Built-in rotating residential proxy (Proxy-Cheap) - no proxies.txt needed
PROXY_URL = os.getenv(
    "PROXY_URL", "http://GLtWVrL4EqUKEud:fSoF4fRqAwzHw05@thehub.proxy-cheap.com:8080"
)
# Optional proxy LIST (used instead of the rotating proxy above when provided).
# Put them in the PROXY_LIST variable (one per line or comma-separated) or in a
# proxies.txt file next to the script. Accepted formats per line:
#   ip:port | ip:port:user:pass | user:pass@ip:port | http://user:pass@ip:port
# For plain ip:port lines, PROXY_USER / PROXY_PASS are added automatically.
PROXY_LIST = os.getenv("PROXY_LIST", "")
PROXY_FILE = os.getenv("PROXY_FILE", "proxies.txt")
PROXY_USER = os.getenv("PROXY_USER", "")
PROXY_PASS = os.getenv("PROXY_PASS", "")
# Telegram connects DIRECTLY (no proxy). Only the account checks use the proxy.
# To route Telegram through a proxy anyway, set the TG_PROXY environment variable.
_tg = os.getenv("TG_PROXY", "")
TG_PROXY = None if _tg.strip().lower() in ("", "none", "direct") else _tg

VALID, BANNED, UNKNOWN = "valid", "banned", "unknown"
MODES = ["ban", "unban", "verify"]
ICON = {"ban": "🔴", "unban": "🟢", "verify": "✅"}
MODE_BTN = {"ban": "🔴 Ban Monitor", "unban": "🟢 Unban Monitor", "verify": "✅ Verified Monitor"}
LIST_LABEL = {"ban": "🔴 Ban watch", "unban": "🟢 Unban watch", "verify": "✅ Verified watch"}
CMD_MODE = {"banwatch": "ban", "unbanwatch": "unban", "verifywatch": "verify"}
LIFETIME = -1

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("monitor")
logging.getLogger("httpx").setLevel(logging.WARNING)

# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def _open_db():
    global DB_PATH
    folder = os.path.dirname(DB_PATH)
    try:
        if folder:
            os.makedirs(folder, exist_ok=True)
        return sqlite3.connect(DB_PATH, check_same_thread=False)
    except (OSError, sqlite3.OperationalError):
        logging.warning(
            "Cannot use DB_PATH=%s - falling back to ./monitor.db "
            "(data will be lost on redeploy unless a volume is mounted)", DB_PATH,
        )
        DB_PATH = "monitor.db"
        return sqlite3.connect(DB_PATH, check_same_thread=False)


db = _open_db()
db.row_factory = sqlite3.Row


def init_db():
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS watches(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            mode TEXT NOT NULL,              -- 'ban' | 'unban' | 'verify'
            added_at REAL NOT NULL,
            UNIQUE(user_id, username, mode)
        );
        CREATE TABLE IF NOT EXISTS settings(
            user_id INTEGER NOT NULL,
            key TEXT NOT NULL,
            value TEXT,
            PRIMARY KEY(user_id, key)
        );
        CREATE TABLE IF NOT EXISTS subs(
            user_id INTEGER PRIMARY KEY,
            expires_at REAL,                 -- NULL = lifetime
            added_by INTEGER,
            added_at REAL,
            expired_notified INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    db.commit()


def get_setting(uid, key, default=None):
    r = db.execute("SELECT value FROM settings WHERE user_id=? AND key=?", (uid, key)).fetchone()
    return r["value"] if r else default


def set_setting(uid, key, value):
    db.execute("INSERT OR REPLACE INTO settings(user_id,key,value) VALUES(?,?,?)", (uid, key, value))
    db.commit()


def del_setting(uid, key):
    db.execute("DELETE FROM settings WHERE user_id=? AND key=?", (uid, key))
    db.commit()


def get_mode(uid) -> str:
    m = get_setting(uid, "mode", "ban")
    return m if m in MODES else "ban"


# --------------------------------------------------------------------------- #
# Subscriptions
# --------------------------------------------------------------------------- #
UNITS = {"h": 3600, "d": 86400, "w": 604800, "m": 2592000}  # month = 30 days
DUR_RE = re.compile(r"^(\d+)(h|d|w|m)?$", re.I)


def parse_duration(s: str):
    """'12h' '7d' '2w' '1m' '30' (days) 'lifetime' -> seconds / LIFETIME / None."""
    s = s.strip().lower().replace(" ", "")
    if s in ("lifetime", "life", "perm", "forever", "unlimited"):
        return LIFETIME
    m = DUR_RE.match(s)
    if not m or int(m.group(1)) == 0:
        return None
    return int(m.group(1)) * UNITS[(m.group(2) or "d").lower()]


def has_access(uid: int) -> bool:
    if uid == ADMIN_ID:
        return True
    r = db.execute("SELECT expires_at FROM subs WHERE user_id=?", (uid,)).fetchone()
    return bool(r) and (r["expires_at"] is None or r["expires_at"] > time.time())


def grant(uid: int, seconds, admin: int):
    """Add/extend a subscription. Returns the new expiry (None = lifetime)."""
    now = time.time()
    row = db.execute("SELECT expires_at FROM subs WHERE user_id=?", (uid,)).fetchone()
    if seconds == LIFETIME:
        exp = None
    else:
        base = max(now, (row["expires_at"] or 0)) if row else now
        exp = base + seconds
    db.execute(
        "INSERT INTO subs(user_id,expires_at,added_by,added_at,expired_notified) VALUES(?,?,?,?,0) "
        "ON CONFLICT(user_id) DO UPDATE SET expires_at=excluded.expires_at, "
        "added_by=excluded.added_by, expired_notified=0",
        (uid, exp, admin, now),
    )
    db.commit()
    return exp


def fmt_left(seconds: float) -> str:
    s = max(0, int(seconds))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h left" if d else f"{h}h {m}m left"


def fmt_exp(exp) -> str:
    if exp is None:
        return "♾ Lifetime"
    when = datetime.fromtimestamp(exp, TZ).strftime("%m/%d/%Y %I:%M %p")
    return f"{when} ({fmt_left(exp - time.time())})" if exp > time.time() else f"{when} (expired)"


# --------------------------------------------------------------------------- #
# Account status checking  ->  (status, verified)
# --------------------------------------------------------------------------- #
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
CLIENTS: list = []
PROXY_COUNT = 0
_rotation = None


def parse_proxy(line: str):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "://" in line:
        return line
    if "@" in line:
        return "http://" + line
    parts = line.split(":")
    if len(parts) == 2:                      # ip:port
        host, port = parts
        auth = f"{PROXY_USER}:{PROXY_PASS}@" if PROXY_USER else ""
        return f"http://{auth}{host}:{port}"
    if len(parts) == 4:                      # ip:port:user:pass
        host, port, user, pw = parts
        return f"http://{user}:{pw}@{host}:{port}"
    return None


def load_proxies():
    raw = []
    if PROXY_LIST.strip():
        raw += re.split(r"[\n,;]+", PROXY_LIST)
    if os.path.exists(PROXY_FILE):
        with open(PROXY_FILE) as f:
            raw += f.read().splitlines()
    return [p for p in (parse_proxy(x) for x in raw) if p]


def build_clients():
    global _rotation, PROXY_COUNT
    proxies = load_proxies()
    rotating = not proxies
    if rotating:
        proxies = [PROXY_URL]  # built-in rotating proxy
    for p in proxies:
        CLIENTS.append(
            httpx.AsyncClient(
                proxy=p,
                timeout=httpx.Timeout(30.0, connect=20.0),
                follow_redirects=True,
                headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                # rotating gateway: no keep-alive so each request gets a fresh IP
                limits=httpx.Limits(
                    max_connections=100, max_keepalive_connections=0 if rotating else 20
                ),
            )
        )
    PROXY_COUNT = len(proxies)
    _rotation = itertools.cycle(CLIENTS)
    log.info("HTTP clients ready: %d proxy(ies) (%s)", len(proxies),
             "rotating gateway" if rotating else "static list")


async def check_tiktok(client: httpx.AsyncClient, user: str):
    r = await client.get(f"https://www.tiktok.com/@{user}")
    if r.status_code == 404:
        return BANNED, None
    if r.status_code != 200:
        return UNKNOWN, None  # 403/429 etc = we are blocked, NOT a ban
    m = re.search(
        r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S
    )
    if not m:
        return UNKNOWN, None
    detail = json.loads(m.group(1)).get("__DEFAULT_SCOPE__", {}).get("webapp.user-detail", {})
    code = detail.get("statusCode")
    user_obj = detail.get("userInfo", {}).get("user")
    if code == 0 and user_obj:
        return VALID, bool(user_obj.get("verified"))
    if code == 10222:  # private account still exists
        return VALID, False
    if code in (10202, 10221):  # not found / banned
        return BANNED, None
    return UNKNOWN, None


IG_ENDPOINTS = [
    "https://i.instagram.com/api/v1/users/web_profile_info/?username={u}",
    "https://www.instagram.com/api/v1/users/web_profile_info/?username={u}",
]
IG_HEADERS = {
    "x-ig-app-id": "936619743392459",
    "User-Agent": UA,
    "Accept": "*/*",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://www.instagram.com/",
}


async def check_instagram(client: httpx.AsyncClient, user: str):
    last = None
    for url in IG_ENDPOINTS:  # if one endpoint is blocked, try the next on the same IP
        r = await client.get(url.format(u=user), headers=IG_HEADERS)
        last = r.status_code
        if r.status_code == 404:
            return BANNED, None
        if r.status_code == 200:
            try:
                u = r.json().get("data", {}).get("user")
            except ValueError:
                continue  # HTML (login wall) instead of JSON
            return (VALID, bool(u.get("is_verified"))) if u else (BANNED, None)
    log.warning("instagram check @%s -> HTTP %s (blocked/rate-limited?)", user, last)
    return UNKNOWN, None


CHECKERS = {"tiktok": check_tiktok, "instagram": check_instagram}


async def fetch_status(user: str):
    """Check an account. Retries on a fresh rotating-proxy IP when blocked (429/403/etc)."""
    for attempt in range(max(1, RETRIES)):
        client = next(_rotation)
        try:
            res = await CHECKERS[PLATFORM](client, user)
            if res[0] != UNKNOWN:
                return res
        except (httpx.HTTPError, ValueError, KeyError, AttributeError) as e:
            log.warning("check @%s failed: %s: %s", user, type(e).__name__, str(e)[:150])
        await asyncio.sleep(0.4 * (attempt + 1))  # short backoff, next try = new IP
    return UNKNOWN, None


def matches(mode: str, status: str, verified) -> bool:
    if mode == "ban":
        return status == BANNED
    if mode == "unban":
        return status == VALID
    return status == VALID and verified is True


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
USER_RE = re.compile(r"^[a-z0-9._]{1,30}$")
BANG_RE = re.compile(r"^!(banwatch|unbanwatch|verifywatch)\s+(\S+)", re.I)


def normalize(raw: str):
    u = raw.strip().lstrip("@").lower()
    return u if USER_RE.match(u) else None


def fmt_tat(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}h {s % 3600 // 60}m {s % 60}s"


# --------------------------------------------------------------------------- #
# Adding / removing watches
# --------------------------------------------------------------------------- #
async def try_add(uid: int, chat_id: int, raw: str, mode: str) -> str:
    u = normalize(raw)
    if not u:
        return f"❌ Invalid username: {raw[:40]}"
    if db.execute(
        "SELECT 1 FROM watches WHERE user_id=? AND username=? AND mode=?", (uid, u, mode)
    ).fetchone():
        return f"ℹ️ @{u} is already on your {mode} watch list"

    status, verified = await fetch_status(u)  # "Check Account Status" - runs instantly
    if status == UNKNOWN:
        return f"⚠️ @{u}: couldn't verify right now (blocked/network). Not added - try again in a moment."
    if mode == "ban" and status == BANNED:
        return f"❌ @{u}: Already Banned"
    if mode == "unban" and status == VALID:
        return f"❌ @{u}: Not Banned"
    if mode == "verify":
        if status == BANNED:
            return f"❌ @{u}: banned / not found - can't monitor verification"
        if verified:
            return f"❌ @{u}: Already Verified"

    db.execute(
        "INSERT INTO watches(user_id,chat_id,username,mode,added_at) VALUES(?,?,?,?,?)",
        (uid, chat_id, u, mode, time.time()),
    )
    db.commit()
    return f"✅ {ICON[mode]} @{u} added to {mode} watch list - monitoring started"


async def add_many(uid, chat_id, names, mode):
    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(n):
        async with sem:
            return await try_add(uid, chat_id, n, mode)

    return await asyncio.gather(*(one(n) for n in names))


def remove_many(uid, names):
    lines = []
    for n in names:
        u = normalize(n)
        if not u:
            lines.append(f"❌ Invalid username: {n[:40]}")
            continue
        cur = db.execute("DELETE FROM watches WHERE user_id=? AND username=?", (uid, u))
        lines.append(f"🗑 @{u} removed" if cur.rowcount else f"ℹ️ @{u} wasn't on your lists")
    db.commit()
    return lines


# --------------------------------------------------------------------------- #
# Monitor loop + notifications
# --------------------------------------------------------------------------- #
async def notify(app: Application, w: sqlite3.Row):
    now = datetime.now(TZ).strftime("%m/%d/%Y %I:%M:%S %p")
    tat = fmt_tat(time.time() - w["added_at"])
    u = w["username"]
    if w["mode"] == "unban":
        head = f"<b>You can use</b> @{u} <b>again</b>"
    elif w["mode"] == "ban":
        head = f"@{u} <b>got banned</b> 🔴"
    else:
        head = f"@{u} <b>is now verified</b> ✅"
    gif = get_setting(w["user_id"], f"gif_{w['mode']}")
    caption = f"{head}\n<b>TAT:</b> {tat}\n<b>Time:</b> {now}\n<b>By:</b> User{w['user_id']}"

    for _ in range(3):
        try:
            if gif:
                try:
                    await app.bot.send_animation(
                        w["chat_id"], gif, caption=caption, parse_mode=ParseMode.HTML
                    )
                    return
                except BadRequest:
                    log.warning("GIF invalid for user %s, falling back to text", w["user_id"])
            await app.bot.send_message(w["chat_id"], caption, parse_mode=ParseMode.HTML)
            return
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 0.5)
        except Exception:
            log.exception("notify failed")
            return


async def expiry_notices(app: Application):
    rows = db.execute(
        "SELECT user_id FROM subs WHERE expires_at IS NOT NULL AND expires_at<=? AND expired_notified=0",
        (time.time(),),
    ).fetchall()
    for r in rows:
        db.execute("UPDATE subs SET expired_notified=1 WHERE user_id=?", (r["user_id"],))
        db.commit()
        try:
            await app.bot.send_message(
                r["user_id"],
                "⏰ <b>Your subscription has expired.</b>\nMonitoring is paused. Contact the admin to renew.",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass


async def run_cycle(app: Application):
    await expiry_notices(app)
    # Only watches whose owner is the admin or has an active subscription
    rows = db.execute(
        """SELECT w.* FROM watches w LEFT JOIN subs s ON s.user_id = w.user_id
           WHERE w.user_id = ? OR (s.user_id IS NOT NULL AND (s.expires_at IS NULL OR s.expires_at > ?))""",
        (ADMIN_ID, time.time()),
    ).fetchall()
    if not rows:
        return
    by_name = defaultdict(list)
    for r in rows:  # one check per unique username, shared by all watchers
        by_name[r["username"]].append(r)
    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(username, watches):
        async with sem:
            status, verified = await fetch_status(username)
            if status == UNKNOWN:
                return
            hits = [w for w in watches if matches(w["mode"], status, verified)]
            if not hits:
                return  # still valid / still banned / not verified yet -> keep looping
            s2, v2 = await fetch_status(username)  # instant double-check, no waiting
            hits = [w for w in hits if matches(w["mode"], s2, v2)]
        for w in hits:
            db.execute("DELETE FROM watches WHERE id=?", (w["id"],))  # remove from list = stop
            db.commit()
            await notify(app, w)

    await asyncio.gather(*(one(u, ws) for u, ws in by_name.items()), return_exceptions=True)


async def monitor_loop(app: Application):
    while True:
        started = time.monotonic()
        try:
            await run_cycle(app)
        except Exception:
            log.exception("cycle error")
        await asyncio.sleep(max(1.0, CHECK_INTERVAL - (time.monotonic() - started)))


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
def kb(rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in r] for r in rows])


def main_menu(uid):
    rows = [
        [("Add User/s", "add_multi"), ("Add Single", "add_single")],
        [("Remove User/s", "rm_multi"), ("Remove Single", "rm_single")],
        [("List Users", "list_all"), ("List Single", "list_single")],
        [(MODE_BTN[get_mode(uid)], "toggle")],
        [("Search", "search"), ("Settings", "settings")],
    ]
    if uid == ADMIN_ID:  # only the admin ever sees this button
        rows.append([("👑 Admin Panel", "adm")])
    return "<b>Main Menu</b>\n\nSelect an option:", kb(rows)


BACK = kb([[("⬅️ Menu", "menu")]])
ADMIN_BACK = kb([[("⬅️ Admin Panel", "adm")]])

PROMPTS = {
    "add_single": "Send <b>one username</b> to add.",
    "add_multi": "Send <b>usernames</b> (one per line, or separated by spaces/commas).",
    "rm_single": "Send <b>one username</b> to remove.",
    "rm_multi": "Send <b>usernames</b> to remove (one per line, or spaces/commas).",
    "list_single": "Send a username to see its watch status.",
    "search": "Send a username to check its <b>live status</b> right now.",
    "gif_ban": "Send me the <b>GIF</b> to use for 🔴 <b>ban</b> notifications.",
    "gif_unban": "Send me the <b>GIF</b> to use for 🟢 <b>unban</b> notifications.",
    "gif_verify": "Send me the <b>GIF</b> to use for ✅ <b>verified</b> notifications.",
}
ADMIN_PROMPTS = {
    "adm_add": (
        "<b>Add / extend user</b>\n\nSend <b>user ID</b> and <b>duration</b>, one user per line.\n"
        "Durations: <code>12h</code>, <code>7d</code>, <code>2w</code>, <code>1m</code> (30 days), "
        "<code>30</code> (days), <code>lifetime</code>\n\n"
        "<code>123456789 30d\n987654321 lifetime</code>\n\n"
        "If the user already has time left, the new duration is added on top."
    ),
    "adm_rm": "<b>Remove user</b>\n\nSend one or more <b>user IDs</b> (one per line or spaces).\n"
    "Their subscription and watches are deleted.",
}


def settings_view(uid):
    yes = lambda k: "✅ set" if get_setting(uid, k) else "❌ not set"
    if uid == ADMIN_ID:
        sub = "👑 Admin"
    else:
        r = db.execute("SELECT expires_at FROM subs WHERE user_id=?", (uid,)).fetchone()
        sub = fmt_exp(r["expires_at"]) if r else "none"
    text = (
        "<b>Settings</b>\n\n"
        f"Unban GIF: {yes('gif_unban')}\n"
        f"Ban GIF: {yes('gif_ban')}\n"
        f"Verified GIF: {yes('gif_verify')}\n"
        f"Platform: <code>{PLATFORM}</code>\n"
        f"Check interval: <code>{CHECK_INTERVAL:g}s</code>\n"
        f"Subscription: {sub}"
    )
    return text, kb(
        [
            [("🟢 Set Unban GIF", "gif_unban"), ("🔴 Set Ban GIF", "gif_ban")],
            [("✅ Set Verified GIF", "gif_verify"), ("🗑 Clear GIFs", "gif_clear")],
            [("⬅️ Menu", "menu")],
        ]
    )


def admin_view():
    now = time.time()
    n = db.execute(
        "SELECT COUNT(*) c FROM subs WHERE expires_at IS NULL OR expires_at>?", (now,)
    ).fetchone()["c"]
    text = f"<b>👑 Admin Panel</b>\n\nActive subscribers: <b>{n}</b>"
    return text, kb(
        [
            [("➕ Add / Extend User", "adm_add"), ("➖ Remove User", "adm_rm")],
            [("📋 Subscribers", "adm_list"), ("📊 Stats", "adm_stats")],
            [("⬅️ Menu", "menu")],
        ]
    )


def admin_list_text():
    rows = db.execute(
        "SELECT s.*, (SELECT COUNT(*) FROM watches w WHERE w.user_id=s.user_id) AS n "
        "FROM subs s ORDER BY expires_at IS NULL DESC, expires_at DESC"
    ).fetchall()
    if not rows:
        return "No subscribers yet."
    now = time.time()
    out = [f"<b>📋 Subscribers ({len(rows)})</b>", ""]
    for r in rows:
        alive = r["expires_at"] is None or r["expires_at"] > now
        out.append(f"{'🟢' if alive else '🔴'} <code>{r['user_id']}</code> - {fmt_exp(r['expires_at'])} - {r['n']} watch(es)")
    return "\n".join(out)[:4000]


def admin_stats_text():
    now = time.time()
    active = db.execute("SELECT COUNT(*) c FROM subs WHERE expires_at IS NULL OR expires_at>?", (now,)).fetchone()["c"]
    total = db.execute("SELECT COUNT(*) c FROM subs").fetchone()["c"]
    out = ["<b>📊 Stats</b>", "", f"Subscribers: {active} active / {total - active} expired"]
    for mode in MODES:
        c = db.execute("SELECT COUNT(*) c FROM watches WHERE mode=?", (mode,)).fetchone()["c"]
        out.append(f"{LIST_LABEL[mode]}: {c}")
    out.append(f"\nPlatform: {PLATFORM} | interval {CHECK_INTERVAL:g}s | proxies: {PROXY_COUNT}")
    return "\n".join(out)


def list_text(uid, only=None):
    q = "SELECT * FROM watches WHERE user_id=?" + (" AND username=?" if only else "") + " ORDER BY added_at"
    rows = db.execute(q, (uid, only) if only else (uid,)).fetchall()
    if not rows:
        return "Nothing on your watch lists." if not only else f"@{only} isn't on your lists."
    out = []
    for mode in MODES:
        part = [r for r in rows if r["mode"] == mode]
        if part:
            out.append(f"<b>{LIST_LABEL[mode]} ({len(part)})</b>")
            out += [f"• @{r['username']} - {fmt_tat(time.time() - r['added_at'])}" for r in part]
            out.append("")
    return "\n".join(out).strip()[:4000]


async def safe_edit(q, text, markup):
    try:
        await q.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def deny(update: Update):
    uid = update.effective_user.id
    if update.callback_query:
        await update.callback_query.answer("🔒 Subscription required", show_alert=True)
    elif update.message:
        await update.message.reply_text(
            "🔒 <b>Subscription required.</b>\nContact the admin to activate your access.\n\n"
            f"Your ID: <code>{uid}</code>",
            parse_mode=ParseMode.HTML,
        )


# --------------------------------------------------------------------------- #
# Admin actions
# --------------------------------------------------------------------------- #
async def admin_add(app: Application, text: str):
    lines = []
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) < 2 or not parts[0].isdigit():
            lines.append(f"❌ Bad line: <code>{line[:40]}</code> (format: user_id duration)")
            continue
        dur = parse_duration("".join(parts[1:]))
        if dur is None:
            lines.append(f"❌ Bad duration for {parts[0]}: <code>{''.join(parts[1:])[:20]}</code>")
            continue
        uid = int(parts[0])
        if uid == ADMIN_ID:
            lines.append("ℹ️ You're the admin - permanent access already.")
            continue
        exp = grant(uid, dur, ADMIN_ID)
        msg = f"✅ <code>{uid}</code> → {fmt_exp(exp)}"
        try:
            await app.bot.send_message(
                uid,
                f"✅ <b>Subscription activated</b>\nValid until: {fmt_exp(exp)}\n\nSend /start to open the menu.",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            msg += "\n   ⚠️ couldn't DM them (they must press Start on the bot first)"
        lines.append(msg)
    return lines or ["Nothing to add."]


def admin_remove(text: str):
    lines = []
    for tok in re.split(r"[\s,;]+", text):
        if not tok:
            continue
        if not tok.isdigit():
            lines.append(f"❌ Not a user ID: {tok[:20]}")
            continue
        uid = int(tok)
        if uid == ADMIN_ID:
            lines.append("ℹ️ Can't remove the admin.")
            continue
        cur = db.execute("DELETE FROM subs WHERE user_id=?", (uid,))
        w = db.execute("DELETE FROM watches WHERE user_id=?", (uid,))
        db.commit()
        lines.append(
            f"🗑 <code>{uid}</code> removed ({w.rowcount} watch(es) deleted)" if cur.rowcount
            else f"ℹ️ <code>{uid}</code> wasn't a subscriber"
        )
    return lines or ["Nothing to remove."]


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not has_access(uid):
        await deny(update)
        return
    context.user_data.pop("await", None)
    text, markup = main_menu(uid)
    await update.message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)


async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not has_access(uid):
        await deny(update)
        return
    cmd = update.message.text.split()[0].lstrip("/").split("@")[0].lower()
    mode = CMD_MODE[cmd]
    if not context.args:
        await update.message.reply_text(f"Usage: /{cmd} username")
        return
    res = await try_add(uid, update.message.chat_id, context.args[0], mode)
    await update.message.reply_text(res, parse_mode=ParseMode.HTML)


async def cmd_diag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin only: show proxy IPs and how each platform endpoint responds."""
    if update.effective_user.id != ADMIN_ID:
        return
    client = CLIENTS[0]
    out = [f"<b>Diagnostics</b> (platform: {PLATFORM}, proxies: {PROXY_COUNT})"]
    for i in range(2):
        try:
            r = await client.get("https://ipv4.icanhazip.com")
            out.append(f"Exit IP #{i + 1}: <code>{r.text.strip()[:40]}</code> (HTTP {r.status_code})")
        except Exception as e:
            out.append(f"❌ Proxy failed: <code>{type(e).__name__}: {str(e)[:120]}</code>")
            break
    if PLATFORM == "instagram":
        tests = [(u.split("/api")[0].replace("https://", ""), u.format(u="instagram")) for u in IG_ENDPOINTS]
        hdrs = IG_HEADERS
    else:
        tests = [("tiktok.com", "https://www.tiktok.com/@tiktok")]
        hdrs = {"User-Agent": UA}
    for name, url in tests:
        codes = []
        for _ in range(3):
            try:
                r = await client.get(url, headers=hdrs)
                codes.append(str(r.status_code))
            except Exception as e:
                codes.append(type(e).__name__)
        out.append(f"{name}: {', '.join(codes)}")
    out.append("\n200 = works, 429 = rate-limited, 401/403 = blocked, 407 = proxy login wrong")
    await update.message.reply_text("\n".join(out)[:4000], parse_mode=ParseMode.HTML)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid, d, ud = q.from_user.id, q.data, context.user_data
    if not has_access(uid):
        await deny(update)
        return
    if d.startswith("adm") and uid != ADMIN_ID:  # server-side guard, not just a hidden button
        await q.answer("Admins only", show_alert=True)
        return
    await q.answer()

    if d == "menu":
        ud.pop("await", None)
        await safe_edit(q, *main_menu(uid))
    elif d == "toggle":
        cur = get_mode(uid)
        set_setting(uid, "mode", MODES[(MODES.index(cur) + 1) % len(MODES)])
        await safe_edit(q, *main_menu(uid))
    elif d in PROMPTS:
        ud["await"] = d
        await safe_edit(q, PROMPTS[d], kb([[("⬅️ Cancel", "settings" if d.startswith("gif_") else "menu")]]))
    elif d == "list_all":
        await safe_edit(q, list_text(uid), BACK)
    elif d == "settings":
        ud.pop("await", None)
        await safe_edit(q, *settings_view(uid))
    elif d == "gif_clear":
        for m in MODES:
            del_setting(uid, f"gif_{m}")
        await safe_edit(q, *settings_view(uid))
    elif d == "adm":
        ud.pop("await", None)
        await safe_edit(q, *admin_view())
    elif d in ADMIN_PROMPTS:
        ud["await"] = d
        await safe_edit(q, ADMIN_PROMPTS[d], kb([[("⬅️ Cancel", "adm")]]))
    elif d == "adm_list":
        await safe_edit(q, admin_list_text(), ADMIN_BACK)
    elif d == "adm_stats":
        await safe_edit(q, admin_stats_text(), ADMIN_BACK)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, uid = update.message, update.effective_user.id
    if not has_access(uid):
        await deny(update)
        return
    text = (msg.text or "").strip()

    m = BANG_RE.match(text)  # !banwatch user / !unbanwatch user / !verifywatch user
    if m:
        context.user_data.pop("await", None)
        mode = CMD_MODE[m.group(1).lower()]
        await msg.reply_text(await try_add(uid, msg.chat_id, m.group(2), mode), parse_mode=ParseMode.HTML)
        return

    action = context.user_data.pop("await", None)
    if not action:
        return
    if action.startswith("gif_"):
        context.user_data["await"] = action  # still waiting for the GIF
        await msg.reply_text("Please send a GIF (animation), not text.")
        return

    if action in ADMIN_PROMPTS:
        if uid != ADMIN_ID:
            return
        lines = await admin_add(context.application, text) if action == "adm_add" else admin_remove(text)
        await msg.reply_text("\n".join(lines)[:4000], reply_markup=ADMIN_BACK, parse_mode=ParseMode.HTML)
        return

    names = list(dict.fromkeys(n for n in re.split(r"[\s,;]+", text) if n))
    if action.endswith("single"):
        names = names[:1]
    if not names:
        return

    if action in ("add_single", "add_multi"):
        lines = await add_many(uid, msg.chat_id, names, get_mode(uid))
    elif action in ("rm_single", "rm_multi"):
        lines = remove_many(uid, names)
    elif action == "list_single":
        u = normalize(names[0])
        lines = [list_text(uid, u) if u else "❌ Invalid username"]
    elif action == "search":
        u = normalize(names[0])
        if not u:
            lines = ["❌ Invalid username"]
        else:
            s, v = await fetch_status(u)
            if s == VALID:
                lines = [f"🟢 @{u} is <b>active</b>" + (" and <b>verified</b> ✅" if v else " (not verified)")]
            elif s == BANNED:
                lines = [f"🔴 @{u} is <b>banned / not found</b>"]
            else:
                lines = [f"⚠️ @{u}: couldn't check (blocked or network). Try again in a moment."]
    else:
        return
    await msg.reply_text("\n".join(lines)[:4000], reply_markup=BACK, parse_mode=ParseMode.HTML)


async def on_gif(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not has_access(uid):
        return
    action = context.user_data.get("await")
    if action not in ("gif_ban", "gif_unban", "gif_verify"):
        return
    msg = update.message
    media = msg.animation or msg.document
    set_setting(uid, action, media.file_id)
    context.user_data.pop("await", None)
    kind = {"gif_ban": "ban", "gif_unban": "unban", "gif_verify": "verified"}[action]
    await msg.reply_text(
        f"✅ {kind.capitalize()} GIF saved - it will be used for every {kind} notification.",
        reply_markup=kb([[("⚙️ Settings", "settings"), ("⬅️ Menu", "menu")]]),
    )


async def post_init(app: Application):
    build_clients()
    app.bot_data["monitor"] = asyncio.create_task(monitor_loop(app))


async def post_shutdown(app: Application):
    task = app.bot_data.get("monitor")
    if task:
        task.cancel()
    for c in CLIENTS:
        await c.aclose()


def main():
    if PLATFORM not in CHECKERS:
        raise SystemExit(f"PLATFORM must be one of {list(CHECKERS)}")
    init_db()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .proxy(TG_PROXY)
        .get_updates_proxy(TG_PROXY)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .get_updates_connect_timeout(30)
        .get_updates_read_timeout(40)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("diag", cmd_diag))
    app.add_handler(CommandHandler(list(CMD_MODE), cmd_watch))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.ANIMATION | filters.Document.GIF, on_gif))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
