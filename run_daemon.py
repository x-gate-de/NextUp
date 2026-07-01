#!/usr/bin/env python3
# run_daemon.py — start the NextUp background service (poll/scoring/decay/retention)
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Flow:
# - Load configuration, open the DB, build the LLM client, start the daemon loops.
# Operation/maintenance notes:
# - Invocation: ./venv/bin/python run_daemon.py [--config config.yaml]
# - Run as a systemd service; log target via config.yaml (logging.file).

import argparse
import asyncio
import logging

from src.config import cfg_get, load_config
from src.daemon import NextUpDaemon
from src.db import connect
from src.llm import LLMClient


def build_llm(cfg):
    return LLMClient(
        backend=cfg_get(cfg, "llm.backend", "ollama"),
        base_url=cfg_get(cfg, "llm.base_url", "http://127.0.0.1:11434"),
        model=cfg_get(cfg, "llm.model", "llama3.1"),
        api_key=cfg_get(cfg, "llm.api_key", ""),
        tls_verify=bool(cfg_get(cfg, "llm.tls_verify", True)),
        timeout=int(cfg_get(cfg, "llm.request_timeout", 60)),
        override_threshold=int(cfg_get(cfg, "scoring.override_threshold", 90)),
    )


def main():
    parser = argparse.ArgumentParser(description="NextUp Daemon")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    cfg = load_config(args.config)
    logging.basicConfig(
        level=getattr(logging, str(cfg_get(cfg, "logging.level", "INFO")).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    conn = connect(cfg_get(cfg, "database.path", "nextup.db"))
    daemon = NextUpDaemon(conn, cfg, build_llm(cfg))
    try:
        asyncio.run(daemon.run())
    except KeyboardInterrupt:
        logging.getLogger(__name__).info("Daemon stopped")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
