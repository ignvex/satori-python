from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from satori import EventType
from satori.model import Event, Login, LoginStatus, MessageObject, User

from ..utils import MilkyNetwork, user_avatar

EventHandler = Callable[[Login, MilkyNetwork, dict], Awaitable[Event | None]]

event_handlers: dict[str, EventHandler] = {}


def optional_user(raw_uid: Any) -> User | None:
    if raw_uid is None or isinstance(raw_uid, bool):
        return None
    uid_str = str(raw_uid).strip()
    if not uid_str or uid_str == "0":
        return None
    return User(uid_str, avatar=user_avatar(uid_str))


def register_event(event_type: str):
    def decorator(func: EventHandler):
        event_handlers[event_type] = func
        return func

    return decorator


@register_event("bot_offline")
async def bot_offline(login, net, raw):
    login.status = LoginStatus.DISCONNECT
    reason = (raw.get("data") or {}).get("reason", "")
    return Event(
        EventType.LOGIN_UPDATED,
        datetime.fromtimestamp(raw.get("time", datetime.now().timestamp())),
        login=login,
        message=MessageObject("", reason),
    )
