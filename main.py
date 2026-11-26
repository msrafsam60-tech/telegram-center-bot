"""
Telegram Multi-Client Voice Chat Bot
=====================================
RUN: python main.py

Config comes from environment variables (.env file or host's Variables panel):
    BOT_TOKEN, API_ID, API_HASH, OWNER_ID   (required)
    OWNER_ID_2 (optional, a second admin with the same panel; or OWNER_ID=111,222 comma separated)
    DATA_DIR   (optional, folder for data.db / secret.key, default = current folder)
    ENC_KEY    (optional, fixes the encryption key instead of using secret.key)
    PROXY_URL  (optional, e.g. socks5://user:pass@host:port, used only for login)
    DELAY      (optional, seconds between accounts, default 1)
"""
import sys, asyncio, random, html, io, json, zipfile, logging, os, re, secrets, sqlite3, time, tempfile
from urllib.parse import urlparse
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.enums import ParseMode
from aiogram.types import User
from aiogram.exceptions import (TelegramBadRequest, TelegramRetryAfter, TelegramNetworkError,
                                TelegramUnauthorizedError)
from aiogram.utils.backoff import BackoffConfig
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (BufferedInputFile, Message, CallbackQuery, ErrorEvent, ReplyKeyboardMarkup, KeyboardButton,
                           InlineKeyboardMarkup, InlineKeyboardButton)
from pyrogram import Client, filters
from pyrogram.handlers import MessageHandler, RawUpdateHandler
from pyrogram import raw as praw
from pyrogram.errors import (FloodWait, SessionPasswordNeeded, PhoneCodeInvalid,
                             PhoneCodeExpired, PasswordHashInvalid, UserAlreadyParticipant)
try:
    from pyrogram.errors import AuthTokenExpired
except ImportError:                      # other pyrogram builds
    class AuthTokenExpired(Exception):
        pass
try:
    from pyrogram.errors import SendCodeUnavailable
except ImportError:
    class SendCodeUnavailable(Exception):
        pass
from pyrogram.raw.functions.messages import GetMessagesViews
try:
    from pyrogram.qrlogin import QRLogin   # only in kurigram / some forks
except ImportError:
    QRLogin = None                         # QR login disabled, phone login still works
from pytgcalls import PyTgCalls
try:
    from pytgcalls.exceptions import NotInCallError, NoActiveGroupCall
    _ALREADY_OUT = (NotInCallError, NoActiveGroupCall)   # account is already out of the call = success
except Exception:
    _ALREADY_OUT = ()
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
try:
    import pyzipper          # optional: lets us open AES-encrypted zips made by OTHER tools/bots
except ImportError:
    pyzipper = None

if sys.version_info < (3, 10):
    raise SystemExit("❌ Python 3.10+ required (3.11 or 3.12 recommended). Current: " + sys.version.split()[0])
load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")

# ====== কনফিগ: এখন .env ফাইল বা হোস্টের Variables থেকে আসে ======
def _need(name):
    v = os.environ.get(name)
    if not v:
        raise SystemExit(f"❌ Missing required environment variable: {name}. Set it in your .env file or host Variables.")
    return v

BOT_TOKEN = _need("BOT_TOKEN")
API_ID = int(_need("API_ID"))
API_HASH = _need("API_HASH")
_need("OWNER_ID")


def _parse_owner_ids():
    """Admins (owners). Put them in Variables any of these ways - all admins get the SAME panel and powers:
         OWNER_ID=111111111,222222222        (comma separated)
         OWNER_ID=111111111  +  OWNER_ID_2=222222222
         OWNER_IDS=111111111,222222222       (extra list, optional)"""
    raw = " ".join(os.environ.get(k, "") for k in ("OWNER_ID", "OWNER_ID_2", "OWNER_IDS"))
    ids = []
    for tok in re.split(r"[,\s;]+", raw):
        tok = tok.strip()
        if not tok:
            continue
        try:
            i = int(tok)
        except ValueError:
            raise SystemExit(f"❌ Invalid owner id {tok!r}. OWNER_ID must be numbers only, e.g. 111111111,222222222")
        if i not in ids:
            ids.append(i)
    if not ids:
        raise SystemExit("❌ Missing required environment variable: OWNER_ID")
    return ids


OWNER_IDS = _parse_owner_ids()          # every admin
OWNER_ID = OWNER_IDS[0]                 # primary admin (default owner of old data / fallback id)
OWNER_SET = frozenset(OWNER_IDS)


def is_owner(uid):
    try:
        return int(uid) in OWNER_SET
    except (TypeError, ValueError):
        return False
