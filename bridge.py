"""Single-board adapter for the native Hermes Kanban lifecycle."""

import argparse
import contextlib
import fcntl
import hmac
import inspect
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as db
from hermes_cli import kanban_db_dispatch as dispatch
from hermes_cli import kanban_db_workspace as workspaces
from hermes_cli.profiles import normalize_profile_name, profile_exists

import runners

LOG = logging.getLogger("bridge")


class Refused(Exception):
    pass


def require(ok, why):
    if not ok:
        raise Refused(why)


def private_file(path):
    p = Path(path).expanduser().resolve()
    require(
        p.is_file() and p.stat().st_uid == os.getuid() and not p.stat().st_mode & 0o077,
        f"Expected private file owned by you (chmod 600): {p}",
    )
    value = p.read_text().strip()
    require(
        len(value) >= 32 and value.isascii() and not any(c.isspace() for c in value),
        f"Invalid token file: {p}",
    )
    return value


def native_check():
    for fn, args in [
        (kb.claim_task, ["expect_assignee", "claimer", "ttl_seconds"]),
        (dispatch.heartbeat_worker, ["expected_run_id"]),
        (kb.heartbeat_claim, ["claimer"]),
        (kb.complete_task, ["expected_run_id"]),
        (kb.block_task, ["expected_run_id"]),
        (kb.request_review, ["reviewer", "expected_run_id"]),
        (kb.list_tasks, ["order_by"]),
        (db.connect_closing, ["board"]),
        (kb.write_txn, ["allow_nested"]),
        (workspaces.resolve_workspace, ["board"]),
    ]:
        require(
            set(args) <= inspect.signature(fn).parameters.keys(),
            f"Incompatible Hermes {fn.__name__}",
        )
    for name in ("review_dispatch_enabled", "_profile_exists_fn"):
        require(callable(getattr(dispatch, name, None)), f"Incompatible Hermes {name}")


