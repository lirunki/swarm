"""Cleanup is explicit, turn-bound, and must fail closed before record removal."""

import json
from uuid import uuid4
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from test_agent_archives import setup_archive, wait_job
from test_agent_archives_api import login, setup_app

from swarm.agent_archives import ArchiveRequest
from swarm.messaging import prepare_bridge
from swarm.models import CreateAgent, Status, now
from swarm.store import atomic_write

PROMPT = "Remove the temporary checkout.\nKeep the session history."


@pytest.fixture
def worker(tmp_path, monkeypatch):
    app, agent, source = setup_archive(tmp_path, monkeypatch)
    controller = app.state.controller
    agent = controller.store.update(agent.id, {"cleanup_prompt": PROMPT})
    return app, controller, agent, source


@pytest.mark.parametrize("setup_state", ["failed", "cancelled"])
def test_forget_terminal_setup_without_session_skips_cleanup(worker, setup_state):
    app, controller, agent, source = worker
    source.unlink()
    controller.store.update(agent.id, {"spawn_state": setup_state})
    with TestClient(app) as client:
        result = client.delete(f"/api/agents/{agent.id}")
    assert result.status_code == 200
    assert result.json()["cleanup"] == {"status": "skipped", "reason": "no_pi_session"}
    assert not controller.store.path(agent.id).exists()


def test_forget_terminal_setup_with_session_keeps_record(worker):
    app, controller, agent, source = worker
    controller.store.update(agent.id, {"spawn_state": "failed"})
    with TestClient(app) as client:
        result = client.delete(f"/api/agents/{agent.id}")
    assert result.status_code == 409
    assert source.exists() and controller.store.path(agent.id).exists()


def bridge(worker, monkeypatch, states, *, exit_on_end=True):
    """Emulate a bound native process and issue its acks on backend poll boundaries."""
    _, controller, agent, _ = worker
    alive = False
    instance = str(uuid4())
    launches = []

    def launch(current, initial_prompt):
        nonlocal alive
        assert initial_prompt is None
        launches.append(current.id)
        directory, epoch = prepare_bridge(controller.store, current)
        atomic_write(
            directory / "heartbeat.json",
            json.dumps(
                {
                    "epoch": epoch,
                    "session_id": current.session_id,
                    "instance": instance,
                    "updated_at": now().isoformat(),
                    "protocol": 1,
                    "capabilities": {"cleanup_prompt": True},
                }
            ),
        )
        alive = True
        return 4242

    phases = iter(states)
    seen = []

    def poll(_interval):
        nonlocal alive
        directory = controller.messages.control(agent.id)
        request = json.loads((directory / "lifecycle.json").read_text())
        assert request["action"] == "cleanup" and request["prompt"] == PROMPT
        assert request["instance"] == instance
        current = controller.store.get(agent.id)
        assert current.cleanup["status"] == "running"
        assert not current.auto_resume and current.wake_at is None
        with pytest.raises(RuntimeError, match="Cleanup is running"):
            controller.forget(str(agent.id))
        state = next(phases, None)
        if state is None:
            assert not exit_on_end
            return
        seen.append(state)
        ack = request | {"state": state}
        if state == "unbound_completion":
            ack.update(state="cleanup_completed", instance=str(uuid4()))
        atomic_write(directory / "lifecycle-ack.json", json.dumps(ack))
        if len(seen) == len(states) and exit_on_end:
            alive = False

    monkeypatch.setattr(controller.processes, "alive", lambda _agent: alive)
    monkeypatch.setattr(controller.processes, "launch", launch)
    monkeypatch.setattr("swarm.messaging.sleep", poll)
    return launches, seen


def test_create_api_persists_cleanup_prompt_without_running_it(worker):
    app, controller, _, source = worker
    with TestClient(app) as client:
        args = {"name": "worker", "goal": "do work", "folder": str(source.parent)}
        result = client.post("/api/agents", json=args | {"cleanup_prompt": PROMPT})
        assert result.status_code == 201, result.text
        agent = controller.store.get(result.json()["id"])
        assert agent.cleanup_prompt == PROMPT
        assert agent.cleanup is None
        assert (
            client.post("/api/agents", json=args | {"cleanup_prompt": "bad\0"}).status_code == 422
        )
        assert (
            client.post("/api/agents", json=args | {"cleanup_prompt": "x" * 32001}).status_code
            == 422
        )
        assert CreateAgent(**args, cleanup_prompt=" \n\t ").cleanup_prompt is None


