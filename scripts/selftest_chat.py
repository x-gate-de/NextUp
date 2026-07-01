# scripts/selftest_chat.py — Unit test of the chat connector mapping against the real /api/feed format.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Tests the mapping against the real /api/feed format (see the chat archive service's API.md), no server.
# Usage: ./venv/bin/python -m scripts.selftest_chat  (from the project root)

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.connectors.base import FeedContext
from src.connectors.chat import ChatConnector


def main():
    c = ChatConnector()
    ctx = FeedContext(feed_id=2, user_id=3)
    # Response exactly in the format from the chat archive service's API.md (section 4.3).
    data = {
        "account": "user@xmpp.example.com",
        "count": 1,
        "next_since": 1782400000.12,
        "items": [
            {
                "external_id": 12001,
                "title": "Rufbereitschaft",
                "body": "Bin ab 18 Uhr erreichbar.",
                "sender": "Max Mustermann",
                "ts_source": 1782400000.12,
                "ts_iso": "2026-06-25T17:06:40",
                "is_room": True,
                "url": "/c/rufbereitschaft@conference.example.com",
            }
        ],
    }
    items, next_since = c._to_items(ctx, data, since=0, base_url="https://chat.example.com")
    assert next_since == 1782400000.12
    it = items[0]
    assert it.source_type == "groupchat"
    assert it.external_id == "12001"
    assert it.dedup_key == "2:groupchat:12001"
    assert it.title == "Rufbereitschaft"
    assert it.body.startswith("Bin ab 18")
    assert it.sender == "Max Mustermann"
    assert it.ts_source == 1782400000.12
    # Relative deep link is made absolute.
    assert it.url == "https://chat.example.com/c/rufbereitschaft@conference.example.com"

    # 1:1 message -> source_type chat.
    data2 = {"next_since": 1.0, "items": [{"external_id": 7, "title": "Tom", "body": "hi",
             "sender": "Tom", "ts_source": 1.0, "is_room": False, "url": "/c/tom@xmpp.example.com"}]}
    items2, _ = c._to_items(ctx, data2, since=0, base_url="https://chat.example.com")
    assert items2[0].source_type == "chat" and items2[0].dedup_key == "2:chat:7"

    # Room mode: /api/v1/messages -> items + present_keys (synthetic ID, since no msg-id).
    cfg = {"base_url": "https://chat.example.com", "token": "t",
           "partner": "rufbereitschaft@conference.example.com", "is_room": True, "max_age_hours": 24}
    rdata = {"messages": [
        {"name": "Rufbereitschaft", "sender": "Max", "ts": 1782400000.12,
         "text": "Bin ab 18 Uhr erreichbar.", "media": None},
        {"name": "Rufbereitschaft", "sender": "Max", "ts": 1782400050.0, "text": None,
         "media": {"kind": "image", "name": "bild.png"}},
    ]}
    ritems, rcur, rpresent = c._room_items(ctx, cfg, rdata)
    assert rcur is None and len(ritems) == 2
    assert ritems[0].source_type == "groupchat"
    assert ritems[0].title == "Rufbereitschaft" and ritems[0].sender == "Max"
    assert ritems[0].ts_source == 1782400000.12
    assert ritems[0].url == "https://chat.example.com/c/rufbereitschaft%40conference.example.com"
    # Attachment without text -> placeholder.
    assert ritems[1].body == "[Attachment/encrypted]"
    # present_keys covers both messages (for the time reconciliation).
    assert rpresent == {ritems[0].dedup_key, ritems[1].dedup_key}

    print("chat self-test OK")


if __name__ == "__main__":
    main()
