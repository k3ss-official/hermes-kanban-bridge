# Hermes Kanban Bridge for the M4

Director stays in charge of routing. The Hermes gateway handles local profiles and review. This service claims ordinary ready cards assigned to exact external names like `ext-codex`. It writes through the installed Hermes Python functions. All task state stays in the existing board.

**[Connect another AI](CONNECT.md)** covers local CLIs, custom agents, remote workers, MCP, HTTP and A2A. For the existing M4 installation, read [the deployment handoff](START-HERE.md) before making changes.

## Routing a saved card

On the installed Hermes 1.0.8 build, automatic triage uses the installed profile roster. The decomposer rewrites unrecognised names to the default assignee. Leave the saved card assigned to the native Director. Ask the Director to use the `external-kanban-workers` skill and create a separate external stage with `kanban_create`. The skill is available to the profile when it runs. It does not change the auxiliary decomposer, the dashboard picker or existing assignments.

For example, save this as one routing request for the Director on the default board.

> Use external-kanban-workers to assign a read-only Codex analysis of this public question. Which word occurs twice in "red blue red"? Create a scratch card for the analysis, then a native receipt card with the analysis as its parent. Return both card IDs. The reviewer should include the verified answer in the approval summary.

Use a fresh request identifier for each job. Use stable idempotency keys on retries. Keep the external brief self-contained. Linking a parent shares that parent's summary and evidence with the external worker. Review is post-execution.

## First run on the Mac

