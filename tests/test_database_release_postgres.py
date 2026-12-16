"""Exercise the actual CI and Render commands against an isolated, disposable database."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
URI = os.environ.get("NEOERMAC_TEST_POSTGRES_URL")


class ReleaseInputs(unittest.TestCase):
    def test_uncertain_changes_require_bootstrap(self):
        from unittest.mock import patch
        from scripts import database_release as release

        with tempfile.TemporaryDirectory() as directory, patch.object(release, "ROOT", Path(directory)):
            cwd = Path.cwd()
            os.chdir(directory)
            try:
                self.check_git_inputs(release)
            finally:
                os.chdir(cwd)

    def check_git_inputs(self, release):
        from types import SimpleNamespace as receipt
        git = release.git
        git("init", "-q")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "test@example.invalid")
        git("config", "commit.gpgsign", "false")

        def commit(path, contents):
            file = Path(path)
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text(contents)
            git("add", ".")
            git("commit", "-qm", "release input")
            sha = git("rev-parse", "HEAD").decode().strip()
            return receipt(sha=sha, digest=release.bootstrap_digest(sha))

        path = "app/services/arrival_variance.py"
        source = "def utc_instant(value): return value + 1"
        base = commit(path, source)
        view = commit(path, source.replace("+ 1", "+ 2"))
        self.assertTrue(release.runtime_change_only(base, view.sha))
        self.assertFalse(release.runtime_change_only(receipt(sha=base.sha, digest="0"*64), view.sha))
        for name, content in [
            (path, "import json\n" + source), (path, "def utc_instant(value): return repair(value)"),
            ("app/models/mission.py", "id = 1"), ("app/services/permission_rules.py", "rule = 1"),
            ("scripts/neoermac_runtime_grants.json", "{}"), ("requirements.txt", "dependency"),
            ("scripts/database-release-linux-py314.lock", "pins"), ("app/static/new_seed.sql", "seed"),
            ("app/new_helper.py", "def helper(): pass"), ("unknown.bin", "?"),
        ]:
            with self.subTest(name=name):
                new = commit(name, content)
                self.assertNotEqual(view.digest, new.digest)
                self.assertFalse(release.runtime_change_only(view, new.sha))
                view = new


@unittest.skipUnless(URI, "Requires disposable loopback PostgreSQL")
class ReleaseSequence(unittest.TestCase):
    def setUp(self):
        url = make_url(URI)
        if url.host not in ("localhost", "127.0.0.1") or not url.database.startswith("neoermac_test_"):
            self.fail("Unsafe database rehearsal target")
        url = url.set(drivername="postgresql")
        admin = psycopg2.connect(url.render_as_string(hide_password=False))
        admin.autocommit = True
        self.addCleanup(admin.close)
        cursor = admin.cursor()
        suffix = uuid4().hex[:12]
        migrator, writer = "migration_" + suffix, "writer_" + suffix
        archiver, group = "archive_" + suffix, "coord_" + suffix
        database = "neoermac_test_release_" + suffix
        password = uuid4().hex
        for role in (migrator, writer, archiver):
            cursor.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD %s").format(sql.Identifier(role)), (password,))
            self.addCleanup(cursor.execute, sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
        cursor.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(group)))
        self.addCleanup(cursor.execute, sql.SQL("DROP ROLE {}").format(sql.Identifier(group)))
        cursor.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(group), sql.Identifier(writer)))
        cursor.execute(sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0 ENCODING 'UTF8'").format(
            sql.Identifier(database), sql.Identifier(migrator)))
        self.addCleanup(cursor.execute, sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))
        cursor.execute(sql.SQL("ALTER DATABASE {} SET jit=off").format(sql.Identifier(database)))
        self.migrator = url.set(database=database, username=migrator, password=password).render_as_string(hide_password=False)
        self.runtime = url.set(database=database, username=writer, password=password).render_as_string(hide_password=False)
        self.db = psycopg2.connect(self.migrator)
        self.addCleanup(self.db.close)
        self.db.autocommit = True
        self.q = self.db.cursor()
        script = (ROOT / "scripts/commission_database_release.sql").read_text()
        self.q.execute(script.replace(':"migrator"', sql.Identifier(migrator).as_string(self.db))
                       .replace(':"writer"', sql.Identifier(writer).as_string(self.db)))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        shutil.copytree(ROOT / "app", self.repo / "app", ignore=shutil.ignore_patterns("static", "__pycache__"))
        for asset in ("css/sequence.json", "images/optimized/manifest.json"):
            destination = self.repo / "app/static" / asset
            destination.parent.mkdir(parents=True)
            shutil.copy(ROOT / "app/static" / asset, destination)
        shutil.copytree(ROOT / "scripts", self.repo / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "integrations", self.repo / "integrations", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / ".gitignore", self.repo)
        shutil.copy(ROOT / "run.py", self.repo)
        self.env = {k: v for k, v in os.environ.items() if k in (
            "PATH", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "LANG",
            "LD_LIBRARY_PATH", "TZDIR", "PYTHONTZPATH")}
        self.env.update(RELEASE_DATABASE=database, RELEASE_SCHEMA="public", RELEASE_MIGRATOR=migrator,
                        DEFAULT_GATEWAY_CODE="RFD",
                        RELEASE_WRITER=writer, RELEASE_ARCHIVER=archiver, RELEASE_COORDINATOR=group,
                        BOOTSTRAP_ADMIN_USERNAME="disposable",
                        BOOTSTRAP_ADMIN_EMAIL="disposable@example.test", GITHUB_EVENT_NAME="push",
                        GITHUB_REF="refs/heads/main", GITHUB_REPOSITORY="KKnFinite/NeoApps",
                        SECRET_KEY="disposable-release-signing-key-only-87")
        self.command(["git", "init", "-q"])
        for key, value in (("user.name", "Disposable"), ("user.email", "test@example.test"),
                           ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
            self.command(["git", "config", key, value])
        self.command([sys.executable, "scripts/bootstrap_database.py"], DATABASE_URL=self.migrator,
                     BOOTSTRAP_ADMIN_PASSWORD=uuid4().hex)
        self.q.execute(sql.SQL("GRANT SELECT ON TABLE users,gateways,account_security_events TO {}").format(sql.Identifier(writer)))
        self.q.execute("""INSERT INTO account_security_events
            (actor_user_id,subject_user_id,action,details,created_at)
            SELECT id,id,'disposable_release_fixture','{}',now() FROM users""")
        self.command([sys.executable, "-c", """
