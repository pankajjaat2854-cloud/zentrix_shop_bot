"""ui_admin.py - everything the user and the admin see.

Contains: user screens (shop, profile, history), the post-payment Guild flow
(Guild UID -> Guild Name -> Guild Level), order summaries sent to the admin and the group,
the admin panel, videos, and handle_update() which routes every Telegram update.
"""
import re, sqlite3

import payment
import tournament_catalog
import turnament_catagory as ffc   # FF TURNAMENT catagory: free photos/videos + auto-delete
from core import (ADMIN, CTX, GROUP, HOME, LINE, SUPPORT, api, back, drop, markup, q, qi, qn, send, show)
from guild_glory_Bot import (ask_uid, dedupe, flow_button, flow_text, pending_order, pkg_info, pkg_label,
                             start_guild_order)
from payment import PAID_LOCK, check, pay_online

# ───────────────── Back navigation: one message, exact previous screen ─────────────────
# NAV remembers, for every message, which screens were opened on it. "🔙 Back" pops the last one
# and redraws it on the SAME message. The button also carries a fixed parent screen (bk:<parent>)
# that is used if the bot was restarted and the history is gone.
NAV = {}
SCREENS = {"home", "shop", "cat", "prod", "me", "history", "orders", "txns"}
ASCREENS = {"home", "cats", "pcats", "cat", "pks", "pk", "vid", "setup"}

CANCEL = [[("❌ Cancel", "bk:a:home", "danger")]]
STATE = {}  # the admin's current guided step (only one admin)
STATUS = {"pending": "⏳ Pending", "approved": "✅ Successful", "failed": "❌ Failed"}


def is_screen(data):
    if not data:
        return False
    k, _, v = data.partition(":")
    if k == "a":
        return v.partition(":")[0] in ASCREENS
    return k in SCREENS


def nav_press(chat, mid, data):
    if not mid:
        return
    if len(NAV) > 2000:
        for key in list(NAV)[:500]:
            del NAV[key]
    n = NAV.setdefault((chat, mid), {"cur": None, "st": []})
    if n["cur"] == data:
        return
    if is_screen(n["cur"]):
        n["st"].append(n["cur"])
    if data in n["st"]:  # returning to a screen seen before: cut the loop
        del n["st"][n["st"].index(data):]
    n["cur"] = data


def nav_forget(chat, mid, data):
    """Drop a screen from the history (e.g. a category that was just deleted)."""
    n = NAV.get((chat, mid))
    if n:
        n["st"] = [s for s in n["st"] if s != data]


def go_back(uid, fallback, frm):
    mid = getattr(CTX, "mid", None)
    n = NAV.setdefault((uid, mid), {"cur": None, "st": []})
    prev = n["st"].pop() if n["st"] else (fallback or "home")
    n["cur"] = prev
    if uid == ADMIN:
        STATE.clear()  # leaving a screen also cancels an unfinished admin question
    route(uid, prev, frm)


# ───────────────────────── videos ─────────────────────────

def media_video(m):
    """file_id of a Telegram video in this message, stored with its type."""
    if m.get("video"):
        return "vid:" + m["video"]["file_id"]
    d = m.get("document")
    if d and str(d.get("mime_type", "")).startswith("video/"):
        return "doc:" + d["file_id"]
    return None


def own_video(t):
    """Video attached directly to t: 'g' = common, 'c<ID>' = category, 'p<ID>' = package."""
    if t == "g":
        r = q("SELECT v FROM settings WHERE k='video'")
    elif t[0] == "c":
        r = q("SELECT video FROM cats WHERE id=?", int(t[1:]))
    else:
        r = q("SELECT video FROM prods WHERE id=?", int(t[1:]))
    return r[0][0] if r else None


def video_for(t):
    """Package video first, then its category video, then the common tutorial video."""
    chain = [t]
    if t[0] == "p":
        r = q("SELECT cat FROM prods WHERE id=?", int(t[1:]))
        if r and r[0][0] is not None:
            chain.append(f"c{r[0][0]}")
    if t != "g":
        chain.append("g")
    return next((v for v in map(own_video, chain) if v), None)


def set_video(t, val):
    if t == "g":
        if val:
            q("INSERT OR REPLACE INTO settings VALUES('video',?)", val)
        else:
            q("DELETE FROM settings WHERE k='video'")
        return True
    table = "cats" if t[0] == "c" else "prods"
    return qn(f"UPDATE {table} SET video=? WHERE id=?", val, int(t[1:])) > 0


def target_name(t):
    if t == "g":
        return "Common Tutorial Video"
    if t[0] == "c":
        r = q("SELECT name FROM cats WHERE id=?", int(t[1:]))
        return f"Category: {r[0][0]}" if r else t
    r = q("SELECT name FROM prods WHERE id=?", int(t[1:]))
    return f"Package: {r[0][0]}" if r else t


