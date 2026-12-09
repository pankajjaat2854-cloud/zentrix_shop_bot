"""tournament_catalog.py - Source Code products (tournament bots etc.) with automatic delayed delivery.

What lives here
  * TOURNAMENT_CATEGORIES / TOURNAMENT_PRODUCTS : empty on purpose. Add items here OR with the Admin Panel.
  * start_source_order() : called by ui_admin.py right after a payment is VERIFIED for a product that has a source file.
  * worker()             : background thread that delivers the Source Code DELIVERY_DELAY seconds after verification.
  * Setup button         : an inline button that opens the Telegram setup-video group (settings key 'setup_group',
                           changed from Admin Panel -> Setup Video Group).

A product is a "source code" product when prods.file holds a Telegram file_id. Guild Glory packages never have one.

The free photo/video preview with auto-delete of the category "FF TURNAMENT app" now lives in turnament_catagory.py
(data helpers in core.py). The names that used to be here are re-exported below so older imports keep working.
start_worker() also starts that module's cleanup thread (starting it twice is harmless).
"""
import re, threading, time

from core import (ADMIN, HOME, LINE, api, back, db, markup, notify, q, qi, qn, send, show,
                  format_duration, get_default_auto_delete, is_permanent_user, own_auto_delete, schedule_delete,
                  set_auto_delete, set_default_auto_delete, set_permanent_user, track_media,
                  parse_duration as parse_auto_delete_duration, run_media_deletes as _run_media_deletes)
import turnament_catagory as ffc

# compatibility names (the code lives in turnament_catagory.py)
package_edit_rows, package_card_text = ffc.package_edit_rows, ffc.package_card_text
admin_callback, admin_message, user_callback = ffc.admin_callback, ffc.admin_message, ffc.user_callback
user_photo_rows, photo_count, send_photos = ffc.media_rows, ffc.photo_count, ffc.send_media

DELIVERY_DELAY = 150      # seconds after payment verification (2.5 minutes = inside the promised 2-3 minutes)
MAX_TRIES = 5             # delivery attempts before the admin is alerted
RETRY_GAP = 30            # seconds between failed attempts
SETUP_KEY = "setup_group"

# Default catalog. Leave empty until you have items; each is created only once (renaming/deleting in the Admin Panel sticks).
#   TOURNAMENT_CATEGORIES = ["Tournament Bots"]
#   TOURNAMENT_PRODUCTS   = [("Tournament Bots", "Room Bot Source Code", 499, "<telegram file_id>", "optional note")]
TOURNAMENT_CATEGORIES = []   # list of category names
TOURNAMENT_PRODUCTS = []     # list of (category name, product name, price in INR, file_id, note)


# ───────────────────────── seeding ─────────────────────────

def seed():
    """Create the default categories/products and the FF TURNAMENT catagory sets Zot1..Zot5. Safe on every start."""
    ffc.seed_products()
    for name in TOURNAMENT_CATEGORIES:
        if not q("SELECT 1 FROM settings WHERE k=?", "seeded-cat:" + name):
            qn("INSERT OR IGNORE INTO cats(name) VALUES(?)", name)
            qn("INSERT OR IGNORE INTO settings(k,v) VALUES(?,'1')", "seeded-cat:" + name)
    for cat, name, price, file_id, note in TOURNAMENT_PRODUCTS:
        key = "seeded-prod:" + name
        if q("SELECT 1 FROM settings WHERE k=?", key):
            continue
        qn("INSERT OR IGNORE INTO cats(name) VALUES(?)", cat)
        cid = q("SELECT id FROM cats WHERE name=?", cat)[0][0]
        qn("INSERT INTO prods(cat,name,price,file,note) VALUES(?,?,?,?,?)", cid, name, int(price), file_id, note or None)
        qn("INSERT OR IGNORE INTO settings(k,v) VALUES(?,'1')", key)


# ───────────────────────── setup video group (Admin Panel) ─────────────────────────

def parse_setup_link(text):
    """Accept https://t.me/... links (public or +invite) or @username. Returns a clean https link or None."""
    t = (text or "").strip()
    if re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,}", t):
        return "https://t.me/" + t[1:]
    m = re.fullmatch(r"(?:https?://)?(?:t\.me|telegram\.me)/(\S+)", t)
    return "https://t.me/" + m.group(1) if m else None


def get_setup_link():
    r = q("SELECT v FROM settings WHERE k=?", SETUP_KEY)
    return r[0][0] if r and r[0][0] else None


def set_setup_link(link):
    if link:
        qn("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)", SETUP_KEY, link)
    else:
        qn("DELETE FROM settings WHERE k=?", SETUP_KEY)


def setup_row():
    """Button rows for the Setup button (empty list if the admin has not set a group yet)."""
    link = get_setup_link()
    return [[("🎥 Setup", link)]] if link else []


def is_source_product(pid):
    r = q("SELECT file FROM prods WHERE id=?", pid)
    return bool(r and r[0][0])


