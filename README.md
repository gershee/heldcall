# heldcall

LLM agents are increasingly wired to tools that delete files, issue payments, deploy code, or mutate external state. Asking a human before running a risky tool is straightforward; the harder gap is everything that happens while waiting—a file changes underneath the pending approval, a stale request gets approved hours later, the human approves from a separate terminal or webhook, or an approved action turns out to need reversal. `heldcall` is a small, typed, zero-dependency Python middleware library that holds risky tool calls behind short approval codes, re-verifies world-state fingerprints and expiry at approval time, and records undoable calls in a one-shot undo ledger.

## Features

- **Zero runtime dependencies** — Python 3.10+ standard library only, fully typed (`py.typed`, `mypy --strict`).
- **Selective gating** — hold all calls to a tool or only calls matching a predicate (e.g., `amount > 100`).
- **Stale-world protection** — capture a SHA-256 fingerprint of relevant state at hold time and automatically reject as `STALE` if the world changed before approval.
- **Expiry & single execution** — held calls expire after a TTL, and an approved call runs at most once, even with several processes on the same store. The limits are in the [design notes](#design-notes--non-goals).
- **Cross-process approvals** — share a SQLite or JSON-directory store between your agent process and the `heldcall` CLI.
- **Undo ledger** — reverse executed undoable calls (including non-held undoable calls) once via `undo(code)` or `undo_last()`.
- **Framework-agnostic adapters** — plain-dict helpers for OpenAI-compatible and Anthropic tool-call loops with no SDK imports.

## Installation

```bash
pip install git+https://github.com/gershee/heldcall
```

Upgrading from 0.1.0? Read the [changelog](CHANGELOG.md) first: 0.1.0 could leave a call marked `approved` after it had already run.

## Quickstart

```python
from __future__ import annotations

from heldcall import Gate, MemoryStore, StdoutNotifier

payments: dict[str, int] = {}
gate = Gate(store=MemoryStore(), notifier=StdoutNotifier())


@gate.tool(
    hold=lambda args: int(args["amount"]) > 100,
    undo=lambda args, res: payments.pop(str(res), None),
)
def send_payment(recipient: str, amount: int) -> str:
    tx_id = f"tx-{recipient}-{amount}"
    payments[tx_id] = amount
    return tx_id


out = gate.call("send_payment", {"recipient": "acme", "amount": 250})
print(out.message)  # Held for human approval; code=<5-char-code>. Do not retry.

res = gate.approve(out.call.code)
print(res.status, res.result, payments)  # Status.EXECUTED tx-acme-250 {'tx-acme-250': 250}

undone = gate.undo_last()
print(undone.status, payments)  # Status.UNDONE {}
```

## Wiring into a tool-call loop

`heldcall.adapters` operates on plain Python dicts—no provider SDKs are imported.

### OpenAI-compatible loop

```python
from heldcall import run_openai_tool_calls

# assistant_msg is response.choices[0].message (dict form)
tool_messages = run_openai_tool_calls(gate, assistant_msg["tool_calls"])
messages.extend(tool_messages)
# Held tools produce:
# {"role": "tool", "tool_call_id": "...", "content": "Held for human approval; code=abcde. Do not retry."}
```

### Anthropic loop

```python
from heldcall import run_anthropic_tool_uses

# response["content"] is the list of content blocks returned by messages.create(...)
tool_results = run_anthropic_tool_uses(gate, response["content"])
messages.append({"role": "user", "content": tool_results})
# Held tools produce:
# {"type": "tool_result", "tool_use_id": "...", "content": "Held for human approval; code=abcde. Do not retry."}
```

See [examples/openai_loop.py](examples/openai_loop.py) and [examples/anthropic_loop.py](examples/anthropic_loop.py) for complete offline examples.

## Cross-process approval

Tool functions live inside the agent process, while the human often approves from another terminal or service. Use a persistent store (`SqliteStore` or `JsonDirStore`) shared between both processes:

1. **Agent process** holds a call into `approvals.db`:

   ```python
   from heldcall import Gate, SqliteStore, StdoutNotifier

   gate = Gate(store=SqliteStore("approvals.db"), notifier=StdoutNotifier())
   ```

2. **Human** inspects and marks the call approved via the CLI:

   ```bash
   heldcall --store approvals.db list
   heldcall --store approvals.db show abcde
   heldcall --store approvals.db approve abcde
   # or: heldcall --store approvals.db deny abcde --reason "wrong target"
   ```

3. **Agent process** polls and executes approved calls (re-running expiry and fingerprint checks):

   ```python
   resolutions = gate.run_approved()
   ```

`--store` automatically uses `SqliteStore` for paths ending in `.db`, `.sqlite`, or `.sqlite3`, and `JsonDirStore` otherwise.

## Fingerprints: why

Suppose an agent proposes `delete_file("report.txt")` when the file contains an empty draft, and you approve it twenty minutes later—after a colleague already wrote a real report into `report.txt`. Without a fingerprint check, approving the queued call deletes the new file.

Register a `fingerprint` callable alongside your tool:

```python
from heldcall import file_fingerprint


@gate.tool(hold=True, fingerprint=lambda args: file_fingerprint(args["path"]))
def delete_file(path: str) -> str: ...
```

At hold time, `heldcall` hashes the returned value (bytes directly; other values via canonical JSON SHA-256). At approval time, it recomputes the fingerprint. If it differs, if the fingerprint function raises, or if the tool no longer has one, the call is marked `Status.STALE` and not executed. `gate.approve(code, force=True)` skips the check, but not the expiry. It has to be the first approval: a call already marked `STALE` stays that way, so hold it again.

## Stores

All stores implement the `Store` protocol (`put`, `get`, `list`, `exists`, `transition`), plus an optional `put_new`:

- `MemoryStore()` — thread-safe in-memory dict (single-process / tests).
- `JsonDirStore(path)` — one JSON file per code, written atomically (`tempfile` + `fsync` + `os.replace`); corrupt or unreadable files are logged and skipped in `get()` and `list()`.
- `SqliteStore(path)` — thread-safe SQLite table (`held_calls`), supporting both file paths and `":memory:"`; corrupt rows are logged and skipped in `get()` and `list()`.

To write your own store, `transition(call, expected)` is the method to get right. It must replace the record only if the stored status is still `expected`, return whether it did, and do both in one atomic step for every process using the store. In SQL that is a single `UPDATE ... WHERE code = ? AND status = ?`.

If several processes hold calls in your store, write `put_new(call)` too. It saves a new record only if the code is unused and returns whether it did, in one atomic step. Without it, two processes that pick the same code at the same moment overwrite each other.

The SQLite and JSON stores keep arguments and results as JSON, so a tuple comes back as a list and a number used as a dict key comes back as a string.

## Notifiers

Notifiers alert a human (terminal, Slack/email/webhook, etc.) whenever a call is held. Notification errors are caught and logged so a delivery failure never crashes the agent.

- `StdoutNotifier(stream=None)` — prints tool, truncated args, code, expiry, and the approve/deny commands. Put your store's path where they say `PATH`.
- `WebhookNotifier(url, headers=None, timeout=10.0, opener=None)` — POSTs a JSON payload (`event`, `code`, `tool`, `args`, `expires_at`, `text`) using `urllib.request`, exposing `last_error` on failure.
- `CallbackNotifier(fn)` — forwards the `HeldCall` to a callable.
- `MultiNotifier(*notifiers)` — fans out to multiple notifiers with failure isolation.

Write your own notifier by implementing the `Notifier` protocol:

```python
from heldcall import HeldCall


class MyNotifier:
    def notify(self, call: HeldCall) -> None:
        send_alert(f"Approve {call.tool} with code {call.code}")
```

## Undo ledger

Tools registered with `undo=lambda args, result: ...` are tracked in the store as undoable—even when `hold=False` (or when a hold predicate returns `False`) and the call executes immediately.

- `gate.ledger()` returns all `EXECUTED` and `UNDONE` undoable calls, newest first.
- `gate.undo(code)` runs the undo handler once and marks the call `UNDONE`. If the undo handler raises, the call stays `EXECUTED` and `Resolution.ok` is `False` with the error reason.
- `gate.undo_last()` reverses the most recent `EXECUTED` undoable call (or returns `None` if none remain).
- With the SQLite and JSON stores, a result that can't be saved as JSON is dropped: the call is recorded as executed, but you can't undo it.

## Design notes / non-goals

- **Not a sandbox**: `heldcall` gates registered Python callables inside your process; it does not isolate untrusted code or restrict OS permissions.
- **Not authentication or access control**: whoever has write access to the store can mark calls approved or denied. Protect store file permissions and webhook/CLI channels appropriately.
- **Short codes are identifiers, not secrets**: 5-character codes (`abcdefghjkmnpqrstuvwxyz23456789`) are designed to be easy for humans to read and type, not cryptographically unguessable bearer tokens.
- **Best-effort undo**: `undo` is only as reliable as the compensating function you provide; some side effects (like sent emails) cannot be truly reversed.
- **At most once, not exactly once**: a call is marked `executing` in the store before the tool runs, and only one process can do that. If the process dies during the run, or the result can't be written (a full disk, say), the call stays `executing` and is never retried. heldcall can't know whether the tool finished, so someone has to check. `heldcall --store ... list --all` shows these calls. An interrupted undo stays `undoing` in the same way.
- **Local disks only**: `SqliteStore` and `JsonDirStore` rely on OS file locks, which network shares don't always honour.
- **Things that can still cause a second run**: restoring an old copy of the store, deleting `JsonDirStore`'s `.lock` file while a process is using it, or a power cut that loses a write the disk had reported as saved. After a restore or a power cut, look at the calls marked `pending` or `approved` before you run them.
- **No `async def` tools**: heldcall doesn't await them. The call would be marked `executed` without having run. Register a plain function that calls `asyncio.run(...)`.
- **One at a time**: a `Gate` runs approved calls one after another. While one runs, other threads using that `Gate` also wait to hold, approve or deny.
- **Times follow the system clock**: setting it back gives a held call more time, and `undo_last()` can pick an older call. Expiry is checked just before the claim, so if the store is locked at that moment a call can start late by as long as the wait.
- **Exception semantics**: direct non-held tool calls propagate exceptions to your tool loop; `approve()` catches them and returns a `Resolution` with `Status.FAILED` and `"ExcType: msg"`. `approve()` itself raises only when the tool did not run: an unknown code, an unregistered tool, or a store it can't read or write. `KeyboardInterrupt`, `SystemExit` and other `BaseException`s are never caught, and leave the call `executing`.

## Development

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest --cov
```

## License

MIT — see [LICENSE](LICENSE).
