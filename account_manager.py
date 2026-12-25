import os
import sys
import asyncio
import sqlite3
import logging
import jwt
import uuid
from pathlib import Path
import folder_paths
from aiohttp import web

from server import PromptServer, is_loopback
from comfy_execution.utils import get_executing_context

from .utils import *
from .utils.api_audit import attribute_to as attribute_api_calls_to, install_api_audit
from .utils.api_log_dedupe import DedupingRecorder
from .utils.frontend import create_jobs_middleware, create_queue_reads, install_origin_middleware
from .utils.frontend_reload import install_frontend_reload
from .utils.connection_monitor import install_monitor
from .utils.port_policy import PortPolicy
from .utils.direct_gate import ResourceGate
from .utils.direct_http import DirectHTTP
from .utils.web_grants import install_web_grants
from .utils.inline_video import inline_video_guard
from .utils.video_limits import install_video_limits
from .utils.port_leases import PortLeases, DEFAULTS as ACCESS_DEFAULTS
from .utils.upload_monitor import UploadMonitor
from .utils.api_recovery import ApiRecoveryManager
from .utils.history_store import HistoryStore
from .utils.task_sessions import TaskSessions
from .utils.agent_tasks import AgentTaskStore
from .utils.agent_task_routes import AgentTaskRoutes
from .utils.agent_workflow import AgentWorkflow
from .utils.checkpoint_registry import CheckpointRegistry
from .utils.delivery_retry import DOWNLOAD_NODE_CLASSES, DeliveryRetry, make_retry_handler
from .utils import async_video
from .utils.wan_workflow import WorkflowDispatcher
from .utils.checkpoint_storage import CheckpointStorage, GIB
from comfy_execution.checkpoint import register_checkpoint_factory

instance = PromptServer.instance
app = instance.app
routes = instance.routes
install_origin_middleware(app, is_loopback)
install_frontend_reload(app, routes)

logger = Logger(LOG_FILE, LOG_LEVELS)
sanitizer = Sanitizer()
ip_filter = IPFilter(WHITELIST, BLACKLIST)
timeout = Timeout(ip_filter, BLACKLIST_AFTER_ATTEMPTS)
users_db = UsersDB(USERS_FILE)
scheduler = None
cloud_archive = None
event_relay = None
internal_signer = None
if DISTRIBUTED_QUEUE_ENABLED:
    scheduler = SchedulerStore(
        SCHEDULER_FILE,
        max_concurrent_jobs_per_user=MAX_CONCURRENT_JOBS_PER_USER,
        admin_concurrency_limit=ADMIN_CONCURRENCY_LIMIT,
        resource_concurrency_limits=RESOURCE_CONCURRENCY_LIMITS,
        gpu_node_types=GPU_NODE_TYPES,
        dynamic_concurrency=config.get("dynamic_concurrency"),
        worker_stale_seconds=WORKER_STALE_SECONDS,
    )
    if scheduler.dynamic.enabled:
        logging.getLogger(__name__).info("Dynamic API concurrency enabled %s", scheduler.dynamic.settings())
    internal_signer = InternalSigner(SCHEDULER_SECRET_FILE)
    api_log_recorder = DedupingRecorder(scheduler)
    install_api_audit(api_log_recorder)

    if CLOUD_ARCHIVE_ENABLED:
        try:
            cloud_archive_config = CloudArchiveConfig(
                enabled=True,
                server_id=CLOUD_SERVER_ID,
                region=CLOUD_OSS_REGION,
                endpoint=CLOUD_OSS_ENDPOINT,
                bucket=CLOUD_OSS_BUCKET,
                prefix=CLOUD_OSS_PREFIX,
                public_base_url=CLOUD_PUBLIC_BASE_URL,
                max_attempts=CLOUD_MAX_ATTEMPTS,
                upload_concurrency=CLOUD_UPLOAD_CONCURRENCY,
                remote_max_bytes=CLOUD_REMOTE_MAX_BYTES,
                manifest_max_bytes=CLOUD_MANIFEST_MAX_BYTES,
                staging_dir=CLOUD_STAGING_DIR,
                checkpoint_dir=CLOUD_CHECKPOINT_DIR,
            )
            cloud_archive = CloudArchiveManager(
                cloud_archive_config,
                scheduler_database=SCHEDULER_FILE,
                history_database=HISTORY_FILE,
                output_dir=folder_paths.get_output_directory(),
                temp_dir=folder_paths.get_temp_directory(),
                project_dir=os.path.dirname(__file__),
                logger=logging.getLogger("ComfyUI-Account-Manager"),
            )
        except Exception:
            logging.getLogger("ComfyUI-Account-Manager").exception(
                "Failed to initialize cloud archive"
            )

