"""core.py - shared foundation of the Zentrix Shop bot.

Contains:
  * .botenv loader and settings
  * SQLite database (shop.db) and its helpers
  * Telegram Bot API call with retries
  * single-screen helpers (edit one message instead of sending a new one)
  * FF TURNAMENT app media tables, auto-delete timers and the scheduled message cleanup (run_media_deletes)
"""
import json, os, re, sqlite3, threading, time, urllib.error, urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ───────────────────────── .botenv ─────────────────────────

def load_env(path):
    """Read KEY=VALUE lines (also 'export KEY=VALUE') from a .botenv file. Real environment variables win.
    Safe: a missing/unreadable file is ignored, a UTF-8 BOM and Windows line endings are handled,
    and values are never printed."""
    try:
        lines = open(path, encoding="utf-8-sig").read().splitlines()
    except OSError:
        return
    for ln in lines:
        ln = ln.strip()
        if ln.startswith("export "):
            ln = ln[7:].strip()
        if not ln or ln.startswith("#") or "=" not in ln:
            continue
        k, _, v = ln.partition("=")
        k, v = k.strip(), v.strip().strip("'\"")
        if k and v:  # an empty value never hides a real one
            os.environ.setdefault(k, v)


load_env(".botenv")
load_env(os.path.join(BASE_DIR, ".botenv"))


def need(name):
    v = os.environ.get(name, "").strip()
    if not v:
        raise SystemExit(f"Missing {name}. Add a line  {name}=...  to {os.path.join(BASE_DIR, '.botenv')}")
    return v


TOKEN = need("BOT_TOKEN")
try:
    ADMIN = int(need("ADMIN_ID"))
except ValueError:
    raise SystemExit("ADMIN_ID in .botenv must be a number (your Telegram user ID).")
ZAP_KEY = need("ZAP_KEY")
ZAP = "https://pay.zapupi.com/api/"
API = f"https://api.telegram.org/bot{TOKEN}/"

SUPPORT = "https://t.me/zentrix_officel"
GUILD_CAT = "Guild Glory"
FF_CAT = "FF TURNAMENT catagory"   # only this category gets the free media preview + auto-delete (see turnament_catagory.py)
FF_CAT_NAMES = (FF_CAT, "FF TURNAMENT app")   # the older name keeps working if that category already exists


def resolve_group():
    """Where the finished order summary goes besides the admin: GROUP_CHAT_ID (or ADMIN_CHAT_ID), or a public group link."""
    gid = (os.environ.get("GROUP_CHAT_ID") or os.environ.get("ADMIN_CHAT_ID") or "").strip()
    if gid.lstrip("-").isdigit():
        return int(gid)
    if gid.startswith("@"):
        return gid
    link = (os.environ.get("GROUP_LINK") or gid).strip()
    m = re.fullmatch(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,})/?", link)
    if m:
        return "@" + m.group(1)
    if link:
        print("GROUP_LINK is a private/invite link, so the bot cannot find the group from it. "
              "Please set GROUP_CHAT_ID (for example -1001234567890).")
    return None


GROUP = resolve_group()

# (bots, price in INR, note). Glory = bots x 1000.
# Put the 52 Bots price below. While it is 0 the 52 Bots package is not created.
GUILD_52_PRICE = 0
PACKAGES = [
    (4, 30, "10 hrs Glory"), (8, 70, ""), (12, 110, ""), (16, 150, ""),
    (20, 190, ""), (24, 225, "15 hrs Glory"), (28, 265, ""),
    (32, 300, "20 hrs Glory"), (36, 340, ""), (40, 380, ""),
    (44, 400, "40 hrs Glory"), (48, 440, ""), (52, GUILD_52_PRICE, ""),
]


# ───────────────────────── database ─────────────────────────

