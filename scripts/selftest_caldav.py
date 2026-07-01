# scripts/selftest_caldav.py — Unit test of the pure CalDAV logic (VEVENT -> item), no server.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Covers parsing from raw iCalendar data and all-day events.
# Usage: ./venv/bin/python -m scripts.selftest_caldav  (from the project root)

import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from icalendar import Calendar, Event

from src.connectors.base import FeedContext
from src.connectors.caldav_conn import CalDavConnector


# Minimal stand-in for a caldav event (only the .data attribute is used).
class FakeEvent:
    def __init__(self, data):
        self.data = data


def main():
    conn = CalDavConnector()
    ctx = FeedContext(feed_id=4, user_id=9)
    now = 1_000_000.0

    start = datetime.datetime(2026, 7, 1, 9, 0, 0, tzinfo=datetime.timezone.utc)
    ev = Event()
    ev.add("uid", "evt-1@example.com")
    ev.add("summary", "Team Meeting")
    ev.add("location", "Raum 3")
    ev.add("description", "Quartalsreview")
    ev.add("dtstart", start)
    ev.add("organizer", "mailto:chef@example.com")

    item = conn._event_to_item(ctx, ev, now)
    expected_ts = start.timestamp()
    assert item is not None
    assert item.source_type == "calendar"
    assert item.title == "Team Meeting"
    assert item.sender == "chef@example.com"
    assert item.ts_due == expected_ts and item.ts_source == expected_ts
    assert item.external_id == f"evt-1@example.com:{int(expected_ts)}"
    assert item.dedup_key == f"4:calendar:evt-1@example.com:{int(expected_ts)}"
    assert "Location: Raum 3" in item.body and "Quartalsreview" in item.body

    # Parsing from raw iCalendar data (as poll() does from ev.data).
    cal = Calendar()
    cal.add_component(ev)
    vevents = conn._iter_vevents(FakeEvent(cal.to_ical()))
    assert len(vevents) == 1
    item2 = conn._event_to_item(ctx, vevents[0], now)
    assert item2.title == "Team Meeting"

    # All-day event (dtstart as date) is mapped to midnight.
    allday = Event()
    allday.add("uid", "ad-1")
    allday.add("summary", "Feiertag")
    allday.add("dtstart", datetime.date(2026, 7, 4))
    item3 = conn._event_to_item(ctx, allday, now)
    assert item3 is not None and item3.ts_due is not None
    assert item3.title == "Feiertag"

    print("caldav self-test OK")


if __name__ == "__main__":
    main()
