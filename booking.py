"""booking.py - the `booking` category: paid feature/change requests with a private video delivery.

Flow
  1. User opens Shop -> booking and pays the booking fee (default Rs 2) through ZapUPI.
  2. Right after the payment is verified the user sets a 6-digit passcode of his own choice.
  3. The user sends text, voice, and up to 4 files or 1 ZIP (locked after "Confirm Files"), then submits.
  4. The admin receives the user details, the 6-digit code, every text, voice and file. The group -1005625314924 gets the same copy.
  5. The admin quotes the FULL price with that code  (button "Set Quote", or  /quote <code> <amount>).
     The bot calculates 50% and sends the user a half-payment button. Work starts after the half payment.
  6. The admin sends the finished video with  /send <code>  (or the "Send Video" button, or a video whose caption is
     "/send <code>"). It is copied ONLY to the user of that booking (protected: no forwarding / saving).
  7. After the video the user gets the remaining-payment message + button (and automatic reminders).

  8. The final payment completes the full payment. Half and final payments post the code to the admin and group.
  9. The admin then sends the source:  <code>/file  or  <code>/file/<count>  (text or caption), or the button.

Admin commands (private chat): /bookings   /quote <code> <amount>   /send <code>   /file <code> [count]
Everything is stored in shop.db (tables bookings, booking_items, booking_pays), so a restart loses nothing.

Wiring: bot.py calls booking.seed() and booking.start_worker(). start_worker() attaches itself to ui_admin.py and
payment.py with _install_hooks() (same technique as tournament_catalog.py), so no other file needs edits.
"""
import re, threading, time

import payment
from core import ADMIN, CTX, HOME, LINE, SUPPORT, api, back, db, drop, LOCK, q, qi, qn, send, show

BOOKING_CAT = "booking"          # category name shown in the shop
BOOKING_PRODUCT = "Booking Request"
BOOKING_FEE = 2                  # Rs, default fee (the admin can change the price like any package)
ETA_FIRST = 4 * 3600             # admin is reminded to deliver 4 hours after the half payment
ETA_LATE = 5 * 3600              # ... and warned again after 5 hours
REMIND_EVERY = 6 * 3600          # remaining-payment reminder gap
MAX_REMINDERS = 4
MAX_ITEMS = 40                   # text + voice messages in one booking
MAX_FILES = 4                    # up to 4 files, OR exactly 1 ZIP
GROUP_ID = -1005625314924        # every submitted booking is also posted here
FILE_KINDS = ("document", "zip", "photo", "video")
FILE_LOCK = threading.Lock()     # files sent together must not slip past the limit
SRC_LOCK = threading.Lock()      # source files of one album must be handled one by one
SRC_RE = re.compile(r"([0-9]{6})\s*/\s*file(?:\s*/\s*([0-9]{1,2}))?", re.I)
SRC_LIKE = re.compile(r"[0-9]+\s*/\s*file", re.I)
SRC_KINDS = ("document", "video", "photo", "audio", "animation")
ALBUMS = {}                      # media_group_id -> booking id of an album sent as source
PAUSED = set()                   # users who left the booking screen; their messages go to other features
FEE_KEY = "booking_prod"         # settings key: id of the booking fee package

S_PASS, S_COLLECT, S_SUBMITTED, S_QUOTED = "passcode", "collect", "submitted", "quoted"
S_WORK, S_DELIVERED, S_DONE, S_CANCEL = "work", "delivered", "done", "cancelled"
LABEL = {S_PASS: "🔐 Waiting for passcode", S_COLLECT: "✍️ Collecting requirements", S_SUBMITTED: "📨 Waiting for quote",
         S_QUOTED: "💰 Quote sent — waiting for half payment", S_WORK: "🛠 Work in progress",
         S_DELIVERED: "🎬 Delivered — remaining payment due", S_DONE: "✅ Full payment completed", S_CANCEL: "🚫 Cancelled"}
OPEN = (S_PASS, S_COLLECT, S_SUBMITTED, S_QUOTED, S_WORK, S_DELIVERED)


# ───────────────────────── database ─────────────────────────

def init_schema():
    with LOCK:
        db.executescript("""
CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY, uid INTEGER, fee_ref TEXT UNIQUE, code TEXT, status TEXT,
  total INTEGER, half INTEGER, rest INTEGER, mid INTEGER, name TEXT, uname TEXT, created INTEGER, work_at INTEGER,
  delivered_at INTEGER, eta_flag INTEGER DEFAULT 0, remind_at INTEGER, reminders INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS booking_items(id INTEGER PRIMARY KEY, booking_id INTEGER, kind TEXT, text TEXT, file_id TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS booking_pays(id INTEGER PRIMARY KEY, booking_id INTEGER, kind TEXT, amt INTEGER);
""")
        if "files_locked" not in [c[1] for c in db.execute("PRAGMA table_info(bookings)").fetchall()]:
            db.execute("ALTER TABLE bookings ADD COLUMN files_locked INTEGER DEFAULT 0")
        cols = [c[1] for c in db.execute("PRAGMA table_info(bookings)").fetchall()]
        for col in ("final_paid_at", "source_sent_at"):
            if col not in cols:
                db.execute(f"ALTER TABLE bookings ADD COLUMN {col} INTEGER")
        db.execute("CREATE TABLE IF NOT EXISTS booking_files(id INTEGER PRIMARY KEY, booking_id INTEGER, "
                   "name TEXT, file_id TEXT, at INTEGER)")
        db.commit()


init_schema()

KEYS = ("id", "uid", "code", "status", "total", "half", "rest", "mid", "name", "uname", "work_at", "delivered_at", "files_locked", "source_sent_at")


def get(bid):
    r = q(f"SELECT {','.join(KEYS)} FROM bookings WHERE id=?", bid)
    return dict(zip(KEYS, r[0])) if r else None


def active_for(uid):
    """Newest booking of this user that still needs his passcode or requirements."""
    r = q("SELECT id FROM bookings WHERE uid=? AND status IN (?,?) ORDER BY id DESC LIMIT 1", uid, S_PASS, S_COLLECT)
    return r[0][0] if r else None


def by_code(code, statuses):
    marks = ",".join("?" * len(statuses))
    r = q(f"SELECT id FROM bookings WHERE code=? AND status IN ({marks}) ORDER BY id DESC LIMIT 1", code, *statuses)
    return r[0][0] if r else None


