#!/usr/bin/env python3
# run_web.py — start the NextUp web UI (FastAPI/uvicorn)
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Operation/maintenance notes:
# - Invocation: ./venv/bin/python run_web.py [--config config.yaml]
# - Run behind nginx/traefik; bind_host/bind_port come from config.yaml.

import argparse
import os

import uvicorn

from src.config import cfg_get, load_config
from src.web.app import create_app


def main():
    parser = argparse.ArgumentParser(description="NextUp Web UI")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    os.environ["NEXTUP_CONFIG"] = args.config
    cfg = load_config(args.config)
    app = create_app(args.config)
    uvicorn.run(
        app,
        host=cfg_get(cfg, "web.bind_host", "127.0.0.1"),
        port=int(cfg_get(cfg, "web.bind_port", 8090)),
    )


if __name__ == "__main__":
    main()