access_control = AccessControl(
    users_db,
    instance,
    HISTORY_FILE,
    scheduler=scheduler,
    instance_port=INSTANCE_PORT,
    heartbeat_seconds=WORKER_HEARTBEAT_SECONDS,
    stale_seconds=WORKER_STALE_SECONDS,
    worker_resource_class=WORKER_RESOURCE_CLASS,
    cloud_archive=cloud_archive,
)
if cloud_archive is not None:
    from .utils.reference_archive import install_reference_archive
    install_reference_archive(instance, SCHEDULER_FILE, get_executing_context, cloud_archive,
                              access_control.is_admin_user)
if os.getenv("AM_WORKER_OBSERVE", "1") == "1" and access_control._worker_heartbeat is not None:
    from functools import partial
    from .monitor.connection_storage import LoopPulse, live_pulse, start_worker_observer
    observer_root = Path(os.getenv("AM_MONITOR_DIR", str(Path(__file__).parent / "resource-monitor")))
    scheduler.live_pulse = partial(live_pulse, observer_root)
    pulse = LoopPulse()
    app.on_startup.append(pulse.start)
    app.on_cleanup.append(pulse.stop)
    start_worker_observer(access_control._worker_heartbeat, observer_root, pulse=pulse)

jwt_auth = JWTAuth(
    users_db, access_control, logger, SECRET_KEY, TOKEN_EXPIRE_MINUTES, TOKEN_ALGORITHM
)
jwt_auth.task_sessions = TaskSessions(instance, users_db, jwt_auth, scheduler)


def current_task_environment():
    context = get_executing_context()
    if context is None:
        raise ValueError("当前不在 ComfyUI 任务执行上下文中。")
    return jwt_auth.task_sessions.environment(context.prompt_id)


