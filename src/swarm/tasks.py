"""Bundled and local task definitions with literal parameter substitution."""

from __future__ import annotations

import fcntl
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from .store import atomic_write

MAX_TASK_BODY = 256 * 1024
MAX_TASK_RENDER = 512 * 1024
MAX_TASK_STORE = 8 * 1024 * 1024
BUNDLED_DIR = Path(__file__).with_name("task-definitions")
TOKEN = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)(?::([^{}\r\n]*))?\}(?!\})")
FIELDS = {"name", "prompt", "folder", "input_files", "cleanup_prompt", "create_folder", "agent_name"}


class TaskNotFound(LookupError):
    pass


class TaskReadOnly(RuntimeError):
    pass


def _text(value: object, field: str, *, nonblank: bool = True) -> str:
    if not isinstance(value, str) or (nonblank and not value.strip()):
        raise ValueError(f"{field} must be a {'nonblank ' if nonblank else ''}string")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError(f"{field} must be valid Unicode") from None
    if "\0" in value:
        raise ValueError(f"{field} must not contain NUL characters")
    return value


def _check_fields(body: dict) -> None:
    if not isinstance(body, dict) or body.keys() - FIELDS:
        raise ValueError("Task must be an object containing only writable fields")


def _json(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _normalize(body: dict) -> dict:
    _check_fields(body)
    files = body.get("input_files", [])
    if not isinstance(files, list):
        raise ValueError("input_files must be an array of path strings")
    cleanup = body.get("cleanup_prompt")
    create_folder = body.get("create_folder", False)
    if not isinstance(create_folder, bool):
        raise ValueError("create_folder must be a boolean")
    task = {
        "name": _text(body.get("name"), "name").strip(),
        "prompt": _text(body.get("prompt", ""), "prompt", nonblank=False),
        "folder": _text(body.get("folder", ""), "folder", nonblank=False),
        "input_files": [_text(path, "input_files entry") for path in files],
        "cleanup_prompt": None
        if cleanup is None
        else _text(cleanup, "cleanup_prompt", nonblank=False),
    }
    if "agent_name" in body:
        task["agent_name"] = _text(body["agent_name"], "agent_name", nonblank=False)
    if create_folder:
        task["create_folder"] = True
    if len(_json(task)) > MAX_TASK_BODY:
        raise ValueError("Task definition is too large")
    _parameters(task)  # Reject conflicts before saving the definition.
    return task


def _template_fields(task: dict) -> Iterator[str]:
    yield task["prompt"]
    yield task["folder"]
    yield from task["input_files"]
    if task.get("agent_name"):
        yield task["agent_name"]
    if task["cleanup_prompt"] is not None:
        yield task["cleanup_prompt"]


def _parameters(task: dict) -> dict[str, str | None]:
    # First appearance determines order; an explicit default applies to every use.
    parameters: dict[str, str | None] = {}
    for text in _template_fields(task):
        for match in TOKEN.finditer(text):
            name, default = match.groups()
            previous = parameters.setdefault(name, default)
            if default is not None:
                if previous is not None and previous != default:
                    raise ValueError(f"Conflicting defaults for parameter: {name}")
                parameters[name] = default
    return parameters


def _public(task_id: str, task: dict, *, read_only: bool = False) -> dict:
    return {
        "id": task_id,
        **task,
        **({"read_only": True} if read_only else {}),
        "parameters": [
            {"name": name, "default": default} for name, default in _parameters(task).items()
        ],
    }


class Tasks:
    """Read bundled definitions alongside the writable per-home registry."""

    def __init__(self, home: Path, *, bundled_dir: Path = BUNDLED_DIR):
        self.path = home / "tasks.json"
        self.lock_path = home / "locks" / "tasks.lock"
        self.bundled_dir = bundled_dir

    def _bundled(self) -> dict[str, dict]:
        tasks = {}
        for path in sorted(self.bundled_dir.glob("*.json")):
            try:
                with path.open("rb") as stream:
                    raw = stream.read(MAX_TASK_BODY + 1)
                if len(raw) > MAX_TASK_BODY:
                    raise ValueError()
                task = json.loads(raw)
                if not isinstance(task, dict):
                    raise ValueError()
                task_id = task.pop("id", None)
                if (
                    not isinstance(task_id, str)
                    or str(UUID(task_id)) != task_id
                    or task_id in tasks
                ):
                    raise ValueError()
                tasks[task_id] = _normalize(task)
            except (OSError, ValueError, RecursionError):
                raise RuntimeError(f"Invalid bundled Task definition: {path.name}") from None
        return tasks

    def _require_writable(self, task_id: str) -> None:
        if task_id in self._bundled():
            raise TaskReadOnly("Bundled Tasks are read-only")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield  # Closing the sidecar releases the lock, including on errors.

    def _read(self) -> dict[str, dict]:
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(MAX_TASK_STORE + 1)
        except FileNotFoundError:
            return {}
        try:
            if len(raw) > MAX_TASK_STORE:
                raise ValueError()
            tasks = json.loads(raw)
            if not isinstance(tasks, dict):
                raise ValueError()
            for task_id, task in tasks.items():
                if str(UUID(task_id)) != task_id:
                    raise ValueError()
                tasks[task_id] = _normalize(task)
            return tasks
        except (ValueError, RecursionError):
            raise RuntimeError("Saved tasks could not be read") from None

    def _save(self, tasks: dict[str, dict]) -> None:
        content = _json(tasks)
        if len(content) > MAX_TASK_STORE:
            raise ValueError("Task registry is full")
        atomic_write(self.path, content)

    @staticmethod
    def _lookup(tasks: dict[str, dict], task_id: str) -> dict:
        try:
            return tasks[task_id]
        except KeyError:
            raise TaskNotFound("Task not found") from None

    def list(self, query: str = "") -> list[dict]:
        query = query.strip().casefold()
        bundled = self._bundled()
        tasks = self._read() | bundled
        return [
            _public(task_id, task, read_only=task_id in bundled)
            for task_id, task in sorted(
                tasks.items(), key=lambda item: (item[1]["name"].casefold(), item[0])
            )
            if not query
            or any(query in text.casefold() for text in (task["name"], *_template_fields(task)))
        ]

    def create(self, body: dict) -> dict:
        task = _normalize(body)
        with self._locked():
            tasks = self._read()
            bundled = self._bundled()
            task_id = str(uuid4())
            while task_id in tasks or task_id in bundled:
                task_id = str(uuid4())
            tasks[task_id] = task
            self._save(tasks)
        return _public(task_id, task)

    def get(self, task_id: str) -> dict:
        bundled = self._bundled()
        if task_id in bundled:
            return _public(task_id, bundled[task_id], read_only=True)
        return _public(task_id, self._lookup(self._read(), task_id))

    def update(self, task_id: str, changes: dict) -> dict:
        self._require_writable(task_id)
        _check_fields(changes)
        with self._locked():
            tasks = self._read()
            task = _normalize(self._lookup(tasks, task_id) | changes)
            tasks[task_id] = task
            self._save(tasks)
        return _public(task_id, task)

    def delete(self, task_id: str) -> None:
        self._require_writable(task_id)
        with self._locked():
            tasks = self._read()
            self._lookup(tasks, task_id)
            del tasks[task_id]
            self._save(tasks)

    def render(self, task_id: str, body: dict) -> dict:
        task = self.get(task_id)
        if (
            not isinstance(body, dict)
            or body.keys() != {"values"}
            or not isinstance(body["values"], dict)
        ):
            raise ValueError("Render request must contain a values object")
        values = body["values"]
        defaults = {param["name"]: param["default"] for param in task["parameters"]}
        if values.keys() - defaults.keys():
            raise ValueError("Render values contain unknown parameters")
        replacements = {}
        for name, default in defaults.items():
            if name in values:
                replacements[name] = _text(values[name], "Parameter value", nonblank=False)
            elif default is not None:
                replacements[name] = default
            else:
                raise ValueError(f"Missing required parameter: {name}")
        sizes = {key: len(value.encode("utf-8")) for key, value in replacements.items()}
        expanded_bytes = 0

        def substitute(match: re.Match[str]) -> str:
            nonlocal expanded_bytes
            key = match[1]
            expanded_bytes += sizes[key]
            if expanded_bytes > MAX_TASK_BODY:
                raise ValueError("Rendered task is too large")
            return replacements[key]

        for field in ("prompt", "folder", "cleanup_prompt", "agent_name"):
            if task.get(field) is not None:
                task[field] = TOKEN.sub(substitute, task[field])
        task["input_files"] = [TOKEN.sub(substitute, path) for path in task["input_files"]]
        if len(_json(task)) > MAX_TASK_RENDER:
            raise ValueError("Rendered task is too large")
        return task
