"""Autonomous remote CLI worker. Only needs worker.py, runners.py and Python."""

import argparse
import os
import signal
import sys
import tempfile
import threading
from pathlib import Path

import runners
from worker import Worker


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("--token-file", required=True)
    p.add_argument("--port", type=int, default=18763)
    p.add_argument("--once", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--env", action="append", default=[])
    p.add_argument("command", nargs=argparse.REMAINDER)
    args = p.parse_args()
    cmd = args.command
    if cmd[:1] == ["--"]:
        cmd = cmd[1:]
    if not cmd:
        p.error("Pass -- followed by a trusted command")
    a = {"type": "json" if args.json else "cli", "command": cmd, "env": args.env}
    worker = Worker(args.token_file, args.port)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.is_set():
        try:
            job = worker.claim()
            if job:
                print("Claimed", job["task"]["id"], flush=True)
                try:
                    with tempfile.TemporaryDirectory() as cwd:
                        job["cwd"] = str(Path(cwd))
                        result = runners.run(
                            a, job, lambda: worker.update("heartbeat"), stop
                        )
                except Exception as e:  # noqa: BLE001 - isolate failures across worker boundaries
                    result = {
                        "action": "block",
                        "text": f"Remote worker interrupted ({type(e).__name__}). Verify before retry.",
                    }
                print(worker.update(**result), flush=True)
        except Exception as e:  # noqa: BLE001 - isolate failures across worker boundaries
            # Never run a cached assignment twice after a lost response.
            sys.exit(
                f"Worker stopped ({type(e).__name__}). Check Kanban before restarting."
            )
        if args.once:
            break
        stop.wait(5)


if __name__ == "__main__":
    main()