def vstat(v):
    if not v:
        return "❌ Not set"
    if v.startswith(("vid:", "doc:")):
        return "🎬 Telegram video"
    if v.startswith("http"):
        return "🔗 " + v[:60]
    return "📝 Text"


def play(uid, val, rows, nav=None, target=None):
    """A Telegram video/file must be a NEW message (it cannot replace a text screen); it gets a close button
    and the screen the user came from stays untouched. Links and text edit the current screen in place."""
    close = [[("✖️ Close Video", "x:close", "danger")]]
    if val and val.startswith("vid:"):
        r = api("sendVideo", chat_id=uid, video=val[4:], reply_markup=markup(close))
        ffc.track_media(uid, r.get("message_id"), target)  # auto-delete only for the FF TURNAMENT catagory category
        return
    if val and val.startswith("doc:"):
        r = api("sendDocument", chat_id=uid, document=val[4:], reply_markup=markup(close))
        ffc.track_media(uid, r.get("message_id"), target)
        return
    if nav:
        nav_press(uid, getattr(CTX, "mid", None), nav)
    if not val:
        send(uid, "▶️ No video has been set yet.", rows)
    elif val.startswith(("https://", "http://")):
        send(uid, "▶️ VIDEO\n" + LINE + "\nTap the button below to watch the video 👇", [[("▶️ Watch Video", val)]] + rows)
    else:
        send(uid, val, rows)  # old plain text tutorial


# ───────────────────────── menu & orders ─────────────────────────

def menu(chat):
    rows = [
        [("🛒 Shop", "shop")],
        [("👤 My Profile", "me"), ("📜 History", "history")],
        [("▶️ Tutorial", "video"), ("💬 Support", SUPPORT)]]
    p = pending_order(chat)
    if p:
        rows.insert(0, [("🆔 Enter Guild Details", f"f:{p}:show")])
    if chat == ADMIN:
        rows.append([("🛠 Admin Panel", "a:home", "primary")])
    send(chat,
         f"🏪 ZENTRIX SHOP\n{LINE}\n"
         "👑 Welcome! Get your Free Fire Guild Glory Bots here.\n\n"
         "🤖 Guild Glory Bots — 4 to 52 Bots\n"
         "⚡ Instant payment verification via ZapUPI\n"
         "📝 Easy 3-step form: Guild UID → Guild Name → Level\n"
         "💬 Any problem? Support is one tap away\n"
         f"{LINE}\n"
         "👇 Tap 'Shop' to get started", rows)


def start_order(uid, pid, amt, utr=None, pmid=None):
    """Payment verified (called automatically by payment.py). Source Code products -> queued delivery,
    Guild Glory packages -> the Guild UID form."""
    if tournament_catalog.is_source_product(pid):
        tournament_catalog.start_source_order(uid, pid, amt, utr, pmid)
    else:
        start_guild_order(uid, pid, amt, utr, pmid)


payment.set_paid_handler(start_order)  # auto payment verification -> start the order


# ───────────────────────── user screens & buttons ─────────────────────────

def on_button(uid, data, user):
    k, _, v = data.partition(":")
    if k == "bk":
        go_back(uid, v, user)
        return
    if uid == ADMIN and not data.startswith("a:"):
        ffc.cancel(uid)  # the admin left an unfinished photo/video/minutes step
    # screens opened with these buttons are remembered so Back can return to them
    if not data.startswith(("video", "check", "f:", "uid", "x:", "a:vprev", "a:vclr", "ffm:")):
        nav_press(uid, getattr(CTX, "mid", None), data)
    route(uid, data, user)


