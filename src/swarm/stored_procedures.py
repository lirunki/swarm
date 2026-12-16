"""Controller-local stored-procedure catalog and bounded execution."""

from __future__ import annotations

import hashlib
import os
from contextlib import suppress
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DIRECTORY = "stored_procedures"
INDEX = "stored_procedures.md"
MAX_TEXT = 256 * 1024
MAX_ARGUMENTS = 64
MAX_ARGUMENT_BYTES = 16 * 1024
MAX_OUTPUT = 1024 * 1024
MAX_TIMEOUT = 300
SCRIPT = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.(?:sh|py|js|mjs|ps1|rb)"
ENTRY = re.compile(rf"- \[([^\[\]]{{1,100}})\]\(({SCRIPT})\) — (\S.{{0,499}})")
HASH = re.compile(r"[0-9a-f]{64}")


class ProcedureError(ValueError):
    pass


class ProcedureConflict(ProcedureError):
    pass


class StoredProcedures:
    def __init__(self, home: Path):
        self.home = home
        self.directory = home / DIRECTORY

    def _read(self, name: str, *, include_text: bool = True) -> str | None:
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

    @staticmethod
    def _identity(source: str) -> dict[str, Any]:
        data = source.encode("utf-8")
        return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}

    def list(self, query: str = "") -> list[dict[str, Any]]:
        query = query.strip().casefold()
        records = {}
        for line in (self._read(INDEX) or "").splitlines():
            match = ENTRY.fullmatch(line)
            if not match:
                continue
            title, script, summary = match.groups()
            source = self._read(script)
            if script not in records and source is not None:
                records[script] = {
                    "name": title,
                    "script": script,
                    "summary": summary,
                    **self._identity(source),
                }
        matches = (
            row for row in records.values() if any(query in str(v).casefold() for v in row.values())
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

    @staticmethod
    def _command(script: str, staged: Path) -> list[str]:
        suffix = Path(script).suffix.lower()
        candidates = {
            ".py": [sys.executable, "-I", "-B", str(staged)],
            ".sh": [shutil.which("bash") or shutil.which("sh"), str(staged)],
            ".js": [shutil.which("node"), str(staged)],
            ".mjs": [shutil.which("node"), str(staged)],
            ".rb": [shutil.which("ruby"), "--disable-gems", str(staged)],
            ".ps1": [shutil.which("pwsh") or shutil.which("powershell"), "-NoProfile", "-NonInteractive", "-File", str(staged)],
        }
        command = candidates.get(suffix)
        if not command or not command[0]:
            raise ProcedureError(f"No interpreter is available for {suffix or 'this script'}")
        return command

    def execute(self, script: str, request: dict[str, Any]) -> dict[str, Any]:
        if not re.fullmatch(SCRIPT, script):
            raise FileNotFoundError("Stored procedure not found")
        arguments = request.get("arguments", [])
        if not isinstance(arguments, list) or len(arguments) > MAX_ARGUMENTS or any(
            not isinstance(value, str) or "\0" in value for value in arguments
        ):
            raise ProcedureError("arguments must be an array of at most 64 strings without NUL")
        if sum(len(value.encode("utf-8")) for value in arguments) > MAX_ARGUMENT_BYTES:
            raise ProcedureError("stored procedure arguments exceed 16 KiB")
        timeout = request.get("timeout_seconds", 30)
        if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT:
            raise ProcedureError("timeout_seconds must be an integer from 1 through 300")
        mode = request.get("mode", "strict")
        if mode not in {"strict", "transfer"}:
            raise ProcedureError("mode must be strict or transfer")
        expected = request.get("source_sha256")
        if not isinstance(expected, str) or not HASH.fullmatch(expected):
            raise ProcedureError("source_sha256 must be 64 lowercase hexadecimal characters")
        if mode == "strict":
            local = self.get(script)
            if local is None:
                raise FileNotFoundError("Stored procedure not found")
            source = local["source"]
            if local["sha256"] != expected:
                raise ProcedureConflict("destination procedure hash does not match the requested source")
        else:
            source = request.get("source")
            if not isinstance(source, str) or len(source.encode("utf-8")) > MAX_TEXT:
                raise ProcedureError("transferred source must be UTF-8 text no larger than 256 KiB")
            if hashlib.sha256(source.encode("utf-8")).hexdigest() != expected:
                raise ProcedureConflict("transferred source hash does not match source_sha256")
        started = time.monotonic()
        runs = self.home / "procedure-runs"
        runs.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="run-", dir=runs) as directory:
            os.chmod(directory, 0o700)
            staged = Path(directory) / script
            staged.write_text(source, encoding="utf-8")
            os.chmod(staged, 0o600)
            command = [*self._command(script, staged), *arguments]
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": directory,
                "TMPDIR": directory,
                "TMP": directory,
                "TEMP": directory,
                "LANG": "C.UTF-8",
            }
            if mode == "strict":
                # Strict mode executes a destination-published procedure, so it may use
                # that controller user's existing CLI profile (for example gh auth).
                # Transfer mode remains isolated because its source came from another
                # backend. Never inherit the general environment or token variables.
                for name in (
                    "HOME",
                    "USERPROFILE",
                    "XDG_CONFIG_HOME",
                    "GH_CONFIG_DIR",
                    "APPDATA",
                    "LOCALAPPDATA",
                ):
                    value = os.environ.get(name)
                    if value:
                        env[name] = value
            stdout_path, stderr_path = Path(directory) / "stdout", Path(directory) / "stderr"
            timed_out = output_limit_exceeded = False
            with stdout_path.open("wb") as stdout_stream, stderr_path.open("wb") as stderr_stream:
                process = subprocess.Popen(
                    command,
                    cwd=directory,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_stream,
                    stderr=stderr_stream,
                    start_new_session=os.name != "nt",
                )
                deadline = time.monotonic() + timeout
                while process.poll() is None:
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    if stdout_path.stat().st_size > MAX_OUTPUT or stderr_path.stat().st_size > MAX_OUTPUT:
                        output_limit_exceeded = True
                        break
                    time.sleep(0.05)
                if process.poll() is None:
                    if os.name != "nt":
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGTERM)
                        try:
                            process.wait(timeout=0.5)
                        except subprocess.TimeoutExpired:
                            with suppress(ProcessLookupError):
                                os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                    process.wait()
                exit_code = None if timed_out else process.returncode
            stdout = stdout_path.read_bytes()
            stderr = stderr_path.read_bytes()
        return {
            "script": script,
            "source_sha256": expected,
            "mode": mode,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "output_limit_exceeded": output_limit_exceeded,
            "stdout": stdout[:MAX_OUTPUT].decode("utf-8", errors="replace"),
            "stderr": stderr[:MAX_OUTPUT].decode("utf-8", errors="replace"),
            "stdout_truncated": len(stdout) > MAX_OUTPUT,
            "stderr_truncated": len(stderr) > MAX_OUTPUT,
            "duration_ms": round((time.monotonic() - started) * 1000),
        }
