"""Replay recorded strategy decisions through the shadow quote and trade matcher."""

import argparse
import json
import tempfile
from decimal import Decimal
from pathlib import Path

from .execution import Contract, Signal
from .shadow import FeeSnapshot, ShadowRun, ShadowStore, dumps
from .tape import tape_events


def replay(path: Path) -> dict:
    book = {}
    run = None
    preflight = False
    clock = [0]
    with tempfile.TemporaryDirectory() as directory:
        store = ShadowStore(Path(directory) / "replay.sqlite3")
        for record in tape_events(path):
            kind, now, payload = (record[key] for key in ("kind", "seen", "payload"))
            clock[0] = now
            if kind == "market":
                book[payload["symbol"]] = payload
                continue
            if kind == "start":
                if run:
                    raise ValueError("Shadow tape contains more than one run")
                run = ShadowRun(
                    payload["strategy"], book, store, clock=lambda: clock[0]
                )
                preflight = payload.get("preflight_rebalance", False)
                continue
            if run is None:
                continue
            match kind:
                case "setup":
                    symbol, spec = payload["symbol"], payload["contract"]
                    run.specs[symbol] = Contract.parse(spec)
                    run.funding_next[symbol] = int(spec["funding_next_apply"])
                case "fees":
                    run.fees[payload["symbol"]] = FeeSnapshot(
                        Decimal(payload["maker"]),
                        Decimal(payload["taker"]),
                        payload["observed"],
                    )
                case "funding_schedule":
                    run.funding_next[payload["symbol"]] = payload["next"]
                case "funding_unpriced":
                    run.funding_unpriced[payload["symbol"]] = payload["due"]
                case "funding":
                    symbol = payload["symbol"]
                    run.funding_unpriced.pop(symbol, None)
                    run.ledger.settle(
                        symbol,
                        payload.get("due", payload["settled"]),
                        Decimal(payload["rate"]),
                        Decimal(payload["mark"]),
                    )
                    run.funding_next[symbol] = payload["next"]
                case "trade":
                    run.on_trade(payload)
                case "signal":
                    targets = {
                        symbol: Decimal(size)
                        for symbol, size in payload["targets"].items()
                    }
                    run.execute(
                        Signal(targets, payload["reason"], payload["score"]),
                        now,
                        group=payload.get("group"),
                        preflight=preflight,
                    )
                case "clock":
                    run.manage_unhedged(now)
                    blocked = run.coverage(now)
                    if run.resting and (blocked or now > run.resting.expires):
                        run.cancel_resting(blocked or "Entry expired")
                case "stop":
                    run.stop()
                    break
        if not run:
            raise ValueError("Shadow tape has no start event")
        return {
            "strategy": run.strategy,
            "snapshot": run.snapshot(),
            "stopped_on_tape": run.closed,
            "fills": [fill.wire() for fill in run.ledger.fills],
        }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Replay shadow order matching from compressed Gate market tape"
    )
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps(json.loads(dumps(replay(args.directory))), indent=2))


if __name__ == "__main__":
    main()
