"""PBKDF2 password hashing for local brass-web accounts (stdlib only)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import secrets
import sys

_ALGORITHM = "pbkdf2_sha256"
_DEFAULT_ITERATIONS = 600_000


def hash_password(
    password: str,
    *,
    iterations: int = _DEFAULT_ITERATIONS,
    salt: bytes | None = None,
) -> str:
    if not password:
        raise ValueError("password must not be empty")
    salt_bytes = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, iterations)
    salt_b64 = base64.b64encode(salt_bytes).decode("ascii")
    digest_b64 = base64.b64encode(digest).decode("ascii")
    return f"{_ALGORITHM}${iterations}${salt_b64}${digest_b64}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations_text, salt_b64, digest_b64 = encoded.split("$", 3)
        if algorithm != _ALGORITHM:
            return False
        iterations = int(iterations_text)
        if iterations < 100_000:
            return False
        salt = base64.b64decode(salt_b64.encode("ascii"), validate=True)
        expected = base64.b64decode(digest_b64.encode("ascii"), validate=True)
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def main() -> None:
    parser = argparse.ArgumentParser(description="Hash a brass-web local account password")
    parser.add_argument("password", nargs="?", help="plaintext password (omit with --stdin)")
    parser.add_argument("--stdin", action="store_true", help="read the password from stdin")
    parser.add_argument("--iterations", type=int, default=_DEFAULT_ITERATIONS)
    args = parser.parse_args()
    password = sys.stdin.readline().rstrip("\n") if args.stdin else (args.password or "")
    if not password:
        parser.error("provide a password argument or pass --stdin")
    print(hash_password(password, iterations=args.iterations))


if __name__ == "__main__":
    main()
