import asyncio
import sqlite3
import uuid
from aiohttp import web

from . import Denied

PUBLIC = (
    "/login",
    "/am/security/login.js",
    "/logout",
    "/generate_token",
    "/am/admin/bridge",
    "/account-manager/internal/event",
    "/account-manager/agent-internal",
    "/account-manager/css/styles.css",
    "/account-manager/js/auth.js",
    "/account-manager/assets/icon.ico",
    "/account-manager/assets/1.png",
)


def failure(exc):
    return web.json_response(
        {"error": exc.reason}, status=exc.status, headers={"Cache-Control": "no-store"}
    )


def attach(response, result, secure):
    if result.get("credential"):
        response.set_cookie(
            result["key"],
            result["credential"],
            max_age=result["age"],
            httponly=True,
            secure=secure,
            samesite="Strict",
            path="/",
        )
    response.headers["Cache-Control"] = "no-store"
    return response


def intermediate(result, name):
    from .mfa import qr

    if "secret" in result:
        result["matrix"] = qr(result["secret"], name)
    return web.json_response(
        result, status=result.pop("status", 202), headers={"Cache-Control": "no-store"}
    )


def ingress(store):
    @web.middleware
    async def middleware(request, handler):
        try:
            try:
                request["security"] = await asyncio.to_thread(store.context, request)
            except ValueError:
                raise Denied("invalid_source")
            return await handler(request)
        except Denied as exc:
            return failure(exc)
        except (sqlite3.Error, OSError) as exc:
            if isinstance(exc, ConnectionError):
                raise
            return failure(Denied("security_or_storage_unavailable", 503))

    return middleware


async def authenticate(
    store, users, auth, request, username, password, minutes, program=False
):
    ctx = request["security"]
    body = await request.post()
    challenge = body.get("challenge", "")
    if not challenge:
        attempt = await asyncio.to_thread(store.attempt, ctx, username)
        uid, record = users.get_user(username)
        if (
            not password
            or not uid
            or not await asyncio.to_thread(
                users.check_username_password, username, password
            )
        ):
            await asyncio.to_thread(store.outcome, attempt, "failure")
            raise Denied("Invalid username or password", 401)
        await asyncio.to_thread(store.outcome, attempt, "verified")
    else:
        uid, record = users.get_user(username)
    if not uid:
        raise Denied("invalid_login")
    sid = uuid.uuid4().hex
    result = await asyncio.to_thread(
        store.issue,
        ctx,
        uid,
        record,
        request.cookies,
        request.headers.get("User-Agent", ""),
        sid,
        minutes * 60,
        "web",
        challenge,
        body.get("code", ""),
        body.get("remember") == "1",
    )
    if "credential" not in result:
        return intermediate(result, username)
    token = auth.create_access_token(
        {"id": uid, "username": username, "sid": sid}, expire_minutes=minutes
    )
    body = {
        "message": "Login successful",
        "user_settings_id": uid,
        "authenticated": True,
    }
    if result.get("recovery"):
        body["recovery"] = result["recovery"]
    response = web.json_response(body)
    response.set_cookie(
        "jwt_token",
        token,
        max_age=int(minutes * 60),
        httponly=True,
        secure=ctx["secure"],
        samesite="Strict",
    )
    return attach(response, result, ctx["secure"])


def authenticated(store, users):
    async def guard(request, claims, handler):
        uid = claims["id"]
        ctx = request["security"]

        def check():
            current, record = users.get_user(user_id=uid)
            if not current or record.get("token_version") != claims.get(
                "token_version"
            ):
                raise Denied("account_changed", 401)
            admin = bool(record.get("admin"))
            p = store.validate(
                ctx,
                uid,
                admin,
                request.cookies,
                claims.get("sid"),
                request.headers.get("Authorization", "").startswith("Bearer "),
                record,
            )
            return admin, p

        admin, p = await asyncio.to_thread(check)
        path = (
            request.path.removeprefix("/api/")
            if request.path.startswith("/api/")
            else request.path.lstrip("/")
        )
        if path == "am/api/prompt" and not (
            p["programmatic_api_enabled"] and p["program"]
        ):
            raise Denied("PROGRAMMATIC_API_DISABLED")
        if request.method in ("POST", "PUT"):
            if path in ("prompt", "am/api/prompt") and not p["web_submit"]:
                raise Denied("submission_disabled")
            if (
                path.startswith(("upload/", "assets", "easyuse/upload/"))
                and not p["web_upload"]
            ):
                raise Denied("uploads_disabled")
        if path.split("/")[0] in ("jobs", "history", "queue") and not p["web_history"]:
            raise Denied("history_disabled")
        if path.split("/")[0] in ("view", "assets") and not p["web_view"]:
            raise Denied("preview_disabled")
        request["am_web_only"] = not (p["programmatic_api_enabled"] and p["program"])
        if path.split("/")[0] in (
            "register",
            "manager",
            "customnode",
            "snapshot",
            "comfyui_manager",
            "externalmodel",
            "free",
        ) or path.startswith("am/admin"):
            if not admin:
                raise Denied("administrator_required")
        if (
            request.method not in ("GET", "HEAD", "OPTIONS")
            or request.headers.get("Upgrade", "").lower() == "websocket"
        ):
            origin = request.headers.get("Origin")
            if (
                origin
                and origin
                != ("https://" if ctx["secure"] else "http://") + request.host
            ):
                raise Denied("invalid_origin")
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return await handler(request)
        transport = request.transport

        async def watch():
            while not transport.is_closing():
                await asyncio.sleep(3)
                try:
                    await asyncio.to_thread(check)
                    if claims["exp"] <= __import__("time").time():
                        raise Denied("expired")
                except Exception:
                    transport.close()
                    return

        task = asyncio.create_task(watch())
        try:
            return await handler(request)
        finally:
            task.cancel()

    return guard
