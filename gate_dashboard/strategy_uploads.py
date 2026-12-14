"""Keep operator-approved Python sources separate from the read-only strategy repository."""

import secrets
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

MAX_SCRIPT_BYTES = 1024 * 1024
UPLOAD_DATABASE = Path("strategy-imports") / "scripts.sqlite3"


def issue_upload_code(directory: Path) -> str:
    """Rotate the operator code on startup without sending it to HTTP clients or logs."""
    code = secrets.token_urlsafe(18)
    with NamedTemporaryFile("w", dir=directory, delete=False, encoding="ascii") as temp:
        temp.write(code + "\n")
    Path(temp.name).replace(directory / "upload.key")
    if sys.stderr.isatty():
        print(f"Strategy upload code: {code}", file=sys.stderr)
    return code


class UploadStore:
    """Persist script contents and activation state in the same transaction."""

    def __init__(self, state: Path) -> None:
        self.path = state / UPLOAD_DATABASE
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS scripts (
                    name TEXT PRIMARY KEY, filename TEXT NOT NULL,
                    source TEXT NOT NULL, enabled INTEGER NOT NULL
                )
            """)

    def catalog(self) -> list[tuple[str, str, int]]:
        with closing(sqlite3.connect(self.path)) as conn:
            return conn.execute(
                "SELECT name, filename, enabled FROM scripts ORDER BY name"
            ).fetchall()

    def source(self, name: str) -> str:
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute(
                "SELECT source FROM scripts WHERE name=?", (name,)
            ).fetchone()
        if row is None:
            raise ValueError("Uploaded strategy is missing")
        return row[0]

    def save(
        self, name: str, filename: str, source: str, *, previous_enabled: bool | None
    ) -> None:
        """Create a new upload or replace the matching saved version in place."""
        with closing(sqlite3.connect(self.path)) as conn, conn:
            if previous_enabled is not None:
                result = conn.execute(
                    "UPDATE scripts SET source=?, enabled=1 "
                    "WHERE name=? AND filename=? AND enabled=?",
                    (source, name, filename, previous_enabled),
                )
            else:
                result = conn.execute(
                    "INSERT OR IGNORE INTO scripts VALUES (?, ?, ?, 1)",
                    (name, filename, source),
                )
            if result.rowcount != 1:
                raise ValueError(
                    "Strategy already exists or changed. Refresh the library."
                )

    def delete(self, name: str, filename: str) -> None:
        """Remove only the stored source and activation flag for this upload."""
        with closing(sqlite3.connect(self.path)) as conn, conn:
            result = conn.execute(
                "DELETE FROM scripts WHERE name=? AND filename=?", (name, filename)
            )
            if result.rowcount != 1:
                raise ValueError("Strategy no longer exists. Refresh the library.")

    def set_enabled(self, name: str, enabled: bool) -> None:
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE scripts SET enabled=? WHERE name=?", (enabled, name))
