"""guild_glory_Bot.py - everything specific to Guild Glory orders.

Contains: package labels (4-52 Bots), and the post-payment flow
Guild UID -> Guild Name -> Guild Level -> order summary (admin + GROUP_CHAT_ID).
The categories/packages themselves are seeded in core.py (PACKAGES). Behaviour is unchanged from the
old ui_admin.py; this is only a move so each product line has its own module.
"""
import re

from core import CTX, HOME, LINE, SUPPORT, drop, notify, q, qi, qn, send, show


# ───────────────────────── package labels & copy helpers ─────────────────────────

def pkg_info(name, note):
    """(bots, glory text, duration like '10h') read from a package name and note."""
    m = re.match(r"\s*(\d+)\s*Bots?\b", name or "", re.I)
    bots = int(m.group(1)) if m else None
    g = re.search(r"\(([\d,]+)\s*Glory\)", name or "", re.I)
    glory = g.group(1) if g else (f"{bots * 1000:,}" if bots else None)
    d = re.search(r"(\d+)\s*h", note or "", re.I)
    return bots, glory, (d.group(1) + "h" if d else None)


def pkg_label(name, price, note):
    bots, _, dur = pkg_info(name, note)
    if bots:
        return f"🤖 {bots} Bots" + (f" • {dur}" if dur else "") + f" • ₹{price}"
    return f"📦 {name} • ₹{price}"


def dedupe(rows):
    """Packages with the same name are shown once (the cheapest, since rows are sorted by price)."""
    seen, out = set(), []
    for r in rows:
        key = r[1].strip().lower()
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


# ───────────────────────── post-payment flow: Guild UID → Name → Level ─────────────────────────

ORDER_KEYS = ("id", "uid", "name", "amt", "step", "draft", "g_uid", "g_name", "g_level", "mid", "pay")


def get_order(oid, uid=None):
    sql = ("SELECT o.id,o.uid,p.name,o.amt,o.step,o.draft,o.guild_uid,o.guild_name,o.guild_level,o.mid,o.pay "
           "FROM orders o JOIN prods p ON p.id=o.prod WHERE o.id=?")
    args = [oid]
    if uid is not None:
        sql += " AND o.uid=?"
        args.append(uid)
    r = q(sql, *args)
    return dict(zip(ORDER_KEYS, r[0])) if r else None


def pending_order(uid):
    """Id of the oldest paid order of this user whose Guild details are not complete yet."""
    r = q("SELECT id FROM orders WHERE uid=? AND step IN ('uid','name','level') ORDER BY id LIMIT 1", uid)
    return r[0][0] if r else None


def flow_show(oid, error="", mid_hint=None):
    """Draw the current step of an order on ONE message (edited in place)."""
    o = get_order(oid)
    step, draft = o["step"], o["draft"]
    head = f"📦 Order #{oid}: {o['name']} (₹{o['amt']})\n✅ Payment successful!\n"
    done = ""
    if step in ("name", "level") and o["g_uid"]:
        done += f"🆔 Guild UID: {o['g_uid']} ✔\n"
    if step == "level" and o["g_name"]:
        done += f"📛 Guild Name: {o['g_name']} ✔\n"
    if step == "uid":
        if draft:
            text = (f"🆔 STEP 1/3 — GUILD UID\n{LINE}\n{head}\nYour Guild UID:\n\n🆔 {draft}\n\n"
                    "Is this correct? Tap 'Select'. If not, just send the UID again.")
            kb = [[("✅ Select", f"f:{oid}:ok"), ("✏️ Send Again", f"f:{oid}:re", "primary")]]
        else:
            text = (f"🆔 STEP 1/3 — GUILD UID\n{LINE}\n{head}\n"
                    "1️⃣ Open Free Fire and copy your Guild UID.\n"
                    "2️⃣ Long-press in the message box here, paste it, and tap Send.\n\n"
                    "🔢 Numbers only (5 to 15 digits).\n\n"
                    "Next: Step 2 → Guild Name, Step 3 → Guild Level.")
            kb = [[("💬 Support", SUPPORT)]]
    elif step == "name":
        if draft:
            text = (f"📛 STEP 2/3 — GUILD NAME\n{LINE}\n{head}{done}\nYour Guild Name:\n\n📛 {draft}\n\n"
                    "Is this correct? Tap 'Select'. If not, just send the name again.")
            kb = [[("✅ Select", f"f:{oid}:ok"), ("✏️ Send Again", f"f:{oid}:re", "primary")],
                  [("🔙 Back", f"f:{oid}:back", "primary")]]
        else:
            text = (f"📛 STEP 2/3 — GUILD NAME\n{LINE}\n{head}{done}\n"
                    "Copy your Guild's name from the game, paste (or type) it here and tap Send.\n\n"
                    "✍️ 2 to 30 characters.")
            kb = [[("🔙 Back", f"f:{oid}:back", "primary")]]
    else:
        text = (f"📊 STEP 3/3 — GUILD LEVEL\n{LINE}\n{head}{done}\n"
                "Choose your Guild Level (1 to 7), or type the number and send it.")
        kb = [[(str(i), f"f:{oid}:lvl:{i}") for i in (1, 2, 3, 4)],
              [(str(i), f"f:{oid}:lvl:{i}") for i in (5, 6, 7)],
              [("🔙 Back", f"f:{oid}:back", "primary")]]
    if error:
        text = error + "\n\n" + text
    mid = show(o["uid"], mid_hint or o["mid"], text, kb)
    if mid != o["mid"]:
        qn("UPDATE orders SET mid=? WHERE id=?", mid, oid)


