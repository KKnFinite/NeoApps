"""Focused release routing and fail-closed verification of GitHub's run records."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import release_ci as ci


class ProfilesTest(unittest.TestCase):
    def select(self, paths, *, patch_text="", old="", new=""):
        def git(command, *args):
            if command == "show":
                return old if args[0].startswith("base:") else new
            if args[0] == "--no-renames":
                return "".join(f":100644 100644 0123456 7654321 M\0{name}\0" for name in paths)
            return patch_text
        with patch.object(ci, "git", side_effect=git), patch.object(ci, "asset_manifest", return_value=True):
            return ci.profile("base", "head")

    def test_presentation_only(self):
        style = "app/static/css/23-shared.css"
        changes = "-  color: #333;\n+  color: #444;"
        self.assertEqual(self.select([style], patch_text=changes), ("presentation", ()))
        self.assertEqual(self.select([style], patch_text="+background: url(https://example.com);")[0], "full")
        self.assertEqual(self.select([style, ci.WORKFLOW], patch_text=changes)[0], "full")

    def test_known_operational_projection(self):
        surface = "app/services/arrival_variance.py"
        old = "import datetime\ndef arrival_variance_minutes(x): return x + 1\n"
        new = "import datetime\ndef arrival_variance_minutes(x): return x + 2\n"
        self.assertEqual(self.select([surface], old=old, new=new),
                         ("operational", ("tests/test_neoraiden.py",)))
        self.assertEqual(self.select([surface], old=old, new=new.replace("x + 2", "db.session.execute(x)"))[0], "full")
        self.assertEqual(self.select([surface], old=old, new="from app import db\n" + new)[0], "full")
        self.assertEqual(self.select([surface, "app/auth/decorators.py"], old=old, new=new)[0], "full")

    def test_manifest_preserves_metadata_and_validates_touched_assets(self):
        actual = b".example { color: red; }\n"
        sample = dict(description="cascade", original_sha256_lf="historical", original_bytes_lf=42,
                      stylesheets=[
                          dict(file="changed.css", scope="shared", bytes=len(actual),
                               sha256=hashlib.sha256(actual).hexdigest()),
                          dict(file="unrelated.css", scope="shared", bytes=7, sha256="pre-existing"),
                      ])
        before, after = deepcopy(sample), deepcopy(sample)
        before["stylesheets"][0]["sha256"] = "old"
        with patch.object(ci, "git", side_effect=lambda cmd, ref: json.dumps(
            before if ref.startswith("base:") else after
        )), patch.object(ci.subprocess, "check_output", return_value=actual) as check:
            self.assertTrue(ci.asset_manifest("base", "head", {"app/static/css/changed.css"}))
            check.assert_called_once()
            after["stylesheets"][0]["sha256"] = "bad"
            self.assertFalse(ci.asset_manifest("base", "head", {"app/static/css/changed.css"}))
            after["description"] = "unreviewed"
            self.assertFalse(ci.asset_manifest("base", "head", {"app/static/css/changed.css"}))

    def test_database_and_release_inputs_require_full_verification(self):
        for path in ("app/models/gateway.py", "scripts/database_release.py", "requirements.txt",
                     "requirements.in", ".python-version", "scripts/render-runtime-linux-py314.lock",
                     "tests/permission_gate/workloads.txt", "app/templates/base.html", ci.WORKFLOW):
            with self.subTest(path=path):
                self.assertEqual(self.select([path]), ("full", ()))

    def test_planner_uses_full_when_git_or_api_metadata_is_unavailable(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), patch(
                "sys.argv", ["policy", "a"*40, "b"*40, "push"]
            ), patch.object(ci, "git", side_effect=OSError("unavailable")):
                ci.main()
            self.assertIn("profile=full", output.read_text())
            self.assertIn("reuse=\n", output.read_text())


class EvidenceTest(unittest.TestCase):
    base, head, tree, tip, tested = (letter * 40 for letter in "abcde")
    image = "ubuntu24-20261208.1.0"

    def setUp(self):
        repository = {"full_name": ci.REPO}
        self.pr = dict(number=17, merged=True, merge_commit_sha=self.head, merged_at="2026-12-08T22:00:00Z",
                       head={"repo": repository, "sha": self.tip}, base={"repo": repository, "ref": "main"})
        self.run = dict(id=37, path=ci.WORKFLOW, event="pull_request", status="completed", conclusion="success",
                        run_attempt=1, head_sha=self.tip, repository=repository, head_repository=repository,
                        pull_requests=[{"number": 17}], updated_at="2026-12-08T21:59:00Z")
        self.jobs = [dict(name=name, status="completed", conclusion="success", steps=[
            dict(name=f"Covered tree {self.tested} operational {self.image} 17", conclusion="success")
        ]) for name in ci.REQUIRED]
        self.commit = {"tree": {"sha": self.tree}, "parents": [{"sha": self.base}, {"sha": self.tip}]}

    def resolve(self, newer=()):
        response = {
            f"commits/{self.head}/pulls": [{"number": 17}],
            "pulls/17": self.pr,
            "actions/workflows/database-release.yml/runs": {"workflow_runs": [*newer, self.run]},
            "actions/runs/37/attempts/1/jobs": {"jobs": self.jobs},
            f"git/commits/{self.tested}": self.commit,
        }
        return ci.matching_run(self.base, self.head, self.tree, "operational", self.image,
                               get=lambda endpoint, **query: response[endpoint])

    def test_matching_pr_reuses_squashed_tree(self):
        self.assertEqual(self.resolve(), 37)

    def test_rejects_different_base_or_tree(self):
        for key, value in (("tree", {"sha": "0"*40}), ("parents", [{"sha": "0"*40}, {"sha": self.tip}])):
            with self.subTest(key=key), patch.dict(self.commit, {key: value}):
                self.assertIsNone(self.resolve())

    def test_rejects_missing_failed_duplicate_or_unverified_job(self):
        for mutate in (lambda jobs: jobs.pop(), lambda jobs: jobs[0].update(conclusion="failure"),
                       lambda jobs: jobs.append(jobs[0]), lambda jobs: jobs[0].update(steps=[]),
                       lambda jobs: jobs[0]["steps"][0].update(name="Covered tree supplied-by-pr operational invalid")):
            original = deepcopy(self.jobs)
            mutate(self.jobs)
            self.assertIsNone(self.resolve())
            self.jobs = original

    def test_rejects_superseded_run_and_runner_mismatch(self):
        self.assertIsNone(self.resolve([dict(self.run, id=99, conclusion="failure")]))
        self.assertIsNone(self.resolve([dict(self.run, id=99, run_attempt=2)]))
        self.image = "ubuntu24-20261209.9.9"
        self.assertIsNone(self.resolve())
