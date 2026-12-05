"""Compare a real application unittest on two byte-identical disposable PostgreSQL fixtures.

Linux CI only. The fixture is seeded as owner, cloned by PostgreSQL, then forked so that
random IDs, signed forms, clocks and in-memory setup state are identical at the fork.
An application assertion must use a fresh connection authenticated as the expected login.
"""
import argparse
import contextlib
import io
import json
import multiprocessing
import os
import shutil
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, make_url

from app.extensions import db
from app.services.neoermac_publication_fence import install
from scripts.neoermac_database_roles import configure_operational_login


def credentials():
    urls = [make_url(os.environ[key]) for key in ('PERMISSION_TEST_OWNER_URL', 'PERMISSION_TEST_WRITER_URL')]
    for url in urls:
        if (url.drivername != 'postgresql' or url.host not in ('127.0.0.1', 'localhost')
                or url.database != 'neostaffing_test_gate' or url.query or not url.username):
            raise ValueError("Use only the dedicated loopback test database")
    owner, writer = urls
    if (owner.host, owner.port) != (writer.host, writer.port) or owner.username == writer.username:
        raise ValueError("Expected two independent roles on one disposable cluster")
    return owner, writer


def pg_command(conn, command, *identifiers):
    with conn.cursor() as cursor:
        cursor.execute(sql.SQL(command).format(*(sql.Identifier(x) for x in identifiers)))


def exercise(case, app, url, schema, pipe):
    from flask import request, request_finished
    engine = create_engine(url, connect_args={'options': f'-csearch_path={schema} -clock_timeout=10000 -cstatement_timeout=60000'})
    errors = set()
    routes = set()
    operations = set()
    calls = 0
    def check_connection(conn, cursor, statement, *args):
        nonlocal calls
        info = conn.connection.driver_connection.info
        if (info.user, info.dbname) != (url.username, url.database):
            raise AssertionError("Application used a connection outside its test identity")
        calls += 1
        frame = sys._getframe(1)
        while frame:
            module = frame.f_globals.get('__name__', '')
            if module.startswith(('app.', 'integrations.')):
                operations.add(module + '.' + frame.f_code.co_name)
                break
            frame = frame.f_back
    def record_route(sender, response, **kwargs):
        if request.endpoint:
            routes.add((request.method, request.endpoint, response.status_code))
    def collect_error(context):
        exc = context.original_exception
        if getattr(exc, 'pgcode', None) == '42501':
            errors.add(exc.diag.message_primary)
    db.engines[None] = engine
    # Some race tests use an independent SQLAlchemy connection to observe locks,
    # and restart tests launch a fresh application process using the fixture URL.
    # Both must authenticate to the same clone under the role being exercised.
    uri = url.render_as_string(hide_password=False)
    os.environ['NEOSTAFFING_TEST_POSTGRES_URL'] = uri
    os.environ.pop('PERMISSION_TEST_OWNER_URL', None)
    os.environ.pop('PGPASSWORD', None)
    app.config['SQLALCHEMY_DATABASE_URI'] = uri
    for attribute in ('engine', 'admin', 'admin_engine'):
        if isinstance(getattr(case, attribute, None), Engine):
            setattr(case, attribute, engine)
    event.listen(Engine, 'before_cursor_execute', check_connection)
    event.listen(Engine, 'handle_error', collect_error)
    request_finished.connect(record_route, app, weak=False)
    result = {'passed': False}
    try:
        with engine.connect() as conn:
            assert conn.execute(text('SELECT current_user, session_user')).one() == (url.username, url.username)
        with contextlib.redirect_stdout(io.StringIO()):
            getattr(case, case._testMethodName)()
        if calls < 2:
            raise AssertionError("Test exercised no application SQL")
        result['passed'] = not errors
    except BaseException:
        result['error'] = traceback.format_exc()[-2300:]
    finally:
        result.update(denials=sorted(errors), statements=calls - 1, routes=sorted(routes), sql_callers=sorted(operations))
        pipe.send(result)
        pipe.close()