def route(uid, data, user):
    k, _, v = data.partition(":")
    if k == "home":
        menu(uid)
    elif k == "a" and uid == ADMIN:
        admin_button(uid, v)
    elif k == "f":
        flow_button(uid, v, user)
    elif k == "x" and v == "close":
        mid = getattr(CTX, "mid", None)
        CTX.mid = None
        ffc.mark_closed(uid, mid)
        try:
            api("deleteMessage", chat_id=uid, message_id=mid)
        except Exception as e:
            print("could not close the video:", e)
    elif k == "ffm":
        ffc.user_callback(uid, v)  # free, unlimited photos/videos of an FF TURNAMENT catagory package
    elif k == "shop":
        cats = q("SELECT c.id,c.name,(SELECT COUNT(DISTINCT lower(trim(p.name))) FROM prods p WHERE p.cat=c.id AND p.active=1) FROM cats c "
                 "WHERE c.id IN (SELECT cat FROM prods WHERE active=1) ORDER BY c.id")
        if not cats:
            send(uid, "🛒 SHOP\n" + LINE + "\nNo products are available right now. Please check back later.", [back("home")])
            return
        send(uid, f"🛒 SHOP\n{LINE}\n📂 Choose a category 👇\n\n🔒 All payments are secure and auto-verified by ZapUPI.",
             [[(f"📂 {n} ({c})", f"cat:{i}")] for i, n, c in cats] + [[("💬 Support", SUPPORT)], back("home")])
    elif k == "cat":
        is_ff = v.isdigit() and ffc.is_ff_category(int(v))  # FF TURNAMENT catagory keeps the Zot1, Zot2 ... order
        rows = dedupe(q(f"SELECT id,name,price,note,file FROM prods WHERE cat=? AND active=1 ORDER BY {'id' if is_ff else 'price,id'}", v))
        cname = (q("SELECT name FROM cats WHERE id=?", v) or [("Packages",)])[0][0]
        if not rows:
            send(uid, f"📂 {cname}\n{LINE}\nThis category has no packages yet.", [back("shop")])
            return
        tips = "\n💡 1 Bot = 1,000 Glory" if any("glory" in n.lower() for _, n, _, _, _ in rows) else ""
        kb = [[(ffc.package_label(n, p, f) if is_ff else (pkg_label(n, p, note) if not f else f"📥 {n} • ₹{p}"), f"prod:{i}")]
              for i, n, p, note, f in rows]
        src = is_ff or all(f for *_, f in rows)  # only Source Code products in this category
        if own_video("c" + v):
            kb.append([("▶️ Watch Video", f"video:c{v}")])
        after = ("✅ After payment, your Source Code is delivered automatically in 2–3 minutes." if src
                 else "✅ After payment, your order is submitted in 3 easy steps.")
        send(uid, f"{'📥' if src else '🤖'} {cname.upper()}\n{LINE}\n👇 Choose your package{tips}\n\n{after}", kb + [back("shop")])
    elif k == "prod":
        for name, price, note, cat, file in q("SELECT name,price,note,cat,file FROM prods WHERE id=? AND active=1", v):
            if ffc.is_ff_product(v) and not (file and price):  # FF TURNAMENT catagory product not ready yet
                send(uid, f"📥 {name.upper()}\n{LINE}\n🕓 Coming soon — this product is being prepared.\n\n"
                          "💬 Questions? Our support is always available.",
                     ffc.media_rows(v) + [[("💬 Support", SUPPORT)], back(f"cat:{cat}")])
                continue
            if file:  # Source Code product
                lines = [f"📥 {name.upper()}", LINE] + ([f"📝 {note}"] if note else []) + [
                    f"💰 Price: ₹{price}", LINE, "✅ How does ordering work?",
                    "1️⃣ Pay by UPI (ZapUPI, auto-verified)",
                    "2️⃣ Your Source Code arrives automatically in 2–3 minutes",
                    "3️⃣ Tap 'Setup' for the setup video guide", "", "🔒 Secure payment • 💬 Support always available"]
                send(uid, "\n".join(lines), [[(f"📲 Pay ₹{price} (UPI)", f"upi:{v}")]] + ffc.media_rows(v) + tournament_catalog.setup_row()
                     + [[("💬 Support", SUPPORT)], back(f"cat:{cat}")])
                continue
            bots, glory, dur = pkg_info(name, note)
            lines = [f"📦 {name.upper()}", LINE]
            if bots:
                lines += [f"🤖 Bots: {bots}", f"🏆 Glory: {glory}"]
            if dur:
                lines.append(f"⏱ Duration: {dur}")
            if note and not (dur and re.fullmatch(r"\s*\d+\s*hrs?\s*Glory\s*", note, re.I)):
                lines.append(f"📝 {note}")
            lines += [f"💰 Price: ₹{price}", LINE,
                      "✅ How does ordering work?",
                      "1️⃣ Pay by UPI (ZapUPI, auto-verified)",
                      "2️⃣ Submit Guild UID → Guild Name → Level",
                      "3️⃣ The admin processes your order",
                      "", "🔒 Secure payment • 💬 Support always available"]
            send(uid, "\n".join(lines),
                 [[(f"📲 Pay ₹{price} (UPI)", f"upi:{v}")], [("▶️ Watch Video", f"video:p{v}")]] + ffc.media_rows(v)
                 + [[("💬 Support", SUPPORT)], back(f"cat:{cat}")])
    elif k == "upi":
        for (price,) in q("SELECT price FROM prods WHERE id=? AND active=1", v):
            pay_online(uid, int(v), price)
    elif k == "uid":
        ask_uid(uid)
    elif k == "video":
        t = v if re.fullmatch(r"[cp]\d+", v) else "g"
        parent = "home" if t == "g" else (f"cat:{t[1:]}" if t[0] == "c" else f"prod:{t[1:]}")
        play(uid, video_for(t), [back(parent)], nav=data, target=t)
    elif k == "me":
        joined = q("SELECT joined FROM users WHERE id=?", uid)[0][0]
        n = q("SELECT COUNT(*) FROM orders WHERE uid=?", uid)[0][0]
        name = user.get("first_name", "-")
        uname = "@" + user["username"] if user.get("username") else "-"
        send(uid, f"👤 YOUR PROFILE\n{LINE}\n📛 Name: {name}\n🔗 Username: {uname}\n🆔 User ID: {uid}\n📅 Member Since: {joined}\n🛒 Total Orders: {n}",
             [[("📜 History", "history"), ("🛒 Shop", "shop")], back("home")])
    elif k == "history":
        send(uid, f"📜 HISTORY\n{LINE}\nWhat would you like to see?", [[("📦 Order History", "orders")], [("🧾 Transaction History", "txns")], back("home")])
    elif k == "orders":
        rows = q("SELECT o.id,p.name,o.amt,o.step,o.guild_uid,o.guild_name,o.guild_level,o.at FROM orders o JOIN prods p ON p.id=o.prod WHERE o.uid=? ORDER BY o.id DESC LIMIT 10", uid)
        lines = []
        for i, n, a, st, g, gn, gl, t in rows:
            if st == "done":
                det = " | ".join(x for x in (f"🏰 {g}" if g else "", f"📛 {gn}" if gn else "", f"📊 Lv {gl}" if gl else "") if x) or "✅ Complete"
            else:
                det = "⏳ Guild details pending"
            lines.append(f"#{i} {n} ₹{a}\n   {det} ({t} UTC)")
        send(uid, f"📦 ORDER HISTORY\n{LINE}\n" + ("\n\n".join(lines) or "No orders yet."), [back("history")])
    elif k == "txns":
        rows = q("SELECT id,amt,status FROM pays WHERE uid=? ORDER BY id DESC LIMIT 10", uid)
        send(uid, f"🧾 TRANSACTIONS\n{LINE}\n" + ("\n".join(f"#{i} ₹{a} - {STATUS.get(st, st)}" for i, a, st in rows) or "No transactions yet."), [back("history")])
    elif k == "check" and q("SELECT 1 FROM pays WHERE utr=? AND uid=?", v, uid):
        # manual fallback: the background watcher normally has verified the payment already
        try:
            check(v)
        except Exception as e:
            print("manual check error:", e)
            CTX.toast = "⚠️ Could not reach the payment server.\nPlease try again in a few seconds."
            return
        with PAID_LOCK:  # wait here if the watcher is still finishing this payment
            st = q("SELECT status FROM pays WHERE utr=?", v)[0][0]
        if getattr(CTX, "mid", None):  # check() did not redraw this screen
            if st == "pending":
                # a popup, so the payment screen (with the Pay button) stays exactly as it is
                CTX.toast = "⏳ Payment not received yet.\nFinish the UPI payment. This screen updates by itself once it is verified."
            elif st == "failed":
                send(uid, "❌ Payment failed.\nPlease try again.", [[("🛒 Shop", "shop")], HOME])
            elif pending_order(uid):
                ask_uid(uid)
            else:
                send(uid, "✅ Your payment was successful and the order is complete.", [[("📜 History", "history")], HOME])


