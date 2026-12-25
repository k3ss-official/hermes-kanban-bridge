# Hermes Kanban Bridge handoff

**Joining as a worker?** Read [Connect another AI](CONNECT.md). Ask the operator for your assigned name and connection method. Do not run the installer, create a Hermes profile or open the board database.

## Existing M4 installation

The bridge was installed on 25 December 2026 in `~/hermes-bridge`. That directory is a private deployment separate from the Git checkout. A Git push does not update the running service. Check the current state before making changes.

```sh
cd ~/hermes-bridge
./run doctor
./run roster
./run status
```

Keep the existing board, intake, Director, review policy and gateway. The separate Kanban Surface, KSM and RoomLink projects stay outside this installation. Do not run `init` again or start a second dispatcher.

At deployment, Hermes 1.0.8 used the unscoped `default` board. Rae (`default`) acted as Director and native reviewer. The service ran as `local.hermes.kanban-bridge` with two read-only workers, `ext-codex` and `ext-claude`, and no network listener. Native triage recognises installed profiles. The Director loads `external-kanban-workers` and creates the external stages. See [routing a saved card](README.md#routing-a-saved-card).

## Verification record

Fourteen isolated tests passed. The first live saved triage card went through the existing gateway. Rae loaded the skill and created two linked cards. Codex submitted an incomplete text, Rae requested a correction, Codex resubmitted, and Rae approved it. The native dependent ran after approval and returned the corrected text. The three test cards were archived. All 18 existing cards and their histories matched the pre-test snapshot.

The second live run used Claude Code 2.1.306 as the implementer and Codex as the dependent. Rae created both cards, requested the missing suffix from Claude and approved the corrected text. Codex returned the corrected marker from the approved parent summary. Its own brief contained no marker. Rae verified and approved the receipt. Only the three completed test cards were archived.

On macOS the LaunchAgent supplies the account name in `USER` so Claude can find the login. No provider credential is stored in the plist.

The HTTP, MCP, autonomous polling and A2A tests used isolated fixtures. Verify each additional provider with its own disposable card. Check the actual assignee, run history, reviewer verdict and dependent result before reporting success.

For a new machine, follow [the installation guide](README.md#first-run-on-the-mac). Recheck profile names, tenant, permissions, provider login and board location. Preserve existing settings, back up files before editing, and avoid claiming existing work.