def test_forget_api_waits_for_matching_completion_and_exit(worker, monkeypatch):
    app, controller, agent, source = worker
    phases = ["cleanup_started", "unbound_completion", "cleanup_completed", "cleanup_completed"]
    launches, seen = bridge(worker, monkeypatch, phases)
    with TestClient(app) as client:
        result = client.delete(f"/api/agents/{agent.id}")
    assert result.status_code == 200, result.text
    assert result.json()["cleanup"]["status"] == "completed"
    assert launches == [agent.id] and seen == phases
    assert not controller.store.path(agent.id).exists()
    assert source.exists()


@pytest.mark.parametrize("ack", ["cleanup_started", "cleanup_failed", "unbound_completion"])
def test_forget_preserves_record_without_confirmed_cleanup(worker, monkeypatch, ack):
    _, controller, agent, source = worker
    bridge(worker, monkeypatch, [ack])
    with pytest.raises(RuntimeError, match="Cleanup failed"):
        controller.forget(str(agent.id))
    kept = controller.store.get(agent.id)
    assert kept.cleanup["status"] == "failed"
    assert not kept.auto_resume and kept.cleanup_prompt == PROMPT and source.exists()
    assert not (controller.messages.control(agent.id) / "lifecycle.json").exists()


def test_completed_ack_without_shutdown_times_out_and_keeps_record(worker, monkeypatch):
    _, controller, agent, source = worker
    bridge(worker, monkeypatch, ["cleanup_completed"], exit_on_end=False)
    moments = iter([0, 0, 1, 301])
    monkeypatch.setattr("swarm.messaging.monotonic", lambda: next(moments))
    with pytest.raises(RuntimeError, match="Timed out"):
        controller.forget(str(agent.id))
    assert source.exists() and controller.store.get(agent.id).cleanup["status"] == "failed"


@pytest.mark.parametrize("archive", [False, True])
def test_operator_can_clear_failed_cleanup_and_remove_without_retry(worker, monkeypatch, archive):
    app, controller, agent, source = worker
    launches, _ = bridge(worker, monkeypatch, ["cleanup_failed"])
    path = f"/api/agents/{agent.id}"
    with TestClient(app) as client:
        failed = client.delete(path)
        assert failed.status_code == 409, failed.text
        kept = controller.store.get(agent.id)
        assert kept.cleanup["status"] == "failed"
        edited = client.patch(path, json={"name": "renamed"})
        assert edited.status_code == 200 and edited.json()["cleanup_prompt"] == PROMPT
        assert client.patch(path, json={"cleanup_prompt": "replacement"}).status_code == 422
        cleared = client.patch(path, json={"cleanup_prompt": None})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["cleanup_prompt"] is None
        assert cleared.json()["cleanup"] == kept.cleanup
        assert cleared.json()["last_error"] == kept.last_error
        if archive:
            request_id = str(uuid4())
            result = client.post(path + "/archive-and-forget", json={"request_id": request_id})
            assert result.status_code == 202, result.text
            assert "cleanup" not in result.json()
            job = wait_job(app.state.agent_archives, request_id)
            assert job["status"] == "completed" and "cleanup" not in job
            assert not controller.store.path(agent.id).exists()
        else:
            result = client.delete(path)
            assert result.status_code == 200, result.text
            assert "cleanup" not in result.json()
            assert not controller.store.path(agent.id).exists()
    assert launches == [agent.id] and source.exists()


@pytest.mark.parametrize(
    "fields,alive,detail",
    [
        ({"cleanup": {"status": "running"}}, False, "Cleanup is running"),
        ({"cleanup": {"status": "failed"}}, True, "Stop the agent"),
        ({"status": Status.running}, False, "Stop the agent"),
        ({"stop_pending": True}, False, "Stop the agent"),
    ],
)
def test_operator_cannot_clear_cleanup_while_agent_or_cleanup_is_running(
    worker, monkeypatch, fields, alive, detail
):
    app, controller, agent, _ = worker
    monkeypatch.setattr(controller, "tick", lambda: False)
    with TestClient(app) as client:
        monkeypatch.setattr(controller.processes, "alive", lambda _agent: alive)
        with controller.lock:
            controller.store.update(agent.id, fields)
        result = client.patch(
            f"/api/agents/{agent.id}", json={"cleanup_prompt": None, "status": "idle"}
        )
        assert result.status_code == 409, result.text
        assert detail in result.json()["detail"]
        assert controller.store.get(agent.id).cleanup_prompt == PROMPT