# ───────────────────────── admin panel (/admin) ─────────────────────────

def admin_home(uid):
    send(uid, f"🛠 ADMIN PANEL\n{LINE}\nChoose an option below. Everything works with buttons, no commands to remember.", [
        [("📂 Categories", "a:cats")],
        [("📦 Packages & Prices", "a:pcats")],
        [("▶️ Common Watch Video", "a:vid:g")],
        [("🎥 Setup Video Group", "a:setup")],
        [("📅 Bookings", "bkg:a:list")],
        back("home")])


def ask(uid, text, **state):
    """Ask the admin a question on the pressed message; the typed answer edits this same message."""
    STATE.clear()
    STATE.update(state)
    STATE["mid"] = send(uid, text, CANCEL)


def admin_button(uid, v):
    a, _, x = v.partition(":")
    ok_x = x.isdigit()
    cur = getattr(CTX, "mid", None)
    if ffc.admin_callback(uid, v):  # 📷 Photo / 🎬 Video / ⏱ Minutes of an FF TURNAMENT catagory package
        STATE.clear()
        return
    if a in ("home", "cancel"):
        STATE.clear()
        admin_home(uid)
    elif a in ("cats", "pcats"):
        STATE.clear()
        rows = q("SELECT c.id,c.name,(SELECT COUNT(*) FROM prods p WHERE p.cat=c.id AND p.active=1) FROM cats c ORDER BY c.id")
        nxt = "cat" if a == "cats" else "pks"
        kb = [[(f"{n} ({k})", f"a:{nxt}:{i}")] for i, n, k in rows]
        if a == "cats":
            kb.append([("➕ New Category", "a:catadd")])
        title = "📂 Choose a category" if a == "cats" else "📦 Packages of which category?"
        send(uid, title if rows else "There are no categories yet.", kb + [back("a:home")])
    elif a == "cat" and ok_x:
        r = q("SELECT name FROM cats WHERE id=?", x)
        if not r:
            send(uid, "Category not found.", [back("a:cats")])
            return
        n = q("SELECT COUNT(*) FROM prods WHERE cat=? AND active=1", x)[0][0]
        send(uid, f"📂 {r[0][0]}\n📦 Packages: {n}\n▶️ Video: {vstat(own_video('c' + x))}", [
            [("✏️ Rename", f"a:catren:{x}"), ("▶️ Video", f"a:vid:c{x}")],
            [("📦 Packages", f"a:pks:{x}"), ("➕ Add Package", f"a:pkadd:{x}")],
            [("🗑 Delete Category", f"a:catdel:{x}", "danger")],
            back("a:cats")])
    elif a == "catadd":
        ask(uid, "✏️ Send the name of the new category:", act="catadd")
    elif a == "catren" and ok_x:
        ask(uid, "✏️ Send the new name of the category:", act="catren", id=x)
    elif a == "catdel" and ok_x:
        r = q("SELECT name FROM cats WHERE id=?", x)
        if r:
            send(uid, f"⚠️ Delete the category '{r[0][0]}' and all its packages?\n(Past order history stays safe.)",
                 [[("✅ Yes, Delete", f"a:catdelok:{x}", "danger")], [("❌ No", f"bk:a:cat:{x}", "primary")]])
    elif a == "catdelok" and ok_x:
        qn("UPDATE prods SET active=0 WHERE cat=?", x)
        qn("DELETE FROM cats WHERE id=?", x)
        nav_forget(uid, cur, f"a:cat:{x}")
        send(uid, "🗑 Category deleted.", [back("a:cats")])
    elif a == "pks" and ok_x:
        c = q("SELECT name FROM cats WHERE id=?", x)
        rows = q(f"SELECT id,name,price FROM prods WHERE cat=? AND active=1 ORDER BY {'id' if ffc.is_ff_category(int(x)) else 'price'}", x)
        send(uid, f"📦 Packages in {c[0][0] if c else '-'}" + ("" if rows else "\n\nThere are no packages yet."),
             [[(f"{n} - ₹{p}", f"a:pk:{i}")] for i, n, p in rows] + [[("➕ Add Package", f"a:pkadd:{x}")], back("a:pcats")])
    elif a == "pk" and ok_x:
        r = q("SELECT name,price,note,cat,file FROM prods WHERE id=? AND active=1", x)
        if not r:
            send(uid, "Package not found.", [back("a:pcats")])
            return
        n, p, note, c, f = r[0]
        text = f"📦 {n}\n💰 Price: ₹{p}\n📝 Note: {note or '-'}\n📥 Source file: {'✅ attached' if f else '❌ none'}\n▶️ Video: {vstat(own_video('p' + x))}"
        rows = [
            [("✏️ Name", f"a:pkname:{x}"), ("💰 Price", f"a:pkprice:{x}")],
            [("📝 Note", f"a:pknote:{x}"), ("▶️ Video", f"a:vid:p{x}")],
            [("📎 Source File", f"a:pkfile:{x}")] + ([("🗑 Remove File", f"a:pkfileclr:{x}", "danger")] if f else []),
            [("🗑 Delete Package", f"a:pkdel:{x}", "danger")],
            back(f"a:pks:{c}")]
        if ffc.is_ff_product(x):  # only the FF TURNAMENT catagory category has photos/videos/auto-delete
            text += "\n" + ffc.package_card_text(x)
            rows = ffc.package_edit_rows(x)
        send(uid, text, rows)
    elif a == "pkadd" and ok_x:
        ask(uid, "📦 Send the name of the new package:", act="pkadd", step="name", cat=x)
    elif a == "pkname" and ok_x:
        ask(uid, "✏️ Send the new name of the package:", act="pkname", id=x)
    elif a == "pkprice" and ok_x:
        ask(uid, "💰 Send the new price (₹) — numbers only:", act="pkprice", id=x)
    elif a == "pknote" and ok_x:
        ask(uid, "📝 Send the new note (for example '10 hrs Glory'). Send - to remove the note:", act="pknote", id=x)
    elif a == "pkdel" and ok_x:
        r = q("SELECT name FROM prods WHERE id=?", x)
        if r:
            send(uid, f"⚠️ Delete the package '{r[0][0]}'?",
                 [[("✅ Yes, Delete", f"a:pkdelok:{x}", "danger")], [("❌ No", f"bk:a:pk:{x}", "primary")]])
    elif a == "pkdelok" and ok_x:
        r = q("SELECT cat FROM prods WHERE id=?", x)
        qn("UPDATE prods SET active=0 WHERE id=?", x)
        nav_forget(uid, cur, f"a:pk:{x}")
        send(uid, "🗑 Package deleted.", [back(f"a:pks:{r[0][0] if r else 0}")])
    elif a == "setup":
        STATE.clear()
        link = tournament_catalog.get_setup_link()
        send(uid, f"🎥 SETUP VIDEO GROUP\n{LINE}\nNow: {link or '❌ Not set'}\n\n"
                  "Buyers of Source Code products get a 'Setup' button under their delivery that opens this group.",
             [[("✏️ Set / Change Link", "a:setupset")]] + ([[("🗑 Remove", "a:setupclr", "danger")]] if link else []) + [back("a:home")])
    elif a == "setupset":
        ask(uid, "🎥 Send the setup video group link (https://t.me/... or @username):", act="setup")
    elif a == "setupclr":
        tournament_catalog.set_setup_link(None)
        admin_button(uid, "setup")
    elif a == "pkfile" and ok_x:
        r = q("SELECT name FROM prods WHERE id=?", x)
        if r and pkg_info(r[0][0], None)[0]:
            send(uid, "⚠️ Guild Glory packages cannot have a Source Code file.", [back(f"a:pk:{x}")])
        else:
            ask(uid, "📎 Send the Source Code as a FILE (attach it as a document):", act="pkfile", id=x)
    elif a == "pkfileclr" and ok_x:
        qn("UPDATE prods SET file=NULL WHERE id=?", x)
        admin_button(uid, f"pk:{x}")
    elif a in ("vid", "vset", "vclr", "vprev") and re.fullmatch(r"g|[cp]\d+", x):
        parent = "a:home" if x == "g" else (f"a:cat:{x[1:]}" if x[0] == "c" else f"a:pk:{x[1:]}")
        if a == "vid":
            STATE.clear()
            hint = "\n\nThe video is shown in this order: Package → Category → Common." if x == "g" else ""
            send(uid, f"▶️ Watch Video\n🎯 {target_name(x)}\nNow: {vstat(own_video(x))}{hint}", [
                [("📤 Set Video / Link", f"a:vset:{x}")],
                [("👁 Preview", f"a:vprev:{x}"), ("🗑 Remove", f"a:vclr:{x}", "danger")],
                back(parent)])
        elif a == "vset":
            ask(uid, "🎬 Send a video (or forward one), or paste a video link starting with https://", act="video", t=x)
        elif a == "vclr":
            set_video(x, None)
            admin_button(uid, f"vid:{x}")
        else:
            play(uid, own_video(x), [back(f"a:vid:{x}")], nav=f"a:vprev:{x}")