LOCK = threading.RLock()
db = sqlite3.connect(os.path.join(BASE_DIR, "shop.db"), check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, bal INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS cats(id INTEGER PRIMARY KEY, name TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS prods(id INTEGER PRIMARY KEY, cat INTEGER, name TEXT, price INTEGER, file TEXT, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS pays(id INTEGER PRIMARY KEY, uid INTEGER, prod INTEGER, amt INTEGER, utr TEXT UNIQUE, status TEXT DEFAULT 'pending', at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, uid INTEGER, prod INTEGER, amt INTEGER, method TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY, uid INTEGER, prod INTEGER, order_id INTEGER, due INTEGER, status TEXT DEFAULT 'pending', tries INTEGER DEFAULT 0, mid INTEGER, err TEXT);
""")


def addcol(table, col, decl):
    # add a column only if it is missing, so old databases keep working
    if col not in [c[1] for c in db.execute(f"PRAGMA table_info({table})")]:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


addcol("users", "joined", "TEXT")
addcol("prods", "note", "TEXT")
addcol("prods", "video", "TEXT")        # tutorial video of one package
addcol("cats", "video", "TEXT")         # tutorial video of one category
addcol("pays", "mid", "INTEGER")        # message id of the payment screen
addcol("orders", "guild_uid", "TEXT")
addcol("orders", "guild_name", "TEXT")
addcol("orders", "guild_level", "INTEGER")
addcol("orders", "step", "TEXT")        # uid -> name -> level -> done
addcol("orders", "draft", "TEXT")       # value typed by the user, waiting for Select
addcol("orders", "mid", "INTEGER")      # message id of the order's step screen
addcol("orders", "pay", "TEXT")         # ZapUPI order id of the payment
db.execute("UPDATE users SET joined=date('now') WHERE joined IS NULL")
# old data fix: a Bengali spelling of "Glory" in package notes -> "Glory" (written with escapes so this file stays English-only)
_OLD_GLORY = "\u0997\u09cd\u09b2\u09cb\u09b0\u09bf"
db.execute("UPDATE prods SET note=replace(note,?,'Glory') WHERE note LIKE ?", (_OLD_GLORY, "%" + _OLD_GLORY + "%"))
# old orders: still waiting for the Guild UID -> start at step 1, everything else -> already done
db.execute("UPDATE orders SET step='uid' WHERE step IS NULL AND guild_uid IS NULL AND prod IN (SELECT id FROM prods WHERE file IS NULL OR file='')")
db.execute("UPDATE orders SET step='done' WHERE step IS NULL")

# create the Guild Glory category and packages. Every default package is created only once,
# so a package you rename or delete in the admin panel never comes back after a restart.
db.execute("INSERT OR IGNORE INTO cats(name) VALUES(?)", (GUILD_CAT,))
gcat = db.execute("SELECT id FROM cats WHERE name=?", (GUILD_CAT,)).fetchone()[0]
for n, price, note in PACKAGES:
    pname = f"{n} Bots ({n * 1000:,} Glory)"
    seeded = db.execute("SELECT 1 FROM settings WHERE k=?", ("seeded:" + pname,)).fetchone()
    exists = db.execute("SELECT 1 FROM prods WHERE name=?", (pname,)).fetchone()
    if price > 0 and not exists and not seeded:
        db.execute("INSERT INTO prods(cat,name,price,note) VALUES(?,?,?,?)", (gcat, pname, price, note or None))
        exists = True
    if exists:
        db.execute("INSERT OR IGNORE INTO settings(k,v) VALUES(?,'1')", ("seeded:" + pname,))
db.commit()


def q(sql, *a):
    """Run any SQL and return all rows."""
    with LOCK:
        cur = db.execute(sql, a)
        rows = cur.fetchall()
        db.commit()
        return rows


def qn(sql, *a):
    """Run a write and return how many rows it changed."""
    with LOCK:
        n = db.execute(sql, a).rowcount
        db.commit()
        return n


def qi(sql, *a):
    """Run an INSERT and return the new row id."""
    with LOCK:
        cur = db.execute(sql, a)
        db.commit()
        return cur.lastrowid


# ───────────────────────── Telegram API ─────────────────────────

def api(method, **data):
    for attempt in range(3):
        req = urllib.request.Request(API + method, json.dumps(data).encode(), {"Content-Type": "application/json"})
        try:
            return json.load(urllib.request.urlopen(req, timeout=60))["result"]
        except urllib.error.HTTPError as e:
            reason = e.read().decode(errors="replace")
            rows = data.get("reply_markup", {}).get("inline_keyboard", [])
            if e.code == 400 and any("style" in b for r in rows for b in r) and "not modified" not in reason:
                print("retrying without button colors:", reason)
                for r in rows:
                    for b in r:
                        b.pop("style", None)
                continue
            raise RuntimeError(f"{method} {e.code}: {reason}")
        except OSError:
            # retry only calls that are safe to repeat
            if attempt == 2 or method not in ("getUpdates", "answerCallbackQuery"):
                raise
            time.sleep(2)
    raise RuntimeError(f"{method} failed")


# ───────────────────────── buttons ─────────────────────────

def btn(text, data, style="success"):
    key = "url" if data.startswith(("https://", "http://")) else "callback_data"
    return {"text": text, key: data, "style": style}


def markup(buttons):
    return {"inline_keyboard": [[btn(*b) for b in row] for row in buttons]}


LINE = "━━━━━━━━━━━━━━"


def back(parent="home"):
    """A '🔙 Back' button row. The parent screen is used if the bot was restarted and the history is gone."""
    return [("🔙 Back", "bk:" + parent, "primary")]


HOME = [("🏠 Home", "home", "primary")]  # for finished screens (no "previous screen" to return to)


# ───────────────── single-screen navigation (editMessageText) ─────────────────
# While a button press is handled, CTX remembers which message was pressed.
# The first reply to that chat edits this message instead of sending a new one.
# CTX is thread-local, so background threads (like the payment checker) never edit
# a message by accident: for them send() always posts a new message.
CTX = threading.local()


def edit_or_send(chat, mid, text, buttons=None):
    """Edit message `mid` in place. If that is not possible, send a new message. Returns the message id."""
    extra = {"reply_markup": markup(buttons)} if buttons else {}
    if mid:
        try:
            api("editMessageText", chat_id=chat, message_id=mid, text=text, **extra)
            return mid
        except RuntimeError as e:
            if "not modified" in str(e):
                return mid
            print("edit failed, sending a new message:", e)
    r = api("sendMessage", chat_id=chat, text=text, **extra)
    return r["message_id"]


def send(chat, text, buttons=None, new=False):
    """Reply to a pressed button by editing its message. new=True always sends a fresh message."""
    if not new and getattr(CTX, "chat", None) == chat and getattr(CTX, "mid", None):
        mid, CTX.mid = CTX.mid, None
        return edit_or_send(chat, mid, text, buttons)
    return edit_or_send(chat, None, text, buttons)


def show(chat, mid, text, buttons=None):
    """Edit a known message (e.g. the stored payment or step screen) and mark a matching button press as answered."""
    new_mid = edit_or_send(chat, mid, text, buttons)
    if getattr(CTX, "chat", None) == chat and getattr(CTX, "mid", None) in (mid, new_mid):
        CTX.mid = None
    return new_mid


def drop(m):
    """Delete a message the user typed so the screen stays clean (ignored if not allowed)."""
    try:
        api("deleteMessage", chat_id=m["chat"]["id"], message_id=m["message_id"])
    except Exception:
        pass


# ───────────────────────── order summaries (admin + group) ─────────────────────────

def notify(text, oid):
    """One complete summary to the admin (private chat) and to GROUP_CHAT_ID. Never sends twice to the same chat."""
    failed = []
    targets = [("Admin", ADMIN)]
    if GROUP and str(GROUP) != str(ADMIN):
        targets.append(("Group", GROUP))
    for label, chat in targets:
        try:
            send(chat, text, new=True)
        except Exception as e:
            print(f"Could not send the summary to the {label}:", e)
            failed.append((label, str(e)[:200]))
    if any(l == "Group" for l, _ in failed):
        try:
            send(ADMIN, f"⚠️ The summary of Order #{oid} could not be sent to the group.\n"
                        f"Check GROUP_CHAT_ID and make sure the bot has been added to the group.\n\n{dict(failed)['Group']}", new=True)
        except Exception as e:
            print("admin warning error:", e)


# ───────────── FF TURNAMENT app: free photos/videos + auto-delete (data & cleanup helpers) ─────────────
# Used by turnament_catagory.py. Only products of the category FF_CAT get a timer; all other categories are untouched.

MAX_AUTO_DELETE = 48 * 3600   # Telegram only lets a bot delete messages younger than 48 hours
MAX_DELETE_TRIES = 5
DEFAULT_KEY = "auto_delete_default"

with LOCK:
    db.executescript("""
CREATE TABLE IF NOT EXISTS prod_photos(id INTEGER PRIMARY KEY, prod_id INTEGER, file_id TEXT, uniq TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(prod_id, uniq));
CREATE TABLE IF NOT EXISTS prod_videos(id INTEGER PRIMARY KEY, prod_id INTEGER, kind TEXT DEFAULT 'video', file_id TEXT, uniq TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(prod_id, uniq));
CREATE TABLE IF NOT EXISTS permanent_users(uid INTEGER PRIMARY KEY, at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS media_deletes(id INTEGER PRIMARY KEY, uid INTEGER, message_id INTEGER, prod INTEGER, due INTEGER, status TEXT DEFAULT 'pending', tries INTEGER DEFAULT 0, err TEXT, UNIQUE(uid, message_id));
""")
    addcol("prods", "file2", "TEXT")            # optional second file of a package (delivered after file 1)
    addcol("prods", "auto_delete", "INTEGER")   # seconds; NULL = use the default, 0 = off for this package
    db.commit()


def _norm(name):
    return " ".join((name or "").lower().split())


def is_ff_category(cid):
    r = q("SELECT name FROM cats WHERE id=?", cid) if cid is not None else []
    return bool(r) and _norm(r[0][0]) in {_norm(n) for n in FF_CAT_NAMES}


def is_ff_product(pid):
    try:
        r = q("SELECT c.name FROM prods p JOIN cats c ON c.id=p.cat WHERE p.id=?", int(pid))
    except (TypeError, ValueError):
        return False
    return bool(r) and _norm(r[0][0]) in {_norm(n) for n in FF_CAT_NAMES}


_DUR = re.compile(r"\s*(\d{1,6})\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?\s*", re.I)


def parse_duration(text):
    """'30s', '20m', '40 M', '1h' -> seconds; a plain number means minutes. None if invalid or longer than 48 hours."""
    m = _DUR.fullmatch(text or "")
    if not m:
        return None
    secs = int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[(m.group(2) or "m")[0].lower()]
    return secs if secs <= MAX_AUTO_DELETE else None


def format_duration(seconds):
    """3600 -> '1h', 1200 -> '20m', 45 -> '45s', 0/None -> 'off'."""
    s = int(seconds or 0)
    if s <= 0:
        return "off"
    if s % 3600 == 0:
        return f"{s // 3600}h"
    return f"{s // 60}m" if s % 60 == 0 else f"{s}s"


def get_default_auto_delete():
    r = q("SELECT v FROM settings WHERE k=?", DEFAULT_KEY)
    return int(r[0][0]) if r and str(r[0][0]).isdigit() else 0


def set_default_auto_delete(seconds):
    if seconds:
        qn("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)", DEFAULT_KEY, str(int(seconds)))
    else:
        qn("DELETE FROM settings WHERE k=?", DEFAULT_KEY)


def own_auto_delete(pid):
    """The package's own timer in seconds: None = not set (default applies), 0 = off."""
    r = q("SELECT auto_delete FROM prods WHERE id=?", pid) if pid else []
    return r[0][0] if r else None


def set_auto_delete(pid, seconds):
    """seconds: None = clear (use the default), 0 = off, >0 = timer."""
    return qn("UPDATE prods SET auto_delete=? WHERE id=?", seconds, pid) > 0


def effective_timer(pid):
    own = own_auto_delete(pid)
    return own if own is not None else get_default_auto_delete()


def is_permanent_user(uid):
    return bool(q("SELECT 1 FROM permanent_users WHERE uid=?", uid))


def set_permanent_user(uid, permanent=True):
    if permanent:
        qn("INSERT OR IGNORE INTO permanent_users(uid) VALUES(?)", uid)
        qn("UPDATE media_deletes SET status='skipped' WHERE uid=? AND status='pending'", uid)
    else:
        qn("DELETE FROM permanent_users WHERE uid=?", uid)


def timer_for(uid, pid):
    """Seconds after which this user's media of an FF TURNAMENT app package is deleted (0 = never)."""
    if is_permanent_user(uid) or not is_ff_product(pid):
        return 0
    return effective_timer(pid)


def schedule_delete(uid, message_id, pid=None, seconds=None):
    """Queue deleteMessage for a message already sent to `uid`. Returns the seconds queued (0 = nothing queued)."""
    if not message_id:
        return 0
    if is_permanent_user(uid):  # permanent users keep their media: queue nothing, cancel old jobs
        qn("UPDATE media_deletes SET status='skipped' WHERE uid=? AND status='pending'", uid)
        return 0
    secs = int(seconds or 0) if seconds is not None else timer_for(uid, pid)
    if secs <= 0:
        return 0
    qn("INSERT OR IGNORE INTO media_deletes(uid,message_id,prod,due) VALUES(?,?,?,?)",
       uid, int(message_id), pid, int(time.time()) + secs)
    return secs


def track_media(uid, message_id, target):
    """For a tutorial video that was just sent: target is 'g' (common), 'c<ID>' (category) or 'p<ID>' (package).
    Only FF TURNAMENT app videos are queued; everything else is ignored."""
    t = str(target or "g")
    if t[:1] == "p" and t[1:].isdigit():
        return schedule_delete(uid, message_id, int(t[1:])) if is_ff_product(int(t[1:])) else 0
    if t[:1] == "c" and t[1:].isdigit() and is_ff_category(int(t[1:])):
        return schedule_delete(uid, message_id, None, get_default_auto_delete())
    return 0


_DEL_LOCK = threading.Lock()


def run_media_deletes():
    """Delete every queued message whose due time has passed (called every few seconds by the cleanup worker)."""
    if not _DEL_LOCK.acquire(blocking=False):
        return
    try:
        now = int(time.time())
        for did, uid, mid, tries in q("SELECT id,uid,message_id,tries FROM media_deletes "
                                      "WHERE status='pending' AND due<=? ORDER BY due LIMIT 50", now):
            if is_permanent_user(uid):
                qn("UPDATE media_deletes SET status='skipped' WHERE id=?", did)
                continue
            try:
                api("deleteMessage", chat_id=uid, message_id=mid)
                qn("UPDATE media_deletes SET status='done' WHERE id=?", did)
            except Exception as e:
                err, tries = str(e)[:200], tries + 1
                final = tries >= MAX_DELETE_TRIES or any(
                    w in err.lower() for w in ("not found", "can't be deleted", "forbidden", "chat not found"))
                if final:
                    qn("UPDATE media_deletes SET status='failed', tries=?, err=? WHERE id=?", tries, err, did)
                else:
                    qn("UPDATE media_deletes SET tries=?, due=?, err=? WHERE id=?", tries, now + 30, err, did)
    finally:
        _DEL_LOCK.release()


def purge_media_deletes():
    """Forget finished delete jobs older than a week."""
    qn("DELETE FROM media_deletes WHERE status!='pending' AND due<?", int(time.time()) - 7 * 86400)