def compare(name, *, release_schema=False):
    from flask import current_app, has_app_context
    owner, writer = credentials()
    tag = uuid4().hex
    seed = 'neostaffing_test_seed_' + tag
    clone = 'neostaffing_test_copy_' + tag
    admin = psycopg2.connect(owner.render_as_string(hide_password=False))
    admin.autocommit = True
    allocated = []
    result = {'test': name}
    try:
        pg_command(admin, 'CREATE DATABASE {}', seed)
        allocated.append(seed)
        fixture_url = owner.set(database=seed)
        fixture_uri = fixture_url.render_as_string(hide_password=False)
        os.environ['NEOSTAFFING_TEST_POSTGRES_URL'] = fixture_uri
        # Import only after setting the fixture URI. Native test modules capture it at import.
        module, klass, method = name.rsplit('.', 2)
        import importlib
        cls = getattr(importlib.import_module('tests.' + module), klass)
        case = cls(method)
        tracked = set()
        def remember(conn):
            tracked.add(conn.engine)
        init = db.init_app
        def local_init(app):
            requested = make_url(app.config['SQLALCHEMY_DATABASE_URI'])
            if app.testing and requested.get_backend_name() == 'sqlite':
                app.config.update(SQLALCHEMY_DATABASE_URI=fixture_uri, SQLALCHEMY_ENGINE_OPTIONS={})
            elif requested != fixture_url:
                raise ValueError('Unexpected fixture database')
            if Path(app.instance_path) == Path(__file__).resolve().parents[2] / 'instance':
                app.instance_path = str(files / 'instance')
                Path(app.instance_path).mkdir(exist_ok=True)
            return init(app)
        with contextlib.ExitStack() as stack:
            sandbox = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="neo87-compare-")))
            files = sandbox / "fixture"
            files.mkdir()
            stack.enter_context(patch.object(tempfile, "tempdir", str(files)))
            stack.enter_context(patch.dict(os.environ, {"TMPDIR": str(files)}))
            event.listen(Engine, 'engine_connect', remember)
            stack.callback(event.remove, Engine, 'engine_connect', remember)
            with patch.object(db, 'init_app', local_init):
                if getattr(cls, '__unittest_skip__', False) or getattr(getattr(case, method), '__unittest_skip__', False):
                    raise RuntimeError("Workload was skipped")
                cls.setUpClass()
                stack.callback(cls.tearDownClass)
                case.setUp()
            stack.callback(case.doCleanups)
            stack.callback(case.tearDown)
            app = (current_app._get_current_object() if has_app_context() else
                   getattr(case, 'app', None) or case.fixture.app)
            if not has_app_context():
                stack.enter_context(app.app_context())
            db.session.commit()
            fixture_engine = db.engine
            if release_schema:
                from app.services.schema_sync import sync_database_schema
                sync_database_schema(app)
                db.session.commit()
            with fixture_engine.begin() as conn:
                schema = conn.scalar(text('SELECT current_schema()'))
                if not schema or not schema.replace('_', '').isalnum():
                    raise ValueError('Invalid fixture schema')
                db.metadata.create_all(conn)
                install(conn)
                configure_operational_login(conn, schema, writer.username, apply=True,
                                            require_all_functions=release_schema)
            for engine in tracked:
                engine.dispose()
            pg_command(admin, 'CREATE DATABASE {} TEMPLATE {}', clone, seed)
            allocated.append(clone)
            shutil.copytree(files, sandbox / "original", symlinks=True)
            for label, url in [('owner', fixture_url), ('writer', writer.set(database=clone))]:
                if label == 'writer':
                    shutil.rmtree(files)
                    shutil.copytree(sandbox / "original", files, symlinks=True)
                ctx = multiprocessing.get_context('fork')
                read, write = ctx.Pipe(False)
                process = ctx.Process(target=exercise, args=(case, app, url, schema, write))
                process.start()
                write.close()
                try:
                    if not read.poll(100):
                        raise RuntimeError('Application test timed out')
                    result[label] = read.recv()
                finally:
                    process.join(2)
                    if process.is_alive():
                        process.kill()
                        process.join()
                    read.close()
            # A race may return 200 or 409 depending on which transaction
            # acquires the lock first. The workload verifies contents, allowed
            # outcomes and persisted state for each ordering.
            def endpoints(outcome):
                return {(method, endpoint) for method, endpoint, status in outcome['routes']}
            if endpoints(result['owner']) != endpoints(result['writer']):
                result['fixture_error'] = 'The two logins exercised different HTTP endpoints'
    except Exception:
        result['fixture_error'] = traceback.format_exc()[-2300:]
    finally:
        for database in reversed(allocated):
            pg_command(admin, 'DROP DATABASE {} WITH (FORCE)', database)
        admin.close()
    return result


if __name__ == '__main__':
    def local_connections_only(event_name, args):
        if event_name == 'socket.connect' and isinstance(args[1], tuple) and args[1][0] not in ('127.0.0.1', 'localhost', '::1'):
            raise RuntimeError("Permission tests allow loopback connections only")
    sys.addaudithook(local_connections_only)
    parser = argparse.ArgumentParser()
    parser.add_argument('test')
    parser.add_argument('--release-schema', action='store_true')
    args = parser.parse_args()
    result = compare(args.test, release_schema=args.release_schema)
    print(json.dumps(result))
    sys.exit(0 if all(result.get(k, {}).get('passed') for k in ('owner', 'writer')) and
             'fixture_error' not in result else 1)
