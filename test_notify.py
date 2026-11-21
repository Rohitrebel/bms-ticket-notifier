"""
Send a fake "PCX show is bookable" alert through the real notification code,
so you can confirm your phone (ntfy) and email (Resend) work.

Local:   NTFY_TOPIC=<topic> uv run test_notify.py
GitHub:  Actions -> "Test Notifications" -> Run workflow
"""

import sys

import main
from main import CatInfo, ShowInfo

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def fake_show():
    return ShowInfo(
        venue_code="PRHN",
        venue_name="Prasads Multiplex: Hyderabad",
        session_id="TEST",
        date_code="20261217",
        time="08:00 PM",
        time_code="2000",
        screen_attr="PCX Screen",
        avail_status="3",
        categories=[CatInfo(name="GOLD", price="295.00", status="3")],
    )


def run():
    show = fake_show()
    movie = {"name": "TEST: Avengers: Doomsday", "language": ""}
    change = (f"🟢 TEST ALERT: {show.venue_name} — 17 Dec {show.time} "
              f"[{show.screen_attr}] — this is only a test")

    print("Sending test notifications...")
    pushed = main.send_ntfy(movie["name"], [show], "hyderabad")
    emailed = main.send_email("BMS TEST alert", [change], [show], movie)

    print(f"\nntfy push: {'OK' if pushed else 'NOT SENT'}")
    print(f"email:     {'OK' if emailed else 'NOT SENT'}")
    if not pushed:
        print("\nPush failed. Check that NTFY_TOPIC is set and matches the "
              "topic you subscribed to in the app.")
    return 0 if pushed else 1


if __name__ == "__main__":
    sys.exit(run())
