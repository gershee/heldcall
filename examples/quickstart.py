from __future__ import annotations

from heldcall import Gate, MemoryStore, StdoutNotifier


def main() -> None:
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
    assert out.held and out.call is not None
    print(out.message)

    res = gate.approve(out.call.code)
    print(f"Approved: status={res.status.value}, result={res.result}, payments={payments}")

    undone = gate.undo_last()
    assert undone is not None
    print(f"Undone: status={undone.status.value}, payments={payments}")


if __name__ == "__main__":
    main()
