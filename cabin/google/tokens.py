"""Encrypted Google token files, one per person profile.

Each file is a Fernet token (the vault key) over a small JSON object, mode 0600 in a 0700 directory, written
atomically. ``.env.vault`` is never touched. The default directory sits beside the vault key; ``NOVA_GOOGLE_HOME``
overrides it.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from cryptography.fernet import InvalidToken

from .. import vault

HOME_ENV = "NOVA_GOOGLE_HOME"
_PID = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}$")
_SVC = re.compile(r"^[a-z0-9_-]{1,32}$")


class TokenStoreError(RuntimeError):
    """A token file cannot be read or written. The message names the path, never the content."""


def default_home() -> Path:
    return Path(os.environ.get(HOME_ENV) or vault.key_path().parent / "google").expanduser()


def _disabled(raw) -> tuple[str, ...]:
    """Service names turned off locally. Missing or unusable values load as none."""
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return tuple(raw)
    return ()


@dataclass
class StoredAccount:
    refresh_token: str = field(repr=False)
    email: str
    scopes: tuple[str, ...]
    connected_at: str
    disabled: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return f"StoredAccount(refresh_token=***, email={self.email!r}, scopes={len(self.scopes)})"


class TokenStore:
    def __init__(self, home: Path | None = None, key: Path | None = None) -> None:
        self.home = Path(home) if home else default_home()
        self._key = key

    def path(self, pid: str) -> Path:
        if not isinstance(pid, str) or not _PID.match(pid):
            raise ValueError("Invalid profile id")
        return self.home / f"{pid}.tok"

    def service_path(self, pid: str, service: str) -> Path:
        self.path(pid)
        if not isinstance(service, str) or not _SVC.match(service):
            raise ValueError("Invalid service id")
        return self.home / pid / f"{service}.tok"

    def _read_account(self, p: Path) -> StoredAccount | None:
        try:
            blob = p.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            raise TokenStoreError(f"cannot read {p}") from None
        try:
            data = json.loads(vault.load_key(self._key).decrypt(blob))
            return StoredAccount(str(data["refresh_token"]), str(data.get("email", "")),
                                 tuple(data.get("scopes", ())), str(data.get("connected_at", "")),
                                 _disabled(data.get("disabled")))
        except (vault.VaultError, InvalidToken, ValueError, KeyError, TypeError):
            raise TokenStoreError(f"{p} cannot be opened with the vault key") from None

    def _write_account(self, p: Path, account: StoredAccount, *, mode: int = 0o700) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(p.parent, mode)
        payload = json.dumps({"refresh_token": account.refresh_token, "email": account.email,
                              "scopes": list(account.scopes), "connected_at": account.connected_at,
                              "disabled": list(account.disabled)})
        try:
            vault._write_private(p, vault.load_key(self._key, create=True).encrypt(payload.encode()))
        except vault.VaultError as e:
            raise TokenStoreError(str(e)) from None

    def load(self, pid: str) -> StoredAccount | None:
        return self._read_account(self.path(pid))

    def save(self, pid: str, account: StoredAccount) -> None:
        self._write_account(self.path(pid), account)

    def load_service(self, pid: str, service: str) -> StoredAccount | None:
        return self._read_account(self.service_path(pid, service))

    def save_service(self, pid: str, service: str, account: StoredAccount) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        os.chmod(self.home, 0o700)
        self._write_account(self.service_path(pid, service), account)

    def delete_service(self, pid: str, service: str) -> bool:
        p = self.service_path(pid, service)
        try:
            p.unlink()
        except FileNotFoundError:
            return False
        return True

    def list_services(self, pid: str) -> list[str]:
        self.path(pid)
        d = self.home / pid
        if not d.is_dir():
            return []
        return sorted(p.stem for p in d.glob("*.tok") if _SVC.match(p.stem))

    def import_plain(self, pid: str, path: Path | str) -> StoredAccount:
        """Save the refresh token from a legacy plaintext ``tokens.json`` into the encrypted store for ``pid``.

        Reads ``refresh_token``, ``scopes`` and ``updated_at``; the legacy access token is not kept (a fresh one is
        fetched on first use). The legacy file is left in place; delete it yourself once the import is verified.
        Nothing read from the file is printed or put in an error.
        """
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            rt = data["refresh_token"]
            if not isinstance(rt, str) or not rt:
                raise ValueError
            scopes = data.get("scopes") or ()
            if isinstance(scopes, str):
                scopes = scopes.split()
            acct = StoredAccount(rt, str(data.get("email", "")), tuple(str(x) for x in scopes),
                                 str(data.get("updated_at") or datetime.now().astimezone().isoformat(timespec="seconds")))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise TokenStoreError(f"{path} is not a usable Google token file") from None
        self.save(pid, acct)
        return acct

    def delete(self, pid: str) -> bool:
        p = self.path(pid)
        try:
            p.unlink()
        except FileNotFoundError:
            return False
        return True
