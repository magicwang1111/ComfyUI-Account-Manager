from typing import TYPE_CHECKING

import jwt
from aiohttp import web
from datetime import datetime, timedelta, timezone

from .users_db import UsersDB
from .logger import Logger


if TYPE_CHECKING:
    from .access_control import AccessControl


class JWTAuth:
    def __init__(
        self,
        users_db: UsersDB,
        access_control: "AccessControl",
        logger: Logger,
        secret_key: str,
        expire_minutes: int = 365 * 24 * 60,
        algorithm: str = "HS256",
    ):
        self.users_db = users_db
        self.access_control = access_control
        self.logger = logger

        self.expire_minutes = expire_minutes
        self.algorithm = algorithm
        self.task_sessions = None
        self.agent_tasks = None

        self.__secret_key = secret_key

    @staticmethod
    def get_token_from_request(request: web.Request) -> str:
        """Extract token from request headers or cookies."""
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            return auth_header[len("Bearer ") :]
        return request.cookies.get(request.get("am_cookie", "jwt_token"))

    def create_access_token(self, data: dict, expire_minutes=None) -> str:
        """Create a JWT access token."""
        to_encode = data.copy()
        _, record = self.users_db.get_user(user_id=data["id"])
        if "token_version" in record:
            to_encode["token_version"] = record["token_version"]
        if not expire_minutes:
            expire_minutes = self.expire_minutes
        expire = datetime.now(timezone.utc) + timedelta(minutes=expire_minutes)
        to_encode.update({"exp": expire})
        return jwt.encode(to_encode, self.__secret_key, algorithm=self.algorithm)

    def decode_access_token(self, token: str) -> dict:
        """Decode a JWT access token."""
        claims = jwt.decode(token, self.__secret_key, algorithms=[self.algorithm])
        uid, record = self.users_db.get_user(user_id=claims.get("id"))
        if (not uid or claims.get("username") != record.get("username")
                or claims.get("token_version") != record.get("token_version")):
            raise jwt.DecodeError("Account removed or password changed")
        return claims

    def local_delegation(self, request):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer ") or header.startswith("Bearer am_live_"):
            return False
        try:
            claims = self.decode_access_token(header[7:])
        except jwt.InvalidTokenError:
            return False
        return bool(claims.get("am_task") or claims.get("am_agent"))

    def create_jwt_middleware(
        self,
        public: tuple = (),
        public_prefixes: tuple = (),
        public_suffixes: tuple = (),
    ) -> web.middleware:
        """Create middleware for JWT authentication."""

        @web.middleware
        async def jwt_middleware(request: web.Request, handler) -> web.Response:
            """Middleware to handle JWT authentication."""
            headers = request.headers.getall("Authorization", [])
            if len(headers) > 1:
                raise web.HTTPUnauthorized(reason="Ambiguous credentials")
            if headers and headers[0].startswith("Bearer am_live_") and getattr(self, "api_guard", None):
                return await self.api_guard(request, handler)
            if (
                request.path in public
                or request.path.startswith(public_prefixes)
                or request.path.endswith(public_suffixes)
            ):
                return await handler(request)

            token = self.get_token_from_request(request)

            if not token:
                return await handle_unauthorized_access(request, "/login")

            try:
                user = self.decode_access_token(token)
                user_id = user.get("id")
                username = user.get("username")

                self.access_control.sync_comfy_users()
                request["user_id"] = user_id
                request["user"] = username

                set_fallback = request.path in ["/prompt", "/api/prompt", "/am/api/prompt"]
                self.access_control.set_current_user_id(user_id, set_fallback)

            except jwt.ExpiredSignatureError:
                return await handle_unauthorized_access(
                    request, "/logout", message="Token has expired"
                )
            except jwt.DecodeError:
                return await handle_unauthorized_access(
                    request, "/logout", message="Token is invalid"
                )
            except Exception as e:
                self.logger.error(f"Unexpected error during token decoding: {e}")
                return await handle_unauthorized_access(
                    request, "/logout", message="Unexpected error"
                )

            if "am_agent" in user:
                if self.agent_tasks is None:
                    raise web.HTTPUnauthorized(reason="Independent Agent tasks are unavailable")
                return await self.agent_tasks.delegated(request, user, handler)
            if "am_task" in user:
                if self.task_sessions is None:
                    raise web.HTTPUnauthorized(reason="Task sessions are unavailable")
                await self.task_sessions.authorize(request, user)
                request['am_trusted_service'] = 'task_session'
            elif getattr(self, 'guard', None):
                return await self.guard(request, user, handler)
            return await handler(request)

        async def handle_unauthorized_access(
            request: web.Request,
            redirect_path: str,
            message: str = "Authentication required",
        ) -> web.Response:
            """Handle unauthorized access cases."""
            accept_header = request.headers.get("Accept", "")
            if "text/html" in accept_header:
                return web.HTTPFound(redirect_path)
            else:
                return web.json_response({"error": message}, status=401)

        return jwt_middleware
