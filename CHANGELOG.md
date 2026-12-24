# Changelog

## 0.2.0

Fixes a bug that could run an approved call more than once.

In 0.1.0 a call was marked as run only after the tool returned. It could run again if the process crashed in between, if two processes approved it, if a CLI approval landed while the agent was running it, or if the tool returned something that isn't JSON. Now the call is marked `executing` in the store first, and only one process can do that.

### Breaking

- Custom stores need a new method, `transition(call, expected) -> bool`. `Gate(store=...)` raises `TypeError` without it. The README explains what it has to do. The built-in stores already have it.
- There are two new statuses, `executing` and `undoing`. A call stays in one of them if the process dies partway through, and is never retried.
- `run_approved()` no longer raises when one call can't be processed. That call comes back with `ok=False`, and the rest still run.

### Upgrading

0.2.0 opens SQLite and JSON stores written by 0.1.0 as they are. Before you start it:

1. Stop every 0.1.0 process that uses the store, including the CLI. 0.1.0 doesn't check before it writes, so running both versions together can still run a call twice.
2. Look at the calls marked `approved` (`heldcall --store ... list --all`). If 0.1.0 crashed during one, it may already have run, and 0.2.0 will run it again. Deny any you're not sure about.

Going back to 0.1.0 on the same store isn't supported: it can't read the new statuses.

### Also fixed

- A full disk or locked database after a tool has run no longer hides the tool's result from the caller.
- One corrupt SQLite row, or one approved call for a tool that isn't registered, no longer blocks the rest of the queue.
- An approved tool that calls the gate itself no longer deadlocks.
- Undo runs once even when two processes ask for it.

## 0.1.0

First release.