class Bridge:
    def __init__(self, path):
        native_check()
        config = json.loads(Path(path).read_text())
        require(
            not set(config)
            - {"board", "agents", "port", "ttl", "timeout", "tenant", "director"},
            "Unknown config key",
        )
        self.board = config["board"]
        require(re.fullmatch("[a-z0-9][a-z0-9_-]*", self.board), "Invalid board")
        require(
            not any(
                os.getenv(k)
                for k in (
                    "HERMES_KANBAN_TASK",
                    "HERMES_KANBAN_DB",
                    "HERMES_KANBAN_WORKSPACES_ROOT",
                    "HERMES_KANBAN_ATTACHMENTS_ROOT",
                )
            ),
            "Run outside a worker with no Kanban file overrides",
        )
        self.path = kb.kanban_db_path(board=self.board)
        require(self.path.is_file(), f"Board does not exist: {self.path}")
        self.tenant = config.get("tenant") or None
        require(not self.tenant or isinstance(self.tenant, str), "Invalid tenant")
        self.director = config.get("director", "director")
        require(
            normalize_profile_name(self.director) == self.director
            and profile_exists(self.director),
            f"Missing Director profile: {self.director}",
        )
        self.port = config.get("port", 18763)
        self.ttl = config.get("ttl", 180)
        self.timeout = config.get("timeout", 3600)
        require(
            1024 <= self.port <= 65535
            and 30 <= self.ttl <= 900
            and self.timeout >= self.ttl,
            "Invalid port or timeouts",
        )
        self.agents = config["agents"]
        require(
            isinstance(self.agents, dict) and self.agents,
            "Configure at least one worker",
        )
        self.tokens = {}
        self.last_seen = {}
        self.guard = threading.RLock()
        self.status_path = Path(path).resolve().with_suffix(".status.json")
        for name, a in self.agents.items():
            require(
                re.fullmatch("ext-[a-z0-9][a-z0-9-]*", name)
                and normalize_profile_name(name) == name,
                "Use lowercase ext- names",
            )
            require(
                not set(a)
                - {
                    "type",
                    "capabilities",
                    "reviewer",
                    "allow_complete",
                    "token_file",
                    "command",
                    "env",
                    "roots",
                    "url",
                },
                f"Unknown setting for {name}",
            )
            self.check_lane(name)
            require(
                isinstance(a["capabilities"], str) and a["capabilities"].strip(),
                "Missing capabilities",
            )
            require(
                a.get("reviewer") or a.get("allow_complete") is True,
                "Set reviewer or explicit allow_complete",
            )
            require(
                not (a.get("reviewer") and a.get("allow_complete")),
                "Choose exactly one completion policy",
            )
            require(a["type"] in ("pull", "cli", "json", "a2a"), "Unknown worker type")
            if a["type"] == "pull":
                key = private_file(a["token_file"])
                require(
                    key not in self.tokens.values(), "Each worker needs its own token"
                )
                self.tokens[name] = key
            elif a["type"] == "a2a":
                runners.validate_url(a["url"])
                if a.get("token_file"):
                    a["_secret"] = private_file(a["token_file"])
            else:
                cmd = a["command"]
                require(
                    isinstance(cmd, list)
                    and cmd
                    and all(isinstance(v, str) for v in cmd),
                    "command must be an argument list",
                )
                binary = shutil.which(os.path.expanduser(cmd[0]))
                require(
                    binary and os.path.isabs(binary), f"Missing executable for {name}"
                )
                cmd[0] = binary
                for key in a.get("env", []):
                    require(
                        key in os.environ and not key.startswith(("HERMES_", "PYTHON")),
                        f"Unavailable variable {key}",
                    )
                for root in a.get("roots", []):
                    require(
                        Path(root).expanduser().is_absolute()
                        and Path(root).expanduser().is_dir(),
                        f"Missing workspace root for {name}",
                    )

    def check_lane(self, name):
        require(
            name in self.agents and not profile_exists(name),
            f"Unknown or colliding lane: {name}",
        )
        reviewer = self.agents[name].get("reviewer")
        if reviewer:
            require(profile_exists(reviewer), f"Missing reviewer: {reviewer}")

    def check_dispatch(self) -> None:
        """Check the same review gates as the installed Hermes dispatcher."""
        require(dispatch.review_dispatch_enabled(), "Native review dispatch disabled")
        permitted = dispatch._profile_exists_fn()
        require(permitted is not None, "Cannot verify native dispatch permissions")
        for profile in {self.director, *(a.get("reviewer") for a in self.agents.values())}:
            if profile:
                require(permitted(profile), f"Native dispatch unavailable for {profile}")

    def roster(self):
        return {
            name: {
                "capabilities": a["capabilities"],
                "type": a["type"],
                "reviewer": a.get("reviewer"),
                "roots": a.get("roots", []),
                "last_contact": self.last_seen.get(name),
            }
            for name, a in self.agents.items()
        }

    def publish(self):
        now = int(time.time())
        data = {"updated": now, "board": self.board, "agents": self.roster()}
        tmp = self.status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, self.status_path)

    @contextlib.contextmanager
    def connection(self):
        require(self.path.is_file(), "Board missing")
        with (
            kb.scoped_current_board(self.board),
            db.connect_closing(board=self.board) as c,
        ):
            yield c

    def context(self, c, t):
        # build_worker_context includes unrelated agent history. Export a narrower packet.
        parents = []
        for pid in kb.parent_ids(c, t.id):
            parent = kb.get_task(c, pid)
            if parent and parent.tenant == self.tenant:
                run = kb.latest_run(c, pid)
                parents.append(
                    {
                        "id": pid,
                        "title": parent.title,
                        "summary": (run.summary if run else None) or parent.result,
                        "evidence": (run.metadata or {}).get("evidence")
                        if run
                        else None,
                    }
                )
        packet = {
            "id": t.id,
            "title": t.title,
            "body": t.body,
            "assignee": t.assignee,
            "parents": parents,
            "comments": [
                {"author": m.author, "text": m.body}
                for m in kb.list_comments(c, t.id)[-20:]
            ],
            "attempts": [
                {"actor": r.profile, "outcome": r.outcome, "summary": r.summary}
                for r in kb.list_runs(c, t.id, include_active=False)[-6:]
            ],
        }
        require(
            len(json.dumps(packet)) <= 150000, "Context too large. Split this card."
        )
        return kb.redact_review_value(packet)

    def workspace(self, c, t, a):
        if a["type"] in ("pull", "a2a"):
            require(
                t.workspace_kind == "scratch"
                and (
                    not t.workspace_path
                    or Path(t.workspace_path) == kb.workspaces_root(self.board) / t.id
                ),
                "Remote workers require a scratch card",
            )
            return None
        if t.workspace_kind == "scratch":
            base = kb.workspaces_root(self.board).resolve()
            expected = base / t.id
            require(
                expected.parent == base
                and expected.resolve() == expected
                and (not t.workspace_path or Path(t.workspace_path) == expected),
                "Invalid scratch path",
            )
        else:
            require(
                t.workspace_kind == "dir"
                and t.workspace_path
                and Path(t.workspace_path).is_absolute(),
                "Use scratch or an approved dir workspace",
            )
            expected = Path(t.workspace_path).resolve(strict=True)
            require(
                expected.is_dir()
                and any(
                    expected == Path(p).expanduser().resolve()
                    for p in a.get("roots", [])
                ),
                "Directory not approved for this worker",
            )
        path = workspaces.resolve_workspace(t, board=self.board).resolve()
        require(path == expected, "Workspace mismatch")
        if not t.workspace_path:
            workspaces.set_workspace_path(c, t.id, path)
        return str(path)

    def claim(self, name):
        with self.guard, self.connection() as c:
            self.check_lane(name)
            self.last_seen[name] = int(time.time())
            a = self.agents[name]
            if any(
                t.tenant == self.tenant
                for t in kb.list_tasks(c, assignee=name, status="running")
            ):
                return None
            for candidate in kb.list_tasks(
                c, assignee=name, status="ready", order_by="priority"
            ):
                if candidate.tenant != self.tenant:
                    continue
                lock = "bridge:" + secrets.token_hex(24)
                t = kb.claim_task(
                    c,
                    candidate.id,
                    claimer=lock,
                    expect_assignee=name,
                    ttl_seconds=self.ttl,
                )
                if not t:
                    continue
                try:
                    require(
                        t.tenant == self.tenant
                        and not t.goal_mode
                        and not t.workflow_template_id
                        and t.completion_contract in (None, "local-only")
                        and not t.skills
                        and not t.model_override
                        and not t.provider_override
                        and not t.reasoning_effort,
                        "Use a standard card without Hermes-only execution settings",
                    )
                    packet = self.context(c, t)
                    cwd = self.workspace(c, t, a)
                    LOG.info("Claimed %s as %s run %s", t.id, name, t.current_run_id)
                    return {
                        "task": packet,
                        "lease": {"id": t.id, "run": t.current_run_id, "key": lock},
                        "heartbeat_seconds": self.ttl // 3,
                        "reviewer": a.get("reviewer"),
                        "cwd": cwd,
                    }
                except Exception as e:  # noqa: BLE001 - isolate failures across worker boundaries
                    LOG.debug("preparing: %s", type(e).__name__)
                    why = (
                        str(e)
                        if isinstance(e, Refused)
                        else "Workspace or context preparation failed"
                    )
                    kb.block_task(
                        c,
                        t.id,
                        reason=why,
                        kind="needs_input",
                        expected_run_id=t.current_run_id,
                    )
                    LOG.warning("Blocked %s: %s", t.id, why)
                    return None
            return None

    def owned(self, c, name, lease):
        require(
            isinstance(lease, dict) and isinstance(lease.get("id"), str),
            "Invalid lease",
        )
        t = kb.get_task(c, lease["id"])
        require(
            t
            and t.status == "running"
            and t.assignee == name
            and t.tenant == self.tenant
            and t.current_run_id == lease.get("run")
            and (t.claim_expires or 0) > time.time()
            and t.claim_lock
            and t.claim_lock.startswith("bridge:")
            and isinstance(lease.get("key"), str)
            and lease["key"].isascii()
            and hmac.compare_digest(t.claim_lock, lease["key"]),
            "Expired or superseded lease",
        )
        return t

    def update(self, name, lease, action, text="", evidence=""):
        require(
            action in ("heartbeat", "progress", "submit", "block", "help"),
            "Unknown action",
        )
        require(
            isinstance(text, str)
            and len(text) <= 24000
            and (action == "heartbeat" or text.strip()),
            "Invalid text",
        )
        require(isinstance(evidence, str) and len(evidence) <= 4000, "Invalid evidence")
        text, evidence = kb.redact_review_value([text, evidence])
        with self.guard, self.connection() as c:
            t = self.owned(c, name, lease)
            self.last_seen[name] = int(time.time())
            kwargs = {"expected_run_id": t.current_run_id}
            run = kb.get_run(c, t.current_run_id)
            budget = min(self.timeout, t.max_runtime_seconds or self.timeout)
            if time.time() >= run.started_at + budget and action != "block":
                kb.block_task(
                    c,
                    t.id,
                    reason="External worker exceeded runtime",
                    kind="needs_input",
                    **kwargs,
                )
                raise Refused("Runtime exceeded")
            if action in ("heartbeat", "progress"):
                ok = kb.heartbeat_claim(
                    c, t.id, claimer=t.claim_lock, ttl_seconds=self.ttl
                )
                if ok:
                    ok = dispatch.heartbeat_worker(c, t.id, **kwargs)
                if ok and action == "progress":
                    with kb.write_txn(c):
                        self.owned(c, name, lease)
                        kb.add_comment(c, t.id, name, text)
            elif action == "block":
                ok = kb.block_task(c, t.id, reason=text, kind="needs_input", **kwargs)
            else:
                reviewer = (
                    self.director
                    if action == "help"
                    else self.agents[name].get("reviewer")
                )
                if action == "help":
                    text = (
                        "DIRECTOR: assistance or rerouting requested. Do not approve as finished. "
                        + text
                    )
                data = dict(
                    summary=text,
                    metadata={"worker": name, "evidence": evidence, "action": action},
                    **kwargs,
                )
                if reviewer:
                    require(profile_exists(reviewer), "Configured reviewer unavailable")
                    ok = kb.request_review(c, t.id, reviewer=reviewer, **data)
                else:
                    ok = kb.complete_task(c, t.id, result=text, **data)
            require(ok, "Transition refused")
            return {"status": kb.get_task(c, t.id).status}

    def execute(self, name, job, stop):
        def heartbeat():
            require(not stop.is_set(), "Service stopping")
            self.update(name, job["lease"], "heartbeat")

        try:
            heartbeat()
            result = runners.run(self.agents[name], job, heartbeat, stop)
            return self.update(name, job["lease"], **result)
        except Exception as e:  # noqa: BLE001 - isolate failures across worker boundaries
            LOG.warning("%s %s stopped (%s)", name, job["task"]["id"], type(e).__name__)
            return self.update(
                name,
                job["lease"],
                "block",
                f"Worker interrupted or result invalid ({type(e).__name__}). Check work before retry.",
            )

    def loop(self, name, stop):
        while not stop.is_set():
            try:
                job = self.claim(name)
                if job:
                    self.execute(name, job, stop)
            except Exception as e:  # noqa: BLE001 - isolate failures across worker boundaries
                LOG.error("%s: %s", name, type(e).__name__)
            stop.wait(4)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, value):
        raw = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        b = self.server.bridge
        auth = self.headers.get("Authorization", "").encode()
        name = next(
            (
                n
                for n, key in b.tokens.items()
                if hmac.compare_digest(auth, ("Bearer " + key).encode())
            ),
            None,
        )
        if not name:
            return self.reply(401, {"error": "Unauthorized"})
        try:
            size = int(self.headers.get("Content-Length", "-1"))
            require(
                0 <= size <= 131072
                and self.headers.get_content_type() == "application/json",
                "Invalid body",
            )
            body = json.loads(self.rfile.read(size))
            require(isinstance(body, dict), "Expected object")
            if self.path == "/v1/claim":
                result = b.claim(name)
            elif self.path == "/v1/update":
                result = b.update(
                    name,
                    body.get("lease"),
                    body.get("action"),
                    body.get("text", ""),
                    body.get("evidence", ""),
                )
            else:
                return self.reply(404, {"error": "Unknown route"})
        except Refused as e:
            return self.reply(409, {"error": str(e)})
        except (ValueError, TypeError, RecursionError):
            return self.reply(400, {"error": "Invalid request"})
        except Exception as e:  # noqa: BLE001 - isolate failures across worker boundaries
            LOG.error("Request failed: %s", type(e).__name__)
            return self.reply(500, {"error": "Bridge failure"})
        self.reply(200, result)


