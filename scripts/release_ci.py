"""Select release coverage and verify reusable evidence from GitHub Actions."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode
from urllib.request import Request, urlopen


REPO = "KKnFinite/NeoApps"
WORKFLOW = ".github/workflows/database-release.yml"
REQUIRED = ("rehearse", *(f"permission-compatibility ({i})" for i in range(4)))
CONTROL_FILES = (
    ".github/", ".gitattributes", "scripts/release_ci.py", "scripts/install_database_release.sh",
    "scripts/database_release.py", "scripts/neoermac_database_roles.py", "scripts/database-release*",
    "tests/permission_gate/", "requirements*", "pyproject.toml", "pytest.ini",
)
SHA = re.compile(r"[0-9a-f]{40}\Z")
CSS_FILE = re.compile(r"app/static/css/[a-z0-9][a-z0-9_-]*\.css\Z")
CSS_DECLARATION = re.compile(
    r" *(?:gap|row-gap|column-gap|padding(?:-[a-z]+)?|margin(?:-[a-z]+)?|"
    r"font-size|font-weight|line-height|color|background-color|border-color)"
    r": *[-#.,%a-zA-Z0-9 ]+ *(?:!important)?; *"
)
ASSET_MANIFEST = "app/static/css/sequence.json"
OPERATIONAL_TESTS = {
    "app/services/arrival_variance.py": (
        "tests/test_neoraiden.py", {"arrival_variance_minutes", "overnight_arrival_sta", "utc_instant"}
    ),
    "app/services/neosubzero_operations.py": (
        "tests/test_neosubzero_pretreat.py", {"departure_presentation", "outbound_quick_actions"}
    ),
}


def git(*args):
    return subprocess.check_output(["git", *args], text=True, encoding="utf-8").strip("\n")


def asset_manifest(base, head, changed_files):
    before, after = (json.loads(git("show", f"{sha}:{ASSET_MANIFEST}")) for sha in (base, head))
    def metadata(manifest):
        return {key: value for key, value in manifest.items() if key != "stylesheets"}

    if metadata(before) != metadata(after):
        return False
    def identities(manifest):
        return [{k: v for k, v in row.items() if k not in ("bytes", "sha256")}
                for row in manifest["stylesheets"]]

    if identities(before) != identities(after):
        return False
    for old, row in zip(before["stylesheets"], after["stylesheets"]):
        file = f"app/static/css/{row['file']}"
        if not CSS_FILE.fullmatch(file):
            return False
        if row == old and file not in changed_files:
            continue
        contents = subprocess.check_output(["git", "show", f"{head}:{file}"])
        if row["bytes"] != len(contents) or row["sha256"] != hashlib.sha256(contents).hexdigest():
            return False
    return True


def presentation_function_changes(base, head, path, permitted):
    before, after = (ast.parse(git("show", f"{sha}:{path}")).body for sha in (base, head))
    if len(before) != len(after):
        return False
    for old, new in zip(before, after):
        if ast.dump(old) == ast.dump(new):
            continue
        if not (isinstance(old, ast.FunctionDef) and isinstance(new, ast.FunctionDef)
                and old.name == new.name and old.name in permitted):
            return False
        # Keep the signature, decorators and existing dependency surface.
        def calls(node):
            return {ast.dump(child.func) for child in ast.walk(node) if isinstance(child, ast.Call)}

        if not calls(new) <= calls(old) or any(isinstance(child, (ast.Import, ast.ImportFrom))
                                              for statement in new.body for child in ast.walk(statement)):
            return False
        old.body = new.body = []
        if ast.dump(old) != ast.dump(new):
            return False
    return True


def profile(base, head):
    """Allowlist narrow reviewable surfaces. Anything else requires full coverage."""
    changes = git("diff", "--no-renames", "--raw", "-z", base, head, "--").split("\0")
    if not changes or changes == [""]:
        return "full", ()
    paths = set()
    for info, path in zip(changes[::2], changes[1::2]):
        old_mode, new_mode, _, _, status = info.split()
        if (old_mode, new_mode, status) != (":100644", "100644", "M"):
            return "full", ()
        paths.add(path)
    css = paths - {ASSET_MANIFEST}
    if css and all(CSS_FILE.fullmatch(path) for path in css):
        patch = git("diff", "--no-ext-diff", "--no-textconv", "--unified=0", base, head, "--", *sorted(css))
        lines = [line[1:] for line in patch.splitlines()
                 if line.startswith(("+", "-")) and not line.startswith(("+++ ", "--- "))]
        if lines and all(CSS_DECLARATION.fullmatch(line.replace("\t", " ").strip()) for line in lines):
            if asset_manifest(base, head, css):
                return "presentation", ()
    sources = paths & OPERATIONAL_TESTS.keys()
    suites = {OPERATIONAL_TESTS[source][0] for source in sources}
    if (sources and paths <= sources | suites
            and all(presentation_function_changes(base, head, source, OPERATIONAL_TESTS[source][1])
                    for source in sources)):
        return "operational", tuple(sorted(suites))
    return "full", ()


def api(path, **query):
    url = f"https://api.github.com/repos/{REPO}/{path}"
    if query:
        url += "?" + urlencode(query)
    request = Request(url, headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    with urlopen(request, timeout=8) as response:
        return json.load(response)


def successful_stamp(jobs, selected, image, pr_number):
    names = [job["name"] for job in jobs]
    if any(names.count(name) != 1 for name in REQUIRED):
        return None
    stamps = set()
    for job in jobs:
        if job["name"] not in REQUIRED:
            continue
        if job["status"] != "completed" or job["conclusion"] != "success":
            return None
        matches = [step["name"].split() for step in job["steps"]
                   if step["name"].startswith("Covered tree ") and step["conclusion"] == "success"]
        if len(matches) != 1 or len(matches[0]) != 6:
            return None
        _, _, tested, checked_profile, tested_image, checked_pr = matches[0]
        if not SHA.fullmatch(tested) or (checked_profile, tested_image, checked_pr) != (selected, image, str(pr_number)):
            return None
        stamps.add(tested)
    return stamps.pop() if len(stamps) == 1 else None


def matching_run(base, head, tree, selected, image, get=api):
    """Trust GitHub job metadata, never a PR-authored artifact or output file."""
    if not re.fullmatch(r"ubuntu24-[0-9.]+", image):
        return None
    associated = get(f"commits/{head}/pulls")
    if len(associated) != 1:
        return None
    pr = get(f"pulls/{int(associated[0]['number'])}")
    if (not pr["merged"] or pr["merge_commit_sha"] != head or pr["base"]["ref"] != "main"
            or pr["base"]["repo"]["full_name"] != REPO or (pr["head"]["repo"] or {}).get("full_name") != REPO):
        return None
    tip = pr["head"]["sha"]
    if not SHA.fullmatch(tip):
        return None
    runs = get("actions/workflows/database-release.yml/runs",
               event="pull_request", head_sha=tip, per_page=10)["workflow_runs"]
    for run in runs:
        if (run["path"] != WORKFLOW or run["event"] != "pull_request" or run["status"] != "completed"
                or run["conclusion"] != "success" or run["head_sha"] != tip or run["run_attempt"] != 1
                or run["repository"]["full_name"] != REPO or run["head_repository"]["full_name"] != REPO
                or run["updated_at"] > pr["merged_at"]):
            return None
        run_id = int(run["id"])
        tested = successful_stamp(get(f"actions/runs/{run_id}/attempts/1/jobs", per_page=50)["jobs"],
                                  selected, image, pr["number"])
        if not tested:
            return None
        commit = get(f"git/commits/{tested}")
        if (commit["tree"]["sha"] == tree and [item["sha"] for item in commit["parents"]] == [base, tip]):
            return run_id
        return None
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("event", choices=("pull_request", "push"))
    args = parser.parse_args()
    selected, suites, reuse = "full", (), None
    try:
        if not SHA.fullmatch(args.base) or not SHA.fullmatch(args.head):
            raise ValueError("Invalid commit identity")
        if git("rev-parse", f"{args.head}^1") != args.base:
            raise ValueError("Candidate does not directly follow the expected base")
        controls_match = not git("diff", "--name-only", args.base, args.head, "--", *CONTROL_FILES)
        if controls_match:
            selected, suites = profile(args.base, args.head)
            if args.event == "push":
                reuse = matching_run(args.base, args.head, git("rev-parse", f"{args.head}^{{tree}}"),
                                     selected, os.environ.get("CI_IMAGE", ""))
    except (OSError, ValueError, KeyError, TypeError, SyntaxError, subprocess.SubprocessError):
        # Connectivity, malformed metadata and ambiguous repository state
        # never grant a fast path or imply successful verification.
        selected, suites, reuse = "full", (), None
        print("Release evidence unavailable. Running full verification.")
    print(f"Release coverage: {selected}; reused PR run: {reuse or 'none'}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"profile={selected}\ntests={' '.join(suites)}\nreuse={reuse or ''}", file=output)


if __name__ == "__main__":
    main()
