# scripts/selftest_imap.py — Unit test of the pure IMAP logic without a server.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Covers mUTF-7 decoding, LIST line parsing and mapping a raw mail to an item.
# Usage: ./venv/bin/python -m scripts.selftest_imap  (from the project root)

import os
import sys
from email.message import EmailMessage

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.connectors.base import FeedContext
from src.connectors.imap import ImapConnector, decode_mutf7, _LIST_RE


def main():
    # mUTF-7: "&AOk-" -> "e" with acute accent (U+00E9).
    assert decode_mutf7("Entw&AOk-rfe") == "Entwérfe"
    assert decode_mutf7("INBOX") == "INBOX"
    assert decode_mutf7("A&-B") == "A&B"

    # LIST parsing: extract name, detect \Noselect.
    m = _LIST_RE.match(b'(\\HasNoChildren) "." "INBOX/Kunden"')
    assert m and m.group("name").strip(b'"') == b"INBOX/Kunden"
    m2 = _LIST_RE.match(b'(\\Noselect \\HasChildren) "/" "Archiv"')
    assert m2 and b"\\Noselect" in m2.group("flags")

    # Raw mail -> item. external_id = folder:UIDVALIDITY:UID (passed by poll).
    msg = EmailMessage()
    msg["From"] = "Jane Doe <jane@example.com>"
    msg["Subject"] = "Wichtig: Überfaellig"
    msg.set_content("Hallo Welt, bitte schauen.")
    raw = msg.as_bytes()

    conn = ImapConnector()
    ctx = FeedContext(feed_id=3, user_id=7)
    item = conn._message_to_item(ctx, "INBOX:42:7", raw, ts_source=1000.0)
    assert item is not None
    assert item.source_type == "mail"
    assert item.external_id == "INBOX:42:7"
    assert item.dedup_key == "3:mail:INBOX:42:7"
    assert "Wichtig" in item.title and "Überfaellig" in item.title
    assert item.sender == "Jane Doe"
    assert item.body.startswith("Hallo Welt")
    assert item.ts_source == 1000.0

    print("imap self-test OK")


if __name__ == "__main__":
    main()
