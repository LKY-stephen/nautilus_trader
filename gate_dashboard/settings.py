"""Resolve Gate settings from the process and the optional local credentials file."""

import os
from pathlib import Path

from .gate import Credentials

LOCAL_SETTINGS = Path(__file__).with_name(".env")
GATE_SETTINGS = frozenset(
    (
        "GATE_FEE_KEY",
        "GATE_FEE_SECRET",
        "GATE_TEST_KEY",
        "GATE_TEST_SECRET",
        "GATE_TEST_USER_ID",
    )
)


def read_settings(path: Path = LOCAL_SETTINGS) -> dict[str, str]:
    settings = {}
    if path.is_file():
        if os.name != "nt" and path.stat().st_mode & 0o077:
            raise ValueError(
                "The Gate credentials file must be readable only by its owner"
            )
        for line in path.read_text(encoding="utf-8").splitlines():
            name, separator, value = line.partition("=")
            name, value = name.strip(), value.strip()
            if separator and name in GATE_SETTINGS:
                if len(value) > 1 and value[0] in "\"'" and value[-1] == value[0]:
                    value = value[1:-1]
                settings[name] = value
    return {
        name: os.environ.get(name, settings.get(name, "")) for name in GATE_SETTINGS
    }


def credentials_for(settings: dict[str, str], prefix: str) -> Credentials | None:
    key, secret = settings.get(f"{prefix}_KEY"), settings.get(f"{prefix}_SECRET")
    return Credentials(key, secret) if key and secret else None
