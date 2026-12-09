"""payment.py - ZapUPI payments only.

Flow:
  1. pay_online()  creates a ZapUPI order and shows the payment screen with a 'Pay Now' button.
  2. watcher()     runs in a background thread and checks every pending payment automatically
                   (every few seconds while the user is probably still paying), so the user
                   never has to send a screenshot or UTR.
  3. check()       confirms one payment. When it is successful, the payment screen is turned
                   into the next step by the handler registered with set_paid_handler()
                   (ui_admin.py registers it): the Guild UID form for Guild Glory packages, or the
                   queued automatic Source Code delivery (tournament_catalog.py) for file products.
The 'Check Payment' button calls check() too, as a manual fallback.
"""
import json, threading, time, urllib.request

from core import ADMIN, HOME, LINE, ZAP, ZAP_KEY, back, q, qn, send, show

# Called as handler(uid, product_id, amount, zap_order_id, payment_message_id) after a successful payment.
_PAID_HANDLER = None

# Held while a payment is being approved, so the watcher thread and a button press never process the same payment twice.
PAID_LOCK = threading.Lock()

FAST_EVERY = 5          # seconds between checks while the payment is new
SLOW_EVERY = 60         # seconds between checks for older pending payments
FAST_WINDOW = 30 * 60   # a payment counts as "new" for this many seconds
KEEP_CHECKING = "-1 day"  # stop watching a payment after this long


def set_paid_handler(fn):
    global _PAID_HANDLER
    _PAID_HANDLER = fn


def zap(path, **data):
    data["zap_key"] = ZAP_KEY
    req = urllib.request.Request(ZAP + path, json.dumps(data).encode(),
                                 {"Content-Type": "application/json", "User-Agent": "ZentrixShopBot/1.0"})
    return json.load(urllib.request.urlopen(req, timeout=30))


def pay_online(uid, pid, amt):
    """Create the ZapUPI order and show the payment screen. The screen's message id is saved,
    so the auto-verification can turn this same message into the next step."""
    ref = f"S{uid}T{time.time_ns() // 1000000}"
    try:
        r = zap("create-order", order_id=ref, amount=str(amt))
    except Exception as e:
        print("ZapUPI create-order error:", e)
        r = {}
    if r.get("status") != "success" or not r.get("payment_url"):
        print("ZapUPI error:", r.get("message"))
        send(uid, "⚠️ The payment link could not be created right now.\nPlease try again in a little while.", [back("home")])
        return
    q("INSERT INTO pays(uid,prod,amt,utr) VALUES(?,?,?,?)", uid, pid, amt, ref)
    name, file = (q("SELECT name,file FROM prods WHERE id=?", pid) or [("-", None)])[0]
    after = ("your Source Code is delivered automatically about 2–3 minutes later" if file
             else "this same screen turns into the Guild UID form")
    mid = send(uid,
               f"💳 PAYMENT — ₹{amt}\n{LINE}\n📦 {name}\n\n"
               "1️⃣ Tap 'Pay Now' and complete the UPI payment\n"
               "2️⃣ Come back here — ZapUPI verifies it automatically, no screenshot or UTR needed\n"
               f"3️⃣ As soon as it is verified, {after}\n\n"
               "🔒 Secure UPI payment • This screen updates by itself. "
               "You can also tap 'Check Payment' at any time.",
               [[("📲 Pay Now", r["payment_url"])],
                [("🔄 Check Payment", f"check:{ref}", "primary")],
                back("home")])
    qn("UPDATE pays SET mid=? WHERE utr=?", mid, ref)


def check(ref):
    """Ask ZapUPI about one payment and finish it if it is paid (or failed). Safe to call from any thread."""
    rows = q("SELECT id,uid,prod,amt,mid FROM pays WHERE utr=? AND status='pending'", ref)
    if not rows:
        return
    i, uid, pid, amt, mid = rows[0]
    d = zap("order-status", order_id=ref).get("data") or {}
    status = str(d.get("status", "")).lower()
    try:
        paid_amount = float(d.get("amount", 0))
    except (TypeError, ValueError):
        paid_amount = 0.0
    if status == "success" and abs(paid_amount - amt) < 0.01:
        with PAID_LOCK:
            if not qn("UPDATE pays SET status='approved' WHERE id=? AND status='pending'", i):
                return  # another thread already approved it
            send(ADMIN, f"✅ Payment #{i} successful: ₹{amt}, User {uid}", new=True)
            if pid and _PAID_HANDLER:
                try:
                    _PAID_HANDLER(uid, pid, amt, ref, mid)
                except Exception as e:
                    # the money is received and recorded: never lose it silently
                    print("paid handler error:", e)
                    try:
                        send(ADMIN, f"⚠️ Payment #{i} (₹{amt}, User {uid}) was approved but the order could not be started.\n"
                                    f"Please handle it manually.\n\n{str(e)[:300]}", new=True)
                    except Exception as e2:
                        print("admin warning error:", e2)
            elif not pid:
                # leftover wallet top-up paid before the wallet was removed: never lose the user's money
                q("UPDATE users SET bal=bal+? WHERE id=?", amt, uid)
                show(uid, mid, f"✅ ₹{amt} has been added to your balance", [HOME])
    elif status == "failed":
        with PAID_LOCK:
            if qn("UPDATE pays SET status='failed' WHERE id=? AND status='pending'", i):
                show(uid, mid, "❌ Payment failed.\nPlease try again.", [[("🛒 Shop", "shop")], HOME])


# ───────────────────────── automatic verification ─────────────────────────

_LAST = {}  # ZapUPI order id -> time of its last check


def watcher():
    """Background loop: checks every pending payment on its own, so the user just pays and waits."""
    while True:
        try:
            rows = q("SELECT utr, CAST(strftime('%s','now') AS INTEGER) - CAST(strftime('%s', at) AS INTEGER) "
                     "FROM pays WHERE status='pending' AND at > datetime('now', ?)", KEEP_CHECKING)
            now = time.time()
            live = set()
            for ref, age in rows:
                live.add(ref)
                gap = FAST_EVERY if age < FAST_WINDOW else SLOW_EVERY
                if now - _LAST.get(ref, 0) < gap:
                    continue
                _LAST[ref] = now
                try:
                    check(ref)
                except Exception as e:
                    print("auto-check error:", e)
            for ref in list(_LAST):
                if ref not in live:
                    del _LAST[ref]
        except Exception as e:
            print("payment watcher error:", e)
        time.sleep(2)


def start_watcher():
    t = threading.Thread(target=watcher, name="payment-watcher", daemon=True)
    t.start()
    return t
