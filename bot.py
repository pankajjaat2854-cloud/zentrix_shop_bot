"""bot.py - main runner. Start the bot with:

    python bot.py

Files:  core.py (settings, database, API)  •  payment.py (ZapUPI + auto verification)  •  ui_admin.py (all screens)
        guild_glory_Bot.py (Guild Glory flow)  •  tournament_catalog.py (Source Code products + auto delivery)
        turnament_catagory.py (category "FF TURNAMENT catagory": free photos/videos + auto-delete)
        booking.py (category "booking": paid requests, passcode, quote, private video)
The .botenv file (BOT_TOKEN, ADMIN_ID, ZAP_KEY, ...) is loaded by core.py.
"""
import os
import time

# ── Your four settings: set once here, no need to set them again ──
# (placed before core.py is imported, so core.py uses these values)
os.environ["BOT_TOKEN"] = "9294190414:AAFz2aJJdW6AVjGHq3JQIxFIwQNaoygiILI"
os.environ["ZAP_KEY"] = "zapf0c6bc6a8928621ed276086ac6a8b4aa"
os.environ["ADMIN_ID"] = "8924483069"
os.environ["GROUP_CHAT_ID"] = "-1005625314924"

import booking
import payment
import tournament_catalog
import turnament_catagory
import ui_admin
from core import GROUP, api


def main():
    print("Group:", GROUP if GROUP else "not set (summaries go to the admin only)")
    tournament_catalog.seed()          # empty by default: creates nothing until you add items
    booking.seed()                     # creates the 'booking' category + 'Booking Request' fee package (Rs 2)
    payment.start_watcher()
    tournament_catalog.start_worker()  # sends Source Code 150 s after payment verification
    booking.start_worker()             # booking flow hooks + 4-5 hour delivery alerts + remaining-payment reminders
    turnament_catagory.start_worker()  # deletes the free photos/videos of "FF TURNAMENT catagory" on schedule
    print("Auto payment verification, Source Code delivery and media auto-delete are running.")
    offset = 0
    while True:
        try:
            for u in api("getUpdates", offset=offset, timeout=10):
                offset = u["update_id"] + 1
                ui_admin.handle_update(u)
        except Exception as e:
            print("network error:", e)
            time.sleep(5)


if __name__ == "__main__":
    main()
