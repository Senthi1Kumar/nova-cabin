"""Encrypted store for API keys and other secrets, decrypted into memory only.

Secrets live in ``.env.vault`` (a Fernet token: AES-128-CBC with an HMAC-SHA256 tag over a JSON object) next to
``.env``. The key is a separate file outside the repository, ``~/.config/nova-cabin/vault.key`` by default or the
path in ``NOVA_VAULT_KEY``, readable only by its owner. ``Settings.load`` decrypts the vault into the process and
never writes plaintext back to disk, so there is nothing to re-encrypt on exit and a crash leaves nothing behind.

Command line (values are read from stdin and never echoed or printed)::

    python -m cabin.vault seal              # move every secret value out of .env into the vault
    python -m cabin.vault set NAME          # add or replace one secret
    python -m cabin.vault unset NAME
    python -m cabin.vault list              # names only
    python -m cabin.vault check             # the key opens the vault
    python -m cabin.vault rotate            # new key, vault re-encrypted
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import getpass
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

ROOT = Path(__file__).resolve().parents[1]
VAULT_NAME = ".env.vault"
KEY_ENV = "NOVA_VAULT_KEY"
DEFAULT_KEY = Path.home() / ".config" / "nova-cabin" / "vault.key"
IN_VAULT = "# in vault"

_SECRET = re.compile(r"(API_KEY|_TOKEN|SECRET|PASSWORD|PASSWD|_SID|LICENSE|CREDENTIALS?)$|SECRET|^DRIVER_PHONE$|^PHONE_")
PERSONAL_SECRET_RE = re.compile(r"^(?:DRIVER_PHONE|PHONE_.*|TWILIO_.*)$", re.IGNORECASE)


class VaultError(RuntimeError):
    """The vault exists but cannot be opened: missing key, wrong key, or a damaged file."""


def is_secret(name: str) -> bool:
    """Names whose values belong in the vault: credentials, tokens and the driver's phone number."""
    return bool(_SECRET.search(name.upper()))


def key_path() -> Path:
    return Path(os.environ.get(KEY_ENV) or DEFAULT_KEY).expanduser()


def vault_path(root: Path = ROOT) -> Path:
    return root / VAULT_NAME


