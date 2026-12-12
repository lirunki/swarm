import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from swarm.importers.pi_history import PiHistory
from swarm.models import Agent
from swarm.session_edit import SessionDeleteRequest, SessionEditor, visible_messages
from swarm.store import Store


def add(history, role, content, **fields):
    history.add(
        "message",
        message={"role": role, "content": content, "timestamp": history.milliseconds, **fields},
    )
    return history.parent


def make_editor(tmp_path):
    history = PiHistory(str(uuid4()), str(tmp_path), "edit test")
    history.user("first user")
    add(history, "assistant", [{"type": "text", "text": "first answer"}], stopReason="stop")
    history.user("tool user")
    call = "call-1"
    add(
        history,
        "assistant",
        [{"type": "toolCall", "id": call, "name": "read", "arguments": {}}],
        stopReason="toolUse",
    )
    add(
        history,
        "toolResult",
        [{"type": "text", "text": "tool output"}],
        toolCallId=call,
        toolName="read",
        isError=False,
    )
    add(history, "assistant", [{"type": "text", "text": "last answer"}], stopReason="stop")
    path = tmp_path / "session.jsonl"
    path.write_text(history.encode())
    store = Store(tmp_path / "home")
    session_id = json.loads(history.encode().splitlines()[0])["id"]
    agent = Agent(
        name="agent",
        goal="goal",
        folder=str(tmp_path),
        managed=True,
        status="idle",
        auto_resume=False,
        session_id=session_id,
        session_file=str(path),
    )
    store.create(agent)
    controller = SimpleNamespace(
        lock=__import__("threading").RLock(),
        store=store,
        processes=SimpleNamespace(alive=lambda agent: False),
    )

    class Guard:
        def __init__(self):
            self.controller = controller
            self.store = store

        def eligible(self, selected):
            return Path(selected.session_file)

    return SessionEditor(Guard()), agent, path


def test_delete_last_appends_context_edit_and_keeps_backup(tmp_path):
    editor, agent, path = make_editor(tmp_path)
    original = path.read_bytes()
    report = editor.delete(str(agent.id), SessionDeleteRequest(mode="last", count=1))
    assert report["deleted_count"] == 1
    assert Path(report["backup"]).read_bytes() == original
    assert path.read_bytes().startswith(original)
    assert [m["summary"] for m in visible_messages(path.read_bytes())][-1] == "tool output"


def test_delete_arbitrary_tool_message_closes_entire_batch(tmp_path):
    editor, agent, path = make_editor(tmp_path)
    messages = editor.list(str(agent.id))["messages"]
    tool_result = next(item for item in messages if item["role"] == "toolResult")
    report = editor.delete(str(agent.id), SessionDeleteRequest(mode="ids", ids=[tool_result["id"]]))
    assert report["deleted_count"] == 2
    remaining = editor.list(str(agent.id))["messages"]
    assert not any(item["role"] == "toolResult" for item in remaining)
    assert not any(item["role"] == "assistant" and item["summary"] == "read" for item in remaining)


def test_delete_first_validates_count(tmp_path):
    editor, agent, _ = make_editor(tmp_path)
    with pytest.raises(ValueError, match="exceeds"):
        editor.delete(str(agent.id), SessionDeleteRequest(mode="first", count=99))


def test_list_and_delete_preserve_malformed_abandoned_branch(tmp_path):
    editor, agent, path = make_editor(tmp_path)
    records = path.read_text().splitlines()
    active = json.loads(records[-1])
    abandoned = (
        '{"type":"message","id":"broken","parentId":"'
        + active["parentId"]
        + '","message":{"role":"toolResult","content":"truncated'
    )
    path.write_text("\n".join(records[:-1] + [abandoned, records[-1]]) + "\n")
    original = path.read_bytes()

    messages = editor.list(str(agent.id))["messages"]
    assert messages[-1]["summary"] == "last answer"
    report = editor.delete(str(agent.id), SessionDeleteRequest(mode="last", count=1))

    assert report["deleted_count"] == 1
    assert Path(report["backup"]).read_bytes() == original
    assert path.read_bytes().startswith(original)
    assert abandoned.encode() in path.read_bytes()


def test_list_rejects_malformed_final_record(tmp_path):
    editor, agent, path = make_editor(tmp_path)
    path.write_bytes(path.read_bytes() + b'{"type":"message","id":"broken"')

    with pytest.raises(ValueError, match="invalid Pi JSONL session"):
        editor.list(str(agent.id))


def test_list_rejects_later_record_that_depends_on_malformed_parent(tmp_path):
    editor, agent, path = make_editor(tmp_path)
    records = path.read_text().splitlines()
    dependent = json.loads(records[-1])
    dependent["id"] = "dependent"
    dependent["parentId"] = "broken"
    path.write_text(
        "\n".join(
            records
            + [
                '{"type":"message","id":"broken","parentId":"missing",',
                json.dumps(dependent),
            ]
        )
        + "\n"
    )

    with pytest.raises(ValueError, match="broken session parent chain"):
        editor.list(str(agent.id))
