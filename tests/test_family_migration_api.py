import asyncio
import json
import socket
import subprocess
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from starlette.requests import Request
from test_auth import password_file
from test_federation_integration import running_server
from test_password_relay import http

from swarm.family_migration import FamilyMigrationRequest
from swarm.federation import FederationConfig
from swarm.models import Agent, Status
from swarm.relay import create_relay_app
from swarm.server import create_app


def git(folder: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


def repository(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    (path / "tracked.txt").write_text("base\n")
    git(path, "add", "tracked.txt")
    git(path, "commit", "-m", "base")
    return path


def migration_route(app):
    for route in app.routes:
        if getattr(route, "path", None) == "/api/agents/{agent_id}/migrate-family":
            return route
    raise AssertionError("migration route not found")


def wait_for_remote(base: str, node_id: str, headers: dict[str, str]) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        status, value = http(base, "/api/federation/nodes", headers=headers)
        if status == 200 and any(
            node["id"] == node_id and node["state_ready"] for node in value["nodes"]
        ):
            return
        time.sleep(0.05)
    raise AssertionError(f"remote node {node_id} did not become ready")


def wait_for_migration(
    base: str, request_id: str, headers: dict[str, str]
) -> tuple[dict, list[str]]:
    deadline = time.monotonic() + 20
    stages: list[str] = []
    last = None
    while time.monotonic() < deadline:
        status, last = http(base, f"/api/family-migrations/{request_id}", headers=headers)
        assert status == 200
        stage = last["stage"]
        if not stages or stages[-1] != stage:
            stages.append(stage)
        if stage in {"completed", "failed", "outcome_unknown"}:
            return last, stages
        time.sleep(0.05)
    raise AssertionError(f"migration did not finish: {last}")


def test_two_backend_async_family_migration_through_federation_proxy(tmp_path, monkeypatch):
    key = "test-family-migration-relay-key-0123456789"
    with ExitStack() as stack:
        relay_port = stack.enter_context(running_server(create_relay_app([key])))
        probes = [socket.socket(), socket.socket()]
        for probe in probes:
            probe.bind(("127.0.0.1", 0))
        source_port, destination_port = [probe.getsockname()[1] for probe in probes]
        for probe in probes:
            probe.close()

        apps = {}
        passwords = {
            "source": "source-private-migration-password",
            "destination": "destination-private-migration-password",
        }
        for node, port in (("source", source_port), ("destination", destination_port)):
            root = tmp_path / node
            root.mkdir()
            base = f"http://127.0.0.1:{port}"
            apps[node] = create_app(
                root / "home",
                pi="/test-only/no-pi",
                recover=False,
                api_url=base,
                password_file=password_file(root, passwords[node]),
                federation_config=FederationConfig(
                    f"ws://127.0.0.1:{relay_port}/v1/connect",
                    node,
                    node.title(),
                    key,
                    base,
                ),
            )
            stack.enter_context(running_server(apps[node], port))

        source_base = f"http://127.0.0.1:{source_port}"
        destination_base = f"http://127.0.0.1:{destination_port}"
        tokens = {}
        for node, base in (("source", source_base), ("destination", destination_base)):
            status, login = http(
                base, "/api/auth/login", "POST", {"password": passwords[node]}
            )
            assert status == 200
            tokens[node] = "Bearer " + login["token"]
        source_auth = {"Authorization": tokens["source"]}
        destination_auth = {"Authorization": tokens["destination"]}
        wait_for_remote(source_base, "destination", source_auth)

        repo = repository(tmp_path / "source-repo")
        child_workspace = tmp_path / "source-child"
        git(repo, "worktree", "add", "-b", "child-work", str(child_workspace))
        (child_workspace / "tracked.txt").write_text("child edit\n")
        (child_workspace / "untracked.txt").write_text("child untracked\n")
        source_store = apps["source"].state.controller.store

        def create_managed(name: str, folder: Path, parent_id=None):
            session_id = str(uuid4())
            session = source_store.sessions_dir / f"{name}.jsonl"
            session.write_text(
                json.dumps(
                    {"type": "session", "version": 3, "id": session_id, "cwd": str(folder)}
                )
                + "\n"
                + json.dumps({"type": "message", "role": "user", "content": name})
                + "\n"
            )
            return source_store.create(
                Agent(
                    name=name,
                    goal=f"migrate {name}",
                    folder=str(folder),
                    worktree=str(folder),
                    repository=str(repo),
                    branch="main" if parent_id is None else "child-work",
                    spawn_workspace=str(folder),
                    spawn_branch="main" if parent_id is None else "child-work",
                    spawn_git_common=str(repo / ".git"),
                    parent_id=parent_id,
                    managed=True,
                    auto_resume=False,
                    status=Status.idle,
                    session_id=session_id,
                    session_file=str(session),
                )
            )

        parent = create_managed("parent", repo)
        child = create_managed("child", child_workspace, parent.id)
        apps["source"].state.controller.refresh()
        monkeypatch.setattr(apps["source"].state.controller.processes, "alive", lambda agent: False)
        monkeypatch.setattr(
            apps["destination"].state.controller.processes, "alive", lambda agent: False
        )

        commit_started = threading.Event()
        release_commit = threading.Event()
        original_commit = apps["destination"].state.family_migrations.commit

        def delayed_commit(request_id):
            commit_started.set()
            assert release_commit.wait(10)
            return original_commit(request_id)

        monkeypatch.setattr(apps["destination"].state.family_migrations, "commit", delayed_commit)
        destination_root = tmp_path / "restored"
        destination_root.mkdir()
        request_id = str(uuid4())
        body = {
            "request_id": request_id,
            "destination_node": "destination",
            "destination_authorization": tokens["destination"],
            "create_worktrees": True,
            "destination_folder": str(destination_root),
        }
        status, queued = http(
            source_base,
            f"/api/agents/{parent.id}/migrate-family",
            "POST",
            body,
            source_auth,
        )
        assert status == 202, queued
        assert queued == {
            "request_id": request_id,
            "status": "queued",
            "stage": "queued",
            "created": True,
        }

        assert commit_started.wait(10)
        status, source_state = http(source_base, "/api/state", headers=source_auth)
        assert status == 200
        activity = next(
            item for item in source_state["background_activities"] if item["request_id"] == request_id
        )
        assert activity["stage"] == "committing"
        assert activity["message"] == "Committing family on destination"
        assert activity["bytes_done"] == activity["bytes_total"] > 0
        release_commit.set()

        record, stages = wait_for_migration(source_base, request_id, source_auth)
        assert record["status"] == "completed"
        assert record["message"] == "Family migration completed"
        assert record["bytes_done"] == record["bytes_total"] > 0
        assert "completed" in stages
        assert record["result"]["removed_from_source"] == [str(parent.id), str(child.id)]

        for agent_id in (parent.id, child.id):
            assert not source_store.path(agent_id).exists()
        status, destination_state = http(destination_base, "/api/state", headers=destination_auth)
        assert status == 200
        restored = {agent["id"]: agent for agent in destination_state["agents"]}
        assert set(restored) == {str(parent.id), str(child.id)}
        restored_child = restored[str(child.id)]
        restored_folder = destination_root / child_workspace.name
        assert restored_child["parent_id"] == str(parent.id)
        assert restored_child["managed"] is True
        assert restored_child["folder"] == str(restored_folder)
        assert restored_child["worktree"] == str(restored_folder)
        assert restored_child["branch"] == "child-work"
        assert restored_child["spawn_workspace"] == str(restored_folder)
        assert restored_child["spawn_branch"] == "child-work"
        assert Path(restored_child["spawn_git_common"]).resolve() == (restored_folder / ".git").resolve()
        assert (restored_folder / "tracked.txt").read_text() == "child edit\n"
        assert (restored_folder / "untracked.txt").read_text() == "child untracked\n"
        session_header = json.loads(Path(restored_child["session_file"]).read_text().splitlines()[0])
        assert session_header["id"] == child.session_id
        assert session_header["cwd"] == str(restored_folder)

        proxy_headers = source_auth | {"X-Swarm-Authorization": tokens["destination"]}
        status, proxied_state = http(
            source_base,
            "/api/federation/destination/proxy/api/state",
            headers=proxy_headers,
        )
        assert status == 200
        assert {agent["id"] for agent in proxied_state["agents"]} == {
            str(parent.id),
            str(child.id),
        }
        status, source_state = http(source_base, "/api/state", headers=source_auth)
        assert status == 200
        final_activity = next(
            item for item in source_state["background_activities"] if item["request_id"] == request_id
        )
        assert final_activity["stage"] == "completed"
        assert final_activity["bytes_done"] == final_activity["bytes_total"]


def test_migrate_family_api_returns_202_after_queue_before_packaging_finishes(tmp_path, monkeypatch):
    app = create_app(
        tmp_path / "home",
        recover=False,
        allowed_hosts=["testserver"],
        federation_config=FederationConfig(
            "ws://127.0.0.1:1/v1/connect",
            "source",
            "Source",
            "test-family-migration-key-00000001",
            "http://127.0.0.1:1",
        ),
    )
    folder = repository(tmp_path / "repo")
    session_id = str(uuid4())
    session = app.state.controller.store.sessions_dir / "api-migration.jsonl"
    session.write_text(
        json.dumps({"type": "session", "version": 3, "id": session_id, "cwd": str(folder)})
        + "\n"
    )
    agent = app.state.controller.store.create(
        Agent(
            name="source",
            goal="migrate",
            folder=str(folder),
            worktree=str(folder),
            repository=str(folder),
            branch="main",
            managed=True,
            auto_resume=False,
            status=Status.idle,
            session_id=session_id,
            session_file=str(session),
        )
    )
    monkeypatch.setattr(app.state.controller.processes, "alive", lambda agent: False)
    started = threading.Event()
    release = threading.Event()

    def blocked_package(*args, **kwargs):
        started.set()
        release.wait(5)
        raise RuntimeError("test package stop")

    monkeypatch.setattr(app.state.family_migrations, "_build_package", blocked_package)
    route = migration_route(app)
    assert route.status_code == 202
    request_id = uuid4()
    options = FamilyMigrationRequest(
        request_id=request_id,
        destination_node="destination",
        destination_authorization="Bearer never-durable",
        create_worktrees=True,
        destination_folder=str(tmp_path / "destination"),
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [],
            "client": ("127.0.0.1", 1),
        }
    )

    async def exercise():
        response = await route.endpoint(agent.id, options, request)
        assert response == {
            "request_id": str(request_id),
            "status": "queued",
            "stage": "queued",
            "created": True,
        }
        assert await asyncio.to_thread(started.wait, 1)
        record = app.state.family_migrations.get(request_id)
        assert record["stage"] in {"stopping", "packaging"}
        assert "never-durable" not in app.state.family_migrations._record_path(request_id).read_text()
        assert app.state.controller.state["background_activities"][-1]["request_id"] == str(request_id)
        release.set()
        await asyncio.gather(*app.state.migration_tasks.values(), return_exceptions=True)
        assert app.state.family_migrations.get(request_id)["stage"] == "failed"

    asyncio.run(exercise())
