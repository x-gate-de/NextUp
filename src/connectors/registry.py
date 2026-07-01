# registry.py — Registry of the available connector types.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Purpose:
# - Registry of the available connector types. New connectors are registered here.
# Operations and maintenance notes:
# - get_connector(connector_type) returns a fresh connector instance.

from .caldav_conn import CalDavConnector
from .chat import ChatConnector
from .imap import ImapConnector
from .odoo import OdooHelpdeskConnector, OdooProjectConnector

# connector_type -> connector class. Roadmap ahead: rss.
_CONNECTORS = {
    ChatConnector.connector_type: ChatConnector,
    ImapConnector.connector_type: ImapConnector,
    CalDavConnector.connector_type: CalDavConnector,
    OdooHelpdeskConnector.connector_type: OdooHelpdeskConnector,
    OdooProjectConnector.connector_type: OdooProjectConnector,
}


def available_types():
    return sorted(_CONNECTORS.keys())


def get_connector(connector_type):
    cls = _CONNECTORS.get(connector_type)
    if cls is None:
        raise ValueError(f"Unknown connector type: {connector_type}")
    return cls()