instance.account_manager_task_environment = current_task_environment
if scheduler:
    agent_store = AgentTaskStore(
        os.path.join(os.path.dirname(__file__), config.get('agent_tasks_db', 'agent_tasks.sqlite3')),
        concurrency=config.get('agent_concurrency', 4),
        per_user=config.get('agent_concurrency_per_user', 2),
        pending_per_user=config.get('agent_pending_per_user', 20),
    )
    agent_routes = AgentTaskRoutes(agent_store, jwt_auth.task_sessions, internal_signer, scheduler, instance,
                                  HistoryStore(HISTORY_FILE))
    agent_routes.install(routes)
    jwt_auth.agent_tasks = agent_routes

    checkpoint_storage = CheckpointStorage(
        scheduler, os.path.join(os.path.dirname(__file__), 'workflow_checkpoints'),
        agent_store.path, HISTORY_FILE, folder_paths.get_output_directory(),
        job_bytes=int(config.get('disk_job_budget_gib', 1) * GIB),
        delivery_bytes=int(config.get('disk_delivery_budget_gib', 1) * GIB),
    )
    scheduler.disk_budget = checkpoint_storage
    from .utils.owner_cpu import OwnerCpuMonitor
    cpu_monitor = OwnerCpuMonitor(scheduler)

    async def start_checkpoint_storage(app):
        checkpoint_storage.start()
        cpu_monitor.start()

    async def stop_checkpoint_storage(app):
        cpu_monitor.stop.set()
        checkpoint_storage.stop()

    app.on_startup.append(start_checkpoint_storage)
    app.on_cleanup.append(stop_checkpoint_storage)

    def submit_agent_task(node_id, job):
        context = get_executing_context()
        if context is None:
            raise ValueError('独立 Agent 提交需要已认证的执行上下文。')
        return agent_routes.create_from_node(context.prompt_id, node_id, job)

    instance.account_manager_submit_agent = submit_agent_task
    agent_workflow = AgentWorkflow(agent_routes, os.path.join(os.path.dirname(__file__), 'workflow_checkpoints'))
    checkpoint_registry = CheckpointRegistry(SCHEDULER_FILE)
    agent_workflow.registry = checkpoint_registry
    agent_workflow.active_claim = access_control.active_claim
    instance.account_manager_agent_workflow = agent_workflow

    # Video submit/collect: each off unless this deployment turns
    # it on. When off, the node keeps blocking in its provider wait as before.
    def _after_round(counts):
        # A finished call does not resume its prompt by itself. The
        # dispatcher decides, so a prompt that also waits for another
        # provider is not woken while that one is still running.
        try:
            dispatcher_ready = access_control.agent_workflow
            if dispatcher_ready is not None:
                dispatcher_ready.resume_ready()
        except Exception:
            # The poller loop must survive; the next round retries.
            logging.getLogger(__name__).exception('Cloud call resume pass failed')

    cloud_calls_store, wan_workflow, seedance_workflow, kling_workflow = async_video.build_all(
        config, INSTANCE_PORT, SCHEDULER_FILE, agent_routes,
        os.path.join(os.path.dirname(__file__), 'workflow_checkpoints'), checkpoint_registry,
        on_round=_after_round, attribute=attribute_api_calls_to,
    )
    if cloud_calls_store is not None and scheduler is not None:
        cloud_calls_store.active_claim = access_control.active_claim
    if wan_workflow is not None:
        instance.account_manager_wan_workflow = wan_workflow
    if seedance_workflow is not None:
        instance.account_manager_seedance_workflow = seedance_workflow

    if kling_workflow is not None:
        instance.account_manager_kling_workflow = kling_workflow

    # Access control and the queue hold one object, so all providers sit
    # behind a single dispatcher instead of racing two checkpoint factories.
    # The ledger is opened even with every switch off, so an instance that
    # cannot answer a prompt's paid calls refuses it instead of paying again.
    dispatcher = WorkflowDispatcher([agent_workflow, wan_workflow, seedance_workflow, kling_workflow],
                                    ledger=cloud_calls_store or async_video.ledger_or_none(SCHEDULER_FILE))
    access_control.agent_workflow = dispatcher
    if wan_workflow is not None or seedance_workflow is not None or kling_workflow is not None:
        delivery_retry = DeliveryRetry(
            scheduler, cloud_calls_store, os.path.join(os.path.dirname(__file__), 'workflow_checkpoints'),
            download_classes=DOWNLOAD_NODE_CLASSES,
        )
        access_control.delivery_retry = delivery_retry

        routes.post('/account_manager/delivery-retry/{prompt_id}')(make_retry_handler(
            delivery_retry, access_control.is_admin_user, instance.queue_updated))
    register_checkpoint_factory(dispatcher.checkpoint)
access_control.sync_comfy_users()

api_recovery = None
if scheduler:
    api_recovery = ApiRecoveryManager(
        scheduler, HistoryStore(HISTORY_FILE), internal_signer.secret,
        folder_paths.get_output_directory(),
        register_assets=access_control.register_recovered_assets, archive=cloud_archive,
        notify=instance.queue_updated,
    )

    def observe_api_submission(prompt_id, request, response):
        context = get_executing_context()
        node_id = context.node_id if context and context.prompt_id == prompt_id else ""
        api_recovery.observe(prompt_id, node_id, request, response)

    install_api_audit(api_log_recorder, observe_api_submission)

    async def start_api_recovery(app):
        api_recovery.start()

    app.on_startup.append(start_api_recovery)

    async def stop_api_recovery(app):
        api_recovery.stop()

    app.on_cleanup.append(stop_api_recovery)

if scheduler:
    event_relay = EventRelay(instance, scheduler, internal_signer, INSTANCE_PORT)
    event_relay.install()


@routes.post(EventRelay.PATH)
async def post_internal_event(request: web.Request) -> web.Response:
    if not event_relay:
        return web.json_response({"error": "Distributed queue is disabled"}, status=404)
    return await event_relay.handle_event(request)