def start_source_order(uid, pid, amt, utr=None, pmid=None):
    """Payment VERIFIED: record the order, queue the delivery for DELIVERY_DELAY seconds later, tell the user."""
    name = q("SELECT name FROM prods WHERE id=?", pid)[0][0]
    oid = qi("INSERT INTO orders(uid,prod,amt,method,step,pay,mid) VALUES(?,?,?,?,'done',?,?)", uid, pid, amt, "upi", utr, pmid)
    due = int(time.time()) + DELIVERY_DELAY
    qi("INSERT INTO deliveries(uid,prod,order_id,due,mid) VALUES(?,?,?,?,?)", uid, pid, oid, due, pmid)
    show(uid, pmid,
         f"✅ PAYMENT VERIFIED\n{LINE}\n📦 {name} (₹{amt})\n🧾 Order #{oid}\n\n"
         f"📥 Your Source Code will be delivered automatically in about 2–3 minutes. Please stay in this chat.\n\n"
         "Need help setting it up? Tap 'Setup' for the video guide.",
         setup_row() + [[("💬 Support", "https://t.me/zentrix_officel")], HOME])
    notify(f"🆕 NEW SOURCE CODE ORDER\n{LINE}\n🧾 Order ID: #{oid}\n📦 Product: {name}\n💰 Price: ₹{amt}\n"
           f"💳 Payment: ✅ Paid (UPI){' (Ref: ' + utr + ')' if utr else ''}\n👤 User: {uid}\n"
           f"📥 Delivery: automatic in {DELIVERY_DELAY // 60}m {DELIVERY_DELAY % 60}s", oid)


def _deliver_one(did, uid, pid, oid, mid, tries):
    r = q("SELECT name,file,file2 FROM prods WHERE id=?", pid)
    if not r or not r[0][1]:
        qn("UPDATE deliveries SET status='failed', err='product or file missing' WHERE id=?", did)
        send(ADMIN, f"⚠️ Order #{oid}: the Source Code file of this product is missing, so nothing could be delivered "
                    f"to user {uid}. Attach the file in the Admin Panel and send it manually.", new=True)
        return
    name, file, file2 = r[0]
    link = get_setup_link()  # read now, so a link changed after payment is used
    extra = {"reply_markup": markup([[("🎥 Setup", link)]])} if link else {}
    try:
        api("sendDocument", chat_id=uid, document=file,
            caption=f"✅ {name}{' — file 1/2' if file2 else ''}\n\n📥 Your Source Code is ready.", **extra)
    except Exception as e:
        err = str(e)[:300]
        tries += 1
        if tries >= MAX_TRIES or " 403" in err:
            qn("UPDATE deliveries SET status='failed', tries=?, err=? WHERE id=?", tries, err, did)
            send(ADMIN, f"⚠️ Order #{oid}: Source Code could not be delivered to user {uid}.\n\n{err}", new=True)
        else:
            qn("UPDATE deliveries SET status='pending', tries=?, due=?, err=? WHERE id=?",
               tries, int(time.time()) + RETRY_GAP, err, did)
        return
    qn("UPDATE deliveries SET status='sent' WHERE id=?", did)
    if file2:  # second file of the package, sent right after the first (a failure here never resends file 1)
        try:
            api("sendDocument", chat_id=uid, document=file2, caption=f"✅ {name} — file 2/2")
        except Exception as e:
            print("file 2 delivery error:", e)
            send(ADMIN, f"⚠️ Order #{oid}: file 2 of '{name}' could not be delivered to user {uid}.\n\n{str(e)[:300]}\n"
                        "File 1 was delivered. Please send file 2 manually.", new=True)
    try:
        show(uid, mid, f"✅ ORDER #{oid} COMPLETE\n{LINE}\n📦 {name}\n📥 Source Code delivered above.\nThank you! 🙏",
             setup_row() + [[("🛒 Shop More", "shop")], HOME])
    except Exception as e:
        print("could not update the payment screen:", e)
    try:
        send(ADMIN, f"✅ Source Code of Order #{oid} delivered to user {uid}.", new=True)
    except Exception as e:
        print("admin notice error:", e)


def worker():
    # a delivery that was mid-send when the bot stopped is retried (at-least-once)
    qn("UPDATE deliveries SET status='pending' WHERE status='sending'")
    while True:
        try:
            for did, uid, pid, oid, mid, tries in q(
                    "SELECT id,uid,prod,order_id,mid,tries FROM deliveries WHERE status='pending' AND due<=? ORDER BY due",
                    int(time.time())):
                if qn("UPDATE deliveries SET status='sending' WHERE id=? AND status='pending'", did):
                    _deliver_one(did, uid, pid, oid, mid, tries)
        except Exception as e:
            print("delivery worker error:", e)
        time.sleep(3)


def _install_ui_hooks():
    """Kept for compatibility. The photo/video/minutes buttons are now built into ui_admin.py (through
    turnament_catagory.py), so nothing has to be patched at start-up any more."""
    return None


def start_worker():
    _install_ui_hooks()
    ffc.start_worker()   # photo/video auto-delete cleanup (idempotent)
    t = threading.Thread(target=worker, name="source-delivery", daemon=True)
    t.start()
    return t