from datetime import date, datetime
from app import create_app
from app.extensions import db
from app.models import Gateway, SortDateOperation, SortDateMission
with create_app(auto_bootstrap=False).app_context():
    op = SortDateOperation(gateway=Gateway.query.one(), gateway_code='RFD', sort_name='night',
                           sort_date=date(2026, 12, 2))
    db.session.add(SortDateMission(sort_date_operation=op, sort_date=op.sort_date, gateway_code='RFD',
        sort_name='night', mission_type='departure', mission_source='manual', flight_number='TEST87',
        assigned_tail_number='TEST01', origin='RFD', destination='SDF',
        planned_datetime_local=datetime(2026, 12, 2, 23), timezone='America/Chicago'))
    db.session.commit()
"""], DATABASE_URL=self.migrator)

    def command(self, args, *, ok=True, **env):
        p = subprocess.run(args, cwd=self.repo, env=self.env | env, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
        if ok:
            self.assertEqual(p.returncode, 0, p.stdout[-1800:])
        else:
            self.assertNotEqual(p.returncode, 0, p.stdout[-1800:])
        return p.stdout.strip()

    def commit(self, title):
        self.command(["git", "add", "."])
        self.command(["git", "commit", "-qm", title])
        return self.command(["git", "rev-parse", "HEAD"])

    def release(self, sha, **kw):
        return self.command([sys.executable, "scripts/database_release.py", "migrate"],
                            GITHUB_SHA=sha, MIGRATION_DATABASE_URL=self.migrator, **kw)

    def gate(self, sha, **kw):
        return self.command([sys.executable, "scripts/database_release.py", "verify"],
                            RENDER_GIT_COMMIT=sha, DATABASE_URL=self.runtime, **kw)

    def data(self):
        self.q.execute("""SELECT (SELECT md5(string_agg(to_jsonb(u)::text,'' ORDER BY id)) FROM users u),
            (SELECT md5(string_agg(row_to_json(e)::text,'' ORDER BY id)) FROM account_security_events e),
            (SELECT array_agg(code ORDER BY id) FROM gateways),
            (SELECT md5(string_agg(row_to_json(m)::text,'' ORDER BY id)) FROM sort_date_missions m)""")
        return self.q.fetchone()

    def serve(self):
        self.command([sys.executable, "-c", """