@routes.get("/register")
async def get_register(request: web.Request) -> web.Response:
    with open(os.path.join(HTML_DIR, "register.html"), "r") as f:
        html_content = f.read()

    if not users_db.load_users():
        html_content = html_content.replace("{{ X-Admin-User }}", "true")
    html_content = html_content.replace("{{ X-Admin-User }}", "false")

    return web.Response(body=html_content, content_type="text/html")


@routes.post("/register")
async def post_register(request: web.Request) -> web.Response:
    sanitized_data = request.get("_sanitized_data", {})
    ip = get_ip(request)
    new_user_username = sanitized_data.get("new_user_username")
    new_user_password = sanitized_data.get("new_user_password")
    username = sanitized_data.get("username")
    password = sanitized_data.get("password")

    username_valid, username_invalid_message = validate_username(new_user_username)
    if not username_valid:
        return web.json_response({"error": username_invalid_message}, status=400)

    password_valid, password_invalid_message = validate_password(new_user_password)
    if not password_valid:
        return web.json_response({"error": password_invalid_message}, status=400)

    admin_user = users_db.get_admin_user()
    admin_user_id = None

    if admin_user[0] and (not new_user_username or not new_user_password):
        return web.json_response(
            {"error": "Missing new user registration details"}, status=400
        )

    if admin_user[0]:
        if not username or not password:
            return web.json_response(
                {"error": "Missing admin user authentication details"}, status=400
            )

        admin_user_id = admin_user[0]

        if admin_user_id is not None:
            if not (
                users_db.get_user(username)[0] == admin_user_id
                and users_db.check_username_password(username, password)
            ):
                logger.registration_attempt(
                    ip, username, password, new_user_username, new_user_password
                )
                timeout.add_failed_attempt(ip)
                return web.json_response(
                    {"message": "Invalid username or password"}, status=403
                )

    if None not in users_db.get_user(new_user_username):
        return web.json_response({"error": "Username already exists"}, status=400)

    new_user_id = str(uuid.uuid4())
    try:
        users_db.add_user(
            new_user_id,
            new_user_username,
            new_user_password,
            not bool(admin_user_id),
        )
    except ValueError:
        return web.json_response({"error": "Username already exists"}, status=400)
    access_control.sync_comfy_users()

    logger.registration_success(
        ip, new_user_username, username if admin_user_id is not None else None
    )
    timeout.remove_failed_attempts(ip)
    return web.json_response({"message": "User registered successfully"})


@routes.get("/login")
async def get_login(request: web.Request) -> web.Response:
    try:
        registered = await asyncio.to_thread(users_db.has_accounts)
    except (OSError, ValueError):
        raise web.HTTPServiceUnavailable(reason="Account database unavailable")
    if not registered:
        return web.HTTPFound("/register")

    token = jwt_auth.get_token_from_request(request)
    if token:
        return web.HTTPFound("/logout")
    return web.FileResponse(os.path.join(HTML_DIR, "login.html"))


@routes.post("/login")
async def post_login(request: web.Request) -> web.Response:
    sanitized_data = request.get("_sanitized_data", {})
    ip = get_ip(request)
    username = sanitized_data.get("username")
    password = sanitized_data.get("password")

    if not username or not password:
        return web.json_response(
            {"error": "Missing login credentials (username and password)"}, status=400
        )

    if users_db.check_username_password(username, password):
        timeout.remove_failed_attempts(ip)

        user_id, _ = users_db.get_user(username)
        token = jwt_auth.create_access_token({"id": user_id, "username": username})
        response = web.json_response(
            {
                "message": "Login successful",
                "jwt_token": token,
                "user_settings_id": user_id,
            }
        )
        secure_flag = request.headers.get("X-Forwarded-Proto", "http") == "https"
        response.set_cookie(
            "jwt_token",
            token,
            max_age=TOKEN_EXPIRE_MINUTES * 60,
            httponly=True,
            secure=secure_flag,
            samesite="Strict",
        )
        logger.login_success(ip, username)
        return response

    logger.login_attempt(ip, username, password)
    timeout.add_failed_attempt(ip)
    return web.json_response({"error": "Invalid username or password"}, status=401)