def summary(o, uname):
    ref = f" (Ref: {o['pay']})" if o["pay"] else ""
    return (f"🆕 NEW GUILD GLORY ORDER\n{LINE}\n"
            f"🧾 Order ID: #{o['id']}\n📦 Package: {o['name']}\n💰 Price: ₹{o['amt']}\n"
            f"💳 Payment: ✅ Paid (UPI){ref}\n"
            f"🏰 Guild UID: {o['g_uid']}\n📛 Guild Name: {o['g_name']}\n📊 Guild Level: {o['g_level']}\n"
            f"👤 User: {o['uid']} ({uname})")


def finish_order(o, level, frm, mid_hint=None):
    oid, uid = o["id"], o["uid"]
    if not qn("UPDATE orders SET guild_level=?, step='done', draft=NULL WHERE id=? AND step='level'", level, oid):
        flow_show(oid, mid_hint=mid_hint)
        return
    o = get_order(oid)
    uname = "@" + frm["username"] if frm.get("username") else "-"
    notify(summary(o, uname), oid)
    show(uid, mid_hint or o["mid"],
         f"🎉 ORDER #{oid} COMPLETE!\n{LINE}\n📦 {o['name']} (₹{o['amt']})\n"
         f"🆔 Guild UID: {o['g_uid']}\n📛 Guild Name: {o['g_name']}\n📊 Guild Level: {o['g_level']}\n\n"
         "✅ Your details have been sent to the admin. The admin will process your order shortly.\nThank you! 🙏",
         [[("🛒 Shop More", "shop")], [("💬 Support", SUPPORT)], HOME])
    nxt = pending_order(uid)
    if nxt:
        flow_show(nxt)  # the next paid order starts its steps


def flow_text(uid, m):
    """The user typed something while an order is waiting for Guild details."""
    oid = pending_order(uid)
    o = get_order(oid)
    text = " ".join((m.get("text") or "").split())
    step, err = o["step"], ""
    drop(m)
    if not text:
        err = "❌ Please send a text message only."
    elif step == "uid":
        v = text.replace(" ", "")
        if v.isascii() and v.isdecimal() and 5 <= len(v) <= 15:
            qn("UPDATE orders SET draft=? WHERE id=? AND step='uid'", v, oid)
        else:
            err = f"❌ '{text[:20]}' is not a valid Guild UID. Send numbers only (5 to 15 digits)."
    elif step == "name":
        if 2 <= len(text) <= 30:
            qn("UPDATE orders SET draft=? WHERE id=? AND step='name'", text, oid)
        else:
            err = f"❌ Your Guild Name is {len(text)} characters long. It must be 2 to 30 characters."
    else:
        mm = re.fullmatch(r"(?:lv|lvl|level)?\s*([1-7])", text.lower())
        if mm:
            finish_order(o, int(mm.group(1)), m["from"])
            return
        err = f"❌ '{text[:20]}' is not a valid level. Send a number from 1 to 7 or tap a button."
    flow_show(oid, error=err)


def flow_button(uid, v, frm):
    parts = v.split(":")
    try:
        oid, act = int(parts[0]), parts[1]
    except (ValueError, IndexError):
        return
    hint = getattr(CTX, "mid", None)  # the pressed message becomes the step screen
    o = get_order(oid, uid)
    if not o:
        send(uid, "Order not found.", [HOME])
        return
    step = o["step"]
    if step == "done":
        send(uid, f"✅ Order #{oid} is already complete.", [[("🛒 Shop", "shop")], HOME])
    elif act == "ok" and step in ("uid", "name") and o["draft"]:
        if step == "uid":
            qn("UPDATE orders SET guild_uid=?, draft=NULL, step='name' WHERE id=? AND step='uid'", o["draft"], oid)
        else:
            qn("UPDATE orders SET guild_name=?, draft=NULL, step='level' WHERE id=? AND step='name'", o["draft"], oid)
        flow_show(oid, mid_hint=hint)
    elif act == "re" and step in ("uid", "name"):
        qn("UPDATE orders SET draft=NULL WHERE id=?", oid)
        flow_show(oid, mid_hint=hint)
    elif act == "back" and step in ("name", "level"):
        qn("UPDATE orders SET draft=NULL, step=? WHERE id=?", "uid" if step == "name" else "name", oid)
        flow_show(oid, mid_hint=hint)
    elif act == "lvl" and step == "level" and len(parts) > 2 and parts[2] in list("1234567"):
        finish_order(o, int(parts[2]), frm, mid_hint=hint)
    else:
        flow_show(oid, mid_hint=hint)  # "show" or an old button: just redraw the current step


def ask_uid(uid):
    p = pending_order(uid)
    if p:
        flow_show(p, mid_hint=getattr(CTX, "mid", None))
    else:
        send(uid, "None of your orders is waiting for Guild details.", [HOME])


def start_guild_order(uid, pid, amt, utr=None, pmid=None):
    """Payment confirmed for a Guild Glory package: turn the payment screen into step 1 (Guild UID)."""
    oid = qi("INSERT INTO orders(uid,prod,amt,method,step,pay,mid) VALUES(?,?,?,?,'uid',?,?)", uid, pid, amt, "upi", utr, pmid)
    first = pending_order(uid)
    if first != oid:
        # an older paid order is still being filled: finish that one first
        mid = show(uid, pmid, f"✅ Payment successful! (Order #{oid})\n\n"
                              f"Please finish the Guild details of Order #{first} first. This order will start right after that.",
                   [[("🆔 Enter Guild Details", f"f:{first}:show")]])
        qn("UPDATE orders SET mid=? WHERE id=?", mid, oid)
        return
    flow_show(oid)
