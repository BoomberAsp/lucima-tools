"""An isolated desktop-core runtime for the authenticated browser gateway."""
from __future__ import annotations

import base64
import ctypes
import fcntl
import hmac
import json
import os
import re
import sys
import threading
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


READ_ONLY = {
    "/api/accounts", "/api/tasks", "/api/status", "/api/roster", "/api/inventory", "/api/logs/auto",
    "/api/logs", "/api/preferences", "/api/config", "/api/diagnostics/runtime", "/api/equipment-fit/items",
    "/api/equipment-fit/rank", "/api/arena/options", "/api/guild/quests", "/api/abyss/options",
    "/api/sweep/options", "/api/activity/options", "/api/store/options", "/api/voting/options",
    "/api/encyclopedia/catalog", "/api/encyclopedia/detail", "/api/encyclopedia/resources",
    "/api/resources/status", "/api/update/status",
}
GAME_POST = {
    "/api/tasks/auto", "/api/tasks/run", "/api/shop/reset", "/api/shop/buy", "/api/star-source/query",
    "/api/star-source/refresh", "/api/star-source/buy", "/api/customized-equip/action", "/api/store/buy",
    "/api/sweep/run", "/api/activity/run", "/api/activity/progress/run", "/api/activity/urgent/clear",
    "/api/abyss/run", "/api/abyss/rewards", "/api/guild/overview", "/api/guild/action",
    "/api/guild/store/buy", "/api/guild/quests/query", "/api/guild/quests/start",
    "/api/status/refresh", "/api/accounts/start", "/api/connect",
}
LOCAL_POST = {
    "/api/activity/progress/cancel", "/api/abyss/cancel", "/api/guild/quests/cancel", "/api/abyss/config",
    "/api/support/favorite", "/api/support/unfavorite", "/api/arena/config", "/api/accounts/logout",
    "/api/toggles", "/api/preferences", "/api/equipment-filter/export", "/api/encyclopedia/save-image",
    "/api/logs/save", "/api/encyclopedia/check", "/api/diagnostics/runtime",
}
MAX_REQUEST = 8 * 1024 * 1024
SLOT = re.compile(r"slot-[1-5]\Z")