If the service is already installed, use [the worker registration procedure](CONNECT.md#register-a-worker-on-an-existing-bridge) instead of cloning over it.

Use the macOS account that owns Hermes. Clone this private repository into a permanent location with `gh repo clone k3ss-official/-hermes-kanban-bridge ~/hermes-bridge`. Keep it outside Downloads, synced folders and agent workspaces. The example uses a signed-in Codex CLI in read-only mode, an existing `default` board and an installed `director` profile. Substitute the actual profile slug, including `default` if that is Director. Use a separate installed reviewer with `--reviewer gatekeeper` if appropriate.

```sh
cd ~/hermes-bridge
chmod 700 run
hermes profile list
./run test
./run init --director director --board default --cli codex
./run doctor
```

Check the printed board path, agent names and reviewer. Init only creates local files. The tests use disposable boards. Doctor checks the installed Python functions, board file, profiles, command paths, private token permissions, review dispatch and the dispatcher's local profile eligibility. A running gateway and provider access still need a live check. The Codex preset uses an ephemeral read-only session without loading user configuration. Check that the installed CLI supports these flags and can authenticate with its existing login.

Use `./run probe --cli codex` or `./run probe --cli claude` for a live text check before routing a card. The command uses provider quota and never writes to the board. To initialise both workers on a **new** installation with the default Director, use `./run init --director default --board default --cli codex --cli claude` in place of the single-worker init above.

If the launcher cannot find Hermes, use the exact Python environment and checkout used by your working Hermes install. The launcher checks the managed environment and common venv locations under `~/.hermes/hermes-agent`, then Python on PATH. Override either location as needed.

```sh
export BRIDGE_HERMES_SOURCE="/absolute/path/to/hermes-agent"
export BRIDGE_PYTHON="/absolute/path/to/its/bin/python"
./run test
./run doctor
```

Start once in a terminal to watch it work. **Starting the service picks up existing ready tasks for configured names and can incur model charges.** Check for existing assignments first. Keep your normal Hermes gateway running. Only configurations with pull workers open the loopback HTTP listener.

```sh
./run serve
```

In another terminal, try one harmless live card. This goes straight to the external worker to isolate the execution test.

```sh
hermes kanban --board default create "Write a three-item backup checklist. Return text only." --assignee ext-codex --workspace scratch
```

Expect ready → running → review. Approval completes the card. Requesting changes sends it back to the external agent with the reviewer's reason. A `skipped_nonspawnable` event is normal for these names. Use `hermes kanban --board default show TASK_ID` or the existing dashboard to check the run. Wait until idle, then stop the foreground process with Control-C.

### Install at login and connect Director

```sh
./run install
./run status
```

Install registers the per-user macOS LaunchAgent `local.hermes.kanban-bridge` and writes a generated skill at `skills/external-kanban-workers/SKILL.md` in Director's profile. It leaves existing prompts, routing and the gateway configuration alone. No administrator privileges needed. Allow a few seconds for status to appear. Check `bridge.log` for startup errors. The service runs during the signed-in user's session.

Start a fresh Director session. Ask it to load `external-kanban-workers`, name the available assignees and send a simple task to one. If Director's existing instructions restrict routing to installed profiles, add this line to its routing instructions.

> Before selecting an assignee, load external-kanban-workers. Include its exact external names alongside local Hermes profiles. Use the same native Kanban tools and preserve our approval rules.

The skill supplies routing guidance. It cannot override profile restrictions, force a model to choose an agent, or add an assignee to a profile-only dashboard picker. Do not create Hermes profiles with the external names. Keep the existing intake pointing to Director.

### Manage the service

- To pause without removing files, wait for active jobs to finish, then run `launchctl bootout "gui/$(id -u)/local.hermes.kanban-bridge"`. To resume in the same login session run `launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.hermes.kanban-bridge.plist"`. The saved plist also loads at the next login.
- `./run status` reads a health snapshot updated every ten seconds. Times are Unix seconds. Local contact means a poll or update. It does not prove model availability. Pull contact means a worker has connected.
- `./run roster` shows the configured workers. `./run skill` previews Director's skill. `./run sync` refreshes that skill without installing a service.
- To edit `bridge.json`, drain jobs, run `./run stop`, edit, then `./run doctor` and `./run install`. Repeat after a Hermes upgrade, including `./run test` before installation. Refresh Director's session.
- `./run remove` stops the service and removes the generated skill. It keeps the board, credentials, config and logs. Revoke remote access separately. When retiring an agent, check its outstanding cards before removing it.
- On Linux, use `./run sync` and `./run serve`. The installer itself targets macOS.

## Agent types

Init accepts multiple flags in one invocation, for example `./run init --director director --cli codex --cli claude --cli gemini --pull ext-research`. Choose installed, authenticated tools only. Edit capabilities for each remote agent before activation. To register more workers later, edit the `agents` object. Here is a sample configuration showing the supported shapes. Replace paths and URLs and remove unused entries.

```json
{
  "board": "default",
  "director": "director",
  "port": 18763,
  "ttl": 180,
  "timeout": 3600,
  "agents": {
    "ext-codex": {
      "type": "cli",
      "capabilities": "Inspect code, diagnose failures and propose changes",
      "command": ["codex", "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only", "-"],
      "roots": ["/Users/me/Projects/example"],
      "reviewer": "director"
    },
    "ext-custom": {
      "type": "json",
      "capabilities": "Custom agent SDK via local adapter",
      "command": ["/absolute/path/to/my-worker"],
      "reviewer": "director"
    },
    "ext-research": {
      "type": "pull",
      "capabilities": "Remote research with citations",
      "token_file": "/absolute/path/to/ext-research.token",
      "reviewer": "director"
    },
    "ext-a2a": {
      "type": "a2a",
      "capabilities": "Research via A2A",
      "url": "https://agent.example.org/rpc",
      "token_file": "/absolute/path/to/a2a.token",
      "reviewer": "director"
    }
  }
}
```

**Local workers** receive a task over stdin. Commands are fixed argument arrays, with no shell interpolation. `cli` receives instructions and JSON. A successful plain text response goes to review. Start the response with `BLOCK:` to request human input or `HELP:` to ask Director for assistance. A nonzero exit, oversized response, invalid structured reply or empty text blocks the card. `json` receives only a JSON task object and must emit one object like the following.

```json
{"action":"submit","text":"Verified all checks.","evidence":"commit abc123 / test report URL"}
```

Valid terminal actions are `submit`, `block` and `help`. Limit text to 24,000 characters and evidence to 4,000. Do not include secrets. Use the CLI's own login or a trusted credential wrapper. The foreground runner also supports an explicit list of environment variable names under `env`. The installer refuses that option to keep credentials out of launchd files.

**A2A** supports the v0.3 JSON-RPC text subset with a configured endpoint, optional bearer token, message/send, tasks/get and best-effort tasks/cancel. The endpoint should return promptly with a message or task ID. Streaming, file parts, discovery and interactive authentication are outside this version. Use HTTPS except for localhost tests.

**Remote workers** can run autonomously without Hermes. Transfer only `worker.py`, `poll.py`, `runners.py` and that worker's own private token securely. Init generates the token for a pull agent. For additions, create a new random token of at least 32 ASCII characters per identity, for example with `(umask 077 && openssl rand -hex 32 > ext-new.token)` using an unused filename. Token files must be owned by their account and mode 600. The listener is loopback only. Use a trusted private tunnel. For SSH use a dedicated forwarding-only account restricted to this destination, with no shell or access to the Hermes home.

```sh
ssh -N -L 127.0.0.1:18763:127.0.0.1:18763 bridge-user@your-m4
```

In another terminal on that worker host, run a signed-in CLI in a disposable directory per task.

```sh
python3 poll.py --token-file ./ext-research.token -- codex exec --ignore-user-config --ephemeral --skip-git-repo-check --sandbox read-only -
```

Add `--once` before `--` to check only once, or `--json` for the structured adapter. Poll stops on connection failure. Check the card before restarting it.

### MCP or custom HTTP client

For an MCP client that supports local stdio, configure a server using this shape. Replace both paths. A hosted chat application needs a supported connector or a separate worker. Simply opening a chat does not start a polling agent.

```json
{"mcpServers":{"kanban-worker":{"command":"python3","args":["/path/worker.py","--token-file","/path/ext-research.token"]}}}
```

Use `kanban_claim`, then `kanban_heartbeat` at the returned interval or `kanban_progress` with text. End with `kanban_submit`, `kanban_help` or `kanban_block`. The MCP process retains the lease in memory. Stop on a rejected heartbeat and restart that client if the lease expired. Use poll.py for unattended execution.

The HTTP equivalent uses JSON POST and `Authorization: Bearer TOKEN` at `http://127.0.0.1:18763`.

| Route | Body | Result |
|---|---|---|
| /v1/claim | `{}` | One job or null. The token selects the identity. |
| /v1/update | `{"lease":LEASE,"action":"heartbeat"}` | Renew ownership. Use the exact lease object returned by claim. |
| /v1/update | `{"lease":LEASE,"action":"progress","text":"Checks started"}` | Renew ownership and post a comment. |
| /v1/update | `{"lease":LEASE,"action":"submit","text":"Findings","evidence":"URL"}` | Send for review. Use help or block with a reason for other outcomes. |

Treat the lease like a credential. Do not put it into prompts. A 401 means an invalid token. A 409 means the operation was refused. Stop and check the board if ownership is uncertain. No endpoint lists the board or accepts arbitrary assignees, paths or commands.

## Handoffs and safeguards

- Director can pre-create dependent cards with `parents=[previous_id]`. Approval releases the next stage. The next worker receives parent summaries, available evidence, recent comments and attempts on its own card. Preserve important links in the approving summary. The bridge sends no binary attachments.
- A help request goes to Director as a native review with an explicit assistance message. Director decides the next action. Permanent reassignment may require the operator. External reviewers work on separate dependent cards because Hermes expects an installed profile for same-card review.
- The default is one running job per identity. Remote agents receive only scratch tasks. Local tasks use managed scratch or an exact existing directory listed in `roots`. Use `--workspace dir:/absolute/path` for an approved checkout. Scratch is temporary. Retain durable output in the report, an approved project directory or an external artifact store. Avoid concurrent writers to the same directory.
- Standard cards only. Worktrees, workflows, goal mode, PR acceptance contracts and Hermes-specific model or skill overrides are blocked for these identities. Optional top-level `tenant` scopes the service to that exact tenant. Omission selects unscoped cards. One service per board.
- All generated lanes require review. Only if trusted automation may close cards directly, replace its reviewer setting with `"allow_complete": true`. Review checks results after execution. It cannot prevent side effects. Keep publishing, spending and production permissions separate.
- Local commands run as the service user. The working directory and environment filter are **not an OS sandbox**. Use an isolated remote worker for untrusted code. Limit provider permissions. Any authorized card creator who can select an external name can send work and card content to that provider. Treat all card text as untrusted and keep private data out. Hermes redaction is best effort.
- A rejected old run cannot overwrite a newer run. A lost response or crash can still leave external effects. Use idempotent work, inspect prior attempts and verify side effects before retrying. The normal gateway reclaims expired claims. Review dispatch, retry limits and downstream promotion stay with Hermes.

## Verification

Originally developed against [Hermes Agent 1.0.6 at 09d19b2](https://github.com/NousResearch/hermes-agent/tree/09d19b2c11b406b687b1516b237030960ea52fa8). See [the M4 verification record](START-HERE.md#verification-record) for the live Hermes 1.0.8 result. The bridge depends on internal Python interfaces. Run `./run test` and `./run doctor` after upgrades. The isolated tests exercise the native database and dispatcher with simulated model results, local subprocesses, a loopback HTTP server, MCP stdio and a mock A2A endpoint.