def seed():
    """Create/repair the `booking` category and its fee package on every start (price/name edits in the Admin Panel stick)."""
    qn("INSERT OR IGNORE INTO cats(name) VALUES(?)", BOOKING_CAT)
    cid = q("SELECT id FROM cats WHERE name=?", BOOKING_CAT)[0][0]
    r = q("SELECT v FROM settings WHERE k=?", FEE_KEY)
    pid = int(r[0][0]) if r and str(r[0][0]).isdigit() else None
    if pid and q("SELECT 1 FROM prods WHERE id=?", pid):
        qn("UPDATE prods SET cat=? WHERE id=?", cid, pid)
    else:
        pid = qi("INSERT INTO prods(cat,name,price,note,active) VALUES(?,?,?,?,1)", cid, BOOKING_PRODUCT, BOOKING_FEE, "Booking fee")
        qn("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)", FEE_KEY, str(pid))


def fee_pid():
    r = q("SELECT v FROM settings WHERE k=?", FEE_KEY)
    if not (r and str(r[0][0]).isdigit()):
        return None
    pid = int(r[0][0])
    return pid if q("SELECT 1 FROM prods WHERE id=? AND active=1", pid) else None


def fee_amount():
    pid = fee_pid()
    r = q("SELECT price FROM prods WHERE id=?", pid) if pid else []
    return int(r[0][0]) if r else BOOKING_FEE


def is_booking_cat(cid):
    pid = fee_pid()
    return bool(pid and q("SELECT 1 FROM prods WHERE id=? AND cat=?", pid, cid))


# ───────────────────────── payments (ZapUPI through payment.py) ─────────────────────────

def _create_payment(uid, pid, amt, title, intro, back_data):
    """Create a ZapUPI order, store it in `pays` (payment.py's watcher verifies it automatically) and show the screen."""
    ref = f"S{uid}T{time.time_ns() // 1000000}"
    try:
        r = payment.zap("create-order", order_id=ref, amount=str(amt))
    except Exception as e:
        print("booking: ZapUPI create-order error:", e)
        r = {}
    if r.get("status") != "success" or not r.get("payment_url"):
        send(uid, "⚠️ The payment link could not be created right now.\nPlease try again in a little while.", [back(back_data)])
        return
    q("INSERT INTO pays(uid,prod,amt,utr) VALUES(?,?,?,?)", uid, pid, amt, ref)
    mid = send(uid, f"💳 PAYMENT — ₹{amt}\n{LINE}\n{title}\n\n{intro}\n\n"
                    "1️⃣ Tap 'Pay Now' and complete the UPI payment\n"
                    "2️⃣ Come back here — ZapUPI verifies it automatically, no screenshot or UTR needed\n\n"
                    "🔒 Secure UPI payment • This screen updates by itself. You can also tap 'Check Payment'.",
               [[("📲 Pay Now", r["payment_url"])], [("🔄 Check Payment", f"check:{ref}", "primary")], back(back_data)])
    qn("UPDATE pays SET mid=? WHERE utr=?", mid, ref)


def start_fee_payment(uid):
    if active_for(uid):
        resume(uid, "You already have an unfinished booking. Please finish it first.")
        return
    pid = fee_pid()
    if pid:
        _create_payment(uid, pid, fee_amount(), "📅 Booking fee",
                        "After the payment you set your own 6-digit passcode and send your requirements.", "bkg:hub")


def start_stage_payment(uid, bid, kind):
    b = get(bid)
    if not b or b["uid"] != uid:
        return
    if kind == "half" and b["status"] == S_QUOTED:
        amt, title = b["half"], f"📅 Booking #{bid} — 50% half payment"
        intro = "Your work starts as soon as this half payment is verified."
    elif kind == "final" and b["status"] == S_DELIVERED:
        amt, title = b["rest"], f"📅 Booking #{bid} — remaining payment"
        intro = "This completes your booking."
    else:
        hub(uid)
        return
    bp = qi("INSERT INTO booking_pays(booking_id,kind,amt) VALUES(?,?,?)", bid, kind, amt)
    _create_payment(uid, -bp, amt, title, intro, "bkg:hub")  # a negative product id marks a booking stage payment


def on_fee_paid(uid, amt, ref, mid):
    """Booking fee verified -> create the booking and ask for the passcode on the same screen."""
    if q("SELECT 1 FROM bookings WHERE fee_ref=?", ref):
        return
    bid = qi("INSERT INTO bookings(uid,fee_ref,status,mid,created) VALUES(?,?,?,?,?)", uid, ref, S_PASS, mid, int(time.time()))
    PAUSED.discard(uid)
    show(uid, mid, f"✅ ₹{amt} PAID — Booking #{bid} started\n{LINE}\n"
                   "🔐 Send a 6-digit passcode of your own choice (digits only).\n\n"
                   "• Remember it: it identifies your booking.\n"
                   "• Your video will be delivered only to you.\n"
                   "• Your message with the passcode is deleted from this chat for safety.",
         [[("❌ Cancel Booking", f"bkg:cancel:{bid}", "danger")]])


def notify_staff(text, kb=None):
    """Post to the admin chat and the group. A failure in one never stops the other or the payment flow."""
    for chat, markup in ((ADMIN, kb), (GROUP_ID, None)):
        try:
            send(chat, text, markup, new=True)
        except Exception as e:
            print(f"booking: could not notify {chat}:", e)


