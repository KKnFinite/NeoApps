"""Exercise the actual CI and Render commands against an isolated, disposable database."""
from contextlib import closing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
URI = os.environ.get("NEOERMAC_TEST_POSTGRES_URL")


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

    def test_routine_migration_preserves_commissioned_binding_and_archive(self):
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
        first = self.commit("routine release after commissioning")
        original = self.data()
        self.release(first)
        self.gate(first)
        self.serve()
        self.q.execute("SELECT ermac_writer_policy()")
        self.assertEqual(self.q.fetchone()[0], self.env["RELEASE_COORDINATOR"])
        self.assertEqual(self.data(), original)