def admin_input(uid, m):
    act, text, mid = STATE["act"], m.get("text", "").strip(), STATE.get("mid")
    media = media_video(m)
    if not media and act != "pkfile":
        drop(m)  # keep the chat clean: the answer is shown on the question message

    def reply(msg, kb):
        show(uid, mid, msg, kb)

    if act == "pkfile":
        doc = m.get("document")
        if not doc:
            reply("❌ Please send the Source Code as a file (document), not as text or a photo.", CANCEL)
            return
        pid = STATE["id"]
        STATE.clear()
        qn("UPDATE prods SET file=? WHERE id=?", doc["file_id"], pid)
        reply(f"✅ Source file attached ({doc.get('file_name', 'file')}).\nBuyers of this package now get it automatically "
              f"{tournament_catalog.DELIVERY_DELAY} seconds after payment verification.", [[("📦 Package", f"a:pk:{pid}", "primary")], back("a:pcats")])
        return

    if act == "video":
        val = media or (text if re.fullmatch(r"https?://\S+", text) else None)
        if not val:
            reply("❌ Send one video (or forward it), or paste a link starting with https://", CANCEL)
            return
        t = STATE["t"]
        STATE.clear()
        if set_video(t, val):
            reply(f"✅ Video saved.\n🎯 {target_name(t)}", [[("▶️ Video Menu", f"a:vid:{t}")], back("a:home")])
        else:
            reply("❌ Category or package not found.", [back("a:home")])
        return
    if not text:
        reply("❌ Please reply with text.", CANCEL)
        return
    if act == "setup":
        link = tournament_catalog.parse_setup_link(text)
        if not link:
            reply("❌ That is not a Telegram link. Send https://t.me/... or @username:", CANCEL)
            return
        STATE.clear()
        tournament_catalog.set_setup_link(link)
        reply(f"✅ Setup video group saved:\n{link}", [[("🎥 Setup Group", "a:setup", "primary")], back("a:home")])
    elif act == "catadd":
        n = qn("INSERT OR IGNORE INTO cats(name) VALUES(?)", text)
        STATE.clear()
        reply("✅ Category added." if n else "⚠️ This category already exists.", [[("📂 Categories", "a:cats", "primary")], back("a:home")])
    elif act == "catren":
        try:
            n = qn("UPDATE cats SET name=? WHERE id=?", text, STATE["id"])
        except sqlite3.IntegrityError:
            reply("⚠️ This name belongs to another category. Send a different name:", CANCEL)
            return
        cid = STATE["id"]
        STATE.clear()
        reply("✅ Name changed." if n else "Category not found.", [[("📂 Category", f"a:cat:{cid}", "primary")], back("a:cats")])
    elif act == "pkadd":
        step = STATE["step"]
        if step == "name":
            STATE.update(name=text, step="price")
            reply("💰 Send the price (₹) — numbers only:", CANCEL)
        elif step == "price":
            if not (text.isascii() and text.isdecimal() and int(text) > 0):
                reply("❌ Send the price as a number only (for example 150):", CANCEL)
                return
            STATE.update(price=int(text), step="note")
            reply("📝 Send a note (for example '10 hrs Glory'). Send - to skip:", CANCEL)
        else:
            pid = qi("INSERT INTO prods(cat,name,price,note) VALUES(?,?,?,?)", STATE["cat"], STATE["name"], STATE["price"], None if text == "-" else text)
            cat = STATE["cat"]
            STATE.clear()
            reply(f"✅ Package added (ID {pid}).", [[("📦 View Package", f"a:pk:{pid}")], back(f"a:pks:{cat}")])
    elif act in ("pkname", "pkprice", "pknote"):
        pid = STATE["id"]
        if act == "pkname":
            qn("UPDATE prods SET name=? WHERE id=?", text, pid)
        elif act == "pkprice":
            if not (text.isascii() and text.isdecimal() and int(text) > 0):
                reply("❌ Send the price as a number only (for example 150):", CANCEL)
                return
            qn("UPDATE prods SET price=? WHERE id=?", int(text), pid)
        else:
            qn("UPDATE prods SET note=? WHERE id=?", None if text == "-" else text, pid)
        STATE.clear()
        reply("✅ Updated.", [[("📦 Package", f"a:pk:{pid}", "primary")], back("a:pcats")])


