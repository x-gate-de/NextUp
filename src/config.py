# config.py — loads YAML config and exposes nested values via dotted paths
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Operations note:
# - config.yaml holds server secrets (fernet_key, session_secret) and is listed in
#   .gitignore. Only config.yaml.example is version-controlled.

import logging

import yaml

logger = logging.getLogger(__name__)


# Reads the YAML config. If the file is missing, the caller deliberately aborts.
def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# Fetches a nested value via a dotted path (e.g. "llm.base_url").
# Returns default if any path segment is missing.
def cfg_get(cfg, dotted, default=None):
    cur = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur
