"""Read the controller-local procedure catalog; never load or execute scripts."""

import os
import re
import stat
from pathlib import Path

DIRECTORY = "stored_procedures"
INDEX = "stored_procedures.md"
MAX_TEXT = 256 * 1024
SCRIPT = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.(?:sh|py|js|mjs|ps1|rb)"
ENTRY = re.compile(rf"- \[([^\[\]]{{1,100}})\]\(({SCRIPT})\) — (\S.{{0,499}})")


class StoredProcedures:
    def __init__(self, home: Path):
        self.directory = home / DIRECTORY

    def _read(self, name: str, *, include_text: bool = True) -> str | None:
        # Only direct regular files in the real library are publishable. Relative
        # opens and O_NOFOLLOW also prevent symlink swaps from escaping it.
        try:
            directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise RuntimeError("Cannot open the stored procedures folder") from exc
        try:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except OSError:
                return None
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return None
                if not include_text:
                    return ""
                data = stream.read(MAX_TEXT + 1)
                if len(data) > MAX_TEXT:
                    raise RuntimeError(f"Stored procedure file is too large: {name}")
                try:
                    return data.decode("utf-8")
                except UnicodeDecodeError:
                    raise RuntimeError(f"Stored procedure file is not UTF-8: {name}") from None
        finally:
            os.close(directory)

    def list(self, query: str = "") -> list[dict[str, str]]:
        query = query.strip().casefold()
        records = {}
        for line in (self._read(INDEX) or "").splitlines():
            match = ENTRY.fullmatch(line)
            if not match:
                continue
            title, script, summary = match.groups()
            if script not in records and self._read(script, include_text=False) is not None:
                records[script] = {"name": title, "script": script, "summary": summary}
        matches = (
            row for row in records.values() if any(query in v.casefold() for v in row.values())
        )
        return sorted(matches, key=lambda row: (row["name"].casefold(), row["script"]))

    def get(self, script: str) -> dict | None:
        if not re.fullmatch(SCRIPT, script):
            return None
        entry = next((row for row in self.list() if row["script"] == script), None)
        if entry is None:
            return None
        source = self._read(script)
        if source is None:
            return None
        return {**entry, "source": source, "documentation": self._read(f"{script}.md")}
