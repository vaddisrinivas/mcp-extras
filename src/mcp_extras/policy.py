"""Approval policy file — opt-in per-tool rules loaded from JSON.

Example (synthetic ids)::

    {
      "version": 1,
      "approver": "15550000001@c.us",
      "aliases": {"999000000001@lid": "15550000001@c.us"},
      "read_tools": ["list_messages"],
      "standing_tools": ["send_status_update"],
      "denied_tools": ["delete_chat"],
      "allowed_groups": ["120363000000000001@g.us"],
      "default": "approve"
    }

Decision order (first match wins):

1. ``denied_tools``  → ``deny`` (always wins, even over standing grants)
2. ``read_tools``    → ``read``      (auto-allow, not journaled)
3. any group id in the arguments not in ``allowed_groups`` → ``deny``
   (only when ``allowed_groups`` is present in the file)
4. ``standing_tools``→ ``standing``  (pre-approved effect, journaled)
5. otherwise ``default`` — ``"deny"`` (the default) or ``"approve"``
   (ask the approval engine).

Tool names match exactly.  A file that cannot be loaded or validated makes
the middleware deny every call (fail closed).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

__all__ = ["ApprovalPolicy", "PolicyError", "Verdict"]

Verdict = Literal["deny", "read", "standing", "approve"]

#: WhatsApp group JIDs; override with ``"group_id_pattern"`` in the file.
_DEFAULT_GROUP_PATTERN = r"[0-9]+(?:-[0-9]+)?@g\.us"
_MAX_POLICY_BYTES = 65536
_LIST_FIELDS = ("read_tools", "standing_tools", "denied_tools", "allowed_groups")


class PolicyError(ValueError):
    """Raised when a policy file is missing, unsafe or malformed."""


def _string_list(data: dict, name: str) -> frozenset[str]:
    value = data.get(name, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise PolicyError(f"policy field {name!r} must be a list of strings")
    return frozenset(value)


@dataclass(frozen=True)
class ApprovalPolicy:
    """Immutable approval policy.  Build with :meth:`from_dict` or :meth:`load`."""

    approver: str | None = None
    aliases: dict[str, str] = field(default_factory=dict)
    read_tools: frozenset[str] = frozenset()
    standing_tools: frozenset[str] = frozenset()
    denied_tools: frozenset[str] = frozenset()
    allowed_groups: frozenset[str] | None = None
    default: Literal["deny", "approve"] = "deny"
    group_id_pattern: str = _DEFAULT_GROUP_PATTERN
    fingerprint: str = ""

    # ── construction ──────────────────────────────────────────────────────

    @classmethod
    def from_dict(cls, data: Any) -> ApprovalPolicy:
        if not isinstance(data, dict):
            raise PolicyError("policy must be a JSON object")
        if data.get("version", 1) != 1:
            raise PolicyError("unsupported policy version")
        for name in _LIST_FIELDS:
            _string_list(data, name)
        aliases = data.get("aliases", {})
        if not isinstance(aliases, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in aliases.items()
        ):
            raise PolicyError("policy field 'aliases' must map strings to strings")
        approver = data.get("approver")
        if approver is not None and not isinstance(approver, str):
            raise PolicyError("policy field 'approver' must be a string")
        default = data.get("default", "deny")
        if default not in ("deny", "approve"):
            raise PolicyError("policy field 'default' must be 'deny' or 'approve'")
        pattern = data.get("group_id_pattern", _DEFAULT_GROUP_PATTERN)
        try:
            re.compile(pattern)
        except (re.error, TypeError) as exc:
            raise PolicyError(f"invalid group_id_pattern: {exc}") from None
        digest = hashlib.sha256(
            json.dumps(data, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        return cls(
            approver=approver,
            aliases=dict(aliases),
            read_tools=_string_list(data, "read_tools"),
            standing_tools=_string_list(data, "standing_tools"),
            denied_tools=_string_list(data, "denied_tools"),
            allowed_groups=(
                _string_list(data, "allowed_groups") if "allowed_groups" in data else None
            ),
            default=default,
            group_id_pattern=pattern,
            fingerprint=digest,
        )

    @classmethod
    def load(cls, path: str | Path, *, check_permissions: bool = False) -> ApprovalPolicy:
        """Load a JSON policy file.

        With ``check_permissions=True`` the file must be a regular file (not
        a symlink), owned by root or the current user, not writable by group
        or others, and at most 64 KiB.
        """
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as exc:
            raise PolicyError(f"cannot open policy file: {exc.strerror}") from None
        try:
            info = os.fstat(fd)
            if check_permissions and (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid not in {0, os.geteuid()}
                or info.st_mode & 0o022
            ):
                raise PolicyError("unsafe policy file permissions")
            if info.st_size > _MAX_POLICY_BYTES:
                raise PolicyError("policy file too large")
            raw = os.read(fd, _MAX_POLICY_BYTES + 1)
        finally:
            os.close(fd)
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise PolicyError(f"policy is not valid JSON: {exc}") from None
        return cls.from_dict(data)

    # ── evaluation ────────────────────────────────────────────────────────

    def resolve_id(self, identity: str) -> str:
        """Map an alias (e.g. a linked-device id) to its canonical identity."""
        return self.aliases.get(identity, identity)

    def groups_in(self, value: Any) -> set[str]:
        """All group ids referenced anywhere in *value* (nested strings)."""
        if isinstance(value, str):
            return set(re.findall(self.group_id_pattern, value))
        if isinstance(value, dict):
            children: Any = value.values()
        elif isinstance(value, list | tuple):
            children = value
        else:
            return set()
        found: set[str] = set()
        for child in children:
            found |= self.groups_in(child)
        return found

    def decide(self, tool_name: str, args: dict | None = None) -> Verdict:
        if tool_name in self.denied_tools:
            return "deny"
        if tool_name in self.read_tools:
            return "read"
        if self.allowed_groups is not None and self.groups_in(args or {}) - self.allowed_groups:
            return "deny"
        if tool_name in self.standing_tools:
            return "standing"
        return self.default
