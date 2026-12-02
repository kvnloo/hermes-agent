---
title: "macOS gateway restart: graceful only"
description: "What a plain launchd restart may and may not do, how a stale plist is reloaded without stopping work, and the supported activation and proof order"
---

# macOS gateway restart: graceful only

> **Audience:** gateway maintainers and operators deploying gateway changes on macOS
> **Source files:** `hermes_cli/gateway_launchd.py` (`launchd_restart`), `hermes_cli/gateway_launchd_handoff.py`, `gateway/kanban_spawn_gate.py`, `gateway/restart_when_idle.py`

## The contract

A plain `hermes gateway restart` on a launchd install never stops live work. It:

- never sends SIGTERM or SIGKILL to the gateway, wedged or not;
- never runs `launchctl kickstart -k`;
- never runs `launchctl bootout` on a label that may still run a process.

It asks the gateway to restart when idle (SIGUSR1) and waits. There are four outcomes:

| Outcome | What the CLI does |
|---|---|
| The gateway exits and a **fresh gateway identity** (new PID, or new start time) appears under launchd | Reports success |
| The gateway is still busy when the CLI's wait ends | Leaves the restart pending (the gateway restarts itself at its first idle moment), returns its PID |
| The gateway did not exit and the pending restart cannot be confirmed (wedged loop, signal not deliverable) | Stops short with `LaunchdRestartNotForced`, exit 1, nothing touched |
| The gateway exited but no successor appeared | Cold-starts **only** if `launchctl list` proves the label has no process and none will be revived; otherwise stops short |

"Proves" is strict. Not loaded (exit 113/3) is proof. Loaded with no PID and `LastExitStatus = 0` (a parked job; `KeepAlive` does not revive a clean exit) is proof. An unknown answer, a running PID that no gateway identity record names, or a non-zero last exit (a `KeepAlive` revival is coming) is never proof. The cold start itself is non-destructive: `bootstrap` for an unloaded label, or a plain `kickstart`, which starts a stopped job and does nothing to a running one.

launchd's PID for the label is the osascript wrapper's, never the gateway's. Successor checks therefore compare gateway identities (`gateway.pid` plus process start time), not launchd's PID with the old gateway's.

Stopping work on purpose stays an explicit, separate action (`hermes update --force`, `hermes gateway stop`). Those paths are not part of a plain restart.

## Reloading a stale plist

launchd re-reads a plist only on `bootout` + `bootstrap`. `bootout` targets the label: it kills whatever runs under it at that instant. Waiting for the old PID is not enough, because `KeepAlive` revives the old gateway's restart exit (75) as a successor, and that successor can admit work before the bootout lands. The reload is therefore a serialized handoff (`hermes_cli/gateway_launchd_handoff.py`):

1. The CLI rewrites the plist and records a request marker (`state/launchd-reload-handoff.json`, with a nonce and the previous plist text). It then launches the helper as a `launchctl submit` job, outside the gateway's coalition.
2. The helper takes the per-home lock (`state/launchd-reload.lock`) and claims the marker. A second request joins the one in progress. A helper whose request was withdrawn or superseded does nothing.
3. While the claimed marker exists, every launchd-supervised gateway of the home **parks**: its service restart exits 0, not 75, and a successor started anyway exits 0 before admitting any work. The helper SIGUSR1s each gateway identity it finds and waits for it with no deadline.
4. The helper runs `bootout` only once launchd proves the label has no process and none will be revived. It drops the marker first, so the new definition's gateway does not park. It then runs `bootstrap` and verifies a gateway whose process started *after* the bootstrap is running under the label.
5. The result goes to `state/launchd-reload-result.json` and `logs/launchd-reload.log`. The CLI reports it, or leaves the restart pending if the gateway is still busy.

One case skips the helper. When `launchctl list` proves the label is **not loaded**, no gateway identity of the home exists, and no reload holds the lock or marker, nothing can be running under the label. That is the state the updater leaves before it resumes a job it booted out. The CLI then rewrites the plist and bootstraps it directly under the lock, then verifies the successor as above. If that bootstrap fails, the new plist stays on disk for the caller's own bootstrap. The handoff module is imported together with `gateway_launchd`, never lazily, so an updater that resumes jobs after the checkout swap imports nothing from the new tree.

Failure paths never stop anything. If the helper cannot launch, or never claims its marker, the request is withdrawn under the lock and the previous plist is restored. The next restart then sees the plist stale and retries. If launchd's state stays unproven past the give-up budget, the helper restores the previous plist and leaves the service running. The same happens when successors keep ignoring the marker.

## Kanban claims during a pending restart

A restart request closes the dispatcher's spawn gate (`gateway/kanban_spawn_gate.py`) before the idle wait starts. Each board's dispatch decides, under the gate's lock, whether it may claim. A board that entered before the close is counted by the idle check while it runs. The cards it spawned count too, until each worker is admitted as a managed worker of this gateway (or `admission_grace_s` passes; the owner may be another gateway). A board that enters after the close runs with `max_spawn=0`: reclaim and promotion only. So the idle check cannot pass between a claim and that worker's admission.

## First activation of this behaviour

The process running when you deploy is the **old** runtime. Until it exits, it has none of the above: no spawn gate, no parking, no successor-safe reload. Its own restart is still graceful (restart when idle), but it may keep spawning kanban workers while it waits. Supported order:

1. Put the new code in the checkout. Do not restart anything yet. Record the old gateway's PID and start time (`hermes gateway status`, `ps -o lstart= -p <pid>`).
2. Optional, to shorten the wait: `hermes pause --reason "gateway activation"`. The old runtime then stops new kanban spawns and new turns; in-flight work continues. Skip it if pausing new chat turns is not acceptable; the restart is still graceful, just slower.
3. Run a plain `hermes gateway restart` (the CLI is already the new code). If it reports the restart pending, leave it: the old gateway restarts itself at its first idle moment. Never escalate to `kickstart -k`, `bootout`, `kill`, `gateway stop` or `restart --force`.
4. If the plist was stale, read `logs/launchd-reload.log` in order: `requested` → `claimed` → (old gateway exited) → `booted out` only after "no process and no pending revival" → `successor gateway pid … started under the new definition`.
5. Confirm the **new** runtime: a gateway PID whose start time is after step 3, and the deployed revision in its boot fingerprint. Then `hermes resume` if you paused.
6. Only now prove the new hold: start the live checks (two `sleep` cards, then a plain restart, then the stale-plist repeat) against the new PID. Nothing observed from the old PID proves the new behaviour. The old PID shows neither the spawn gate nor parking, and its graceful exit only shows the old restart-when-idle path.
