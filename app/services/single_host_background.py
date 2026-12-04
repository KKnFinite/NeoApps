"""One scheduler per service host; standby workers wait without database activity."""

import os
from pathlib import Path
import socket
import stat
from threading import Thread


def private_directory(path, static_folder):
    path = Path(path)
    if not path.is_absolute() or path.resolve().is_relative_to(Path(static_folder).resolve()):
        raise ValueError("Background coordination requires a private absolute directory")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    entry = path.lstat()
    if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != os.getuid() or entry.st_mode & 0o077:
        raise PermissionError("Background coordination requires service-owned private storage")
    return path


def start(app, initialize):
    """Acquire leadership after fork. The OS promotes a standby when the leader exits."""
    import fcntl

    from app.services.background_deadlines import EXTENSION, install_commit_signals

    root = private_directory(app.config.get("NEOAPPS_BACKGROUND_DIR")
                             or Path(app.instance_path) / "background-worker", app.static_folder)
    endpoint = root / "wake.sock"
    # Never remove or replace the lock inode while any participating worker runs.
    descriptor = os.open(root / "leader.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    install_commit_signals()

    def send(kind):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK) as signal:
                signal.sendto(kind, str(endpoint))
        except OSError:
            # A restart immediately rediscovers durable work. A saturated inbox
            # already contains wake hints; existing safety deadlines still apply.
            pass

    app.extensions["background_peer_wakeup"] = send

    def lead():
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            takeover = endpoint.is_socket()
            endpoint.unlink(missing_ok=True)
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
                receiver.bind(str(endpoint))
                initialize(0 if takeover else 10)
                app.logger.info("Single-host archive and recovery leader initialized pid=%s", os.getpid())
                while True:
                    kind = receiver.recv(8)
                    if kind == b"archive" and (archive := app.extensions.get(EXTENSION)):
                        archive.notify()
                    elif kind == b"recovery" and (recovery := app.extensions.get("employee_recovery_worker")):
                        recovery.set()
        except Exception as error:
            # Losing this lock while our timers still run would permit duplicate
            # discovery. Restart the worker and release it through process exit.
            app.logger.error("Background leadership failed; restarting worker: %s", type(error).__name__)
            os._exit(1)

    Thread(target=lead, daemon=True, name="background-leader").start()