import os, gunicorn
from run import app
from app.extensions import db
from app.models import Gateway
assert 'MIGRATION_DATABASE_URL' not in os.environ and 'BOOTSTRAP_ADMIN_PASSWORD' not in os.environ
with app.app_context():
    assert Gateway.query.first().code == 'RFD'
client = app.test_client()
assert client.get('/healthz').data == b'ok'
assert client.get('/motherbrain/master-schedule').status_code in (302, 303)
"""], DATABASE_URL=self.runtime)

    def test_table_discovery_runs_metadata_hooks_and_installs_new_models(self):
        self.command([sys.executable, "-c", """
from sqlalchemy import Column, Integer, Table, event, inspect
from app import create_app
from app.extensions import db
from app.services.database_bootstrap import _create_application_tables

with create_app(auto_bootstrap=False).app_context(), db.engine.connect() as connection:
    original = db.engines[None]
    db.engines[None] = connection
    created = []
    @event.listens_for(db.metadata, "after_create")
    def record_tables(metadata, bind, tables, **kwargs):
        assert bind is connection
        created.append([table.name for table in tables])
    try:
        _create_application_tables()
        assert created == [[]], created
        Table("release_model_probe", db.metadata, Column("id", Integer, primary_key=True))
        _create_application_tables()
        assert created == [[], ["release_model_probe"]], created
        assert inspect(connection).has_table("release_model_probe")
    finally:
        connection.rollback()
        db.engines[None] = original
"""], DATABASE_URL=self.migrator)
        self.q.execute("SELECT to_regclass('release_model_probe')")
        self.assertIsNone(self.q.fetchone()[0])

    def test_release_migration_reuse_failure_and_recovery(self):
        # A real legacy column that canonical schema synchronization already knows how to upgrade.
        original = self.data()
        self.q.execute("ALTER TABLE neorain_operational_settings DROP COLUMN default_planned_fph")
        self.q.execute("ALTER TABLE users DROP COLUMN temporary_password_expires_at")
        first = self.commit("existing compatibility migration")
        self.gate(first, ok=False)
        self.release(first, GITHUB_REF="refs/heads/untrusted", ok=False)
        self.release("0" * 40, ok=False)
        self.assertIn("bootstrap verified", self.release(first))
        self.gate(first)
        group = sql.Identifier(self.env["RELEASE_COORDINATOR"])
        self.q.execute(sql.SQL("GRANT INSERT ON neoapps_release.receipts TO {}").format(group))
        self.gate(first, ok=False)
        self.q.execute(sql.SQL("REVOKE INSERT ON neoapps_release.receipts FROM {}").format(group))
        self.gate(first)
        self.serve()
        self.q.execute("SELECT default_planned_fph FROM neorain_operational_settings")
        self.assertEqual(self.data(), original)
        self.assertIn("already verified", self.release(first))
        docs = self.repo / "docs"
        docs.mkdir()
        (docs / "note.md").write_text("document-only release")
        second = self.commit("no migration")
        self.gate(second, ok=False)
        self.assertIn("schema reused", self.release(second))
        self.gate(second)
        self.serve()
        self.gate(first, ok=False)
        self.gate(second, MIGRATION_DATABASE_URL=self.migrator, ok=False)
        with closing(psycopg2.connect(self.runtime)) as runtime, runtime.cursor() as cur:
            cur.execute("SELECT id FROM users")
            self.assertTrue(cur.fetchall())
            with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                cur.execute("DELETE FROM neoapps_release.receipts")
        # Fail after the legacy bootstrap's internal commits. Both DDL and DML must roll back.
        pipeline = self.repo / "app/services/database_bootstrap.py"
        original_source = pipeline.read_bytes()
        source = pipeline.read_text(encoding="utf-8")
        at = '    return {\n        "username": user.username,'
        self.assertIn(at, source)
        pipeline.write_text(source.replace(at, """    db.session.execute(db.text("CREATE TABLE release_test_probe (id int)"))
    db.session.execute(db.text("UPDATE users SET full_name='test failure' WHERE id=1"))
    db.session.commit()
    raise RuntimeError("disposable injected failure")
