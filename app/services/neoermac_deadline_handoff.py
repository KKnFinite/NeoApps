"""Private, single-host deadline handoff for the opt-in Linux Ermac test pilot."""

from contextlib import ExitStack, contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import struct
import tempfile
from threading import Thread
from time import monotonic

from app.services import background_deadlines


def atomic_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        staging = Path(file.name)
        try:
            json.dump(value, file, sort_keys=True, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.replace(staging, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            staging.unlink(missing_ok=True)


@contextmanager
def file_gate(path, exclusive):
    import fcntl
    with path.open("a+b") as file:
        fcntl.flock(file, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


class DeadlinePeers:
    """Journal first; accept COMMIT only after another process has armed its timer."""

    def __init__(self, app):
        if not (app.testing and app.config.get("NEOERMAC_PILOT_COORDINATED_WRITES")
                and app.config.get("NEOERMAC_PILOT_ARM_DEADLINES")
                and app.config.get("NEOERMAC_SNAPSHOT_PILOT_DIR") and hasattr(socket, "SO_PEERCRED")):
            raise RuntimeError("Requires an explicitly coordinated Linux test pilot")
        self.app = app
        self.root = Path(app.config["NEOERMAC_SNAPSHOT_PILOT_DIR"]) / "deadline-peers"
        self.root.mkdir(mode=0o700, exist_ok=True)
        directory = self.root.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
            raise PermissionError("A private, owner-only deadline directory is required")
        self.sockname = self.root / f"p-{os.getpid()}.sock"
        self.server = None
        self.thread = None

    @staticmethod
    def _digest(record):
        return hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def reserve(self, gateway, operation, row):
        record = {"gateway": gateway, "operation": operation, "generation": row["generation"],
                  "deadline": row["deadline"].isoformat(), "closes_at": row["closes_at"].isoformat()}
        key = self._digest(record)
        path = self.root / f"{key}.ticket"
        with file_gate(self.root / "journal.lock", True):
            if not path.exists():
                tickets = list(self.root.glob("*.ticket"))
                if len(tickets) >= 512:
                    now = background_deadlines.utcnow().isoformat()
                    for old in tickets:
                        if self._read(old)["closes_at"] <= now:
                            old.unlink()
                    if sum(1 for _ in self.root.glob("*.ticket")) >= 512:
                        return False
                atomic_json(path, record)
        stop = monotonic() + 2
        owners = 0
        for endpoint in self.root.glob("p-*.sock"):
            if endpoint == self.sockname:
                continue
            remaining = stop - monotonic()
            if remaining <= 0:
                break
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                    channel.settimeout(remaining)
                    channel.connect(str(endpoint))
                    if not self._distinct_peer(channel):
                        continue
                    channel.sendall(key.encode("ascii"))
                    channel.shutdown(socket.SHUT_WR)
                    remaining = stop - monotonic()
                    if remaining <= 0:
                        break
                    channel.settimeout(remaining)
                    owners += channel.recv(1) == b"1"
            except OSError:
                continue
        return owners > 0

    def _read(self, path):
        with path.open("rb") as file:
            data = file.read(513)
        if len(data) > 512:
            raise ValueError("Oversize deadline ticket")
        record = json.loads(data)
        fields = {"gateway", "operation", "generation", "deadline", "closes_at"}
        if (not isinstance(record, dict) or self._digest(record) != path.stem or set(record) != fields
                or any(type(record[k]) is not int or record[k] <= 0 for k in ("gateway", "operation", "generation"))):
            raise ValueError("Invalid deadline ticket")
        if not all(isinstance(record[k], str) for k in ("deadline", "closes_at")):
            raise ValueError("Invalid UTC deadline")
        due, close = (datetime.fromisoformat(record[k]) for k in ("deadline", "closes_at"))
        if due.tzinfo is not None or close.tzinfo is not None or due >= close:
            raise ValueError("Deadline is outside its physical window")
        return record

    def _arm(self, path):
        from app.services.neoermac_snapshot_pilot import arm_prepared_deadline
        record = self._read(path)
        with self.app.app_context():
            return arm_prepared_deadline(record["gateway"], record["operation"], {
                "generation": record["generation"], "deadline": datetime.fromisoformat(record["deadline"]),
                "closes_at": datetime.fromisoformat(record["closes_at"])})

    @staticmethod
    def _distinct_peer(channel):
        pid, uid, _ = struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                            struct.calcsize("3i")))
        return uid == os.getuid() and pid != os.getpid()

    def start(self):
        if self.server is not None:
            raise RuntimeError("Deadline peer already started")
        self.sockname.unlink(missing_ok=True)  # this process owns its PID
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(self.sockname))
            server.listen(8)
            # Bind first. Requests arriving during recovery sit in the kernel queue.
            for path in self.root.glob("*.ticket"):
                try:
                    self._arm(path)
                except (FileNotFoundError, ValueError) as error:
                    self.app.logger.warning("Invalid Ermac deadline ticket skipped: %s", type(error).__name__)
            self.server = server
            self.thread = Thread(target=self._serve, args=(server,), name="ermac-deadline-peer", daemon=True)
            self.thread.start()
        except BaseException:
            self.server = None
            server.close()
            self.sockname.unlink(missing_ok=True)
            raise

    def _serve(self, server):
        while self.server is server:
            try:
                channel, _ = server.accept()
            except OSError:
                return
            with channel:
                try:
                    channel.settimeout(1)
                    if not self._distinct_peer(channel):
                        continue
                    raw = bytearray()
                    end = monotonic() + 1
                    while len(raw) < 65:
                        remaining = end - monotonic()
                        if remaining <= 0:
                            break
                        channel.settimeout(remaining)
                        part = channel.recv(65 - len(raw))
                        if not part:
                            break
                        raw.extend(part)
                    key = raw.decode("ascii")
                    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
                        continue
                    armed = self._arm(self.root / f"{key}.ticket")
                    channel.sendall(b"1" if armed else b"0")
                except (OSError, ValueError, TypeError, RuntimeError) as error:
                    self.app.logger.warning("Prepared Ermac deadline declined: %s", type(error).__name__)

    def close(self):
        if self.server is not None:
            server, self.server = self.server, None
            try:
                server.shutdown(socket.SHUT_RDWR)
            finally:
                server.close()
                self.sockname.unlink(missing_ok=True)
                self.thread.join(3)

    def _window_path(self, gateway, operation):
        if any(type(value) is not int or value <= 0 for value in (gateway, operation)):
            raise ValueError("Invalid physical window scope")
        return self.root / f"window-{gateway}-{operation}.json"

    @staticmethod
    def _window(path):
        with path.open("rb") as file:
            raw = file.read(257)
        if len(raw) > 256:
            raise ValueError("Oversize physical window")
        values = json.loads(raw)
        if values is None:
            return None
        if not isinstance(values, list) or len(values) != 2:
            raise ValueError("Invalid physical window")
        start, end = map(datetime.fromisoformat, values)
        if start.tzinfo is not None or end.tzinfo is not None or start >= end:
            raise ValueError("Invalid UTC physical window")
        return start, end

    @contextmanager
    def change_windows(self, changes):
        """Fence every old/new scope of a schedule transaction before database access.

        Each scope maps to (original, proposed) UTC intervals. The caller
        revalidates canonical versions and seals only a known database outcome.
        A lost commit reply leaves the intersections in place.
        """
        changes = dict(changes)
        if not changes:
            raise ValueError("At least one physical window scope is required")
        paths = {scope: self._window_path(*scope) for scope in changes}
        for original, proposed in changes.values():
            for window in (original, proposed):
                if window is not None and (len(window) != 2 or any(t.tzinfo is not None for t in window)
                                           or window[0] >= window[1]):
                    raise ValueError("Invalid UTC physical window")

        def store(scope, interval):
            atomic_json(paths[scope], [t.isoformat() for t in interval] if interval else None)

        with ExitStack() as locks:
            for gateway in sorted({gateway for gateway, _ in changes}):
                locks.enter_context(file_gate(self.root / f"gateway-{gateway}.lock", True))
            for scope, (original, _) in changes.items():
                if self._window(paths[scope]) != original:
                    raise RuntimeError("Canonical verification of the physical permit is required")
            for scope, (original, proposed) in changes.items():
                intersection = None
                if original and proposed:
                    start, end = max(original[0], proposed[0]), min(original[1], proposed[1])
                    if start < end:
                        intersection = start, end
                store(scope, intersection)
            sealed = False

            def seal(*, committed):
                nonlocal sealed
                if sealed or type(committed) is not bool:
                    raise ValueError("A single confirmed transaction outcome is required")
                sealed = True
                for scope, (original, proposed) in changes.items():
                    store(scope, proposed if committed else original)

            try:
                yield seal
            finally:
                sealed = True

    @contextmanager
    def admission(self, gateway, operation):
        path = self._window_path(gateway, operation)
        with file_gate(self.root / f"gateway-{gateway}.lock", False):
            try:
                window = self._window(path)
                allowed = bool(window and window[0] <= background_deadlines.utcnow() < window[1])
            except (OSError, ValueError, TypeError):
                allowed = False
            yield allowed


def start_for_archive_worker(app):
    if not (app.testing and app.config.get("NEOERMAC_PILOT_COORDINATED_WRITES")
            and app.config.get("NEOERMAC_PILOT_ARM_DEADLINES") and app.config.get("NEOERMAC_SNAPSHOT_PILOT_DIR")):
        return
    if "ermac_deadline_peer" in app.extensions:
        return
    peer = DeadlinePeers(app)
    app.extensions["ermac_physical_admission"] = peer.admission
    try:
        peer.start()
    except BaseException:
        app.extensions.pop("ermac_physical_admission", None)
        raise
    app.extensions["ermac_deadline_peer"] = peer
    app.extensions["ermac_reserve_deadline"] = peer.reserve
