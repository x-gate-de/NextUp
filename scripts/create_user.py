# scripts/create_user.py — Create a NextUp user (login + password) from the command line.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Phase 1 has no open self-registration; users are created administratively.
# Flow: load config, open DB, hash password, insert user.
# Usage: ./venv/bin/python -m scripts.create_user --login alice
#   The password is prompted interactively (not passed as an argument -> not in shell history).

import argparse
import getpass
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import db, store
from src.config import cfg_get, load_config


def main():
    parser = argparse.ArgumentParser(description="Create a NextUp user")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--login", required=True)
    parser.add_argument("--profile", default=None, help="optional importance profile text")
    args = parser.parse_args()

    cfg = load_config(args.config)
    conn = db.connect(cfg_get(cfg, "database.path", "nextup.db"))
    try:
        if store.get_user_by_login(conn, args.login):
            print(f"User '{args.login}' already exists.")
            sys.exit(1)
        pw1 = getpass.getpass("Password: ")
        pw2 = getpass.getpass("Repeat password: ")
        if pw1 != pw2 or not pw1:
            print("Passwords do not match or are empty.")
            sys.exit(1)
        user_id = store.create_user(conn, args.login, db.hash_password(pw1), time.time(), args.profile)
        print(f"User '{args.login}' created (id={user_id}).")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
