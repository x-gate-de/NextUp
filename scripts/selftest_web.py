# scripts/selftest_web.py — Smoke test of the web UI via the FastAPI TestClient, no external services.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Covers login, dashboard, creating a group and an item action.
# Usage: ./venv/bin/python -m scripts.selftest_web  (from the project root)

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from src import db, store
from src.web import app as webapp
from src.web.app import create_app


# Fake IMAP connector: replaces network discover/validate in the web flow test.
class FakeImap:
    async def discover(self, config):
        return [{"id": "INBOX", "label": "INBOX"}, {"id": "INBOX/Kunden", "label": "INBOX/Kunden"}]

    async def validate_config(self, config):
        return True, "ok"


# Fake CalDAV connector for the web flow test.
class FakeCalDav:
    async def discover(self, config):
        return [{"id": "https://cal/u/work/", "label": "Arbeit"}]

    async def validate_config(self, config):
        return True, "ok"


def _fake_connector(connector_type):
    return FakeCalDav() if connector_type == "caldav" else FakeImap()


def main():
    tmpdir = tempfile.mkdtemp()
    db_path = os.path.join(tmpdir, "nextup.db")
    cfg_path = os.path.join(tmpdir, "config.yaml")
    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(
            "database:\n  path: {0}\n"
            "security:\n  fernet_key: \"{1}\"\n  session_secret: \"test-secret\"\n"
            "web:\n  session_https_only: false\n".format(db_path, Fernet.generate_key().decode())
        )

    # Create user + group + one scored item in advance.
    conn = db.connect(db_path)
    now = time.time()
    uid = store.create_user(conn, "alice", db.hash_password("geheim"), now)
    gid = store.create_group(conn, uid, "Work", now, priority=4)
    fid = store.create_feed(conn, gid, "chat", "Chat", db.encrypt_config(
        Fernet.generate_key().decode(), {"base_url": "x", "token": "y"}), now)
    from src.models import Item
    iid, _, _ = store.upsert_item(conn, Item(fid, uid, "chat", "1", title="Hallo", body="Text"), now)
    store.set_score(conn, iid, 70, "wichtig", False, 4, 3, 90.0, 90.0, "test", now)
    conn.close()

    client = TestClient(create_app(cfg_path))

    # Without login -> redirect to /login.
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"

    # Wrong password -> 401.
    r = client.post("/login", data={"login": "alice", "password": "falsch"})
    assert r.status_code == 401

    # Correct login -> session cookie, then dashboard shows the item.
    r = client.post("/login", data={"login": "alice", "password": "geheim"}, follow_redirects=True)
    assert r.status_code == 200
    assert "Hallo" in r.text and "Work" in r.text

    # Status page reachable and shows metrics.
    r = client.get("/status")
    assert r.status_code == 200 and "scored" in r.text

    # Create group.
    r = client.post("/groups", data={"name": "Privat", "priority": "2", "profile_text": ""},
                    follow_redirects=True)
    assert r.status_code == 200 and "Privat" in r.text

    # IMAP flow (connector faked): discover folders -> select -> create feed.
    webapp.get_connector = _fake_connector
    r = client.post("/feeds/imap/discover", data={
        "group_id": str(gid), "name": "Postfach", "priority": "3",
        "host": "imap.example.com", "port": "993", "username": "u", "password": "p",
        "ssl": "on", "tls_verify": "on", "poll_interval": "0",
    })
    assert r.status_code == 200 and "INBOX/Kunden" in r.text
    r = client.post("/feeds/imap/create", data={
        "group_id": str(gid), "name": "Postfach", "priority": "3",
        "host": "imap.example.com", "port": "993", "username": "u", "password": "p",
        "ssl": "on", "tls_verify": "on", "poll_interval": "0", "folders": ["INBOX", "INBOX/Kunden"],
    }, follow_redirects=True)
    assert r.status_code == 200 and "Postfach" in r.text and "imap" in r.text

    # Feed management on the just-created IMAP feed: edit, sync, config, delete.
    conn2 = db.connect(db_path)
    fid_imap = conn2.execute(
        "SELECT id FROM feeds WHERE connector_type='imap' ORDER BY id DESC LIMIT 1").fetchone()["id"]
    conn2.close()
    # Edit page (discover via FakeImap) shows folder selection.
    r = client.get(f"/feeds/{fid_imap}/edit")
    assert r.status_code == 200 and "Folders" in r.text and "INBOX/Kunden" in r.text
    # Change general settings.
    r = client.post(f"/feeds/{fid_imap}/settings", data={
        "name": "Postfach2", "priority": "5", "poll_interval": "120", "enabled": "on"},
        follow_redirects=True)
    assert r.status_code == 200
    conn2 = db.connect(db_path)
    row = conn2.execute("SELECT name,priority,poll_interval FROM feeds WHERE id=?", (fid_imap,)).fetchone()
    assert row["name"] == "Postfach2" and row["priority"] == 5 and row["poll_interval"] == 120
    conn2.close()
    # Change connector config (reduce folder selection), empty password = keep.
    r = client.post(f"/feeds/{fid_imap}/config", data={
        "host": "imap.example.com", "port": "993", "username": "u",
        "ssl": "on", "tls_verify": "on", "folders": ["INBOX"]}, follow_redirects=True)
    assert r.status_code == 200
    # Trigger sync -> request lands in sync_requests.
    r = client.post(f"/feeds/{fid_imap}/sync", follow_redirects=True)
    assert r.status_code == 200
    conn2 = db.connect(db_path)
    assert conn2.execute("SELECT COUNT(*) FROM sync_requests WHERE feed_id=?", (fid_imap,)).fetchone()[0] >= 1
    conn2.close()
    # Status page (with integrated log) reachable.
    assert client.get("/status").status_code == 200
    # Delete feed.
    r = client.post(f"/feeds/{fid_imap}/delete", follow_redirects=True)
    assert r.status_code == 200
    conn2 = db.connect(db_path)
    assert conn2.execute("SELECT COUNT(*) FROM feeds WHERE id=?", (fid_imap,)).fetchone()[0] == 0
    conn2.close()

    # CalDAV flow (connector faked): discover calendars -> select -> create feed.
    r = client.post("/feeds/caldav/discover", data={
        "group_id": str(gid), "name": "SoGo", "priority": "3",
        "url": "https://cal/u/", "username": "u", "password": "p",
        "tls_verify": "on", "window_days": "14", "poll_interval": "0",
    })
    assert r.status_code == 200 and "Arbeit" in r.text
    r = client.post("/feeds/caldav/create", data={
        "group_id": str(gid), "name": "SoGo", "priority": "3",
        "url": "https://cal/u/", "username": "u", "password": "p",
        "tls_verify": "on", "window_days": "14", "poll_interval": "0",
        "calendars": ["https://cal/u/work/"],
    }, follow_redirects=True)
    assert r.status_code == 200 and "SoGo" in r.text and "caldav" in r.text

    # Item done -> disappears from the dashboard.
    r = client.post(f"/items/{iid}/action", data={"action": "done"}, follow_redirects=True)
    assert r.status_code == 200
    r = client.get("/")
    assert "Hallo" not in r.text

    print("web self-test OK")


if __name__ == "__main__":
    main()
