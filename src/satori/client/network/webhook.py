from __future__ import annotations

import asyncio
from datetime import datetime

from aiohttp import ClientTimeout, web
from graia.amnesia.builtins.aiohttp import AiohttpClientService
from launart.manager import Launart
from loguru import logger

from satori.model import Event, LoginStatus, Meta, MetaPayload, Opcode
from satori.utils import decode

from ... import EventType
from ..config import WebhookInfo as WebhookInfo
from .base import BaseNetwork
from .util import validate_response


class WebhookNetwork(BaseNetwork[WebhookInfo]):
    required: set[str] = set()
    stages: set[str] = {"preparing", "blocking", "cleanup"}
    wsgi: web.Application | None = None

    @property
    def id(self):
        return f"satori/net/wh/{self.config.identity}#{id(self):x}"

    async def handle_request(self, req: web.Request):
        header = req.headers
        auth = header.get("Authorization", "")
        if self.config.token:
            if not auth.startswith("Bearer ") or auth[7:] != self.config.token:
                return web.Response(status=401)
        elif auth and not auth.startswith("Bearer"):
            return web.Response(status=401)
        op_code = int(header.get("Satori-OpCode", "0"))
        body = decode(await req.text())
        if op_code == Opcode.META:
            payload = MetaPayload.parse(body)
            self.proxy_urls = payload.proxy_urls
            for account in self.accounts.values():
                account.proxy_urls = payload.proxy_urls
            return web.Response()
        if op_code != Opcode.EVENT:
            return web.Response(status=202)
        # if "X-Platform" in header and "X-Self-ID" in header:
        #     platform = header["X-Platform"]
        #     self_id = header["X-Self-ID"]
        # elif "Satori-Platform" in header and "Satori-User-ID" in header:
        #     platform = header["Satori-Platform"]
        #     self_id = header["Satori-User-ID"]
        # else:
        #     return web.Response(status=400)
        try:
            event = Event.parse(body)
        except Exception as e:
            login_raw = body.get("login") if isinstance(body, dict) else None
            if isinstance(body, dict) and (
                "self_id" in body
                or (isinstance(login_raw, dict) and "self_id" in login_raw)
                or (
                    isinstance(login_raw, dict)
                    and isinstance(login_raw.get("user"), dict)
                    and "self_id" in login_raw["user"]
                )
            ):
                logger.warning(f"Failed to parse event: {body}\nCaused by {e!r}")
            else:
                logger.trace(f"Failed to parse event: {body}\nCaused by {e!r}")
            return web.Response(status=500, reason=f"Failed to parse event caused by {e!r}")
        else:
            self.sequence = event.sn
        asyncio.create_task(self.app.post(event, self))
        return web.Response()

    @property
    def alive(self):
        return self.wsgi is not None

    async def wait_for_available(self):
        await self.status.wait_for_available()

    async def launch(self, manager: Launart):
        site_started = False
        async with self.stage("preparing"):
            logger.info(f"starting server on {self.config.identity}")
            self.wsgi = web.Application(logger=logger)  # type: ignore
            self.wsgi.router.freeze = lambda: None  # monkey patch
            self.wsgi.router.add_post(self.config.path, self.handle_request)
            runner = web.AppRunner(self.wsgi)
            await runner.setup()
            site = web.TCPSite(runner, self.config.host, self.config.port)

        async with self.stage("blocking"):
            endpoint = self.config.api_base / "meta"
            headers = {
                "Content-Type": "application/json",
            }
            if self.config.token:
                headers["Authorization"] = f"Bearer {self.config.token}"
            aio = Launart.current().get_component(AiohttpClientService)

            async with aio.session.request(
                "POST",
                endpoint,
                json={},
                headers=headers,
                timeout=ClientTimeout(total=self.config.timeout or 300),
            ) as resp:
                data = await validate_response(resp)
                meta = Meta.parse(data)
            self.proxy_urls = meta.proxy_urls
            for login in meta.logins:
                if login.identifier in self.accounts:
                    await self.app.post(Event(EventType.LOGIN_UPDATED, datetime.now(), login), self)
                else:
                    await self.app.post(Event(EventType.LOGIN_ADDED, datetime.now(), login), self)
            await site.start()
            site_started = True
            await manager.status.wait_for_sigexit()
            logger.info(f"{self.id} Webhook server exiting...")
            self.close_signal.set()
            for v in list(self.app.accounts.values()):
                if v.self_info.identifier in self.accounts:
                    v.connected.clear()
                    v.self_info.status = LoginStatus.OFFLINE
                    await self.app.post(Event(EventType.LOGIN_REMOVED, datetime.now(), v.self_info), self)

        async with self.stage("cleanup"):
            if site_started:
                await site.stop()
            await runner.cleanup()