class GameGate:
    def __init__(self, path, permit):
        self.path = path
        self.permit = permit
        self.local = threading.local()

    @contextmanager
    def hold(self):
        from .game_client import TaskDeferred

        if getattr(self.local, "held", False):
            yield
            return
        if not os.path.isfile(self.permit):
            raise TaskDeferred("网页体验授权已暂停")
        with open(self.path, "ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise TaskDeferred("游戏执行槽正忙，请稍后重试") from error
            if not os.path.isfile(self.permit):
                raise TaskDeferred("网页体验授权已暂停")
            self.local.held = True
            try:
                yield
            finally:
                self.local.held = False


def install_game_gate(gate):
    from .accounts import Account
    from .game_client import GameClient

    scope, call = Account._request_scope, GameClient.call

    @contextmanager
    def guarded_scope(self, **kwargs):
        with gate.hold(), scope(self, **kwargs):
            yield

    def guarded_call(self, *args, **kwargs):
        with gate.hold():
            return call(self, *args, **kwargs)

    Account._request_scope = guarded_scope
    GameClient.call = guarded_call


def serve(settings):
    from . import accounts, appcore
    from .encyclopedia import service as encyclopedia_service
    from .game_client import DuplicateLoginError, GameError
    from .server import _route_api

    gate = GameGate(settings["gameLock"], settings["permit"])
    install_game_gate(gate)
    internal_key = settings["key"]
    renew_url = settings["renewURL"]

    def connect(slot, auth):
        if not SLOT.fullmatch(slot) or not isinstance(auth, dict):
            raise appcore.ApiError(400, "账号选择无效")

        def refresh(force=False):
            request = urllib.request.Request(
                renew_url,
                json.dumps({"slot": slot, "user": auth["user_id"], "force": force}).encode(),
                {"Content-Type": "application/json", "Authorization": "Bearer " + internal_key},
            )
            try:
                with urllib.request.urlopen(request, timeout=125) as response:
                    updated = json.load(response)
            except OSError as error:
                from .portal import PortalError

                raise PortalError("网页版授权暂时无法续期") from error
            auth.update(updated)
            return auth

        return appcore._account_payload(appcore._bootstrap_and_register(slot, auth, auth_refresher=refresh))

    def dispatch(request):
        method, path = request["method"], request["path"]
        body, query = request.get("body", {}), request.get("query", {})
        slot = body.get("account") or query.get("account") or ""
        if slot and not SLOT.fullmatch(slot):
            raise appcore.ApiError(400, "账号选择无效")
        if path == "/control/disconnect" and method == "POST" and slot:
            accounts.remove(slot)
            return {"ok": True}
        if path == "/api/connect" and method == "POST":
            with gate.hold():
                return connect(slot, request.get("auth"))
        if method == "GET" and path.startswith("/api/encyclopedia/objects/"):
            data, mime = encyclopedia_service.object(path.removeprefix("/api/encyclopedia/objects/"))
            if len(data) > 16 * 1024 * 1024:
                raise appcore.ApiError(413, "资源超过网页版大小限制")
            return {"asset": base64.b64encode(data).decode(), "mime": mime}
        if method == "POST" and path == "/api/config":
            # Desktop host settings never cross the public boundary.
            return appcore.set_config(
                None, None, None, False, body.get("requestDelayEnabled"), body.get("requestDelayMs"),
                body.get("requestDelayJitter"), body.get("autoReloginEnabled"), body.get("autoReloginDelaySeconds"),
            )
        if method == "POST" and path in {"/api/equipment-filter/export", "/api/encyclopedia/save-image", "/api/logs/save"}:
            raise appcore.ApiError(400, "请使用浏览器下载文件")
        if method == "GET" and path in {"/api/config", "/api/diagnostics/runtime", "/api/logs"}:
            result = _route_api(method, path, body, query)
            for key in ("proxy", "proxyEffective", "logPath", "downloadPath", "defaultDownloadPath"):
                result.pop(key, None)
            return result
        if (method == "GET" and path in READ_ONLY
                or method == "POST" and path in LOCAL_POST | {"/api/equipment-fit/rank"}):
            return appcore.attach_connection(_route_api(method, path, body, query), slot)
        if method == "POST" and path in GAME_POST:
            with gate.hold():
                return appcore.attach_connection(_route_api(method, path, body, query), slot)
        raise appcore.ApiError(404, "此接口不属于网页版")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/rpc" or not hmac.compare_digest(
                    self.headers.get("Authorization", ""), "Bearer " + internal_key):
                self.reply(403, {"detail": "Forbidden"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= MAX_REQUEST:
                    self.reply(413, {"detail": "请求过大"})
                    return
                request = json.loads(self.rfile.read(size))
                result = dispatch(request)
                self.reply(200, result)
            except appcore.ApiError as error:
                self.reply(error.status, {"detail": error.message})
            except DuplicateLoginError:
                self.reply(409, {"detail": "游戏连接已切换，请从账号列表重新连接"})
            except (GameError, ValueError, KeyError, TypeError):
                self.reply(409, {"detail": "请求暂时无法执行，请核对参数或稍后重试"})
            except Exception:
                self.reply(500, {"detail": "网页版操作未完成"})

        def reply(self, status, result):
            data = json.dumps(result, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        print(http.server_port, flush=True)
        sys.stdout = sys.stderr
        http.serve_forever()


if __name__ == "__main__":
    settings = json.loads(sys.stdin.readline())
    if ctypes.CDLL(None).prctl(1, 15, 0, 0, 0) != 0 or os.getppid() != settings["parent"]:
        raise SystemExit("could not link runtime lifetime to its parent")
    serve(settings)
