"""Driver and passenger profiles: name, role and the phone number that receives one-time codes.

``profiles.json`` in the data directory holds only the id, name, role and the last four digits of the number.
Full numbers live in the encrypted vault as ``PHONE_<id>``, and the driver profile's number is also stored as
``DRIVER_PHONE``, which the payment one-time-code path reads. Logs show the last four digits only.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from .. import vault

log = logging.getLogger("profiles")

FILE = "profiles.json"
DRIVER_KEY = "DRIVER_PHONE"
_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_STRIP = re.compile(r"[\s\-().]")


def normalise_phone(raw: str) -> str:
    """``"+91 98765-43210"`` becomes ``"+919876543210"``; ``ValueError`` unless it is ``+`` and 8-15 digits."""
    s = _STRIP.sub("", raw or "")
    if not s.startswith("+"):
        raise ValueError("Start the number with + and the country code")
    digits = s[1:]
    if not digits.isascii() or not digits.isdigit():
        raise ValueError("Use digits only after the +")
    if digits[0] == "0":
        raise ValueError("The country code cannot start with 0")
    if not 8 <= len(digits) <= 15:
        raise ValueError("A phone number has 8 to 15 digits after the +")
    return "+" + digits


@dataclass
class Profile:
    id: str
    name: str
    role: Literal["driver", "passenger"]
    phone_last4: str = ""
    face_id: str = ""               # the DriveOS face profile (driver id) whose F455 user is this person


class Profiles:
    def __init__(self, data_dir: Path, *, vault_root: Path, cfg, key: Path | None = None, engine=None) -> None:
        self.path = Path(data_dir) / FILE
        self._vault = vault.vault_path(Path(vault_root))
        self._key = key
        self._cfg = cfg
        self.engine = engine                    # optional; anything with ``.payment.phone``
        self._lock = threading.RLock()
        self._items: dict[str, Profile] = {}
        self._load()

    # ── storage ──
    def _load(self) -> None:
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("profiles unreadable (%s); starting empty", type(e).__name__)
            return
        for r in rows if isinstance(rows, list) else []:
            try:
                p = Profile(str(r["id"]), str(r["name"]), r["role"], str(r.get("phone_last4", "")),
                            str(r.get("face_id") or ""))
            except (KeyError, TypeError):
                continue
            if p.role in ("driver", "passenger") and _ID.match(p.id):
                self._items[p.id] = p

    def _save(self) -> None:
        rows = [asdict(p) for p in self._items.values()]
        vault._write_private(self.path, json.dumps(rows, indent=2).encode())

    def _apply(self, changes: dict[str, str | None]) -> None:
        """Mirror a vault change into the running app: ``cfg`` and the payment one-time-code number."""
        for k, v in changes.items():
            self._cfg.set(k, v)
        pay = getattr(self.engine, "payment", None)
        if pay is not None and DRIVER_KEY in changes and changes[DRIVER_KEY]:
            pay.phone = changes[DRIVER_KEY]

    # ── public view ──
    def all(self) -> list[dict]:
        """Profiles for display: never the full number."""
        with self._lock:
            return [{**asdict(p), "phone_masked": f"•••• {p.phone_last4}" if p.phone_last4 else ""}
                    for p in self._items.values()]

    # ── edits ──
    def upsert(self, id: str, name: str, role: str) -> Profile:
        """Create a profile or edit its name. Name edits need no Face ID.

        Changing who is the driver moves ``DRIVER_PHONE`` (where payment codes go), so it is refused here and done
        only by ``make_driver`` after the Face ID gate. A new profile may be the driver only when there is none yet.
        """
        if not _ID.match(id or ""):
            raise ValueError("Profile id must be 1-32 letters, digits, - or _")
        name = (name or "").strip()
        if not name:
            raise ValueError("Enter a name")
        if role not in ("driver", "passenger"):
            raise ValueError("Role must be driver or passenger")
        with self._lock:
            cur = self._items.get(id)
            has_driver = any(o.role == "driver" and o.id != id for o in self._items.values())
            role_change = cur is not None and cur.role != role
            if role_change or (cur is None and role == "driver" and has_driver):
                raise ValueError("Changing who is the driver needs Face ID")
            p = Profile(id, name, role, cur.phone_last4 if cur else "",  # type: ignore[arg-type]
                        cur.face_id if cur else "")
            self._items[id] = p
            self._save()
            return p

    def make_driver(self, id: str) -> None:
        """Make ``id`` the driver and point ``DRIVER_PHONE`` at its number. Call only after the Face ID gate."""
        with self._lock:
            p = self._items.get(id)
            if p is None:
                raise KeyError(id)
            number = vault.read(self._vault, self._key).get(f"PHONE_{id}") or None
            changes: dict[str, str | None] = {DRIVER_KEY: number}
            vault.update(changes, self._vault, self._key)
            for other in self._items.values():
                other.role = "driver" if other.id == id else "passenger"
            self._save()
            self._apply(changes)
            log.info("profile %s is now the driver", id)

    def link_face(self, id: str, face_id: str) -> None:
        """Point ``id`` at a DriveOS face profile. Call only after the Face ID gate. A face belongs to one profile."""
        if not _ID.match(face_id or ""):
            raise ValueError("Choose a face from the list")
        with self._lock:
            p = self._items.get(id)
            if p is None:
                raise KeyError(id)
            self.check_face_free(id, face_id)
            p.face_id = face_id
            self._save()
            log.info("profile %s linked to face profile %s", id, face_id)
        self._announce_change()

    def unlink_face(self, id: str) -> None:
        """Clear the face link. Call only after the Face ID gate with the currently linked face."""
        with self._lock:
            p = self._items.get(id)
            if p is None:
                raise KeyError(id)
            p.face_id = ""
            self._save()
            log.info("profile %s unlinked from its face", id)
        self._announce_change()

    def _announce_change(self) -> None:
        """Tell the event bus that a face link changed (presence re-checks who is in the seat)."""
        bus = getattr(self.engine, "events", None)
        if bus is not None:
            bus.publish("profiles.changed", {})

    def linked_to(self, face_id: str) -> str | None:
        """The person profile id that is linked to this face-tab profile, or None."""
        with self._lock:
            return next((o.id for o in self._items.values() if face_id and o.face_id == face_id), None)

    def check_face_free(self, id: str, face_id: str) -> None:
        with self._lock:
            for o in self._items.values():
                if o.id != id and o.face_id == face_id:
                    raise ValueError(f"That face is already linked to {o.name}")

    def set_phone(self, id: str, e164: str) -> None:
        """Store the number. Call only after every gate in the phone-change flow has passed."""
        number = normalise_phone(e164)
        with self._lock:
            p = self._items.get(id)
            if p is None:
                raise KeyError(id)
            changes: dict[str, str | None] = {f"PHONE_{id}": number}
            if p.role == "driver":
                changes[DRIVER_KEY] = number
            vault.update(changes, self._vault, self._key)
            p.phone_last4 = number[-4:]
            self._save()
            self._apply(changes)
            log.info("phone set for profile %s (•••• %s)", id, p.phone_last4)

    def remove(self, id: str) -> None:
        with self._lock:
            p = self._items.get(id)
            if p is None:
                return
            changes: dict[str, str | None] = {f"PHONE_{id}": None}
            if p.role == "driver":
                changes[DRIVER_KEY] = None
            vault.update(changes, self._vault, self._key)
            del self._items[id]
            self._save()
            self._apply(changes)
            log.info("profile %s removed", id)