def on_stage_paid(uid, bpid, amt, ref, mid):
    r = q("SELECT booking_id,kind FROM booking_pays WHERE id=?", bpid)
    b = get(r[0][0]) if r else None
    if not b:
        send(ADMIN, f"⚠️ A booking payment of ₹{amt} from user {uid} was received but the booking was not found.", new=True)
        return
    bid, kind = b["id"], r[0][1]
    if kind == "half" and b["status"] == S_QUOTED:
        qn("UPDATE bookings SET status=?, work_at=?, eta_flag=0 WHERE id=?", S_WORK, int(time.time()), bid)
        if amt != b["half"]:
            send(ADMIN, f"⚠️ Booking #{bid}: user paid ₹{amt} but the current half is ₹{b['half']}. Please check.", new=True)
        notify_staff(f"🛠 BOOKING #{bid} — HALF PAID\n{LINE}\n🔐 Code: {b['code']}\n💳 Received: ₹{amt} of ₹{b['total']}\n"
                     "Work started. Video due within 4–5 hours.", [[("🎬 Send Video", f"bkg:a:v:{bid}")]])
        show(uid, mid, f"✅ HALF PAYMENT RECEIVED — Booking #{bid}\n{LINE}\n"
                       f"💳 Paid: ₹{amt}\n🛠 Your work has started.\n"
                       "🎬 You will receive a private video here within about 4–5 hours.\n\n"
                       f"💰 After the video, the final ₹{b['rest']} completes your full payment.", [HOME])
    elif kind == "final" and b["status"] == S_DELIVERED:
        qn("UPDATE bookings SET status=?, remind_at=NULL, final_paid_at=? WHERE id=?", S_DONE, int(time.time()), bid)
        if amt != b["rest"]:
            send(ADMIN, f"⚠️ Booking #{bid}: user paid ₹{amt} but the remaining amount is ₹{b['rest']}. Please check.", new=True)
        notify_staff(f"✅ BOOKING #{bid} — FULL PAYMENT COMPLETE\n{LINE}\n🔐 Code: {b['code']}\n"
                     f"💳 Final: ₹{amt} • Total: ₹{b['total']}\n📦 Source file can now be sent: {b['code']}/file",
                     [[("📦 Send Source File", f"bkg:a:s:{bid}")]])
        show(uid, mid, f"🎉 FULL PAYMENT COMPLETE — Booking #{bid}\n{LINE}\n💳 Final payment ₹{amt} received.\n"
                       "📦 Your updated source file will be sent to you here. Thank you! 🙏",
             [[("📅 Booking", "bkg:hub")], HOME])
    else:
        # a duplicate or late payment: the money is recorded by payment.py, so tell both sides
        show(uid, mid, f"✅ Payment of ₹{amt} received for Booking #{bid}. Support will confirm the details.", [HOME])
        send(ADMIN, f"⚠️ Booking #{bid}: an extra {kind} payment of ₹{amt} arrived while the booking is '{b['status']}'. "
                    f"User {uid}. Please handle it manually.", new=True)


def paid_handler(orig):
    def handler(uid, pid, amt, ref, mid):
        fp = fee_pid()
        if fp and pid == fp:
            return on_fee_paid(uid, amt, ref, mid)
        if pid is not None and pid < 0:
            return on_stage_paid(uid, -pid, amt, ref, mid)
        if orig:
            return orig(uid, pid, amt, ref, mid)
    return handler


# ───────────────────────── user screens ─────────────────────────

def hub(uid, note=""):
    fee = fee_amount()
    lines = [f"📅 BOOKING\n{LINE}", "Get a new feature or a change made in your app/code.", "",
             f"1️⃣ Pay the ₹{fee} booking fee (UPI)", "2️⃣ Set your own 6-digit passcode",
             f"3️⃣ Send requirements (text, voice, up to {MAX_FILES} files or 1 ZIP) and Submit",
             "4️⃣ Admin sends the price — pay 50% and the work starts",
             "5️⃣ Get your private video in about 4–5 hours, then pay the final amount and get the source file"]
    kb = []
    pid = fee_pid()
    if pid:
        kb.append([(f"📲 New Booking — Pay ₹{fee}", f"upi:{pid}")])
    rows = q("SELECT id,code,status,total,half,rest FROM bookings WHERE uid=? AND status!=? ORDER BY id DESC LIMIT 5", uid, S_CANCEL)
    if rows:
        lines += ["", "📋 YOUR BOOKINGS"]
    for bid, code, st, total, half, rest in rows:
        lines.append(f"#{bid} • {LABEL.get(st, st)}" + (f" • ₹{total}" if total else ""))
        if st in (S_PASS, S_COLLECT):
            kb.append([(f"▶️ Continue Booking #{bid}", "bkg:cont")])
        elif st == S_QUOTED:
            kb.append([(f"💳 Pay ₹{half} (50%) — Start Work #{bid}", f"bkg:pay:{bid}:half")])
        elif st == S_DELIVERED:
            kb.append([(f"💳 Pay Remaining ₹{rest} — #{bid}", f"bkg:pay:{bid}:final")])
    if note:
        lines = [note, ""] + lines
    send(uid, "\n".join(lines), kb + [[("💬 Support", SUPPORT)], back("shop")])


def counts(bid):
    c = dict(q("SELECT kind,COUNT(*) FROM booking_items WHERE booking_id=? GROUP BY kind", bid))
    return c.get("text", 0), c.get("voice", 0) + c.get("audio", 0)


def files_of(bid):
    marks = ",".join("?" * len(FILE_KINDS))
    return q(f"SELECT kind,text,file_id FROM booking_items WHERE booking_id=? AND kind IN ({marks}) ORDER BY id", bid, *FILE_KINDS)


def _file_of(m):
    if m.get("document"):
        d = m["document"]
        is_zip = (d.get("file_name") or "").lower().endswith(".zip") or d.get("mime_type") == "application/zip"
        return ("zip" if is_zip else "document"), d["file_id"], d.get("file_name") or "file"
    if m.get("photo"):
        return "photo", m["photo"][-1]["file_id"], "photo"
    if m.get("video"):
        return "video", m["video"]["file_id"], m["video"].get("file_name") or "video"
    return None


def add_file(uid, bid, kind, fid, label):
    with FILE_LOCK:
        have = [k for k, _t, _f in files_of(bid)]
        if get(bid)["files_locked"]:
            note = "🔒 Your files are already confirmed. No more files can be uploaded in this booking."
        elif "zip" in have or (kind == "zip" and have):
            note = f"⚠️ Send either 1 ZIP or up to {MAX_FILES} files, not both. Tap 'Clear Files' to change."
        elif len(have) >= MAX_FILES:
            note = f"⚠️ Maximum {MAX_FILES} files. This file was not added."
        else:
            qn("INSERT INTO booking_items(booking_id,kind,text,file_id,at) VALUES(?,?,?,?,?)", bid, kind, label, fid, int(time.time()))
            note = f"📎 Added: {label}\nTap 'Confirm Files' when you have selected all files."
        collect_screen(uid, bid, note)


