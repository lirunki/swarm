"""Append-only deletion of model-visible messages from stopped Pi sessions."""

from __future__ import annotations

import json
import os
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .history_archive import (
    _json_bytes,
    _parse_records,
    _project,
    _source_identity,
    commit_replacement,
)
from .meta_compact import MAX_SOURCE_BYTES, MetaCompactor, digest, read_source
from .models import now
from .store import atomic_write


class SessionDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["first", "last", "ids"]
    count: int | None = Field(default=None, ge=1, le=100_000, strict=True)
    ids: list[str] = Field(default_factory=list, max_length=10_000)
    request_id: UUID = Field(default_factory=uuid4)

    @model_validator(mode="after")
    def valid_selection(self):
        if self.mode in {"first", "last"}:
            if self.count is None or self.ids:
                raise ValueError("first/last deletion requires count and no ids")
        elif self.count is not None or not self.ids:
            raise ValueError("ids deletion requires one or more ids and no count")
        if len(self.ids) != len(set(self.ids)) or any(not item for item in self.ids):
            raise ValueError("message ids must be unique and nonblank")
        return self


def _summary(content, maximum=180):
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(
            str(block.get("text") or block.get("thinking") or block.get("name") or "")
            for block in content
            if isinstance(block, dict)
        )
    else:
        text = json.dumps(content, ensure_ascii=False)
    return " ".join(text.split())[:maximum]


def _session_records(data: bytes, *, allow_abandoned_malformed: bool = True) -> list[dict]:
    """Parse a session while retaining malformed bytes on abandoned branches.

    Pi chooses the active branch from the final record. A truncated record can remain
    in the middle of a session after Pi resumes from its parent and writes a newer,
    valid branch. Such a record is not model-visible, but whole-file JSON parsing
    would otherwise prevent append-only context edits. Never tolerate a malformed
    final record: without a later valid record there is no proof it was abandoned.
    """
    if not allow_abandoned_malformed:
        return _parse_records(data)
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError("session exceeds the 128 MiB history-archive limit")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid Pi JSONL session") from exc
    records: list[dict] = []
    malformed: list[int] = []
    nonempty = [line for line in text.split("\n") if line.strip()]
    for index, line in enumerate(nonempty):
        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            malformed.append(index)
            continue
        if not isinstance(record, dict):
            raise ValueError("invalid Pi JSONL session")
        records.append(record)
    if malformed and (not records or malformed[-1] == len(nonempty) - 1):
        raise ValueError("invalid Pi JSONL session")
    return records


def visible_messages(data: bytes) -> list[dict]:
    _, _, _, _, contributions = _project(_session_records(data))
    result = []
    for item in contributions:
        entry = item["entry"]
        result.append(
            {
                "id": entry["id"],
                "role": item["role"],
                "summary": _summary(item["content"]),
                "bytes": item["bytes"],
            }
        )
    return result


def _tool_groups(data: bytes) -> list[set[str]]:
    _, _, _, _, contributions = _project(_session_records(data))
    groups: list[set[str]] = []
    pending: dict[str, set[str]] = {}
    for item in contributions:
        entry_id, role, content = item["entry"]["id"], item["role"], item["content"]
        if role == "assistant" and isinstance(content, list):
            calls = {
                block.get("id")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "toolCall"
                and isinstance(block.get("id"), str)
            }
            if calls:
                group = {entry_id}
                groups.append(group)
                for call in calls:
                    pending[call] = group
        elif role == "toolResult":
            call = item["entry"].get("message", {}).get("toolCallId")
            if call in pending:
                pending[call].add(entry_id)
    return groups


class SessionEditor:
    def __init__(self, guard: MetaCompactor):
        self.guard = guard
        self.controller = guard.controller
        self.store = guard.store

    def list(self, agent_id: str) -> dict:
        with self.controller.lock:
            agent = self.store.get(agent_id)
            path = self.guard.eligible(agent)
            data = read_source(path)
            records = _session_records(data)
            session_id = str(records[0].get("id", ""))
            if agent.session_id and agent.session_id != session_id:
                raise ValueError("session ID does not match the agent record")
            return {
                "agent_id": str(agent.id),
                "session_id": session_id,
                "messages": visible_messages(data),
            }

    def delete(self, agent_id: str, request: SessionDeleteRequest) -> dict:
        with self.controller.lock:
            agent = self.store.get(agent_id)
            path = self.guard.eligible(agent)
            identity = _source_identity(path)
            data = read_source(path)
            records = _session_records(data)
            session_id = str(records[0].get("id", ""))
            if agent.session_id and agent.session_id != session_id:
                raise ValueError("session ID does not match the agent record")
            messages = visible_messages(data)
            ids = [item["id"] for item in messages]
            if request.mode == "first":
                if request.count > len(ids):
                    raise ValueError("delete count exceeds visible message count")
                selected = set(ids[: request.count])
            elif request.mode == "last":
                if request.count > len(ids):
                    raise ValueError("delete count exceeds visible message count")
                selected = set(ids[-request.count :])
            else:
                selected = set(request.ids)
                unknown = selected.difference(ids)
                if unknown:
                    raise ValueError(
                        "one or more selected messages are not visible in active context"
                    )
            for group in _tool_groups(data):
                if selected.intersection(group):
                    selected.update(group)

            timestamp = now().isoformat()
            parent = records[-1].get("id")
            appended = []
            existing_edits = {
                entry.get("targetId")
                for entry in records
                if entry.get("type") == "context_edit" and entry.get("replacement") is None
            }
            for target in ids:
                if target not in selected or target in existing_edits:
                    continue
                entry = {
                    "type": "context_edit",
                    "id": uuid4().hex[:8],
                    "parentId": parent,
                    "timestamp": timestamp,
                    "targetId": target,
                    "replacement": None,
                }
                appended.append(entry)
                parent = entry["id"]
            if not appended:
                raise ValueError("selection does not contain any deletable visible messages")
            separator = b"" if data.endswith(b"\n") else b"\n"
            replacement = (
                data + separator + b"\n".join(_json_bytes(entry) for entry in appended) + b"\n"
            )
            # Validate the resulting Pi projection, including tool call/result integrity.
            _project(_session_records(replacement))

            backup_dir = path.parent / "session-edit-backups" / session_id
            backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            backup = backup_dir / f"{request.request_id}.jsonl"
            if backup.exists():
                raise ValueError("session edit request ID was already used")
            atomic_write(backup, data)
            os.chmod(backup, 0o600)
            try:
                current = self.store.get(agent_id)
                if current.session_file != agent.session_file or self.controller.processes.alive(
                    current
                ):
                    raise RuntimeError("agent session changed during deletion")
                commit_replacement(path, replacement, identity, digest(data))
            except Exception:
                backup.unlink(missing_ok=True)
                raise
            report = {
                "request_id": str(request.request_id),
                "status": "completed",
                "source": str(path),
                "session_id": session_id,
                "deleted_ids": [item for item in ids if item in selected],
                "deleted_count": len(selected),
                "backup": str(backup),
                "updated_at": timestamp,
            }
            self.store.update(agent_id, {"auto_resume": False, "session_edit": report})
            return report
