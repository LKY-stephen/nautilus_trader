"""Serve the standalone application on loopback."""

import argparse
import sys
from pathlib import Path

from .native import embedded, launch


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Gate perpetual dashboard")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--strategy-root", type=Path, help="Trusted local strategy repository"
    )
    parser.add_argument(
        "--validate-strategies",
        action="store_true",
        help="Run offline validation and exit",
    )
    args = parser.parse_args()
    if args.validate_strategies and not args.strategy_root:
        parser.error("--validate-strategies requires --strategy-root")
    if not embedded():
        launch(["-m", "gate_dashboard", *sys.argv[1:]])

    import uvicorn

    from .service import create_app

    app = create_app(args.strategy_root, validate_all=args.validate_strategies)
    if args.validate_strategies:
        for row in app.state.strategies.catalog():
            print(
                f"{row['name']} passed validation for {len(row['variants'])} variants"
            )
        return
    uvicorn.run(app, host="127.0.0.1", port=args.port, ws="none")


if __name__ == "__main__":
    main()
