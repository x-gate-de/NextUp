# db.py — database connection (SQLite/WAL) plus Fernet encryption and password hashing helpers
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Operations note:
# - Feed credentials are stored only encrypted (config_enc). Losing the fernet_key
#   means stored feed credentials can no longer be decrypted.
# - Password hashing uses PBKDF2-HMAC-SHA256 (standard library, available everywhere),
#   no plaintext, no extra dependency.

import base64
import hashlib
import json
import logging
import os
import secrets
import sqlite3

from cryptography.fernet import Fernet

from .schema import ensure_schema

logger = logging.getLogger(__name__)

# PBKDF2 parameters. Iteration count follows the OWASP recommendation for PBKDF2-HMAC-SHA256.
_PBKDF2_ALGO = "sha256"
_PBKDF2_ITERATIONS = 600_000
_PBKDF2_DKLEN = 32


# Opens the database, sets the row factory and ensures the schema exists.
def connect(path):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    return conn


def _fernet(key):
    return Fernet(key.encode() if isinstance(key, str) else key)


# Encrypts the full feed configuration (including secrets) into a text token.
def encrypt_config(key, data):
    return _fernet(key).encrypt(json.dumps(data).encode("utf-8")).decode("ascii")


# Decrypts a config_enc token back into the configuration dict.
def decrypt_config(key, token):
    return json.loads(_fernet(key).decrypt(token.encode("ascii")).decode("utf-8"))


# Produces a password hash in the format "pbkdf2_sha256$<iter>$<salt_b64>$<hash_b64>".
def hash_password(password):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac(_PBKDF2_ALGO, password.encode("utf-8"), salt, _PBKDF2_ITERATIONS, _PBKDF2_DKLEN)
    return "pbkdf2_sha256${}${}${}".format(
        _PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(dk).decode("ascii"),
    )


# Verifies a password against a stored hash (constant-time comparison).
def verify_password(password, stored):
    try:
        algo, s_iter, b_salt, b_hash = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(b_salt)
        dk = hashlib.pbkdf2_hmac(_PBKDF2_ALGO, password.encode("utf-8"), salt, int(s_iter), _PBKDF2_DKLEN)
        return secrets.compare_digest(base64.b64encode(dk).decode("ascii"), b_hash)
    except (ValueError, TypeError):
        return False