def parse_video_arg(arg):
    """'/video c3 <link>' or '/video p12 <link>' or '/video <link>' -> (target, rest)."""
    t = arg.split(None, 1)
    if t and re.fullmatch(r"[cp]\d+", t[0].lower()):
        return t[0].lower(), (t[1].strip() if len(t) > 1 else "")
    return "g", arg.strip()


VIDEO_HELP = ("▶️ Ways to set a video:\n"
              "• /video <link> — common tutorial\n"
              "• Send or forward a video with /video as its caption\n"
              "• For a category: /video c<ID> <link> or caption /video c<ID>\n"
              "• For a package: /video p<ID> <link> or caption /video p<ID>\n\n"
              "Or set it with buttons from /admin.")


def admin_save_video(uid, t, val):
    if set_video(t, val):
        send(uid, f"✅ Video saved.\n🎯 {target_name(t)}", [[("🛠 Admin Panel", "a:home", "primary")]])
    else:
        send(uid, "❌ Category or package not found. Check the ID.")


# ───────────────────────── messages ─────────────────────────

def on_message(uid, m):
    text = m.get("text", "")
    cmd, _, arg = text.partition(" ")
    ccmd, _, carg = m.get("caption", "").partition(" ")
    cmd, ccmd = cmd.split("@")[0], ccmd.split("@")[0]  # /admin@YourBot works too
    admin = uid == ADMIN
    if admin and ffc.admin_message(uid, m):  # media/duration step, /permanent, /unpermanent, /permanents
        return
    if cmd == "/start":
        if admin:
            STATE.clear()
        menu(uid)
    elif admin and cmd == "/admin":
        STATE.clear()
        admin_home(uid)
    elif admin and cmd == "/cancel":
        mid = STATE.get("mid")
        STATE.clear()
        drop(m)
        show(uid, mid, "Cancelled.", [[("🛠 Admin Panel", "a:home", "primary")]])
    elif admin and cmd == "/grouptest":
        if not GROUP:
            send(uid, "⚠️ The group is not set. Add GROUP_CHAT_ID to .botenv (send /chatid inside the group to get the ID).")
        else:
            try:
                send(GROUP, "✅ Test: the group connection of the Zentrix Shop bot works.", new=True)
                send(uid, f"✅ Test message sent to the group ({GROUP}).")
            except Exception as e:
                send(uid, f"❌ Could not send a message to the group:\n{str(e)[:300]}")
    elif admin and ccmd == "/video":
        val = media_video(m)
        if val:
            admin_save_video(uid, parse_video_arg(carg)[0], val)
        else:
            send(uid, VIDEO_HELP)
    elif admin and cmd == "/video":
        t, link = parse_video_arg(arg)
        if re.fullmatch(r"https?://\S+", link):
            admin_save_video(uid, t, link)
        else:
            send(uid, VIDEO_HELP)
    elif admin and STATE and not text.startswith("/"):
        admin_input(uid, m)
    elif admin and cmd == "/addcat" and arg:
        q("INSERT OR IGNORE INTO cats(name) VALUES(?)", arg.strip())
        send(uid, "Category added")
    elif admin and cmd == "/cats":
        send(uid, "\n".join(f"{i}: {n}" for i, n in q("SELECT id,name FROM cats")) or "Empty")
    elif admin and cmd == "/addprod" and arg:
        # /addprod CategoryID | Name | Price | optional note
        try:
            parts = [x.strip() for x in arg.split("|")]
            assert len(parts) in (3, 4) and int(parts[2]) > 0 and q("SELECT 1 FROM cats WHERE id=?", int(parts[0]))
            q("INSERT INTO prods(cat,name,price,note) VALUES(?,?,?,?)", int(parts[0]), parts[1], int(parts[2]), parts[3] if len(parts) == 4 and parts[3] else None)
            send(uid, "Product added")
        except (ValueError, AssertionError):
            send(uid, "Format: /addprod CategoryID | Name | Price | Note (optional)\n\nOr add it with buttons from /admin.")
    elif admin and cmd == "/setprice" and arg:
        try:
            pid, price = arg.split()
            assert int(price) > 0
            n = qn("UPDATE prods SET price=? WHERE id=?", int(price), int(pid))
            send(uid, "Price updated" if n else "Product not found")
        except (ValueError, AssertionError):
            send(uid, "Format: /setprice ProductID Price")
    elif admin and cmd == "/products":
        send(uid, "\n".join(f"{i}: {n} ₹{p}" for i, n, p in q("SELECT id,name,price FROM prods WHERE active=1")) or "Empty")
    elif admin and cmd == "/del" and arg:
        q("UPDATE prods SET active=0 WHERE id=?", arg.strip())
        send(uid, "Product removed")
    elif admin and "document" in m:
        try:
            cat, name, price = [x.strip() for x in m.get("caption", "").split("|")]
            assert int(price) > 0 and q("SELECT 1 FROM cats WHERE id=?", int(cat))
            q("INSERT INTO prods(cat,name,price,file) VALUES(?,?,?,?)", int(cat), name, int(price), m["document"]["file_id"])
            send(uid, "Product added")
        except (ValueError, AssertionError):
            send(uid, "Caption format: CategoryID | Name | Price")
    elif not text.startswith("/") and pending_order(uid):
        # the user's message is the Guild UID / Guild Name / Guild Level of the current step
        flow_text(uid, m)
    else:
        menu(uid)


