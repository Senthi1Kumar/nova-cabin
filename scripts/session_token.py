#!/usr/bin/env python3
"""Print a short-lived session token and the link that opens the browser test page with it.

    python scripts/session_token.py [--subject phone] [--ttl-minutes 5] [--host 192.0.2.10]

SESSION_TOKEN_SECRET, SESSION_HOST, SESSION_PORT and the TLS paths come from .env or the environment. Only the
signed token is printed, never the secret. The link carries the token in the URL fragment, which browsers do not
send to the server.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cabin.config import Settings                                    # noqa: E402
from cabin.server.app import DEFAULT_HOST, DEFAULT_PORT              # noqa: E402
from cabin.server.auth import mint_token, secret_problem             # noqa: E402


def main(argv: Sequence[str] | None = None, settings: Settings | None = None,
         out: Callable[[str], None] = print) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--subject", default="phone", help="who the client is called")
    ap.add_argument("--ttl-minutes", type=float, default=5.0)
    ap.add_argument("--host", default=None, help="address the client reaches the Pi on (default SESSION_HOST)")
    args = ap.parse_args(argv)
    settings = settings or Settings.load()
    secret = settings.get("SESSION_TOKEN_SECRET")
    problem = secret_problem(secret)
    if problem:
        print(f"{problem} (.env or environment)", file=sys.stderr)
        return 2
    try:
        token = mint_token(secret, subject=args.subject, ttl_s=args.ttl_minutes * 60)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    host = args.host or settings.get("SESSION_HOST", DEFAULT_HOST)
    port = int(settings.num("SESSION_PORT", DEFAULT_PORT))
    scheme = "https" if settings.get("SESSION_TLS_CERT") else "http"
    out(f"subject: {args.subject}")
    out(f"expires: in {args.ttl_minutes:g} min")
    out(f"token:   {token}")
    out("")
    if host in ("0.0.0.0", "::"):
        out("SESSION_HOST is a wildcard; pass --host <the Pi's LAN address> for a link.")
    else:
        out("Open on the phone or in a browser:")
        out(f"{scheme}://{host}:{port}/#token={token}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