def _put(uid, bid, text, kb, move=True):
    """Show a booking screen. move=True deletes the old screen and sends a fresh one at the bottom of the chat."""
    PAUSED.discard(uid)
    b = get(bid)
    old = b["mid"] if b else None
    if move and old:
        try:
            api("deleteMessage", chat_id=uid, message_id=old)
        except Exception:
            pass
        mid = send(uid, text, kb, new=True)
    else:
        mid = show(uid, old, text, kb)
    qn("UPDATE bookings SET mid=? WHERE id=?", mid, bid)


def collect_screen(uid, bid, note="", move=True):
    t, v = counts(bid)
    n, locked = len(files_of(bid)), get(bid)["files_locked"]
    text = (f"✍️ YOUR REQUIREMENTS — Booking #{bid}\n{LINE}\n🔐 Passcode saved\n📝 Text points: {t} • 🎤 Voice: {v}\n"
            f"📎 Files: {n}{' (🔒 confirmed)' if locked else ''}\n\n"
            f"Send your points as text or voice. You may attach up to {MAX_FILES} files OR 1 ZIP.\n"
            "When everything is sent, tap 'Submit Booking'.")
    if note:
        text = note + "\n\n" + text
    kb = [[("✅ Submit Booking", f"bkg:submit:{bid}")]]
    if n and not locked:
        kb.append([("🔒 Confirm Files", f"bkg:lock:{bid}", "primary"), ("🗑 Clear Files", f"bkg:clear:{bid}", "danger")])
    kb.append([("↩️ Undo Last", f"bkg:undo:{bid}", "primary"), ("❌ Cancel", f"bkg:cancel:{bid}", "danger")])
    _put(uid, bid, text, kb, move)


def passcode_screen(uid, bid, note="", move=False):
    text = (f"🔐 SET YOUR PASSCODE — Booking #{bid}\n{LINE}\nSend a 6-digit passcode of your own choice (digits only, for example 482915).")
    if note:
        text = note + "\n\n" + text
    _put(uid, bid, text, [[("❌ Cancel Booking", f"bkg:cancel:{bid}", "danger")]], move)


def resume(uid, note=""):
    bid = active_for(uid)
    if not bid:
        hub(uid, note)
        return
    b = get(bid)
    (passcode_screen if b["status"] == S_PASS else collect_screen)(uid, bid, note, move=False)


def user_message(uid, m):
    """Text/voice of a user who is setting a passcode or collecting requirements. True if the message was used."""
    bid = active_for(uid)
    if not bid or uid in PAUSED:
        return False
    text = (m.get("text") or "").strip()
    if text.startswith("/"):
        return False
    b = get(bid)
    if b["status"] == S_PASS:
        drop(m)
        if not (text.isascii() and text.isdecimal() and len(text) == 6):
            passcode_screen(uid, bid, "❌ The passcode must be exactly 6 digits (numbers only). Please try again.")
            return True
        if q("SELECT 1 FROM bookings WHERE code=? AND id!=? AND status!=?", text, bid, S_CANCEL):
            passcode_screen(uid, bid, "⚠️ This passcode is already used by another booking. Please choose a different 6-digit passcode.")
            return True
        frm = m.get("from") or {}
        qn("UPDATE bookings SET code=?, status=?, name=?, uname=? WHERE id=?", text, S_COLLECT,
           frm.get("first_name", "-"), ("@" + frm["username"]) if frm.get("username") else "-", bid)
        collect_screen(uid, bid, "✅ Passcode saved.")
        return True
    # collecting requirements
    f = _file_of(m)
    if f:
        add_file(uid, bid, *f)
        return True
    kind = file_id = None
    if m.get("voice"):
        kind, file_id = "voice", m["voice"]["file_id"]
    elif m.get("audio"):
        kind, file_id = "audio", m["audio"]["file_id"]
    elif text:
        kind = "text"
    if not kind:
        collect_screen(uid, bid, "❌ Please send text, a voice message or a file.")
        return True
    if q("SELECT COUNT(*) FROM booking_items WHERE booking_id=?", bid)[0][0] >= MAX_ITEMS:
        collect_screen(uid, bid, f"⚠️ You reached the limit of {MAX_ITEMS} messages. Tap 'Submit Booking'.")
        return True
    qn("INSERT INTO booking_items(booking_id,kind,text,file_id,at) VALUES(?,?,?,?,?)", bid, kind,
       text or (m.get("caption") or "").strip() or None, file_id, int(time.time()))
    collect_screen(uid, bid, "✅ Added.")
    return True


# ───────────────────────── admin: booking details ─────────────────────────

def _chunks(s, n=3800):
    out, cur = [], ""
    for line in s.split("\n"):
        if len(cur) + len(line) + 1 > n and cur:
            out.append(cur)
            cur = ""
        cur += line + "\n"
    return out + [cur.rstrip()] if cur.strip() else out


def send_items(chat, bid, title):
    """Send the user details, 6-digit code, all text points and all voice messages of a booking to the admin only."""
    b = get(bid)
    items = q("SELECT kind,text,file_id FROM booking_items WHERE booking_id=? ORDER BY id", bid)
    texts = [t for k, t, _f in items if k == "text"]
    voices = [i for i in items if i[0] in ("voice", "audio")]
    files = [i for i in items if i[0] in FILE_KINDS]
    head = (f"{title}\n{LINE}\n👤 User: {b['name'] or '-'} ({b['uname'] or '-'}) • ID {b['uid']}\n🔐 Code: {b['code']}\n"
            f"📝 Text points: {len(texts)} • 🎤 Voice: {len(voices)} • 📎 Files: {len(files)}\n\n📝 POINTS\n")
    body = "\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1)) or "(no text points)"
    for part in _chunks(head + body):
        send(chat, part, new=True)
    n = 0
    for kind, caption, fid in voices:
        n += 1
        cap = f"🎤 Voice {n} • Booking #{bid} • Code {b['code']}" + (f"\n{caption}" if caption else "")
        try:
            api("sendVoice" if kind == "voice" else "sendAudio", chat_id=chat, **{kind: fid}, caption=cap[:1024])
        except Exception as e:
            print("booking: could not send a voice message to the admin:", e)
            send(chat, f"⚠️ Voice {n} of booking #{bid} could not be sent: {str(e)[:150]}", new=True)


    for i, (kind, label, fid) in enumerate(files, 1):
        method = "document" if kind == "zip" else kind
        try:
            api("send" + method.capitalize(), chat_id=chat, **{method: fid},
                caption=f"📎 File {i} • Booking #{bid} • Code {b['code']}\n{label}"[:1024])
        except Exception as e:
            print("booking: could not send a file:", e)
            send(chat, f"⚠️ File {i} of booking #{bid} could not be sent: {str(e)[:150]}", new=True)