@routes.get("/generate_token")
async def get_generate_token(request: web.Request) -> web.Response:
    if not users_db.load_users():
        return web.HTTPFound("/register")

    token = jwt_auth.get_token_from_request(request)
    if token:
        return web.HTTPFound("/logout")
    return web.FileResponse(os.path.join(HTML_DIR, "generate_token.html"))


@routes.post("/generate_token")
async def post_generate_token(request: web.Request) -> web.Response:
    sanitized_data = request.get("_sanitized_data", {})
    ip = get_ip(request)
    username = sanitized_data.get("username")
    password = sanitized_data.get("password")

    try:
        expire_hours = int(
            sanitized_data.get("expire_hours", TOKEN_EXPIRE_MINUTES / 60)
        )

    except ValueError:
        return web.json_response(
            {"error": "Expiration hours must be a number"},
            status=400,
        )

    if expire_hours > MAX_TOKEN_EXPIRE_MINUTES / 60:
        return web.json_response(
            {
                "error": f"Expiration hours must be smaller than {MAX_TOKEN_EXPIRE_MINUTES / 60}"
            },
            status=400,
        )

    if not username or not password:
        return web.json_response(
            {"error": "Missing login credentials (username and password)"}, status=400
        )

    if users_db.check_username_password(username, password):
        timeout.remove_failed_attempts(ip)

        user_id, _ = users_db.get_user(username)
        token = jwt_auth.create_access_token(
            {"id": user_id, "username": username}, expire_minutes=(expire_hours * 60)
        )
        response = web.json_response(
            {
                "message": "JWT Token successfully generated",
                "jwt_token": token,
            }
        )
        secure_flag = request.headers.get("X-Forwarded-Proto", "http") == "https"
        response.set_cookie(
            "jwt_token",
            token,
            max_age=expire_hours * 60 * 60,
            httponly=True,
            secure=secure_flag,
            samesite="Strict",
        )
        
        logger.generate_success(ip, username, expire_hours)
        
        return response

    logger.generate_attempt(ip, username, password, expire_hours)
    timeout.add_failed_attempt(ip)
    return web.json_response({"error": "Invalid username or password"}, status=401)


@routes.get("/logout")
async def get_logout(request: web.Request) -> web.Response:
    ip = get_ip(request)
    free_memory = request.query.get("free_memory", "false").lower() == "true"
    unload_models = request.query.get("unload_models", "false").lower() == "true"

    token = jwt_auth.get_token_from_request(request)
    if token and FREE_MEMORY_ON_LOGOUT:
        try:
            username = jwt_auth.decode_access_token(token).get("username")
            if free_memory or unload_models:
                if hasattr(instance, "post_free"):
                    json_data = {
                        "unload_models": unload_models,
                        "free_memory": free_memory,
                    }
                    mock_request = web.Request(
                        app=app,
                        method="POST",
                        path="/free",
                        headers={},
                        match_info={},
                        payload=None,
                    )
                    mock_request._post = json_data
                    await instance.post_free(mock_request)
                    logger.memory_free(ip, username, free_memory, unload_models)

            logger.logout(ip, username)
        except jwt.ExpiredSignatureError:
            pass
        except jwt.InvalidTokenError:
            pass
        except Exception as e:
            logger.error(f"Unexpected error during logout: {e}")

    if token:
        try:
            claims = jwt_auth.decode_access_token(token)
            if users_db.get_user(user_id=claims.get('id'))[0]:
                await asyncio.to_thread(port_policy.store.release, claims['id'], INSTANCE_PORT, claims['id'], 'logout')
        except (jwt.InvalidTokenError, sqlite3.Error, OSError):
            pass
    response = web.HTTPFound("/login")
    response.del_cookie("jwt_token", path="/")

    return response


app.add_routes(
    [
        web.static("/account-manager/css", CSS_DIR),
        web.static("/account-manager/js", JS_DIR),
        web.static("/account-manager/assets", ASSETS_DIR),
    ]
)

if FORCE_HTTPS:
    app.middlewares.append(create_https_middleware(MATCH_HEADERS))

