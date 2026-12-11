"""Bounded, source-owned cross-Swarm family migration transactions.

The source is authoritative for family membership and liveness.  The destination only
accepts a content-addressed package, restores it transactionally, and records a durable
commit receipt.  Source records are removed only after that receipt is observed.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import zipfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .files import MAX_AGENT_FILES, FileIndex, FileReference
from .models import Agent, now
from .products import MAX_PRODUCT_BYTES, open_regular
from .store import MAX_RECORD_BYTES, Store, atomic_write, decode
from .uploads import CHUNK_BYTES

VERSION = 1
MAX_FAMILY = 64
MAX_PACKAGE_BYTES = 512 * 1024 * 1024
MAX_SESSION_BYTES = 128 * 1024 * 1024
MAX_UNTRACKED_FILES = 2048
MAX_METADATA_BYTES = 1024 * 1024
MAX_BACKGROUND_ACTIVITIES = 32
MAX_PROGRESS_MESSAGE = 240
DESTINATION_RESTART_TIMEOUT_SECONDS = 5.0
DESTINATION_RESTART_POLL_SECONDS = 0.05


class FamilyMigrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    destination_node: str = Field(min_length=1, max_length=128)
    destination_authorization: SecretStr = SecretStr("")
    create_worktrees: bool
    destination_folder: str = Field(min_length=1, max_length=4096)


class MigrationBegin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    size: int = Field(ge=1, le=MAX_PACKAGE_BYTES, strict=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    create_worktrees: bool
    destination_folder: str = Field(min_length=1, max_length=4096)


class MigrationChunk(BaseModel):
    model_config = ConfigDict(extra="forbid")
    offset: int = Field(ge=0, strict=True)
    data: str = Field(min_length=1, max_length=4 * ((CHUNK_BYTES + 2) // 3))


def _json(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _rewrite_session_cwd(data: bytes, session_id: str | None, folder: Path) -> bytes:
    if not data:
        raise ValueError("managed agent session is empty")
    header_bytes, separator, remainder = data.partition(b"\n")
    if not separator or len(header_bytes) > 65536:
        raise ValueError("managed agent session header is invalid")
    try:
        header = json.loads(header_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("managed agent session header is invalid") from None
    if not isinstance(header, dict) or header.get("type") != "session":
        raise ValueError("managed agent session header is invalid")
    if not session_id or str(header.get("id", "")) != session_id:
        raise ValueError("managed agent session ID does not match its record")
    header["cwd"] = str(folder)
    return json.dumps(header, ensure_ascii=False, allow_nan=False).encode() + b"\n" + remainder


def _safe_member(name: str) -> str:
    path = PurePosixPath(name)
    if (
        not name
        or "\\" in name
        or path.is_absolute()
        or any(p in {"", ".", ".."} for p in path.parts)
    ):
        raise ValueError("migration package contains an unsafe member path")
    return path.as_posix()


def _read_regular(path: Path, limit: int, label: str) -> bytes:
    try:
        with open_regular(path) as stream:
            before = os.fstat(stream.fileno())
            if before.st_size > limit:
                raise ValueError(f"{label} exceeds its safety limit")
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
    except FileNotFoundError:
        raise ValueError(f"{label} is missing") from None

    def identity(value):
        return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)

    if len(data) > limit or identity(before) != identity(after):
        raise RuntimeError(f"{label} changed while it was captured")
    return data


def expand_family(store: Store, selected_id: str | UUID) -> list[Agent]:
    """Return the complete family parent-first, rejecting corrupt/incomplete graphs."""
    selected = str(UUID(str(selected_id)))
    agents = {str(agent.id): agent for agent in store.scan()}
    if selected not in agents:
        raise FileNotFoundError("agent was not found")
    seen: set[str] = set()
    root = agents[selected]
    while root.parent_id is not None:
        current = str(root.id)
        if current in seen:
            raise ValueError("agent family contains a parent cycle")
        seen.add(current)
        parent = agents.get(str(root.parent_id))
        if parent is None:
            raise ValueError("agent family has a missing parent")
        root = parent
    children: dict[str, list[Agent]] = {}
    for agent in agents.values():
        if agent.parent_id is not None:
            parent = str(agent.parent_id)
            if parent not in agents:
                raise ValueError("agent registry contains an orphaned child")
            children.setdefault(parent, []).append(agent)
    ordered: list[Agent] = []
    visiting: set[str] = set()

    def visit(agent: Agent) -> None:
        key = str(agent.id)
        if key in visiting:
            raise ValueError("agent family contains a cycle")
        if any(str(existing.id) == key for existing in ordered):
            return
        visiting.add(key)
        ordered.append(agent)
        for child in sorted(
            children.get(key, []), key=lambda item: (item.created_at, str(item.id))
        ):
            visit(child)
        visiting.remove(key)

    visit(root)
    if len(ordered) > MAX_FAMILY:
        raise ValueError("agent family exceeds the 64-member migration limit")
    return ordered


class FamilyMigrations:
    def __init__(self, controller):
        self.controller = controller
        self.store: Store = controller.store
        self.root = self.store.home / "family-migrations"
        self.jobs = self.root / "jobs"
        self.incoming = self.root / "incoming"
        self.committed = self.root / "committed"
        self.workspaces = self.root / "workspaces"
        self.lock_path = self.store.locks_dir / "family-migrations.lock"
        self._thread_lock = threading.RLock()
        self.controller.background_activities = self.activities

    @contextmanager
    def _lock(self) -> Iterator[None]:
        with self._thread_lock:
            self.store.locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(
                self.lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600
            )
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("migration lock is not a regular file")
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def _record_path(self, request_id: str | UUID) -> Path:
        return self.jobs / f"{UUID(str(request_id))}.json"

    def _read_record(self, request_id: str | UUID) -> dict[str, Any] | None:
        path = self._record_path(request_id)
        if not path.exists():
            return None
        if path.is_symlink() or path.stat().st_size > MAX_METADATA_BYTES:
            raise ValueError("migration transaction record is invalid")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("request_id") != str(UUID(str(request_id))):
            raise ValueError("migration transaction identity is invalid")
        return value

    def _save_record(self, record: dict[str, Any]) -> None:
        self.jobs.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = _json(record)
        if len(payload) > MAX_METADATA_BYTES:
            raise ValueError("migration transaction metadata exceeds 1 MiB")
        atomic_write(self._record_path(record["request_id"]), payload)

    def get(self, request_id: str | UUID) -> dict[str, Any]:
        with self._lock():
            record = self._read_record(request_id)
            if record is None:
                raise FileNotFoundError("migration request was not found")
            return record

    def activities(self) -> list[dict[str, Any]]:
        """Return a bounded, secret-free projection for state and federation snapshots."""
        with self._lock():
            if not self.jobs.exists():
                return []
            records: list[dict[str, Any]] = []
            for path in self.jobs.glob("*.json"):
                try:
                    record = self._read_record(path.stem)
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
                if record is None:
                    continue
                records.append(
                    {
                        key: record[key]
                        for key in (
                            "request_id",
                            "destination_node",
                            "agent_ids",
                            "status",
                            "stage",
                            "message",
                            "bytes_done",
                            "bytes_total",
                            "error",
                            "created_at",
                            "updated_at",
                        )
                        if key in record
                    }
                )
            records.sort(key=lambda item: (item.get("updated_at", ""), item["request_id"]))
            return records[-MAX_BACKGROUND_ACTIVITIES:]

    def reserve(
        self, selected_id: str | UUID, options: FamilyMigrationRequest
    ) -> tuple[dict[str, Any], bool]:
        """Durably reserve a request before any process or workspace side effect."""
        request_id = str(options.request_id)
        selected = str(UUID(str(selected_id)))
        identity = options.model_dump(mode="json", exclude={"destination_authorization"}) | {
            "selected_id": selected
        }
        payload_hash = _digest(_json(identity))
        with self._lock():
            existing = self._read_record(request_id)
            if existing is not None:
                if existing.get("payload_hash") != payload_hash:
                    raise RuntimeError("request ID already belongs to different migration options")
                return existing, False
            family = expand_family(self.store, selected)
            timestamp = now().isoformat()
            record = {
                "version": VERSION,
                "request_id": request_id,
                "payload_hash": payload_hash,
                "selected_id": selected,
                "destination_node": options.destination_node,
                "agent_ids": [str(a.id) for a in family],
                "status": "queued",
                "stage": "queued",
                "message": "Family migration queued",
                "bytes_done": 0,
                "bytes_total": 0,
                "created_at": timestamp,
                "updated_at": timestamp,
            }
            self._save_record(record)
            return record, True

    def _progress(
        self,
        request_id: str,
        stage: str,
        message: str,
        *,
        bytes_done: int | None = None,
        bytes_total: int | None = None,
        error: str | None = None,
        fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock():
            record = self._read_record(request_id)
            if record is None:
                raise FileNotFoundError("migration request was not found")
            record.update(
                status=stage,
                stage=stage,
                message=str(message)[:MAX_PROGRESS_MESSAGE],
                updated_at=now().isoformat(),
            )
            if bytes_done is not None:
                record["bytes_done"] = max(0, int(bytes_done))
            if bytes_total is not None:
                record["bytes_total"] = max(0, int(bytes_total))
            if error is not None:
                record["error"] = str(error)[:1024]
            else:
                record.pop("error", None)
            if fields:
                record.update(fields)
            self._save_record(record)
            return record

    def _restore_alive(self, alive_ids: list[str]) -> list[str]:
        errors: list[str] = []
        for agent_id in alive_ids:
            try:
                agent = self.store.get(agent_id)
                if not self.controller.processes.alive(agent) and not self.controller.wake(agent_id, ""):
                    errors.append(f"{agent_id}: wake was refused")
            except Exception as exc:
                errors.append(f"{agent_id}: {exc}")
        return errors

    @staticmethod
    def _destination_error(response: dict[str, Any], fallback: str) -> RuntimeError:
        detail = ""
        try:
            body = json.loads(response.get("_body", b"{}"))
            if isinstance(body, dict) and isinstance(body.get("detail"), str):
                detail = body["detail"].strip()
        except (TypeError, ValueError, UnicodeDecodeError):
            pass
        return RuntimeError(detail[:1024] or fallback)

    @staticmethod
    def _git(folder: Path, *args: str, input_data: bytes | None = None) -> bytes:
        return subprocess.run(
            ["git", "-C", str(folder), *args],
            input=input_data,
            capture_output=True,
            check=True,
        ).stdout

    def _workspace_payloads(
        self, family: list[Agent]
    ) -> tuple[list[dict[str, Any]], dict[str, bytes]]:
        payloads: dict[str, bytes] = {}
        records: list[dict[str, Any]] = []
        seen: dict[str, str] = {}
        for agent in family:
            raw = agent.worktree or agent.folder
            folder = Path(raw).expanduser().resolve(strict=True)
            if not (folder / ".git").exists():
                raise ValueError(
                    f"agent {agent.id} uses a non-Git directory; family migration only supports Git workspaces"
                )
            top = Path(self._git(folder, "rev-parse", "--show-toplevel").decode().strip()).resolve()
            key = str(top)
            if key in seen:
                records.append(
                    {
                        "agent_id": str(agent.id),
                        "kind": "git",
                        "workspace_id": seen[key],
                        "original": key,
                    }
                )
                continue
            workspace_id = hashlib.sha256(key.encode()).hexdigest()[:24]
            seen[key] = workspace_id
            head = self._git(top, "rev-parse", "HEAD").decode().strip()
            branch = self._git(top, "branch", "--show-current").decode().strip()
            diff = self._git(top, "diff", "--binary", "HEAD", "--")
            untracked_names = self._git(
                top, "ls-files", "--others", "--exclude-standard", "-z"
            ).split(b"\0")
            names = [name.decode("utf-8") for name in untracked_names if name]
            if len(names) > MAX_UNTRACKED_FILES:
                raise ValueError("workspace exceeds the 2048-untracked-file migration limit")
            with tempfile.TemporaryDirectory() as temporary:
                bundle_path = Path(temporary) / "repository.bundle"
                self._git(top, "bundle", "create", str(bundle_path), "--all")
                bundle = bundle_path.read_bytes()
            payloads[f"workspaces/{workspace_id}/repository.bundle"] = bundle
            payloads[f"workspaces/{workspace_id}/tracked.patch"] = diff
            untracked: list[dict[str, Any]] = []
            for name in names:
                source = (top / name).resolve(strict=True)
                if not source.is_relative_to(top) or source.is_symlink() or not source.is_file():
                    raise ValueError("untracked workspace entry is not a safe regular file")
                data = _read_regular(source, MAX_PRODUCT_BYTES, f"Untracked file {name}")
                member = f"workspaces/{workspace_id}/untracked/{len(untracked)}"
                payloads[member] = data
                untracked.append(
                    {"path": name, "member": member, "sha256": _digest(data), "size": len(data)}
                )
            records.append(
                {
                    "agent_id": str(agent.id),
                    "kind": "git",
                    "workspace_id": workspace_id,
                    "original": key,
                    "head": head,
                    "branch": branch,
                    "patch_sha256": _digest(diff),
                    "bundle_sha256": _digest(bundle),
                    "untracked": untracked,
                }
            )
        return records, payloads

    def _build_package(
        self, family: list[Agent], alive: set[str], request_id: str
    ) -> tuple[Path, int, str]:
        payloads: dict[str, bytes] = {}
        workspace_records, workspace_payloads = self._workspace_payloads(family)
        payloads.update(workspace_payloads)
        agents: list[dict[str, Any]] = []
        for agent in family:
            agent_id = str(agent.id)
            record = self.store.path(agent.id).read_bytes()
            if len(record) > MAX_RECORD_BYTES or decode(record.decode()) != agent:
                raise RuntimeError("agent record changed while migration was captured")
            session = (
                _read_regular(Path(agent.session_file), MAX_SESSION_BYTES, "Session")
                if agent.session_file
                else b""
            )
            payloads[f"agents/{agent_id}/agent.md"] = record
            payloads[f"agents/{agent_id}/session"] = session
            index = self.controller.files.read(agent.id)
            files = []
            if len(index.files) > MAX_AGENT_FILES:
                raise ValueError("agent has too many registered files")
            for ref in index.files:
                data = _read_regular(
                    Path(ref.path), MAX_PRODUCT_BYTES, f"Registered file {ref.filename}"
                )
                member = f"agents/{agent_id}/files/{ref.id}"
                payloads[member] = data
                files.append(
                    ref.model_dump(mode="json") | {"member": member, "sha256": _digest(data)}
                )
            agents.append(
                {
                    "id": agent_id,
                    "parent_id": str(agent.parent_id) if agent.parent_id else None,
                    "was_alive": agent_id in alive,
                    "session_member": f"agents/{agent_id}/session",
                    "files": files,
                }
            )
        total = sum(len(data) for data in payloads.values())
        if total > MAX_PACKAGE_BYTES:
            raise ValueError("migration payload exceeds the 512 MiB limit")
        manifest = {
            "version": VERSION,
            "request_id": request_id,
            "created_at": now().isoformat(),
            "agents": agents,
            "workspaces": workspace_records,
            "members": {
                name: {"size": len(data), "sha256": _digest(data)}
                for name, data in payloads.items()
            },
        }
        payloads["manifest.json"] = _json(manifest)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, name = tempfile.mkstemp(prefix=f"migration-{request_id}-", suffix=".zip", dir=self.root)
        os.close(fd)
        path = Path(name)
        try:
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                for member, data in sorted(payloads.items()):
                    archive.writestr(_safe_member(member), data)
            size = path.stat().st_size
            if size > MAX_PACKAGE_BYTES:
                raise ValueError("migration package exceeds the 512 MiB limit")
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            return path, size, sha
        except Exception:
            path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _destination_root(value: str) -> Path:
        supplied = Path(value).expanduser()
        if not supplied.is_absolute():
            raise ValueError("destination folder must be an absolute path")
        try:
            resolved = supplied.resolve(strict=True)
        except FileNotFoundError:
            raise ValueError("destination folder does not exist") from None
        if supplied != resolved or supplied.is_symlink() or not resolved.is_dir():
            raise ValueError("destination folder must be a real directory without symlinks")
        return resolved

    @staticmethod
    def _workspace_destination(root: Path, workspace: dict[str, Any]) -> Path:
        name = Path(workspace["original"]).name
        if not name or name in {".", ".."}:
            raise ValueError("migration workspace has no safe destination name")
        destination = (root / name).resolve()
        if destination.parent != root or not destination.is_relative_to(root):
            raise ValueError("migration workspace escapes the destination folder")
        return destination

    def begin(self, options: MigrationBegin) -> dict[str, Any]:
        request_id = str(options.request_id)
        destination_root = self._destination_root(options.destination_folder)
        with self._lock():
            existing = self._read_record(request_id)
            expected = {
                "size": options.size,
                "sha256": options.sha256,
                "create_worktrees": options.create_worktrees,
                "destination_folder": str(destination_root),
            }
            if existing is not None:
                if {key: existing.get(key) for key in expected} != expected:
                    raise RuntimeError("request ID already belongs to different migration bytes")
                return {
                    "request_id": request_id,
                    "offset": self._incoming_path(request_id).stat().st_size
                    if self._incoming_path(request_id).exists()
                    else options.size,
                    "status": existing["status"],
                }
            self.incoming.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = self._incoming_path(request_id)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            record = {
                "version": VERSION,
                "request_id": request_id,
                **expected,
                "status": "receiving",
                "updated_at": now().isoformat(),
            }
            self._save_record(record)
            return {
                "request_id": request_id,
                "offset": 0,
                "status": "receiving",
                "chunk_bytes": CHUNK_BYTES,
            }

    def _incoming_path(self, request_id: str | UUID) -> Path:
        return self.incoming / f"{UUID(str(request_id))}.zip"

    def chunk(self, request_id: str | UUID, chunk: MigrationChunk) -> dict[str, Any]:
        data = base64.b64decode(chunk.data, validate=True)
        if not data or len(data) > CHUNK_BYTES:
            raise ValueError("invalid migration chunk size")
        selected = str(UUID(str(request_id)))
        with self._lock():
            record = self._read_record(selected)
            if record is None or record.get("status") != "receiving":
                raise RuntimeError("migration is not receiving data")
            path = self._incoming_path(selected)
            size = path.stat().st_size
            if chunk.offset < size and chunk.offset + len(data) <= size:
                with path.open("rb") as stream:
                    stream.seek(chunk.offset)
                    if stream.read(len(data)) == data:
                        return {"offset": size}
            if chunk.offset != size or size + len(data) > record["size"]:
                raise RuntimeError("migration chunk offset or size mismatch")
            with path.open("ab") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            return {"offset": size + len(data)}

    def _verify_package(
        self, path: Path, record: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, bytes]]:
        if (
            path.stat().st_size != record["size"]
            or hashlib.sha256(path.read_bytes()).hexdigest() != record["sha256"]
        ):
            raise ValueError("migration package size or checksum is invalid")
        with zipfile.ZipFile(path, "r") as archive:
            infos = archive.infolist()
            names = [_safe_member(info.filename) for info in infos]
            if len(names) != len(set(names)) or "manifest.json" not in names:
                raise ValueError("migration package has duplicate or missing members")
            values = {name: archive.read(name) for name in names}
        manifest = json.loads(values["manifest.json"])
        if manifest.get("version") != VERSION or manifest.get("request_id") != record["request_id"]:
            raise ValueError("migration manifest identity is invalid")
        descriptors = manifest.get("members")
        if not isinstance(descriptors, dict) or set(descriptors) != set(values) - {"manifest.json"}:
            raise ValueError("migration manifest does not cover every payload")
        for name, descriptor in descriptors.items():
            data = values[name]
            if descriptor != {"size": len(data), "sha256": _digest(data)}:
                raise ValueError("migration package member checksum is invalid")
        return manifest, values

    def commit(self, request_id: str | UUID) -> dict[str, Any]:
        selected = str(UUID(str(request_id)))
        with self._lock():
            record = self._read_record(selected)
            if record is None:
                raise FileNotFoundError("migration request was not found")
            if record.get("status") == "committed":
                return record["result"]
            if record.get("status") != "receiving":
                raise RuntimeError("migration is not in a committable state")
            manifest, payloads = self._verify_package(self._incoming_path(selected), record)
            family_ids = [item["id"] for item in manifest["agents"]]
            if len(family_ids) > MAX_FAMILY or len(family_ids) != len(set(family_ids)):
                raise ValueError("migration family identities are invalid")
            if any(self.store.path(agent_id).exists() for agent_id in family_ids):
                raise RuntimeError("destination already contains a family member")
            destination_root = self._destination_root(record["destination_folder"])
            create_worktrees = record["create_worktrees"]
            stage = self.root / f"restore-{selected}.tmp"
            shutil.rmtree(stage, ignore_errors=True)
            stage.mkdir(parents=True, mode=0o700)
            created_workspaces: list[Path] = []
            modified_workspaces: list[tuple[Path, bytes, list[Path]]] = []
            created_records: list[str] = []
            created_sessions: list[Path] = []
            created_file_roots: list[Path] = []
            try:
                workspace_paths: dict[str, Path] = {}
                claimed_paths: set[Path] = set()
                for workspace in manifest["workspaces"]:
                    if workspace["kind"] != "git" or workspace["workspace_id"] in workspace_paths:
                        continue
                    workspace_id = workspace["workspace_id"]
                    destination = self._workspace_destination(destination_root, workspace)
                    if destination in claimed_paths:
                        raise ValueError("migration workspaces have colliding destination names")
                    claimed_paths.add(destination)
                    patch = payloads[f"workspaces/{workspace_id}/tracked.patch"]
                    if create_worktrees:
                        if destination.exists():
                            raise RuntimeError("destination workspace already exists")
                        bundle_path = stage / f"{workspace_id}.bundle"
                        bundle_path.write_bytes(
                            payloads[f"workspaces/{workspace_id}/repository.bundle"]
                        )
                        subprocess.run(
                            ["git", "clone", str(bundle_path), str(destination)],
                            check=True,
                            capture_output=True,
                        )
                        created_workspaces.append(destination)
                        checkout = ["git", "-C", str(destination), "checkout"]
                        if workspace["branch"]:
                            checkout.extend(["-B", workspace["branch"], workspace["head"]])
                        else:
                            checkout.extend(["--detach", workspace["head"]])
                        subprocess.run(checkout, check=True, capture_output=True)
                    else:
                        if (
                            not destination.exists()
                            or destination.is_symlink()
                            or not destination.is_dir()
                            or destination.resolve(strict=True) != destination
                        ):
                            raise RuntimeError("compatible destination workspace does not exist")
                        head = self._git(destination, "rev-parse", "HEAD").decode().strip()
                        status = self._git(destination, "status", "--porcelain", "--untracked-files=all")
                        if head != workspace["head"] or status:
                            raise RuntimeError("destination workspace is not at the transferred clean HEAD")
                        if patch:
                            subprocess.run(
                                ["git", "-C", str(destination), "apply", "--check", "--binary", "-"],
                                input=patch,
                                check=True,
                                capture_output=True,
                            )
                    if patch:
                        subprocess.run(
                            ["git", "-C", str(destination), "apply", "--binary", "-"],
                            input=patch,
                            check=True,
                            capture_output=True,
                        )
                    created_untracked: list[Path] = []
                    for item in workspace["untracked"]:
                        target = (destination / item["path"]).resolve()
                        if not target.is_relative_to(destination.resolve()):
                            raise ValueError("untracked file escapes destination workspace")
                        if target.exists():
                            raise RuntimeError("destination workspace already contains transferred file")
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(payloads[item["member"]])
                        created_untracked.append(target)
                    if not create_worktrees:
                        modified_workspaces.append((destination, patch, created_untracked))
                    workspace_paths[workspace_id] = destination
                workspace_by_agent = {item["agent_id"]: item for item in manifest["workspaces"]}
                restored: list[Agent] = []
                for item in manifest["agents"]:  # source manifest is parent-first
                    agent_id = item["id"]
                    agent = decode(payloads[f"agents/{agent_id}/agent.md"].decode())
                    if (
                        str(agent.id) != agent_id
                        or (str(agent.parent_id) if agent.parent_id else None) != item["parent_id"]
                    ):
                        raise ValueError("agent record does not match migration family graph")
                    if agent.parent_id and str(agent.parent_id) not in created_records:
                        raise ValueError("migration family is not ordered parent-first")
                    workspace = workspace_by_agent[agent_id]
                    if workspace["kind"] != "git":
                        raise ValueError("family migration only supports Git workspaces")
                    folder = workspace_paths[workspace["workspace_id"]]
                    branch = self._git(folder, "branch", "--show-current").decode().strip()
                    common = Path(
                        self._git(
                            folder,
                            "rev-parse",
                            "--path-format=absolute",
                            "--git-common-dir",
                        )
                        .decode()
                        .strip()
                    ).resolve()
                    repository = common.parent if common.name == ".git" else common
                    session_path = self.store.sessions_dir / f"migrated-{agent_id}.jsonl"
                    if session_path.exists() or session_path.is_symlink():
                        raise RuntimeError("destination session file already exists")
                    session = _rewrite_session_cwd(
                        payloads[item["session_member"]], agent.session_id, folder
                    )
                    atomic_write(session_path, session)
                    created_sessions.append(session_path)
                    data = agent.model_dump()
                    data.update(
                        folder=str(folder),
                        worktree=str(folder),
                        repository=str(repository),
                        branch=branch,
                        spawn_workspace=str(folder),
                        spawn_branch=branch,
                        spawn_git_common=str(common),
                        session_file=str(session_path),
                        pid=None,
                        auto_resume=False,
                    )
                    restored_agent = Agent.model_validate(data)
                    self.store.create(restored_agent)
                    created_records.append(agent_id)
                    refs = []
                    file_root = self.store.home / "files" / "migrated" / selected / agent_id
                    if item["files"]:
                        created_file_roots.append(file_root)
                    for raw in item["files"]:
                        target = file_root / str(raw["id"]) / raw["filename"]
                        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        target.write_bytes(payloads[raw["member"]])
                        fields = {
                            key: value
                            for key, value in raw.items()
                            if key not in {"member", "sha256", "path"}
                        }
                        refs.append(
                            FileReference.model_validate(
                                fields | {"path": str(target), "uploaded": True}
                            )
                        )
                    if refs:
                        self.controller.files.write(agent_id, FileIndex(revision=1, files=refs))
                    restored.append(restored_agent)
                restarted = [item["id"] for item in manifest["agents"] if item["was_alive"]]
                restart_pending = set(restarted)
                for agent_id in restarted:
                    self.controller.wake(agent_id, "")
                deadline = time.monotonic() + DESTINATION_RESTART_TIMEOUT_SECONDS
                while restart_pending:
                    for agent_id in tuple(restart_pending):
                        current = self.store.get(agent_id)
                        if current.last_error:
                            raise RuntimeError(
                                f"destination could not restart previously alive agent {agent_id}: "
                                f"{current.last_error}"
                            )
                        if self.controller.processes.alive(current):
                            restart_pending.remove(agent_id)
                    if not restart_pending:
                        break
                    if time.monotonic() >= deadline:
                        missing = ", ".join(sorted(restart_pending))
                        raise RuntimeError(
                            "destination could not restart previously alive agents before the "
                            f"deadline: {missing}"
                        )
                    time.sleep(DESTINATION_RESTART_POLL_SECONDS)
                result = {
                    "request_id": selected,
                    "status": "committed",
                    "agent_ids": family_ids,
                    "restarted": restarted,
                    "committed_at": now().isoformat(),
                }
                record.update(status="committed", result=result, updated_at=now().isoformat())
                self._save_record(record)
                self.committed.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.replace(self._incoming_path(selected), self.committed / f"{selected}.zip")
                return result
            except Exception:
                for agent_id in reversed(created_records):
                    try:
                        self.controller.stop(agent_id)
                    except Exception:
                        pass
                    try:
                        self.store.remove(agent_id)
                    except Exception:
                        pass
                    self.controller.files.forget(agent_id)
                for path in reversed(created_sessions):
                    path.unlink(missing_ok=True)
                for path in reversed(created_file_roots):
                    shutil.rmtree(path, ignore_errors=True)
                for path, patch, untracked in reversed(modified_workspaces):
                    for target in reversed(untracked):
                        target.unlink(missing_ok=True)
                    if patch:
                        subprocess.run(
                            ["git", "-C", str(path), "apply", "--reverse", "--binary", "-"],
                            input=patch,
                            check=False,
                            capture_output=True,
                        )
                for path in reversed(created_workspaces):
                    shutil.rmtree(path, ignore_errors=True)
                raise
            finally:
                shutil.rmtree(stage, ignore_errors=True)

    def _cleanup_committed(self, request_id: str) -> dict[str, Any]:
        """Idempotently finish source cleanup after a durable destination receipt."""
        with self._lock():
            record = self._read_record(request_id)
            if record is None:
                raise FileNotFoundError("migration request was not found")
            if not record.get("destination_committed") or not isinstance(
                record.get("destination"), dict
            ):
                raise RuntimeError("migration has no durable destination commit receipt")
            family_ids = list(record["agent_ids"])
            remaining = list(record.get("cleanup_remaining", reversed(family_ids)))

        try:
            for agent_id in list(remaining):
                try:
                    current = self.store.get(agent_id)
                except FileNotFoundError:
                    current = None
                if current is not None:
                    if self.controller.processes.alive(current):
                        raise RuntimeError("source agent became alive after destination commit")
                    self.controller.files.forget(agent_id)
                    self.store.remove(agent_id)
                remaining.remove(agent_id)
                with self._lock():
                    record = self._read_record(request_id) or record
                    record.update(
                        status="cleaning_source",
                        stage="cleaning_source",
                        message=(
                            f"Removed {len(family_ids) - len(remaining)} of "
                            f"{len(family_ids)} source records"
                        ),
                        cleanup_remaining=remaining,
                        cleanup_removed=[
                            candidate for candidate in family_ids if candidate not in remaining
                        ],
                        updated_at=now().isoformat(),
                    )
                    record.pop("error", None)
                    self._save_record(record)

            result = {
                "request_id": request_id,
                "status": "completed",
                "destination": record["destination"],
                "removed_from_source": family_ids,
            }
            with self._lock():
                record = self._read_record(request_id) or record
                record.update(
                    status="completed",
                    stage="completed",
                    message="Family migration completed",
                    cleanup_remaining=[],
                    cleanup_removed=family_ids,
                    result=result,
                    updated_at=now().isoformat(),
                )
                record.pop("error", None)
                self._save_record(record)
            self.controller.refresh()
            return result
        except Exception as exc:
            with self._lock():
                record = self._read_record(request_id) or record
                record.update(
                    status="cleanup_pending",
                    stage="cleanup_pending",
                    message="Destination committed; source cleanup will resume at startup",
                    cleanup_remaining=remaining,
                    cleanup_removed=[
                        candidate for candidate in family_ids if candidate not in remaining
                    ],
                    error=str(exc)[:1024],
                    updated_at=now().isoformat(),
                )
                self._save_record(record)
            raise

    def recover(self) -> None:
        """Resolve interrupted source jobs and resume durable committed cleanup."""
        with self._lock():
            records = []
            if self.jobs.exists():
                for path in self.jobs.glob("*.json"):
                    try:
                        record = self._read_record(path.stem)
                    except (OSError, ValueError, json.JSONDecodeError):
                        continue
                    if record and "agent_ids" in record:
                        records.append(record)
        changed = False
        for record in records:
            request_id = record["request_id"]
            stage = record.get("stage", record.get("status"))
            if stage in {"completed", "failed", "interrupted", "outcome_unknown"}:
                continue
            if record.get("destination_committed"):
                try:
                    self._cleanup_committed(request_id)
                except Exception:
                    # _cleanup_committed durably records cleanup_pending for the next startup.
                    pass
                changed = True
                continue
            if record.get("commit_may_have_been_sent"):
                self._progress(
                    request_id,
                    "outcome_unknown",
                    "Migration was interrupted after destination commit may have been sent; source family remains stopped",
                    error="controller restarted while destination outcome was uncertain",
                    fields={"destination_committed": False},
                )
            else:
                restore_errors = self._restore_alive(record.get("alive_ids", []))
                message = "Migration interrupted by controller restart"
                error = "controller restarted before destination commit was sent"
                if restore_errors:
                    message += "; some source agents could not be restored"
                    error += "; " + "; ".join(restore_errors)
                self._progress(
                    request_id,
                    "interrupted",
                    message,
                    error=error,
                    fields={"destination_committed": False},
                )
            changed = True
        if changed:
            self.controller.refresh()

    async def migrate(
        self,
        selected_id: str | UUID,
        options: FamilyMigrationRequest,
        federation,
        authorization: str = "",
        notify: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        record, created = await asyncio.to_thread(self.reserve, selected_id, options)
        if not created:
            if record.get("status") == "completed":
                return record["result"]
            raise RuntimeError("migration request is already in progress or requires inspection")
        return await self.run(options, federation, authorization, notify)

    async def run(
        self,
        options: FamilyMigrationRequest,
        federation,
        authorization: str = "",
        notify: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Execute a durably queued migration without blocking the event loop."""
        request_id = str(options.request_id)
        destination_authorization = (
            options.destination_authorization.get_secret_value() or authorization
        )
        record = await asyncio.to_thread(self.get, request_id)
        family_ids = list(record["agent_ids"])
        family = [await asyncio.to_thread(self.store.get, agent_id) for agent_id in family_ids]
        alive = {
            str(agent.id)
            for agent in family
            if await asyncio.to_thread(self.controller.processes.alive, agent)
        }
        stopped: list[str] = []
        package: Path | None = None
        committed = False
        commit_may_have_been_sent = False

        async def progress(stage: str, message: str, **fields: Any) -> None:
            await asyncio.to_thread(self._progress, request_id, stage, message, **fields)
            if notify is not None:
                await notify()

        try:
            await progress(
                "stopping",
                "Stopping source family",
                fields={
                    "alive_ids": [agent_id for agent_id in family_ids if agent_id in alive],
                    "commit_may_have_been_sent": False,
                    "destination_committed": False,
                },
            )
            for agent in reversed(family):
                agent_id = str(agent.id)
                if agent_id in alive:
                    await asyncio.to_thread(self.controller.stop, agent_id)
                    stopped.append(agent_id)

            await progress("packaging", "Packaging family state")
            package, size, sha = await asyncio.to_thread(
                lambda: self._build_package(
                    [self.store.get(agent_id) for agent_id in family_ids], alive, request_id
                )
            )
            await progress(
                "transferring",
                "Transferring migration package",
                bytes_done=0,
                bytes_total=size,
            )
            begin = MigrationBegin(
                request_id=options.request_id,
                size=size,
                sha256=sha,
                create_worktrees=options.create_worktrees,
                destination_folder=options.destination_folder,
            )
            response = await federation.request(
                options.destination_node,
                "POST",
                "/api/family-migrations/incoming",
                "",
                _json(begin.model_dump(mode="json")),
                destination_authorization,
            )
            if int(response.get("status", 500)) not in {200, 201}:
                raise self._destination_error(response, "destination refused migration package")
            offset = int(json.loads(response["_body"])["offset"])
            last_notice = asyncio.get_running_loop().time()
            with package.open("rb") as stream:
                stream.seek(offset)
                while block := await asyncio.to_thread(stream.read, CHUNK_BYTES):
                    body = _json({"offset": offset, "data": base64.b64encode(block).decode()})
                    response = await federation.request(
                        options.destination_node,
                        "POST",
                        f"/api/family-migrations/incoming/{request_id}/chunks",
                        "",
                        body,
                        destination_authorization,
                    )
                    if int(response.get("status", 500)) != 200:
                        raise self._destination_error(
                            response, "destination rejected migration chunk"
                        )
                    offset = int(json.loads(response["_body"])["offset"])
                    current = asyncio.get_running_loop().time()
                    should_notify = offset >= size or current - last_notice >= 0.5
                    await asyncio.to_thread(
                        self._progress,
                        request_id,
                        "transferring",
                        f"Transferred {offset} of {size} bytes",
                        bytes_done=offset,
                        bytes_total=size,
                    )
                    if should_notify and notify is not None:
                        await notify()
                        last_notice = current

            await progress(
                "committing",
                "Committing family on destination",
                bytes_done=size,
                bytes_total=size,
                fields={"commit_may_have_been_sent": True},
            )
            commit_may_have_been_sent = True
            commit_error: RuntimeError | None = None
            try:
                response = await federation.request(
                    options.destination_node,
                    "POST",
                    f"/api/family-migrations/incoming/{request_id}/commit",
                    "",
                    b"",
                    destination_authorization,
                )
                if int(response.get("status", 500)) == 200:
                    destination = json.loads(response["_body"])
                else:
                    commit_error = self._destination_error(
                        response, "destination did not commit migration"
                    )
                    destination = None
            except Exception:
                destination = None
            if destination is None:
                try:
                    status_response = await federation.request(
                        options.destination_node,
                        "GET",
                        f"/api/family-migrations/{request_id}",
                        "",
                        b"",
                        destination_authorization,
                    )
                    status_record = (
                        json.loads(status_response["_body"])
                        if int(status_response.get("status", 500)) == 200
                        else None
                    )
                except Exception:
                    status_record = None
                if status_record and status_record.get("status") == "committed":
                    destination = status_record.get("result")
                elif status_record and status_record.get("status") == "receiving":
                    commit_may_have_been_sent = False
                    await asyncio.to_thread(
                        self._progress,
                        request_id,
                        "committing",
                        "Destination confirmed commit was not applied",
                        fields={"commit_may_have_been_sent": False},
                    )
                    raise commit_error or RuntimeError("destination did not commit migration")
                else:
                    await progress(
                        "outcome_unknown",
                        "Destination commit outcome is unknown; source family remains stopped",
                    )
                    raise RuntimeError(
                        "destination commit outcome is unknown; source family remains stopped"
                    )
            if destination.get("status") != "committed" or destination.get("agent_ids") != family_ids:
                raise RuntimeError("destination commit receipt does not match the complete family")
            committed = True
            with self._lock():
                record = self._read_record(request_id) or record
                record.update(
                    status="cleaning_source",
                    stage="cleaning_source",
                    message="Removing committed source family",
                    destination=destination,
                    destination_committed=True,
                    cleanup_remaining=list(reversed(family_ids)),
                    cleanup_removed=[],
                    updated_at=now().isoformat(),
                )
                record.pop("error", None)
                self._save_record(record)
            if notify is not None:
                await notify()

            result = await asyncio.to_thread(self._cleanup_committed, request_id)
            if notify is not None:
                await notify()
            return result
        except BaseException as exc:
            current = await asyncio.to_thread(self.get, request_id)
            outcome_unknown = current.get("stage") == "outcome_unknown"
            cancelled = isinstance(exc, asyncio.CancelledError)
            restore_errors: list[str] = []
            if not committed and not commit_may_have_been_sent:
                restore_errors = await asyncio.to_thread(
                    self._restore_alive, list(current.get("alive_ids", []))
                )
            if not outcome_unknown and not committed:
                if commit_may_have_been_sent:
                    await asyncio.to_thread(
                        self._progress,
                        request_id,
                        "outcome_unknown",
                        "Destination commit outcome is unknown; source family remains stopped",
                        error="migration task was interrupted after commit may have been sent"
                        if cancelled
                        else str(exc),
                        fields={"destination_committed": False},
                    )
                else:
                    stage = "interrupted" if cancelled else "failed"
                    message = "Family migration interrupted" if cancelled else "Family migration failed"
                    error = "migration task was cancelled" if cancelled else str(exc)
                    if restore_errors:
                        message += "; some source agents could not be restored"
                        error += "; " + "; ".join(restore_errors)
                    await asyncio.to_thread(
                        self._progress,
                        request_id,
                        stage,
                        message,
                        error=error,
                        fields={"destination_committed": False},
                    )
            if notify is not None:
                await notify()
            raise
        finally:
            if package is not None:
                await asyncio.to_thread(package.unlink, missing_ok=True)
