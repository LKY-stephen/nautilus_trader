"""Launch the dedicated Nautilus Gate testnet reconciliation worker."""

import argparse
import asyncio
import re
from decimal import Decimal
from pathlib import Path

import httpx

from .gate import Credentials, GateError, GateTestnet
from .nautilus_execution import GateExecutionConfig, build_testnet_node
from .nautilus_node import run_node, status_event
from .settings import credentials_for, read_settings
from .testnet_journal import JournalConflict, claim_testnet_account
from .testnet_smoke import OrderLifecycle, verify_flat

SYMBOLS = ("BTC_USDT", "ETH_USDT")


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Start the Gate USDT testnet reconciliation worker"
    )
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument(
        "--arm-testnet",
        action="store_true",
        help="Submit the capped two-contract order lifecycle on testnet",
    )
    parser.add_argument(
        "--max-notional", type=Decimal, help="Explicit USDT cap per test order"
    )
    args = parser.parse_args()
    settings = read_settings()
    credentials = credentials_for(settings, "GATE_TEST")
    if credentials is None:
        parser.error(
            "Configure GATE_TEST_KEY and GATE_TEST_SECRET for the test environment"
        )
    cap = args.max_notional
    if args.arm_testnet and (cap is None or not cap.is_finite() or cap <= 0):
        parser.error("An armed testnet run requires a positive --max-notional")
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        account = await GateTestnet(client, credentials).account()
    identity = str(account.get("user"))
    if not re.fullmatch(r"[0-9]{1,30}", identity) or int(identity) == 0:
        raise GateError("Gate testnet did not return an authenticated account identity")
    registry = Path.home() / ".gate-dashboard" / "testnet-accounts"
    try:
        with claim_testnet_account(args.journal, str(int(identity)), registry):
            await start_worker(
                credentials,
                args.journal,
                cap or Decimal(100),
                arm=args.arm_testnet,
                user_id=settings["GATE_TEST_USER_ID"],
            )
    except JournalConflict as exc:
        raise GateError(str(exc)) from exc


async def start_worker(
    credentials: Credentials,
    journal: Path,
    cap: Decimal,
    *,
    arm: bool,
    user_id: str | None = None,
) -> None:
    if arm:
        status_event(preflight=await verify_flat(credentials))
    config = GateExecutionConfig(
        account_tag="TESTNET", journal=str(journal), max_notional=cap, user_id=user_id
    )
    node = build_testnet_node(credentials, config, SYMBOLS)
    if not arm:
        await run_node(node)
        return
    finished = asyncio.Event()
    strategy = OrderLifecycle(SYMBOLS, cap, finished)
    node.add_strategy(strategy)
    handle = node.handle()
    task = asyncio.create_task(run_node(node))
    wait = asyncio.create_task(finished.wait())
    try:
        done, _ = await asyncio.wait(
            (task, wait), timeout=120, return_when=asyncio.FIRST_COMPLETED
        )
        if task in done:
            await task
        if wait not in done:
            raise GateError(
                "Gate testnet order lifecycle did not complete before the deadline"
            )
    finally:
        wait.cancel()
        await asyncio.gather(wait, return_exceptions=True)
        handle.stop()
        await task
        status_event(evidence=strategy.evidence, final=await verify_flat(credentials))
    if strategy.outcome:
        raise GateError(strategy.outcome)


if __name__ == "__main__":
    asyncio.run(main())
