import asyncio
import logging
import sqlite3
import uuid
from aiohttp import web

from . import Denied

PUBLIC = (
    "/login",
    "/am/security/login.js",
    "/am/passkey",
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


def pending_device(result, secure):
    public = {k: result[k] for k in ("stage", "device", "recovery") if k in result}
    return attach(web.json_response(public, status=202), result, secure)


def intermediate(result, name):
    from .mfa import qr

    if "secret" in result:
        result["matrix"] = qr(result["secret"], name)
    return web.json_response(
        result, status=result.pop("status", 202), headers={"Cache-Control": "no-store"}
    )


def services(app, store, port, auth=None, minutes=60):
    if auth is not None:
        async def passkey(request):
            ctx = request['security']
            if not ctx.get('certificate') or not ctx.get('origin') or ctx['port'] != int(port):
                raise Denied('passkeys_disabled',404)
            from .passkey_http import handle as handle_passkey
            return await handle_passkey(request,store,auth,minutes)
        app.router.add_get('/am/passkey',passkey,allow_head=False)
        app.router.add_post('/am/passkey',passkey)

    from .traffic import inventory, category
    from .applications import endpoint

    async def instance(request):
        from ..ingress import current
        cfg = current()
        logical = request['security']['port']
        if cfg and (not cfg.application(logical) or logical != int(port)):
            raise Denied('mapping_unavailable', 503)
        return web.json_response(dict(port=logical, origin=cfg.origin(logical) if cfg else None,
                                      application=cfg.application(logical) if cfg and not cfg.passkeys else None,
                                      mode='portal' if cfg else 'direct'), headers={'Cache-Control':'no-store'})

    app.router.add_get('/am/instance', instance)
    handle = endpoint(store)
    app.router.add_get('/am/api-request', handle, allow_head=False)
    app.router.add_post('/am/api-request', handle)

    async def startup(app):
        rows = [
            (r.method + " " + r.resource.canonical, category(r.resource.canonical))
            for r in app.router.routes()
        ]
        try:
            await asyncio.to_thread(inventory, store, port, rows)
        except (sqlite3.Error, OSError):
            # Keep independent signed workers running. Public requests still need context().
            logging.getLogger(__name__).error(
                "Security route inventory unavailable on %s", port
            )

    app.on_startup.append(startup)


def ingress(store, signer=None, local_delegation=None):
    @web.middleware
    async def middleware(request, handler):
        try:
            try:
                from .source import address

                peer = request.transport.get_extra_info("peername")
                from ..ingress import current
                cfg = current()
                if peer and (str(address(peer[0])) == '127.0.0.1' if cfg else address(peer[0]).is_loopback):
                    if cfg and request.path == '/am/ready' and request.method == 'GET':
                        return web.json_response({'ready': True})
                    if request.path in (
                        "/account-manager/internal/event",
                        "/account-manager/agent-internal",
                        "/am/admin/bridge",
                    ):
                        return await handler(request)
                    # Local child tasks carry scoped, signed JWTs. The downstream
                    # task handlers still check the active parent, lease and route.
                    if (local_delegation and request.headers.get("Authorization")
                            and await asyncio.to_thread(local_delegation, request)):
                        request["am_internal_transport"] = True
                    signed = (signer and request.headers.get(signer.HEADER_SIGNATURE)
                            and await signer.verify_request(request, await request.read()))
                    if signed:
                        request["am_internal_transport"] = True
                    if (
                        signed
                        and request.headers.get("X-AM-Peer")
                        and signer.verify(
                            "SOURCE",
                            request.headers["X-AM-Peer"],
                            (request.headers.get('X-AM-Audience', '') +
                             (':' + request.headers['X-AM-Device-ID'] if 'X-AM-Device-ID' in request.headers else '')).encode(),
                            request.headers.get("X-AM-Peer-Time", ""),
                            request.headers.get("X-AM-Peer-Proof", ""),
                        )
                    ):
                        if cfg:
                            audience = request.headers.get('X-AM-Audience')
                            if audience not in {f'__Host-am_web_{p}' for p in cfg.ports if cfg.application(p)}:
                                raise Denied('invalid_audience')
                            if cfg.passkeys:
                                cert = request.headers.get('X-AM-Device-ID')
                                if not cert or (cert not in cfg.devices and not cfg.device_registration):
                                    raise Denied('device_unapproved')
                                request['am_signed_device'] = cert
                            request['am_cookie'] = audience
                        request["am_verified_peer"] = str(
                            address(request.headers["X-AM-Peer"])
                        )
                elif cfg and request.path in ('/account-manager/internal/event', '/account-manager/agent-internal', '/am/admin/bridge'):
                    raise Denied('internal_only')
                request["security"] = await asyncio.to_thread(store.context, request)
            except ValueError:
                raise Denied("invalid_source")
            if (
                request.path == "/login"
                and request.method == "POST"
                and request.headers.get("Origin")
            ):
                expected = (
                    "https://" if request["security"]["secure"] else "http://"
                ) + request.host
                if request.headers["Origin"] != expected:
                    raise Denied("invalid_origin")
            response = await handler(request)
            rejection = request.get("am_workflow_denial")
            if not rejection and response.status not in (401, 403, 429):
                return response
            reason = "workflow_denied" if rejection else "http_" + str(response.status)
        except Denied as exc:
            response = failure(exc)
            reason = exc.reason
        except (sqlite3.Error, OSError) as exc:
            if isinstance(exc, ConnectionError):
                raise
            return failure(Denied("security_or_storage_unavailable", 503))

        if request.get("security") and request.path not in ("/login", "/logout"):
            try:
                resource = request.match_info.route.resource
                await asyncio.to_thread(
                    store.traffic.record,
                    store,
                    request["security"],
                    request.get("user", ""),
                    reason,
                    " ".join(filter(None, [resource.canonical if resource else "unknown",
                                           request.get("am_key_id"), request.get("am_device_id"),
                                           request.get("am_workflow_denial")])),
                )
            except (sqlite3.Error, OSError):
                pass
        if (
            response.status == 401
            and request.method == "GET"
            and request.path == "/"
            and "text/html" in request.headers.get("Accept", "")
        ):
            response = web.Response(
                status=302, headers={"Location": "/login", "Cache-Control": "no-store"}
            )
            response.del_cookie(request.get("am_cookie", "jwt_token"), path="/", secure="am_cookie" in request)
        return response

    return middleware


async def authenticate(
    store, users, auth, request, username, password, minutes, program=False
):
    ctx = request["security"]
    if ctx.get('certificate'):
        raise Denied('passkey_required')
    body = await request.post()
    challenge = body.get("challenge", "")
    if (
        not isinstance(username, str)
        or not username
        or not isinstance(challenge, str)
        or not isinstance(body.get("code", ""), str)
    ):
        raise Denied("invalid_login", 400)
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
        "renew" if body.get("renew") == "1" else "web",
        challenge,
        body.get("code", ""),
        body.get("remember") == "1",
    )
    return login_response(request, auth, result, uid, username, sid, minutes)


