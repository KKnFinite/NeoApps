"""Read-only commissioning check from the already authorized Linux service shell."""

import argparse
import fcntl
import os
from pathlib import Path
import socket
import stat
import struct


def worker_pids(master):
    path = Path(f"/proc/{master}/task/{master}/children")
    workers = sorted(int(pid) for pid in path.read_text().split())
    if len(workers) != 2:
        raise ValueError("Expected exactly two workers under the Gunicorn master")
    return workers


def same_private_directory(path, workers):
    entry = path.lstat()
    if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != os.getuid() or entry.st_mode & 0o077:
        raise ValueError("The shared directory must belong to the service account and allow only its access")
    mount_keys = {
        Path(f"/proc/{pid}/ns/mnt").stat().st_ino for pid in workers
    }
    identities = {
        (worker_path.stat().st_dev, worker_path.stat().st_ino)
        for pid in workers
        for worker_path in [Path(f"/proc/{pid}/root") / path.relative_to("/")]
    }
    if len(mount_keys) != 1 or identities != {(entry.st_dev, entry.st_ino)}:
        raise ValueError("Workers do not share the same private directory")


def verify(master, pilot, background):
    workers = worker_pids(master)
    same_private_directory(pilot, workers)
    same_private_directory(background, workers)
    for pid in workers:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(2)
            peer.connect(str(pilot / "deadline-peers" / f"p-{pid}.sock"))
            actual_pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if actual_pid != pid or uid != os.getuid():
                raise ValueError("An Ermac deadline socket belongs to an unexpected process")
            # An empty message checks availability without arming a deadline or calling PostgreSQL.
            peer.shutdown(socket.SHUT_WR)
    with (background / "leader.lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise ValueError("No scheduler owns the shared leadership lock")
    if not (background / "wake.sock").is_socket():
        raise ValueError("The scheduler wake socket is unavailable")
    if worker_pids(master) != workers:
        raise ValueError("The workers changed during verification. Retry while the service is stable.")
    return len(workers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--master", type=int, required=True)
    parser.add_argument("--pilot-root", type=Path, required=True)
    parser.add_argument("--background-root", type=Path, required=True)
    args = parser.parse_args()
    if not args.pilot_root.is_absolute() or not args.background_root.is_absolute():
        parser.error("Specify the service's exact absolute paths")
    print(f"Verified {verify(args.master, args.pilot_root, args.background_root)} same-host peers and one held scheduler lock.")


if __name__ == "__main__":
    main()
