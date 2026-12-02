#!/usr/bin/env python3
"""Hint when the user lacks the group that owns the GPS / F455 serial devices. Stdlib only; always exits 0."""
import glob
import grp
import os
import pwd
import sys

PATTERNS = ("/dev/ttyUSB*", "/dev/ttyACM*")


def hint(device_group: str, user_groups: set[str], user: str) -> str | None:
    if device_group in user_groups:
        return None
    return f"sudo usermod -aG {device_group} {user}   (then log out and back in)"


def _devices() -> list[str]:
    override = os.environ.get("SERIAL_DEVICES")
    if override is not None:
        return override.split()
    return sorted(p for pat in PATTERNS for p in glob.glob(pat))


def _user_groups(user: str) -> set[str]:
    gids = set(os.getgroups()) | {os.getgid(), pwd.getpwuid(os.getuid()).pw_gid}
    names = {grp.getgrgid(g).gr_name for g in gids if _has_group(g)}
    names |= {g.gr_name for g in grp.getgrall() if user in g.gr_mem}
    return names


def _has_group(gid: int) -> bool:
    try:
        grp.getgrgid(gid)
        return True
    except KeyError:
        return False


def _needs_group(gid: int, mode: int) -> bool:
    """True when joining the owning group would grant access that others lack."""
    if gid == 0 or mode & 0o060 != 0o060 or mode & 0o006 == 0o006:
        return False
    return True


def main() -> int:
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
        groups = _user_groups(user)
        seen: set[str] = set()
        for dev in _devices():
            try:
                st = os.stat(dev)
                group = grp.getgrgid(st.st_gid).gr_name
            except (OSError, KeyError):
                continue
            if not _needs_group(st.st_gid, st.st_mode):
                continue
            line = hint(group, groups, user)
            if line and line not in seen:
                seen.add(line)
                print(line)
    except Exception:  # advisory only; never block setup
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
