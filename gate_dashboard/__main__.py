"""Serve the standalone application on loopback."""

import argparse

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Gate perpetual dashboard")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    uvicorn.run(
        "gate_dashboard.service:app", host="127.0.0.1", port=args.port, ws="none"
    )


if __name__ == "__main__":
    main()
