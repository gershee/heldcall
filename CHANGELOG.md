# Changelog

## Unreleased

Found by trying to break 0.2.0 with crashes, full disks, damaged records and many processes at once.

### Could run a call twice, or run the wrong one

- `SqliteStore` could lose its last write in a power cut, so a call that had just started could go back to `approved`. It now uses `PRAGMA synchronous = EXTRA`.
- Two processes that picked the same code at the same moment overwrote each other's call, and approving one ran the other. The built-in stores now have `put_new()`, which refuses a code that is taken. Custom stores can add it too; it's optional. If you subclass a built-in store and override `put()`, override `put_new()` as well, because new calls now go through it.
- With `MemoryStore`, changing a nested dict or list in the arguments after the call was held changed what ran.

### Also fixed

- If a call's record was deleted or became unreadable while the tool ran, `approve()` said the call was still pending. It now returns the result and says it wasn't saved. `undo()` does the same.
- One damaged record (bad UTF-8, very deep nesting, a huge number or a NaN time) stopped the whole queue. It is now skipped, and so is a record that carries another call's code.
- A tool that changed its own arguments also changed the copy that undo receives.
- A call could still run if it expired during a slow fingerprint check.
- A call held with a fingerprint ran unchecked if the approving process had registered the tool without one. It is now `STALE`.
- A result, error or argument that couldn't be turned into text made the OpenAI and Anthropic helpers raise, losing the messages of tools that had already run.
- The approve and deny commands in notifications left out `--store`, so they didn't work when pasted.
- With `ttl=float("inf")`, the terminal notification and `heldcall list` failed.
- A fingerprint error that couldn't be printed made `approve()` raise instead of marking the call `STALE`.
- `WebhookNotifier` raised on a malformed URL instead of setting `last_error`.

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