""" + at), encoding="utf-8")
        failed = self.commit("disposable failed migration")
        self.release(failed, ok=False)
        self.gate(failed, ok=False)
        self.gate(second)
        self.command(["git", "checkout", "-q", second])
        self.serve()
        self.command(["git", "checkout", "-q", failed])
        self.q.execute("SELECT to_regclass('release_test_probe')")
        self.assertIsNone(self.q.fetchone()[0])
        self.assertEqual(self.data(), original)
        pipeline.write_bytes(original_source)
        recovered = self.commit("revert failed migration")
        self.release(recovered)
        self.gate(recovered)
        self.serve()
        self.command(["git", "checkout", "-q", first])
        self.release(first, ok=False)
        self.gate(recovered)
        self.q.execute("SELECT migrated FROM neoapps_release.receipts ORDER BY sequence")
        self.assertEqual(self.q.fetchall(), [(True,), (False,), (False,)])
        self.assertEqual(self.data(), original)

    def commission(self):
        self.command([sys.executable, "-c", """
import os
from sqlalchemy import create_engine
from app.services.neoermac_publication_fence import install
from scripts.neoermac_database_roles import prepare
with create_engine(os.environ['DATABASE_URL']).begin() as conn:
    install(conn)
    prepare(conn, os.environ['RELEASE_WRITER'], os.environ['RELEASE_ARCHIVER'],
            os.environ['RELEASE_COORDINATOR'], apply=True)