def admin_buttons(bid):
    b = get(bid)
    kb = []
    if b["status"] in (S_SUBMITTED, S_QUOTED):
        kb.append([("💰 Change Quote" if b["status"] == S_QUOTED else "💰 Set Quote", f"bkg:a:q:{bid}")])
    if b["status"] in (S_SUBMITTED, S_QUOTED, S_WORK, S_DELIVERED, S_DONE):
        kb.append([("📥 Show Requirements", f"bkg:a:items:{bid}")])
    if b["status"] in (S_WORK, S_DELIVERED):
        kb.append([("🎬 Send Video", f"bkg:a:v:{bid}")])
    if b["status"] == S_DONE:
        kb.append([("📦 Send Source File", f"bkg:a:s:{bid}")])
    return kb


def admin_card(uid, bid):
    b = get(bid)
    if not b:
        send(uid, "Booking not found.", [[("📅 Bookings", "bkg:a:list", "primary")]])
        return
    money = f"\n💰 Total ₹{b['total']} • half ₹{b['half']} • remaining ₹{b['rest']}" if b["total"] else ""
    if b["status"] == S_DONE:
        n = q("SELECT COUNT(*) FROM booking_files WHERE booking_id=?", bid)[0][0]
        money += f"\n📦 Source files sent: {n}"
    send(uid, f"📅 BOOKING #{bid}\n{LINE}\n👤 {b['name'] or '-'} ({b['uname'] or '-'}) • ID {b['uid']}\n"
              f"🔐 Code: {b['code'] or '-'}\n📌 {LABEL.get(b['status'], b['status'])}{money}",
         admin_buttons(bid) + [[("📅 Bookings", "bkg:a:list", "primary")]])


def admin_list(uid):
    rows = q("SELECT id,code,status FROM bookings WHERE status IN (?,?,?,?,?,?) "
             "OR (status=? AND source_sent_at IS NULL) ORDER BY id DESC LIMIT 20", *OPEN, S_DONE)
    kb = [[(f"#{i} • {c or '------'} • {st}", f"bkg:a:open:{i}")] for i, c, st in rows]
    send(uid, f"📅 OPEN BOOKINGS\n{LINE}\n" + ("Tap a booking to open it." if rows else "No open bookings."),
         kb + [[("🛠 Admin Panel", "a:home", "primary")]])


# ───────────────────────── admin: quote & private video ─────────────────────────

PENDING = {}  # admin id -> {"act": "quote"|"deliver", "bid": int, "mid": message id}


def set_quote(bid, total):
    """Full price -> 50% half payment button for the user. Returns (half, rest) or None if a quote is not possible now."""
    b = get(bid)
    if not b or b["status"] not in (S_SUBMITTED, S_QUOTED):
        return None
    half = total // 2
    rest = total - half  # equal to the half, or 1 more when the total is odd
    qn("UPDATE bookings SET total=?, half=?, rest=?, status=? WHERE id=?", total, half, rest, S_QUOTED, bid)
    send(b["uid"],
         f"💰 QUOTATION — Booking #{bid}\n{LINE}\n🧾 Estimated total price: ₹{total}\n\n"
         f"✅ Pay 50% now: ₹{half}\n   The work starts after your half payment.\n\n"
         f"🧾 After the work is complete you pay the remaining amount — about the same as the half payment or slightly more "
         f"(₹{rest}).\n\n🎬 Your video is delivered privately within about 4–5 hours after the half payment.",
         [[(f"💳 Pay ₹{half} (50%) — Start Work", f"bkg:pay:{bid}:half")], [("❌ Cancel Booking", f"bkg:cancel:{bid}", "danger")]], new=True)
    return half, rest


def _parse_amount(text):
    t = (text or "").strip().lstrip("₹").replace(",", "")
    return int(t) if t.isascii() and t.isdecimal() and 2 <= int(t) <= 1000000 else None


def _is_media(m):
    return bool(m.get("video") or m.get("video_note") or m.get("animation") or m.get("document"))


def deliver(bid, m):
    """Copy the admin's video ONLY to the owner of this booking (protected), then ask for the remaining payment."""
    b = get(bid)
    if not b or b["status"] not in (S_WORK, S_DELIVERED):
        send(ADMIN, "⚠️ That booking is not in the work stage, so no video was sent.", new=True)
        return
    try:
        api("copyMessage", chat_id=b["uid"], from_chat_id=ADMIN, message_id=m["message_id"], protect_content=True,
            caption=f"🎬 Booking #{bid} — your private video (only you can see it)")
    except Exception as e:
        print("booking: private video error:", e)
        send(ADMIN, f"❌ The video could not be sent to user {b['uid']}:\n{str(e)[:250]}\nSend it again with /send {b['code']}", new=True)
        return
    if b["status"] == S_WORK:
        qn("UPDATE bookings SET status=?, delivered_at=?, remind_at=?, reminders=0 WHERE id=?",
           S_DELIVERED, int(time.time()), int(time.time()) + REMIND_EVERY, bid)
        send(b["uid"], _final_text(b), [[(f"💳 Pay ₹{b['rest']} — Remaining Payment", f"bkg:pay:{bid}:final")], [("💬 Support", SUPPORT)]], new=True)
        send(ADMIN, f"✅ Video sent privately to the user of booking #{bid} (code {b['code']}).\n"
                    f"💳 Remaining-payment message (₹{b['rest']}) sent.", new=True)
    else:
        send(ADMIN, f"✅ Extra video sent privately to the user of booking #{bid}.", new=True)


def _final_text(b, reminder=False):
    head = "⏰ REMINDER — REMAINING PAYMENT" if reminder else "🎬 YOUR WORK IS READY"
    return (f"{head} — Booking #{b['id']}\n{LINE}\n"
            + ("" if reminder else "Your private video is above — only you can see it.\n\n")
            + f"🧾 Total: ₹{b['total']}\n✅ Paid (half): ₹{b['half']}\n💳 Remaining: ₹{b['rest']}\n\n"
              "Pay this final amount to complete the full payment. Your updated source file is sent after that.")


