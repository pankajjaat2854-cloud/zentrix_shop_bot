"""turnament_catagory.py - the category "FF TURNAMENT catagory": 5 sets of products + free photo/video preview.

Scope
  Everything here applies ONLY to products of the category named FF_CAT ("FF TURNAMENT catagory", case-insensitive,
  see core.py; the older name "FF TURNAMENT app" still works). Other categories behave exactly as before.

Products (created once by seed_products(), called from tournament_catalog.seed())
  Zot1 user, Zot1 admin, Zot1 rules, Zot2 user, Zot2 admin, Zot2 rules ... up to Zot5 (15 products).
  Each product holds ONE file (File 1) or TWO files (File 1 + File 2): the admin attaches them in the Admin Panel.
  Until File 1 and a price are set the buyer sees "Coming soon" instead of a Pay button, so nobody can pay for an
  empty product. After payment both files are delivered automatically.

What it does
  * Admin -> package (FF category only) -> green buttons:
      📷 Photo   : send photos one after another (unlimited) until Done      -> table prod_photos
      🎬 Video   : send videos (or video files) one after another until Done -> table prod_videos
      ⏱ Minutes  : auto-delete time:  30s, 20m, 40m, 1h (a plain number = minutes), 0 = off for this package,
                   - = use the default, "default 5m" = default for every FF package.
  * Buyers see "📷 Photos (N)" and "🎬 Videos (M)" buttons on the package screen. Viewing is FREE and UNLIMITED:
    there is no view counter and no lock, the buttons can be pressed again and again.
  * Every photo/video message sent that way is queued in media_deletes (due = now + seconds) and removed by the
    cleanup worker() with Telegram deleteMessage, even if the user is inactive or the bot was restarted.
  * Users marked permanent (/permanent <user id>, /unpermanent <user id>, /permanents) are never auto-deleted;
    they can still view the media as often as they like.

Hooks used by ui_admin.py: media_rows, user_callback, package_edit_rows, package_card_text, admin_callback,
admin_message, cancel, track_media, mark_closed. bot.py starts the cleanup with start_worker().
"""
import threading, time

from core import (ADMIN, CTX, FF_CAT, LINE, api, back, drop, format_duration, get_default_auto_delete, is_ff_category, is_ff_product,
                  own_auto_delete, parse_duration, purge_media_deletes, q, qn, run_media_deletes, schedule_delete,
                  send, set_auto_delete, set_default_auto_delete, set_permanent_user, show, timer_for, track_media)

PENDING = {}   # admin id -> {"act": "photo"|"video"|"minutes"|"file2", "pid": int, "mid": message id of the screen}

FF_SETS = 5
FF_ROLES = ("user", "admin", "rules")
FF_PRODUCTS = [f"Zot{n} {role}" for n in range(1, FF_SETS + 1) for role in FF_ROLES]


def seed_products():
    """Create the category (unless an FF category already exists) and Zot1..Zot5 x user/admin/rules, each only once
    (renaming or deleting one in the Admin Panel sticks). Price 0 + no file = 'Coming soon' until the admin fills them."""
    cid = next((c[0] for c in q("SELECT id FROM cats ORDER BY id") if is_ff_category(c[0])), None)
    if cid is None:
        if q("SELECT 1 FROM settings WHERE k=?", "seeded-ffcat"):
            return
        qn("INSERT OR IGNORE INTO cats(name) VALUES(?)", FF_CAT)
        qn("INSERT OR IGNORE INTO settings(k,v) VALUES(?,'1')", "seeded-ffcat")
        cid = q("SELECT id FROM cats WHERE name=?", FF_CAT)[0][0]
    for name in FF_PRODUCTS:
        key = "seeded-ff:" + name
        if q("SELECT 1 FROM settings WHERE k=?", key):
            continue
        if not q("SELECT 1 FROM prods WHERE cat=? AND name=? AND active=1", cid, name):
            qn("INSERT INTO prods(cat,name,price) VALUES(?,?,0)", cid, name)
        qn("INSERT OR IGNORE INTO settings(k,v) VALUES(?,'1')", key)


def package_label(name, price, file):
    """Button text of an FF package in the buyer's category list."""
    return f"📥 {name} • ₹{price}" if file and price else f"🕓 {name} • Coming soon"


def _pname(pid):
    r = q("SELECT name FROM prods WHERE id=?", pid)
    return r[0][0] if r else "-"


def photo_count(pid):
    return q("SELECT COUNT(*) FROM prod_photos WHERE prod_id=?", int(pid))[0][0]


def video_count(pid):
    return q("SELECT COUNT(*) FROM prod_videos WHERE prod_id=?", int(pid))[0][0]


# ───────────────────────── buyers: free, unlimited preview ─────────────────────────

