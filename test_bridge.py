"""Offline integration suite. Run as a separate Python process from this directory."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

if __name__ != "__main__":
    raise unittest.SkipTest(
        "Run ./run test in its own process to isolate the Hermes home"
    )
tmp = tempfile.TemporaryDirectory()
root = Path(tmp.name).resolve()
for key in list(os.environ):
    if key.startswith("HERMES_"):
        del os.environ[key]
os.environ.update(HOME=str(root), HERMES_HOME=str(root / "home"))
from hermes_cli import kanban_db_dispatch as dispatcher

from bridge import Bridge, Handler, Refused, Server, db, kb
from worker import Worker, handle


def token(name):
    p = root / name
    p.write_text(os.urandom(32).hex())
    p.chmod(0o600)
    return str(p)


def write_config(board, agents):
    p = root / (board + ".json")
    p.write_text(json.dumps({"board": board, "agents": agents, "director": "default"}))
    return p


class Tests(unittest.TestCase):
    def setUp(self):
        board = self._testMethodName.replace("_", "-")
        self.board = board
        self.assertTrue(kb.kanban_db_path(board=board).resolve().is_relative_to(root))
        kb.create_board(board)
        self.c = db.connect(board=board)
        self.addCleanup(self.c.close)
        self.agents = {
            name: {
                "type": "pull",
                "token_file": token(name),
                "capabilities": name,
                "reviewer": "default",
            }
            for name in ("ext-one", "ext-two")
        }
        self.agents["ext-two"].pop("reviewer")
        self.agents["ext-two"]["allow_complete"] = True
        self.cfg = write_config(board, self.agents)
        self.b = Bridge(self.cfg)
        self.assertTrue(self.b.path.is_relative_to(root))

    def create(self, name="ext-one", **kwargs):
        return kb.create_task(
            self.c,
            title="Test task",
            body="Deliver results",
            assignee=name,
            board=self.board,
            **kwargs,
        )

    def tick(self):
        spawned = []
        with kb.scoped_current_board(self.board):
            result = dispatcher.dispatch_once(
                self.c,
                board=self.board,
                spawn_fn=lambda t, path, board: spawned.append(t),
            )
        return spawned, result

    def start(self, handler=Handler):
        s = Server(("127.0.0.1", 0), handler)
        s.bridge = self.b
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return s.server_port

    def test_chain(self):
        tid = self.create()
        child = self.create("ext-two", parents=[tid])
        self.assertIn(tid, self.tick()[1].skipped_nonspawnable)
        self.assertIsNone(self.b.claim("ext-two"))
        job = self.b.claim("ext-one")
        lease = job["lease"]
        self.assertIsNone(self.b.claim("ext-one"))
        self.b.update("ext-one", lease, "progress", "running")
        self.assertEqual(kb.list_comments(self.c, tid)[-1].body, "running")
        self.assertEqual(
            self.b.update("ext-one", lease, "submit", "v1", "ref-1")["status"], "review"
        )
        (reviewer,) = self.tick()[0]
        self.assertTrue(
            kb.request_changes(
                self.c, tid, reason="Fix typo", expected_run_id=reviewer.current_run_id
            )[0]
        )
        job = self.b.claim("ext-one")
        self.assertIn("Fix typo", json.dumps(job))
        self.assertRaises(Refused, self.b.update, "ext-one", lease, "submit", "stale")
        self.b.update("ext-one", job["lease"], "submit", "v2")
        (reviewer,) = self.tick()[0]
        self.assertTrue(
            kb.complete_task(
                self.c,
                tid,
                summary="Approved v2",
                expected_run_id=reviewer.current_run_id,
            )
        )
        self.tick()
        nextjob = self.b.claim("ext-two")
        self.assertEqual(nextjob["task"]["parents"][0]["summary"], "Approved v2")
        self.assertEqual(nextjob["task"]["id"], child)
        self.assertEqual(
            self.b.update("ext-two", nextjob["lease"], "submit", "Done")["status"],
            "done",
        )

    def test_dispatch_permissions(self):
        self.b.check_dispatch()
        with patch.object(dispatcher, "review_dispatch_enabled", return_value=False):
            self.assertRaises(Refused, self.b.check_dispatch)
        with patch.object(dispatcher, "_profile_exists_fn", return_value=lambda _: False):
            self.assertRaises(Refused, self.b.check_dispatch)

    def test_claude_probe(self):
        import manage

        def answer(entry, job, heartbeat, stop):
            self.assertTrue(Path(job["cwd"]).is_dir())
            self.assertNotIn("lease", job)
            self.assertNotIn("HERMES_HOME", entry.get("env", []))
            return {"action": "submit", "text": job["task"]["body"].split()[-1]}

        with patch.object(manage.runners, "run_cli", side_effect=answer):
            entry = manage.probe("claude", "default")["ext-claude"]
        self.assertEqual(entry, manage.cli_entry("claude", "default"))
        self.assertEqual(entry["reviewer"], "default")
        cmd = entry["command"]
        for flag in ("--restricted", "--strict-mcp-config", "--no-session-persistence"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Grep,Glob")
        self.assertEqual(kb.list_tasks(self.c), [])

    def test_probe_refuses_unverified_provider(self):
        import manage

        failure = {"action": "submit", "text": "Login required"}
        with patch.object(manage.runners, "run_cli", return_value=failure):
            self.assertRaises(Refused, manage.probe, "claude", "default")
        with patch.object(manage.runners, "run_cli", side_effect=ChildProcessError(1)):
            self.assertRaises(Refused, manage.probe, "claude", "default")

    def test_local_service_without_listener(self):
        import signal
        import bridge

        self.agents = {"ext-local": {
            "type": "cli", "command": ["/bin/echo"], "capabilities": "test",
            "reviewer": "default",
        }}
        b = Bridge(write_config(self.board, self.agents))
        def stop_after_publish():
            signal.raise_signal(signal.SIGTERM)

        with (
            patch.object(bridge, "Server") as server,
            patch.object(b, "publish", side_effect=stop_after_publish),
        ):
            for sig in (signal.SIGINT, signal.SIGTERM):
                self.addCleanup(signal.signal, sig, signal.getsignal(sig))
            bridge.serve(b)
            server.assert_not_called()

    def test_http_mcp(self):
        port = self.start()
        self.create()
        w = Worker(self.agents["ext-one"]["token_file"], port)
        self.assertRaises(RuntimeError, Worker(token("bad"), port).claim)

        def call(name, **args):
            return handle(
                w,
                {
                    "method": "tools/call",
                    "params": {"name": "kanban_" + name, "arguments": args},
                },
            )

        result = call("claim")
        self.assertNotIn("lease", str(result))
        self.assertIn("Deliver results", str(result))
        self.assertRaises(
            RuntimeError,
            Worker(self.agents["ext-two"]["token_file"], port).post,
            "update",
            lease=w.job["lease"],
            action="submit",
            text="stolen",
        )
        self.assertIn("running", str(call("heartbeat")))
        self.assertIn("review", str(call("help", text="Need research")))
        self.assertIsNone(w.job)

    def test_expiry(self):
        tid = self.create()
        lease = self.b.claim("ext-one")["lease"]
        with kb.write_txn(self.c):
            self.c.execute("UPDATE tasks SET claim_expires=1 WHERE id=?", (tid,))
        self.assertRaises(Refused, self.b.update, "ext-one", lease, "heartbeat")
        self.assertEqual(kb.release_stale_claims(self.c), 1)
        job = self.b.claim("ext-one")
        self.assertRaises(Refused, self.b.update, "ext-one", lease, "block", "late")
        self.assertEqual(
            self.b.update("ext-one", job["lease"], "block", "Need access")["status"],
            "blocked",
        )

    def test_isolation(self):
        self.create(tenant="other")
        self.create("default")
        self.assertIsNone(self.b.claim("ext-one"))
        self.create(priority=1)
        top = self.create(priority=3)
        with ThreadPoolExecutor(4) as ex:
            jobs = [j for j in ex.map(self.b.claim, ["ext-one"] * 4) if j]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["task"]["id"], top)
        self.assertRaises(
            Refused,
            self.b.update,
            "ext-one",
            dict(jobs[0]["lease"], key="wrong"),
            "heartbeat",
        )
        self.assertRaises(
            Refused, self.b.update, "ext-two", jobs[0]["lease"], "submit", "fake"
        )
        self.assertRaises(Refused, self.b.claim, "default")

    def test_cli(self):
        for typ, command, status in [
            (
                "json",
                'import json,sys,os; x=json.load(sys.stdin); assert "lease" not in x and not os.getenv("HERMES_HOME"); print(json.dumps(dict(action="submit",text=x["title"],evidence="test")))',
                "review",
            ),
            ("cli", 'print("BLOCK: need access")', "blocked"),
            ("cli", 'print("HELP: ask Director")', "review"),
            ("json", 'print("not JSON")', "blocked"),
            ("cli", "raise SystemExit(1)", "blocked"),
        ]:
            self.agents["ext-one"] = {
                "type": typ,
                "capabilities": "text",
                "command": [sys.executable, "-c", command],
                "reviewer": "default",
            }
            b = Bridge(write_config(self.board, self.agents))
            self.create()
            job = b.claim("ext-one")
            self.assertTrue(Path(job["cwd"]).is_relative_to(root))
            self.assertEqual(
                b.execute("ext-one", job, threading.Event())["status"], status
            )

    def test_unapproved_directory(self):
        self.agents["ext-one"] = {
            "type": "cli",
            "capabilities": "text",
            "command": ["/bin/echo"],
            "reviewer": "default",
        }
        b = Bridge(write_config(self.board, self.agents))
        tid = self.create(workspace_kind="dir", workspace_path=str(root))
        self.assertIsNone(b.claim("ext-one"))
        self.assertEqual(kb.get_task(self.c, tid).status, "blocked")

    def test_a2a(self):
        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert "lease" not in str(body)
                if body["method"] == "message/send":
                    result = {
                        "kind": "task",
                        "id": "mock",
                        "status": {"state": "working"},
                    }
                else:
                    assert body["method"] == "tasks/get"
                    result = {
                        "kind": "task",
                        "id": "mock",
                        "status": {"state": "completed"},
                        "artifacts": [
                            {"parts": [{"kind": "text", "text": "finished"}]}
                        ],
                    }
                self.send_response(200)
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {"id": body["id"], "jsonrpc": "2.0", "result": result}
                    ).encode()
                )

        self.agents["ext-one"] = {
            "type": "a2a",
            "capabilities": "text",
            "url": f"http://127.0.0.1:{self.start(Endpoint)}/",
            "reviewer": "default",
        }
        b = Bridge(write_config(self.board, self.agents))
        self.create()
        self.assertEqual(
            b.execute("ext-one", b.claim("ext-one"), threading.Event())["status"],
            "review",
        )

    def test_autonomous_pull(self):
        port = self.start()
        tid = self.create("ext-two")
        cmd = [
            sys.executable,
            "poll.py",
            "--once",
            "--token-file",
            self.agents["ext-two"]["token_file"],
            "--port",
            str(port),
            "--",
            sys.executable,
            "-c",
            'import sys; assert "Deliver results" in sys.stdin.read();print("sample result")',
        ]
        out = subprocess.check_output(cmd, text=True, timeout=20)
        self.assertIn("done", out)
        self.assertEqual(kb.get_task(self.c, tid).result, "sample result")

    def test_stdio_service(self):
        import socket

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cfg = json.loads(self.cfg.read_text())
        cfg["port"] = port
        self.cfg.write_text(json.dumps(cfg))
        tid = self.create()
        proc = subprocess.Popen(
            [sys.executable, "bridge.py", "serve", "--config", str(self.cfg)]
        )
        try:
            for _ in range(200):
                if self.b.status_path.exists() or proc.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertIsNone(proc.poll())
            self.assertTrue(self.b.status_path.exists())
            cmd = [
                sys.executable,
                "worker.py",
                "--token-file",
                self.agents["ext-one"]["token_file"],
                "--port",
                str(port),
            ]
            calls = [
                ("initialize", {}),
                ("tools/list", {}),
                ("tools/call", {"name": "kanban_claim"}),
                (
                    "tools/call",
                    {"name": "kanban_progress", "arguments": {"text": "working"}},
                ),
                (
                    "tools/call",
                    {
                        "name": "kanban_submit",
                        "arguments": {"text": "done", "evidence": "report"},
                    },
                ),
            ]
            data = "".join(
                json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}) + "\n"
                for i, (m, p) in enumerate(calls)
            )
            out = subprocess.check_output(cmd, input=data, text=True, timeout=30)
            self.assertEqual(len(out.splitlines()), 5)
            self.assertNotIn('lease":', out)
            self.assertIn("review", out.splitlines()[-1])
            self.assertEqual(kb.get_task(self.c, tid).status, "review")
            self.assertIsNotNone(kb.latest_run(self.c, tid).last_heartbeat_at)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        self.assertFalse(self.b.status_path.exists())

    def test_setup(self):
        import plistlib
        import shutil

        directory = root / "pkg"
        directory.mkdir()
        for name in ("run", "bridge.py", "runners.py", "manage.py", "director.md"):
            shutil.copy(name, directory)
        env = dict(
            os.environ,
            BRIDGE_PYTHON=sys.executable,
            PYTHONPATH=os.pathsep.join(str(Path(p).resolve()) for p in sys.path if p),
        )

        def run(*args):
            return subprocess.check_output(["./run", *args], cwd=directory, env=env)

        run(
            "init",
            "--board",
            self.board,
            "--director",
            "default",
            "--pull",
            "ext-remote",
        )
        self.assertIn("ext-remote", json.loads(run("doctor"))["agents"])
        run("sync")
        self.assertIn(
            "ext-remote",
            (root / "home/skills/external-kanban-workers/SKILL.md").read_text(),
        )
        import pwd

        plist = plistlib.loads(run("plist"))
        self.assertEqual(plist["ProgramArguments"][-1], "serve")
        self.assertEqual(
            plist["EnvironmentVariables"]["USER"], pwd.getpwuid(os.getuid()).pw_name
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
