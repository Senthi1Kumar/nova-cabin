"""``python -m cabin.google import-legacy <profile_id> <path>``: move a legacy plaintext token into the store.

Prints ``imported`` or one error sentence. Nothing from the token file is ever printed.
"""
from __future__ import annotations

import sys

from .tokens import TokenStore, TokenStoreError

USAGE = "usage: python -m cabin.google import-legacy <profile_id> <path>"


def main(argv: list[str] | None = None, store: TokenStore | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3 or args[0] != "import-legacy":
        print(USAGE)
        return 2
    try:
        (store or TokenStore()).import_plain(args[1], args[2])
    except ValueError:
        print("That is not a valid profile id.")
        return 1
    except TokenStoreError:
        print("That file is not a usable Google token file.")
        return 1
    print("imported")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