def test_cleanup_clear_requires_operator_when_auth_is_enabled(tmp_path, monkeypatch):
    app, agent = setup_app(tmp_path, monkeypatch)
    app.state.controller.store.update(agent.id, {"cleanup_prompt": PROMPT})
    with TestClient(app, client=("127.0.0.1", 10000)) as client:
        path = f"/api/agents/{agent.id}"
        payload = {"cleanup_prompt": None}
        service = {"Authorization": "Bearer " + app.state.access.service_token}
        assert client.patch(path, json=payload).status_code == 401
        assert client.patch(path, json=payload, headers=service).status_code == 403
        assert client.patch(path, json=payload, headers=login(client)).status_code == 200


def test_stop_never_runs_the_cleanup_prompt(worker, monkeypatch):
    _, controller, agent, _ = worker
    stopped = []
    monkeypatch.setattr(controller.processes, "stop", lambda current: stopped.append(current.id))
    result = controller.stop(str(agent.id))
    assert stopped == [agent.id]
    assert result.cleanup_prompt == PROMPT and result.cleanup is None
    assert not (controller.messages.control(agent.id) / "lifecycle.json").exists()


def test_interrupted_cleanup_is_not_replayed_or_forgotten(worker):
    _, controller, agent, _ = worker
    control, _ = prepare_bridge(controller.store, agent)
    cleanup_id = str(uuid4())
    controller.store.update(agent.id, {"cleanup": {"id": cleanup_id, "status": "running"}})
    atomic_write(control / "lifecycle.json", json.dumps({"id": cleanup_id, "action": "cleanup"}))
    controller.recover()
    kept = controller.store.get(agent.id)
    assert kept.cleanup["status"] == "failed" and "interrupted" in kept.last_error
    assert not kept.auto_resume and not (control / "lifecycle.json").exists()


def test_archive_captures_after_cleanup_and_receipt_does_not_repeat_it(worker, monkeypatch):
    app, controller, agent, source = worker
    service = app.state.agent_archives
    launches, _ = bridge(worker, monkeypatch, ["cleanup_started", "cleanup_completed"])
    from swarm import messaging

    poll = messaging.sleep

    def write_turn(interval):
        parent = json.loads(source.read_text().splitlines()[-1])["id"]
        with source.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "custom",
                        "customType": "test.cleanup",
                        "id": uuid4().hex[:8],
                        "parentId": parent,
                        "timestamp": now().isoformat(),
                    }
                )
                + "\n"
            )
        poll(interval)

    monkeypatch.setattr(messaging, "sleep", write_turn)
    request = ArchiveRequest(request_id=uuid4())
    archived = service.archive(str(agent.id), request)
    assert not controller.store.path(agent.id).exists()
    assert service.get_job(request.request_id)["cleanup"]["status"] == "completed"
    assert service.archive(str(agent.id), request)["id"] == archived["id"]
    assert launches == [agent.id]
    with ZipFile(controller.store.home / "archives" / f"{archived['id']}.zip") as archive:
        assert archive.read("session.jsonl") == source.read_bytes()
        assert b"test.cleanup" in archive.read("session.jsonl")


def test_failed_archive_cleanup_never_reserves_or_removes_record(worker, monkeypatch):
    app, controller, agent, _ = worker
    service = app.state.agent_archives
    bridge(worker, monkeypatch, ["cleanup_started"])
    request = ArchiveRequest(request_id=uuid4())
    with pytest.raises(RuntimeError, match="Cleanup failed"):
        service.start(str(agent.id), request)
    assert controller.store.get(agent.id).cleanup["status"] == "failed"
    with pytest.raises(FileNotFoundError):
        service.get_job(request.request_id)