def begin_deliver(bid, mid=None):
    b = get(bid)
    if not b or b["status"] not in (S_WORK, S_DELIVERED):
        send(ADMIN, "⚠️ Videos can only be sent for bookings in the work stage (half payment received).", new=True)
        return
    text = (f"🎬 SEND VIDEO — Booking #{bid}\n{LINE}\n🔐 Code: {b['code']}\n"
            "Send the video now (as a video or file). It goes ONLY to this booking's user.")
    kb = [[("❌ Cancel", "bkg:a:cancel", "danger")]]
    PENDING[ADMIN] = {"act": "deliver", "bid": bid, "mid": None}
    PENDING[ADMIN]["mid"] = show(ADMIN, mid, text, kb) if mid else send(ADMIN, text, kb, new=True)


def begin_quote(bid, mid=None):
    b = get(bid)
    if not b or b["status"] not in (S_SUBMITTED, S_QUOTED):
        send(ADMIN, "⚠️ A quote can only be set for a submitted booking that is not paid yet.", new=True)
        return
    text = (f"💰 SET QUOTE — Booking #{bid}\n{LINE}\n🔐 Code: {b['code']}\n"
            "Send the FULL estimated price in ₹ (numbers only). The bot sends the user a 50% half-payment button.")
    kb = [[("❌ Cancel", "bkg:a:cancel", "danger")]]
    PENDING[ADMIN] = {"act": "quote", "bid": bid, "mid": None}
    PENDING[ADMIN]["mid"] = show(ADMIN, mid, text, kb) if mid else send(ADMIN, text, kb, new=True)


def source_booking(code):
    """(booking id, None) for a fully paid booking with this code, else (None, reason)."""
    rows = q("SELECT id,uid,status FROM bookings WHERE code=? AND status!=? ORDER BY id DESC", code, S_CANCEL)
    if len({u for _i, u, _s in rows}) > 1:
        return None, "Two users have bookings with this code. Open the right booking in /bookings and use its button."
    for bid, _u, status in rows:
        if status == S_DONE:
            return bid, None
    return None, "Full payment is not complete for this code." if rows else "No booking has this code."


def begin_source(bid, count=None):
    b = get(bid)
    if not b or b["status"] != S_DONE:
        PENDING.pop(ADMIN, None)
        send(ADMIN, "⚠️ The source file can be sent only after full payment.", new=True)
        return
    PENDING[ADMIN] = {"act": "source", "bid": bid, "left": count, "mid": None}
    want = f"{count} file(s)" if count else "the file(s), then tap Done"
    send(ADMIN, f"📦 SEND SOURCE — Booking #{bid}\n{LINE}\n🔐 Code: {b['code']}\nSend {want}. "
                "Put a folder into a ZIP first.", [[("✅ Done / Cancel", "bkg:a:cancel", "primary")]], new=True)


def send_source(bid, m):
    """Copy one file ONLY to the owner of this booking and record it. True if delivered."""
    b = get(bid)
    kind = next((k for k in SRC_KINDS if m.get(k)), None)
    if not b or b["status"] != S_DONE or not kind:
        send(ADMIN, "⚠️ Not sent. Send a file/ZIP for a fully paid booking.", new=True)
        return False
    media = m[kind][-1] if kind == "photo" else m[kind]
    name = media.get("file_name") or kind
    try:
        # no protect_content here: the user must be able to save the source file
        api("copyMessage", chat_id=b["uid"], from_chat_id=ADMIN, message_id=m["message_id"],
            caption=f"📦 Booking #{bid} — your updated source file")
    except Exception as e:
        print("booking: source delivery error:", e)
        notify_staff(f"❌ SOURCE NOT DELIVERED — Booking #{bid}\n🔐 Code: {b['code']}\n📄 {name}\n{str(e)[:200]}")
        return False
    now = int(time.time())
    qn("INSERT INTO booking_files(booking_id,name,file_id,at) VALUES(?,?,?,?)", bid, name, media["file_id"], now)
    qn("UPDATE bookings SET source_sent_at=? WHERE id=?", now, bid)
    n = q("SELECT COUNT(*) FROM booking_files WHERE booking_id=?", bid)[0][0]
    notify_staff(f"📦 SOURCE DELIVERED — Booking #{bid}\n🔐 Code: {b['code']}\n📄 {name}\n🔢 Files sent so far: {n}")
    return True


def source_message(m):
    """`<code>/file[/<count>]`, `/file <code> [count]`, captions and an open source session. True if used."""
    text, cap = (m.get("text") or "").strip(), (m.get("caption") or "").strip()
    if text.lower().split(" ")[0].split("@")[0] == "/file":
        p = text.split()[1:]
        text = "/".join([p[0], "file"] + p[1:]) if p else "0/file"
    typed = cap or text
    has_file = any(m.get(k) for k in SRC_KINDS)
    group = m.get("media_group_id")
    with SRC_LOCK:
        if SRC_LIKE.match(typed):
            PENDING.pop(ADMIN, None)  # a new code always replaces the old target
            hit = SRC_RE.fullmatch(typed)
            count = int(hit.group(2)) if hit and hit.group(2) else None
            if not hit or (count is not None and not 1 <= count <= 20):
                bid, why = None, "Format: 519298/file  or  519298/file/3  (count 1-20)"
            else:
                bid, why = source_booking(hit.group(1))
            if group:
                ALBUMS[group] = bid  # None: the rest of a rejected album is rejected too
            if not bid:
                send(ADMIN, f"⚠️ Not sent. {why}", new=True)
            elif not has_file:
                begin_source(bid, count or 1)
            else:
                ok = send_source(bid, m)
                left = (count or 1) - (1 if ok else 0)
                if left and (count or not ok):
                    begin_source(bid, left)
            return True
        st = PENDING.get(ADMIN)
        in_session = bool(st and st["act"] == "source")
        if group in ALBUMS and has_file:
            bid = ALBUMS[group]
            if bid and send_source(bid, m) and in_session and st["bid"] == bid and st["left"]:
                st["left"] -= 1
                if not st["left"]:
                    PENDING.pop(ADMIN, None)
            return True
        if not in_session or text.startswith("/") or cap.startswith("/"):
            return False
        if not has_file:
            send(ADMIN, "❌ Send the source file or ZIP, or tap Done.", [[("✅ Done / Cancel", "bkg:a:cancel", "primary")]], new=True)
            return True
        if group:
            ALBUMS[group] = st["bid"]
        if send_source(st["bid"], m) and st["left"]:
            st["left"] -= 1
            if not st["left"]:
                PENDING.pop(ADMIN, None)
        return True


