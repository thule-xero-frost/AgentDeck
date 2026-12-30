"""AgentDeck ASGI application."""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from starlette.datastructures import Headers, MutableHeaders, URL
from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import config, db
from .events import broker
from .routers import agents, alarms, alerts, auth, board, messages, rooms, system, tasks, workflows
from .services import auth_service, message_service, update_service
from .services.alarm_service import AlarmScheduler
from .services.codex_queue import Wakeups

_HOST = re.compile(r"(?:(localhost|127\.0\.0\.1|\[::1\]|testserver)(?::([0-9]{1,5}))?|::1)",
                   re.ASCII | re.I)
_ORIGIN = re.compile(r"^http://(localhost|127\.0\.0\.1|\[::1\]|testserver)(?::([0-9]{1,5}))?$",
                     re.ASCII | re.I)
_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _api(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


def _same_port(port_a: str | None, port_b: str | None) -> bool:
    return (port_a or "80") == (port_b or "80")


class LocalHost:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers_obj = Headers(scope=scope)
        hosts = headers_obj.getlist("host")
        match = _HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
        if not match or (match[2] and not 0 < int(match[2]) <= 65535):
            await PlainTextResponse("Invalid Host", 400)(scope, receive, send)
            return
        host_name = (match[1] or "::1").lower()
        host_port = match[2]

        # Defense-in-depth CSRF protection against cross-site browser requests
        if scope["method"] in _MUTATING_METHODS:
            sec_sites = headers_obj.getlist("sec-fetch-site")
            if len(sec_sites) > 1 or (
                sec_sites and sec_sites[0].strip().lower() not in ("same-origin", "none")
            ):
                await PlainTextResponse("Cross-site request blocked", 403)(scope, receive, send)
                return
            origins = headers_obj.getlist("origin")
            if len(origins) > 1:
                await PlainTextResponse("Forbidden Origin", 403)(scope, receive, send)
                return
            if origins:
                omatch = _ORIGIN.fullmatch(origins[0].strip())
                if (
                    not omatch
                    or (omatch[2] and not 0 < int(omatch[2]) <= 65535)
                    or omatch[1].lower() != host_name
                    or not _same_port(omatch[2], host_port)
                ):
                    await PlainTextResponse("Forbidden Origin", 403)(scope, receive, send)
                    return

        if (host_name in ("127.0.0.1", "[::1]", "::1") and scope["method"] in ("GET", "HEAD")
                and not _api(scope["path"])):
            destination = URL(scope=scope).replace(hostname="localhost")
            await RedirectResponse(str(destination), 307)(scope, receive, send)
            return

        async def without_cookies(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "set-cookie" in headers:
                    del headers["set-cookie"]
            await send(message)

        await self.app(scope, receive, without_cookies)


class WebApp(StaticFiles):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not (Path(self.directory) / "index.html").is_file():
            await PlainTextResponse("Not Found", 404)(scope, receive, send)
            return
        await super().__call__(scope, receive, send)

    async def get_response(self, path: str, scope: Scope):
        if _api(scope["path"]):
            raise HTTPException(404)
        is_html = path in ("", ".", "index.html")
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            is_html = True
            response = await super().get_response("index.html", scope)
        if is_html:
            response.headers["Cache-Control"] = "no-store"
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    rooms.workspace(rooms.get_room(config.DEFAULT_ROOM_SLUG), uploads=True)
    broker.reset_shutdown()
    broker.bind_loop(asyncio.get_running_loop())
    previous = message_service.wakeups
    app.state.codex = message_service.wakeups = Wakeups()
    app.state.alarms = AlarmScheduler()
    try:
        await app.state.alarms.start()
        update_service.start_background_checker()
        update_service.start_auto_web_rebuild()
        yield
    finally:
        update_service.stop_background_checker()
        await app.state.alarms.close()
        broker.begin_shutdown()
        message_service.wakeups = previous
        auth_service.lock()
        await app.state.codex.close()


def create_app() -> FastAPI:
    application = FastAPI(title="AgentDeck", lifespan=lifespan)
    application.add_middleware(LocalHost)
    for module in (auth, rooms, messages, agents, board, tasks, workflows, alarms, alerts, system):
        application.include_router(module.router)
    application.mount(
        "/", WebApp(directory=config.WEB_DIST_DIR, html=True, check_dir=False), name="web"
    )
    return application


app = create_app()
