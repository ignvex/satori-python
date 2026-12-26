from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from loguru import logger

from satori.element import Custom, E, Element, conv_bool
from satori.model import Channel, ChannelType, Login, MessageObject, User
from satori.parser import Element as RawElement
from satori.parser import parse

from .utils import MilkyNetwork, decode_guild, decode_guild_channel_id, decode_member, get_scene_and_peer, user_avatar

_BASE64_RE = re.compile(r"^data:([\w/.+-]+);base64,")
_DST_UIN_RE = re.compile(r"[?&]dst_uin=(\d+)")


def _extract_raw_text(elements: Sequence[RawElement]) -> str:
    parts: list[str] = []
    for elem in elements:
        if elem.type == "text":
            parts.append(str(elem.attrs.get("text", "")))
        elif elem.type == "br":
            parts.append("\n")
        elif elem.children:
            parts.append(_extract_raw_text(elem.children))
    return "".join(parts)


@dataclass
class State:
    type: Literal["message", "reply", "forward"]
    children: list[dict[str, Any]] = field(default_factory=list)
    author: dict[str, Any] = field(default_factory=dict)


class MilkyMessageEncoder:
    def __init__(self, login: Login, net: MilkyNetwork, channel_id: str):
        self.login = login
        self.net = net
        self.channel_id = channel_id
        self.segments: list[dict[str, Any]] = []
        self.stack = [State("message")]
        self.results: list[MessageObject] = []

    async def send_forward(self):
        if not self.stack[0].children:
            return
        scene, peer_id = get_scene_and_peer(self.channel_id)
        seg = {"type": "forward", "data": {"messages": self.stack[0].children}}
        if scene == "group":
            resp = await self.net.call_api("send_group_message", {"group_id": peer_id, "message": [seg]})
        else:
            resp = await self.net.call_api("send_private_message", {"user_id": peer_id, "message": [seg]})
        if resp:
            channel_type = ChannelType.TEXT if scene == "group" else ChannelType.DIRECT
            channel_id = str(peer_id) if scene == "group" else self.channel_id
            channel = Channel(channel_id, channel_type)
            created_at = datetime.fromtimestamp(resp.get("time", datetime.now().timestamp()))
            message = MessageObject(str(resp.get("message_seq", "")), "", channel=channel, created_at=created_at)
            self.results.append(message)

    def _resolve_uri(self, uri: str) -> str:
        uri = self.net.resolve_internal_uri(uri)
        if match := _BASE64_RE.match(uri):
            return f"base64://{uri[len(match.group(0)) :]}"
        return uri

    async def _send_file(self, attrs: dict[str, Any]):
        uri = attrs.get("src") or attrs.get("url")
        if not uri:
            return
        name = attrs.get("title") or uri.split("/")[-1]
        uri = self._resolve_uri(uri)
        scene, peer_id = get_scene_and_peer(self.channel_id)
        if scene == "group":
            await self.net.call_api(
                "upload_group_file",
                {
                    "group_id": peer_id,
                    "file_uri": uri,
                    "file_name": name,
                },
            )
        else:
            await self.net.call_api(
                "upload_private_file",
                {
                    "user_id": peer_id,
                    "file_uri": uri,
                    "file_name": name,
                },
            )
        self.results.append(MessageObject("", ""))

    async def send(self, content: str) -> list[MessageObject]:
        raw_elements = parse(content)
        await self.render(raw_elements)
        await self.flush()
        return self.results

    async def render(self, elements: Sequence[RawElement]):
        for element in elements:
            await self.visit(element)

    async def visit(self, element: RawElement):
        type_ = element.type
        attrs = element.attrs
        children = element.children
        match type_:
            case "text":
                text = attrs.get("text", "")
                if not self.segments or self.segments[-1]["type"] != "text":
                    self.segments.append({"type": "text", "data": {"text": text}})
                else:
                    self.segments[-1]["data"]["text"] += text
            case "br":
                if not self.segments or self.segments[-1]["type"] != "text":
                    self.segments.append({"type": "text", "data": {"text": "\n"}})
                else:
                    self.segments[-1]["data"]["text"] += "\n"
            case "p":
                prev = self.segments[-1] if self.segments else None
                if prev and prev["type"] == "text":
                    if not prev["data"]["text"].endswith("\n"):
                        prev["data"]["text"] += "\n"
                else:
                    self.segments.append({"type": "text", "data": {"text": "\n"}})
                await self.render(children)
                if self.segments and self.segments[-1]["type"] == "text":
                    if not self.segments[-1]["data"]["text"].endswith("\n"):
                        self.segments[-1]["data"]["text"] += "\n"
                else:
                    self.segments.append({"type": "text", "data": {"text": "\n"}})
            case "at":
                if attrs.get("type") in ("all", "here"):
                    self.segments.append({"type": "mention_all", "data": {}})
                elif "id" in attrs:
                    target = attrs["id"]
                    self.segments.append({"type": "mention", "data": {"user_id": int(target)}})
            case "sharp":
                if "id" in attrs:
                    self.segments.append({"type": "text", "data": {"text": str(attrs["id"])}})
            case "a":
                await self.render(children)
                if "href" in attrs:
                    if not self.segments or self.segments[-1]["type"] != "text":
                        self.segments.append({"type": "text", "data": {"text": f" ({attrs['href']})"}})
                    else:
                        self.segments[-1]["data"]["text"] += f" ({attrs['href']})"
            case "img" | "image":
                uri = attrs.get("src") or attrs.get("url")
                if not uri:
                    return
                uri = self._resolve_uri(uri)
                sub_type = "normal"
                for t in ("sub_type", "subType", "milky:sub-type", "milky:subType"):
                    if t in attrs:
                        sub_type = attrs[t]
                        break
                summary = None
                for t in ("summary", "alt", "milky:summary", "title"):
                    if t in attrs:
                        summary = attrs[t]
                        break
                img_data: dict[str, Any] = {"uri": uri, "sub_type": sub_type}
                if summary is not None:
                    img_data["summary"] = summary
                self.segments.append({"type": "image", "data": img_data})
            case "audio":
                uri = attrs.get("src") or attrs.get("url")
                if not uri:
                    return
                uri = self._resolve_uri(uri)
                self.segments.append({"type": "record", "data": {"uri": uri}})
            case "video":
                uri = attrs.get("src") or attrs.get("url")
                if not uri:
                    return
                uri = self._resolve_uri(uri)
                payload = {"uri": uri}
                if poster := attrs.get("poster"):
                    payload["thumb_uri"] = self._resolve_uri(poster)
                self.segments.append({"type": "video", "data": payload})
            case "milky:face" | "emoji":
                if "id" not in attrs:
                    return
                raw_id = str(attrs["id"])
                if ":" in raw_id:
                    _, emj_id = raw_id.split(":", 1)
                else:
                    emj_id = raw_id
                raw_large = None
                for k in ("milky:is-large", "milky:isLarge", "isLarge"):
                    if k in attrs:
                        raw_large = attrs[k]
                        break
                if raw_large is None:
                    is_large = False
                elif isinstance(raw_large, (bool, str)):
                    try:
                        is_large = conv_bool(raw_large)
                    except ValueError:
                        is_large = bool(raw_large)
                else:
                    is_large = bool(raw_large)
                self.segments.append({"type": "face", "data": {"face_id": emj_id, "is_large": is_large}})
            case "file":
                await self.flush()
                await self._send_file(attrs)
            case "milky:light_app" | "milky:light-app":
                json_payload = attrs.get("json_payload") or attrs.get("jsonPayload")
                if json_payload is not None:
                    await self.flush()
                    self.segments.append({"type": "light_app", "data": {"json_payload": json_payload}})
                    await self.flush()
            case "markdown" | "milky:markdown":
                md_text = attrs.get("content") or _extract_raw_text(children)
                if md_text:
                    await self.flush()
                    self.segments.append({"type": "markdown", "data": {"content": md_text}})
                    await self.flush()
            case "author":
                self.stack[0].author.update(attrs)
            case "quote":
                if "id" in attrs:
                    await self.flush()
                    self.segments.append({"type": "reply", "data": {"message_seq": int(attrs["id"])}})
            case "message":
                await self.flush()
                if "forward" in attrs:
                    self.stack.insert(0, State("forward"))
                    await self.render(children)
                    await self.flush()
                    self.stack.pop(0)
                    await self.send_forward()
                elif "id" in attrs:
                    self.stack[0].author["seq"] = int(attrs["id"])
                    await self.flush()
                else:
                    payload = {}
                    if "name" in attrs:
                        payload["name"] = attrs["name"]
                    if "nickname" in attrs:
                        payload["name"] = attrs["nickname"]
                    if "username" in attrs:
                        payload["name"] = attrs["username"]
                    if "userId" in attrs or "user_id" in attrs:
                        payload["id"] = int(attrs.get("userId") or attrs["user_id"])
                    if "time" in attrs:
                        payload["time"] = int(attrs["time"])
                    self.stack[0].author.update(payload)
                    await self.render(children)
                    await self.flush()
            case _:
                await self.render(children)

    async def flush(self):
        while self.segments:
            first = self.segments[0]
            if first["type"] != "text":
                break
            first["data"]["text"] = first["data"]["text"].lstrip()
            if first["data"]["text"]:
                break
            self.segments.pop(0)

        while self.segments:
            last = self.segments[-1]
            if last["type"] != "text":
                break
            last["data"]["text"] = last["data"]["text"].rstrip()
            if last["data"]["text"]:
                break
            self.segments.pop()

        slot = self.stack[0]
        type_, author = slot.type, slot.author
        if not self.segments and "seq" not in author:
            slot.author.clear()
            return
        scene, peer_id = get_scene_and_peer(self.channel_id)
        if type_ == "forward":
            if "seq" in author:
                origin = await self.net.call_api(
                    "get_message", {"message_scene": scene, "peer_id": peer_id, "message_seq": author["seq"]}
                )
                msg_data = (origin or {}).get("message") or {}
                if msg_data:
                    segments = msg_data.get("segments") or []
                    group_member = msg_data.get("group_member") or {}
                    friend = msg_data.get("friend") or {}
                    nickname = (
                        friend.get("nickname")
                        or group_member.get("card")
                        or group_member.get("nickname")
                        or str(msg_data.get("sender_id", ""))
                    )
                    self.stack[1].children.append(
                        {
                            "user_id": msg_data["sender_id"],
                            "sender_name": nickname,
                            "segments": await self.sendable(segments),
                            "time": msg_data["time"],
                        }
                    )
            else:
                self.stack[1].children.append(
                    {
                        "user_id": int(author.get("id", self.login.id)),
                        "sender_name": author.get("name", self.login.user.name or self.login.id),
                        "segments": self.segments,
                        "time": int(author.get("time", datetime.now().timestamp())),
                    }
                )
            self.segments = []
            slot.author.clear()
            return

        if scene == "group":
            resp = await self.net.call_api("send_group_message", {"group_id": peer_id, "message": self.segments})
        else:
            resp = await self.net.call_api("send_private_message", {"user_id": peer_id, "message": self.segments})
        if resp:
            channel_type = ChannelType.TEXT if scene == "group" else ChannelType.DIRECT
            channel_id = str(peer_id) if scene == "group" else self.channel_id
            channel = Channel(channel_id, channel_type)
            created_at = datetime.fromtimestamp(resp.get("time", datetime.now().timestamp()))
            message = MessageObject(str(resp.get("message_seq", "")), "", channel=channel, created_at=created_at)
            self.results.append(message)
        self.segments = []
        slot.author.clear()

    async def sendable(self, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        new: list[dict[str, Any]] = []
        for seg in segments:
            seg_type = seg.get("type")
            seg_data = seg.get("data") or {}
            if seg_type in ("image", "record", "video") and "resource_id" in seg_data and not seg_data.get("uri"):
                uri = seg_data.get("temp_url") or (
                    await self.net.call_api("get_resource_temp_url", {"resource_id": seg_data["resource_id"]})
                ).get("url")
                if not uri:
                    continue
                out_data: dict[str, Any] = {"uri": uri}
                if seg_type == "image":
                    if "sub_type" in seg_data:
                        out_data["sub_type"] = seg_data["sub_type"]
                    if seg_data.get("summary") is not None:
                        out_data["summary"] = seg_data["summary"]
                elif seg_type == "video" and seg_data.get("thumb_uri"):
                    out_data["thumb_uri"] = seg_data["thumb_uri"]
                new.append({"type": seg_type, "data": out_data})
            elif seg_type == "forward" and "forward_id" in seg_data:
                forward_id = seg_data["forward_id"]
                messages = (await self.net.call_api("get_forwarded_messages", {"forward_id": forward_id})).get(
                    "messages"
                ) or []
                out_messages = []
                for msg in messages:
                    item: dict[str, Any] = {
                        "user_id": int(msg.get("user_id") or msg.get("sender_id") or self.login.id),
                        "sender_name": msg.get("sender_name") or "",
                        "segments": await self.sendable(msg.get("segments") or []),
                    }
                    if msg.get("time") is not None:
                        item["time"] = msg["time"]
                    out_messages.append(item)
                new.append({"type": "forward", "data": {"messages": out_messages}})
            elif seg_type in ("market_face", "light_app", "xml"):
                continue
            else:
                new.append(seg)
        return new


async def decode_message(net: MilkyNetwork, payload: dict) -> MessageObject:
    elements = await _decode_segments(net, payload, payload.get("segments") or [])
    guild_id, channel_id = decode_guild_channel_id(payload)
    channel_type = ChannelType.TEXT if guild_id else ChannelType.DIRECT
    channel_name = None
    guild = None
    member = None
    if payload["message_scene"] == "group":
        group_info = payload.get("group")
        if group_info:
            guild = decode_guild(group_info)
            channel_name = group_info.get("group_name")
        member_info = payload.get("group_member")
        if member_info:
            member = decode_member(member_info)
    elif payload["message_scene"] == "friend":
        friend_info = payload.get("friend")
        if friend_info:
            channel_name = friend_info.get("nickname")
    elif payload["message_scene"] == "temp":
        group_info = payload.get("group")
        if group_info:
            guild = decode_guild(group_info)
    channel = Channel(channel_id, channel_type, channel_name)

    user_name = None
    if payload["message_scene"] == "group":
        member_info = payload.get("group_member")
        if member_info:
            user_name = member_info.get("nickname")
    elif payload["message_scene"] == "friend":
        friend_info = payload.get("friend")
        if friend_info:
            user_name = friend_info.get("nickname")
    user = User(str(payload["sender_id"]), user_name, avatar=user_avatar(payload["sender_id"]))

    message = MessageObject(
        str(payload["message_seq"]),
        "".join(str(elem) for elem in elements),
        channel=channel,
        guild=guild,
        member=member,
        user=user,
        created_at=datetime.fromtimestamp(payload["time"]),
    )
    message.message = elements
    return message


async def _decode_segments(net: MilkyNetwork, payload: dict, segments: Sequence[dict]) -> list[Element]:
    result: list[Element] = []
    for segment in segments:
        seg_type: str | None = segment.get("type")
        data: dict = segment.get("data", {})
        match seg_type:
            case "text":
                result.append(E.text(data.get("text", "")))
            case "mention":
                if data.get("user_id") is not None:
                    result.append(E.at(str(data["user_id"]), name=data.get("name")))
            case "mention_all":
                result.append(E.at_all())
            case "face":
                if data.get("face_id") is not None:
                    result.append(
                        E.emoji.unpack({"id": str(data["face_id"]), "milky:is-large": data.get("is_large", False)})
                    )
            case "image":
                result.append(
                    E.image(
                        await _resource_url(net, data),
                        width=data.get("width", None),
                        height=data.get("height", None),
                        extra={"milky:subType": data.get("sub_type"), "milky:summary": data.get("summary")},
                    )
                )
            case "record":
                raw_dur = data.get("duration")
                result.append(
                    E.audio(
                        await _resource_url(net, data),
                        duration=float(raw_dur) if raw_dur is not None else None,
                    )
                )
            case "video":
                raw_dur = data.get("duration")
                result.append(
                    E.video(
                        await _resource_url(net, data),
                        width=data.get("width", None),
                        height=data.get("height", None),
                        duration=float(raw_dur) if raw_dur is not None else None,
                    )
                )
            case "file":
                try:
                    if payload["message_scene"] == "group":
                        url = (
                            await net.call_api(
                                "get_group_file_download_url",
                                {"group_id": payload["peer_id"], "file_id": data.get("file_id")},
                            )
                        )["download_url"]
                    else:
                        url = (
                            await net.call_api(
                                "get_private_file_download_url",
                                {
                                    "user_id": payload["peer_id"],
                                    "file_id": data.get("file_id"),
                                    "file_hash": data.get("file_hash"),
                                },
                            )
                        )["download_url"]
                except Exception as e:
                    logger.opt(exception=e).warning(f"Failed to fetch file download url for {data.get('file_id')}")
                    url = ""
                result.append(
                    E.file(
                        url,
                        name=data.get("file_name", None),
                        extra={"milky:fileSize": data.get("file_size"), "milky:fileHash": data.get("file_hash")},
                    )
                )
            case "reply":
                seq = data.get("message_seq")
                if seq is not None:
                    quote = await _decode_reply(net, payload, data, int(seq))
                    if quote:
                        result.append(quote)
            case "forward":
                forward_id = data.get("forward_id")
                if forward_id is not None:
                    if not net.fetch_forward_message:
                        result.append(E.message(forward_id, content=[], forward=True))
                        continue
                    try:
                        messages = (await net.call_api("get_forwarded_messages", {"forward_id": forward_id}))[
                            "messages"
                        ]
                    except Exception as e:
                        logger.opt(exception=e).error(
                            f"Failed to fetch forwarded messages for forward_id {forward_id}: {payload}"
                        )
                        messages = []
                    forward_elements = []
                    for msg in messages:
                        sender_name = msg.get("sender_name")
                        avatar = msg.get("avatar_url")
                        raw_uid = msg.get("sender_id") or msg.get("user_id")
                        if not raw_uid and isinstance(avatar, str):
                            if m := _DST_UIN_RE.search(avatar):
                                raw_uid = m.group(1)
                        uid_str = str(raw_uid) if raw_uid is not None else None
                        if not uid_str or uid_str == "0":
                            uid_str = None
                        content = await _decode_segments(net, payload, msg.get("segments") or [])
                        content.insert(0, E.author(uid_str, sender_name, avatar))
                        msg_seq = msg.get("message_seq")
                        forward_elements.append(
                            E.message(str(msg_seq) if msg_seq is not None else None, content=content)
                        )
                    result.append(E.message(forward_id, content=forward_elements, forward=True))
            case _:
                elem = Custom(f"milky:{seg_type}", data)
                if seg_type == "market_face" and data.get("url"):
                    elem.children.append(
                        E.image(data["url"], extra={"milky:subType": "sticker", "milky:summary": data.get("summary")})
                    )
                result.append(elem)
    return result


async def _decode_reply(net: MilkyNetwork, payload: dict, data: dict, message_seq: int) -> Element | None:
    if all(k in data for k in ("sender_id", "time", "segments")) and data["segments"]:
        user = User(str(data["sender_id"]), data.get("sender_name"), avatar=user_avatar(data["sender_id"]))
        elements = await _decode_segments(net, payload, data["segments"])
        content = []
        if user:
            content.append(E.author(user.id, user.name, user.avatar))
        content.extend(elements)
        return E.quote(str(message_seq), content=content)
    try:
        response = await net.call_api(
            "get_message",
            {
                "message_scene": payload["message_scene"],
                "peer_id": payload["peer_id"],
                "message_seq": message_seq,
            },
        )
    except Exception as e:
        logger.opt(exception=e).error(f"Failed to fetch message {message_seq} for reply: {payload}")
        return None
    if not response or "message" not in response:
        return None
    quoted = await decode_message(net, response["message"])
    content = []
    if quoted.user:
        content.append(E.author(quoted.user.id, quoted.user.name, quoted.user.avatar))
    content.extend(quoted.message)
    return E.quote(str(message_seq), content=content)


async def _resource_url(net: MilkyNetwork, data: dict) -> str:
    for key in ("uri", "url", "temp_url"):
        if val := data.get(key):
            return str(val)
    if res_id := data.get("resource_id"):
        try:
            resp = await net.call_api("get_resource_temp_url", {"resource_id": res_id})
            return str(resp.get("url") or "")
        except Exception as e:
            logger.opt(exception=e).warning(f"Failed to resolve resource temp url for {res_id}")
    return ""