def admin_message(uid, m):
    """Admin hook: /bookings, /quote <code> <amount>, /send <code>, typed quote amount, video to deliver."""
    if source_message(m):
        return True
    text, cap = (m.get("text") or "").strip(), (m.get("caption") or "").strip()
    if text.startswith("/"):
        cmd, _, arg = text.partition(" ")
        cmd, arg = cmd.split("@")[0].lower(), arg.strip()
        if cmd == "/bookings":
            admin_list(uid)
        elif cmd == "/quote":
            p = arg.split()
            bid = by_code(p[0], (S_SUBMITTED, S_QUOTED)) if len(p) == 2 else None
            amt = _parse_amount(p[1]) if len(p) == 2 else None
            if not bid or not amt:
                send(uid, "Format: /quote <6-digit code> <full price>\nExample: /quote 482915 600\n"
                          "The code must belong to a submitted booking.", new=True)
            else:
                half, rest = set_quote(bid, amt)
                send(uid, f"✅ Quote sent for booking #{bid}.\n💰 Total ₹{amt} • half ₹{half} • remaining ₹{rest}", new=True)
        elif cmd == "/send":
            bid = by_code(arg, (S_WORK, S_DELIVERED)) if arg else None
            if bid:
                begin_deliver(bid)
            else:
                send(uid, "Format: /send <6-digit code>\nThe code must belong to a booking whose half payment is received.", new=True)
        else:
            PENDING.pop(uid, None)
            return False
        return True
    if cap.lower().startswith("/send") and _is_media(m):
        parts = cap.split()
        bid = by_code(parts[1], (S_WORK, S_DELIVERED)) if len(parts) > 1 else None
        if bid:
            deliver(bid, m)
        else:
            send(uid, "⚠️ No booking in the work stage has that code. Use the caption  /send <6-digit code>", new=True)
        return True
    st = PENDING.get(uid)
    if not st:
        return False
    bid, mid = st["bid"], st.get("mid")
    if st["act"] == "quote":
        drop(m)
        amt = _parse_amount(text)
        if not amt:
            show(uid, mid, f"❌ Send the full price as a number of at least 2 (for example 600).\n\nBooking #{bid}",
                 [[("❌ Cancel", "bkg:a:cancel", "danger")]])
            return True
        PENDING.pop(uid, None)
        res = set_quote(bid, amt)
        show(uid, mid, f"✅ Quote sent for booking #{bid}.\n💰 Total ₹{amt} • half ₹{res[0]} • remaining ₹{res[1]}" if res
             else "⚠️ This booking can no longer be quoted.", [[("📅 Booking", f"bkg:a:open:{bid}", "primary")]])
        return True
    if st["act"] == "deliver":
        if _is_media(m):
            PENDING.pop(uid, None)
            deliver(bid, m)
        else:
            show(uid, mid, f"❌ Please send the video (or a video file).\n\nBooking #{bid}", [[("❌ Cancel", "bkg:a:cancel", "danger")]])
        return True
    return False


# ───────────────────────── buttons ─────────────────────────

def button(uid, data, user):
    """All `bkg:` buttons. Returns True if `data` was a booking button."""
    if not data.startswith("bkg:"):
        return False
    p = data.split(":")
    act = p[1] if len(p) > 1 else ""
    if act == "a":                                   # admin buttons
        if uid != ADMIN:
            return True
        sub, bid = (p[2] if len(p) > 2 else ""), (int(p[3]) if len(p) > 3 and p[3].isdigit() else None)
        mid = getattr(CTX, "mid", None)
        if sub == "list" or sub == "cancel":
            PENDING.pop(uid, None)
            admin_list(uid)
        elif sub == "open" and bid:
            admin_card(uid, bid)
        elif sub == "items" and bid and get(bid):
            send_items(uid, bid, f"📥 BOOKING #{bid} — REQUIREMENTS")
        elif sub == "q" and bid:
            begin_quote(bid, mid)
        elif sub == "v" and bid:
            begin_deliver(bid, mid)
        elif sub == "s" and bid:
            begin_source(bid)
        return True
    if act == "hub":
        hub(uid)
    elif act == "cont":
        resume(uid)
    elif len(p) > 2 and p[2].isdigit():
        bid = int(p[2])
        b = get(bid)
        if not b or b["uid"] != uid:                 # a user can only touch his own booking
            return True
        if act == "pay" and len(p) > 3 and p[3] in ("half", "final"):
            start_stage_payment(uid, bid, p[3])
        elif act == "undo" and b["status"] == S_COLLECT:
            skip = FILE_KINDS if b["files_locked"] else ("", "", "", "")  # confirmed files stay
            qn("DELETE FROM booking_items WHERE id=(SELECT MAX(id) FROM booking_items WHERE booking_id=? "
               "AND kind NOT IN (?,?,?,?))", bid, *skip)
            collect_screen(uid, bid, "↩️ Last message removed.", move=False)
        elif act == "lock" and b["status"] == S_COLLECT and files_of(bid):
            qn("UPDATE bookings SET files_locked=1 WHERE id=?", bid)
            collect_screen(uid, bid, "🔒 Files confirmed.", move=False)
        elif act == "clear" and b["status"] == S_COLLECT and not b["files_locked"]:
            qn("DELETE FROM booking_items WHERE booking_id=? AND kind IN (?,?,?,?)", bid, *FILE_KINDS)
            collect_screen(uid, bid, "🗑 Files cleared.", move=False)
        elif act == "submit" and b["status"] == S_COLLECT:
            submit(uid, bid, user)
        elif act == "cancel" and b["status"] in (S_PASS, S_COLLECT, S_SUBMITTED, S_QUOTED):
            send(uid, f"⚠️ Cancel booking #{bid}?\nThe booking fee is not refunded.",
                 [[("✅ Yes, Cancel", f"bkg:cancelok:{bid}", "danger")], [("❌ No", "bkg:hub", "primary")]])
        elif act == "cancelok" and b["status"] in (S_PASS, S_COLLECT, S_SUBMITTED, S_QUOTED):
            qn("UPDATE bookings SET status=? WHERE id=?", S_CANCEL, bid)
            if b["status"] in (S_SUBMITTED, S_QUOTED):
                send(ADMIN, f"🚫 Booking #{bid} (code {b['code']}) was cancelled by the user.", new=True)
            send(uid, f"🚫 Booking #{bid} cancelled.", [[("📅 Booking", "bkg:hub")], HOME])
        else:
            hub(uid)
    return True


