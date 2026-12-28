import asyncio
import logging
import urllib.parse

from aiohttp import web
from comfy_execution.jobs import JobStatus, get_all_jobs, get_job


def install_origin_middleware(app, is_loopback):
    @web.middleware
    async def origin_only_middleware(request, handler):
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            return web.Response(status=403)

        if "Host" in request.headers and "Origin" in request.headers:
            host = urllib.parse.urlsplit("//" + request.headers["Host"].lower())
            origin = urllib.parse.urlsplit(request.headers["Origin"].lower())
            host_domain = host.netloc if origin.port is not None else host.hostname
            origin_domain = origin.netloc if host.port is not None else origin.hostname
            if host_domain and origin_domain and host_domain != origin_domain:
                if await asyncio.to_thread(is_loopback, host.hostname):
                    logging.warning("Request host and origin do not match: %s != %s", host_domain, origin_domain)
                    return web.Response(status=403)

        if request.method == "OPTIONS":
            return web.Response()
        return await handler(request)

    for index, middleware in enumerate(app.middlewares):
        if middleware.__name__ == "origin_only_middleware":
            app.middlewares[index] = origin_only_middleware


def public_result(value):
    """Filter credential fields on copies only. Stored workflow data remains unchanged."""
    if isinstance(value,dict):
        hidden={'api_key','apikey','access_token','refresh_token','jwt_token','password','authorization',
                'secret_key','client_secret','auth_token_comfy_org','api_key_comfy_org'}
        return {key:public_result(item) for key,item in value.items() if str(key).lower() not in hidden}
    if isinstance(value,(tuple,list)):
        return [public_result(item) for item in value]
    return value


def create_queue_reads(prompt_queue):
    """Offload the core's synchronous reads only after account and port checks."""
    slots = asyncio.Semaphore(2)

    def read(name, options):
        if name in ('get_history', 'get_history_prompt_id'):
            history=prompt_queue.get_history(**options)
            if name=='get_history_prompt_id' and not history:
                return web.json_response({'error':'History not found'},status=404)
            return web.json_response(public_result(history))
        running, queued = prompt_queue.get_current_queue_volatile()
        running, queued = [item[:5] for item in running], [item[:5] for item in queued]
        if name == 'get_queue':
            return web.json_response(public_result({'queue_running': running, 'queue_pending': queued}))
        job = get_job(options['prompt_id'], running, queued, prompt_queue.get_history(**options))
        if job is None:
            return web.json_response({'error': 'Job not found'}, status=404)
        return web.json_response(public_result(job))

    @web.middleware
    async def queue_reads(request, handler):
        target = request.match_info.handler
        if request.method != 'GET' or getattr(target, '__module__', None) != 'server':
            return await handler(request)
        name = target.__name__
        if name == 'get_history':
            try:
                options = {k: int(request.query[k]) for k in ('max_items', 'offset') if k in request.query}
            except ValueError:
                return web.json_response({'error': 'Invalid pagination'}, status=400)
            options['max_items'] = max(1, min(200, options.get('max_items', 200)))
        elif name in ('get_history_prompt_id', 'get_job_by_id'):
            options = {'prompt_id': request.match_info['job_id' if name == 'get_job_by_id' else 'prompt_id']}
        elif name == 'get_queue':
            options = {}
        else:
            return await handler(request)
        async with slots:
            return await asyncio.to_thread(read, name, options)

    return queue_reads


def create_jobs_middleware(prompt_queue, get_history, delivery_retry=None):
    def load_page(options):
        running, queued = prompt_queue.get_current_queue_volatile()
        disk_wait = {item[1]: item[3]['disk_wait'] for item in queued if item[3].get('disk_wait')}
        statuses = options['status_filter']
        direct = options.pop('direct', False)
        history = ((get_history(max_items=1020) if direct else get_history()) if statuses is None or
                   {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}.intersection(statuses) else {})
        jobs, total = get_all_jobs(
            [item[:5] for item in running],
            [item[:5] for item in queued],
            history,
            **options,
        )
        for job in jobs:
            if job['id'] in disk_wait:
                job['disk_wait'] = disk_wait[job['id']]
            recovery = history.get(job["id"], {}).get("api_recovery", {})
            if any(task.get("state") == "recovered" for task in recovery.values()):
                job["api_result_recovered"] = True
        if delivery_retry is not None:
            try:
                retryable = delivery_retry.retryable([job["id"] for job in jobs])
            except Exception:
                logging.exception("Could not read delivery retry state")
                retryable = {}
            for job in jobs:
                if job["id"] in retryable:
                    job["delivery_retry"] = retryable[job["id"]]
        return web.json_response({
            "jobs": public_result(jobs),
            "pagination": {
                "offset": options["offset"],
                "limit": options["limit"],
                "total": total,
                "has_more": options["offset"] + len(jobs) < total,
            },
        })

    @web.middleware
    async def jobs_middleware(request, handler):
        if request.method != "GET" or request.path != "/api/jobs":
            return await handler(request)

        query = request.rel_url.query
        status_filter = None
        if query.get("status"):
            status_filter = [value.strip().lower() for value in query["status"].split(",") if value.strip()]
            invalid = [value for value in status_filter if value not in JobStatus.ALL]
            if invalid:
                return web.json_response({
                    "error": f"Invalid status value(s): {', '.join(invalid)}. Valid values: {', '.join(JobStatus.ALL)}",
                }, status=400)

        sort_by = query.get("sort_by", "created_at").lower()
        sort_order = query.get("sort_order", "desc").lower()
        if sort_by not in {"created_at", "execution_duration"}:
            return web.json_response({"error": "sort_by must be 'created_at' or 'execution_duration'"}, status=400)
        if sort_order not in {"asc", "desc"}:
            return web.json_response({"error": "sort_order must be 'asc' or 'desc'"}, status=400)

        limit = None
        if "limit" in query:
            try:
                limit = int(query["limit"])
            except ValueError:
                return web.json_response({"error": "limit must be an integer"}, status=400)
            if limit <= 0:
                return web.json_response({"error": "limit must be a positive integer"}, status=400)
        try:
            offset = max(0, int(query.get("offset", 0)))
        except ValueError:
            return web.json_response({"error": "offset must be an integer"}, status=400)

        return await asyncio.to_thread(load_page, {
            "direct": bool(request.get("am_direct")),
            "status_filter": status_filter,
            "workflow_id": query.get("workflow_id"),
            "sort_by": sort_by,
            "sort_order": sort_order,
            "limit": min(limit or 200, 200),
            "offset": offset,
        })

    return jobs_middleware