def _write_private(path: Path, data: bytes) -> None:
    """Write ``data`` atomically with mode 0600 (the file never exists with wider permissions)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _check_private(path: Path) -> None:
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise VaultError(f"{path} is readable by other users (mode {mode:o}); run: chmod 600 {path}")


def load_key(path: Path | None = None, *, create: bool = False) -> Fernet:
    path = path or key_path()
    if not path.exists():
        if not create:
            raise VaultError(f"vault key not found at {path} (set {KEY_ENV} to its location)")
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        _write_private(path, Fernet.generate_key())
    _check_private(path)
    try:
        return Fernet(path.read_bytes().strip())
    except ValueError as e:
        raise VaultError(f"{path} is not a vault key") from e


def read(vault: Path | None = None, key: Path | None = None) -> dict[str, str]:
    """The decrypted secrets, or an empty dict when there is no vault."""
    vault = vault or vault_path()
    if not vault.exists():
        return {}
    f = load_key(key)
    try:
        data = json.loads(f.decrypt(vault.read_bytes()))
    except InvalidToken as e:
        raise VaultError(f"{vault} cannot be opened with the key at {key or key_path()}") from e
    return {str(k): str(v) for k, v in data.items()}


def write(secrets: dict[str, str], vault: Path | None = None, key: Path | None = None) -> None:
    f = load_key(key, create=True)
    _write_private(vault or vault_path(), f.encrypt(json.dumps(secrets, sort_keys=True).encode()))


@contextlib.contextmanager
def _locked(vault: Path):
    """Hold an exclusive lock on a sibling lock file for the duration of a read-modify-write."""
    vault.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(vault.with_name(vault.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)                                  # closing releases the lock


def update(changes: dict[str, str | None], vault: Path | None = None, key: Path | None = None) -> dict[str, str]:
    """Merge ``changes`` into the vault (``None`` deletes a name) and return the new contents.

    The read, merge and write happen under a file lock, so concurrent updates cannot drop each other's names.
    An existing vault that cannot be opened raises ``VaultError`` and nothing is written.
    """
    vault = vault or vault_path()
    with _locked(vault):
        data = read(vault, key)
        for name, value in changes.items():
            if value is None:
                data.pop(name, None)
            else:
                data[name] = value
        write(data, vault, key)
        return data


def _blank_env(env: Path, names: set[str]) -> int:
    """Empty the values of ``names`` in ``env`` in place, keeping every other line and comment."""
    if not env.exists() or not names:
        return 0
    out, n = [], 0
    for raw in env.read_text(encoding="utf-8").splitlines(keepends=True):
        k = raw.split("=", 1)[0].strip()
        if "=" in raw and not raw.lstrip().startswith("#") and k in names:
            out.append(f"{k}=                # in vault\n")
            n += 1
        else:
            out.append(raw)
    _write_private(env, "".join(out).encode())
    return n


def seal(env: Path, vault: Path | None = None, key: Path | None = None) -> list[str]:
    """Move the secret values set in ``env`` into the vault and blank them in ``env``; the names moved."""
    from .config import load_dotenv
    vault = vault or vault_path(env.parent)
    found = {k: v for k, v in load_dotenv(env).items() if v and is_secret(k)}
    if not found:
        return []
    current = read(vault, key) if vault.exists() else {}
    write({**current, **found}, vault, key)
    if read(vault, key) != {**current, **found}:          # never blank .env unless the vault round-trips
        raise VaultError("vault verification failed; .env left unchanged")
    _blank_env(env, set(found))
    return sorted(found)


def export_team(out_vault: Path, out_key: Path, *, env: Path | None = None, vault: Path | None = None,
                key: Path | None = None, include_twilio: bool = False) -> tuple[list[str], list[str]]:
    """Write a clean team ``out_vault`` encrypted with a fresh Fernet key at ``out_key``,
    stripping personal phone and Twilio credentials unless ``include_twilio`` is set."""
    from .config import load_dotenv
    src_vault = vault or vault_path(env.parent if env else ROOT)
    merged: dict[str, str] = read(src_vault, key) if src_vault.exists() else {}
    if env is not None and env.exists():
        for k, v in load_dotenv(env).items():
            if v and is_secret(k):
                merged[k] = v
    kept: dict[str, str] = {}
    excluded: list[str] = []
    for k, v in merged.items():
        if PERSONAL_SECRET_RE.match(k) and not (include_twilio and k.upper().startswith("TWILIO_")):
            excluded.append(k)
        else:
            kept[k] = v
    out_key.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(out_key.parent, 0o700)
    _write_private(out_key, Fernet.generate_key())
    write(kept, out_vault, out_key)
    return sorted(kept.keys()), sorted(excluded)


def rotate(vault: Path | None = None, key: Path | None = None) -> None:
    data = read(vault, key)
    kp = key or key_path()
    old = kp.with_name(kp.name + ".old")
    os.replace(kp, old)
    try:
        write(data, vault, kp)
        if read(vault, kp) != data:
            raise VaultError("rotation verification failed")
    except BaseException:
        os.replace(old, kp)
        raise
    old.unlink()


def _read_value(name: str) -> str:
    if sys.stdin.isatty():
        return getpass.getpass(f"{name}: ")
    return sys.stdin.readline().rstrip("\r\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m cabin.vault", description=__doc__.split("\n\n")[0])
    ap.add_argument("--env", type=Path, default=ROOT / ".env")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seal")
    sub.add_parser("list")
    sub.add_parser("check")
    sub.add_parser("rotate")
    s = sub.add_parser("set")
    s.add_argument("name")
    u = sub.add_parser("unset")
    u.add_argument("name")
    et = sub.add_parser("export-team")
    et.add_argument("--out", type=Path, required=True)
    et.add_argument("--key-out", type=Path, required=True)
    et.add_argument("--include-twilio", action="store_true")
    args = ap.parse_args(argv)
    vault = vault_path(args.env.parent)
    try:
        if args.cmd == "seal":
            moved = seal(args.env, vault)
            print(f"moved {len(moved)} secret(s) into {vault}: {', '.join(moved) or '-'}")
            print(f"key: {key_path()}  (back it up somewhere other than this SD card)")
        elif args.cmd == "list":
            for name in sorted(read(vault)):
                print(name)
        elif args.cmd == "check":
            print(f"ok: {len(read(vault))} secret(s) in {vault}")
        elif args.cmd == "rotate":
            rotate(vault)
            print(f"rotated key at {key_path()}")
        elif args.cmd == "set":
            value = _read_value(args.name)
            if not value:
                print("empty value, nothing changed", file=sys.stderr)
                return 1
            data = read(vault) if vault.exists() else {}
            write({**data, args.name: value}, vault)
            _blank_env(args.env, {args.name})
            print(f"stored {args.name}")
        elif args.cmd == "unset":
            data = read(vault)
            if data.pop(args.name, None) is None:
                print(f"{args.name} is not in the vault", file=sys.stderr)
                return 1
            write(data, vault)
            print(f"removed {args.name}")
        elif args.cmd == "export-team":
            kept, excluded = export_team(
                args.out, args.key_out, env=args.env, vault=vault, include_twilio=args.include_twilio)
            print(f"exported {len(kept)} team secret(s) to {args.out}: {', '.join(kept) or '-'}")
            print(f"excluded {len(excluded)} personal key(s): {', '.join(excluded) or '-'}")
            print(f"team key: {args.key_out} (share vault + key separately)")
    except VaultError as e:
        print(f"vault: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
