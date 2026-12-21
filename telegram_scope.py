"""Optional host-owner binding shared by both Telegram mirror directions.

POCKET_TELEGRAM_OWNER_ID is a Telegram user/private-chat id, never a bot
allowlist. An explicitly invalid binding fails closed. Unconfigured hosts keep
their existing behavior; multi-user bots must configure this binding.
"""
from __future__ import annotations

import os
import re


def owner_id() -> str | None:
    raw = os.environ.get("POCKET_TELEGRAM_OWNER_ID")
    if raw is None:
        return None
    value = raw.strip()
    return value if re.fullmatch(r"[1-9][0-9]*", value) else ""


def allows_chat(chat_id, chat_type=None) -> bool:
    owner = owner_id()
    if owner is None:
        return True
    return bool(owner and str(chat_id or "") == owner
                and str(chat_type or "dm").lower() in ("dm", "private"))


def allows_session_key(key: str) -> bool:
    if owner_id() is None:
        return True
    parts = str(key or "").split(":")
    return bool(len(parts) >= 5 and parts[0] == "agent"
                and parts[2] == "telegram" and allows_chat(parts[4], parts[3]))


def session_filter(con, alias: str = "s") -> tuple[str, list]:
    """SQL predicate for owner DMs across supported Hermes schemas.

Explicit chat metadata wins over fallback identity. Older owner sessions can
be recovered through session_key, or user_id when no chat identity exists.
Unknown identity and group chats are excluded when the binding is configured.
"""
    owner = owner_id()
    if owner is None:
        return "1", []
    if not owner:
        return "0", []
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias):
        raise ValueError("invalid SQL alias")
    cols = {row[1] for row in con.execute("PRAGMA table_info(sessions)")}
    cases, args = [], []
    if "chat_id" in cols:
        cases.append(f"WHEN NULLIF({alias}.chat_id, '') IS NOT NULL THEN {alias}.chat_id = ?")
        args.append(owner)
    if "session_key" in cols:
        cases.append(f"WHEN NULLIF({alias}.session_key, '') IS NOT NULL THEN "
                     f"({alias}.session_key LIKE ? OR {alias}.session_key LIKE ?)")
        args.extend([f"agent:%:telegram:dm:{owner}", f"agent:%:telegram:dm:{owner}:%"])
    if "user_id" in cols:
        cases.append(f"WHEN NULLIF({alias}.user_id, '') IS NOT NULL THEN {alias}.user_id = ?")
        args.append(owner)
    if not cases:
        return "0", []
    predicate = "(CASE " + " ".join(cases) + " ELSE 0 END)"
    if "chat_type" in cols:
        predicate += f" AND COALESCE(NULLIF({alias}.chat_type, ''), 'dm') IN ('dm','private')"
    return "(" + predicate + ")", args
