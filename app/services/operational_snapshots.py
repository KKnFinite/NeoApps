"""Private, bounded publication on one host. A snapshot is never an access grant."""

from collections import OrderedDict
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from sys import getsizeof
import tempfile
from threading import Lock
import time


class SnapshotUnavailable(RuntimeError):
    pass


class SnapshotPending(RuntimeError):
    """Publication raced with a lifecycle update or an active publisher."""


class FileSnapshotStore:
    def __init__(self, directory, *, max_bytes=16 * 1024 * 1024, max_entry=512 * 1024,
                 memo_bytes=4 * 1024 * 1024):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.max_bytes = max_bytes
        self.max_entry = max_entry
        self.lock_path = self.directory / ".publisher-lock"
        self.hint_path = self.directory / ".commit-hint"
        self._memo_limit = memo_bytes
        self._memo_weight = 0
        self._memo = OrderedDict()
        self._memo_lock = Lock()

    def _atomic(self, path, data):
        with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".pending-", delete=False) as handle:
            staging = Path(handle.name)
            try:
                handle.write(data)
                handle.close()
                os.replace(staging, path)
            finally:
                staging.unlink(missing_ok=True)

    def _scope_hint(self, family, kind):
        key = hashlib.sha256(json.dumps(family, separators=(",", ":")).encode()).hexdigest()
        return self.directory / f".{kind}-{key}"

    def invalidate(self, family=None, *, urgent=False):
        target = self.hint_path if family is None else self._scope_hint(family, "dirty")
        if family is not None and urgent:
            target = self._scope_hint(family, "transition")
        self._atomic(target, os.urandom(16))

    def schedule_revision(self, family):
        return self._hint(self._scope_hint(family, "schedule"))

    def invalidate_schedule(self, family):
        self._atomic(self._scope_hint(family, "schedule"), os.urandom(16))

    @staticmethod
    def _identity(stat):
        return [stat.st_ino, stat.st_mtime_ns, stat.st_size]

    def _hint(self, path):
        try:
            return self._identity(path.stat())
        except FileNotFoundError:
            return None

    def _hints(self, family):
        files = [self.hint_path]
        if family is not None:
            files.extend(self._scope_hint(family, kind) for kind in ("transition", "dirty"))
        return [self._hint(path) for path in files]

    @contextmanager
    def _publication_lock(self):
        with self.lock_path.open("a+b") as file:
            if os.name == "nt":
                import msvcrt

                def acquire():
                    file.seek(0)
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)

                def release():
                    file.seek(0)
                    msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                def acquire():
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)

                def release():
                    fcntl.flock(file, fcntl.LOCK_UN)
            deadline = time.monotonic() + 3
            while True:
                try:
                    acquire()
                    break
                except BlockingIOError:
                    pass
                except OSError:
                    if os.name != "nt":
                        raise
                if time.monotonic() >= deadline:
                    raise SnapshotPending("Snapshot publisher busy.")
                time.sleep(0.015)
            try:
                yield
            finally:
                release()

    def _discard(self, path):
        previous = self._memo.pop(path, None)
        if previous:
            self._memo_weight -= previous[2]

    def _read(self, path):
        # Atomic file identity is checked on every request. The local memo never
        # outlives eviction/replacement by another Gunicorn worker.
        with self._memo_lock:
            try:
                identity = self._identity(path.stat())
                cached = self._memo.get(path)
                if cached and cached[0] == identity:
                    self._memo.move_to_end(path)
                    return cached[1]
                self._discard(path)
                with path.open("rb") as file:
                    identity = self._identity(os.fstat(file.fileno()))
                    data = file.read(self.max_entry + 1)
                if len(data) > self.max_entry:
                    return None
                entry = json.loads(data)
            except (FileNotFoundError, ValueError):
                self._discard(path)
                return None
            weight = _json_memory(entry) + 1024
            if weight <= self._memo_limit:
                while self._memo_weight + weight > self._memo_limit:
                    self._discard(next(iter(self._memo)))
                self._memo[path] = (identity, entry, weight)
                self._memo_weight += weight
            return entry

    def _prune(self, reserved_size, target):
        for staging in self.directory.glob(".pending-*"):
            try:
                if time.time() - staging.stat().st_mtime > 120:
                    staging.unlink(missing_ok=True)
            except (FileNotFoundError, PermissionError):
                continue
        paths = []
        for path in self.directory.glob("*.snapshot"):
            if path == target:
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            paths.append((stat.st_mtime, stat.st_size, path))
        size = reserved_size + sum(item[1] for item in paths)
        for _, length, path in sorted(paths):
            if size <= self.max_bytes:
                break
            path.unlink(missing_ok=True)
            size -= length

    def deliver(self, scope, produce, *, max_age, force=False, usable=None, family=None, min_interval=0,
                source_stamp=None):
        scope_digest = hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
        path = self.directory / f"{scope_digest}.snapshot"

        def fresh(entry, hints):
            if not entry or (usable is not None and not usable(entry["value"])):
                return False
            age = time.time() - entry["published"]
            previous = entry.get("hints", [])
            return (0 <= age < max_age and ((previous == hints and entry.get("source_stamp") == source_stamp) or (
                0 <= age < min_interval and previous[:2] == hints[:2]
            )))

        previous = self._read(path)
        hints = self._hints(family)
        if not force and fresh(previous, hints):
            return previous["value"]
        with self._publication_lock():
            hints = self._hints(family)
            previous = self._read(path)
            if not force and fresh(previous, hints):
                return previous["value"]
            value = produce(previous["value"] if previous else None)
            latest_hints = self._hints(family)
            if hints[:2] != latest_hints[:2]:
                # A lifecycle/global invalidation can change whether a client
                # should freeze. Leave the previous packet untouched and let
                # the existing refresh cadence observe a verified transition.
                raise SnapshotPending("Lifecycle changed during publication.")
            # An ordinary concurrent commit leaves its dirty marker outstanding.
            # This committed projection keeps the ORIGINAL hints so the next
            # eligible demand rebuilds it. It is never tagged with newer data.
            data = json.dumps({"hints": hints, "source_stamp": value["source_stamp"] if source_stamp is not None else None,
                               "published": time.time(), "value": value},
                              separators=(",", ":"), ensure_ascii=False).encode()
            if len(data) > min(self.max_entry, self.max_bytes):
                raise SnapshotUnavailable("Operational snapshot exceeds the pilot limit.")
            self._prune(len(data), path)
            self._atomic(path, data)
            if hints[:2] != self._hints(family)[:2]:
                raise SnapshotPending("Lifecycle changed during publication.")
            return value


def _json_memory(value):
    if isinstance(value, dict):
        return getsizeof(value) + sum(getsizeof(key) + _json_memory(item) for key, item in value.items())
    if isinstance(value, list):
        return getsizeof(value) + sum(_json_memory(item) for item in value)
    return getsizeof(value)