def submit(uid, bid, user):
    t, v = counts(bid)
    n = len(files_of(bid))
    if n and not get(bid)["files_locked"]:
        collect_screen(uid, bid, "⚠️ Tap 'Confirm Files' before submitting.", move=False)
        return
    if t + v + n == 0:
        collect_screen(uid, bid, "⚠️ Send at least one text point, voice message or file.", move=False)
        return
    if not qn("UPDATE bookings SET status=? WHERE id=? AND status=?", S_SUBMITTED, bid, S_COLLECT):
        return
    qn("UPDATE bookings SET name=COALESCE(name,?), uname=COALESCE(uname,?) WHERE id=?", user.get("first_name", "-"),
       ("@" + user["username"]) if user.get("username") else "-", bid)
    b = get(bid)
    show(uid, b["mid"], f"✅ BOOKING #{bid} SUBMITTED\n{LINE}\n📝 Text points: {t} • 🎤 Voice: {v} • 📎 Files: {n}\n\n"
                        "The admin will review your request and send the price here. "
                        "Then pay 50% to start the work.", [[("📅 Booking", "bkg:hub")], HOME])
    send_items(ADMIN, bid, f"📅 NEW BOOKING REQUEST #{bid}")
    send(ADMIN, f"👆 Booking #{bid} • Code {b['code']}\nSet the full price — the user gets a 50% half-payment button.",
         admin_buttons(bid), new=True)
    try:
        send_items(GROUP_ID, bid, f"📅 NEW BOOKING REQUEST #{bid}")
    except Exception as e:
        print("booking: group forward error:", e)
        send(ADMIN, f"⚠️ Booking #{bid} could not be posted to the group: {str(e)[:200]}", new=True)


# ───────────────────────── background worker ─────────────────────────

def _tick():
    now = int(time.time())
    for bid, code, work_at, flag in q("SELECT id,code,work_at,eta_flag FROM bookings WHERE status=? AND work_at IS NOT NULL", S_WORK):
        age = now - work_at
        if flag == 0 and age >= ETA_FIRST:
            qn("UPDATE bookings SET eta_flag=1 WHERE id=?", bid)
            send(ADMIN, f"⏰ Booking #{bid} (code {code}): 4 hours passed since the half payment. "
                        "Please deliver the video within the next hour.", [[("🎬 Send Video", f"bkg:a:v:{bid}")]], new=True)
        elif flag == 1 and age >= ETA_LATE:
            qn("UPDATE bookings SET eta_flag=2 WHERE id=?", bid)
            send(ADMIN, f"🚨 Booking #{bid} (code {code}) is overdue: 5 hours passed and no video was sent.",
                 [[("🎬 Send Video", f"bkg:a:v:{bid}")]], new=True)
    for bid, uid, n in q("SELECT id,uid,reminders FROM bookings WHERE status=? AND remind_at IS NOT NULL AND remind_at<=?", S_DELIVERED, now):
        if n >= MAX_REMINDERS:
            qn("UPDATE bookings SET remind_at=NULL WHERE id=?", bid)
            send(ADMIN, f"⚠️ Booking #{bid}: the user (ID {uid}) has not paid the remaining amount after {n} reminders.", new=True)
            continue
        qn("UPDATE bookings SET reminders=reminders+1, remind_at=? WHERE id=?", now + REMIND_EVERY, bid)
        b = get(bid)
        try:
            send(uid, _final_text(b, reminder=True), [[(f"💳 Pay ₹{b['rest']} — Remaining Payment", f"bkg:pay:{bid}:final")]], new=True)
        except Exception as e:
            print("booking: reminder error:", e)


def worker():
    while True:
        try:
            _tick()
        except Exception as e:
            print("booking worker error:", e)
        time.sleep(20)


# ───────────────────────── attaches itself to ui_admin.py and payment.py ─────────────────────────

_HOOKED = False


def _install_hooks():
    """Wrap ui_admin.route / ui_admin.on_message and the payment handler. Safe to call twice; no other file needs edits."""
    global _HOOKED
    if _HOOKED:
        return
    try:
        import ui_admin as ui
        o_route, o_on_message = ui.route, ui.on_message
    except Exception as e:
        print("booking: not attached to ui_admin:", e)
        return

    def route(uid, data, user):
        if uid == ADMIN and not data.startswith("bkg:"):
            PENDING.pop(uid, None)  # the admin left the quote/video step
        if button(uid, data, user):
            return
        k, _, v = data.partition(":")
        fp = fee_pid()
        if fp and ((k == "cat" and v.isdigit() and is_booking_cat(int(v))) or (k == "prod" and v == str(fp))):
            hub(uid)
            return
        if fp and k == "upi" and v == str(fp):
            start_fee_payment(uid)
            return
        PAUSED.add(uid)
        return o_route(uid, data, user)

    def on_message(uid, m):
        if (m.get("chat") or {}).get("type") in ("group", "supergroup", "channel"):
            return o_on_message(uid, m)  # never treat group chatter as booking input
        if (m.get("text") or "").startswith("/start"):
            PAUSED.add(uid)
        if uid == ADMIN and admin_message(uid, m):
            return
        if user_message(uid, m):
            return
        return o_on_message(uid, m)

    ui.route, ui.on_message = route, on_message
    payment.set_paid_handler(paid_handler(payment._PAID_HANDLER))
    _HOOKED = True


def start_worker():
    _install_hooks()
    t = threading.Thread(target=worker, name="booking-worker", daemon=True)
    t.start()
    return t
