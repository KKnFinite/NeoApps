"""Run the reviewed PostgreSQL workload list. Every failure, skip or ACL denial fails the gate."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("tests", nargs="*")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--results", type=Path)
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--shards", type=int, default=1)
    parser.add_argument("--release-schema", action="store_true")
    args = parser.parse_args()
    inventory = 'release_workloads.txt' if args.release_schema else 'workloads.txt'
    names = args.tests or Path(__file__).with_name(inventory).read_text().splitlines()
    names = list(dict.fromkeys(n.strip() for n in names if n.strip() and not n.startswith('#')))
    if not 0 <= args.shard < args.shards:
        parser.error("Invalid workload shard")
    names = names[args.shard::args.shards]
    if not names or not 1 <= args.jobs <= 8:
        parser.error("Expected at least one test and 1–8 processes")
    def run(name):
        command = [sys.executable, "-m", "tests.permission_gate.compare", name]
        if args.release_schema:
            command.append("--release-schema")
        proc = subprocess.run(command,
                              cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            result = json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            result = {"test": name, "fixture_error": proc.stdout[-2300:]}
        return result, proc.returncode
    failed = 0
    with ThreadPoolExecutor(args.jobs) as pool:
        for result, code in pool.map(run, names):
            failed += int(code != 0)
            print(("FAIL " if code else "PASS ") + result["test"], flush=True)
            if args.results:
                with args.results.open("a", encoding="utf-8") as out:
                    print(json.dumps(result), file=out)
            if code:
                for label in ('owner', 'writer'):
                    item = result.get(label, {})
                    if item.get('error') or item.get('denials'):
                        print(label, item.get('error', ''), item.get('denials', []), flush=True)
                if result.get('fixture_error'):
                    print(result['fixture_error'], flush=True)
    print(f"{len(names)-failed} passed, {failed} failed", flush=True)
    return bool(failed)

if __name__ == "__main__":
    sys.exit(main())