class Server(ThreadingHTTPServer):
    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(10)
        return sock, addr


def serve(b):
    stop = threading.Event()
    with (
        open(str(b.path) + ".bridge.lock", "a") as lock,
        (Server(("127.0.0.1", b.port), Handler) if b.tokens else contextlib.nullcontext()) as server,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if server:
            server.bridge = b
            server.timeout = 0.5
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        threads = [
            threading.Thread(target=b.loop, args=(n, stop))
            for n, a in b.agents.items()
            if a["type"] != "pull"
        ]
        for t in threads:
            t.start()
        LOG.info("Serving %s (%s)", b.path, f"127.0.0.1:{b.port}" if server else "no listener")
        try:
            due = 0
            while not stop.is_set():
                if time.monotonic() >= due:
                    b.publish()
                    due = time.monotonic() + 10
                if server:
                    server.handle_request()
                else:
                    stop.wait(0.5)
        finally:
            stop.set()
            b.status_path.unlink(missing_ok=True)
            for t in threads:
                t.join()


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["doctor", "serve", "roster", "skill", "status"])
    p.add_argument("--config", default="bridge.json")
    args = p.parse_args()
    b = Bridge(args.config)
    if args.action in ("doctor", "serve"):
        b.check_dispatch()
    if args.action == "serve":
        serve(b)
    elif args.action == "status":
        require(b.status_path.is_file(), "Service offline")
        state = json.loads(b.status_path.read_text())
        require(time.time() - state["updated"] < 30, "Service status is stale")
        print(json.dumps(state, indent=2))
    elif args.action == "skill":
        print(
            (Path(__file__).parent / "director.md")
            .read_text()
            .replace("BOARD_NAME", b.board)
            .replace("STATUS_FILE", str(b.status_path))
        )
        for name, a in b.roster().items():
            print(
                f"- `{name}` — {a['capabilities'].rstrip('.')}. Reviewer {a['reviewer'] or 'none, direct completion'}. "
                f"Approved directories {a['roots'] or 'none'}."
            )
    else:
        print(
            json.dumps(
                {"board": str(b.path), "director": b.director, "agents": b.roster()},
                indent=2,
            )
        )


if __name__ == "__main__":
    try:
        main()
    except (Refused, KeyError, ValueError, OSError) as e:
        sys.exit(f"Bridge setup failed: {e}")
