#!/usr/bin/env python3
"""Print a LiveKit join token and a ready-to-open LiveKit Meet link for the Nova room.

    python scripts/livekit_token.py [--identity phone] [--room nova-cabin] [--ttl-hours 6]

LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET come from .env or the environment. Only the signed
token is printed, never the key or the secret.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cabin.config import Settings                                    # noqa: E402
from cabin.pipeline.room import make_token, meet_url, room_credentials, room_name   # noqa: E402


def main(argv: Sequence[str] | None = None, settings: Settings | None = None,
         out: Callable[[str], None] = print) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--identity", default="phone", help="who the joiner is called in the room")
    ap.add_argument("--room", default=None, help="room name (default LIVEKIT_ROOM, else nova-cabin)")
    ap.add_argument("--ttl-hours", type=float, default=6.0)
    args = ap.parse_args(argv)
    settings = settings or Settings.load()
    creds = room_credentials(settings)
    if creds is None:
        print("LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET must be set (.env or environment)", file=sys.stderr)
        return 2
    room = args.room or room_name(settings)
    token = make_token(settings, args.identity, room, ttl_hours=args.ttl_hours)
    out(f"room:     {room}")
    out(f"identity: {args.identity}")
    out(f"url:      {creds[0]}")
    out(f"token:    {token}")
    out("")
    out("Open on the phone or in a browser:")
    out(meet_url(creds[0], token))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