app.middlewares.append(ip_filter.create_ip_filter_middleware())
app.middlewares.append(sanitizer.create_sanitizer_middleware())
app.middlewares.append(
    timeout.create_time_out_middleware(
        limited=("/login", "/register", "/generate_token")
    )
)
app.middlewares.append(
    jwt_auth.create_jwt_middleware(
        public=("/login", "/logout", "/register", "/generate_token", "/am/admin/bridge"),
        public_prefixes=("/account-manager"),
    )
)

if SEPERATE_USERS:
    access_control.patch_comfy_user_manager()
    access_control.patch_assets()
    if access_control.asset_access is not None:
        app.middlewares.append(access_control.asset_access.middleware())
        app.on_startup.append(access_control.asset_access.install_catalog_reads)

if scheduler:
    distributed_routes = DistributedRoutes(
        scheduler,
        internal_signer,
        users_db,
        INSTANCE_PORT,
        WORKER_STALE_SECONDS,
    )
    app.middlewares.append(distributed_routes.middleware())

port_policy = PortPolicy(PortLeases(PORT_LEASES_FILE, {k: config[k] for k in ACCESS_DEFAULTS if k in config}),
                         INSTANCE_PORT, users_db, access_control.is_admin_user, scheduler)
port_policy.install(app)
resource_gate = ResourceGate(port_policy.store, scheduler, folder_paths.get_input_directory())
resource_gate.port = INSTANCE_PORT
resource_gate.database_paths.update(history=HISTORY_FILE)
if scheduler:
    resource_gate.database_paths.update(scheduler=scheduler.database, agent=agent_store.path)
port_policy.resource_gate = resource_gate
app.cleanup_ctx.append(resource_gate.lifecycle)
if scheduler:
    scheduler.resource_gate = resource_gate
install_web_grants(app, instance, INSTANCE_PORT, access_control.is_admin_user, upload_store=port_policy.store,
                   direct=DirectHTTP(resource_gate), editor_secret=SECRET_KEY, distributed=distributed_routes if scheduler else None)

if SEPERATE_USERS and getattr(instance, 'input_archive', None) is not None:
    from .utils.reference_archive import input_middleware
    app.middlewares.append(input_middleware(instance.input_archive, access_control.get_user_input_directory))

app.middlewares.append(inline_video_guard(
    access_control.get_user_input_directory if SEPERATE_USERS else folder_paths.get_input_directory,
    access_control.is_admin_user))

if SEPERATE_USERS:
    app.middlewares.append(access_control.create_view_access_control_middleware())
    app.middlewares.append(access_control.create_folder_access_control_middleware())

    access_control.patch_folder_paths()
    access_control.patch_prompt_queue()
    if scheduler:
        app.middlewares.append(create_queue_reads(instance.prompt_queue))
    app.middlewares.append(create_jobs_middleware(instance.prompt_queue, access_control.user_job_history,
                                                  getattr(access_control, 'delivery_retry', None)))

if MANAGER_ADMIN_ONLY:
    app.middlewares.append(
        access_control.create_manager_access_control_middleware(
            manager_directory="/extensions/comfyui-manager",
            manager_routes=(
                "api/customnode",
                "api/snapshot",
                "/api/manager",
                "api/comfyui_manager",
                "api/externalmodel",
            ),
        )
    )

# Optional diagnostics; invalid configuration must not stop login or scheduling.
try:
    connection_monitor = install_monitor(app, instance, INSTANCE_PORT, Path(__file__).parent, access_control.is_admin_user)
except Exception:
    logging.warning('Resource diagnostics disabled because initialization failed; check AM_MONITOR configuration')

port_policy.connection_monitor = globals().get('connection_monitor')
upload_monitor = UploadMonitor(Path(os.getenv('AM_UPLOAD_MONITOR_DIR', str(Path(__file__).parent / 'upload-monitor'))),
                               INSTANCE_PORT, port_policy, port_policy.connection_monitor)
upload_monitor.install(app)

install_video_limits(app, folder_paths.get_input_directory, access_control.is_admin_user,
                     sys.modules.get('app.assets.api.routes'))
