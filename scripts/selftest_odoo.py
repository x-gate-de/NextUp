# scripts/selftest_odoo.py — Unit test of the pure Odoo mapping logic without a server.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Covers datetime conversion, HTML strip, many2one names, helpdesk.ticket/project.task -> item.
# Usage: ./venv/bin/python -m scripts.selftest_odoo  (from the project root)

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.connectors.base import FeedContext
from src.connectors.odoo import (
    OdooHelpdeskConnector, OdooProjectConnector, m2o_name, odoo_dt_to_ts, strip_html,
)


def main():
    # Helper functions.
    assert m2o_name([5, "Kunde GmbH"]) == "Kunde GmbH"
    assert m2o_name(False) is None
    assert strip_html("<p>Hallo&nbsp;<b>Welt</b></p>") == "Hallo Welt"
    assert odoo_dt_to_ts("2026-07-01 09:00:00") == 1782896400.0
    assert odoo_dt_to_ts("2026-07-04") is not None
    assert odoo_dt_to_ts(False) is None

    ctx = FeedContext(feed_id=5, user_id=2)

    # HelpDesk ticket.
    hd = OdooHelpdeskConnector()
    rec = {
        "id": 4711, "name": "Server reagiert nicht", "description": "<p>Bitte pruefen</p>",
        "stage_id": [3, "In Bearbeitung"], "partner_id": [9, "Kunde GmbH"],
        "user_id": [2, "Alex"], "priority": "2",
        "write_date": "2026-07-01 09:00:00", "date_deadline": "2026-07-02",
    }
    item = hd._record_to_item(ctx, rec, "https://odoo.example.com")
    assert item.source_type == "helpdesk"
    assert item.external_id == "4711" and item.dedup_key == "5:helpdesk:4711"
    assert item.title == "Server reagiert nicht"
    assert item.sender == "Kunde GmbH"
    assert "Stage: In Bearbeitung" in item.body and "Bitte pruefen" in item.body
    assert item.ts_source == 1782896400.0
    assert item.ts_due == odoo_dt_to_ts("2026-07-02")
    assert item.url == "https://odoo.example.com/web#id=4711&model=helpdesk.ticket&view_type=form"

    # Project task.
    pr = OdooProjectConnector()
    rec2 = {
        "id": 88, "name": "Doku schreiben", "description": False,
        "project_id": [1, "NextUp"], "user_ids": [2], "write_date": "2026-07-01 09:00:00",
    }
    item2 = pr._record_to_item(ctx, rec2, "https://odoo.example.com")
    assert item2.source_type == "project_task" and item2.dedup_key == "5:project_task:88"
    assert item2.title == "Doku schreiben" and item2.sender == "NextUp"
    assert "Project: NextUp" in item2.body
    assert item2.url.endswith("model=project.task&view_type=form")

    print("odoo self-test OK")


if __name__ == "__main__":
    main()