DATA_DIR = os.environ.get("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)
DELAY = float(os.environ.get("DELAY", "0"))  # only used by slow/sequential jobs (default 0 = no wait)
CONCURRENCY = max(1, int(os.environ.get("CONCURRENCY", "30")))   # accounts processed at the SAME time
IMPORT_CONCURRENCY = max(1, int(os.environ.get("IMPORT_CONCURRENCY", "20")))
START_CONCURRENCY = max(1, int(os.environ.get("START_CONCURRENCY", "8")))  # accounts logged in at once (boot/import)
_OP_SEM = asyncio.Semaphore(CONCURRENCY)
LEAVE_CONCURRENCY = max(1, int(os.environ.get("LEAVE_CONCURRENCY", "5")))   # accounts leaving at the same time
LEAVE_DELAY_MIN = float(os.environ.get("LEAVE_DELAY_MIN", "0.3"))         # small random wait before each leave (sec)
LEAVE_DELAY_MAX = float(os.environ.get("LEAVE_DELAY_MAX", "0.9"))
_LEAVE_SEM = asyncio.Semaphore(LEAVE_CONCURRENCY)
BOOT_TIME = time.time()
DEV_CONTACT = os.environ.get("DEV_CONTACT", "@your_username_here")  # set this in .env, shown on 👨‍💻 Developer button



def _proxy():
    """Optional proxy for login only. Set PROXY_URL=socks5://user:pass@host:port"""
    u = os.environ.get("PROXY_URL", "").strip()
    if not u:
        return None
    x = urlparse(u)
    return dict(scheme=x.scheme or "socks5", hostname=x.hostname, port=x.port,
                username=x.username, password=x.password)


# ====== Telegram Premium emoji (optional) ======
# ২-৩ অক্ষরের স্লট আগে থেকে ঠিক করা আছে (নিচে SLOTS), এখানে কিছু লেখার দরকার নেই।
# অ্যাডমিন /setemoji বা /setpack দিয়ে বসালে স্বয়ংক্রিয়ভাবে এখানে DB থেকে লোড হয়।
PREMIUM = {}


def h(x):
    return html.escape(str(x))


def norm(e):
    return str(e).replace("\ufe0f", "")

WELCOME_TEXT = (
    "✨ <b>WELCOME TO THE VOICE CONTROL BOT</b> ✨\n"
    "━━━━━━━━━━━━━━━━━━━━\n\n"
    "🎧 Join & leave voice chats across many accounts at once\n"
    "📩 Send one-to-one text and media from a connected account\n"
    "⚡ Auto React + 👀 Auto View on every new post\n"
    "🚀 Mass join channels/groups with one tap\n"
    "💎 VIP access system with one-time keys\n"
    "🔳 QR + phone login, works for any account\n"
    "🎨 Full premium-emoji theming\n\n"
    "📦 <b>Want this bot for your own channel/group?</b>\n"
    f"📨 Inbox {h(DEV_CONTACT)} to get your own copy, custom setup, or support.\n\n"
    "━━━━━━━━━━━━━━━━━━━━"
)  # edit this however you like — it's shown once at the top of every /start



# ---------- encryption + db ----------
KEY_FILE = os.path.join(DATA_DIR, "secret.key")
if os.environ.get("ENC_KEY"):
    KEY = os.environ["ENC_KEY"].encode()
elif os.path.exists(KEY_FILE):
    KEY = open(KEY_FILE, "rb").read()
else:
    KEY = Fernet.generate_key()
    open(KEY_FILE, "wb").write(KEY)
try:
    fernet = Fernet(KEY)
except Exception:
    raise SystemExit("❌ ENC_KEY is invalid. It must be a Fernet key (44 chars). Generate one with: "
                     "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\" "
                     "- or remove ENC_KEY to use secret.key.")

db = sqlite3.connect(os.path.join(DATA_DIR, "data.db"))
db.executescript("""
CREATE TABLE IF NOT EXISTS clients(id INTEGER PRIMARY KEY, name TEXT, phone TEXT, session BLOB, owner INTEGER);
CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, name TEXT, username TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS autovc(owner INTEGER, chat_id TEXT, title TEXT, PRIMARY KEY(owner, chat_id));
CREATE TABLE IF NOT EXISTS auto2(owner INTEGER, kind TEXT, chat_id TEXT, emoji TEXT, PRIMARY KEY(owner, kind, chat_id));
CREATE TABLE IF NOT EXISTS access_keys(key TEXT PRIMARY KEY, status TEXT, created INTEGER, used_by INTEGER, used_at INTEGER);
CREATE TABLE IF NOT EXISTS vip_users(user_id INTEGER PRIMARY KEY, key TEXT);
CREATE TABLE IF NOT EXISTS premium(emoji TEXT PRIMARY KEY, cid TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS activity(
 id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
 action TEXT NOT NULL, details TEXT DEFAULT '', created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activity_user_time ON activity(user_id, created DESC);
""")
try:
    db.execute("ALTER TABLE clients ADD COLUMN owner INTEGER")
except sqlite3.OperationalError:
    pass
for _col in ("days INTEGER DEFAULT 0", "max_acc INTEGER DEFAULT 0", "max_chan INTEGER DEFAULT 0",
             "max_uses INTEGER DEFAULT 0", "uses INTEGER DEFAULT 0", "chans TEXT DEFAULT '[]'", "expires INTEGER DEFAULT 0"):
    try:
        db.execute("ALTER TABLE access_keys ADD COLUMN " + _col)
    except sqlite3.OperationalError:
        pass
db.execute("UPDATE clients SET owner=? WHERE owner IS NULL", (OWNER_ID,))
db.commit()
for _e, _c in db.execute("SELECT emoji, cid FROM premium").fetchall():   # premium emoji saved with /setemoji
    PREMIUM[_e] = _c
_t = {norm(k): v for k, v in PREMIUM.items()}
PREMIUM.clear(); PREMIUM.update(_t)

_row = db.execute("SELECT value FROM settings WHERE key='bold'").fetchone()
BOLD_MODE = [_row is None or _row[0] == "1"]   # default ON; mutable 1-item list so it's easy to flip from inline funcs

# ---------- maintenance mode (admin panel -> 🛠 Maintenance) ----------
DEFAULT_MAINT_TEXT = ("🛠 সার্ভারের কাজ চলছে!\n"
                      "এখন বট ব্যবহার করা যাচ্ছে না, কিছুক্ষণ পর আবার চেষ্টা করুন। ধন্যবাদ 💙\n"
                      "🛠 Server maintenance in progress. Please try again later.")
_row = db.execute("SELECT value FROM settings WHERE key='maint'").fetchone()
MAINT = [bool(_row and _row[0] == "1")]        # True = ON: every non-admin user sees the notice instead of the bot
_row = db.execute("SELECT value FROM settings WHERE key='maint_text'").fetchone()
MAINT_TEXT = [(_row[0] if _row and _row[0] else DEFAULT_MAINT_TEXT)]

# ---------- runtime state ----------
RUNNING = {}     # tg_id -> (Client, PyTgCalls, owner_user_id)
BOT_INSTANCE = None  # set during boot; used by safe background error notifications
PENDING = {}     # bot user id -> dict(app, phone, hash, task?)
AUTO_REACT = {}  # (owner, chat_id) -> emoji
AUTO_VIEW = set()  # (owner, chat_id)
SEEN = {}        # (tg_id, chat, kind) -> set(message ids)
AUTO_VC = {}     # (owner, chat_id) -> title      (Auto Call mode ON for these channels)
AUTO_CALL = {}   # chat_id -> id of the live call we already handled
AUTO_JOINED = set()   # (tg_id, chat_id, call_id) accounts already sitting in that call
AUTO_RETRY = {}       # (owner, chat_id, call_id) -> retry rounds done by the poller
AUTO_STOP = set()     # (chat_id, call_id) the user LEFT on purpose -> never auto-join this call again
AUTO_MISS = {}        # chat_id -> consecutive 'no call' answers from the poller
AUTO_POLL_SECS = max(2.0, float(os.environ.get("AUTO_POLL_SECS", "4")))


def load_auto():
    AUTO_REACT.clear(); AUTO_VIEW.clear(); AUTO_VC.clear()
    for owner, chat, title in db.execute("SELECT owner, chat_id, title FROM autovc"):
        AUTO_VC[(owner, int(chat))] = title or str(chat)
    for owner, kind, chat, emoji in db.execute("SELECT owner, kind, chat_id, emoji FROM auto2"):
        if kind == "react":
            AUTO_REACT[(owner, int(chat))] = emoji
        else:
            AUTO_VIEW.add((owner, int(chat)))


def is_vip(uid):
    r = db.execute("SELECT v.key, k.expires FROM vip_users v LEFT JOIN access_keys k ON k.key=v.key WHERE v.user_id=?", (uid,)).fetchone()
    if not r:
        return False
    if r[1] and int(r[1]) < time.time():            # key time is over -> VIP removed automatically
        db.execute("DELETE FROM vip_users WHERE user_id=?", (uid,))
        db.execute("UPDATE access_keys SET status='expired' WHERE key=?", (r[0],))
        db.commit()
        return False
    return True


def key_limits(uid):
    """Limits of the VIP key this user redeemed. None = no limits (admin / key without limits)."""
    if is_owner(uid):
        return None
    r = db.execute("SELECT k.key, k.days, k.max_acc, k.max_chan, k.max_uses, k.uses, k.chans, k.expires "
                   "FROM vip_users v JOIN access_keys k ON k.key=v.key WHERE v.user_id=?", (uid,)).fetchone()
    if not r:
        return None
    try:
        chans = json.loads(r[6] or "[]")
    except Exception:
        chans = []
    return dict(key=r[0], days=r[1] or 0, max_acc=r[2] or 0, max_chan=r[3] or 0,
                max_uses=r[4] or 0, uses=r[5] or 0, chans=chans, expires=r[7] or 0)


def check_vc_limit(uid, chat):
    """Return (ok, message, max_accounts_for_this_call). Counts one use when allowed."""
    lim = key_limits(uid) if is_vip(uid) else None
    if lim is None:
        return True, "", 0
    if lim["max_uses"] and lim["uses"] >= lim["max_uses"]:
        return False, f"⛔ Your key limit is finished ({lim['uses']}/{lim['max_uses']} uses).", 0
    chat_s = str(chat)
    chans = lim["chans"]
    if chat_s not in chans:
        if lim["max_chan"] and len(chans) >= lim["max_chan"]:
            return False, f"⛔ Channel limit reached ({len(chans)}/{lim['max_chan']} channels).", 0
        chans.append(chat_s)
    db.execute("UPDATE access_keys SET uses=uses+1, chans=? WHERE key=?", (json.dumps(chans), lim["key"]))
    db.commit()
    return True, "", lim["max_acc"]


def key_summary(uid):
    lim = key_limits(uid)
    if not lim:
        return []
    left = ""
    if lim["expires"]:
        d = max(0, int((lim["expires"] - time.time()) // 86400))
        left = f"{d} day(s) left"
    return [f"⏳ Validity — <b>{left or 'unlimited'}</b>",
            f"📱 Accounts per call — <b>{lim['max_acc'] or 'unlimited'}</b>",
            f"📢 Channels — <b>{len(lim['chans'])}/{lim['max_chan'] or '∞'}</b>",
            f"🔁 Uses — <b>{lim['uses']}/{lim['max_uses'] or '∞'}</b>"]


def user_clients(uid):
    """Admin controls ALL accounts; VIP key holders control their own + the admin's accounts;
    everyone else only their own."""
    if is_owner(uid):
        return list(RUNNING.items())
    if is_vip(uid):
        return [(tid, v) for tid, v in RUNNING.items() if v[2] == uid or is_owner(v[2])]
    return [(tid, v) for tid, v in RUNNING.items() if v[2] == uid]


def new_key(days=0, max_acc=0, max_chan=0, max_uses=0):
    k = "VIP-" + secrets.token_hex(6).upper()
    db.execute("INSERT INTO access_keys(key,status,created,days,max_acc,max_chan,max_uses) VALUES(?,?,?,?,?,?,?)",
               (k, "active", int(time.time()), days, max_acc, max_chan, max_uses))
    db.commit()
    return k


def owner_name(oid):
    if oid == OWNER_ID:
        return "You"
    if is_owner(oid):
        return "Admin"
    r = db.execute("SELECT name FROM users WHERE user_id=?", (oid,)).fetchone()
    return r[0] if r and r[0] else str(oid)


def log_activity(user_id, action, details=""):
    """Persist a privacy-conscious audit event; never store OTPs, passwords or message bodies."""
    try:
        db.execute("INSERT INTO activity(user_id,action,details,created) VALUES(?,?,?,?)",
                   (int(user_id), str(action)[:80], str(details)[:300], int(time.time())))
        db.commit()
    except Exception:
        log.exception("activity log write failed")


async def notify_owners(bot, text, **kw):
    """Send one message to every admin (a failure for one admin never blocks the others)."""
    for oid in OWNER_IDS:
        try:
            await bot.send_message(oid, text, **kw)
        except Exception as e:
            log.warning("owner %s notify failed: %r", oid, e)


async def notify_owner_activity(bot, user, action, details=""):
    """Immediately send the owner an alert for account add / voice join / voice leave by non-admin users."""
    try:
        if not user or is_owner(int(user.id)):
            return
        username = f"@{user.username}" if getattr(user, "username", None) else "(username নেই)"
        name = h(getattr(user, "full_name", None) or "Unknown")
        uid = int(user.id)
        labels = {
            "account_added": "➕ নতুন Telegram account যোগ করেছে",
            "voice_join": "🎧 Voice chat-এ Join করেছে",
            "voice_leave": "🔇 Voice chat থেকে Leave করেছে",
        }
        title = labels.get(action, h(action))
        message = (
            "🔔 <b>User Activity Alert</b>\n\n"
            f"{title}\n"
            f"👤 User: {name}\n"
            f"🔗 Username: {h(username)}\n"
            f"🆔 User ID: <code>{uid}</code>\n"
            f"📌 Details: <code>{h(details)[:700]}</code>"
        )
        await notify_owners(bot, message)
    except Exception:
        log.exception("owner activity notification failed")


# ---------- helpers ----------
def parse_target(t):
    t = t.strip()
    m = re.search(r"t\.me/c/(\d+)", t)
    if m: return int("-100" + m.group(1))
    if re.fullmatch(r"-?\d+", t): return int(t)
    m = re.search(r"t\.me/(\+[\w-]+|joinchat/[\w-]+)", t)
    if m: return "https://t.me/" + m.group(1)
    m = re.search(r"(?:t\.me/|@)([A-Za-z0-9_]{4,})", t)
    if m: return m.group(1)
    return t


def parse_post(t):
    m = re.search(r"t\.me/c/(\d+)/(\d+)", t)
    if m: return int("-100" + m.group(1)), int(m.group(2))
    m = re.search(r"t\.me/([A-Za-z0-9_]+)/(\d+)", t)
    if m: return m.group(1), int(m.group(2))
    return None


LAST_ERR = [""]


async def vc_join(app, calls, chat):
    """Join a voice chat silently. Fast path first; if anything fails, refill the peer cache ONCE and retry."""
    try:
        await calls.play(chat)
        return
    except FloodWait:
        raise
    except UserAlreadyParticipant:
        return
    except Exception as e:
        if "already" in type(e).__name__.lower():
            return
        first = e
    try:
        try:
            await app.get_chat(chat)
        except Exception:
            async for _ in app.get_dialogs():      # full scan: finds chats that were beyond the first 200
                pass
            await app.get_chat(chat)
    except FloodWait:
        raise
    except Exception:
        raise first
    await calls.play(chat)


async def vc_leave(app, calls, chat):
    """Leave for real. If PyTgCalls lost track of the call (client restarted) the account can still be a
    'ghost' participant on Telegram's side - so we also tell Telegram directly to remove it."""
    err = None
    try:
        await calls.leave_call(chat)
        return
    except FloodWait:
        raise
    except Exception as e:
        err = e
    try:
        raw_leave = getattr(getattr(calls, "_app", None), "leave_group_call", None)
        if raw_leave is None:
            raise err
        await raw_leave(chat)                      # ghost participant removed straight from Telegram
    except FloodWait:
        raise
    except Exception:
        if _ALREADY_OUT and isinstance(err, _ALREADY_OUT):
            return                                 # really not in a call
        raise err


async def for_all(uid, fn, limit=0, sem=None, jitter=None):
    """Run fn on ALL accounts at the same time (parallel). FloodWait is retried per account."""
    LAST_ERR[0] = ""
    t0 = time.time()
    clients = user_clients(uid)
    if limit and limit > 0:
        clients = clients[:limit]

    use_sem = sem or _OP_SEM

    async def one(app, calls):
        async with use_sem:
            if jitter:
                await asyncio.sleep(random.uniform(*jitter))   # small spread so Telegram is not hit all at once
            try:
                try:
                    await fn(app, calls)
                except FloodWait as e:
                    await asyncio.sleep(min(e.value + 1, 60))
                    await fn(app, calls)
                return 1
            except UserAlreadyParticipant:
                return 1
            except Exception as e:
                LAST_ERR[0] = f"{e.__class__.__name__}: {e}"
                log.warning("client failed: %r", e)
                return 0

    res = await asyncio.gather(*(one(app, calls) for _, (app, calls, _o) in clients))
    ok = sum(res)
    return ok, len(res) - ok, max(1, int(time.time() - t0))


def report(ok, fail, secs, label="Done"):
    total = max(1, ok + fail)
    filled = round(10 * ok / total)
    bar = "▰" * filled + "▱" * (10 - filled)
    return (hd("✅", f"{label} complete") +
            tree(f"✅ Success — <b>{ok}</b>", f"❌ Failed — <b>{fail}</b>", f"⏳ Time — <b>{secs}s</b>") +
            f"\n\n<code>{bar}</code> {round(100 * ok / total)}%" +
            (f"\n\n⚠️ Last error: <code>{h(LAST_ERR[0])}</code>" if fail and LAST_ERR[0] else ""))


def make_handler(owner):
    async def on_post(client, m):
        chat = m.chat.id
        emoji = AUTO_REACT.get((owner, chat)) or next((AUTO_REACT[(o, chat)] for o in OWNER_IDS if (o, chat) in AUTO_REACT), None)
        if emoji:
            try:
                await client.send_reaction(chat, m.id, emoji)
            except Exception as e:
                log.warning("auto-react failed for chat %s: %r", chat, e)
                if BOT_INSTANCE:
                    await _notify_error(BOT_INSTANCE, owner, e, f"auto-react chat {chat}")
        if (owner, chat) in AUTO_VIEW or any((o, chat) in AUTO_VIEW for o in OWNER_IDS):
            try:
                await client.invoke(GetMessagesViews(peer=await client.resolve_peer(chat), id=[m.id], increment=True))
            except Exception as e:
                log.warning("auto-view failed for chat %s: %r", chat, e)
                if BOT_INSTANCE:
                    await _notify_error(BOT_INSTANCE, owner, e, f"auto-view chat {chat}")
    return on_post


DEAD_UNTIL = {}      # tg_id -> time until which a dead session is not retried
CLIENT_LOCKS = {}   # tg_id -> Lock: the SAME account is never logged in twice at once (that kills the session)


async def start_client(session_string, tg_id, owner, only_if_down=False):
    lock = CLIENT_LOCKS.setdefault(tg_id, asyncio.Lock())
    async with lock:
        if only_if_down:
            cur = RUNNING.get(tg_id)
            if cur is not None and getattr(cur[0], "is_connected", False):
                return                      # somebody else already started it
        await _start_client_locked(session_string, tg_id, owner)


async def _start_client_locked(session_string, tg_id, owner):
    """Start one user client; clean up partially-started resources on failure."""
    await stop_client(tg_id)
    app = Client(f"c{tg_id}", api_id=API_ID, api_hash=API_HASH,
                 session_string=session_string, in_memory=True)
    calls = None
    try:
        await app.start()
        try:
            async for _ in app.get_dialogs(limit=200):   # fills peer cache (capped => much faster start)
                pass
        except Exception as e:
            log.warning("dialogs %s: %r", tg_id, e)
        calls = PyTgCalls(app)
        await calls.start()
        app.add_handler(MessageHandler(make_handler(owner), filters.channel))
        app.add_handler(RawUpdateHandler(_auto_vc_raw), group=90)   # real-time: voice chat started/ended
        RUNNING[tg_id] = (app, calls, owner)
    except BaseException:
        # Never leave a half-open Pyrogram/PyTgCalls client behind.
        if calls is not None:
            try:
                await calls.stop()
            except Exception:
                log.debug("partial calls cleanup failed for %s", tg_id, exc_info=True)
        try:
            if getattr(app, "is_connected", False):
                await app.stop()
        except Exception:
            log.debug("partial client cleanup failed for %s", tg_id, exc_info=True)
        raise


async def stop_client(tg_id):
    pair = RUNNING.pop(tg_id, None)
    if pair:
        app, calls, _owner = pair
        if calls is not None:
            try:
                await calls.stop()
            except Exception:
                log.debug("PyTgCalls stop failed for %s", tg_id, exc_info=True)
        try:
            if getattr(app, "is_connected", False):
                await app.stop()
        except Exception:
            log.debug("Pyrogram stop failed for %s", tg_id, exc_info=True)


async def recent_ids(app, chat, n=10):
    return [x.id async for x in app.get_chat_history(chat, limit=n)]


async def view_posts(app, chat, ids):
    await app.invoke(GetMessagesViews(peer=await app.resolve_peer(chat), id=ids, increment=True))


WATCH_BACKOFF = {}   # (owner, chat) -> do not retry before this time
WATCH_FAILS = {}     # (owner, chat) -> consecutive failures
WATCH_NOTICE = {}    # (owner, chat) -> last time the admin was told about it
WARMED = set()       # tg_id of accounts whose dialog list was loaded (rebuilds the peer cache)
_PEER_ERRORS = ("ChannelInvalid", "PeerIdInvalid", "ChannelPrivate", "ChatIdInvalid")


async def _warm_peers(app, tg_id):
    """Sessions run in_memory, so after every restart the peer cache is empty and -100... ids fail with
    CHANNEL_INVALID. Reading the dialog list once refills the cache for every chat the account is in."""
    if tg_id in WARMED:
        return
    WARMED.add(tg_id)
    try:
        async def _walk():
            async for _ in app.get_dialogs(limit=300):
                pass
        await asyncio.wait_for(_walk(), 45)
    except Exception as e:
        log.info("peer warm-up for %s failed: %r", tg_id, e)


async def _fetch_recent_any(clients, chat):
    """Try every account of the owner (not only the first). -> (ids, None) or (None, last_error)."""
    last = None
    for tg_id, (app, _c, _o) in clients:
        for attempt in (1, 2):
            try:
                return await recent_ids(app, chat), None
            except FloodWait as e:
                return None, e
            except Exception as e:
                last = e
                if attempt == 1 and type(e).__name__ in _PEER_ERRORS and tg_id not in WARMED:
                    await _warm_peers(app, tg_id)
                    continue
                break
    return None, last


async def _watch_failed(owner, chat, err):
    """Back off (2 min -> 1 h) and tell the admin ONCE per 6 hours instead of every few seconds."""
    key = (owner, chat)
    n = WATCH_FAILS.get(key, 0) + 1
    WATCH_FAILS[key] = n
    wait = getattr(err, "value", None) if isinstance(err, FloodWait) else None
    delay = int(wait) + 5 if wait else min(3600, 120 * 2 ** min(n - 1, 5))
    WATCH_BACKOFF[key] = time.time() + delay
    log.warning("watch chat %s failed (%s x%s), next try in %ss", chat, type(err).__name__, n, delay)
    if isinstance(err, FloodWait) or not BOT_INSTANCE:
        return
    if time.time() - WATCH_NOTICE.get(key, 0) < 6 * 3600:
        return
    WATCH_NOTICE[key] = time.time()
    try:
        await notify_owners(
            BOT_INSTANCE,
            "⚠️ <b>Auto View / Auto React সমস্যা</b>\n"
            f"📍 চ্যাট: <code>{chat}</code>\n👤 User ID: <code>{owner}</code>\n"
            f"❗ কারণ: <code>{h(_safe_error_text(err))}</code>\n\n"
            "সম্ভাব্য কারণ: চ্যানেলটা ডিলিট হয়েছে, অ্যাকাউন্টগুলো ওই চ্যানেলের মেম্বার নয় (বা ব্যান), "
            "অথবা আইডিটা ভুল।\n"
            "এই চ্যাটের চেক ধীরে ধীরে চলবে, বারবার মেসেজ আসবে না। "
            f"চাইলে Auto View / Auto React এ <code>{chat} off</code> দিয়ে বন্ধ করুন।")
    except Exception:
        log.exception("could not send watcher notice")


async def watcher():
    """Backup for Auto View / Auto React: checks recent posts every 10s so nothing is missed."""
    await asyncio.sleep(20)
    while True:
        try:
            for owner, chat in set(AUTO_VIEW) | set(AUTO_REACT):
                clients = user_clients(owner)
                if not clients:
                    continue
                wkey = (owner, chat)
                if time.time() < WATCH_BACKOFF.get(wkey, 0):
                    continue
                ids, werr = await _fetch_recent_any(clients, chat)
                if ids is None:
                    await _watch_failed(owner, chat, werr)
                    continue
                WATCH_FAILS.pop(wkey, None)
                WATCH_BACKOFF.pop(wkey, None)
                for tg_id, (app, _c, _o) in clients:
                    if (owner, chat) in AUTO_VIEW:
                        vkey = (tg_id, chat, "v")
                        if vkey not in SEEN:
                            SEEN[vkey] = set(ids)   # baseline: old posts are not viewed
                        else:
                            new = [i for i in ids if i not in SEEN[vkey]]
                            if new:
                                try:
                                    await view_posts(app, chat, new)
                                    SEEN[vkey].update(new)
                                except FloodWait as e:
                                    await asyncio.sleep(e.value + 1)
                                except Exception as e:
                                    log.warning("watcher view %s failed: %r", tg_id, e)
                                    if BOT_INSTANCE:
                                        await _notify_error(BOT_INSTANCE, owner, e, f"watcher auto-view client {tg_id}")
                    emoji = AUTO_REACT.get((owner, chat))
                    if emoji:
                        key = (tg_id, chat, "r")
                        if key not in SEEN:
                            SEEN[key] = set(ids)   # baseline: don't react to old posts
                        else:
                            for i in [i for i in ids if i not in SEEN[key]]:
                                try:
                                    await app.send_reaction(chat, i, emoji)
                                except Exception as e:
                                    log.debug("react %s: %r", tg_id, e)
                                SEEN[key].add(i)
                    await asyncio.sleep(0.5)
        except Exception as e:
            log.exception("watcher cycle failed")
            if BOT_INSTANCE:
                await _notify_error(BOT_INSTANCE, OWNER_ID, e, "watcher cycle")
        await asyncio.sleep(10)


# ---------- buttons: colors + premium emoji ----------
def split_icon(label):
    nl = norm(label)
    for e, cid in PREMIUM.items():
        if nl.startswith(e):
            return nl[len(e):].strip(), cid
    return label, None


def ibtn(label, data, style=None):
    text, icon = split_icon(label)
    return InlineKeyboardButton(text=text, callback_data=data, style=style, icon_custom_emoji_id=icon)


def ikb(*rows):
    """rows of (label, callback_data[, style]); style = primary | success | danger"""
    return InlineKeyboardMarkup(inline_keyboard=[[ibtn(*b) for b in r] for r in rows])


# Every emoji the design uses. /setemoji maps premium emoji onto these, in this order.
# নতুন ৩টা ফিচার বাটনের জন্য নতুন স্লট যোগ করা হলো: 🔄 Restart, 📊 Status, 📢 Broadcast
# A-Z: EVERY emoji the bot uses anywhere (menu buttons, headers, alerts, logs shown to users).
# /setemoji maps your premium emoji onto these, in this exact order. /setpack auto-matches by emoji
# wherever the pack has that exact emoji too, so you don't have to follow this order by hand.
SLOTS = [
    ("👑", "Admin"), ("💎", "VIP"), ("📱", "Accounts"), ("➕", "Add"), ("🎧", "Voice join"),
    ("🔇", "Voice leave"), ("🚀", "Join channel"), ("💫", "React"), ("⚡", "Auto react"),
    ("👀", "Auto view"), ("🔙", "Back"), ("✅", "Success"), ("❌", "Failed"), ("⏳", "Pending / time"),
    ("🟢", "Online"), ("🔴", "Offline"), ("🔑", "Keys"), ("👥", "Users"), ("📥", "Requests"),
    ("🚫", "Revoked / Ban"), ("🔐", "Lock"), ("🧹", "Remove"), ("🎉", "Celebrate"),
    ("🔄", "Restart"), ("📊", "Status"), ("📢", "Broadcast"), ("🔳", "QR login"),
    ("🕒", "Uptime"), ("🔍", "Find user"), ("⛔", "Admin-only block"), ("🔔", "Owner notify"),
    ("👤", "User icon"), ("🔗", "Link icon"), ("👇", "Pointer"), ("❎", "Cancelled"), ("♻", "Reset"),
    ("📞", "Phone"), ("🔒", "VIP-hidden"), ("📲", "Code via app"), ("💬", "Code via SMS"),
    ("📧", "Code via email"), ("📷", "QR photo"), ("🗑", "Removed"), ("🔁", "Resend code"),
    ("👍", "Thumbs up (example)"), ("🔥", "Fire (example)"), ("➜", "Arrow"),
    ("⚙", "Settings"), ("🧮", "My info"), ("🏓", "Ping"),
    ("🧰", "Admin tools"), ("📌", "Pin post"), ("🧊", "Clear cache"),
    ("👨‍💻", "Developer"), ("📦", "Import zip"),
    ("✦", "Header sparkle"), ("⚠", "Warning"), ("👆", "Pointer up"), ("📨", "Mail/contact"),
    ("🔛", "Toggle on"), ("🔚", "Toggle off"), ("⚪", "Not set"), ("⬅", "Prev page"), ("➡", "Next page"), ("→", "Arrow separator"),
    ("🛰", "Command center"), ("🩺", "Health"), ("📡", "Fleet"), ("📺", "Live monitor"), ("🛟", "Heal"), ("🐢", "Slower"),
]

B_CLIENTS, B_ADD = "📱 Accounts", "➕ Add Account"
B_JVC, B_LVC = "🎧 Voice Join", "🔇 Voice Leave"
B_JOIN, B_REACT = "🚀 Join Channel", "💫 React"
B_AR, B_AV = "⚡ Auto React", "👀 Auto View"
B_AUTOVC = "🤖 Auto Call"
B_ACC, B_ADMIN, B_BACK = "💎 Access", "👑 Admin", "🔙 Back"
# নতুন ফিচার বাটনগুলো
B_RESTART = "🔄 Restart Accounts"
B_STATUS = "📊 Status"
B_BROADCAST = "📢 Broadcast"
B_UPTIME = "🕒 Uptime"
B_FIND = "🔍 Find User"
B_SETTINGS = "⚙️ Settings"
B_INFO = "🧮 My Info"
B_PING = "🏓 Ping"
B_CLEARAUTO = "🧹 Clear My Auto"
B_ADMTOOLS = "🧰 Admin Tools"
B_PIN = "📌 Pin Post"
B_CACHE = "🧊 Clear Cache"
B_DEV = "👨‍💻 Developer"
B_CUSTOM_INBOX = "📩 CUSTOM SMS INBOX"
B_EXPORT, B_IMPORT = "🔐 Export Zip", "📦 Import Zip"
B_NEXUS = "🛰 Command Center"
B_HANDRAISE = "🖐 Hand Raise"


def btext(label):
    """Premium emoji becomes the button icon, so the text keeps only the name."""
    e, name = label.split(" ", 1)
    return name if norm(e) in PREMIUM else label


def ANY(label):
    """Filter that matches a button with or without its emoji."""
    return F.text.in_({label, label.split(" ", 1)[1]})


def rbtn(label, style=None):
    return KeyboardButton(text=btext(label), style=style, icon_custom_emoji_id=PREMIUM.get(norm(label.split(" ", 1)[0])))


def hd(icon, title, sub=""):
    """Screen header: glow line + icon + bold caps title (+ italic subtitle)."""
    return f"✦ {icon} <b>{title.upper()}</b> ✦" + (f"\n<i>{sub}</i>" if sub else "") + "\n▬▬▬▬▬▬▬▬▬▬▬▬\n\n"


def tree(*lines, expand=False):
    """Clean quote card, one item per row: icon label — value"""
    lines = [l for l in lines if l]
    tag = "blockquote expandable" if expand else "blockquote"
    return f"<{tag}>" + "\n".join(lines) + "</blockquote>"


def kb(uid):
    admin = is_owner(uid)
    if not admin:
        # VIP users and regular users see ONLY these buttons - everything else is owner-only.
        rows = [
            [rbtn(B_JVC, "success"), rbtn(B_LVC, "danger")],
            [rbtn(B_JOIN, "primary"), rbtn(B_AUTOVC, "success")],
            [rbtn(B_HANDRAISE, "primary")],
            [rbtn(B_ADD, "success"), rbtn(B_CLIENTS, "primary")],
        ]
        return ReplyKeyboardMarkup(resize_keyboard=True, keyboard=rows)
    rows = [
        [rbtn(B_JVC, "success"), rbtn(B_LVC, "danger")],
        [rbtn(B_AR, "primary"), rbtn(B_AV, "primary")],
        [rbtn(B_AUTOVC, "success"), rbtn(B_HANDRAISE, "primary")],
        [rbtn(B_JOIN, "success"), rbtn(B_REACT, "danger")],
        [rbtn(B_CLIENTS, "primary"), rbtn(B_ADD, "success")],
        [rbtn(B_STATUS, "primary"), rbtn(B_RESTART, "primary")],
        [rbtn(B_CUSTOM_INBOX, "success")],
        [rbtn(B_EXPORT, "primary"), rbtn(B_IMPORT, "success")],
        [rbtn(B_UPTIME, "primary"), rbtn(B_FIND, "primary")],
        [rbtn(B_SETTINGS, "primary"), rbtn(B_INFO, "primary")],
        [rbtn(B_PING, "primary"), rbtn(B_CLEARAUTO, "danger")],
        [rbtn(B_ACC, "primary"), rbtn(B_ADMIN, "danger"), rbtn(B_BROADCAST, "danger")],
        [rbtn(B_ADMTOOLS, "primary"), rbtn(B_PIN, "primary"), rbtn(B_CACHE, "danger")],
        [rbtn(B_NEXUS, "primary")],
        [rbtn(B_DEV, "primary")],
    ]
    return ReplyKeyboardMarkup(resize_keyboard=True, keyboard=rows)


def back_kb():
    return ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[[rbtn(B_BACK, "danger")]])


class PremiumMW(BaseRequestMiddleware):
    """Turns plain emoji in outgoing messages into premium (custom) emoji.
    Self-healing: if Telegram rejects a saved emoji ID (ENTITY_TEXT_INVALID — usually
    means that id was invalid or revoked), the message is retried as plain text instead
    of crashing, and the bad id is dropped so it won't fail again."""
    async def __call__(self, make_request, bot, method):
        # GetMe, GetUpdates, and most other API calls have no .text attribute at all —
        # always use getattr() here, never method.text directly, or it crashes the whole bot.
        text_val = getattr(method, "text", None)
        original = text_val if isinstance(text_val, str) else None
        used_ids = []
        if PREMIUM and type(method).__name__ in ("SendMessage", "EditMessageText") and isinstance(text_val, str):
            pat = re.compile("(" + "|".join(re.escape(k) for k in sorted(PREMIUM, key=len, reverse=True)) + ")\ufe0f?")

            def _sub(mo):
                emoji, cid = mo.group(1), PREMIUM[mo.group(1)]
                used_ids.append((emoji, cid))
                return f'<tg-emoji emoji-id="{cid}">{emoji}</tg-emoji>'

            method.text = pat.sub(_sub, text_val)
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as e:
            if "ENTITY_TEXT_INVALID" in str(e) and original is not None:
                for emoji, cid in used_ids:                 # drop every bad id so it stops breaking messages
                    if PREMIUM.get(emoji) == cid:
                        PREMIUM.pop(emoji, None)
                        db.execute("DELETE FROM premium WHERE emoji=? AND cid=?", (emoji, cid))
                db.commit()
                method.text = original                       # resend this one message as plain text, unaffected
                return await make_request(bot, method)
            raise


_BOLD_MAP = {}
for _i, _c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    _BOLD_MAP[_c] = chr(0x1D400 + _i)          # 𝗔-𝗭  (Mathematical Bold Capital)
for _i, _c in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _BOLD_MAP[_c] = chr(0x1D41A + _i)          # 𝗮-𝘇  (Mathematical Bold Small)
for _i, _c in enumerate("0123456789"):
    _BOLD_MAP[_c] = chr(0x1D7CE + _i)          # 𝟬-𝟵  (Mathematical Bold Digit)
_TAG_RE = re.compile(r"(<[^>]+>)")
_DEV_ESC = html.escape(DEV_CONTACT) if DEV_CONTACT else ""
# everything that must NEVER be bold-converted: real HTML tags + the developer contact text itself
_PROTECT_RE = re.compile(r"(<pre>.*?</pre>|<[^>]+>|@[A-Za-z0-9_]{1,32}" + (r"|" + re.escape(_DEV_ESC) if _DEV_ESC else "") + r")", re.S)


def to_bold(text):
    """Turns plain A-Z/a-z/0-9 into real Unicode bold glyphs (𝗕𝗢𝗟𝗗), WITHOUT touching
    HTML tags (<b>, <code>, <blockquote>...) or the developer contact text, so those always
    stay exactly as typed whether bold mode is ON or OFF. Other scripts (Bengali, emoji,
    punctuation) are left as-is since there is no bold Unicode variant for them."""
    parts = _PROTECT_RE.split(text)
    out = []
    for part in parts:
        if (part.startswith("<") and part.endswith(">")) or (_DEV_ESC and part == _DEV_ESC):
            out.append(part)                  # leave tags AND the dev contact untouched
        else:
            out.append("".join(_BOLD_MAP.get(ch, ch) for ch in part))
    return "".join(out)


class BoldMW(BaseRequestMiddleware):
    """Turns outgoing message text into real bold Unicode characters (𝗕𝗢𝗟𝗗). Toggle with /boldon /boldoff.
    OFF = perfectly normal text, exactly as before."""
    async def __call__(self, make_request, bot, method):
        if BOLD_MODE[0] and type(method).__name__ in ("SendMessage", "EditMessageText") and isinstance(method.text, str) and method.text.strip():
            method.text = to_bold(method.text)
        return await make_request(bot, method)


class S(StatesGroup):
    phone = State(); otp = State(); pwd = State(); qr = State()
    join = State(); jvc = State(); lvc = State()
    react_link = State(); react_emoji = State()
    ar_chat = State(); ar_emoji = State(); av_chat = State()
    vip_key = State(); emoji_pack = State(); broadcast = State(); find_user = State(); pin_post = State()
    emoji_one = State()
    key_spec = State()
    autovc_add = State()
    custom_target = State(); custom_payload = State()
    zip_export_pwd = State(); zip_import_file = State(); zip_import_pwd = State()
    hr_pick = State(); hr_count = State()
    jv_count = State(); dm_target = State(); dm_text = State(); adm_lookup = State()
    maint_msg = State()


# ---------- access: request -> admin accepts ----------
ADMIN_ONLY_TEXT = {B_ADMIN, B_ADMIN.split(" ", 1)[1], B_BROADCAST, B_BROADCAST.split(" ", 1)[1],
                   B_FIND, B_FIND.split(" ", 1)[1], B_ADMTOOLS, B_ADMTOOLS.split(" ", 1)[1],
                   B_PIN, B_PIN.split(" ", 1)[1], B_CACHE, B_CACHE.split(" ", 1)[1],
                   B_NEXUS, B_NEXUS.split(" ", 1)[1]}
VIP_BTN = ikb([("🔑 Enter VIP Access Key", "vip_enter", "primary")])
ACCESS_KEY_PROMPT = (
    "<b>𝐇𝐚𝐯𝐞 𝐚 𝐕𝐈𝐏 𝐤𝐞𝐲? 𝐄𝐧𝐭𝐞𝐫 𝐢𝐭 𝐛𝐞𝐥𝐨𝐰.</b>\n\n"
    f"<b>DM FOR KEY:</b>{h(DEV_CONTACT)}\n\n"
    "⏳ <b>𝐘𝐨𝐮𝐫 𝐚𝐜𝐜𝐞𝐬𝐬 𝐫𝐞𝐪𝐮𝐞𝐬𝐭 𝐢𝐬 𝐰𝐚𝐢𝐭𝐢𝐧𝐠 𝐟𝐨𝐫 𝐭𝐡𝐞 𝐨𝐰𝐧𝐞𝐫'𝐬 𝐚𝐩𝐩𝐫𝐨𝐯𝐚𝐥.</b>"
)


class Guard(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = event.from_user
        if not u:
            return
        is_msg = isinstance(event, Message)

        async def say(t, markup=None):
            if is_msg:
                await event.answer(t, reply_markup=markup)
            else:
                await event.answer(re.sub(r"<[^>]+>", "", t)[:190], show_alert=True)

        if is_owner(u.id):
            return await handler(event, data)
        if MAINT[0]:                       # 🛠 maintenance ON: any message / button press from a user shows the notice
            if is_msg:
                return await event.answer(h(MAINT_TEXT[0]))
            return await event.answer(MAINT_TEXT[0][:190], show_alert=True)
        # Let /start reach its handler so the welcome card is always shown first.
        if is_msg and event.text and event.text.split()[0].split("@")[0] == "/start":
            return await handler(event, data)
        # key entry is allowed for everyone (so a key holder can get in)
        row = db.execute("SELECT status FROM users WHERE user_id=?", (u.id,)).fetchone()
        st = row[0] if row else None
        if st == "banned":
            return await say("⛔ You are permanently banned from this bot by the owner.")
        st_now = await data["state"].get_state() if data.get("state") else None
        if st_now == S.vip_key.state or (not is_msg and (event.data or "") == "vip_enter"):
            return await handler(event, data)
        if st == "approved":
            if is_msg and event.text in ADMIN_ONLY_TEXT:
                return await say("⛔ Admin only.")
            if not is_msg and (event.data or "").startswith("adm"):
                return await say("⛔ Admin only.")
            return await handler(event, data)
        if st == "rejected":
            return await say("❌ Your access request was rejected by the bot owner.\n\n" + ACCESS_KEY_PROMPT, VIP_BTN)
        if st == "revoked":
            return await say("🚫 Your access has been revoked by the bot owner.\n\n" + ACCESS_KEY_PROMPT, VIP_BTN)
        if st == "pending":
            return await say("⏳ Your request is still waiting for the owner's approval.\n\n" + ACCESS_KEY_PROMPT, VIP_BTN)
        # new user -> send request to admin
        db.execute("INSERT OR REPLACE INTO users(user_id,name,username,status) VALUES(?,?,?,?)",
                   (u.id, u.full_name, u.username or "", "pending"))
        db.commit()
        await say("🔐 Bot authorization request sent!\n\nWaiting for the bot owner to approve you. You'll be notified here.\n\n" + ACCESS_KEY_PROMPT, VIP_BTN)
        try:
            uname = f"@{h(u.username)}" if u.username else "—"
            await notify_owners(data["bot"], f"🔔 New access request\n\n👤 Name: {h(u.full_name)}\n🔗 Username: {uname}\n🆔 ID: {u.id}",
                reply_markup=ikb([("✅ Accept", f"adm:ap:{u.id}", "success"), ("❌ Reject", f"adm:rj:{u.id}", "danger")]))
        except Exception as e:
            log.warning("owner notify failed: %r", e)


class ActivityAuditMW(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user:
            if isinstance(event, Message):
                raw = (event.text or event.caption or "").strip()
                # Keep only command/button labels; never store arbitrary user message content.
                label = raw.splitlines()[0][:100] if raw.startswith("/") or raw in {
                    B_CLIENTS, B_ADD, B_JVC, B_LVC, B_JOIN, B_REACT, B_AR, B_AV, B_AUTOVC,
                    B_ACC, B_ADMIN, B_STATUS, B_RESTART, B_UPTIME, B_FIND,
                    B_SETTINGS, B_INFO, B_PING, B_CLEARAUTO, B_BROADCAST,
                    B_ADMTOOLS, B_PIN, B_CACHE, B_DEV, B_CUSTOM_INBOX, B_NEXUS
                } else ("media/message" if event.photo or event.video or event.document or event.voice else "")
                if label:
                    log_activity(user.id, "interaction", label)
            elif isinstance(event, CallbackQuery) and event.data:
                log_activity(user.id, "button", event.data[:100])
        return await handler(event, data)


dp = Dispatcher(storage=MemoryStorage())
dp.message.outer_middleware(ActivityAuditMW())
dp.callback_query.outer_middleware(ActivityAuditMW())
dp.message.outer_middleware(Guard())
dp.callback_query.outer_middleware(Guard())

# ---------- self-healing / global error reporting ----------
_ERROR_ALERT_COOLDOWN = {}
_ERROR_ALERT_WINDOW = 60  # seconds; prevent alert floods


def _safe_error_text(exc):
    """Keep diagnostics useful without leaking tokens, session strings or credentials."""
    raw = f"{type(exc).__name__}: {exc}"
    raw = re.sub(r"(?i)(bot\d+:[A-Za-z0-9_-]{20,})", "[BOT_TOKEN_REDACTED]", raw)
    raw = re.sub(r"(?i)(api_hash|api_key|password|session_string|enc_key)\s*[=:]\s*\S+", r"\1=[REDACTED]", raw)
    return raw[:1200]


async def _notify_error(bot, user_id, exc, where="update"):
    now = time.time()
    key = (user_id, type(exc).__name__)
    if now - _ERROR_ALERT_COOLDOWN.get(key, 0) < _ERROR_ALERT_WINDOW:
        return
    _ERROR_ALERT_COOLDOWN[key] = now
    details = _safe_error_text(exc)
    try:
        await notify_owners(bot, "🚨 <b>Bot error alert</b>\n"
            f"📍 জায়গা: <code>{h(where)}</code>\n"
            f"👤 User ID: <code>{user_id or 'unknown'}</code>\n"
            f"⚠️ সমস্যা: <code>{h(details)}</code>\n"
            "🛠️ স্বয়ংক্রিয় recovery চেষ্টা করা হয়েছে যেখানে নিরাপদ।"
        )
    except Exception:
        log.exception("could not send error alert to owner")


@dp.errors()
async def global_error_handler(event: ErrorEvent):
    """Catch otherwise-unhandled aiogram update errors and inform user + owner."""
    exc = event.exception
    log.exception("unhandled Telegram update error", exc_info=(type(exc), exc, exc.__traceback__))
    update = event.update
    message = update.message or update.edited_message
    callback = update.callback_query
    user_id = None
    bot = None
    if message:
        user_id = message.from_user.id if message.from_user else None
        bot = message.bot
        try:
            await message.answer("⚠️ দুঃখিত! বটে সাময়িক সমস্যা হয়েছে। সমস্যাটি অ্যাডমিনকে জানানো হয়েছে। কিছুক্ষণ পর আবার চেষ্টা করুন।")
        except Exception:
            pass
    elif callback:
        user_id = callback.from_user.id
        bot = callback.bot
        try:
            await callback.answer("⚠️ সাময়িক সমস্যা হয়েছে। অ্যাডমিনকে জানানো হয়েছে।", show_alert=True)
        except Exception:
            pass
    if bot:
        await _notify_error(bot, user_id, exc, "aiogram update")
    return True


async def self_healing_supervisor(bot):
    """Recover persisted user clients; one bad DB row/client never kills the monitor."""
    while True:
        try:
            rows = db.execute("SELECT id, session, owner FROM clients").fetchall()
            for tg_id, encrypted_session, owner in rows:
                # A stale RUNNING entry must not hide a disconnected Telegram client.
                current = RUNNING.get(tg_id)
                if current is not None and getattr(current[0], "is_connected", False):
                    continue
                if current is not None:
                    log.warning("client %s is disconnected; cleaning up before recovery", tg_id)
                    await stop_client(tg_id)
                if DEAD_UNTIL.get(tg_id, 0) > time.time():
                    continue                                   # known-dead session: don't hammer Telegram
                try:
                    session = fernet.decrypt(encrypted_session).decode()
                    await start_client(session, tg_id, owner or OWNER_ID, only_if_down=True)
                    log.info("self-healing: client %s recovered", tg_id)
                    try:
                        await notify_owners(bot, f"✅ Auto-recovery সফল: Client <code>{tg_id}</code> আবার চালু হয়েছে।")
                    except Exception:
                        log.warning("owner recovery notification failed for client %s", tg_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    name = type(exc).__name__
                    if name in DEAD_SESSION_ERRORS:
                        DEAD_UNTIL[tg_id] = time.time() + 1800
                        nm = (db.execute("SELECT name FROM clients WHERE id=?", (tg_id,)).fetchone() or [tg_id])[0]
                        log.warning("client %s session is dead: %s", tg_id, name)
                        try:
                            await notify_owners(bot, f"🔴 <b>Account session dead</b>: {h(nm)} (<code>{tg_id}</code>)\n"
                                                             f"{h(DEAD_SESSION_ERRORS[name])}\n"
                                                             "ℹ️ Account list-এ থাকবে, কিন্তু আবার login দিতে হবে।")
                        except Exception:
                            pass
                    else:
                        log.warning("self-healing failed for client %s: %r", tg_id, exc)
                        await _notify_error(bot, OWNER_ID, exc, f"client recovery {tg_id}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("self-healing supervisor cycle failed")
            await _notify_error(bot, OWNER_ID, exc, "self-healing supervisor")
        await asyncio.sleep(20)


async def _run_guarded_background(name, factory, bot):
    """Keep essential background jobs alive if an unexpected exception escapes."""
    delay = 5
    while True:
        try:
            log.info("background task starting: %s", name)
            await factory()
            # These jobs are designed to run forever; an ordinary return is unexpected.
            raise RuntimeError(f"background task {name} stopped unexpectedly")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("background task crashed: %s", name)
            await _notify_error(bot, OWNER_ID, exc, f"background task {name}")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)
        else:
            delay = 5


async def _runtime_health_monitor(bot):
    """Check database and Telegram clients; recovery is delegated to supervisor."""
    while True:
        try:
            db.execute("SELECT 1").fetchone()
            disconnected = [tid for tid, (app, _calls, _owner) in list(RUNNING.items())
                            if not getattr(app, "is_connected", False)]
            for tid in disconnected:
                exc = ConnectionError(f"Telegram client {tid} is disconnected; supervisor will retry")
                await _notify_error(bot, OWNER_ID, exc, "client health check")
            cutoff = time.time() - (_ERROR_ALERT_WINDOW * 4)
            for key, stamp in list(_ERROR_ALERT_COOLDOWN.items()):
                if stamp < cutoff:
                    _ERROR_ALERT_COOLDOWN.pop(key, None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("runtime health check failed")
            await _notify_error(bot, OWNER_ID, exc, "runtime health check")
        await asyncio.sleep(30)


# ---------- basic ----------
@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    # New/unapproved users see ONLY the VIP key prompt first.
    # Welcome text and the main menu are shown after approval/key activation
    # when the user sends /start again.
    await state.clear()
    uid = m.from_user.id

    if (not is_owner(uid)):
        row = db.execute("SELECT status FROM users WHERE user_id=?", (uid,)).fetchone()
        status = row[0] if row else None

        if status == "banned":
            return await m.answer("⛔ You are permanently banned from this bot by the owner.")

        if status != "approved":
            # Register first-time users and notify the owner once.
            if status is None:
                db.execute(
                    "INSERT OR REPLACE INTO users(user_id,name,username,status) VALUES(?,?,?,?)",
                    (uid, m.from_user.full_name, m.from_user.username or "", "pending")
                )
                db.commit()
                try:
                    uname = f"@{h(m.from_user.username)}" if m.from_user.username else "—"
                    await notify_owners(m.bot, f"🔔 New access request\n\n👤 Name: {h(m.from_user.full_name)}\n🔗 Username: {uname}\n🆔 ID: {uid}",
                        reply_markup=ikb([
                            ("✅ Accept", f"adm:ap:{uid}", "success"),
                            ("❌ Reject", f"adm:rj:{uid}", "danger")
                        ])
                    )
                except Exception as e:
                    log.warning("owner notify failed: %r", e)

            # No welcome message or main menu until the user is approved.
            return await m.answer(ACCESS_KEY_PROMPT, reply_markup=VIP_BTN)

    # Approved users and the owner see the welcome message first, then menu.
    await m.answer(WELCOME_TEXT)
    plan = "👑 Admin" if is_owner(uid) else ("💎 VIP" if is_vip(uid) else "🔐 Member")
    total, online = len(client_rows(uid)), len(user_clients(uid))
    await m.answer(hd("🎧", "Voice control", f"welcome, {h(m.from_user.first_name)}") +
                   tree(f"{plan}", f"📱 Accounts — <b>{total}</b>", f"🟢 Online — <b>{online}</b>") +
                   "\n\nChoose an action from the menu 👇", reply_markup=kb(uid))


@dp.message(Command("cancel"))
@dp.message(ANY(B_BACK))
async def cancel(m: Message, state: FSMContext):
    p = PENDING.pop(m.from_user.id, None)
    if p:
        t = p.get("task")
        if t and not t.done():
            t.cancel()
        try: await p["app"].disconnect()
        except Exception: pass
    await state.clear()
    await m.answer("❎ Cancelled.", reply_markup=kb(m.from_user.id))


@dp.message(Command("boldon"))
async def boldon(m: Message):
    if (not is_owner(m.from_user.id)):
        return
    BOLD_MODE[0] = True
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('bold','1')"); db.commit()
    await m.answer("🔛 Bold messages: ON")


@dp.message(Command("boldoff"))
async def boldoff(m: Message):
    if (not is_owner(m.from_user.id)):
        return
    BOLD_MODE[0] = False
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('bold','0')"); db.commit()
    await m.answer("🔚 Bold messages: OFF")


@dp.message(Command("setemoji"))
async def setemoji(m: Message, state: FSMContext):
    if (not is_owner(m.from_user.id)):
        return
    await state.set_state(S.emoji_pack)
    lst = "\n".join(f"{i}. {e}  {d}" for i, (e, d) in enumerate(SLOTS, 1))
    await m.answer(hd("💎", "Premium emoji setup", "owner account needs Telegram Premium") +
                   "Send ONE message with premium emoji in exactly this order (spaces between are fine):\n\n"
                   f"{lst}\n\nSend fewer to set only the first ones. /cancel to abort.", reply_markup=back_kb())


@dp.message(S.emoji_pack)
async def setemoji_do(m: Message, state: FSMContext):
    ents = [e for e in (m.entities or []) if e.type == "custom_emoji"]
    if not ents:
        return await m.answer("❌ No premium emoji found in that message. Send them again, or /cancel.")
    for e, (slot, _d) in zip(ents, SLOTS):
        PREMIUM[norm(slot)] = e.custom_emoji_id
        db.execute("INSERT OR REPLACE INTO premium(emoji,cid) VALUES(?,?)", (norm(slot), e.custom_emoji_id))
    db.commit()
    await state.clear()
    n = min(len(ents), len(SLOTS))
    await m.answer(hd("🎉", "Premium emoji saved", f"{n} of {len(SLOTS)} set") + "Menu and messages now use them.", reply_markup=kb(m.from_user.id))


@dp.message(Command("setpack"))
async def setpack(m: Message):
    if (not is_owner(m.from_user.id)):
        return
    args = (m.text or "").split()[1:]
    names = [re.sub(r".*/(?:addemoji|addstickers)/", "", a).strip("/ ") for a in args]
    if not names:
        return await m.answer(hd("💎", "Premium emoji pack", "one link = whole bot turns premium") +
                              "Send:\n<code>/setpack https://t.me/addemoji/PackName</code>\n\n"
                              "How to get a link: tap any premium emoji → tap its pack name → Share → Copy link.\n"
                              "You can give several packs, separated by a space.")
    by_emoji, pool, errs = {}, [], []
    for n in names:
        try:
            ss = await m.bot.get_sticker_set(n)
        except Exception as e:
            errs.append(f"{h(n)}: {h(e)}")
            continue
        for st in ss.stickers:
            cid = getattr(st, "custom_emoji_id", None)
            if cid:
                by_emoji.setdefault(norm(st.emoji or ""), cid)
                if cid not in pool:
                    pool.append(cid)
    if not pool:
        return await m.answer("❌ Could not read that pack (it must be a custom EMOJI pack).\n" + "\n".join(errs))
    chosen = {}
    for slot, _d in SLOTS:                       # 1) exact emoji match
        if norm(slot) in by_emoji:
            chosen[norm(slot)] = by_emoji[norm(slot)]
    exact = len(chosen)
    spare = [c for c in pool if c not in chosen.values()]
    for slot, _d in SLOTS:                       # 2) fill the rest from unused pack emoji
        if norm(slot) not in chosen and spare:
            chosen[norm(slot)] = spare.pop(0)
    for e, cid in by_emoji.items():              # 3) every other emoji the pack covers
        if e and e not in chosen:
            chosen[e] = cid
    for e, cid in chosen.items():
        PREMIUM[e] = cid
        db.execute("INSERT OR REPLACE INTO premium(emoji,cid) VALUES(?,?)", (e, cid))
    db.commit()
    await m.answer(hd("🎉", "Premium pack applied", f"{len(chosen)} emoji ready") +
                   f"💎 Exact matches — <b>{exact}</b>\n⚡ Filled from pack — <b>{len(chosen) - exact}</b>\n\n"
                   "Menu + all messages now use them.", reply_markup=kb(m.from_user.id))


@dp.message(Command("resetemoji"))
async def resetemoji(m: Message):
    if (not is_owner(m.from_user.id)):
        return
    PREMIUM.clear()
    db.execute("DELETE FROM premium"); db.commit()
    await m.answer("♻️ Premium emoji cleared.", reply_markup=kb(m.from_user.id))


@dp.message(Command("emojiid"))
async def emojiid_help(m: Message):
    if is_owner(m.from_user.id):
        await m.answer("Send me any premium emoji and I'll reply with its ID.")


def has_custom_emoji(m: Message):
    return is_owner(m.from_user.id) and any(e.type == "custom_emoji" for e in (m.entities or []))


@dp.message(StateFilter(None), has_custom_emoji)
async def emoji_ids(m: Message):
    lines = []
    for e in m.entities:
        if e.type == "custom_emoji":
            ch = e.extract_from(m.text)
            lines.append(f'{h(ch)} → <code>{e.custom_emoji_id}</code>')
    await m.answer("\n".join(lines) + '\n\nSaved automatically via /setemoji or /setpack — no code edit needed.')


# ---------- My Clients / Add Client ----------
def client_rows(uid):
    if is_owner(uid):
        return db.execute("SELECT id, name, phone, owner FROM clients ORDER BY id").fetchall()
    if is_vip(uid):
        _ids = [uid] + [o for o in OWNER_IDS if o != uid]
        return db.execute("SELECT id, name, phone, owner FROM clients WHERE owner IN (%s) ORDER BY id" % ",".join("?" * len(_ids)),
                          _ids).fetchall()
    return db.execute("SELECT id, name, phone, owner FROM clients WHERE owner=? ORDER BY id", (uid,)).fetchall()


@dp.message(ANY(B_CLIENTS))
async def my_clients(m: Message):
    uid = m.from_user.id
    rows = client_rows(uid)
    if not rows:
        return await m.answer(hd("📱", "Accounts", "nothing here yet") + "Tap <b>➕ Add Account</b> to log one in.")
    lines = []
    for i, (c, n, p, o) in enumerate(rows, 1):
        shared = (not is_owner(uid)) and is_owner(o)   # admin's account seen by a VIP user
        l = f"{i}. {'🟢' if c in RUNNING else '🔴'} {h(n)} | 📞 {'hidden' if shared else h(p)} | 🆔 {c}"
        if is_owner(uid):
            l += f" | 👥 {h(owner_name(o))}"
        elif shared:
            l += " | 🔒 VIP"
        lines.append(l)
    body = "\n".join(lines)
    if len(body) > 3500:
        body = body[:3500] + "\n…"
    on = sum(1 for r in rows if r[0] in RUNNING)
    await m.answer(hd("📱", f"Accounts · {len(rows)}", f"🟢 {on} online · 🔴 {len(rows) - on} offline") +
                   f"<blockquote expandable>{body}</blockquote>\n\n🧹 <code>/remove 3</code>")


@dp.message(ANY(B_ADD))
async def add_client_btn(m: Message):
    await m.answer(
        hd("➕", "Add account", "phone number + OTP, or QR (no code needed)") + "Tap a button to start.",
        reply_markup=ikb([("📱 Add by Phone Number", "add_phone", "primary")],
                         [("🔳 Add by QR (any country)", "add_qr", "primary")]))


def login_client(uid):
    return Client(f"login{uid}", api_id=API_ID, api_hash=API_HASH, in_memory=True, proxy=_proxy(),
                  device_model="Samsung Galaxy S23", system_version="Android 13",
                  app_version="10.14.5", lang_code="en")


def normalize_phone(raw):
    """-> (phone, error). Accepts +8801712345678, 8801712345678, 01712345678, 1712345678, 008801712345678,
    '+880 1712-345678', Bangla digits, and the common mistake +88001712345678 (extra 0)."""
    t = str(raw or "").strip().translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789"))
    has_plus = t.startswith("+")
    d = re.sub(r"\D", "", t)
    bad = ("❌ That doesn't look like a valid phone number.\n\nSend it with the country code, e.g.\n"
           "• Bangladesh: <code>+8801712345678</code> (no 0 after 880)\n• India: <code>+919876543210</code>\n\n"
           "Sending <code>01712345678</code> also works for Bangladesh.")
    if not d:
        return None, bad
    if d.startswith("00"):
        d = d[2:]
        has_plus = True
    if d.startswith("880"):                                   # Bangladesh
        nat = d[3:]
        if nat.startswith("0"):
            nat = nat[1:]
        if len(nat) != 10 or nat[0] != "1":
            return None, bad
        return "+880" + nat, None
    if not has_plus and d.startswith("01") and len(d) == 11:  # 01712345678
        return "+880" + d[1:], None
    if not has_plus and d.startswith("1") and len(d) == 10:   # 1712345678
        return "+880" + d, None
    if not 8 <= len(d) <= 15:
        return None, bad
    return "+" + d, None


def _tname(x):
    return str(getattr(x, "name", x)).split(".")[-1].upper() if x is not None else ""


# Telegram sometimes picks a delivery type a third-party client can't receive (Firebase SMS = only official apps).
_NO_DELIVERY = {"FIREBASE_SMS", "SETUP_EMAIL_REQUIRED"}
_WHERE = {"APP": "📲 Telegram app (the 'Telegram' service chat on any device logged in)",
          "SMS": "💬 SMS", "CALL": "📞 phone call", "FLASH_CALL": "📞 flash call",
          "MISSED_CALL": "📞 missed call (last digits)", "FRAGMENT_SMS": "💎 Fragment SMS",
          "FIREBASE_SMS": "⚠️ Firebase SMS (can't be received by a bot)", "EMAIL_CODE": "📧 email",
          "SMS_WORD": "💬 SMS (word)", "SMS_PHRASE": "💬 SMS (phrase)",
          "SETUP_EMAIL_REQUIRED": "📧 email setup required (not supported here)"}


async def skip_undeliverable(app, phone, sent):
    """If Telegram chose a method this bot can't receive, ask for the next one (plain SMS / call) automatically."""
    for _ in range(3):
        if _tname(sent.type) not in _NO_DELIVERY or not sent.next_type:
            break
        try:
            await asyncio.sleep(1)
            sent = await app.resend_code(phone, sent.phone_code_hash)
        except Exception as e:
            log.warning("auto-switch of the code method failed: %r", e)
            break
    return sent


async def request_code(app, phone):
    return await skip_undeliverable(app, phone, await app.send_code(phone))


def code_where(sent):
    t = _tname(sent.type)
    n = _tname(sent.next_type) if sent.next_type else None
    txt = f"Code sent via: {_WHERE.get(t, t)}"
    if n:
        txt += f"\nNext option after /resend: {_WHERE.get(n, n)}"
    tm = getattr(sent, "timeout", None)
    if tm:
        txt += f"\n⏱ /resend works after about {tm}s"
    if t in _NO_DELIVERY:
        txt += "\n⚠️ This method can't reach a bot - use the QR button below."
    return txt


_LOGIN_ERRORS = {
    "PhoneNumberInvalid": "The number is not valid. Bangladesh format: +8801712345678 (no 0 after 880).",
    "PhoneNumberBanned": "This number is banned by Telegram.",
    "PhoneNumberFlood": "Too many code requests for this number. Wait a few hours (up to 24h) or use QR login.",
    "PhoneNumberUnoccupied": "There is no Telegram account on this number.",
    "ApiIdInvalid": "API_ID / API_HASH are wrong - check the Variables.",
    "ApiIdPublishedFlood": "This API_ID is rate-limited by Telegram. Create a fresh API_ID at my.telegram.org.",
    "TimeoutError": "Telegram did not answer in time (network / IP problem). Try again.",
}


def login_error_text(e):
    name = e.__class__.__name__
    hint = _LOGIN_ERRORS.get(name)
    return ((f"❌ {hint}\n\n" if hint else "") + f"Details: {h(name)}: {h(e)}\n"
            "Try again, tap 🔙 Back, or use 🔳 Add by QR (works without a code).")


QR_BTN = ikb([("🔳 Use QR instead (no code needed)", "add_qr", "primary")])

_ESC_MIN, _ESC_PAD = 30, 5      # auto-escalation: wait at least this many seconds (+pad) before the next method


async def _auto_escalate(m, uid, sent):
    """If nobody typed a code after Telegram's own resend timeout, ask for the next delivery method
    (Telegram app -> SMS -> call) automatically, up to 2 times. Stops as soon as the user types a code."""
    p = PENDING.get(uid)
    try:
        for _ in range(2):
            wait = int(getattr(sent, "timeout", 0) or 60)
            await asyncio.sleep(max(_ESC_MIN, min(wait, 120)) + _ESC_PAD)
            if not p or PENDING.get(uid) is not p or p.get("typed") or not sent.next_type:
                return
            try:
                sent = await p["app"].resend_code(p["phone"], p["hash"])
                sent = await skip_undeliverable(p["app"], p["phone"], sent)
            except Exception as e:
                log.info("auto-escalation stopped: %r", e)
                return
            p["hash"] = sent.phone_code_hash
            await m.answer("🔁 No code typed yet - I automatically asked Telegram for the next method.\n\n"
                           f"{h(code_where(sent))}\n\nType the newest code like <code>1-2-3-4-5</code>.",
                           reply_markup=QR_BTN)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("auto-escalation failed")


@dp.callback_query(F.data == "add_phone")
async def add_phone(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.phone)
    await c.message.answer(
        "📱 Add by Phone Number\n\nSend the Telegram account phone number with country code, e.g. +1234567890.\n\n"
        "Tap 🔙 Back to cancel, or send /cancel to abort.", reply_markup=back_kb())
    await c.answer()


@dp.callback_query(F.data == "add_qr")
async def add_qr(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    old = PENDING.pop(uid, None)
    if old:
        t = old.get("task")
        if t and not t.done():
            t.cancel()
        try: await old["app"].disconnect()
        except Exception: pass
    await state.set_state(S.qr)
    await c.answer()
    app = login_client(uid)
    try:
        await app.connect()
    except Exception as e:
        return await c.message.answer(f"❌ Connect failed: {h(e.__class__.__name__)}: {h(e)}")
    p = dict(app=app, phone="QR", hash=None)
    PENDING[uid] = p
    p["task"] = asyncio.create_task(qr_flow(c.message, state, p, uid))
    await c.message.answer(
        "🔳 <b>QR login</b>\n\nA QR image is coming. On the phone where this account is already logged in:\n"
        "Telegram → Settings → Devices → <b>Link Desktop Device</b> → scan the QR.\n\n"
        "No SMS / OTP needed, works for any country.\nSend /cancel to abort.", reply_markup=back_kb())


async def qr_flow(msg: Message, state: FSMContext, p, uid):
    import qrcode
    app = p["app"]
    try:
        if QRLogin is None:
            raise RuntimeError("QR login needs kurigram: pip uninstall -y pyrogram && pip install -U kurigram")
        ql = QRLogin(app, [])
        await ql.recreate()
        for _ in range(8):                      # ~8 QR refreshes (each QR lives ~30s)
            img = qrcode.make(ql.url)
            buf = io.BytesIO(); img.save(buf, format="PNG")
            photo = await msg.answer_photo(BufferedInputFile(buf.getvalue(), "qr.png"),
                                           caption="📷 Scan this QR (expires in ~30s, a new one will follow)")
            try:
                await ql.wait()
                break
            except (asyncio.TimeoutError, AuthTokenExpired):
                try: await photo.delete()
                except Exception: pass
                await ql.recreate()
            except SessionPasswordNeeded:
                await state.set_state(S.pwd)
                return await msg.answer("🔐 2-Step Verification is enabled.\n\nSend your account password.")
        else:
            raise TimeoutError("QR not scanned in time")
        await finish_login(msg, state, p, uid)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        PENDING.pop(uid, None)
        try: await app.disconnect()
        except Exception: pass
        await state.clear()
        await msg.answer(f"❌ QR login failed: {h(e.__class__.__name__)}: {h(e)}", reply_markup=kb(uid))


@dp.message(Command("ban"))
async def ban_cmd(m: Message):
    if (not is_owner(m.from_user.id)):
        return
    args = (m.text or "").split()[1:]
    if not args or not args[0].lstrip("-").isdigit():
        return await m.answer("Usage: /ban USER_ID\n(get the ID from 👥 Users in the admin panel, or from a forwarded message)")
    uid = int(args[0])
    if is_owner(uid):
        return await m.answer("❌ You can't ban yourself.")
    db.execute("INSERT INTO users(user_id,name,username,status) VALUES(?,?,?,'banned') "
               "ON CONFLICT(user_id) DO UPDATE SET status='banned'", (uid, str(uid), ""))
    db.execute("DELETE FROM vip_users WHERE user_id=?", (uid,))
    db.commit()
    try:
        await m.bot.send_message(uid, "⛔ You have been permanently banned from this bot by the owner.")
    except Exception:
        pass
    await m.answer(f"🚫 User {uid} banned.")


@dp.message(Command("unban"))
async def unban_cmd(m: Message):
    if (not is_owner(m.from_user.id)):
        return
    args = (m.text or "").split()[1:]
    if not args or not args[0].lstrip("-").isdigit():
        return await m.answer("Usage: /unban USER_ID")
    uid = int(args[0])
    row = db.execute("SELECT status FROM users WHERE user_id=?", (uid,)).fetchone()
    if not row or row[0] != "banned":
        return await m.answer("That user isn't banned.")
    db.execute("UPDATE users SET status='rejected' WHERE user_id=?", (uid,))  # back to normal (must request access again)
    db.commit()
    try:
        await m.bot.send_message(uid, "✅ Your ban has been lifted. Send /start to request access again.")
    except Exception:
        pass
    await m.answer(f"✅ User {uid} unbanned.")


@dp.message(Command("deleteuser"))
async def deleteuser_cmd(m: Message):
    # Permanent user cleanup; owner account is protected.
    if (not is_owner(m.from_user.id)):
        return
    args = (m.text or "").split()[1:]
    if not args or not args[0].lstrip("-").isdigit():
        return await m.answer("Usage: /deleteuser USER_ID\nExample: /deleteuser 123456789")

    uid = int(args[0])
    if is_owner(uid):
        return await m.answer("❌ Owner account cannot be deleted.")

    exists = db.execute(
        "SELECT 1 FROM users WHERE user_id=? UNION SELECT 1 FROM clients WHERE owner=? "
        "UNION SELECT 1 FROM vip_users WHERE user_id=? UNION SELECT 1 FROM auto2 WHERE owner=? LIMIT 1",
        (uid, uid, uid, uid)
    ).fetchone()
    if not exists:
        return await m.answer("ℹ️ এই User ID-এর কোনো রেকর্ড পাওয়া যায়নি।")

    # Stop all active Telegram clients owned by this user before deleting DB rows.
    client_ids = [r[0] for r in db.execute("SELECT id FROM clients WHERE owner=?", (uid,)).fetchall()]
    for tg_id, (_app, _calls, owner) in list(RUNNING.items()):
        if owner == uid and tg_id not in client_ids:
            client_ids.append(tg_id)
    for tg_id in client_ids:
        await stop_client(tg_id)

    # Cancel any unfinished phone/QR login session for this bot user.
    pending = PENDING.pop(uid, None)
    if pending:
        task = pending.get("task")
        if task and not task.done():
            task.cancel()
        try:
            await pending["app"].disconnect()
        except Exception:
            pass

    try:
        db.execute("BEGIN")
        db.execute("DELETE FROM clients WHERE owner=?", (uid,))
        db.execute("DELETE FROM auto2 WHERE owner=?", (uid,))
        db.execute("DELETE FROM autovc WHERE owner=?", (uid,))
        db.execute("DELETE FROM vip_users WHERE user_id=?", (uid,))
        # Keep key history, but revoke keys previously assigned to this user.
        db.execute("UPDATE access_keys SET status='revoked', used_by=NULL WHERE used_by=?", (uid,))
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()
    except Exception:
        db.rollback()
        log.exception("deleteuser failed for %s", uid)
        return await m.answer("❌ ইউজার ডিলিট করা যায়নি। লগ চেক করো।")

    for key in [k for k in list(AUTO_REACT) if k[0] == uid]:
        AUTO_REACT.pop(key, None)
    for key in [k for k in list(AUTO_VIEW) if k[0] == uid]:
        AUTO_VIEW.discard(key)
    for key in [k for k in list(AUTO_VC) if k[0] == uid]:
        AUTO_VC.pop(key, None)
    for key in [k for k in list(SEEN) if k[0] in client_ids]:
        SEEN.pop(key, None)

    await m.answer(f"🗑️ User <code>{uid}</code> এবং তার সংরক্ষিত ডেটা সফলভাবে ডিলিট করা হয়েছে।")


@dp.message(Command("remove"))
async def remove_cmd(m: Message):
    rows = client_rows(m.from_user.id)
    nums = [int(x) for x in (m.text or "").split()[1:] if x.isdigit()]
    nums = [n for n in nums if 1 <= n <= len(rows)]
    if not nums:
        return await m.answer("Usage: /remove NUMBER\nUse the number from the 📱 Accounts list. Several at once: /remove 2 5 7")
    names = []
    for n in sorted(set(nums)):
        cid, name, _p, own = rows[n - 1]
        if (not is_owner(m.from_user.id)) and own != m.from_user.id:
            continue   # VIP users can't remove the admin's accounts
        await stop_client(cid)
        db.execute("DELETE FROM clients WHERE id=?", (cid,))
        names.append(h(name))
    db.commit()
    await m.answer("🗑 Removed: " + ", ".join(names))


@dp.message(S.phone)
async def got_phone(m: Message, state: FSMContext):
    phone, err = normalize_phone(m.text)
    if err:
        return await m.answer(err)
    old = PENDING.pop(m.from_user.id, None)
    if old:
        try: await old["app"].disconnect()
        except Exception: pass
    await m.answer(f"⏳ Requesting a code for {h(phone)} ...")
    app = login_client(m.from_user.id)
    try:
        await app.connect()
        sent = await asyncio.wait_for(request_code(app, phone), 60)
    except FloodWait as e:
        try: await app.disconnect()
        except Exception: pass
        return await m.answer(f"⏳ Telegram says wait {e.value} seconds ({e.value // 60} min) before asking a code for this number. Do NOT retry until then.")
    except Exception as e:
        try: await app.disconnect()
        except Exception: pass
        log.exception("send_code failed")
        return await m.answer(login_error_text(e))
    PENDING[m.from_user.id] = dict(app=app, phone=phone, hash=sent.phone_code_hash)
    PENDING[m.from_user.id]["task"] = asyncio.create_task(_auto_escalate(m, m.from_user.id, sent))
    await state.set_state(S.otp)
    await m.answer(
        f"🔑 Code requested for {h(phone)}\n\n{h(code_where(sent))}\n\n"
        "Type the code with dashes so Telegram doesn't expire it: <code>1-2-3-4-5</code>\n"
        "Code not arriving? I will automatically try the next method (SMS / call) after about a minute, "
        "or send /resend yourself. QR button below needs no code.\n\n"
        "Tap 🔙 Back to cancel, or send /cancel to abort.", reply_markup=QR_BTN)


@dp.message(Command("resend"), S.otp)
async def resend_code_cmd(m: Message):
    p = PENDING.get(m.from_user.id)
    if not p:
        return await m.answer("❌ No login in progress. Send the phone number again.")
    try:
        sent = await p["app"].resend_code(p["phone"], p["hash"])
        sent = await skip_undeliverable(p["app"], p["phone"], sent)
    except FloodWait as e:
        return await m.answer(f"⏳ Wait {e.value} seconds before resending.")
    except SendCodeUnavailable:
        return await m.answer("❌ Telegram has no more delivery methods left for this number "
                               "(it already tried everything available). This number can't be verified "
                               "from this bot. Try 🔳 Add by QR instead if the account is logged in on any phone.",
                              reply_markup=QR_BTN)
    except Exception as e:
        return await m.answer(f"❌ Resend failed: {h(e.__class__.__name__)}: {h(e)}", reply_markup=QR_BTN)
    p["hash"] = sent.phone_code_hash
    await m.answer(f"🔁 New code requested.\n\n{h(code_where(sent))}\n\nType it like <code>1-2-3-4-5</code>.",
                   reply_markup=QR_BTN)


async def finish_login(m: Message, state: FSMContext, p, uid=None):
    uid = uid or m.from_user.id
    app = p["app"]
    session = await app.export_session_string()
    me = await app.get_me()
    await app.disconnect()
    name = " ".join(x for x in [me.first_name, me.last_name] if x) or "NoName"
    if p["phone"] == "QR":
        p["phone"] = ("+" + me.phone_number) if getattr(me, "phone_number", None) else "QR"
    db.execute("INSERT OR REPLACE INTO clients(id,name,phone,session,owner) VALUES(?,?,?,?,?)",
               (me.id, name, p["phone"], fernet.encrypt(session.encode()), uid))
    db.commit()
    log_activity(uid, "account_added", f"{name} · Telegram ID {me.id}")
    if (not is_owner(uid)):
        await notify_owner_activity(m.bot, m.from_user, "account_added",
                                    f"Account: {name} · Telegram ID: {me.id} · Phone: {p['phone']}")
    await start_client(session, me.id, uid)
    PENDING.pop(uid, None)
    await state.clear()
    await m.answer(f"✅ Account added!\n\n👤 Name: {h(name)}\n📞 Phone: {h(p['phone'])}\n🆔 ID: {me.id}",
                   reply_markup=kb(uid))


@dp.message(S.otp)
async def got_otp(m: Message, state: FSMContext):
    p = PENDING.get(m.from_user.id)
    code = "".join(re.findall(r"\d", m.text))
    if not p or len(code) < 5:
        return await m.answer("❌ Couldn't find a valid code. Send it again.")
    p["typed"] = True                      # user has a code -> stop the automatic resend
    try:
        await p["app"].sign_in(p["phone"], p["hash"], code)
    except SessionPasswordNeeded:
        await state.set_state(S.pwd)
        return await m.answer("🔐 2-Step Verification is enabled.\n\nSend your account password.")
    except (PhoneCodeInvalid, PhoneCodeExpired) as e:
        return await m.answer(f"❌ {e.__class__.__name__}. Send the correct code, or /cancel and retry.")
    except Exception as e:
        return await m.answer(f"❌ Login failed: {h(e)}")
    await finish_login(m, state, p)


@dp.message(S.pwd)
async def got_pwd(m: Message, state: FSMContext):
    p = PENDING.get(m.from_user.id)
    try:
        await p["app"].check_password(m.text.strip())
    except PasswordHashInvalid:
        return await m.answer("❌ Wrong password. Try again.")
    except Exception as e:
        return await m.answer(f"❌ Login failed: {h(e)}")
    try: await m.delete()  # remove password from chat
    except Exception: pass
    await finish_login(m, state, p)


# ---------- Join Channel ----------
@dp.message(ANY(B_JOIN))
async def join_ask(m: Message, state: FSMContext):
    await state.set_state(S.join)
    await m.answer(
        hd("🚀", "Join channel") + "Send the username or invite link.\n\n"
        "• Public: @username or https://t.me/username\n• Private: https://t.me/+InviteHash\n\n"
        "All your clients will attempt to join.\n\nSend /cancel to abort.", reply_markup=back_kb())


@dp.message(S.join)
async def join_do(m: Message, state: FSMContext):
    target = parse_target(m.text)
    await state.clear()
    await m.answer("⏳ Joining...")
    ok, fail, secs = await for_all(m.from_user.id, lambda app, _: app.join_chat(target))
    await m.answer(report(ok, fail, secs, "Joined"), reply_markup=kb(m.from_user.id))


# ---------- Voice chat ----------
@dp.message(ANY(B_JVC))
async def jvc_ask(m: Message, state: FSMContext):
    await state.set_state(S.jvc)
    await m.answer(
        hd("🎧", "Voice join") + "Send the username or Chat ID.\n\n"
        "• Public: @username or https://t.me/username\n"
        "• Private: Chat ID (e.g. -1001234567890) or https://t.me/c/1234567890\n\n"
        "⚠️ For private groups/channels: use 🚀 Join Channel first, then come here with the Chat ID.\n"
        "⚠️ Invite links (t.me/+...) are not supported here — use the Chat ID instead.\n\nSend /cancel to abort.",
        reply_markup=back_kb())


@dp.message(S.jvc)
async def jvc_do(m: Message, state: FSMContext):
    chat = parse_target(m.text)
    if isinstance(chat, str) and chat.startswith("https://t.me/+"):
        return await m.answer("⚠️ Invite links aren't supported here. Send the Chat ID.")
    return await nx_join_choose(m, state, chat)     # next: how many accounts + speed (ALL = join with everyone)


@dp.message(ANY(B_LVC))
async def lvc_ask(m: Message, state: FSMContext):
    await state.set_state(S.lvc)
    await m.answer(hd("🔇", "Voice leave") + "Send the username or Chat ID.\n\nSend /cancel to abort.", reply_markup=back_kb())


@dp.message(S.lvc)
async def lvc_do(m: Message, state: FSMContext):
    chat = parse_target(m.text)
    await state.clear()

    async def fn(app, calls):
        await vc_leave(app, calls, chat)

    await m.answer("⏳ Leaving voice chat...")
    try:
        _cid = chat if isinstance(chat, int) else await resolve_chat_id(m.from_user.id, chat)
        if (m.from_user.id, _cid) in AUTO_VC:
            auto_mark_left(m.from_user.id, _cid)       # Auto Call stays ON, but won't pull accounts back into this call
    except Exception:
        pass
    ok, fail, secs = await for_all(m.from_user.id, fn, sem=_LEAVE_SEM,
                                   jitter=(min(LEAVE_DELAY_MIN, LEAVE_DELAY_MAX), max(LEAVE_DELAY_MIN, LEAVE_DELAY_MAX)))
    details = f"chat={chat}; success={ok}; failed={fail}"
    log_activity(m.from_user.id, "voice_leave", details)
    await notify_owner_activity(m.bot, m.from_user, "voice_leave", details)
    await m.answer(report(ok, fail, secs, "Left VC"), reply_markup=kb(m.from_user.id))


# ---------- Send Reaction ----------
@dp.message(ANY(B_REACT))
async def react_ask(m: Message, state: FSMContext):
    await state.set_state(S.react_link)
    await m.answer(hd("💫", "React") + "Send the post link, e.g. https://t.me/channel/123\n\nSend /cancel to abort.", reply_markup=back_kb())


@dp.message(S.react_link)
async def react_link(m: Message, state: FSMContext):
    post = parse_post(m.text)
    if not post:
        return await m.answer("❌ Invalid post link. Try again.")
    await state.update_data(post=post)
    await state.set_state(S.react_emoji)
    await m.answer("Now send the emoji to react with (e.g. 👍 💫 🔥).")


@dp.message(S.react_emoji)
async def react_do(m: Message, state: FSMContext):
    chat, mid = (await state.get_data())["post"]
    emoji = m.text.strip()
    await state.clear()

    async def fn(app, _):
        await app.get_chat(chat)
        await app.send_reaction(chat, mid, emoji)

    ok, fail, secs = await for_all(m.from_user.id, fn)
    await m.answer(report(ok, fail, secs, "Reacted"), reply_markup=kb(m.from_user.id))


# ---------- Auto React / Auto View ----------
def auto_list(uid):
    r = ", ".join(f"{c} {h(e)}" for (o, c), e in AUTO_REACT.items() if o == uid) or "none"
    v = ", ".join(str(c) for (o, c) in AUTO_VIEW if o == uid) or "none"
    return f"⚡ Auto React: {r}\n👀 Auto View: {v}"


async def resolve_chat_id(uid, target):
    if isinstance(target, int):
        return target
    for _, (app, _c, _o) in user_clients(uid):
        return (await app.get_chat(target)).id
    raise RuntimeError("No clients logged in")


@dp.message(ANY(B_AR))
async def ar_ask(m: Message, state: FSMContext):
    await state.set_state(S.ar_chat)
    await m.answer(hd("⚡", "Auto react") + f"{auto_list(m.from_user.id)}\n\nSend the channel username/Chat ID to enable.\n"
                   "Add <code>off</code> after it to disable, e.g. <code>@channel off</code>.\n\nSend /cancel to abort.",
                   reply_markup=back_kb())


@dp.message(S.ar_chat)
async def ar_chat(m: Message, state: FSMContext):
    uid = m.from_user.id
    off = m.text.strip().lower().endswith(" off")
    try:
        chat = await resolve_chat_id(uid, parse_target(m.text.rsplit(" ", 1)[0] if off else m.text))
    except Exception as e:
        return await m.answer(f"❌ {h(e)}")
    if off:
        AUTO_REACT.pop((uid, chat), None)
        db.execute("DELETE FROM auto2 WHERE owner=? AND kind='react' AND chat_id=?", (uid, str(chat))); db.commit()
        await state.clear()
        return await m.answer("⚡ Auto React disabled.", reply_markup=kb(uid))
    await state.update_data(chat=chat)
    await state.set_state(S.ar_emoji)
    await m.answer("Send the emoji to auto-react with.")


@dp.message(S.ar_emoji)
async def ar_emoji(m: Message, state: FSMContext):
    uid = m.from_user.id
    chat = (await state.get_data())["chat"]
    emoji = m.text.strip()
    AUTO_REACT[(uid, chat)] = emoji
    db.execute("INSERT OR REPLACE INTO auto2 VALUES(?,'react',?,?)", (uid, str(chat), emoji)); db.commit()
    await state.clear()
    await m.answer(f"✅ Auto React enabled for {chat} with {h(emoji)}", reply_markup=kb(uid))


@dp.message(ANY(B_AV))
async def av_ask(m: Message, state: FSMContext):
    await state.set_state(S.av_chat)
    await m.answer(hd("👀", "Auto view") + f"{auto_list(m.from_user.id)}\n\nSend the channel username/Chat ID to enable.\n"
                   "Add <code>off</code> to disable, e.g. <code>@channel off</code>.\n\nSend /cancel to abort.", reply_markup=back_kb())


@dp.message(S.av_chat)
async def av_chat(m: Message, state: FSMContext):
    uid = m.from_user.id
    off = m.text.strip().lower().endswith(" off")
    try:
        chat = await resolve_chat_id(uid, parse_target(m.text.rsplit(" ", 1)[0] if off else m.text))
    except Exception as e:
        return await m.answer(f"❌ {h(e)}")
    if off:
        AUTO_VIEW.discard((uid, chat))
        db.execute("DELETE FROM auto2 WHERE owner=? AND kind='view' AND chat_id=?", (uid, str(chat)))
    else:
        AUTO_VIEW.add((uid, chat))
        db.execute("INSERT OR REPLACE INTO auto2 VALUES(?,'view',?,'')", (uid, str(chat)))
    db.commit()
    await state.clear()
    await m.answer(f"👀 Auto View {'disabled' if off else 'enabled'} for {chat}", reply_markup=kb(uid))
    if off:
        for k in [k for k in SEEN if k[1] == chat and k[2] == "v"]:
            SEEN.pop(k, None)
        return
    ok = fail = 0
    err = ""
    for tg_id, (app, _c, _o) in user_clients(uid):
        try:
            SEEN[(tg_id, chat, "v")] = set(await recent_ids(app, chat))   # baseline: only NEW posts get views
            ok += 1
        except Exception as e:
            fail += 1
            err = repr(e)
    await m.answer(f"👀 Ready for new posts\n✅ OK: {ok} client(s)\n❌ Failed: {fail} client(s)"
                   + (f"\n\nError: {h(err)}\nMake sure these accounts joined the channel first." if err else
                      "\n\nEvery new post from now on will be viewed by all your clients."))


# ---------- CUSTOM SMS INBOX: one account OR all authorized connected accounts ----------
CUSTOM_INBOX_LAST_SEND = {}

@dp.message(ANY(B_CUSTOM_INBOX))
async def custom_inbox_start(m: Message, state: FSMContext):
    await state.clear()
    clients = user_clients(m.from_user.id)
    if not clients:
        return await m.answer(hd("📩", "Custom SMS Inbox") + "❌ আপনার নিয়ন্ত্রণে কোনো connected account online নেই। আগে Accounts থেকে account login করুন।", reply_markup=kb(m.from_user.id))
    rows = []
    for tg_id, (app, _calls, _owner) in clients[:20]:
        try:
            me = await app.get_me()
            label = f"{me.first_name or 'Account'} (@{me.username})" if me.username else f"{me.first_name or 'Account'} · {tg_id}"
        except Exception:
            label = f"Account · {tg_id}"
        rows.append([(label[:60], f"csi:account:{tg_id}", "primary")])
    rows.append([("🌐 ALL ACCOUNTS থেকে মেসেজ পাঠান", "csi:all", "success")])
    await m.answer(
        hd("📩", "Custom SMS Inbox", "choose one account or all accounts") +
        "কোন connected account থেকে মেসেজ পাঠাতে চান, সেটি বেছে নিন।\n\n"
        "👤 উপরের যেকোনো একটি account বেছে নিলে শুধু সেটি থেকে পাঠানো হবে।\n"
        "🌐 ALL ACCOUNTS বেছে নিলে আপনার অনুমোদিত সব connected account থেকে একই recipient-কে পাঠানো হবে।\n\n"
        "⚠️ শুধু সম্মত recipient-কে ব্যক্তিগত মেসেজ পাঠান। Telegram-এর rate limit/FloodWait হলে কোনো account থেকে পাঠানো ব্যর্থ হতে পারে।",
        reply_markup=ikb(*rows))

@dp.callback_query(F.data == "csi:all")
async def custom_inbox_choose_all(c: CallbackQuery, state: FSMContext):
    clients = user_clients(c.from_user.id)
    ids = [tg_id for tg_id, (app, _calls, _owner) in clients if getattr(app, "is_connected", False)]
    if not ids:
        return await c.answer("কোনো connected account online নেই।", show_alert=True)
    await state.clear()
    await state.update_data(custom_tg_ids=ids, custom_mode="all")
    await state.set_state(S.custom_target)
    await c.message.answer(
        f"🌐 ALL ACCOUNTS নির্বাচন করেছেন। মোট <b>{len(ids)}</b>টি connected account ব্যবহার হবে।\n\n"
        "👤 Recipient-এর Telegram username দিন (যেমন @username)।\n\n/cancel দিয়ে বাতিল করতে পারবেন।",
        reply_markup=back_kb())
    await c.answer()

@dp.callback_query(F.data.startswith("csi:account:"))
async def custom_inbox_choose_account(c: CallbackQuery, state: FSMContext):
    try:
        tg_id = int(c.data.split(":", 2)[2])
    except (ValueError, IndexError):
        return await c.answer("Invalid account", show_alert=True)
    allowed = dict(user_clients(c.from_user.id))
    if tg_id not in allowed:
        return await c.answer("এই account আপনার ব্যবহারের অনুমতিতে নেই।", show_alert=True)
    app = allowed[tg_id][0]
    if not getattr(app, "is_connected", False):
        return await c.answer("Account offline. আগে reconnect করুন।", show_alert=True)
    await state.clear()
    await state.update_data(custom_tg_id=tg_id, custom_tg_ids=[tg_id], custom_mode="single")
    await state.set_state(S.custom_target)
    await c.message.answer("👤 Recipient-এর Telegram username দিন (যেমন @username)।\n\n/cancel দিয়ে বাতিল করতে পারবেন।", reply_markup=back_kb())
    await c.answer()

@dp.message(S.custom_target)
async def custom_inbox_target(m: Message, state: FSMContext):
    raw = (m.text or "").strip()
    username = raw.removeprefix("https://t.me/").removeprefix("http://t.me/").removeprefix("t.me/").lstrip("@").split("/")[0]
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        return await m.answer("❌ সঠিক Telegram username দিন, যেমন @username।")
    data = await state.get_data()
    ids = data.get("custom_tg_ids") or ([data.get("custom_tg_id")] if data.get("custom_tg_id") else [])
    allowed = dict(user_clients(m.from_user.id))
    active = [tid for tid in ids if tid in allowed and getattr(allowed[tid][0], "is_connected", False)]
    if not active:
        await state.clear()
        return await m.answer("❌ নির্বাচিত account-গুলো এখন offline। আবার শুরু করুন।", reply_markup=kb(m.from_user.id))
    # Validate username against an authorized connected account. Store username so each
    # user session resolves the recipient in its own peer cache during the send step.
    try:
        user = await allowed[active[0]][0].get_users(username)
        if getattr(user, "is_bot", False):
            return await m.answer("❌ এই ফিচারে ব্যক্তিগত user account বেছে নিন, bot account নয়।")
        if getattr(user, "is_deleted", False):
            return await m.answer("❌ এই account আর ব্যবহারযোগ্য নয়। অন্য username দিন।")
    except Exception as exc:
        return await m.answer(f"❌ Username খুঁজে পাওয়া যায়নি: <code>{h(type(exc).__name__)}: {h(exc)}</code>\nআবার username দিন।")
    await state.update_data(custom_target_username=username, custom_target_name="@" + username, custom_tg_ids=active)
    await state.set_state(S.custom_payload)
    await m.answer(f"✅ Recipient: <b>@{h(username)}</b>\n\nএখন একটি মেসেজ পাঠান—Text, Photo, Video, Audio, Voice, Document, Animation, Video Note বা Sticker।\nএকটি মেসেজই পাঠানো হবে; Album/একাধিক ফাইল সমর্থিত নয়।", reply_markup=back_kb())

@dp.message(S.custom_payload)
async def custom_inbox_payload(m: Message, state: FSMContext):
    data = await state.get_data()
    media_obj = None
    kind = None
    extension = None
    if m.text and not m.text.startswith("/"):
        payload = {"kind": "text", "text": m.text}
        preview = f"📝 Text: {h(m.text[:700])}"
    else:
        candidates = [
            ("photo", m.photo[-1] if m.photo else None, ".jpg"),
            ("video", m.video, ".mp4"), ("audio", m.audio, ".mp3"),
            ("voice", m.voice, ".ogg"), ("video_note", m.video_note, ".mp4"),
            ("document", m.document, ".bin"), ("animation", m.animation, ".mp4"),
            ("sticker", m.sticker, ".webp"),
        ]
        for candidate_kind, obj, default_ext in candidates:
            if obj:
                kind, media_obj, extension = candidate_kind, obj, default_ext
                break
        if media_obj is None:
            return await m.answer("❌ এই ধরনের মেসেজ সমর্থিত নয়। Text, Photo, Video, Audio, Voice বা Document পাঠান।")
        original_name = getattr(media_obj, "file_name", None)
        if original_name:
            supplied_ext = os.path.splitext(original_name)[1].lower()
            if supplied_ext and len(supplied_ext) <= 10:
                extension = supplied_ext
        if kind == "sticker":
            if getattr(media_obj, "is_video", False): extension = ".webm"
            elif getattr(media_obj, "is_animated", False): extension = ".tgs"
        caption = m.caption or ""
        payload = {"kind": kind, "file_id": media_obj.file_id,
                   "file_name": original_name or f"telegram_media{extension}",
                   "extension": extension, "caption": caption,
                   "file_size": getattr(media_obj, "file_size", None)}
        size = payload.get("file_size")
        preview = f"📎 Media type: <b>{h(kind)}</b>"
        if size: preview += f"\nSize: <code>{size / (1024 * 1024):.2f} MB</code>"
        if caption: preview += f"\nCaption: {h(caption[:500])}"
    await state.update_data(custom_payload=payload)
    ids = data.get("custom_tg_ids") or [data.get("custom_tg_id")]
    mode_line = f"🌐 ALL ACCOUNTS · <b>{len(ids)}</b>টি account" if data.get("custom_mode") == "all" else f"👤 Single account · <code>{ids[0]}</code>"
    await m.answer(
        hd("🔎", "Confirm message") + f"Mode: {mode_line}\nTo: <b>{h(data.get('custom_target_name'))}</b>\n\n{preview}\n\n"
        "নিশ্চিত করুন: recipient আপনার কাছ থেকে এই মেসেজটি পেতে সম্মত।",
        reply_markup=ikb([("✅ Confirm & Send", "csi:send", "success"), ("❌ Cancel", "csi:abort", "danger")]))

@dp.callback_query(F.data == "csi:abort")
async def custom_inbox_abort(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.answer("❎ Custom Inbox send বাতিল করা হয়েছে।", reply_markup=kb(c.from_user.id))
    await c.answer("Cancelled")

@dp.callback_query(F.data == "csi:send")
async def custom_inbox_send(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    now = time.time()
    if now - CUSTOM_INBOX_LAST_SEND.get(uid, 0) < 10:
        return await c.answer("নিরাপত্তার জন্য ১০ সেকেন্ড অপেক্ষা করুন।", show_alert=True)
    data = await state.get_data()
    ids = data.get("custom_tg_ids") or ([data.get("custom_tg_id")] if data.get("custom_tg_id") else [])
    target_username = data.get("custom_target_username")
    payload = data.get("custom_payload") or {}
    allowed = dict(user_clients(uid))
    ids = [tid for tid in ids if tid in allowed and getattr(allowed[tid][0], "is_connected", False)]
    if not ids or not target_username or not payload:
        await state.clear()
        return await c.answer("Session expired বা account offline। আবার শুরু করুন।", show_alert=True)
    await c.answer("Sending…")
    temp_path = None
    ok, fail, errors = [], [], []
    try:
        kind = payload.get("kind")
        if kind != "text":
            file_info = await c.bot.get_file(payload["file_id"])
            extension = payload.get("extension") or ".bin"
            fd, temp_path = tempfile.mkstemp(prefix="custom_inbox_", suffix=extension)
            os.close(fd)
            await c.bot.download_file(file_info.file_path, destination=temp_path)
        for index, tg_id in enumerate(ids):
            app = allowed[tg_id][0]
            try:
                recipient = await app.get_users(target_username)
                if getattr(recipient, "is_bot", False) or getattr(recipient, "is_deleted", False):
                    raise ValueError("Recipient is not an available personal user account")
                target_id = recipient.id
                if kind == "text":
                    await app.send_message(target_id, payload["text"], parse_mode=None, disable_web_page_preview=True)
                else:
                    caption = payload.get("caption") or None
                    if kind == "photo": await app.send_photo(target_id, temp_path, caption=caption, parse_mode=None)
                    elif kind == "video": await app.send_video(target_id, temp_path, caption=caption, parse_mode=None, supports_streaming=True)
                    elif kind == "audio": await app.send_audio(target_id, temp_path, caption=caption, parse_mode=None)
                    elif kind == "voice": await app.send_voice(target_id, temp_path, caption=caption, parse_mode=None)
                    elif kind == "video_note": await app.send_video_note(target_id, temp_path)
                    elif kind == "document": await app.send_document(target_id, temp_path, caption=caption, parse_mode=None)
                    elif kind == "animation": await app.send_animation(target_id, temp_path, caption=caption, parse_mode=None)
                    elif kind == "sticker":
                        if extension == ".tgs": raise ValueError("Animated TGS sticker upload is not supported; send static WEBP or WEBM instead.")
                        await app.send_sticker(target_id, temp_path)
                    else: raise ValueError(f"Unsupported media type: {kind}")
                ok.append(tg_id)
            except FloodWait as exc:
                fail.append(tg_id)
                errors.append(f"{tg_id}: FloodWait {int(exc.value)}s")
            except Exception as exc:
                fail.append(tg_id)
                errors.append(f"{tg_id}: {type(exc).__name__}: {exc}")
                log.exception("custom inbox send failed for account %s", tg_id)
            if index < len(ids) - 1:
                await asyncio.sleep(max(1, DELAY))
        CUSTOM_INBOX_LAST_SEND[uid] = time.time()
        await state.clear()
        result = (f"✅ <b>Custom Inbox sending finished</b>\n\n👤 Recipient: <b>{h(data.get('custom_target_name'))}</b>\n"
                  f"📤 Successful accounts: <b>{len(ok)}</b>\n❌ Failed accounts: <b>{len(fail)}</b>\n"
                  f"📱 Total attempted: <b>{len(ids)}</b>")
        if ok: result += "\n\n✅ Success IDs: <code>" + h(", ".join(map(str, ok))[:1200]) + "</code>"
        if errors: result += "\n\n⚠️ Errors:\n<code>" + h("\n".join(errors)[:2500]) + "</code>"
        await c.message.answer(result, reply_markup=kb(uid))
    except Exception as exc:
        log.exception("custom inbox preparation failed")
        await c.message.answer(f"❌ পাঠানোর প্রস্তুতি ব্যর্থ: <code>{h(type(exc).__name__)}: {h(exc)}</code>\nআবার চেষ্টা করুন।")
    finally:
        if temp_path and os.path.exists(temp_path):
            try: os.remove(temp_path)
            except OSError: log.warning("Could not remove temporary media file: %s", temp_path)

# ---------- NEW: Status button ----------
@dp.message(ANY(B_STATUS))
async def status_btn(m: Message):
    uid = m.from_user.id
    rows = client_rows(uid)
    on = sum(1 for r in rows if r[0] in RUNNING)
    plan = "👑 Admin" if is_owner(uid) else ("💎 VIP" if is_vip(uid) else "🔐 Member")
    ar = sum(1 for (o, _c) in AUTO_REACT if o == uid)
    av = sum(1 for (o, _c) in AUTO_VIEW if o == uid)
    await m.answer(hd("📊", "Status", "live snapshot") +
                   tree(f"{plan}", f"📱 Accounts — <b>{len(rows)}</b>", f"🟢 Online — <b>{on}</b>",
                        f"🔴 Offline — <b>{len(rows) - on}</b>", f"⚡ Auto React chats — <b>{ar}</b>",
                        f"👀 Auto View chats — <b>{av}</b>"),
                   reply_markup=kb(uid))


# ---------- NEW: Uptime button ----------
@dp.message(ANY(B_UPTIME))
async def uptime_btn(m: Message):
    secs = int(time.time() - BOOT_TIME)
    d, rem = divmod(secs, 86400)
    hrs, rem = divmod(rem, 3600)
    mins, sec = divmod(rem, 60)
    parts = []
    if d: parts.append(f"{d}d")
    if hrs or d: parts.append(f"{hrs}h")
    parts.append(f"{mins}m")
    parts.append(f"{sec}s")
    await m.answer(hd("🕒", "Uptime", "since the bot last started") + tree("🕒 Running — <b>" + " ".join(parts) + "</b>"),
                   reply_markup=kb(m.from_user.id))


# ---------- NEW: Find User button (admin only) ----------
@dp.message(ANY(B_FIND))
async def find_ask(m: Message, state: FSMContext):
    await state.set_state(S.find_user)
    await m.answer(hd("🔍", "Find user", "search by ID or @username") + "Send a user ID or @username.\n\nSend /cancel to abort.",
                   reply_markup=back_kb())


@dp.message(S.find_user)
async def find_do(m: Message, state: FSMContext):
    await state.clear()
    q = (m.text or "").strip().lstrip("@")
    if q.isdigit():
        row = db.execute("SELECT user_id, name, username, status FROM users WHERE user_id=?", (int(q),)).fetchone()
    else:
        row = db.execute("SELECT user_id, name, username, status FROM users WHERE username=? COLLATE NOCASE", (q,)).fetchone()
    if not row:
        return await m.answer("❌ No matching user found.", reply_markup=kb(m.from_user.id))
    uid, name, uname, status = row
    n_acc = count("SELECT COUNT(*) FROM clients WHERE owner=?", uid)
    vip = "Yes" if is_vip(uid) else "No"
    icons = {"approved": "✅", "rejected": "❌", "revoked": "🚫", "banned": "⛔", "pending": "⏳"}
    await m.answer(hd("🔍", "User found") +
                   tree(f"👤 Name — <b>{h(name or '—')}</b>", f"🔗 Username — <b>{h('@' + uname) if uname else '—'}</b>",
                        f"🆔 ID — <b>{uid}</b>", f"{icons.get(status, '•')} Status — <b>{h(status)}</b>",
                        f"💎 VIP — <b>{vip}</b>", f"📱 Accounts — <b>{n_acc}</b>") +
                   f"\n\n🧰 <code>/ban {uid}</code>  ·  <code>/unban {uid}</code>", reply_markup=kb(m.from_user.id))


# ---------- NEW: Restart Accounts button ----------
@dp.message(ANY(B_RESTART))
async def restart_btn(m: Message):
    uid = m.from_user.id
    rows = db.execute("SELECT id, session, owner FROM clients WHERE id IN (SELECT id FROM clients WHERE owner=? OR ?=?)",
                       (uid, uid, OWNER_ID)).fetchall() if (not is_owner(uid)) and not is_vip(uid) else \
           db.execute("SELECT id, session, owner FROM clients").fetchall()
    # restrict to accounts this user is allowed to control
    allowed_ids = {tid for tid, _ in user_clients(uid)} | {r[0] for r in client_rows(uid)}
    rows = [r for r in rows if r[0] in allowed_ids]
    if not rows:
        return await m.answer("No accounts to restart.", reply_markup=kb(uid))
    await m.answer(f"⏳ Restarting {len(rows)} account(s)...")
    _rs = asyncio.Semaphore(START_CONCURRENCY)

    async def _one(tg_id, session_enc, owner):
        async with _rs:
            try:
                await start_client(fernet.decrypt(session_enc).decode(), tg_id, owner)
                return 1
            except Exception as e:
                log.warning("restart %s failed: %r", tg_id, e)
                return 0

    res = await asyncio.gather(*(_one(*r) for r in rows))
    ok = sum(res); fail = len(res) - ok
    await m.answer(f"🔄 Restart done.\n✅ OK: {ok}\n❌ Failed: {fail}", reply_markup=kb(uid))


# ---------- NEW: Broadcast button (admin only) ----------
@dp.message(ANY(B_BROADCAST))
async def broadcast_ask(m: Message, state: FSMContext):
    await state.set_state(S.broadcast)
    await m.answer(hd("📢", "Broadcast", "sent to every approved user") +
                   "Send the message to broadcast to all approved users.\n\nSend /cancel to abort.",
                   reply_markup=back_kb())


@dp.message(S.broadcast)
async def broadcast_do(m: Message, state: FSMContext):
    await state.clear()
    users = db.execute("SELECT user_id FROM users WHERE status='approved'").fetchall()
    ok = fail = 0
    for (uid,) in users:
        try:
            await m.bot.copy_message(uid, m.chat.id, m.message_id)
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await m.answer(f"📢 Broadcast sent.\n✅ Delivered: {ok}\n❌ Failed: {fail}", reply_markup=kb(m.from_user.id))


# ---------- NEW: My Info ----------
@dp.message(ANY(B_INFO))
async def my_info(m: Message):
    uid = m.from_user.id
    plan = "👑 Admin" if is_owner(uid) else ("💎 VIP" if is_vip(uid) else "🔐 Member")
    own = db.execute("SELECT COUNT(*) FROM clients WHERE owner=?", (uid,)).fetchone()[0]
    await m.answer(hd("🧮", "My info") +
                   tree(f"👤 Name — <b>{h(m.from_user.full_name)}</b>",
                        f"🔗 Username — <b>{h('@' + m.from_user.username) if m.from_user.username else '—'}</b>",
                        f"🆔 ID — <b>{uid}</b>", f"{plan}", f"📱 My accounts — <b>{own}</b>"),
                   reply_markup=kb(uid))


# ---------- NEW: Ping ----------
@dp.message(ANY(B_PING))
async def ping_btn(m: Message):
    t0 = time.time()
    sent = await m.answer("🏓 Pinging...")
    ms = int((time.time() - t0) * 1000)
    try:
        await sent.edit_text(hd("🏓", "Pong", f"{ms} ms"), reply_markup=None)
    except Exception:
        pass
    await m.answer("👆 Response time above.", reply_markup=kb(m.from_user.id))



# ---------- 🤖 AUTO CALL: when a voice chat starts in a watched channel/group, accounts join automatically ----------
def _peer_to_chat_id(peer):
    if peer is None:
        return None
    if hasattr(peer, "channel_id"):
        return int("-100" + str(peer.channel_id))
    if hasattr(peer, "chat_id"):
        return -int(peer.chat_id)
    return None


def _watchers_of(chat):
    return [o for (o, c) in AUTO_VC if c == chat]


async def _tell(uid, text):
    try:
        if BOT_INSTANCE:
            await BOT_INSTANCE.send_message(uid, text)
    except Exception:
        log.debug("auto call notify failed", exc_info=True)


async def _auto_vc_raw(client, update, users, chats):
    """Runs for every raw Telegram update of every account. Must stay very cheap."""
    try:
        if not AUTO_VC or not isinstance(update, praw.types.UpdateGroupCall):
            return
        chat = _peer_to_chat_id(getattr(update, "peer", None))
        if chat is None:
            cid = getattr(update, "chat_id", None)
            if cid is None:
                return
            chat = next((c for c in (int("-100" + str(cid)), -int(cid)) if _watchers_of(c)), None)
            if chat is None:
                return
        if not _watchers_of(chat):
            return
        call = update.call
        active = type(call).__name__ == "GroupCall"
        asyncio.create_task(auto_on_call(chat, getattr(call, "id", None) if active else None, active))
    except Exception:
        log.debug("auto vc raw handler failed", exc_info=True)


async def auto_on_call(chat, call_id, active):
    """Single place that decides: a NEW live call started -> everybody watching it joins."""
    if not active:
        if AUTO_CALL.pop(chat, None) is not None:
            for k in [k for k in AUTO_JOINED if k[1] == chat]:
                AUTO_JOINED.discard(k)
            for k in [k for k in AUTO_RETRY if k[1] == chat]:
                AUTO_RETRY.pop(k, None)
        for k in [k for k in AUTO_STOP if k[0] == chat]:
            AUTO_STOP.discard(k)
        return
    if AUTO_CALL.get(chat) == call_id:
        return                                  # same call, already handled (many accounts see the same update)
    AUTO_CALL[chat] = call_id
    for owner in _watchers_of(chat):
        asyncio.create_task(auto_join_run(owner, chat, call_id))


async def auto_join_run(owner, chat, call_id, first=True):
    """Put ALL of the owner's accounts into the call at the same time. Failed ones are retried."""
    t0 = time.time()
    if (chat, call_id) in AUTO_STOP:
        return                                  # user pressed Leave for this call
    if first:
        allowed, why, max_acc = check_vc_limit(owner, chat)     # counts ONE use per new call
        if not allowed:
            return await _tell(owner, f"🤖 <b>Auto Call</b> — {h(AUTO_VC.get((owner, chat), chat))}\n{why}")
    else:
        lim = key_limits(owner) if is_vip(owner) else None
        max_acc = lim["max_acc"] if lim else 0
        if AUTO_RETRY.get((owner, chat, call_id), 0) >= 3:
            return
    clients = user_clients(owner)
    if max_acc and max_acc > 0:
        clients = clients[:max_acc]
    todo = [(tid, v) for tid, v in clients if (tid, chat, call_id) not in AUTO_JOINED]
    if not first:
        if not todo:
            return
        AUTO_RETRY[(owner, chat, call_id)] = AUTO_RETRY.get((owner, chat, call_id), 0) + 1
    for tid, _v in todo:
        AUTO_JOINED.add((tid, chat, call_id))   # claim first so two triggers never double-join
    ok = 0
    last_err = ""

    async def one(tid, app, calls):
        nonlocal last_err
        async with _OP_SEM:
            try:
                await vc_join(app, calls, chat)
                return True
            except UserAlreadyParticipant:
                return True
            except FloodWait as e:
                await asyncio.sleep(min(e.value + 1, 30))
                last_err = "FloodWait"
                return False
            except Exception as e:
                if "already" in type(e).__name__.lower():
                    return True
                last_err = f"{type(e).__name__}: {e}"
                return False

    pending = todo
    for attempt in range(3):
        if not pending or AUTO_CALL.get(chat) != call_id or (chat, call_id) in AUTO_STOP:
            break
        res = await asyncio.gather(*(one(tid, v[0], v[1]) for tid, v in pending))
        ok += sum(1 for r in res if r)
        pending = [p for p, r in zip(pending, res) if not r]
        if pending and attempt < 2:
            await asyncio.sleep(1.0 + attempt)
    for tid, _v in pending:
        AUTO_JOINED.discard((tid, chat, call_id))   # failed -> can be retried by the poller next round
    log_activity(owner, "auto_vc_join", f"chat={chat}; success={ok}; failed={len(pending)}")
    if todo and (first or ok):
        await _tell(owner, f"🤖 <b>Auto Call</b> — {h(AUTO_VC.get((owner, chat), chat))}\n"
                           f"🎧 Call detected → ✅ <b>{ok}</b> joined · ❌ <b>{len(pending)}</b> failed · "
                           f"⏳ <b>{max(1, int(time.time() - t0))}s</b>"
                           + (f"\n⚠️ <code>{h(last_err[:120])}</code>" if pending and last_err else ""))


async def _active_call_id(app, chat):
    """Ask Telegram directly: is there a live call in this chat right now? Returns (known, call_id)."""
    peer = await app.resolve_peer(chat)
    if isinstance(peer, praw.types.InputPeerChannel):
        full = await app.invoke(praw.functions.channels.GetFullChannel(
            channel=praw.types.InputChannel(channel_id=peer.channel_id, access_hash=peer.access_hash)))
        call = getattr(full.full_chat, "call", None)
    elif isinstance(peer, praw.types.InputPeerChat):
        full = await app.invoke(praw.functions.messages.GetFullChat(chat_id=peer.chat_id))
        call = getattr(full.full_chat, "call", None)
    else:
        return False, None
    return True, (call.id if call else None)


async def auto_poll_loop():
    """Safety net: re-checks every few seconds so a missed update can never lose a call."""
    await asyncio.sleep(15)
    rr = 0
    while True:
        try:
            for chat in sorted({c for (_o, c) in AUTO_VC}):
                owners = _watchers_of(chat)
                pool = [v for o in owners for _t, v in user_clients(o) if getattr(v[0], "is_connected", False)]
                if not pool:
                    continue
                rr += 1
                app = pool[rr % len(pool)][0]
                try:
                    known, cid = await _active_call_id(app, chat)
                    if known:
                        if cid is None:
                            AUTO_MISS[chat] = AUTO_MISS.get(chat, 0) + 1
                            if AUTO_MISS[chat] >= 2:            # avoid a one-off wrong answer looking like "new call"
                                await auto_on_call(chat, None, False)
                        else:
                            AUTO_MISS[chat] = 0
                            await auto_on_call(chat, cid, True)
                        if cid is not None:                 # retry accounts that failed earlier in this same call
                            for o in owners:
                                asyncio.create_task(auto_join_run(o, chat, cid, first=False))
                except FloodWait as e:
                    await asyncio.sleep(min(e.value + 1, 30))
                except Exception as e:
                    log.debug("auto poll %s: %r", chat, e)
                await asyncio.sleep(0.3)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("auto call poller cycle failed")
        await asyncio.sleep(AUTO_POLL_SECS)


def v_autovc(uid):
    mine = [(c, t) for (o, c), t in AUTO_VC.items() if o == uid]
    lines = [f"📢 <b>{h(t)}</b> <code>{c}</code>" + (" 🔴 live" if c in AUTO_CALL else "") for c, t in mine] or ["— no channel added —"]
    txt = (hd("🤖", "Auto call", "mode ON = every new voice chat is joined automatically") +
           tree(*lines, expand=len(lines) > 6) +
           "\n\n🔇 <b>Leave</b> only leaves the current call — Auto mode stays ON.\n🗑 <b>Remove</b> turns Auto mode OFF for that channel."
           "\n🧨 <b>Force Wipe</b> — leaves the call AND erases every trace of it (no leftover state, never errors).")
    rows = []
    for c, t in mine:
        rows.append([(f"🔇 Leave · {t[:16]}", f"avc:lv:{c}", "danger"), ("🗑 Remove", f"avc:rm:{c}")])
        rows.append([(f"🧨 Force Wipe · {t[:14]}", f"avc:fw:{c}", "danger")])
    rows.append([("➕ Add channel", "avc:add", "success")])
    if mine:
        rows.append([("🔇 Leave All", "avc:la", "danger"), ("🔄 Refresh", "avc:rf")])
    return txt, ikb(*rows)


@dp.message(ANY(B_AUTOVC))
async def autovc_menu(m: Message, state: FSMContext):
    await state.clear()
    txt, mk = v_autovc(m.from_user.id)
    await m.answer(txt, reply_markup=mk)


def auto_mark_left(uid, chat):
    """After ANY leave: this call is finished for us. Auto mode stays ON, but only a NEW call joins again."""
    try:
        cid = AUTO_CALL.get(chat)
        if cid is None:
            return
        AUTO_STOP.add((chat, cid))
        for tid, _v in user_clients(uid):
            AUTO_JOINED.add((tid, chat, cid))
        for o in _watchers_of(chat):
            AUTO_RETRY[(o, chat, cid)] = 99
    except Exception:
        log.warning("auto_mark_left failed for owner=%s chat=%s", uid, chat, exc_info=True)


def _autovc_full_wipe(owner, chat):
    """Total, permanent cleanup for ONE (owner, chat): Auto Call OFF, every in-memory trace of that
    chat's calls removed, and the DB row deleted. Used when a user cuts a call suddenly / taps
    🗑 Remove, so nothing is left behind that could cause a stale-state error later.
    This NEVER raises — any failure is logged and swallowed, the caller always gets a clean result."""
    try:
        AUTO_VC.pop((owner, chat), None)
        try:
            db.execute("DELETE FROM autovc WHERE owner=? AND chat_id=?", (owner, str(chat)))
            db.commit()
        except Exception:
            log.warning("autovc db delete failed for owner=%s chat=%s", owner, chat, exc_info=True)

        still_watched = bool(_watchers_of(chat))
        if not still_watched:
            # No one is watching this chat anymore — erase every trace of its call history.
            AUTO_CALL.pop(chat, None)
            for k in [k for k in list(AUTO_JOINED) if k[1] == chat]:
                AUTO_JOINED.discard(k)
            for k in [k for k in list(AUTO_RETRY) if k[1] == chat]:
                AUTO_RETRY.pop(k, None)
            for k in [k for k in list(AUTO_STOP) if k[0] == chat]:
                AUTO_STOP.discard(k)
            AUTO_MISS.pop(chat, None)
            NX_TITLES.pop(chat, None)
        else:
            # Someone else still watches this chat — only remove THIS owner's own leftover claims.
            owner_ids = {tid for tid, _v in user_clients(owner)}
            for k in [k for k in list(AUTO_JOINED) if k[1] == chat and k[0] in owner_ids]:
                AUTO_JOINED.discard(k)
            AUTO_RETRY.pop((owner, chat, AUTO_CALL.get(chat)), None)

        # Auto View / Auto React watcher cache for this owner+chat (react/view "already seen" baseline).
        for k in [k for k in list(SEEN) if k[1] == chat]:
            tid = k[0]
            if tid in {t for t, _v in user_clients(owner)} or is_owner(owner):
                SEEN.pop(k, None)
        return True
    except Exception:
        log.exception("full wipe failed for owner=%s chat=%s (state may be partially cleared)", owner, chat)
        return False


async def auto_leave(uid, chats):
    async def fn_for(chat):
        async def fn(app, calls):
            await vc_leave(app, calls, chat)
        return fn
    ok = fail = 0
    for chat in chats:
        auto_mark_left(uid, chat)
        o, f, _ = await for_all(uid, await fn_for(chat), sem=_LEAVE_SEM,
                                jitter=(min(LEAVE_DELAY_MIN, LEAVE_DELAY_MAX), max(LEAVE_DELAY_MIN, LEAVE_DELAY_MAX)))
        ok += o; fail += f
        auto_mark_left(uid, chat)       # same call is NOT re-joined, Auto mode stays ON
    return ok, fail


@dp.callback_query(F.data.startswith("avc:"))
async def autovc_cb(c: CallbackQuery, state: FSMContext):
    try:
        await _autovc_cb(c, state)
    except Exception as e:
        log.exception("autovc_cb failed")
        try:
            await c.answer(f"⚠️ {type(e).__name__}: {e}"[:190], show_alert=True)
        except Exception:
            pass


async def _autovc_cb(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    parts = c.data.split(":")
    act = parts[1]
    if act == "add":
        await state.set_state(S.autovc_add)
        await c.message.answer(
            hd("🤖", "Add auto call channel") +
            "Send channel/group username or Chat ID. You can send many (one per line).\n\n"
            "• <code>@channel</code> or <code>-1001234567890</code>\n"
            "• Disable: <code>@channel off</code>\n\n"
            "⚠️ Your accounts must already be members (use 🚀 Join Channel first).\n\n/cancel to abort.",
            reply_markup=back_kb())
        return await c.answer()
    if act in ("lv", "la"):
        chats = [int(parts[2])] if act == "lv" else [ch for (o, ch) in AUTO_VC if o == uid]
        await c.answer("Leaving…")
        ok, fail = await auto_leave(uid, chats)
        log_activity(uid, "auto_vc_leave", f"chats={len(chats)}; success={ok}; failed={fail}")
        await c.message.answer(f"🔇 <b>Left</b> — ✅ {ok} · ❌ {fail}\n🤖 Auto mode is still <b>ON</b>.")
        return
    if act == "rm":
        chat = int(parts[2])
        _autovc_full_wipe(uid, chat)
        await c.answer("Auto mode OFF")
    elif act == "fw":
        # 🧨 Force Wipe: best-effort leave the live call first, then erase EVERY trace of it.
        # Every step is wrapped so a failed leave (account offline, no active call, etc.)
        # never stops the wipe and never surfaces an error to the user.
        chat = int(parts[2])
        await c.answer("Wiping…")
        try:
            await auto_leave(uid, [chat])
        except Exception:
            log.warning("force-wipe: leave step failed for owner=%s chat=%s (continuing)", uid, chat, exc_info=True)
        _autovc_full_wipe(uid, chat)
        try:
            await c.message.answer(f"🧨 <b>Force Wipe complete</b> for <code>{chat}</code>.\nEverything related to this channel's auto-call state has been cleared.")
        except Exception:
            pass
    elif act == "rf":
        await c.answer("Refreshed")
    await show(c, v_autovc(uid))


@dp.message(S.autovc_add)
async def autovc_add_do(m: Message, state: FSMContext):
    uid = m.from_user.id
    targets = [t for t in re.split(r"[\n,]+", m.text or "") if t.strip()]
    if not targets:
        return await m.answer("⚠️ Send a username or Chat ID.")
    await state.clear()
    out = []
    for t in targets:
        off = t.strip().lower().endswith(" off")
        try:
            chat = await resolve_chat_id(uid, parse_target(t.rsplit(" ", 1)[0] if off else t))
        except Exception as e:
            out.append(f"❌ {h(t.strip()[:40])} — {h(str(e)[:60])}")
            continue
        if off:
            AUTO_VC.pop((uid, chat), None)
            db.execute("DELETE FROM autovc WHERE owner=? AND chat_id=?", (uid, str(chat))); db.commit()
            out.append(f"⚪ OFF — <code>{chat}</code>")
            continue
        title = str(chat)
        for _t, (app, _c, _o) in user_clients(uid):
            try:
                title = (await app.get_chat(chat)).title or title
            except Exception:
                pass
            break
        AUTO_VC[(uid, chat)] = title
        db.execute("INSERT OR REPLACE INTO autovc VALUES(?,?,?)", (uid, str(chat), title)); db.commit()
        out.append(f"✅ ON — {h(title)} <code>{chat}</code>")
        # if a call is already live right now, join it immediately
        cid = AUTO_CALL.get(chat)
        if cid is None:
            for _t, (app, _c, _o) in user_clients(uid):
                try:
                    known, cid = await _active_call_id(app, chat)
                    if known and cid is not None:
                        await auto_on_call(chat, cid, True)
                        cid = None      # auto_on_call already started the join for every watcher
                except Exception:
                    pass
                break
        else:
            asyncio.create_task(auto_join_run(uid, chat, cid))
    txt, mk = v_autovc(uid)
    await m.answer("\n".join(out), reply_markup=kb(uid))
    await m.answer(txt, reply_markup=mk)


# ---------- NEW: Clear My Auto (nested confirm buttons) ----------
@dp.message(ANY(B_CLEARAUTO))
async def clearauto_ask(m: Message):
    uid = m.from_user.id
    n = (sum(1 for (o, _c) in AUTO_REACT if o == uid) + sum(1 for (o, _c) in AUTO_VIEW if o == uid)
         + sum(1 for (o, _c) in AUTO_VC if o == uid))
    if not n:
        return await m.answer("Nothing to clear — you have no Auto React / Auto View set.", reply_markup=kb(uid))
    await m.answer(hd("🧹", "Clear my auto settings", f"{n} rule(s) will be removed") +
                   "Are you sure?", reply_markup=ikb([("✅ Yes, clear", "clra:yes", "danger"), ("❌ No", "clra:no")]))


@dp.callback_query(F.data.startswith("clra:"))
async def clearauto_do(c: CallbackQuery):
    uid = c.from_user.id
    if c.data == "clra:no":
        await c.message.edit_text("❎ Cancelled.")
        return await c.answer()
    for k in [k for k in list(AUTO_REACT) if k[0] == uid]:
        AUTO_REACT.pop(k, None)
    for k in [k for k in list(AUTO_VIEW) if k[0] == uid]:
        AUTO_VIEW.discard(k)
    for k in [k for k in list(AUTO_VC) if k[0] == uid]:
        AUTO_VC.pop(k, None)
    db.execute("DELETE FROM autovc WHERE owner=?", (uid,))
    db.execute("DELETE FROM auto2 WHERE owner=?", (uid,)); db.commit()
    await c.message.edit_text("🧹 All your Auto React / Auto View / Auto Call rules were cleared.")
    await c.answer("Cleared")


# ---------- NEW: Settings (nested submenu) ----------
def v_settings(uid):
    is_admin = is_owner(uid)
    state_txt = "🔛 ON" if BOLD_MODE[0] else "🔚 OFF"
    txt = hd("⚙", "Settings") + tree(f"🔠 Bold messages — <b>{state_txt}</b>")
    if not is_admin:
        return txt + "\n\nOnly the owner can change these.", ikb([("🔙 Close", "set:close")])
    rows = [
        [("🔠 Toggle Bold", "set:bold")],
        [("💎 Emoji Manager", "set:manager"), ("💎 Set Pack (guide)", "set:spack")],
        [("♻ Reset Emoji", "set:reset")],
        [("🔙 Close", "set:close")],
    ]
    return txt, ikb(*rows)


@dp.message(ANY(B_SETTINGS))
async def settings_btn(m: Message):
    txt, markup = v_settings(m.from_user.id)
    await m.answer(txt, reply_markup=markup)


@dp.callback_query(F.data.startswith("set:"))
async def settings_cb(c: CallbackQuery):
    act = c.data.split(":", 1)[1]
    if act == "close":
        try: await c.message.delete()
        except Exception: pass
        return await c.answer()
    if (not is_owner(c.from_user.id)):
        return await c.answer("⛔ Admin only", show_alert=True)
    if act == "bold":
        BOLD_MODE[0] = not BOLD_MODE[0]
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('bold',?)", ("1" if BOLD_MODE[0] else "0",)); db.commit()
    elif act == "manager":
        txt, markup = v_emoji_manager(0)
        try:
            await c.message.edit_text(txt, reply_markup=markup)
        except Exception:
            await c.message.answer(txt, reply_markup=markup)
        return await c.answer()
    elif act == "spack":
        return await c.answer("Send /setpack <link> in the chat.", show_alert=True)
    elif act == "reset":
        PREMIUM.clear()
        db.execute("DELETE FROM premium"); db.commit()
    txt, markup = v_settings(c.from_user.id)
    try:
        await c.message.edit_text(txt, reply_markup=markup)
    except Exception:
        pass
    await c.answer("Updated")


# ---------- NEW: Admin Tools (nested submenu, admin only) ----------
def v_admtools():
    pend = count("SELECT COUNT(*) FROM users WHERE status='pending'")
    txt = hd("🧰", "Admin tools", "quick shortcuts") + tree(f"📥 Pending requests — <b>{pend}</b>",
                                                              f"🟢 Online accounts — <b>{len(RUNNING)}</b>")
    rows = [
        [("📥 Requests", "adm:req", "primary"), ("🔑 VIP Keys", "adm:keys", "success")],
        [("👥 Users", "adm:users"), ("📱 Accounts", "adm:acc")],
        [("🔠 Toggle Bold", "set:bold")],
        [("🔙 Close", "set:close")],
    ]
    return txt, ikb(*rows)


@dp.message(ANY(B_ADMTOOLS))
async def admtools_btn(m: Message):
    if (not is_owner(m.from_user.id)):
        return
    txt, markup = v_admtools()
    await m.answer(txt, reply_markup=markup)


# ---------- NEW: Pin Post (admin) ----------
@dp.message(ANY(B_PIN))
async def pin_ask(m: Message, state: FSMContext):
    if (not is_owner(m.from_user.id)):
        return
    await state.set_state(S.pin_post)
    await m.answer(hd("📌", "Pin post") + "Send the post link, e.g. https://t.me/channel/123\n\n"
                   "The first available logged-in account that can see it will pin it.\n\nSend /cancel to abort.",
                   reply_markup=back_kb())


@dp.message(S.pin_post)
async def pin_do(m: Message, state: FSMContext):
    await state.clear()
    post = parse_post(m.text)
    if not post:
        return await m.answer("❌ Invalid post link.", reply_markup=kb(m.from_user.id))
    chat, mid = post
    clients = user_clients(m.from_user.id)
    if not clients:
        return await m.answer("❌ No logged-in accounts available.", reply_markup=kb(m.from_user.id))
    app = clients[0][1][0]
    try:
        await app.get_chat(chat)
        await app.pin_chat_message(chat, mid)
        await m.answer("📌 Pinned.", reply_markup=kb(m.from_user.id))
    except Exception as e:
        await m.answer(f"❌ Pin failed: {h(e.__class__.__name__)}: {h(e)}", reply_markup=kb(m.from_user.id))


# ---------- NEW: Clear Cache (admin) ----------
@dp.message(ANY(B_CACHE))
async def cache_btn(m: Message):
    if (not is_owner(m.from_user.id)):
        return
    n = len(SEEN)
    SEEN.clear()
    await m.answer(f"🧊 Cleared {n} cached watcher entr{'y' if n == 1 else 'ies'}. "
                   "Auto View / Auto React will re-baseline on the next check.", reply_markup=kb(m.from_user.id))


# ---------- NEW: Developer contact ----------
@dp.message(ANY(B_DEV))
async def dev_btn(m: Message):
    await m.answer(hd("👨‍💻", "Developer", "need help or want changes made?") +
                   tree(f"📨 Contact — <b>{h(DEV_CONTACT)}</b>"),
                   reply_markup=kb(m.from_user.id))


# ---------- NEW: Emoji Manager (see all slots, change one at a time) ----------
EMJ_PAGE_SIZE = 8


def _unique_slots():
    seen = {}
    for e, d in SLOTS:
        ne = norm(e)
        if ne not in seen:
            seen[ne] = d
    return list(seen.items())


def v_emoji_manager(page=0):
    items = _unique_slots()
    total_pages = max(1, (len(items) + EMJ_PAGE_SIZE - 1) // EMJ_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * EMJ_PAGE_SIZE:(page + 1) * EMJ_PAGE_SIZE]
    lines, rows = [], []
    for e, d in chunk:
        on = norm(e) in PREMIUM
        lines.append(f"{'🟢' if on else '⚪'} {e}  {d}")
        rows.append([(f"{e} {d}", f"emj:pick:{e}")])
    nav = []
    if page > 0:
        nav.append((f"⬅ Prev", f"emj:page:{page - 1}"))
    nav.append((f"{page + 1}/{total_pages}", "emj:noop"))
    if page < total_pages - 1:
        nav.append((f"Next ➡", f"emj:page:{page + 1}"))
    rows.append(nav)
    rows.append([("🔙 Close", "set:close")])
    txt = (hd("💎", "Emoji manager", "🟢 = premium set · ⚪ = default") + "\n".join(lines) +
           "\n\nTap a row, then send one premium emoji to set it for that slot.")
    return txt, ikb(*rows)


@dp.message(Command("emojimanager"))
async def emoji_manager_cmd(m: Message):
    if (not is_owner(m.from_user.id)):
        return
    txt, markup = v_emoji_manager(0)
    await m.answer(txt, reply_markup=markup)


@dp.callback_query(F.data.startswith("emj:"))
async def emoji_manager_cb(c: CallbackQuery, state: FSMContext):
    if (not is_owner(c.from_user.id)):
        return await c.answer("⛔ Admin only", show_alert=True)
    parts = c.data.split(":")
    act = parts[1]
    if act == "noop":
        return await c.answer()
    if act == "page":
        txt, markup = v_emoji_manager(int(parts[2]))
        try:
            await c.message.edit_text(txt, reply_markup=markup)
        except Exception:
            pass
        return await c.answer()
    if act == "pick":
        emoji = parts[2]
        await state.set_state(S.emoji_one)
        await state.update_data(slot_emoji=emoji)
        cur = PREMIUM.get(norm(emoji))
        await c.message.answer(
            f"💎 Setting the premium emoji for: {emoji}\n\n"
            f"Current: {'set (id ' + h(cur) + ')' if cur else 'default (not set)'}\n\n"
            "Send ONE premium emoji now to use it here, or /cancel to abort.", reply_markup=back_kb())
        return await c.answer()


@dp.message(S.emoji_one)
async def emoji_one_do(m: Message, state: FSMContext):
    data = await state.get_data()
    slot = data.get("slot_emoji")
    ents = [e for e in (m.entities or []) if e.type == "custom_emoji"]
    if not ents:
        return await m.answer("❌ That wasn't a premium emoji. Send one premium emoji, or /cancel.")
    cid = ents[0].custom_emoji_id
    PREMIUM[norm(slot)] = cid
    db.execute("INSERT OR REPLACE INTO premium(emoji,cid) VALUES(?,?)", (norm(slot), cid)); db.commit()
    await state.clear()
    await m.answer(f"✅ Saved for {slot}.", reply_markup=kb(m.from_user.id))
    txt, markup = v_emoji_manager(0)
    await m.answer(txt, reply_markup=markup)


# ---------- Access / Admin panel ----------
@dp.message(ANY(B_ACC))
async def access(m: Message):
    uid = m.from_user.id
    if is_owner(uid):
        n = db.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
        return await m.answer(hd("👑", "Access", "full control") + tree("👑 Role — <b>Admin</b>", f"📱 Accounts — <b>{n}</b>"))
    own = db.execute("SELECT COUNT(*) FROM clients WHERE owner=?", (uid,)).fetchone()[0]
    if is_vip(uid):
        adm = db.execute("SELECT COUNT(*) FROM clients WHERE owner IN (%s)" % ",".join("?" * len(OWNER_IDS)), tuple(OWNER_IDS)).fetchone()[0]
        return await m.answer(hd("💎", "Access", "vip unlocked") + tree("💎 Plan — <b>VIP</b>", f"📱 Your accounts — <b>{own}</b>", f"👑 Admin accounts — <b>{adm}</b>", *key_summary(uid)))
    await m.answer(hd("🔐", "Access", "standard member") + tree("🔐 Plan — <b>Member</b>", f"📱 Your accounts — <b>{own}</b>") + "\n\nHave a VIP key? Unlock all admin accounts.", reply_markup=VIP_BTN)


@dp.callback_query(F.data == "vip_enter")
async def vip_enter(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.vip_key)
    await c.message.answer(hd("🔑", "VIP key", "paste the key from the admin") + "/cancel to abort.", reply_markup=back_kb())
    await c.answer()


@dp.message(S.vip_key)
async def vip_redeem(m: Message, state: FSMContext):
    key = (m.text or "").strip().upper()
    row = db.execute("SELECT status FROM access_keys WHERE key=?", (key,)).fetchone()
    try: await m.delete()   # hide the key from chat
    except Exception: pass
    if not row or row[0] != "active":
        return await m.answer("❌ Invalid or already used key. Send a valid key, or /cancel.")
    u = m.from_user
    _d = db.execute("SELECT days FROM access_keys WHERE key=?", (key,)).fetchone()[0] or 0
    _exp = int(time.time()) + int(_d) * 86400 if _d else 0
    db.execute("UPDATE access_keys SET status='used', used_by=?, used_at=?, expires=? WHERE key=?", (u.id, int(time.time()), _exp, key))
    db.execute("INSERT OR REPLACE INTO vip_users(user_id,key) VALUES(?,?)", (u.id, key))
    db.execute("INSERT INTO users(user_id,name,username,status) VALUES(?,?,?,'approved') "
               "ON CONFLICT(user_id) DO UPDATE SET status='approved'", (u.id, u.full_name, u.username or ""))
    db.commit()
    await state.clear()
    n = db.execute("SELECT COUNT(*) FROM clients WHERE owner IN (%s)" % ",".join("?" * len(OWNER_IDS)), tuple(OWNER_IDS)).fetchone()[0]
    await m.answer(hd("🎉", "VIP activated") + tree("💎 Plan — <b>VIP</b>", f"👑 Admin accounts — <b>{n}</b>", *key_summary(u.id)), reply_markup=kb(u.id))
    try:
        await notify_owners(m.bot, f"💎 Key <code>{key}</code> used by {h(u.full_name)} | 🆔 {u.id}")
    except Exception:
        pass


def count(sql, *a):
    return db.execute(sql, a).fetchone()[0]


def v_panel():
    pend = count("SELECT COUNT(*) FROM users WHERE status='pending'")
    appr = count("SELECT COUNT(*) FROM users WHERE status='approved'")
    vips = count("SELECT COUNT(*) FROM vip_users")
    txt = (hd("👑", "Admin console", "control everything from here") +
           tree(f"👥 Users — <b>{appr}</b>", f"💎 VIP — <b>{vips}</b>", f"⏳ Pending — <b>{pend}</b>",
                f"📱 Accounts — <b>{count('SELECT COUNT(*) FROM clients')}</b>",
                f"🟢 Online — <b>{len(RUNNING)}</b>",
                f"🛠 Maintenance — <b>{'ON 🔴' if MAINT[0] else 'OFF 🟢'}</b>"))
    return txt, ikb([(f"📥 Requests · {pend}", "adm:req", "primary"), ("🔑 VIP Keys", "adm:keys", "success")],
                    [("👥 Users", "adm:users"), ("📱 Accounts", "adm:acc")],
                    [("📈 User Activity", "adm:activity", "success")],
                    [("🛰 Command Center", "nx:home", "primary"), ("🩺 Health", "nx:hl", "success")],
                    [("🧰 Tools", "nx:tl", "danger"), ("➕ Add Panel", "adm:kg", "success")],
                    [("📦 Panels", "adm:keys", "primary"), ("🔐 Admin Login", "nx:lk", "danger")],
                    [("📤 Account Backup", "nx:bk", "success"), ("📥 Restore ZIP", "nx:rs", "primary")],
                    [("📢 Broadcast", "nx:bc", "primary"), ("✉️ Message User", "nx:dm", "success")],
                    [("🛠 Maintenance: ON · tap to turn OFF" if MAINT[0] else "🛠 Maintenance: OFF · tap to turn ON",
                      "adm:mt", "danger" if MAINT[0] else "success")],
                    [("✏️ Maintenance message", "adm:mtmsg", "primary")])


def v_req():
    rows = db.execute("SELECT user_id, name, username FROM users WHERE status='pending'").fetchall()
    txt = hd("📥", "Requests", "waiting for approval") + ("\n".join(f"• {h(n or '—')} | 🆔 {i}" for i, n, _u in rows) if rows else "No pending requests.")
    btns = [[(f"✅ {(n or str(i))[:14]}", f"adm:ap:{i}", "success"), (f"❌ {(n or str(i))[:14]}", f"adm:rj:{i}", "danger")]
            for i, n, _u in rows[:30]]
    return txt, ikb(*btns, [("🔙 Back", "adm:home")])


def v_users():
    rows = db.execute("SELECT user_id, name, status FROM users WHERE status!='pending' ORDER BY status").fetchall()
    icons = {"approved": "✅", "rejected": "❌", "revoked": "🚫", "banned": "⛔"}
    txt = hd("👥", "Users") + ("\n".join(f"{icons.get(s, '•')} {h(n or '—')} | 🆔 {i}" for i, n, s in rows) if rows else "No users yet.")
    btns = []
    for i, n, s in rows[:30]:
        nm = (n or str(i))[:14]
        if s == "banned":
            btns.append([(f"✅ Unban {nm}", f"adm:ub:{i}", "success")])
        elif s == "approved":
            btns.append([(f"🚫 Revoke {nm}", f"adm:rv:{i}", "danger"), (f"⛔ Ban {nm}", f"adm:bn:{i}", "danger")])
        else:
            btns.append([(f"✅ Approve {nm}", f"adm:ap:{i}", "success"), (f"⛔ Ban {nm}", f"adm:bn:{i}", "danger")])
    return txt, ikb(*btns, [("🔙 Back", "adm:home")])


def v_acc():
    rows = db.execute("SELECT id, name, owner FROM clients ORDER BY owner").fetchall()
    groups = {}
    for cid, n, o in rows:
        groups.setdefault(o, []).append((cid, n))
    parts = []
    for o, items in groups.items():
        parts.append(f"👥 {h(owner_name(o))} ({len(items)})\n" + "\n".join(
            f"   {'🟢' if c in RUNNING else '🔴'} {h(n)}" for c, n in items))
    body = "\n\n".join(parts) or "No accounts yet."
    if len(body) > 3500:
        body = body[:3500] + "\n…"
    return hd("📱", f"All accounts · {len(rows)}") + f"<blockquote expandable>{body}</blockquote>", ikb([("🔙 Back", "adm:home")])


def v_activity():
    rows = db.execute("""
        SELECT u.user_id, COALESCE(u.name, CAST(u.user_id AS TEXT)), COALESCE(u.status,'unknown'),
               COUNT(a.id), MAX(a.created)
        FROM users u LEFT JOIN activity a ON a.user_id=u.user_id
        GROUP BY u.user_id ORDER BY COALESCE(MAX(a.created),0) DESC LIMIT 40
    """).fetchall()
    txt = hd("📈", "User activity", "select a user to inspect their history")
    btns = []
    for uid, name, status, total, last in rows:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last else "No activity"
        btns.append([(f"{name[:18]} · {total} events", f"adm:actuser:{uid}")])
    if not btns:
        txt += "No user activity yet."
    return txt, ikb(*btns, [("🔙 Back", "adm:home")])


def v_activity_user(uid):
    row = db.execute("SELECT name, username, status FROM users WHERE user_id=?", (uid,)).fetchone()
    name, username, status = row if row else (str(uid), "", "owner/unknown")
    added = count("SELECT COUNT(*) FROM activity WHERE user_id=? AND action='account_added'", uid)
    joins = count("SELECT COUNT(*) FROM activity WHERE user_id=? AND action='voice_join'", uid)
    leaves = count("SELECT COUNT(*) FROM activity WHERE user_id=? AND action='voice_leave'", uid)
    total_accounts = count("SELECT COUNT(*) FROM clients WHERE owner=?", uid)
    events = db.execute("SELECT action,details,created FROM activity WHERE user_id=? ORDER BY created DESC LIMIT 15", (uid,)).fetchall()
    lines = []
    for action, details, stamp in events:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp))
        lines.append(f"• <b>{h(action)}</b> — {h(details)}\n  <i>{when}</i>")
    body = "\\n".join(lines) if lines else "No recorded activity."
    txt = (hd("👤", "User activity details") +
           tree(f"Name — <b>{h(name)}</b>", f"Username — <b>@{h(username) if username else '—'}</b>",
                f"User ID — <code>{uid}</code>", f"Access — <b>{h(status)}</b>",
                f"Accounts currently saved — <b>{total_accounts}</b>",
                f"Accounts added (logged) — <b>{added}</b>",
                f"Voice join attempts — <b>{joins}</b>", f"Voice leave attempts — <b>{leaves}</b>",
                f"All recorded events — <b>{count('SELECT COUNT(*) FROM activity WHERE user_id=?', uid)}</b>") +
           "\\n\\n<b>Recent activity (latest 15)</b>\\n" + body)
    if len(txt) > 3900:
        txt = txt[:3900] + "\\n…"
    return txt, ikb([("🔙 All activity", "adm:activity")], [("🏠 Admin home", "adm:home")])


def v_keys(new=None):
    rows = db.execute("SELECT key, status, used_by, days, max_acc, max_chan, max_uses, uses FROM access_keys ORDER BY created DESC LIMIT 30").fetchall()
    lines = []
    for k, st, ub, dd, ma, mc, mu, uu in rows:
        lm = f"📅{dd or '∞'}d 📱{ma or '∞'} 📢{mc or '∞'} 🔁{uu or 0}/{mu or '∞'}"
        if st == "active":
            lines.append(f"🟢 <code>{k}</code> — unused · {lm}")
        elif st == "used":
            lines.append(f"💎 <code>{k}</code> — {h(owner_name(ub))} ({ub}) · {lm}")
        elif st == "expired":
            lines.append(f"⌛ <code>{k}</code> — expired · {lm}")
        else:
            lines.append(f"⛔ <code>{k}</code> — revoked")
    head = f"🎉 <b>New key</b>  · tap to copy\n<code>{new}</code>\n\n" if new else ""
    txt = head + hd("🔑", "VIP keys", "one key = one person · unlocks ALL admin accounts") + ("\n".join(lines) or "No keys yet.")
    btns = [[("➕ Generate New Key", "adm:kg", "success")]]
    for k, st, *_x in rows[:20]:
        if st not in ("revoked", "expired"):
            btns.append([(f"🧹 Revoke {k}", f"adm:kr:{k}", "danger")])
    btns.append([("🔙 Back", "adm:home")])
    return txt, ikb(*btns)


async def show(c: CallbackQuery, view):
    text, markup = view
    try:
        await c.message.edit_text(text, reply_markup=markup)
    except Exception:
        await c.message.answer(text, reply_markup=markup)


@dp.message(ANY(B_ADMIN))
async def admin_panel(m: Message):
    if (not is_owner(m.from_user.id)):
        return await m.answer("⛔ Admin only.")
    txt, k = v_panel()
    await m.answer(txt, reply_markup=k)


@dp.callback_query(F.data.startswith("adm:"))
async def admin_cb(c: CallbackQuery, state: FSMContext):
    try:
        await _admin_cb(c, state)
    except Exception as e:
        log.exception("admin_cb failed")
        try:
            await c.answer(f"⚠️ {type(e).__name__}: {e}"[:190], show_alert=True)
        except Exception:
            pass


async def _admin_cb(c: CallbackQuery, state: FSMContext):
    if (not is_owner(c.from_user.id)):
        return await c.answer("⛔ Admin only", show_alert=True)
    parts = c.data.split(":")
    act = parts[1]
    if act in ("ap", "rj", "rv", "bn", "ub"):
        uid = int(parts[2])
        status = {"ap": "approved", "rj": "rejected", "rv": "revoked", "bn": "banned", "ub": "rejected"}[act]
        db.execute("UPDATE users SET status=? WHERE user_id=?", (status, uid))
        if act != "ap":
            db.execute("DELETE FROM vip_users WHERE user_id=?", (uid,))
        db.commit()
        msg = {"ap": "✅ Your access request has been approved!\n\nSend /start to begin.",
               "rj": "❌ Your access request was rejected by the bot owner.",
               "rv": "🚫 Your access has been revoked by the bot owner.",
               "bn": "⛔ You have been permanently banned from this bot by the owner.",
               "ub": "✅ Your ban has been lifted. Send /start to request access again."}[act]
        try:
            await c.bot.send_message(uid, msg)
        except Exception:
            pass
        head = c.message.text or ""
        if head.startswith("🔔"):
            result = {"ap": "✅ Accepted", "rj": "❌ Rejected", "rv": "🚫 Revoked"}[act]
            await c.message.edit_text(f"{h(head)}\n\n{result}")
        elif head.startswith("📥"):
            await show(c, v_req())
        else:
            await show(c, v_users())
        return await c.answer("Done")
    if act == "kg":
        await state.set_state(S.key_spec)
        await c.message.answer(
            hd("🔑", "Create VIP key", "set the limits") +
            "Send 4 numbers in ONE line:\n\n"
            "<code>দিন  অ্যাকাউন্ট  চ্যানেল  লিমিট</code>\n\n"
            "• দিন = key কতদিন চলবে\n"
            "• অ্যাকাউন্ট = একবারে কয়টি account call-এ উঠবে\n"
            "• চ্যানেল = কয়টি আলাদা channel/group-এ\n"
            "• লিমিট = মোট কতবার Voice Join করতে পারবে\n\n"
            "Example: <code>30 50 5 100</code>\n"
            "<code>0</code> = unlimited (যেমন <code>30 0 0 0</code>)\n\n/cancel to abort.", reply_markup=back_kb())
        return await c.answer()
    if act == "kr":
        key = parts[2]
        r = db.execute("SELECT used_by FROM access_keys WHERE key=?", (key,)).fetchone()
        db.execute("UPDATE access_keys SET status='revoked' WHERE key=?", (key,))
        if r and r[0]:
            db.execute("DELETE FROM vip_users WHERE user_id=?", (r[0],))
            db.execute("UPDATE users SET status='revoked' WHERE user_id=?", (r[0],))
            try: await c.bot.send_message(r[0], "🚫 Your VIP access has been revoked by the bot owner.")
            except Exception: pass
        db.commit()
        await show(c, v_keys())
        return await c.answer("Key revoked")
    if act == "activity":
        await show(c, v_activity())
        return await c.answer()
    if act == "actuser":
        await show(c, v_activity_user(int(parts[2])))
        return await c.answer()
    if act == "mt":
        MAINT[0] = not MAINT[0]
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('maint',?)", ("1" if MAINT[0] else "0",)); db.commit()
        log_activity(c.from_user.id, "maintenance", "ON" if MAINT[0] else "OFF")
        await show(c, v_panel())
        return await c.answer("🛠 Maintenance ON - users are blocked" if MAINT[0] else "✅ Maintenance OFF - bot is normal again",
                              show_alert=True)
    if act == "mtmsg":
        await state.set_state(S.maint_msg)
        await c.message.answer(
            hd("✏️", "Maintenance message", "what users see while maintenance is ON") +
            "Current message:\n<blockquote>" + h(MAINT_TEXT[0]) + "</blockquote>\n\n"
            "Send the new text (max 600 characters).\n/default = restore the default text · /cancel = abort.",
            reply_markup=back_kb())
        return await c.answer()
    views = {"keys": v_keys, "home": v_panel, "req": v_req, "users": v_users, "acc": v_acc}
    if act in views:
        await show(c, views[act]())
    await c.answer()


@dp.message(S.maint_msg)
async def maint_msg_do(m: Message, state: FSMContext):
    if (not is_owner(m.from_user.id)):
        return
    t = (m.text or "").strip()
    if not t:
        return await m.answer("⚠️ Send the message as plain text.")
    if t.split()[0].lower() in ("/default", "default"):
        t = DEFAULT_MAINT_TEXT
    t = t[:600]
    MAINT_TEXT[0] = t
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('maint_text',?)", (t,)); db.commit()
    await state.clear()
    await m.answer("✅ Maintenance message saved:\n<blockquote>" + h(t) + "</blockquote>", reply_markup=kb(OWNER_ID))


@dp.message(S.key_spec)
async def key_spec_do(m: Message, state: FSMContext):
    if (not is_owner(m.from_user.id)):
        return
    nums = re.findall(r"\d+", m.text or "")
    if len(nums) != 4:
        return await m.answer("⚠️ ঠিক ৪টা সংখ্যা দাও। Example: <code>30 50 5 100</code>")
    days, acc, chan, uses = (int(x) for x in nums)
    await state.clear()
    k = new_key(days, acc, chan, uses)
    txt, markup = v_keys(k)
    await m.answer(f"📅 Days: <b>{days or 'unlimited'}</b> · 📱 Accounts: <b>{acc or 'unlimited'}</b> · "
                   f"📢 Channels: <b>{chan or 'unlimited'}</b> · 🔁 Limit: <b>{uses or 'unlimited'}</b>")
    await m.answer(txt, reply_markup=markup)


# ---------- 🔐 encrypted ZIP backup: export / import accounts ----------
# ZIP = AES-256 (WinZip AES) password-protected. Inside: one JSON file with the live session strings.
# Upload that ZIP to ANY copy of this bot -> accounts are verified, saved (re-encrypted with that bot's
# own key) and started automatically. The ZIP password is never stored anywhere.
ZIP_MAX_BYTES = 20 * 1024 * 1024        # Telegram bot download limit
ZIP_MAX_JSON = 20 * 1024 * 1024         # max size after unzip (zip-bomb guard)
ZIP_MAX_ACCOUNTS = 1000
ZIP_MIN_PASSWORD = 8
ZIP_MAX_TRIES = 3


def _zip_export_rows(uid):
    """Admin exports every account; everyone else exports only the accounts they own."""
    if is_owner(uid):
        return db.execute("SELECT id, name, phone, session, owner FROM clients ORDER BY id").fetchall()
    return db.execute("SELECT id, name, phone, session, owner FROM clients WHERE owner=? ORDER BY id", (uid,)).fetchall()


BACKUP_MAGIC = b"VCBACKUP1"
BACKUP_FILE = "accounts.vcbak"


def _kdf_key(password, salt):
    return Scrypt(salt=salt, length=32, n=2**14, r=8, p=1).derive(password.encode("utf-8"))


def _zip_build(rows, password):
    """Blocking: decrypt sessions with this bot's key, then seal them with AES-256-GCM
    (key = scrypt(password)) inside a ZIP. Wrong password / tampering is always detected."""
    accounts = []
    for cid, name, phone, enc, _owner in rows:
        try:
            accounts.append({"id": cid, "name": name or "", "phone": phone or "",
                             "session": fernet.decrypt(enc).decode()})
        except Exception:
            log.warning("export: session of client %s could not be decrypted, skipped", cid)
    payload = json.dumps({"format": 1, "created": int(time.time()), "accounts": accounts},
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    salt, nonce = os.urandom(16), os.urandom(12)
    sealed = BACKUP_MAGIC + salt + nonce + AESGCM(_kdf_key(password, salt)).encrypt(nonce, payload, BACKUP_MAGIC)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(BACKUP_FILE, sealed)
        zf.writestr("README.txt", "Encrypted Telegram account backup (AES-256-GCM).\n"
                                  "Upload this ZIP to your bot and send the same password.\nKeep ZIP and password private.\n")
    return out.getvalue(), len(accounts)


def _zip_read_sealed(data, password):
    """Blocking: returns the account list. ValueError('password') = wrong password,
    any other ValueError = bad file (message is safe to show)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            if zf.namelist().count(BACKUP_FILE) != 1:
                raise ValueError("This ZIP is not an account backup made by this bot.")
            if zf.getinfo(BACKUP_FILE).file_size > ZIP_MAX_JSON:
                raise ValueError("Backup content is too large.")
            raw = zf.read(BACKUP_FILE)
    except zipfile.BadZipFile:
        raise ValueError("The file is not a valid ZIP.")
    if len(raw) < len(BACKUP_MAGIC) + 16 + 12 + 16 or not raw.startswith(BACKUP_MAGIC):
        raise ValueError("The backup format is not recognised.")
    o = len(BACKUP_MAGIC)
    salt, nonce, ct = raw[o:o + 16], raw[o + 16:o + 28], raw[o + 28:]
    try:
        payload = AESGCM(_kdf_key(password, salt)).decrypt(nonce, ct, BACKUP_MAGIC)
    except Exception:
        raise ValueError("password")
    try:
        obj = json.loads(payload.decode("utf-8"))
        accounts = obj["accounts"]
        if not isinstance(accounts, list):
            raise TypeError
    except Exception:
        raise ValueError("The backup content is damaged.")
    if len(accounts) > ZIP_MAX_ACCOUNTS:
        raise ValueError(f"Too many accounts (max {ZIP_MAX_ACCOUNTS}).")
    return accounts


_ACC_LIST_KEYS = ("accounts", "sessions", "clients", "data", "items", "export")
_SESSION_KEYS = ("session", "session_string", "string_session", "Session", "SESSION", "session_str")
_NAME_KEYS = ("name", "first_name", "full_name", "Name", "display_name")
_PHONE_KEYS = ("phone", "phone_number", "Phone", "number")
_ID_KEYS = ("id", "tg_id", "user_id", "telegram_id", "chat_id", "Id", "ID")


def _pick_str(d, keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _pick_id(d, keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, int):
            return v
        if isinstance(v, str) and v.strip().lstrip("-").isdigit():
            return int(v.strip())
    return None


def _extract_accounts(obj):
    """Turn ANY reasonable backup shape into our normalised [{"session","name","phone","id"}] list,
    so a ZIP exported by a different bot (different field names, a bare list of session strings, or an
    {id: session} map) can still be imported."""
    if isinstance(obj, list):
        raw_list = obj
    elif isinstance(obj, dict):
        raw_list = next((obj[k] for k in _ACC_LIST_KEYS if isinstance(obj.get(k), list)), None)
        if raw_list is None and obj and all(isinstance(v, (str, dict)) for v in obj.values()):
            raw_list = [({**v, "id": v.get("id", k)} if isinstance(v, dict) else {"session": v, "id": k})
                        for k, v in obj.items()]
        if raw_list is None:
            return []
    else:
        return []
    out = []
    for item in raw_list:
        if isinstance(item, str):
            s = item.strip()
            if s:
                out.append({"session": s, "name": "", "phone": "", "id": None})
            continue
        if not isinstance(item, dict):
            continue
        session = _pick_str(item, _SESSION_KEYS)
        if not session:
            continue
        out.append({"session": session, "name": _pick_str(item, _NAME_KEYS) or "",
                    "phone": _pick_str(item, _PHONE_KEYS) or "", "id": _pick_id(item, _ID_KEYS)})
    return out


def _zip_read_plain(data):
    """Try every member of a ZIP WITHOUT any password. Works for a backup made by any tool that did not
    encrypt its ZIP at all. Returns an account list, or None if nothing readable looks like a backup."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.is_dir() or info.file_size > ZIP_MAX_JSON:
                    continue
                try:
                    raw = zf.read(info.filename)        # raises if THIS member needs a password
                except (RuntimeError, NotImplementedError):
                    continue
                if info.filename == BACKUP_FILE and raw.startswith(BACKUP_MAGIC):
                    continue                            # our own sealed format: needs the real password
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except Exception:
                    continue
                accounts = _extract_accounts(obj)
                if accounts:
                    return accounts
    except zipfile.BadZipFile:
        return None
    return None


def _zip_has_sealed_member(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            return BACKUP_FILE in zf.namelist()
    except zipfile.BadZipFile:
        return False


def _zip_read_other_encrypted(data, password):
    """A ZIP password-protected by ANOTHER tool (classic ZipCrypto or WinZip/AES). Tries pyzipper first
    (handles both), falls back to the standard library (classic ZipCrypto only, no extra dependency)."""
    pwd_bytes = password.encode("utf-8")
    last_exc = None
    if pyzipper is not None:
        try:
            with pyzipper.AESZipFile(io.BytesIO(data)) as zf:
                zf.setpassword(pwd_bytes)
                for info in zf.infolist():
                    if info.file_size > ZIP_MAX_JSON:
                        continue
                    try:
                        raw = zf.read(info.filename)
                    except RuntimeError as e:
                        last_exc = e
                        continue
                    try:
                        accounts = _extract_accounts(json.loads(raw.decode("utf-8")))
                    except Exception:
                        continue
                    if accounts:
                        return accounts
        except Exception as e:
            last_exc = e
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.file_size > ZIP_MAX_JSON:
                    continue
                try:
                    raw = zf.read(info.filename, pwd=pwd_bytes)
                except RuntimeError as e:
                    last_exc = e
                    continue
                except NotImplementedError:
                    continue                            # AES zip and pyzipper is not installed
                try:
                    accounts = _extract_accounts(json.loads(raw.decode("utf-8")))
                except Exception:
                    continue
                if accounts:
                    return accounts
    except zipfile.BadZipFile:
        raise ValueError("The file is not a valid ZIP.")
    if isinstance(last_exc, RuntimeError) and "password" in str(last_exc).lower():
        raise ValueError("password")
    raise ValueError("password")   # wrong password, or no readable backup content inside


def _zip_needs_password(data):
    """True only if the ZIP cannot be read AT ALL without a password (our own sealed format, or every
    member is encrypted by another tool). False = it can be imported right away, no password needed."""
    if _zip_read_plain(data) is not None:
        return False
    return True


def _zip_read(data, password):
    """Read an account backup from ANY supported ZIP:
      1) a plain (not encrypted) ZIP made by any tool - the password, if any, is not needed
      2) our own AES-256-GCM sealed format - the real export password is required
      3) a ZIP password-protected by another tool (ZipCrypto or WinZip/AES) - the real password is required
    Raises ValueError('password') for a missing/wrong password, another ValueError for a bad file."""
    accounts = _zip_read_plain(data)
    if accounts is not None:
        return accounts
    if _zip_has_sealed_member(data):
        if not password:
            raise ValueError("password")
        return _zip_read_sealed(data, password)
    if not password:
        raise ValueError("password")
    return _zip_read_other_encrypted(data, password)


async def _safe_delete(m):
    try:
        await m.delete()
    except Exception:
        pass


@dp.message(Command("backup"))
@dp.message(ANY(B_EXPORT))
async def zip_export_ask(m: Message, state: FSMContext):
    uid = m.from_user.id
    n = len(_zip_export_rows(uid))
    if not n:
        return await m.answer(hd("🔐", "Export accounts", "nothing to export") + "You have no accounts yet.")
    await state.clear()
    await state.set_state(S.zip_export_pwd)
    await m.answer(
        hd("🔐", "Export accounts", f"{n} account(s) → AES-256 encrypted ZIP") +
        f"Send a <b>password</b> for the ZIP (at least {ZIP_MIN_PASSWORD} characters).\n"
        "⚠️ Keep it safe — without it the ZIP can never be opened, and nobody (me included) can recover it.\n"
        "Your password message is deleted automatically.\n\nSend /cancel to abort.",
        reply_markup=back_kb())


@dp.message(S.zip_export_pwd)
async def zip_export_do(m: Message, state: FSMContext):
    uid = m.from_user.id
    pwd = (m.text or "").strip()
    await _safe_delete(m)
    if len(pwd) < ZIP_MIN_PASSWORD:
        return await m.answer(f"❌ Password must be at least {ZIP_MIN_PASSWORD} characters. Send another one, or /cancel.")
    try:
        rows = _zip_export_rows(uid)
        data, n = await asyncio.to_thread(_zip_build, rows, pwd)
        if not n:
            await state.clear()
            return await m.answer("❌ No account could be exported.", reply_markup=kb(uid))
        fname = time.strftime("accounts_%Y%m%d_%H%M%S.zip")
        await m.answer_document(
            BufferedInputFile(data, filename=fname),
            caption=f"🔐 {n} account(s) · AES-256 encrypted\n"
                    "Upload this ZIP to the bot (any time) and send the password to restore them.")
        log_activity(uid, "zip_export", f"{n} accounts")
        await state.clear()
        await m.answer("✅ Export complete. Store the ZIP and its password separately.", reply_markup=kb(uid))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("zip export failed")
        await state.clear()
        await m.answer("❌ Export failed, nothing was changed. Please try again.", reply_markup=kb(uid))
        await _notify_error(m.bot, OWNER_ID, exc, "zip export")


@dp.message(Command("restore"))
@dp.message(ANY(B_IMPORT))
async def zip_import_ask(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(S.zip_import_file)
    await m.answer(
        hd("📦", "Import accounts", "any backup ZIP → accounts start automatically") +
        "Upload a <b>.zip</b> file now — from this bot or any other bot/tool.\n"
        "🔓 Not password-protected? It imports immediately, no password needed.\n"
        "🔑 Password-protected? Write it as the file's <b>caption</b> to import in one step "
        "(the message is deleted afterwards), or send it when asked.\n\nSend /cancel to abort.",
        reply_markup=back_kb())


@dp.message(StateFilter(None, S.zip_import_file), F.document)
async def zip_import_file(m: Message, state: FSMContext):
    uid = m.from_user.id
    doc = m.document
    in_flow = (await state.get_state()) == S.zip_import_file.state
    if not (doc.file_name or "").lower().endswith(".zip"):
        if in_flow:
            await m.answer("❌ Please send a .zip file, or /cancel.")
        return
    if doc.file_size and doc.file_size > ZIP_MAX_BYTES:
        return await m.answer("❌ ZIP is too large (max 20 MB).")
    try:
        buf = await m.bot.download(doc)
        data = buf.getvalue()
    except Exception as exc:
        log.warning("zip download failed: %r", exc)
        return await m.answer("❌ Could not download the file. Please upload it again.")
    caption = (m.caption or "").strip()
    try:
        needs_pwd = await asyncio.to_thread(_zip_needs_password, data)
    except Exception:
        needs_pwd = True
    if not needs_pwd:
        await state.clear()            # not password-protected at all - import right away
        if caption:
            await _safe_delete(m)
        return await zip_import_run(m, uid, data, "")
    if caption:
        await _safe_delete(m)          # the caption holds the password
        await state.clear()
        return await zip_import_run(m, uid, data, caption)
    await state.set_state(S.zip_import_pwd)
    await state.update_data(zip=data, tries=0)
    await m.answer("🔑 Now send the ZIP <b>password</b> (the message is deleted automatically).\n\nSend /cancel to abort.",
                   reply_markup=back_kb())


@dp.message(S.zip_import_pwd)
async def zip_import_pwd(m: Message, state: FSMContext):
    uid = m.from_user.id
    pwd = (m.text or "").strip()
    await _safe_delete(m)
    d = await state.get_data()
    data = d.get("zip")
    if not data:
        await state.clear()
        return await m.answer("❌ Session expired, upload the ZIP again.", reply_markup=kb(uid))
    if not pwd:
        return await m.answer("❌ Send the password as text, or /cancel.")
    res = await zip_import_run(m, uid, data, pwd, quiet_wrong=True)
    if res == "wrong":
        tries = int(d.get("tries", 0)) + 1
        if tries >= ZIP_MAX_TRIES:
            await state.clear()
            return await m.answer(f"❌ Wrong password {ZIP_MAX_TRIES} times. Import cancelled.", reply_markup=kb(uid))
        await state.update_data(tries=tries)
        return await m.answer(f"❌ Wrong password ({tries}/{ZIP_MAX_TRIES}). Try again, or /cancel.")
    await state.clear()


DEAD_SESSION_ERRORS = {
    "AuthKeyUnregistered": "session revoked/expired - log this account in again",
    "AuthKeyInvalid": "session invalid - log this account in again",
    "SessionRevoked": "session revoked - log this account in again",
    "SessionExpired": "session expired - log this account in again",
    "UserDeactivated": "account deleted/deactivated",
    "UserDeactivatedBan": "account banned by Telegram",
    "AuthKeyDuplicated": "session was used on two servers at once - stop the old bot, then log in again",
}


async def _probe_session(session):
    """Log the session in once with a light client (no updates, no voice) -> Telegram user object.
    The api_id/api_hash of the ORIGINAL bot do not matter: the session string carries its own api_id."""
    app = Client(f"probe{secrets.token_hex(4)}", api_id=API_ID, api_hash=API_HASH,
                 session_string=session, in_memory=True, no_updates=True)
    try:
        await asyncio.wait_for(app.start(), 60)
        return await asyncio.wait_for(app.get_me(), 30)
    finally:
        try:
            if getattr(app, "is_connected", False):
                await app.stop()
        except Exception:
            pass


async def zip_import_run(m: Message, uid, data, pwd, quiet_wrong=False):
    """Open the ZIP, check every session, SAVE it, then start it. Never raises.
    An account is saved as soon as Telegram confirms the session - starting (voice/dialogs) is best effort
    and the self-healing supervisor finishes it if anything is slow, so nothing valid is ever lost."""
    try:
        try:
            accounts = await asyncio.to_thread(_zip_read, data, pwd)
        except ValueError as e:
            if str(e) == "password":
                if not quiet_wrong:
                    await m.answer("❌ Wrong password. Upload the ZIP again with the correct password.", reply_markup=kb(uid))
                return "wrong"
            await m.answer(f"❌ {h(e)}", reply_markup=kb(uid))
            return "bad"
        if not accounts:
            await m.answer("❌ The backup contains no accounts.", reply_markup=kb(uid))
            return "bad"
        _seen_sess, _uniq = set(), []
        for _a in accounts:
            _k = str((_a or {}).get("session") or "").strip() if isinstance(_a, dict) else ""
            if _k and _k in _seen_sess:
                continue
            _seen_sess.add(_k)
            _uniq.append(_a)
        accounts = _uniq
        status = await m.answer(f"⏳ Importing {len(accounts)} account(s)… please wait.")
        running, pending, failed, skipped, seen = [], [], [], 0, set()
        _imp_sem = asyncio.Semaphore(IMPORT_CONCURRENCY)     # light login checks, many at once
        _start_sem = asyncio.Semaphore(START_CONCURRENCY)    # full client start (voice) at once
        prog = [0]

        async def _process(i, a):
            nonlocal skipped
            label = f"#{i}"
            lock, locked_id = None, None

            def _already_live(tgid):
                """True = this account is already connected right now (this import got here second,
                or the self-healing supervisor already recovered it). Reconnecting it would open a
                SECOND live connection with the same auth_key, and Telegram kills one of them with
                'used on two servers at once' (AuthKeyDuplicated) - so when it's already alive we
                leave it running untouched instead of probing/starting it again."""
                cur = RUNNING.get(tgid)
                return cur is not None and getattr(cur[0], "is_connected", False)

            try:
                if not isinstance(a, dict):
                    raise ValueError("bad entry")
                session = str(a.get("session") or "").strip()
                if not session:
                    raise ValueError("empty session in backup")
                try:
                    file_id = int(a.get("id"))
                except (TypeError, ValueError):
                    file_id = None               # fine: a backup from another bot may not include it
                label = h(a.get("name") or file_id or f"#{i}")

                # Hold this account's lock for the WHOLE probe+save+start sequence below, so the
                # self-healing supervisor (which runs on its own timer) cannot start the very same
                # account at the same time we do - that race is what produces a false
                # "AuthKeyDuplicated" on a perfectly good session.
                if file_id is not None:
                    locked_id = file_id
                    lock = CLIENT_LOCKS.setdefault(file_id, asyncio.Lock())
                    await lock.acquire()
                    if _already_live(file_id):
                        db.execute("UPDATE clients SET owner=?, session=? WHERE id=?",
                                   (uid, fernet.encrypt(session.encode()), file_id))
                        db.commit()
                        seen.add(file_id)
                        running.append(str(a.get("name") or file_id))
                        return

                # 1) ask Telegram if the session is alive (retry on flood / network trouble)
                me, probe_err = None, None
                for attempt in (1, 2, 3):
                    try:
                        async with _imp_sem:
                            me = await _probe_session(session)
                        probe_err = None
                        break
                    except FloodWait as fw:
                        probe_err = fw
                        await asyncio.sleep(min(int(getattr(fw, "value", 5)) + 1, 90))
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        probe_err = e
                        if type(e).__name__ in DEAD_SESSION_ERRORS:
                            break
                        await asyncio.sleep(2 * attempt)
                if me is None and type(probe_err).__name__ in DEAD_SESSION_ERRORS:
                    failed.append(f"{label} — {h(DEAD_SESSION_ERRORS[type(probe_err).__name__])}")
                    return
                if me is None and file_id is None:
                    failed.append(f"{label} — could not verify this session right now and the backup has no account id")
                    return

                tg_id = me.id if me is not None else file_id          # trust Telegram, not the file
                if locked_id != tg_id:                 # unknown id until now, or the file's id was wrong
                    if lock is not None:
                        lock.release()
                    locked_id = tg_id
                    lock = CLIENT_LOCKS.setdefault(tg_id, asyncio.Lock())
                    await lock.acquire()
                    if _already_live(tg_id):
                        db.execute("UPDATE clients SET owner=?, session=? WHERE id=?",
                                   (uid, fernet.encrypt(session.encode()), tg_id))
                        db.commit()
                        seen.add(tg_id)
                        running.append(str(a.get("name") or tg_id))
                        return
                if tg_id in seen:
                    skipped += 1
                    return
                ex = db.execute("SELECT owner FROM clients WHERE id=?", (tg_id,)).fetchone()
                if ex and ex[0] not in (uid, None) and (not is_owner(uid)):
                    skipped += 1                                         # belongs to another user
                    return
                if me is not None:
                    name = " ".join(x for x in [me.first_name, me.last_name] if x) or "NoName"
                    phone = ("+" + me.phone_number) if getattr(me, "phone_number", None) else (str(a.get("phone") or "ZIP"))
                else:                                                   # Telegram unreachable right now: keep file data
                    name = str(a.get("name") or "NoName")[:128]
                    phone = str(a.get("phone") or "ZIP")[:32]

                # 2) SAVE first -> the account can never be lost, the supervisor keeps trying to start it
                db.execute("INSERT OR REPLACE INTO clients(id,name,phone,session,owner) VALUES(?,?,?,?,?)",
                           (tg_id, name, phone, fernet.encrypt(session.encode()), uid))
                db.commit()
                seen.add(tg_id)

                # 3) start it now (best effort). The account's lock is already held (above),
                # so we call the locked starter directly instead of start_client() - going through
                # start_client here would try to acquire the SAME lock again and deadlock.
                try:
                    async with _start_sem:
                        await _start_client_locked(session, tg_id, uid)
                    running.append(name)
                except FloodWait:
                    pending.append(name)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning("import: %s saved but not started yet: %r", tg_id, e)
                    if type(e).__name__ in DEAD_SESSION_ERRORS:
                        db.execute("DELETE FROM clients WHERE id=?", (tg_id,)); db.commit()
                        seen.discard(tg_id)
                        failed.append(f"{label} — {h(DEAD_SESSION_ERRORS[type(e).__name__])}")
                    else:
                        pending.append(name)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("import: account %s failed: %r", label, e)
                failed.append(f"{label} — {h(type(e).__name__)}: {h(str(e)[:80])}")
            finally:
                if lock is not None and lock.locked():
                    try:
                        lock.release()
                    except RuntimeError:
                        pass
                prog[0] += 1
                if prog[0] % 5 == 0 and prog[0] < len(accounts):
                    try: await status.edit_text(f"⏳ Importing… {prog[0]}/{len(accounts)}")
                    except Exception: pass
        await asyncio.gather(*(_process(i, a) for i, a in enumerate(accounts, 1)))
        added = len(running) + len(pending)
        log_activity(uid, "zip_import", f"{added} added, {len(failed)} failed")
        if (not is_owner(uid)) and added:
            try:
                await notify_owner_activity(m.bot, m.from_user, "account_added", f"ZIP import: {added} account(s)")
            except Exception:
                pass
        lines = [f"✅ Added — <b>{added}</b>", f"🟢 Running now — <b>{len(running)}</b>"]
        if pending: lines.append(f"⏳ Saved, finishing start in background — <b>{len(pending)}</b>")
        if skipped: lines.append(f"⏭ Skipped — <b>{skipped}</b>")
        if failed:  lines.append(f"❌ Failed — <b>{len(failed)}</b>")
        body = tree(*lines)
        if failed:
            body += "\n<blockquote expandable>" + "\n".join(failed[:30]) + ("\n…" if len(failed) > 30 else "") + "</blockquote>"
        if pending:
            body += "\n\n🛠 The accounts marked ⏳ are already saved; the auto-recovery turns them on within ~20 seconds."
        body += ("\n\n⚠️ <b>Important:</b> the same account must NOT be running in two bots/servers at once. "
                 "If the old bot (or old server) still has these accounts online, Telegram kills the session. "
                 "Stop the old bot first, then import.")
        try: await status.delete()
        except Exception: pass
        await m.answer(hd("📦", "Import finished") + body, reply_markup=kb(uid))
        return "ok"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("zip import crashed")
        try:
            await m.answer("❌ Import failed unexpectedly. Already-added accounts are kept. Please try again.", reply_markup=kb(uid))
            await _notify_error(m.bot, OWNER_ID, exc, "zip import")
        except Exception:
            pass
        return "error"


# ====================================================================================
# HAND RAISE  -  for accounts that are muted in a live voice chat, automatically do the
# right thing: self-unmute if Telegram allows it, otherwise send the real "raise hand /
# ask to speak" request (raw.functions.phone.EditGroupCallParticipant), exactly like a
# person tapping that button in the Telegram app. Available to admin, VIP and regular users.
# ====================================================================================
async def _group_call_and_participants(app, chat):
    """Returns (call, {tg_id: (muted, can_self_unmute)}) for the live voice chat of `chat`,
    or (None, {}) if there is no live call right now."""
    peer = await app.resolve_peer(chat)
    if isinstance(peer, praw.types.InputPeerChannel):
        full = await app.invoke(praw.functions.channels.GetFullChannel(
            channel=praw.types.InputChannel(channel_id=peer.channel_id, access_hash=peer.access_hash)))
    elif isinstance(peer, praw.types.InputPeerChat):
        full = await app.invoke(praw.functions.messages.GetFullChat(chat_id=peer.chat_id))
    else:
        return None, {}
    call = getattr(full.full_chat, "call", None)
    if call is None:
        return None, {}
    out, offset = {}, ""
    for _ in range(30):
        r = await app.invoke(praw.functions.phone.GetGroupParticipants(
            call=call, ids=[], sources=[], offset=offset, limit=200))
        for p in r.participants:
            tgid = getattr(p.peer, "user_id", None)
            if tgid:
                out[tgid] = (bool(p.muted), bool(p.can_self_unmute))
        offset = r.next_offset
        if not offset or not r.participants:
            break
    return call, out


async def hr_targets(uid, chat):
    """Returns (call, [(tg_id, mode)]) for THIS user's accounts that are muted right now in that call.
    mode is 'unmute' (send muted=False) or 'raise' (send raise_hand=True, i.e. 'ask to speak')."""
    clients = user_clients(uid)
    call, parts = None, {}
    for _tid, (app, _c, _o) in clients:
        if not getattr(app, "is_connected", False):
            continue
        try:
            call, parts = await asyncio.wait_for(_group_call_and_participants(app, chat), 10)
            break
        except FloodWait:
            raise
        except Exception:
            continue
    if call is None:
        return None, []
    mine = {tid for tid, _v in clients}
    targets = [(tid, ("unmute" if can_self else "raise"))
               for tid, (muted, can_self) in parts.items() if tid in mine and muted]
    return call, targets


async def hr_apply(app, call, mode):
    if mode == "unmute":
        await app.invoke(praw.functions.phone.EditGroupCallParticipant(
            call=call, participant=praw.types.InputPeerSelf(), muted=False))
    else:
        await app.invoke(praw.functions.phone.EditGroupCallParticipant(
            call=call, participant=praw.types.InputPeerSelf(), raise_hand=True))


def hr_choose_view(avail, speed):
    txt = (hd("🖐", "Hand raise", "choose how many accounts") +
           tree(f"🔇 Muted accounts found — <b>{avail}</b>", f"⚡ Speed — <b>{NX_SPEEDS[speed][0]}</b>") +
           "\n\nHow many should be handled?\nTap a number below (or type any number).")
    nums = [n for n in (5, 10, 15, 20) if n < avail]
    rows, row = [], []
    for n in nums:
        row.append((str(n), f"hr:n:{n}", "primary"))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([("ALL", "hr:all", "success")])
    rows.append([(("✔ " if k == speed else "") + v[0], f"hr:sp:{k}") for k, v in NX_SPEEDS.items()])
    return txt, ikb(*rows)


async def hr_live_chats(uid):
    """Chats where at least one of THIS user's accounts is in a live voice chat right now
    (read straight from PyTgCalls - the same source the Command Center uses, always real-time)."""
    cm = await nx_call_map(force=True)
    mine = {tid for tid, _v in user_clients(uid)}
    chats = {}
    for tid, s in cm.items():
        if tid not in mine:
            continue
        for ch in s:
            chats.setdefault(ch, set()).add(tid)
    return chats


async def hr_offer_chat(send, state, uid, chat):
    """Shared by both the auto-pick (only one live chat) and the manual-pick (several live chats) paths:
    looks up how many of this user's accounts are muted in `chat` and shows the count chooser."""
    call, targets = await hr_targets(uid, chat)
    if call is None:
        return await send("❌ No active voice chat found there anymore.", reply_markup=kb(uid))
    if not targets:
        return await send("✅ None of your accounts in that call are muted right now - nothing to do.",
                          reply_markup=kb(uid))
    speed = nx_default_speed()
    await state.set_state(S.hr_count)
    await state.update_data(hr_chat=chat, hr_speed=speed)
    txt, markup = hr_choose_view(len(targets), speed)
    await send(txt, reply_markup=markup)


@dp.message(ANY(B_HANDRAISE))
async def hr_ask(m: Message, state: FSMContext):
    uid = m.from_user.id
    status = await m.answer("⏳ Checking which channels have a live call…")
    chats = await hr_live_chats(uid)
    try: await status.delete()
    except Exception: pass
    if not chats:
        await state.clear()
        return await m.answer("❌ None of your accounts are in a live voice chat right now.", reply_markup=kb(uid))
    if len(chats) == 1:
        return await hr_offer_chat(m.answer, state, uid, next(iter(chats)))
    await state.set_state(S.hr_pick)
    rows = []
    for ch in sorted(chats):
        title = await nx_title(ch)
        rows.append([(f"🎯 {title[:28]} ({len(chats[ch])})", f"hr:pick:{ch}")])
    rows.append([("❌ Cancel", "hr:pickcancel", "danger")])
    await m.answer(hd("🖐", "Hand raise", "pick the live channel") +
                   f"Found <b>{len(chats)}</b> live channel(s) with your accounts.", reply_markup=ikb(*rows))


@dp.callback_query(F.data.startswith("hr:pick"))
async def hr_pick_cb(c: CallbackQuery, state: FSMContext):
    try:
        uid = c.from_user.id
        if (await state.get_state()) != S.hr_pick.state:
            return await c.answer("Session expired - tap 🖐 Hand Raise again.", show_alert=True)
        if c.data == "hr:pickcancel":
            await state.clear()
            await c.answer("Cancelled")
            return await c.message.edit_text(hd("🖐", "Hand raise", "cancelled") + "No channel was picked.")
        chat = int(c.data.split(":")[2])
        await c.answer()
        await hr_offer_chat(c.message.edit_text, state, uid, chat)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("hr_pick_cb failed")
        try:
            await c.answer(f"⚠️ {type(e).__name__}: {e}"[:190], show_alert=True)
        except Exception:
            pass


async def hr_run_sequential(clients, app_mode, call, jitter, progress=None):
    """Apply hand-raise/self-unmute to every target account ONE AT A TIME (never in parallel).
    Unlike joining different voice chats, every account here edits the SAME group call - Telegram
    rate-limits that per call, so firing several accounts at once floods after the very first one
    and silently fails all the rest (this was the actual bug: only 1 account ever worked, no matter
    how many were requested). A short pause plus real retries on FloodWait fixes that."""
    LAST_ERR[0] = ""
    t0 = time.time()
    total = len(clients)
    ok = 0
    for i, (app, calls) in enumerate(clients, 1):
        done = False
        for attempt in range(3):
            try:
                if jitter:
                    await asyncio.sleep(random.uniform(*jitter))
                await hr_apply(app, call, app_mode[app])
                ok += 1
                done = True
                break
            except FloodWait as e:
                wait = min(int(getattr(e, "value", 5)) + 1, 90)
                if attempt == 2:
                    LAST_ERR[0] = f"FloodWait: waited up to {wait}s, still limited"
                    log.warning("hand raise: account still flood-limited after retries: %r", e)
                else:
                    await asyncio.sleep(wait)
            except UserAlreadyParticipant:
                ok += 1
                done = True
                break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                LAST_ERR[0] = f"{e.__class__.__name__}: {e}"
                log.warning("hand raise failed for one account: %r", e)
                break
        if progress:
            try:
                await progress(i, total, ok)
            except Exception:
                pass
    return ok, total - ok, max(1, int(time.time() - t0))


async def hr_run(bot, user, status_msg, state, count_wanted):
    uid = user.id
    data = await state.get_data()
    chat, speed = data.get("hr_chat"), data.get("hr_speed", "fast")
    await state.clear()
    if chat is None:
        return await bot.send_message(uid, "⚠️ Session expired. Tap 🖐 Hand Raise again.", reply_markup=kb(uid))
    call, targets = await hr_targets(uid, chat)
    if call is None or not targets:
        try: await status_msg.delete()
        except Exception: pass
        return await bot.send_message(uid, "✅ Nothing to do now (no live call, or no muted accounts left).",
                                      reply_markup=kb(uid))
    want = len(targets) if count_wanted is None else max(1, min(int(count_wanted), len(targets)))
    targets = targets[:want]
    tmap = dict(user_clients(uid))
    clients = [(tid, tmap[tid]) for tid, _mode in targets if tid in tmap]
    app_mode = {tmap[tid][0]: mode for tid, mode in targets if tid in tmap}
    label, _conc, jitter = NX_SPEEDS[speed]       # the speed label is still shown; accounts are
    jitter = jitter or (0.6, 1.2)                   # always run one-at-a-time (see hr_run_sequential)
    last = [0.0]

    async def progress(done, total, ok):
        if done < total and time.time() - last[0] < 2:
            return
        last[0] = time.time()
        bar = "▰" * round(10 * done / max(1, total)) + "▱" * (10 - round(10 * done / max(1, total)))
        try:
            await status_msg.edit_text(hd("🖐", "Handling raised hands", f"{label} · {total} account(s)") +
                                       f"<code>{bar}</code>  {done}/{total}  ✔ {ok}  ✘ {done - ok}")
        except Exception:
            pass

    ok, fail, secs = await hr_run_sequential(clients, app_mode, call, jitter, progress)
    n_unmute = sum(1 for _tid, mode in targets if mode == "unmute")
    n_raise = len(targets) - n_unmute
    details = f"chat={chat}; requested={want}; speed={speed}; success={ok}; failed={fail}"
    log_activity(uid, "hand_raise", details)
    await notify_owner_activity(bot, user, "hand_raise", details)
    try: await status_msg.delete()
    except Exception: pass
    await bot.send_message(uid, report(ok, fail, secs, "Hand raise") +
                           f"\n\n🔓 Self-unmuted — <b>{n_unmute}</b>\n🖐 Asked to speak — <b>{n_raise}</b>",
                           reply_markup=kb(uid))


@dp.callback_query(F.data.startswith("hr:"))
async def hr_cb(c: CallbackQuery, state: FSMContext):
    try:
        uid = c.from_user.id
        data = await state.get_data()
        if (await state.get_state()) != S.hr_count.state or "hr_chat" not in data:
            return await c.answer("Session expired - tap 🖐 Hand Raise again.", show_alert=True)
        p = c.data.split(":")
        if p[1] == "sp":
            if p[2] in NX_SPEEDS:
                await state.update_data(hr_speed=p[2])
                try:
                    _call, targets = await hr_targets(uid, data.get("hr_chat"))
                except Exception:
                    targets = []
                avail = max(1, len(targets))
                txt, markup = hr_choose_view(avail, p[2])
                try:
                    await c.message.edit_text(txt, reply_markup=markup)
                except TelegramBadRequest:
                    pass
            return await c.answer(f"Speed: {NX_SPEEDS.get(p[2], ('?',))[0]}")
        want = None if p[1] == "all" else int(p[2])
        await c.answer("Starting…")
        status = c.message
        try:
            await status.edit_text("⏳ Handling raised hands...")
        except Exception:
            pass
        await hr_run(c.bot, c.from_user, status, state, want)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("hr_cb failed")
        try:
            await c.answer(f"⚠️ {type(e).__name__}: {e}"[:190], show_alert=True)
        except Exception:
            pass


@dp.message(S.hr_count)
async def hr_typed(m: Message, state: FSMContext):
    t = (m.text or "").strip().lower()
    data = await state.get_data()
    try:
        _call, targets = await hr_targets(m.from_user.id, data.get("hr_chat"))
    except Exception:
        targets = []
    avail = max(1, len(targets))
    if t in ("all", "a"):
        n = None
    elif t.isdigit() and int(t) >= 1:
        n = min(int(t), avail)
    else:
        return await m.answer("❌ Send a number (e.g. 5), or tap one of the buttons. /cancel to abort.")
    status = await m.answer("⏳ Handling raised hands...")
    await hr_run(m.bot, m.from_user, status, state, n)


# ---------- boot ----------
# ====================================================================================
# NEXUS COMMAND CENTER  (added)  -  Fleet / Health / Voice Ops / Alerts / Live Monitor / Tools
# + new Voice Join flow: send a link -> choose how many accounts -> choose speed.
# Every number shown here is REAL: read live from RUNNING clients, PyTgCalls (group_calls), the
# database and the process itself. Nothing is invented and nothing existing was removed.
# ====================================================================================
db.executescript("""
CREATE TABLE IF NOT EXISTS incidents(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,
                                     kind TEXT NOT NULL, detail TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_incidents_ts ON incidents(ts DESC);
""")
db.commit()

MEM_LIMIT_MB = max(64, int(os.environ.get("MEM_LIMIT_MB", "1024")))   # only used to draw the Memory bar
NX_PAGE = 8                  # accounts per Fleet page
NX_LIVE = {}                 # admin id -> running Live Monitor task
NX_SNAP = {"init": False, "online": set(), "dead": set(), "down": set()}
NX_CALLS = {"t": 0.0, "map": {}}
NX_TITLES = {}               # chat id -> title (cache for Voice Ops)
NX_SPEEDS = {                # name -> (label, parallel accounts, random wait before each account (sec))
    "slow": ("🐢 Slower", 5, (0.8, 2.0)),
    "fast": ("⚡ Fast", 15, (0.1, 0.5)),
    "faster": ("🚀 Faster", max(30, CONCURRENCY), None),
}


def nx_incident(kind, detail=""):
    try:
        db.execute("INSERT INTO incidents(ts,kind,detail) VALUES(?,?,?)", (int(time.time()), kind, str(detail)[:200]))
        db.commit()
    except Exception:
        log.exception("incident write failed")


# every error the bot already reports to the owner is also counted as an incident
_nx_orig_notify_error = _notify_error


async def _notify_error(bot, user_id, exc, where="update"):
    try:
        nx_incident("error", f"{where}: {type(exc).__name__}")
    except Exception:
        pass
    return await _nx_orig_notify_error(bot, user_id, exc, where)


def nx_default_speed():
    r = db.execute("SELECT value FROM settings WHERE key='join_speed'").fetchone()
    return r[0] if r and r[0] in NX_SPEEDS else "fast"


def nx_mem_mb():
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    try:
        import resource, sys
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(r / 1048576) if sys.platform == "darwin" else int(r / 1024)
    except Exception:
        return 0


def nx_bar(value, total, width=10):
    total = max(1, total)
    filled = max(0, min(width, round(width * value / total)))
    return "█" * filled + "░" * (width - filled)


def nx_spark(buckets):
    chars = "▁▂▃▄▅▆▇█"
    top = max(buckets) if buckets else 0
    if top <= 0:
        return "▁" * len(buckets)
    return "".join(chars[min(7, int(round(7 * v / top)))] if v else "▁" for v in buckets)


def nx_hour_buckets():
    now = int(time.time())
    start = now - 24 * 3600
    b = [0] * 24
    for (t,) in db.execute("SELECT ts FROM incidents WHERE ts>=?", (start,)).fetchall():
        b[max(0, min(23, (t - start) // 3600))] += 1
    return b


def nx_uptime_text():
    secs = int(time.time() - BOOT_TIME)
    d, rem = divmod(secs, 86400)
    hrs, rem = divmod(rem, 3600)
    mins, sec = divmod(rem, 60)
    parts = []
    if d: parts.append(f"{d}d")
    if hrs or d: parts.append(f"{hrs}h")
    parts.append(f"{mins}m")
    parts.append(f"{sec}s")
    return " ".join(parts)


def nx_account_rows():
    return db.execute("SELECT id, name, phone, owner FROM clients ORDER BY id").fetchall()


def nx_status(tg_id):
    """online | recovering | dead  (offline accounts are 'recovering': the supervisor retries every 20s)"""
    cur = RUNNING.get(tg_id)
    if cur is not None and getattr(cur[0], "is_connected", False):
        return "online"
    lk = CLIENT_LOCKS.get(tg_id)
    if lk is not None and lk.locked():
        return "recovering"
    if DEAD_UNTIL.get(tg_id, 0) > time.time():
        return "dead"
    return "recovering"


NX_ICON = {"online": "🟢", "recovering": "🟡", "dead": "💀"}


def nx_counts(rows=None):
    rows = nx_account_rows() if rows is None else rows
    c = {"online": 0, "recovering": 0, "dead": 0, "total": len(rows)}
    for r in rows:
        c[nx_status(r[0])] += 1
    return c


async def nx_call_map(force=False):
    """REAL voice state: for every online account ask PyTgCalls which group calls it is sitting in."""
    now = time.time()
    if not force and now - NX_CALLS["t"] < 3:
        return NX_CALLS["map"]
    out = {}

    async def one(tid, v):
        try:
            if v[1] is None:
                out[tid] = set()
                return
            gc = await asyncio.wait_for(v[1].group_calls, 3)
            out[tid] = set(gc.keys())
        except Exception:
            out[tid] = set()

    await asyncio.gather(*(one(t, v) for t, v in list(RUNNING.items())))
    NX_CALLS["t"] = now
    NX_CALLS["map"] = out
    return out


async def nx_voice_stats():
    cm = await nx_call_map()
    chats = {}
    for tid, s in cm.items():
        for ch in s:
            chats.setdefault(ch, set()).add(tid)
    in_call = sum(1 for s in cm.values() if s)
    targets = set(chats) | {c for (_o, c) in AUTO_VC}
    return in_call, chats, targets


def nx_health(c, inc_hour):
    base = 100.0 if not c["total"] else 100.0 * c["online"] / c["total"]
    base -= min(30, inc_hour * 2)
    base -= min(20, c["dead"] * 5)
    return max(0, min(100, int(round(base))))


def nx_state(score):
    return "STABLE" if score >= 80 else ("DEGRADED" if score >= 50 else "CRITICAL")


def nx_inc_count(seconds):
    return count("SELECT COUNT(*) FROM incidents WHERE ts>=?", int(time.time()) - seconds)


async def nx_show(c, view):
    """Edit the message in place; never create duplicates when Telegram says 'not modified'."""
    text, markup = view
    try:
        await c.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return
        await c.message.answer(text, reply_markup=markup)
    except Exception:
        await c.message.answer(text, reply_markup=markup)


# ---------------------------------- Command Center ----------------------------------
async def v_nexus():
    rows = nx_account_rows()
    c = nx_counts(rows)
    in_call, chats, targets = await nx_voice_stats()
    hb = nx_hour_buckets()
    inc24, inc1 = sum(hb), nx_inc_count(3600)
    score = nx_health(c, inc1)
    mem = nx_mem_mb()
    pre = (f"Fleet   {nx_bar(c['online'], c['total'])}  {c['online']}/{c['total']}\n"
           f"Health  {nx_bar(score, 100)}  {score}\n"
           f"Voice   {nx_bar(in_call, max(1, c['online']))}  {in_call}/{c['online']}\n"
           f"Memory  {nx_bar(mem, MEM_LIMIT_MB)}  {mem} MB")
    txt = (hd("🛰", "Command center", "live fleet overview") +
           tree(f"🛰 System — <b>{nx_state(score)}</b>", f"🕒 Uptime — <b>{nx_uptime_text()}</b>",
                f"🎯 Targets — <b>{len(targets)} · in call {in_call}</b>") +
           f"\n<pre>{pre}</pre>\n24h  <code>{nx_spark(hb)}</code>\n\n"
           f"▲ <b>{inc24}</b> incident(s) in 24h · auto-handled\n\n<i>Updated {time.strftime('%H:%M:%S')}</i>")
    kbd = ikb([("📡 Fleet", "nx:fl:a:0", "primary"), ("🎧 Voice Ops", "nx:vo", "success")],
              [("🩺 Health", "nx:hl", "primary"), ("📜 Activity", "adm:activity", "primary")],
              [("🔔 Alerts", "nx:al", "success"), ("⚙ Settings", "nx:st", "success")],
              [("📺 Live Monitor", "nx:live", "primary"), ("🔄 Refresh", "nx:home")],
              [("🧰 Tools", "nx:tl", "danger"), ("👑 Admin Console", "adm:home", "danger")])
    return txt, kbd


# ---------------------------------- Fleet ----------------------------------
def v_fleet(flt="a", page=0, note=""):
    allrows = nx_account_rows()
    c = nx_counts(allrows)
    rows = [r for r in allrows if flt != "i" or nx_status(r[0]) != "online"]
    pages = max(1, -(-len(rows) // NX_PAGE))
    page = max(0, min(page, pages - 1))
    chunk = rows[page * NX_PAGE:(page + 1) * NX_PAGE]
    txt = (note + (hd("📡", "Fleet", f"{c['online']} online · {c['recovering']} recovering · {c['dead']} dead")) +
           f"<pre>Online  {nx_bar(c['online'], c['total'])}  {c['online']}/{c['total']}</pre>\n"
           f"<i>page {page + 1}/{pages}</i>\n\n" +
           ("Tap an account for details and controls." if rows else "No accounts in this view."))
    btns, row = [], []
    for tid, name, phone, _o in chunk:
        label = (name or "").strip()
        if not label or label == "NoName":
            label = (phone or str(tid)).strip()
        row.append((f"{NX_ICON[nx_status(tid)]} {label[:16]}", f"nx:ac:{tid}:{flt}:{page}"))
        if len(row) == 2:
            btns.append(row); row = []
    if row:
        btns.append(row)
    btns.append([("◀️", f"nx:fl:{flt}:{(page - 1) % pages}"), (f"{page + 1}/{pages}", "nx:noop"),
                 ("▶️", f"nx:fl:{flt}:{(page + 1) % pages}")])
    btns.append([("✔ All" if flt == "a" else "All", "nx:fl:a:0", "primary"),
                 ("✔ Issues" if flt == "i" else "Issues", "nx:fl:i:0", "danger")])
    btns.append([("🛟 Heal All Issues", f"nx:heal:{flt}", "success")])
    btns.append([("🔙 Back", "nx:home")])
    return txt, ikb(*btns)


async def v_account(tid, flt, page):
    row = db.execute("SELECT id, name, phone, owner FROM clients WHERE id=?", (tid,)).fetchone()
    back = ikb([("🔙 Back", f"nx:fl:{flt}:{page}")])
    if not row:
        return hd("❌", "Account", "not found") + "This account no longer exists.", back
    _id, name, phone, owner = row
    st = nx_status(tid)
    cm = await nx_call_map()
    chats = sorted(cm.get(tid, ()))
    stxt = {"online": "🟢 Online", "recovering": "🟡 Recovering (auto-retry every 20s)",
            "dead": "💀 Dead session - log this account in again"}[st]
    lines = [f"👤 Name — <b>{h(name or 'NoName')}</b>", f"📞 Phone — <b>{h(phone or '—')}</b>",
             f"🆔 ID — <code>{tid}</code>", f"📡 Status — <b>{stxt}</b>",
             f"👥 Owner — <b>{h(owner_name(owner))}</b>", f"🎧 In call — <b>{len(chats)}</b>"]
    if chats:
        lines.append("🎯 Chats — <code>" + h(", ".join(str(x) for x in chats[:6])) + "</code>")
    return (hd("📡", "Account", "details and controls") + tree(*lines),
            ikb([("🔄 Restart", f"nx:acr:{tid}:{flt}:{page}", "primary"),
                 ("🔇 Leave calls", f"nx:acl:{tid}:{flt}:{page}", "danger")],
                [("🔙 Back", f"nx:fl:{flt}:{page}")]))


async def nx_restart_one(tg_id, force=False):
    r = db.execute("SELECT session, owner FROM clients WHERE id=?", (tg_id,)).fetchone()
    if not r:
        return False, "account not found"
    DEAD_UNTIL.pop(tg_id, None)
    try:
        await start_client(fernet.decrypt(r[0]).decode(), tg_id, r[1] or OWNER_ID, only_if_down=not force)
        return True, ""
    except asyncio.CancelledError:
        raise
    except FloodWait as e:
        return False, f"FloodWait {e.value}s"
    except Exception as e:
        n = type(e).__name__
        if n in DEAD_SESSION_ERRORS:
            DEAD_UNTIL[tg_id] = time.time() + 1800
            return False, DEAD_SESSION_ERRORS[n]
        return False, f"{n}: {str(e)[:60]}"


async def nx_heal(rows):
    """Restart every given account (a few at a time). Returns (ok, [(id, reason)])."""
    sem = asyncio.Semaphore(START_CONCURRENCY)
    bad = []

    async def one(tid):
        async with sem:
            ok, why = await nx_restart_one(tid)
            if not ok:
                bad.append((tid, why))
            return ok

    res = await asyncio.gather(*(one(r[0]) for r in rows))
    NX_CALLS["t"] = 0.0
    return sum(1 for x in res if x), bad


# ---------------------------------- Voice Ops ----------------------------------
async def nx_title(chat_id):
    if chat_id in NX_TITLES:
        return NX_TITLES[chat_id]
    for _t, v in list(RUNNING.items()):
        if not getattr(v[0], "is_connected", False):
            continue
        try:
            ch = await asyncio.wait_for(v[0].get_chat(chat_id), 4)
            NX_TITLES[chat_id] = (ch.title or ch.first_name or str(chat_id))
            return NX_TITLES[chat_id]
        except Exception:
            break
    return str(chat_id)


async def v_voiceops():
    in_call, chats, targets = await nx_voice_stats()
    c = nx_counts()
    lines = []
    for ch, accs in sorted(chats.items(), key=lambda kv: -len(kv[1]))[:10]:
        lines.append(f"🎯 {h(await nx_title(ch))} — <b>{len(accs)} in call</b>")
    auto_only = [ch for (_o, ch) in AUTO_VC if ch not in chats]
    for ch in sorted(set(auto_only))[:5]:
        lines.append(f"🤖 {h(await nx_title(ch) if isinstance(ch, int) else ch)} — <b>Auto Call waiting</b>")
    body = tree(*lines, expand=len(lines) > 6) if lines else "No live calls right now."
    txt = (hd("🎧", "Voice ops", "real-time call state") +
           tree(f"📱 Online accounts — <b>{c['online']}</b>", f"🎧 Accounts in call — <b>{in_call}</b>",
                f"🎯 Targets — <b>{len(targets)}</b>") + "\n\n" + body + f"\n\n<i>Updated {time.strftime('%H:%M:%S')}</i>")
    return txt, ikb([("🎧 Join Live", "nx:vj", "success"), ("🔇 Leave", "nx:vl", "danger")],
                    [("🔇 Leave All Calls", "nx:vla", "danger")],
                    [("🔄 Refresh", "nx:vo"), ("🔙 Back", "nx:home")])


# ---------------------------------- Health ----------------------------------
async def v_health():
    c = nx_counts()
    inc1, inc24 = nx_inc_count(3600), nx_inc_count(86400)
    score = nx_health(c, inc1)
    t0 = time.time()
    try:
        db.execute("SELECT 1").fetchone()
        db_ms = f"{(time.time() - t0) * 1000:.1f} ms"
    except Exception:
        db_ms = "FAILED"
    tg_ms, tc_ms = "n/a", "n/a"
    for _t, v in list(RUNNING.items()):
        if getattr(v[0], "is_connected", False):
            try:
                t1 = time.time()
                await asyncio.wait_for(v[0].get_me(), 5)
                tg_ms = f"{(time.time() - t1) * 1000:.0f} ms"
                if v[1] is not None:
                    tc_ms = f"{float(v[1].ping):.1f} ms"
            except Exception:
                tg_ms = "timeout"
            break
    alive = sum(1 for t in asyncio.all_tasks() if (t.get_name() or "").startswith("guard-") and not t.done())
    try:
        load = f"{os.getloadavg()[0]:.2f}"
    except Exception:
        load = "n/a"
    flag = "✅" if score >= 80 else ("⚠️" if score >= 50 else "❌")
    txt = (hd("🩺", "Health", "live checks") +
           f"<pre>Score   {nx_bar(score, 100)}  {score}/100</pre>\n" +
           tree(f"{flag} Verdict — <b>{nx_state(score)}</b>",
                f"🟢 Online — <b>{c['online']}/{c['total']}</b>",
                f"🟡 Recovering — <b>{c['recovering']}</b>", f"💀 Dead sessions — <b>{c['dead']}</b>",
                f"🗄 Database — <b>{db_ms}</b>", f"📡 Telegram ping — <b>{tg_ms}</b>",
                f"🎙 Voice engine ping — <b>{tc_ms}</b>",
                f"🧵 Background guards — <b>{alive}</b> running",
                f"💾 Memory — <b>{nx_mem_mb()} MB</b>", f"📈 CPU load — <b>{load}</b>",
                f"▲ Incidents — <b>{inc1}</b> /h · <b>{inc24}</b> /24h") +
           f"\n\n<i>Updated {time.strftime('%H:%M:%S')}</i>")
    return txt, ikb([("🛟 Heal All Issues", "nx:heal:a", "success"), ("🔄 Refresh", "nx:hl")],
                    [("🔙 Back", "nx:home")])


# ---------------------------------- Alerts ----------------------------------
def v_alerts():
    rows = db.execute("SELECT ts, kind, detail FROM incidents ORDER BY id DESC LIMIT 15").fetchall()
    icons = {"offline": "🟡", "dead": "💀", "recovered": "🟢", "error": "⚠️"}
    lines = [f"{icons.get(k, '•')} {time.strftime('%H:%M:%S', time.localtime(t))} · <b>{h(k)}</b> · {h(d)}" for t, k, d in rows]
    txt = hd("🔔", "Alerts", "latest incidents (auto-handled)") + (
        f"<blockquote expandable>{chr(10).join(lines)}</blockquote>" if lines else "✅ No incidents recorded. All quiet.")
    return txt, ikb([("🧹 Clear Alerts", "nx:alc", "danger"), ("🔄 Refresh", "nx:al")], [("🔙 Back", "nx:home")])


# ---------------------------------- Settings / Tools ----------------------------------
def v_nx_settings():
    cur = nx_default_speed()
    txt = hd("⚙", "Settings", "command center") + tree(f"⚡ Default join speed — <b>{NX_SPEEDS[cur][0]}</b>",
                                                       f"💾 Memory bar limit — <b>{MEM_LIMIT_MB} MB</b>")
    btns = [[(("✔ " if k == cur else "") + v[0], f"nx:sp:{k}") for k, v in NX_SPEEDS.items()],
            [("⚙ More settings", "nx:st2")], [("🔙 Back", "nx:home")]]
    return txt, ikb(*btns)


def v_nx_tools():
    pend = count("SELECT COUNT(*) FROM users WHERE status='pending'")
    txt = hd("🧰", "Tools", "admin shortcuts") + tree(f"📥 Pending requests — <b>{pend}</b>",
                                                       f"🟢 Online accounts — <b>{len(RUNNING)}</b>")
    return txt, ikb([("🛟 Heal All Issues", "nx:heal:a", "success"), ("🔄 Restart All", "nx:rsall", "primary")],
                    [("📤 Account Backup", "nx:bk", "success"), ("📥 Restore ZIP", "nx:rs", "primary")],
                    [("📢 Broadcast", "nx:bc", "primary"), ("✉️ Message User", "nx:dm", "success")],
                    [("🔐 Admin Login", "nx:lk", "danger"), ("🧊 Clear Cache", "nx:cc")],
                    [("🔙 Back", "nx:home")])


# ---------------------------------- Live Monitor ----------------------------------
async def v_live(t_end):
    c = nx_counts()
    in_call, _chats, targets = await nx_voice_stats()
    inc1 = nx_inc_count(3600)
    score = nx_health(c, inc1)
    recent = db.execute("SELECT ts, kind, detail FROM incidents ORDER BY id DESC LIMIT 3").fetchall()
    rec = "\n".join(f"{time.strftime('%H:%M:%S', time.localtime(t))} {k} {d}" for t, k, d in recent) or "no incidents"
    left = max(0, int(t_end - time.time()))
    txt = (hd("📺", "Live monitor", "refreshes every 3 seconds") +
           f"<pre>Fleet   {nx_bar(c['online'], c['total'])}  {c['online']}/{c['total']}\n"
           f"Voice   {nx_bar(in_call, max(1, c['online']))}  {in_call}/{c['online']}\n"
           f"Health  {nx_bar(score, 100)}  {score}\n"
           f"Memory  {nx_bar(nx_mem_mb(), MEM_LIMIT_MB)}  {nx_mem_mb()} MB</pre>\n" +
           tree(f"🟡 Recovering — <b>{c['recovering']}</b>", f"💀 Dead — <b>{c['dead']}</b>",
                f"🎯 Targets — <b>{len(targets)}</b>", f"▲ Incidents (1h) — <b>{inc1}</b>") +
           f"\n<blockquote expandable>{h(rec)}</blockquote>\n<i>{time.strftime('%H:%M:%S')} · stops in {left}s</i>")
    return txt, ikb([("⏹ Stop", "nx:livestop", "danger"), ("🔙 Center", "nx:home")])


async def nx_live_loop(bot, chat_id, msg_id, uid, duration=180):
    t_end = time.time() + duration
    me = asyncio.current_task()
    try:
        while time.time() < t_end:
            text, markup = await v_live(t_end)
            try:
                await bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, reply_markup=markup)
            except TelegramBadRequest as e:
                if "not modified" not in str(e).lower():
                    break
            except Exception:
                break
            await asyncio.sleep(3)
        try:
            text, markup = await v_nexus()
            await bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, reply_markup=markup)
        except Exception:
            pass
    except asyncio.CancelledError:
        pass
    finally:
        if NX_LIVE.get(uid) is me:
            NX_LIVE.pop(uid, None)


def nx_stop_live(uid):
    t = NX_LIVE.pop(uid, None)
    if t and not t.done():
        t.cancel()


# ---------------------------------- background monitor ----------------------------------
async def nx_monitor():
    """Every 10s compare the fleet with the last snapshot and record real incidents."""
    last_prune = 0.0
    while True:
        try:
            now = time.time()
            known = {r[0] for r in db.execute("SELECT id FROM clients").fetchall()}
            online = {t for t, v in RUNNING.items() if getattr(v[0], "is_connected", False)}
            dead = {t for t, u in DEAD_UNTIL.items() if u > now and t in known}
            if NX_SNAP["init"]:
                for t in (NX_SNAP["online"] - online):
                    if t in known and t not in dead:
                        NX_SNAP["down"].add(t)
                        nx_incident("offline", f"{t} disconnected")
                for t in (dead - NX_SNAP["dead"]):
                    NX_SNAP["down"].add(t)
                    nx_incident("dead", f"{t} session dead")
                for t in list(NX_SNAP["down"]):
                    if t in online:
                        NX_SNAP["down"].discard(t)
                        nx_incident("recovered", f"{t} back online")
                    elif t not in known:
                        NX_SNAP["down"].discard(t)
            NX_SNAP.update(init=True, online=online, dead=dead)
            if now - last_prune > 3600:
                db.execute("DELETE FROM incidents WHERE ts<?", (int(now) - 7 * 86400,))
                db.commit()
                last_prune = now
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("nexus monitor cycle failed")
        await asyncio.sleep(10)


# ---------------------------------- handlers ----------------------------------
@dp.message(Command("center"))
@dp.message(ANY(B_NEXUS))
async def nx_center_btn(m: Message):
    if (not is_owner(m.from_user.id)):
        return await m.answer("⛔ Admin only.")
    txt, markup = await v_nexus()
    await m.answer(txt, reply_markup=markup)


@dp.callback_query(F.data.startswith("nx:"))
async def nx_cb(c: CallbackQuery, state: FSMContext):
    try:
        await _nx_cb(c, state)
    except Exception as e:
        log.exception("nx_cb failed")
        try:
            await c.answer(f"⚠️ {type(e).__name__}: {e}"[:190], show_alert=True)
        except Exception:
            pass


async def _nx_cb(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    if (not is_owner(uid)):
        return await c.answer("⛔ Admin only", show_alert=True)
    p = c.data.split(":")
    act = p[1]
    if act != "live":
        nx_stop_live(uid)
    if act == "noop":
        return await c.answer()
    if act == "home":
        await nx_show(c, await v_nexus()); return await c.answer("Updated")
    if act == "fl":
        await nx_show(c, v_fleet(p[2], int(p[3]))); return await c.answer()
    if act == "ac":
        await nx_show(c, await v_account(int(p[2]), p[3], int(p[4]))); return await c.answer()
    if act == "acr":
        tid, flt, page = int(p[2]), p[3], int(p[4])
        await c.answer("Restarting…")
        ok, why = await nx_restart_one(tid, force=True)
        NX_CALLS["t"] = 0.0
        txt, markup = await v_account(tid, flt, page)
        note = ("✅ Restarted.\n\n" if ok else f"❌ Restart failed: {h(why)}\n\n")
        return await nx_show(c, (note + txt, markup))
    if act == "acl":
        tid, flt, page = int(p[2]), p[3], int(p[4])
        v = RUNNING.get(tid)
        left = 0
        if v and v[1] is not None:
            for ch in sorted((await nx_call_map(force=True)).get(tid, ())):
                try:
                    await vc_leave(v[0], v[1], ch)
                    left += 1
                    for (o, cc) in list(AUTO_VC):
                        if cc == ch:
                            auto_mark_left(o, cc)
                except Exception as e:
                    log.warning("leave %s/%s failed: %r", tid, ch, e)
        NX_CALLS["t"] = 0.0
        await c.answer(f"Left {left} call(s)", show_alert=True)
        return await nx_show(c, await v_account(tid, flt, page))
    if act == "heal":
        flt = p[2]
        rows = [r for r in nx_account_rows() if nx_status(r[0]) != "online"]
        if not rows:
            return await c.answer("✅ All accounts are healthy.", show_alert=True)
        await c.answer(f"Healing {len(rows)} account(s)…")
        try:
            await c.message.edit_text(hd("🛟", "Healing", f"{len(rows)} account(s)") + "⏳ Restarting issues… please wait.")
        except Exception:
            pass
        ok, bad = await nx_heal(rows)
        note = hd("🛟", "Heal finished") + tree(f"✅ Recovered — <b>{ok}</b>", f"❌ Still failing — <b>{len(bad)}</b>")
        if bad:
            note += "\n<blockquote expandable>" + "\n".join(f"{t} — {h(w)}" for t, w in bad[:15]) + "</blockquote>"
        nx_incident("recovered", f"heal all: {ok} ok, {len(bad)} failed")
        return await nx_show(c, v_fleet(flt, 0, note=note + "\n\n"))
    if act == "vo":
        await nx_show(c, await v_voiceops()); return await c.answer()
    if act == "vj":
        await c.answer()
        return await jvc_ask(c.message, state)
    if act == "vl":
        await c.answer()
        return await lvc_ask(c.message, state)
    if act == "vla":
        await c.answer("Leaving all calls…")
        cm = await nx_call_map(force=True)
        sem = _LEAVE_SEM
        total = 0

        async def one(tid, chs):
            nonlocal total
            v = RUNNING.get(tid)
            for ch in chs:
                async with sem:
                    try:
                        await vc_leave(v[0], v[1], ch)
                        total += 1
                    except Exception as e:
                        log.warning("leave-all %s/%s: %r", tid, ch, e)

        await asyncio.gather(*(one(t, s) for t, s in cm.items() if s and RUNNING.get(t)))
        for (o, cc) in list(AUTO_VC):
            auto_mark_left(o, cc)
        NX_CALLS["t"] = 0.0
        return await nx_show(c, await v_voiceops())
    if act == "hl":
        await nx_show(c, await v_health()); return await c.answer("Updated")
    if act == "al":
        await nx_show(c, v_alerts()); return await c.answer()
    if act == "alc":
        db.execute("DELETE FROM incidents"); db.commit()
        await nx_show(c, v_alerts()); return await c.answer("Cleared")
    if act == "st":
        await nx_show(c, v_nx_settings()); return await c.answer()
    if act == "sp":
        if p[2] in NX_SPEEDS:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('join_speed',?)", (p[2],)); db.commit()
        await nx_show(c, v_nx_settings()); return await c.answer("Saved")
    if act == "st2":
        txt, markup = v_settings(uid)
        rows = list(markup.inline_keyboard) + [[ibtn("🛰 Command Center", "nx:home", "primary")]]
        await nx_show(c, (txt, InlineKeyboardMarkup(inline_keyboard=rows))); return await c.answer()
    if act == "tl":
        await nx_show(c, v_nx_tools()); return await c.answer()
    if act == "rsall":
        rows = nx_account_rows()
        await c.answer(f"Restarting {len(rows)}…")
        sem = asyncio.Semaphore(START_CONCURRENCY)

        async def one(tid):
            async with sem:
                return (await nx_restart_one(tid, force=True))[0]

        res = await asyncio.gather(*(one(r[0]) for r in rows))
        NX_CALLS["t"] = 0.0
        await c.message.answer(f"🔄 Restart done.\n✅ OK: {sum(1 for x in res if x)}\n❌ Failed: {sum(1 for x in res if not x)}")
        return await nx_show(c, v_nx_tools())
    if act == "cc":
        n = len(SEEN); SEEN.clear()
        return await c.answer(f"🧊 Cleared {n} cached entries", show_alert=True)
    if act == "bk":
        n = len(_zip_export_rows(uid))
        if not n:
            return await c.answer("You have no accounts to export.", show_alert=True)
        await state.clear(); await state.set_state(S.zip_export_pwd)
        await c.message.answer(hd("🔐", "Export accounts", f"{n} account(s) → AES-256 encrypted ZIP") +
                               f"Send a <b>password</b> for the ZIP (at least {ZIP_MIN_PASSWORD} characters).\n"
                               "Your password message is deleted automatically.\n\nSend /cancel to abort.",
                               reply_markup=back_kb())
        return await c.answer()
    if act == "rs":
        await state.clear(); await state.set_state(S.zip_import_file)
        await c.message.answer(hd("📦", "Import accounts", "encrypted ZIP → accounts start automatically") +
                               "Upload the <b>.zip</b> file now (caption = password for one-step import).\n\nSend /cancel to abort.",
                               reply_markup=back_kb())
        return await c.answer()
    if act == "bc":
        await state.set_state(S.broadcast)
        await c.message.answer(hd("📢", "Broadcast", "sent to every approved user") +
                               "Send the message to broadcast to all approved users.\n\nSend /cancel to abort.",
                               reply_markup=back_kb())
        return await c.answer()
    if act == "dm":
        await state.set_state(S.dm_target)
        await c.message.answer(hd("✉️", "Message user", "one user, one message") +
                               "Send the user's numeric ID or @username.\n\nSend /cancel to abort.", reply_markup=back_kb())
        return await c.answer()
    if act == "lk":
        await state.set_state(S.adm_lookup)
        await c.message.answer(hd("🔐", "Admin login", "check a saved account") +
                               "Send the phone number with country code (e.g. +8801XXXXXXXXX).\n"
                               "This only checks the saved list - it never requests or forwards an OTP.\n\nSend /cancel to abort.",
                               reply_markup=back_kb())
        return await c.answer()
    if act == "live":
        nx_stop_live(uid)
        t_end = time.time() + 180
        text, markup = await v_live(t_end)
        await nx_show(c, (text, markup))
        NX_LIVE[uid] = asyncio.create_task(nx_live_loop(c.bot, c.message.chat.id, c.message.message_id, uid),
                                           name=f"nx-live-{uid}")
        return await c.answer("Live monitor ON")
    if act == "livestop":
        await nx_show(c, await v_nexus()); return await c.answer("Stopped")
    await c.answer()


@dp.message(S.dm_target)
async def nx_dm_target(m: Message, state: FSMContext):
    if (not is_owner(m.from_user.id)):
        return
    q = (m.text or "").strip().lstrip("@")
    if q.isdigit():
        target = int(q)
    else:
        row = db.execute("SELECT user_id FROM users WHERE username=? COLLATE NOCASE", (q,)).fetchone()
        target = row[0] if row else None
    if not target:
        return await m.answer("❌ User not found. Send a numeric ID or the @username of someone who used the bot. /cancel to abort.")
    await state.update_data(dm_to=target)
    await state.set_state(S.dm_text)
    await m.answer(f"✉️ Send the message for <b>{h(owner_name(target))}</b> (<code>{target}</code>).")


@dp.message(S.dm_text)
async def nx_dm_text(m: Message, state: FSMContext):
    if (not is_owner(m.from_user.id)):
        return
    target = (await state.get_data()).get("dm_to")
    await state.clear()
    try:
        await m.bot.copy_message(target, m.chat.id, m.message_id)
        await m.answer("✅ Message delivered.", reply_markup=kb(OWNER_ID))
    except Exception as e:
        await m.answer(f"❌ Could not deliver ({h(type(e).__name__)}). The user may have blocked the bot or never started it.",
                       reply_markup=kb(OWNER_ID))


@dp.message(S.adm_lookup)
async def nx_adm_lookup(m: Message, state: FSMContext):
    if (not is_owner(m.from_user.id)):
        await state.clear()
        return await m.answer("⛔ Admin only.")
    raw_phone = (m.text or "").strip()
    phone = re.sub(r"[\s()\-]", "", raw_phone)
    if not re.fullmatch(r"\+?[0-9]{7,16}", phone):
        return await m.answer("❌ Invalid phone number. Include the country code, e.g. +8801XXXXXXXXX.")
    row = db.execute("SELECT id, name, phone, owner FROM clients WHERE REPLACE(REPLACE(REPLACE(phone,' ',''),'-',''),'(','')=? "
                     "OR phone=? LIMIT 1", (phone, raw_phone)).fetchone()
    await state.clear()
    if not row:
        return await m.answer(hd("❌", "Account not found", "no matching saved account") +
                              "This number is not in the bot's account list.", reply_markup=kb(OWNER_ID))
    cid, name, saved, owner = row
    digits = re.sub(r"\D", "", saved or "")
    masked = ("+" + digits[:3] + "••••" + digits[-3:]) if len(digits) >= 7 else "hidden"
    await m.answer(hd("✅", "Account found", "saved account match") +
                   tree(f"👤 Name — <b>{h(name)}</b>", f"📞 Number — <code>{h(masked)}</code>",
                        f"🆔 Telegram ID — <code>{cid}</code>",
                        f"📡 Status — <b>{NX_ICON[nx_status(cid)]} {nx_status(cid)}</b>",
                        f"👥 Added by — <b>{h(owner_name(owner))}</b>") +
                   "\n\n🔒 For security this lookup never retrieves or forwards login codes.", reply_markup=kb(OWNER_ID))


# ====================================================================================
# NEW VOICE JOIN FLOW:  link / @username / chat id  ->  how many accounts  ->  speed
# ====================================================================================
def nx_avail(uid):
    """Accounts this user can really use for one join (online + the VIP key's per-call cap)."""
    n = len(user_clients(uid))
    lim = key_limits(uid) if is_vip(uid) else None
    if lim and lim["max_acc"]:
        n = min(n, lim["max_acc"])
    return n


def nx_choose_view(avail, speed, title, live_txt):
    txt = (hd("🎧", "Live join", "choose how many accounts") +
           tree(f"🎯 Target — <b>{h(title)}</b>", live_txt, f"📱 Accounts available — <b>{avail}</b>",
                f"⚡ Speed — <b>{NX_SPEEDS[speed][0]}</b>") +
           "\n\nHow many participants should join the live?\nTap a number below (or type any number).")
    nums = [n for n in (5, 10, 15, 20) if n < avail]
    rows, row = [], []
    for n in nums:
        row.append((str(n), f"jv:n:{n}", "primary"))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([("ALL", "jv:all", "success")])
    rows.append([(("✔ " if k == speed else "") + v[0], f"jv:sp:{k}") for k, v in NX_SPEEDS.items()])
    return txt, ikb(*rows)


async def nx_join_choose(m: Message, state: FSMContext, chat):
    """Called by the Voice Join handler right after the target was understood."""
    uid = m.from_user.id
    avail = nx_avail(uid)
    if avail <= 0:
        await state.clear()
        return await m.answer("❌ No online accounts to join with. Add accounts first (or wait for them to log in).",
                              reply_markup=kb(uid))
    title, live_txt, cid = str(chat), "⚪ Live — <b>not checked</b>", None
    for _t, v in user_clients(uid):
        if not getattr(v[0], "is_connected", False):
            continue
        try:
            ch = await asyncio.wait_for(v[0].get_chat(chat), 8)
            title, cid = (ch.title or ch.first_name or str(chat)), ch.id
            known, call_id = await asyncio.wait_for(_active_call_id(v[0], ch.id), 8)
            if known:
                live_txt = "🔴 Live — <b>running now</b>" if call_id else "⚪ Live — <b>no live detected yet</b>"
        except Exception:
            pass
        break
    speed = nx_default_speed()
    await state.set_state(S.jv_count)
    await state.update_data(jv_chat=chat, jv_cid=cid, jv_title=title, jv_live=live_txt, jv_speed=speed)
    txt, markup = nx_choose_view(avail, speed, title, live_txt)
    await m.answer(txt, reply_markup=markup)


async def nx_join_run(bot, user, status_msg, state, count_wanted):
    """Join with the chosen number of accounts and speed, with a live progress bar."""
    uid = user.id
    data = await state.get_data()
    chat, cid, speed = data.get("jv_chat"), data.get("jv_cid"), data.get("jv_speed", "fast")
    await state.clear()
    if chat is None:
        return await bot.send_message(uid, "⚠️ Session expired. Tap 🎧 Voice Join again.", reply_markup=kb(uid))
    clients = user_clients(uid)
    if not clients:
        return await bot.send_message(uid, "❌ No online accounts.", reply_markup=kb(uid))
    allowed, why, max_acc = check_vc_limit(uid, chat)
    if not allowed:
        return await bot.send_message(uid, why, reply_markup=kb(uid))
    want = len(clients) if count_wanted is None else max(1, min(int(count_wanted), len(clients)))
    if max_acc:
        want = min(want, max_acc)
    try:    # prefer accounts that are NOT already in this call
        cm = await nx_call_map(force=True)
        if cid is not None:
            clients = sorted(clients, key=lambda kv: 1 if cid in cm.get(kv[0], ()) else 0)
    except Exception:
        pass
    clients = clients[:want]
    label, conc, jitter = NX_SPEEDS[speed]
    last = [0.0]

    async def progress(done, total, ok):
        if done < total and time.time() - last[0] < 2:
            return
        last[0] = time.time()
        bar = "▰" * round(10 * done / max(1, total)) + "▱" * (10 - round(10 * done / max(1, total)))
        try:
            await status_msg.edit_text(hd("🎧", "Joining voice chat", f"{label} · {total} account(s)") +
                                       f"<code>{bar}</code>  {done}/{total}  ✔ {ok}  ✘ {done - ok}")
        except Exception:
            pass

    async def fn(app, calls):
        await vc_join(app, calls, chat)

    ok, fail, secs = await nx_run(clients, fn, conc, jitter, progress)
    NX_CALLS["t"] = 0.0
    details = f"chat={chat}; requested={want}; speed={speed}; success={ok}; failed={fail}"
    log_activity(uid, "voice_join", details)
    await notify_owner_activity(bot, user, "voice_join", details)
    try:
        await status_msg.delete()
    except Exception:
        pass
    await bot.send_message(uid, report(ok, fail, secs, "Joined VC") +
                           f"\n\n🎯 Requested <b>{want}</b> · {label}", reply_markup=kb(uid))


async def nx_run(clients, fn, conc, jitter, progress=None):
    """Run fn on the given accounts in parallel (like for_all) but with a progress callback."""
    LAST_ERR[0] = ""
    t0 = time.time()
    sem = asyncio.Semaphore(max(1, conc))
    st = {"done": 0, "ok": 0}
    total = len(clients)

    async def one(app, calls):
        ok = 0
        async with sem:
            if jitter:
                await asyncio.sleep(random.uniform(*jitter))
            try:
                try:
                    await fn(app, calls)
                except FloodWait as e:
                    await asyncio.sleep(min(e.value + 1, 60))
                    await fn(app, calls)
                ok = 1
            except UserAlreadyParticipant:
                ok = 1
            except asyncio.CancelledError:
                raise
            except Exception as e:
                LAST_ERR[0] = f"{e.__class__.__name__}: {e}"
                log.warning("client failed: %r", e)
        st["done"] += 1
        st["ok"] += ok
        if progress:
            try:
                await progress(st["done"], total, st["ok"])
            except Exception:
                pass
        return ok

    res = await asyncio.gather(*(one(app, calls) for _t, (app, calls, _o) in clients))
    ok = sum(res)
    return ok, len(res) - ok, max(1, int(time.time() - t0))


@dp.callback_query(F.data.startswith("jv:"))
async def jv_cb(c: CallbackQuery, state: FSMContext):
    try:
        uid = c.from_user.id
        data = await state.get_data()
        if (await state.get_state()) != S.jv_count.state or "jv_chat" not in data:
            return await c.answer("Session expired - tap 🎧 Voice Join again.", show_alert=True)
        p = c.data.split(":")
        if p[1] == "sp":
            if p[2] in NX_SPEEDS:
                await state.update_data(jv_speed=p[2])
                txt, markup = nx_choose_view(nx_avail(uid), p[2], data.get("jv_title", "?"), data.get("jv_live", ""))
                try:
                    await c.message.edit_text(txt, reply_markup=markup)
                except TelegramBadRequest:
                    pass
            return await c.answer(f"Speed: {NX_SPEEDS.get(p[2], ('?',))[0]}")
        want = None if p[1] == "all" else int(p[2])
        await c.answer("Starting…")
        status = c.message
        try:
            await status.edit_text("⏳ Joining voice chat...")
        except Exception:
            pass
        await nx_join_run(c.bot, c.from_user, status, state, want)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("jv_cb failed")
        try:
            await c.answer(f"⚠️ {type(e).__name__}: {e}"[:190], show_alert=True)
        except Exception:
            pass


@dp.message(S.jv_count)
async def jv_typed(m: Message, state: FSMContext):
    t = (m.text or "").strip().lower()
    avail = nx_avail(m.from_user.id)
    if t in ("all", "a"):
        n = None
    elif t.isdigit() and int(t) >= 1:
        n = min(int(t), max(1, avail))
    else:
        return await m.answer("❌ Send a number (e.g. 12), or tap one of the buttons. /cancel to abort.")
    status = await m.answer("⏳ Joining voice chat...")
    await nx_join_run(m.bot, m.from_user, status, state, n)


# ---------- startup that survives Telegram flood control (no crash loops) ----------
def _placeholder_me(token):
    """Minimal bot identity built from the token itself (the number before ':' IS the bot id)."""
    return User(id=int(token.split(":", 1)[0]), is_bot=True, first_name="Bot", username="")


async def _refresh_me_forever(bot):
    """Background: keep asking Telegram for the real identity (waits out flood control). Never crashes."""
    delay, n = 5, 0
    while True:
        n += 1
        try:
            me = await asyncio.wait_for(bot.get_me(), 30)
            bot._me = me
            log.info("Telegram identity confirmed: @%s (attempt %d)", me.username, n)
            return
        except TelegramRetryAfter as e:
            wait = int(e.retry_after) + 2
            log.warning("getMe flood control (attempt %d) - next try in %ss. The bot is already running.", n, wait)
            await asyncio.sleep(wait)
        except TelegramUnauthorizedError:
            log.error("BOT_TOKEN is invalid or revoked - fix the BOT_TOKEN variable in your host. Re-checking in 5 minutes.")
            await asyncio.sleep(300)
        except (TelegramNetworkError, asyncio.TimeoutError, OSError) as e:
            log.warning("getMe not reachable (%s, attempt %d) - retrying in %ss", type(e).__name__, n, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


async def _prepare_bot_identity(bot):
    """Try getMe once (max 25s). If Telegram limits/blocks it, DO NOT wait: polling only needs getUpdates,
    so the bot starts right now with an identity built from the token and confirms the real one in the background."""
    try:
        me = await asyncio.wait_for(bot.get_me(), 25)
        bot._me = me
        log.info("Telegram connection OK: @%s", me.username)
        return
    except TelegramUnauthorizedError:
        log.error("BOT_TOKEN is invalid or revoked - the bot cannot work until you set a valid token.")
    except TelegramRetryAfter as e:
        log.warning("getMe is flood-limited for %ss - starting WITHOUT waiting (polling does not need getMe).", e.retry_after)
    except (TelegramNetworkError, asyncio.TimeoutError, OSError) as e:
        log.warning("getMe not answered (%s) - starting WITHOUT waiting.", type(e).__name__)
    bot._me = _placeholder_me(BOT_TOKEN)
    asyncio.create_task(_refresh_me_forever(bot), name="telegram-identity")


async def _start_polling_safely(bot):
    """Polling that waits out flood control / network trouble instead of crashing."""
    delay = 3
    while True:
        try:
            await dp.start_polling(bot, polling_timeout=30,
                                   backoff_config=BackoffConfig(min_delay=8, max_delay=40, factor=1.5, jitter=0.2))
            return
        except TelegramRetryAfter as e:
            wait = int(e.retry_after) + 2
            log.warning("Telegram flood control while polling - waiting %ss", wait)
            await asyncio.sleep(wait)
        except (TelegramNetworkError, asyncio.TimeoutError, OSError) as e:
            log.warning("Polling interrupted (%s) - retrying in %ss", type(e).__name__, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


def _make_bot():
    """Normal bot. Optional routes when this host's IP is rate-limited by Telegram:
       TELEGRAM_API_BASE (or TG_API_BASE) = https://your-worker.workers.dev   (reverse proxy of api.telegram.org)
       BOT_PROXY = http://user:pass@host:port"""
    base = (os.environ.get("TELEGRAM_API_BASE") or os.environ.get("TG_API_BASE") or "").strip().rstrip("/")
    proxy = os.environ.get("BOT_PROXY", "").strip()
    props = DefaultBotProperties(parse_mode=ParseMode.HTML)
    if not base and not proxy:
        return Bot(BOT_TOKEN, default=props)
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer
    kw = {}
    if proxy:
        kw["proxy"] = proxy
    if base:
        kw["api"] = TelegramAPIServer.from_base(base)
    log.info("Bot API requests use a custom route (proxy=%s, api_base=%s)", bool(proxy), bool(base))
    return Bot(BOT_TOKEN, session=AiohttpSession(**kw), default=props)


async def main():
    global BOT_INSTANCE
    load_auto()
    bot = _make_bot()
    BOT_INSTANCE = bot
    bot.session.middleware(PremiumMW())   # premium emoji can be added live with /setemoji or /setpack
    bot.session.middleware(BoldMW())      # all outgoing text bold by default, toggle with /boldon /boldoff
    await _prepare_bot_identity(bot)      # never blocks startup: see _prepare_bot_identity
    _boot_sem = asyncio.Semaphore(START_CONCURRENCY)

    async def _boot_one(tg_id, session, owner):
        async with _boot_sem:
            try:
                await start_client(fernet.decrypt(session).decode(), tg_id, owner or OWNER_ID)
                log.info("client %s started", tg_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("client %s failed to start: %r", tg_id, exc)
                await _notify_error(bot, OWNER_ID, exc, f"startup client {tg_id}")

    await asyncio.gather(*(_boot_one(*r) for r in db.execute("SELECT id, session, owner FROM clients").fetchall()))
    try:
        await notify_owners(bot, "🟢 <b>Bot চালু হয়েছে</b>\nSelf-healing monitor সক্রিয়।")
    except Exception:
        log.warning("startup notification could not be sent to owner")
    # Guarded tasks automatically restart if their own coroutine crashes.
    asyncio.create_task(
        _run_guarded_background("auto-view-react-watcher", watcher, bot),
        name="guard-auto-view-react-watcher",
    )
    asyncio.create_task(
        _run_guarded_background("auto-call-poller", auto_poll_loop, bot),
        name="guard-auto-call-poller",
    )
    asyncio.create_task(
        _run_guarded_background("self-healing-supervisor", lambda: self_healing_supervisor(bot), bot),
        name="guard-self-healing-supervisor",
    )
    asyncio.create_task(
        _run_guarded_background("runtime-health-monitor", lambda: _runtime_health_monitor(bot), bot),
        name="guard-runtime-health-monitor",
    )
    asyncio.create_task(
        _run_guarded_background("nexus-monitor", nx_monitor, bot),
        name="guard-nexus-monitor",
    )
    log.info("Bot startup complete; runtime self-healing monitors are active.")
    await _start_polling_safely(bot)


if __name__ == "__main__":
    asyncio.run(main())