"""], DATABASE_URL=self.migrator)

    def paused_release(self, sha, while_paused, *, ok=False):
        """Pause the temporary copy inside bootstrap after the initial pin read."""
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.q.execute("SELECT pg_advisory_lock(2990001)")
            try:
                task = pool.submit(self.release, sha, ok=ok)
                while not task.done():  # self.command enforces the subprocess timeout.
                    self.q.execute("""SELECT 1 FROM pg_locks WHERE locktype='advisory'
                        AND NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid))""")
                    if self.q.fetchone():
                        break
                    time.sleep(0.05)
                else:
                    self.fail(f"Bootstrap never reached the barrier: {task.result()}")
                while_paused()
            finally:
                self.q.execute("SELECT pg_advisory_unlock(2990001)")
            return task.result()

    def test_operational_writer_during_full_sync_and_bootstrap_pin_races(self):
        self.commission()
        initial = self.commit("commissioned")
        self.release(initial)
        pipeline = self.repo / "app/services/database_bootstrap.py"
        source = pipeline.read_text(encoding="utf-8")
        target = "    sync_database_schema(app)"
        self.assertEqual(source.count(target), 1)
        source = source.replace(
            target, '    db.session.execute(db.text("SELECT pg_advisory_xact_lock(2990001)"))\n' + target
        )
        pipeline.write_text(source.replace('"Sunrise", "Preload"', '"Sunrise", "Preload", "Release Probe"'),
                            encoding="utf-8")
        changed = self.commit("force protected synchronization with a seed")

        def check_rollback():
            self.q.execute("SELECT sha FROM neoapps_release.receipts ORDER BY sequence")
            self.assertEqual(self.q.fetchall(), [(initial,)])
            self.q.execute("SELECT count(*) FROM staffing_units WHERE name='Release Probe'")
            self.assertEqual(self.q.fetchone(), (0,))

        with closing(psycopg2.connect(self.runtime)) as writer, writer.cursor() as cursor:
            def take_gateway():
                # Real Conductor writes serialize on this exact Gateway row.
                # NOWAIT turns the old release-long blocking bug into a deterministic failure.
                cursor.execute("SELECT id FROM gateways WHERE code='RFD' FOR UPDATE NOWAIT")
                return cursor.fetchone()[0]

            def rename():
                cursor.execute("UPDATE gateways SET name='Concurrent rename' WHERE id=%s", (take_gateway(),))
                writer.commit()

            result = self.paused_release(changed, rename)
            self.assertIn("ValueError", result)
            self.q.execute("SELECT name FROM gateways WHERE code='RFD'")
            self.assertEqual(self.q.fetchone(), ("Concurrent rename",))
            check_rollback()

            def revoke():
                cursor.execute("SELECT id FROM users WHERE username='disposable' FOR UPDATE NOWAIT")
                cursor.execute("UPDATE users SET is_active=false WHERE id=%s", cursor.fetchone())
                writer.commit()

            self.paused_release(changed, revoke)
            self.q.execute("SELECT is_active FROM users WHERE username='disposable'")
            self.assertEqual(self.q.fetchone(), (False,))
            check_rollback()
            self.q.execute("UPDATE users SET is_active=true WHERE username='disposable'")

            # The writer still owns its row at the terminal check. The release must yield.
            self.assertIn("OperationalError", self.paused_release(changed, take_gateway))
            writer.rollback()
            check_rollback()
            self.gate(initial)
            self.gate(changed, ok=False)

            def save():
                cursor.execute("""INSERT INTO neosektor_sort_states
                    (gateway_id,gateway_code,sort_date,sort_name,active_wave,planned_total,
                     unloaded_total,back_pickup_mask,stop_sign,stop_sign_version,cut_discharge,
                     discharge_auto_fired,created_at,updated_at)
                    VALUES (%s,'RFD','2026-12-02','night','1ST WAVE',10,0,128,false,0,false,false,now(),now())""",
                    (take_gateway(),))
                writer.commit()

            self.assertIn("bootstrap verified", self.paused_release(changed, save, ok=True))

        self.gate(changed)
        self.q.execute("SELECT planned_total,back_pickup_mask FROM neosektor_sort_states")
        self.assertEqual(self.q.fetchall(), [(10, 128)])
        self.q.execute("SELECT count(*) FROM staffing_units WHERE name='Release Probe'")
        self.assertEqual(self.q.fetchone(), (1,))

    def test_routine_migration_preserves_commissioned_binding_and_archive(self):
        self.commission()
        first = self.commit("routine release after commissioning")
        original = self.data()
        self.release(first)
        self.gate(first)
        self.serve()
        self.q.execute("SELECT ermac_writer_policy()")
        self.assertEqual(self.q.fetchone()[0], self.env["RELEASE_COORDINATOR"])
        self.assertEqual(self.data(), original)

        # A new SHA must still pass the exact runtime gate even when DDL is unnecessary.
        for name in ("board.css", "board.js"):
            (self.repo / "app/static" / name).write_text("/* presentation */")
        assets = self.commit("CSS and JS only")
        self.assertIn("schema reused", self.release(assets))
        self.gate(assets)
        view = self.repo / "app/services/arrival_variance.py"
        view.write_text(view.read_text().replace("instant >= start", "start <= instant"))
        python = self.commit("equivalent calculation in reviewed board code")
        self.release(python, BOOTSTRAP_ADMIN_USERNAME="missing", ok=False)
        self.q.execute(sql.SQL("GRANT DELETE ON users TO {}").format(sql.Identifier(self.env["RELEASE_ARCHIVER"])))
        self.release(python, ok=False)
        self.gate(assets)
        self.q.execute(sql.SQL("REVOKE DELETE ON users FROM {}").format(sql.Identifier(self.env["RELEASE_ARCHIVER"])))
        self.assertIn("schema reused", self.release(python))
        self.gate(python)

        # ROW EXCLUSIVE is compatible with ordinary reads and writes but not with
        # index creation, trigger replacement, or exclusive table upgrades.
        pipeline = self.repo / "app/services/database_bootstrap.py"
        pipeline.write_text(pipeline.read_text().replace('"Sunrise", "Preload"', '"Sunrise", "Preload", "Fixture"'))
        self.q.execute("DELETE FROM permission_rules WHERE permission_key='neoapps.portal.view'")
        self.q.execute("""UPDATE permission_rules SET minimum_role='grandmaster', description='custom'
                          WHERE permission_key='neosubzero.callouts.edit'""")
        seed = self.commit("add seed to a current schema")
        with closing(psycopg2.connect(self.migrator)) as busy, busy.cursor() as reader:
            reader.execute("""LOCK TABLE sort_date_operations, sort_date_missions, sort_date_tail_states,
                neoermac_uld_requests, neoscorpion_fuel_work_states, neoscorpion_fuel_tank_states,
                neoscorpion_fueling_events, neoscorpion_fueling_event_tank_snapshots,
                staffing_people, staffing_work_assignments, staffing_shift_flow_plans, staffing_units,
                neosubzero_spray_records, neosubzero_audit_entries, frost_document_audits,
                frost_history_tasks, frost_model_artifacts, frost_model_releases IN ROW EXCLUSIVE MODE""")
            self.assertIn("bootstrap verified", self.release(seed))
        self.gate(seed)
        self.q.execute("""SELECT minimum_role FROM permission_rules
                          WHERE permission_key IN ('neoapps.portal.view','neosubzero.callouts.edit')
                          ORDER BY permission_key""")
        self.assertEqual(self.q.fetchall(), [("watcher",), ("grandmaster",)])
        self.q.execute("SELECT count(*) FROM staffing_units WHERE name='Fixture'")
        self.assertEqual(self.q.fetchone(), (1,))
        self.assertEqual(self.data(), original)

    def test_contended_upgrade_retries_only_after_rollback_and_restores_real_guards(self):
        initial = self.commit("initialized")
        self.release(initial)
        original = self.data()
        self.q.execute("ALTER TABLE sort_date_missions DISABLE TRIGGER neo_mission_identity")
        self.q.execute("ALTER TABLE sort_date_missions DROP CONSTRAINT ck_sort_date_missions_arrival_status")
        self.q.execute("""ALTER TABLE sort_date_missions ADD CONSTRAINT ck_sort_date_missions_arrival_status
            CHECK (arrival_status IN ('scheduled','en_route','on_ground','arrived','unloaded','cancelled','wrong'))""")
        self.q.execute("ALTER TABLE neoermac_uld_requests DROP CONSTRAINT uq_neoermac_uld_request_scope_requester")
        self.q.execute("ALTER TABLE neoscorpion_fuel_work_states ALTER COLUMN visit_number DROP NOT NULL")
        self.q.execute("ALTER TABLE neorain_operational_settings DROP COLUMN default_planned_fph")
        path = self.repo / "app/services/schema_sync.py"
        path.write_text(path.read_text() + "\n# retained installation upgrade\n")
        upgrade = self.commit("retained schema sync")
        with closing(psycopg2.connect(self.migrator)) as reader, reader.cursor() as cur:
            cur.execute("SELECT 1 FROM sort_date_missions")
            self.assertIn("OperationalError", self.release(upgrade, ok=False))
            cur.execute("SELECT count(*) FROM sort_date_missions")
            self.assertEqual(cur.fetchone(), (1,))
        self.gate(initial)
        self.gate(upgrade, ok=False)
        self.q.execute("""SELECT 1 FROM pg_attribute WHERE attrelid='neorain_operational_settings'::regclass
                           AND attname='default_planned_fph' AND NOT attisdropped""")
        self.assertIsNone(self.q.fetchone())
        self.assertIn("bootstrap verified", self.release(upgrade))
        self.gate(upgrade)
        self.q.execute("SELECT default_planned_fph FROM neorain_operational_settings")
        self.q.execute("""SELECT attnotnull FROM pg_attribute WHERE attrelid='neoscorpion_fuel_work_states'::regclass
                          AND attname='visit_number'""")
        self.assertEqual(self.q.fetchone(), (True,))
        self.q.execute("""SELECT tgenabled FROM pg_trigger WHERE tgname='neo_mission_identity'
                          AND tgrelid='sort_date_missions'::regclass""")
        self.assertEqual(self.q.fetchone(), ("O",))
        with self.assertRaises(psycopg2.errors.CheckViolation):
            self.q.execute("UPDATE sort_date_missions SET arrival_status='wrong'")
        self.q.execute("""SELECT count(*) FROM pg_constraint WHERE conname='uq_neoermac_uld_request_scope_requester'
                           AND conrelid='neoermac_uld_requests'::regclass AND convalidated""")
        self.assertEqual(self.q.fetchone(), (1,))
        self.assertEqual(self.data(), original)
        self.command(["git", "checkout", "-q", initial])
        self.serve()
