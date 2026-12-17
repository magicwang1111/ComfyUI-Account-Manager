"""Request-scoped ownership for ComfyUI's record/content asset schema."""
import asyncio
import contextlib
import contextvars
import logging
import os
import re
from datetime import datetime
from types import SimpleNamespace

from aiohttp import web
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session, with_loader_criteria


class AssetAccess:
    def __init__(self, users_db, roots, model_roots, preview_root=None):
        self.users_db = users_db
        self.roots = tuple(os.path.realpath(p) for p in roots)
        self.model_roots = tuple(os.path.realpath(p) for p in model_roots)
        self.preview_root = os.path.realpath(preview_root) if preview_root else None
        self.context = contextvars.ContextVar('account_asset_access', default=None)
        self.ready = False

    @contextlib.contextmanager
    def scope(self, user_id, *, write=False):
        users = self.users_db.load_users()
        token = self.context.set((user_id, users, write, {}))
        try:
            yield
        finally:
            self.context.reset(token)

    @staticmethod
    def _relative(path, root):
        # realpath has already resolved symlinks and dot components. Avoid
        # commonpath/relpath for each model directory on POSIX.
        if os.name == 'posix':
            prefix = root.rstrip('/') + '/'
            if path.startswith(prefix):
                return path[len(prefix):].split('/')
            return ['.'] if path == root else None
        try:
            if os.path.commonpath((path, root)) == root:
                return os.path.relpath(path, root).split(os.sep)
        except ValueError:
            pass
        return None

    def owner_for_path(self, path, users=None):
        users = self.users_db.load_users() if users is None else users
        return self._private_owner(os.path.realpath(path), users)[1]

    def _private_owner(self, path, users):
        # Only canonical paths reach this check. An unowned private file must
        # never fall through to a shared model root.
        private = False
        for index, root in enumerate(self.roots):
            parts = self._relative(path, root)
            if parts is None:
                continue
            private = True
            if len(parts) < 2:
                continue
            # Historical UUID folders and input/temp username folders.
            slug = parts[0]
            if index == 0 and re.fullmatch(r'\d{4}-\d{2}-\d{2}', slug):
                if len(parts) < 3:
                    return True, None
                slug = parts[1]
            matches = [uid for uid, user in users.items()
                       if slug == uid or slug == user.get('username')]
            return True, matches[0] if len(matches) == 1 else None
        return private, None

    def _path_visible(self, path, user_id, users, write):
        if user_id not in users or not path:
            return False
        path = os.path.realpath(path)
        # Private roots take precedence even if a model search path overlaps one.
        private, owner = self._private_owner(path, users)
        if private:
            return owner == user_id
        return not write and any(self._relative(path, root) is not None for root in self.model_roots)

    def install(self):
        from app.assets.database.models import Asset, AssetContent, AssetTag, Tag
        from app.assets.services import ingest
        self.models = Asset, AssetContent, AssetTag, Tag
        # Fail at installation, rather than silently serving an unsupported schema.
        for model, names in ((Asset, ('content_id', 'preview_id')),
                             (AssetContent, ('path',)), (AssetTag, ('asset_id', 'tag_name'))):
            for name in names:
                getattr(model, name)
        event.listen(Session, 'do_orm_execute', self.filter_query)
        self.original_destination = ingest.resolve_destination_from_tags
        ingest.resolve_destination_from_tags = self.upload_destination
        self.ready = True
        logging.info('Account Manager: record/content asset isolation enabled')

    def upload_destination(self, tags):
        base, subdirs = self.original_destination(tags)
        context = self.context.get()
        if context is None:
            return base, subdirs
        user_id, users, _, _ = context
        user = users.get(user_id)
        if not user:
            raise web.HTTPForbidden(reason='Authenticated asset owner required')
        username = user.get('username') or user_id
        if os.path.basename(username) != username or username in ('.', '..'):
            raise web.HTTPForbidden(reason='Invalid asset owner folder')
        if 'output' in tags:
            base = os.path.join(self.roots[0], datetime.now().strftime('%Y-%m-%d'), username)
        elif 'input' in tags:
            base = os.path.join(self.roots[2], username)
        elif 'models' in tags and not user.get('admin'):
            raise web.HTTPForbidden(reason='Administrator required for shared model uploads')
        return base, subdirs

    def filter_query(self, execution):
        context = self.context.get()
        if context is None:
            return  # Background indexing is not a user-facing catalog read.
        user_id, users, write, cache = context
        if users.get(user_id, {}).get('admin'):
            return
        if not (execution.is_select or execution.is_update or execution.is_delete):
            return
        connection = execution.session.connection()
        if connection.dialect.name != 'sqlite':
            raise RuntimeError('Account Manager asset isolation requires SQLite')
        # Register on the checked-out connection, including pools created before us.
        # No user is stored on the connection: each query receives its own predicate.
        def visible(path, uid, modifying):
            key = (path, uid, modifying)
            if key not in cache:
                if modifying == 2:
                    cache[key] = bool(self.preview_root and path and
                                      self._relative(os.path.realpath(path), self.preview_root) is not None)
                else:
                    cache[key] = self._path_visible(path, uid, users, modifying)
            return int(cache[key])

        connection.connection.dbapi_connection.create_function(
            'am_asset_visible', 3,
            visible,
        )
        Asset, Content, Link, Tag = self.models
        a = Asset.__table__.alias('am_records')
        c = Content.__table__.alias('am_contents')
        link = Link.__table__.alias('am_links')
        direct = select(c.c.id).where(func.am_asset_visible(c.c.path, user_id, int(write)) == 1).correlate(None)
        # Previews are shared physical files; authorize through an accessible parent.
        preview_ids = select(a.c.preview_id).where(a.c.content_id.in_(direct)).correlate(None)
        preview_content = select(a.c.content_id).select_from(a.join(c, a.c.content_id == c.c.id)).where(
            a.c.id.in_(preview_ids), func.am_asset_visible(c.c.path, user_id, 2) == 1,
        ).correlate(None)
        # Shared generated previews are readable, but cannot be edited/deleted by
        # an individual owner while another parent may still reference them.
        content_ids = direct if write else direct.union(preview_content)
        asset_ids = select(a.c.id).where(a.c.content_id.in_(content_ids)).correlate(None)
        tag_names = select(link.c.tag_name).where(link.c.asset_id.in_(asset_ids)).correlate(None)
        criteria = [
            with_loader_criteria(Asset, lambda cls: cls.content_id.in_(content_ids), include_aliases=True),
            with_loader_criteria(Content, lambda cls: cls.id.in_(content_ids), include_aliases=True),
            with_loader_criteria(Link, lambda cls: cls.asset_id.in_(asset_ids), include_aliases=True),
        ]
        # Tags form a global vocabulary. ensure_tag must see existing names to
        # avoid uniqueness conflicts; only public read requests hide unused names.
        if not write:
            criteria.append(with_loader_criteria(Tag, lambda cls: cls.name.in_(tag_names), include_aliases=True))
        execution.statement = execution.statement.options(*criteria)

    async def install_catalog_reads(self, app):
        # Install innermost so only the core query handler leaves the HTTP loop.
        # Asset ownership, authentication, proxy routing and streaming stay on it.
        slots = asyncio.Semaphore(2)

        def run(handler, query):
            # These core handlers only read query parameters, then perform
            # synchronous SQLAlchemy queries. No transport crosses threads.
            return asyncio.run(handler(query))

        @web.middleware
        async def catalog_reads(request, handler):
            if (request.method != 'GET' or handler is not request.match_info.handler
                    or getattr(handler, '__module__', '') != 'app.assets.api.routes'
                    or handler.__name__ not in ('list_assets_route', 'get_tags', 'get_tags_refine')
                    or self.context.get() is None):
                return await handler(request)
            query = SimpleNamespace(query=request.query, rel_url=request.rel_url)
            async with slots:
                return await asyncio.to_thread(run, handler, query)

        app.middlewares.append(catalog_reads)

    def middleware(self):
        import folder_paths

        @web.middleware
        async def asset_middleware(request, handler):
            path = request.path
            asset_path = path == '/api/assets' or path.startswith('/api/assets/') or path == '/api/tags'
            if not self.ready:
                if asset_path or path in ('/view', '/api/view'):
                    return web.json_response({'error': 'Asset permission adapter unavailable'}, status=503)
                return await handler(request)
            user_id = request.get('user_id') or ''
            with self.scope(user_id, write=request.method not in ('GET', 'HEAD', 'OPTIONS')):
                users = self.context.get()[1]
                if path in ('/view', '/api/view') and not users.get(user_id, {}).get('admin'):
                    filename = request.query.get('filename', '')
                    if not filename.startswith('blake3:'):
                        filename, root = folder_paths.annotated_filepath(filename)
                        root = root or folder_paths.get_directory_by_type(request.query.get('type', 'output'))
                        if not root or not filename or '..' in filename or os.path.isabs(filename):
                            return web.Response(status=403)
                        candidate = os.path.join(root, request.query.get('subfolder', ''), os.path.basename(filename))
                        if not self._path_visible(candidate, user_id, users, False):
                            return web.Response(status=403)
                if path.startswith(('/api/assets/seed', '/api/assets/prune')):
                    if not self.context.get()[1].get(user_id, {}).get('admin'):
                        return web.json_response({'error': 'Administrator required'}, status=403)
                return await handler(request)
        return asset_middleware