def media_rows(pid):
    """Button rows for a product screen: '📷 Photos (N)' / '🎬 Videos (M)'. Empty unless the product is in FF_CAT."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return []
    if not is_ff_product(pid):
        return []
    p, v = photo_count(pid), video_count(pid)
    row = ([(f"📷 Photos ({p})", f"ffm:{pid}:p")] if p else []) + ([(f"🎬 Videos ({v})", f"ffm:{pid}:v")] if v else [])
    return [row] if row else []


def _items(pid, kind):
    if kind == "p":
        return [("photo", r[0]) for r in q("SELECT file_id FROM prod_photos WHERE prod_id=? ORDER BY id", pid)]
    return [(r[0] or "video", r[1]) for r in q("SELECT kind,file_id FROM prod_videos WHERE prod_id=? ORDER BY id", pid)]


def _send_group(uid, group, caption):
    cap = {"caption": caption} if caption else {}
    if len(group) == 1:
        k, fid = group[0]
        if k == "photo":
            return [api("sendPhoto", chat_id=uid, photo=fid, **cap)]
        if k == "video":
            return [api("sendVideo", chat_id=uid, video=fid, **cap)]
        return [api("sendDocument", chat_id=uid, document=fid, **cap)]
    media = [{"type": k, "media": fid} for k, fid in group]
    if caption:
        media[0]["caption"] = caption
    return api("sendMediaGroup", chat_id=uid, media=media)


def send_media(uid, pid, kind):
    """Send all photos ('p') or all videos ('v') of an FF package and queue each message for auto-delete.
    There is no limit on how often a user may ask for them. Returns how many messages were sent."""
    items = _items(pid, kind)
    if not items:
        return 0
    secs = timer_for(uid, pid)
    cap = f"{'📷' if kind == 'p' else '🎬'} {_pname(pid)}"
    if secs:
        cap += f"\n⏱ Removed automatically in {format_duration(secs)}. Tap the button again to watch it anytime."
    groups, batch = [], []
    for k, fid in items:
        if k == "doc":                      # a video sent as a file cannot be part of an album
            if batch:
                groups.append(batch)
                batch = []
            groups.append([(k, fid)])
        else:
            batch.append((k, fid))
            if len(batch) == 10:            # Telegram albums hold up to 10 items
                groups.append(batch)
                batch = []
    if batch:
        groups.append(batch)
    sent, first = 0, True
    for g in groups:
        try:
            msgs = _send_group(uid, g, cap if first else None)
        except Exception as e:
            print("FF media send error:", e)
            continue
        first = False
        for m in msgs:
            schedule_delete(uid, m["message_id"], pid)
            sent += 1
    return sent


def user_callback(uid, arg):
    """Buyer pressed '📷 Photos' / '🎬 Videos' (callback data 'ffm:<product id>:<p|v>')."""
    pid, _, kind = arg.partition(":")
    if not pid.isdigit() or kind not in ("p", "v"):
        return
    pid = int(pid)
    if not q("SELECT 1 FROM prods WHERE id=? AND active=1", pid) or not is_ff_product(pid):
        return
    if not send_media(uid, pid, kind):
        CTX.toast = "No media available right now."


def mark_closed(uid, message_id):
    """The buyer closed a video message by hand: nothing is left to delete."""
    if message_id:
        qn("UPDATE media_deletes SET status='done' WHERE uid=? AND message_id=? AND status='pending'", uid, message_id)


# ───────────────────────── admin: package screen, 📷 Photo, 🎬 Video, ⏱ Minutes ─────────────────────────

def package_edit_rows(pid):
    """Full keyboard of the admin package screen of an FF package (green Photo / Video / Minutes buttons)."""
    r = q("SELECT cat,file,file2 FROM prods WHERE id=?", int(pid))
    cat, file, file2 = r[0] if r else (0, None, None)
    return [
        [("✏️ Name", f"a:pkname:{pid}"), ("💰 Price", f"a:pkprice:{pid}")],
        [("📝 Note", f"a:pknote:{pid}"), ("▶️ Video", f"a:vid:p{pid}")],
        [("📷 Photo", f"a:ffphoto:{pid}", "success"), ("🎬 Video", f"a:ffvideo:{pid}", "success")],
        [("⏱ Minutes", f"a:ffmin:{pid}", "success")],
        [("📎 File 1", f"a:pkfile:{pid}")] + ([("🗑 Remove 1", f"a:pkfileclr:{pid}", "danger")] if file else []),
        [("📎 File 2", f"a:ffile2:{pid}")] + ([("🗑 Remove 2", f"a:ffile2clr:{pid}", "danger")] if file2 else []),
        [("🗑 Delete Package", f"a:pkdel:{pid}", "danger")],
        back(f"a:pks:{cat}")]


def package_card_text(pid):
    """Three lines for the admin package card: photo count, video count and auto-delete timer."""
    own, dflt = own_auto_delete(pid), get_default_auto_delete()
    if own is not None:
        timer = f"{format_duration(own)} (this package)"
    else:
        timer = f"{format_duration(dflt)} (default)" if dflt else "off"
    f2 = q("SELECT file2 FROM prods WHERE id=?", int(pid))
    return (f"📎 File 2: {'✅ attached' if f2 and f2[0][0] else '➖ none (optional)'}\n"
            f"📷 Photos: {photo_count(pid)}\n🎬 Videos: {video_count(pid)}\n⏱ Auto-delete: {timer}")


def _draw(uid, error=""):
    st = PENDING.get(uid)
    if not st:
        return
    pid, act = st["pid"], st["act"]
    if act in ("photo", "video"):
        photo = act == "photo"
        n = photo_count(pid) if photo else video_count(pid)
        text = (f"{'📷 PHOTOS' if photo else '🎬 VIDEOS'} — {_pname(pid)}\n{LINE}\nSaved: {n}\n\n"
                f"Send {'photos (as photos, not files)' if photo else 'videos (or video files)'} one after another, no limit. "
                "Each one is saved right away.\nTap Done when you are finished, or send any command.")
        clr = f"a:ffclr{'p' if photo else 'v'}:{pid}"
        rows = [[("✅ Done", f"a:pk:{pid}")]] + ([[(f"🗑 Clear All {'Photos' if photo else 'Videos'}", clr, "danger")]] if n else [])
    elif act == "file2":
        text = (f"📎 FILE 2 — {_pname(pid)}\n{LINE}\nSend the second file as a FILE (attach it as a document).\n"
                "Buyers get File 1 first, then this one.")
        rows = [[("❌ Cancel", f"a:pk:{pid}", "danger")]]
    else:
        own = own_auto_delete(pid)
        text = (f"⏱ AUTO-DELETE — {_pname(pid)}\n{LINE}\n"
                f"This package: {format_duration(own) if own is not None else 'not set'}\n"
                f"Default: {format_duration(get_default_auto_delete())}\n\n"
                "Send the time after which a buyer's photo/video is deleted:\n"
                "• 30s, 20s (seconds)\n• 20m, 40m (minutes)\n• 1h, 2h (hours) — max 48h\n"
                "• 0 = off for this package • - = use the default\n"
                "• default 5m = default for all FF packages (default 0 = off)")
        rows = [[("❌ Cancel", f"a:pk:{pid}", "danger")]]
    if error:
        text = error + "\n\n" + text
    if st.get("mid"):
        st["mid"] = show(uid, st["mid"], text, rows)
    else:
        st["mid"] = send(uid, text, rows)


_ACTS = {"ffphoto": "photo", "ffclrp": "photo", "ffvideo": "video", "ffclrv": "video", "ffmin": "minutes",
         "ffile2": "file2", "ffile2clr": None}


def cancel(uid):
    PENDING.pop(uid, None)


def admin_callback(uid, v):
    """Hook for ui_admin.admin_button. True if it handled a:ffphoto / a:ffvideo / a:ffmin / a:ffclrp / a:ffclrv.
    Any other admin button ends an unfinished photo/video/minutes step."""
    a, _, x = v.partition(":")
    if a not in _ACTS:
        PENDING.pop(uid, None)
        return False
    if not x.isdigit() or not q("SELECT 1 FROM prods WHERE id=? AND active=1", int(x)):
        send(uid, "Package not found.", [back("a:pcats")])
        return True
    pid = int(x)
    if not is_ff_product(pid):
        send(uid, "📷 Photos / 🎬 Videos / ⏱ Auto-delete are only for packages of the category 'FF TURNAMENT catagory'.",
             [back(f"a:pk:{pid}")])
        return True
    if a == "ffclrp":
        qn("DELETE FROM prod_photos WHERE prod_id=?", pid)
    elif a == "ffclrv":
        qn("DELETE FROM prod_videos WHERE prod_id=?", pid)
    elif a == "ffile2clr":
        PENDING.pop(uid, None)
        qn("UPDATE prods SET file2=NULL WHERE id=?", pid)
        send(uid, "✅ File 2 removed.", [[("📦 Package", f"a:pk:{pid}", "primary")]])
        return True
    PENDING[uid] = {"act": _ACTS[a], "pid": pid, "mid": None}   # redraws the pressed message
    _draw(uid)
    return True


def _video_of(m):
    """('video'|'doc', file_id, unique id) for a video or a video file in this message, else None."""
    v = m.get("video")
    if v:
        return "video", v["file_id"], v.get("file_unique_id") or v["file_id"]
    d = m.get("document")
    if d and str(d.get("mime_type", "")).startswith("video/"):
        return "doc", d["file_id"], d.get("file_unique_id") or d["file_id"]
    return None


def admin_message(uid, m):
    """Hook for ui_admin.on_message. True if the message was consumed: media / duration sent during a step, or
    /permanent <id>, /unpermanent <id>, /permanents."""
    if uid != ADMIN:
        return False
    text = (m.get("text") or "").strip()
    if text.startswith("/"):
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        if cmd in ("/permanent", "/unpermanent"):
            arg = arg.strip()
            if not arg.lstrip("-").isdigit():
                send(ADMIN, f"Format: {cmd} <user id>", new=True)
            else:
                set_permanent_user(int(arg), cmd == "/permanent")
                send(ADMIN, (f"✅ User {arg} is permanent: photos/videos are never auto-deleted for them."
                             if cmd == "/permanent" else f"✅ User {arg} is no longer permanent."), new=True)
            return True
        if cmd == "/permanents":
            ids = [str(r[0]) for r in q("SELECT uid FROM permanent_users ORDER BY at LIMIT 100")]
            send(ADMIN, "Permanent users:\n" + ("\n".join(ids) if ids else "none"), new=True)
            return True
        st = PENDING.pop(uid, None)
        if st and cmd == "/cancel":
            drop(m)
            show(uid, st.get("mid"), "Cancelled.", [[("📦 Package", f"a:pk:{st['pid']}", "primary")]])
            return True
        return False
    st = PENDING.get(uid)
    if not st:
        return False
    pid = st["pid"]
    if st["act"] != "file2":
        drop(m)
    if st["act"] == "file2":
        doc = m.get("document")
        if not doc:
            _draw(uid, "❌ Please send the file as a document, not as text or a photo.")
            return True
        qn("UPDATE prods SET file2=? WHERE id=?", doc["file_id"], pid)
        mid = st.get("mid")
        PENDING.pop(uid, None)
        show(uid, mid, f"✅ File 2 attached ({doc.get('file_name', 'file')}).\nBuyers get it right after File 1.",
             [[("📦 Package", f"a:pk:{pid}", "primary")]])
        return True
    if st["act"] == "photo":
        ph = m.get("photo")
        if not ph:
            _draw(uid, "❌ Please send photos only (as photos, not files), or tap Done.")
            return True
        best = ph[-1]
        qn("INSERT OR IGNORE INTO prod_photos(prod_id,file_id,uniq) VALUES(?,?,?)",
           pid, best["file_id"], best.get("file_unique_id") or best["file_id"])
        _draw(uid)
        return True
    if st["act"] == "video":
        vid = _video_of(m)
        if not vid:
            _draw(uid, "❌ Please send videos only (or video files), or tap Done.")
            return True
        qn("INSERT OR IGNORE INTO prod_videos(prod_id,kind,file_id,uniq) VALUES(?,?,?,?)", pid, *vid)
        _draw(uid)
        return True
    t = text.lower()
    scope_default = t.startswith("default")
    val = t[7:].strip() if scope_default else t
    if val in ("0", "off", "none") or (scope_default and val in ("-", "clear")):
        secs = 0
    elif val in ("-", "clear"):
        secs = None
    else:
        secs = parse_duration(val)
        if secs is None:
            _draw(uid, "❌ Use a number with s, m or h, like 30s, 20m, 40m, 1h (a plain number = minutes, max 48h).")
            return True
    mid = st.get("mid")
    PENDING.pop(uid, None)
    if scope_default:
        set_default_auto_delete(secs)
        msg = f"✅ Default auto-delete: {format_duration(secs)}"
    else:
        set_auto_delete(pid, secs)
        msg = (f"✅ {_pname(pid)}: auto-delete {format_duration(secs)}" if secs is not None
               else f"✅ {_pname(pid)}: now uses the default ({format_duration(get_default_auto_delete())})")
    show(uid, mid, msg, [[("📦 Package", f"a:pk:{pid}", "primary")]])
    return True


# ───────────────────────── background cleanup ─────────────────────────

_THREAD = None


def worker():
    """Every 2 seconds: delete every queued photo/video message whose time has come (also right after a restart)."""
    last_clean = 0
    while True:
        try:
            run_media_deletes()
            if time.time() - last_clean > 3600:
                last_clean = time.time()
                purge_media_deletes()
        except Exception as e:
            print("media cleanup error:", e)
        time.sleep(2)


def start_worker():
    """Start the cleanup thread once (calling it twice is harmless)."""
    global _THREAD
    if _THREAD is None or not _THREAD.is_alive():
        _THREAD = threading.Thread(target=worker, name="media-cleanup", daemon=True)
        _THREAD.start()
    return _THREAD