# ───────────────────────── one Telegram update ─────────────────────────

def handle_update(u):
    """Handle one update from getUpdates (called by the main loop in bot.py)."""
    CTX.chat = CTX.mid = CTX.toast = None
    cb = u.get("callback_query")
    answered = False
    try:
        m = cb["message"] if cb else u.get("message")
        if not m:
            return
        if m["chat"]["type"] != "private":
            # in the group the admin can send /chatid to get the id for GROUP_CHAT_ID
            if not cb and m.get("from", {}).get("id") == ADMIN and (m.get("text") or "").split("@")[0].strip() == "/chatid":
                cid = m["chat"]["id"]
                send(cid, f"🆔 This chat's ID: {cid}\n\nAdd this to .botenv:\nGROUP_CHAT_ID={cid}", new=True)
            return
        uid = cb["from"]["id"] if cb else m["from"]["id"]
        q("INSERT OR IGNORE INTO users(id,joined) VALUES(?,date('now'))", uid)
        if cb:
            # payment check answers AFTER the check so a "not paid yet" popup can be shown
            if not cb["data"].startswith("check:"):
                answered = True
                try:
                    api("answerCallbackQuery", callback_query_id=cb["id"])
                except Exception as e:
                    print("old button:", e)
            CTX.chat, CTX.mid = uid, m["message_id"]
            on_button(uid, cb["data"], cb["from"])
        else:
            on_message(uid, m)
    except Exception as e:
        print("update error:", e)
    finally:
        if cb and not answered:
            try:
                extra = {"text": CTX.toast[:200], "show_alert": True} if CTX.toast else {}
                api("answerCallbackQuery", callback_query_id=cb["id"], **extra)
            except Exception as e:
                print("answer error:", e)
        CTX.chat = CTX.mid = CTX.toast = None