def login_response(request, auth, result, uid, username, sid, minutes):
    ctx = request['security']
    if result.get("stage") == "pending":
        return pending_device(result, ctx["secure"])
    if "credential" not in result:
        return intermediate(result, username)
    token = auth.create_access_token(
        {"id": uid, "username": username, "sid": sid, "am_audience": request.get("am_cookie")}, expire_minutes=minutes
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
        request.get("am_cookie", "jwt_token"),
        token,
        max_age=int(minutes * 60),
        httponly=True,
        secure=ctx["secure"],
        samesite="Strict",
    )
    return attach(response, result, ctx["secure"])


def api_guard(store, users, access, *, isolated=True):
    from .api_keys import authorize
    import json
    import re

    async def guard(request, handler):
        if not isolated:
            raise Denied("api_isolation_unavailable", 503)
        uid, policy = await asyncio.to_thread(authorize, store, users, request)
        request["user_id"] = uid
        request["am_api_authenticated"] = True
        access.sync_comfy_users()
        access.set_current_user_id(uid, request.path == "/am/api/prompt")
        store.traffic.acquire(request, policy, False, request.path.lstrip("/"))
        token = access.api_identity.set(uid)
        try:
            response = await handler(request)
        finally:
            access.api_identity.reset(token)
        if request.path == "/am/api/prompt" and response.status == 200 and isinstance(response, web.Response):
            try:
                pid = json.loads(response.body).get("prompt_id")
                if isinstance(pid, str) and re.fullmatch(r"[0-9a-fA-F-]{1,64}", pid):
                    await asyncio.to_thread(store.traffic.record, store, request["security"], request["user"],
                                            "api_task", f"{request['am_key_id']} {request['am_device_id']} {pid}")
            except (ValueError, TypeError, AttributeError, sqlite3.Error, OSError):
                pass  # An accepted job must never look retryable due to audit failure.
        return response

    return guard


def authenticated(store, users):
    async def guard(request, claims, handler):
        uid = claims["id"]
        ctx = request["security"]

        if request.get('am_cookie') and claims.get('am_audience') != request['am_cookie']:
            raise Denied('session_expired', 401)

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
            return admin, p, record.get("disabled", False)

        admin, p, record_disabled = await asyncio.to_thread(check)
        path = (
            request.path.removeprefix("/api/")
            if request.path.startswith("/api/")
            else request.path.lstrip("/")
        )
        if path == "am/api/prompt":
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
        request["am_web_only"] = True
        if request.path == '/am/api-request' and not admin and not record_disabled:
            request['am_browser_sid'] = claims.get('sid')
            request['am_mtls_proxies'] = p['mtls_proxies']
        from .traffic import category

        if category(request.path) == "administrator" and not admin:
            raise Denied("administrator_required")
        store.traffic.acquire(request, p, admin, path)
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
