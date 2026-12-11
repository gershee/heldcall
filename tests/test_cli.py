from __future__ import annotations

import json
from pathlib import Path

import pytest

from heldcall.cli import main
from heldcall.gate import Gate
from heldcall.models import Status
from heldcall.store import JsonDirStore, SqliteStore
from tests.conftest import FakeClock


@pytest.mark.parametrize("store_filename", ["approvals_dir", "approvals.db", "approvals.sqlite"])
def test_cli_workflow(
    store_filename: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store_path = tmp_path / store_filename
    clock = FakeClock()

    store: JsonDirStore | SqliteStore
    if store_filename.endswith((".db", ".sqlite")):
        store = SqliteStore(store_path)
    else:
        store = JsonDirStore(store_path)

    # Empty list
    assert main(["--store", str(store_path), "list"], clock=clock) == 0
    assert "No pending calls." in capsys.readouterr().out

    gate = Gate(store=store, ttl=4000.0, clock=clock)
    gate.register("delete_file", lambda path: f"deleted {path}", hold=True)
    out1 = gate.call("delete_file", {"path": "a.txt"})
    out2 = gate.call("delete_file", {"path": "b.txt"})
    assert out1.call is not None and out2.call is not None
    code1, code2 = out1.call.code, out2.call.code

    # Also add a no-expiry call and an expired call to cover duration/expiry formatting
    gate_no_ttl = Gate(store=store, ttl=None, clock=clock)
    gate_no_ttl.register("forever", lambda: "ok", hold=True)
    out3 = gate_no_ttl.call("forever")
    assert out3.call is not None

    gate_short = Gate(store=store, ttl=10.0, clock=clock)
    gate_short.register("quick", lambda: "ok", hold=True)
    out4 = gate_short.call("quick")
    assert out4.call is not None

    clock.advance(90.0)

    # list pending
    assert main(["--store", str(store_path), "list"], clock=clock) == 0
    list_out = capsys.readouterr().out
    assert code1 in list_out
    assert code2 in list_out
    assert "expires=never" in list_out
    assert "expires=expired" in list_out
    assert "age=1m30s" in list_out

    # show valid + uppercase normalized
    assert main(["--store", str(store_path), "show", code1.upper()], clock=clock) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["code"] == code1
    assert shown["tool"] == "delete_file"

    # show unknown -> exit 1
    assert main(["--store", str(store_path), "show", "zzzzz"], clock=clock) == 1
    assert "unknown code" in capsys.readouterr().err

    # approve code1
    assert main(["--store", str(store_path), "approve", code1], clock=clock) == 0
    appr_out = capsys.readouterr().out
    assert code1 in appr_out
    assert "run_approved()" in appr_out
    stored1 = store.get(code1)
    assert stored1 is not None and stored1.status == Status.APPROVED

    # approve already approved -> exit 1
    assert main(["--store", str(store_path), "approve", code1], clock=clock) == 1
    assert "already approved" in capsys.readouterr().err

    # approve unknown -> exit 1
    assert main(["--store", str(store_path), "approve", "zzzzz"], clock=clock) == 1
    assert "Unknown code" in capsys.readouterr().err

    # deny code2 with reason
    assert main(["--store", str(store_path), "deny", code2, "--reason", "nope"], clock=clock) == 0
    deny_out = capsys.readouterr().out
    assert code2 in deny_out and "nope" in deny_out
    stored2 = store.get(code2)
    assert stored2 is not None and stored2.status == Status.DENIED

    # deny already denied -> exit 1
    assert main(["--store", str(store_path), "deny", code2], clock=clock) == 1
    assert "already denied" in capsys.readouterr().err

    # deny unknown -> exit 1
    assert main(["--store", str(store_path), "deny", "zzzzz"], clock=clock) == 1
    assert "Unknown code" in capsys.readouterr().err

    # list --all includes status column
    assert main(["--store", str(store_path), "list", "--all"], clock=clock) == 0
    all_out = capsys.readouterr().out
    assert "approved" in all_out
    assert "denied" in all_out
