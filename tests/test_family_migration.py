import asyncio
import base64
import json
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from swarm.family_migration import (
    FamilyMigrationRequest,
    FamilyMigrations,
    MigrationBegin,
    MigrationChunk,
    expand_family,
)
from swarm.files import AgentFiles, FileRequest
from swarm.models import Agent, Status
from swarm.store import Store


class Processes:
    def __init__(self, alive=()):
        self.running = set(alive)

    def alive(self, agent):
        return str(agent.id) in self.running


class Controller:
    def __init__(self, home, alive=()):
        self.store = Store(home)
        self.files = AgentFiles(self.store)
        self.processes = Processes(alive)
        self.stops = []
        self.wakes = []

    def stop(self, agent_id):
        self.stops.append(agent_id)
        self.processes.running.discard(agent_id)
        return self.store.update(
            agent_id, {"pid": None, "auto_resume": False, "status": Status.idle}
        )

    def wake(self, agent_id, message=""):
        self.wakes.append(agent_id)
        self.processes.running.add(agent_id)
        return self.store.update(agent_id, {"status": Status.running, "auto_resume": True})

    def refresh(self):
        return None


def git(folder, *args):
    return subprocess.run(
        ["git", "-C", str(folder), *args], check=True, stdout=subprocess.PIPE
    ).stdout


def repository(path):
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    (path / "tracked.txt").write_text("base\n")
    git(path, "add", "tracked.txt")
    git(path, "commit", "-m", "base")
    return path


def add_agent(controller, folder, *, parent=None, name="agent"):
    session_id = str(uuid4())
    session = controller.store.sessions_dir / f"{name}-{uuid4()}.jsonl"
    header = {"type": "session", "version": 3, "id": session_id, "cwd": str(folder)}
    session.write_bytes(
        json.dumps(header).encode()
        + b"\n"
        + json.dumps({"type": "custom_message", "content": name + " session"}).encode()
        + b"\n"
    )
    return controller.store.create(
        Agent(
            name=name,
            goal="migrate",
            folder=str(folder),
            worktree=str(folder),
            repository=str(folder),
            branch="main",
            managed=True,
            auto_resume=True,
            status=Status.running,
            parent_id=parent.id if parent else None,
            session_id=session_id,
            session_file=str(session),
        )
    )


def test_expand_family_climbs_to_root_and_orders_parent_first(tmp_path):
    controller = Controller(tmp_path / "home")
    folder = repository(tmp_path / "repo")
    parent = add_agent(controller, folder, name="parent")
    child = add_agent(controller, folder, parent=parent, name="child")
    grandchild = add_agent(controller, folder, parent=child, name="grandchild")

    assert [agent.id for agent in expand_family(controller.store, child.id)] == [
        parent.id,
        child.id,
        grandchild.id,
    ]


def test_destination_restores_exact_sessions_files_and_workspace_state(tmp_path):
    source = Controller(tmp_path / "source")
    destination = Controller(tmp_path / "destination")
    folder = repository(tmp_path / "repo")
    git(folder, "checkout", "-b", "transferable")
    parent = add_agent(source, folder, name="parent")
    child = add_agent(source, folder, parent=parent, name="child")
    source.processes.running = {str(parent.id)}
    (folder / "tracked.txt").write_text("changed\n")
    (folder / "untracked.bin").write_bytes(b"untracked bytes")
    registered = tmp_path / "registered.dat"
    registered.write_bytes(b"registered exact bytes")
    source.files.add(child.id, FileRequest(path=str(registered), label="evidence"))

    source_migrations = FamilyMigrations(source)
    family = expand_family(source.store, child.id)
    package, size, sha = source_migrations._build_package(family, {str(parent.id)}, str(uuid4()))
    try:
        request_id = package.name.split("-")[1]
        # Package naming is an implementation detail; the manifest owns the request ID.
        with __import__("zipfile").ZipFile(package) as archive:
            request_id = json.loads(archive.read("manifest.json"))["request_id"]
        migrations = FamilyMigrations(destination)
        destination_root = tmp_path / "restored"
        destination_root.mkdir()
        migrations.begin(
            MigrationBegin(
                request_id=request_id,
                size=size,
                sha256=sha,
                create_worktrees=True,
                destination_folder=str(destination_root),
            )
        )
        offset = 0
        with package.open("rb") as stream:
            while block := stream.read(192 * 1024):
                result = migrations.chunk(
                    request_id,
                    MigrationChunk(offset=offset, data=base64.b64encode(block).decode()),
                )
                offset = result["offset"]
        result = migrations.commit(request_id)
    finally:
        package.unlink(missing_ok=True)

    assert result["agent_ids"] == [str(parent.id), str(child.id)]
    assert result["restarted"] == [str(parent.id)]
    restored_parent = destination.store.get(parent.id)
    restored_child = destination.store.get(child.id)
    restored_folder = Path(restored_parent.folder)
    assert restored_child.parent_id == parent.id
    assert restored_folder == destination_root / folder.name
    assert restored_folder == Path(restored_child.folder)
    assert (restored_folder / "tracked.txt").read_text() == "changed\n"
    assert (restored_folder / "untracked.bin").read_bytes() == b"untracked bytes"
    assert git(restored_folder, "branch", "--show-current").decode().strip() == "transferable"
    common = Path(
        git(restored_folder, "rev-parse", "--path-format=absolute", "--git-common-dir")
        .decode()
        .strip()
    ).resolve()
    for restored in (restored_parent, restored_child):
        assert restored.branch == "transferable"
        assert restored.spawn_workspace == str(restored_folder)
        assert restored.spawn_branch == "transferable"
        assert Path(restored.spawn_git_common) == common
        lines = Path(restored.session_file).read_bytes().splitlines(keepends=True)
        header = json.loads(lines[0])
        assert header["id"] == restored.session_id
        assert header["cwd"] == str(restored_folder)
        assert json.loads(lines[1])["content"] == restored.name + " session"
    ref = destination.files.read(child.id).files[0]
    assert Path(ref.path).read_bytes() == b"registered exact bytes"
    assert ref.id == source.files.read(child.id).files[0].id


class LocalFederation:
    def __init__(self, destination, *, fail_commit=False):
        self.destination = destination
        self.fail_commit = fail_commit
        self.authorizations = []

    async def request(self, node, method, path, query, body, authorization):
        self.authorizations.append(authorization)
        try:
            if path == "/api/family-migrations/incoming":
                result = self.destination.begin(MigrationBegin.model_validate_json(body))
                status = 201
            elif path.endswith("/chunks"):
                request_id = path.split("/")[-2]
                result = self.destination.chunk(
                    request_id, MigrationChunk.model_validate_json(body)
                )
                status = 200
            elif path.endswith("/commit"):
                if self.fail_commit:
                    return {"status": 503, "_body": b"{}"}
                request_id = path.split("/")[-2]
                result = self.destination.commit(request_id)
                status = 200
            elif method == "GET" and path.startswith("/api/family-migrations/"):
                result = self.destination.get(path.rsplit("/", 1)[-1])
                status = 200
            else:
                raise AssertionError(path)
            return {"status": status, "_body": json.dumps(result).encode()}
        except Exception as exc:
            return {"status": 409, "_body": json.dumps({"detail": str(exc)}).encode()}


def test_source_removes_only_after_destination_commit_and_restarts_on_failure(tmp_path):
    source = Controller(tmp_path / "source")
    destination = Controller(tmp_path / "destination")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    child = add_agent(source, folder, parent=parent, name="child")
    source.processes.running = {str(parent.id), str(child.id)}
    destination_root = tmp_path / "destination-worktrees"
    destination_root.mkdir()
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(destination_root),
    )

    with pytest.raises(RuntimeError, match="did not commit"):
        asyncio.run(
            FamilyMigrations(source).migrate(
                child.id,
                request,
                LocalFederation(FamilyMigrations(destination), fail_commit=True),
                "Bearer destination",
            )
        )

    assert source.store.get(parent.id).id == parent.id
    assert source.store.get(child.id).id == child.id
    assert source.processes.running == {str(parent.id), str(child.id)}
    assert source.stops == [str(child.id), str(parent.id)]
    assert source.wakes == [str(parent.id), str(child.id)]


def test_reservation_is_durable_queued_and_projects_without_authorization(tmp_path):
    source = Controller(tmp_path / "source")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        destination_authorization="Bearer memory-only-secret",
        create_worktrees=True,
        destination_folder=str(tmp_path / "destination-worktrees"),
    )
    migrations = FamilyMigrations(source)

    record, created = migrations.reserve(parent.id, request)
    replay, replay_created = migrations.reserve(parent.id, request)

    assert created is True
    assert replay_created is False
    assert replay == record
    assert record["status"] == record["stage"] == "queued"
    assert record["bytes_done"] == record["bytes_total"] == 0
    assert "memory-only-secret" not in migrations._record_path(request.request_id).read_text()
    assert migrations.activities() == [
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
                "created_at",
                "updated_at",
            )
        }
    ]


def test_source_forwards_destination_authorization_from_request(tmp_path):
    source = Controller(tmp_path / "source")
    destination = Controller(tmp_path / "destination")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    destination_root = tmp_path / "destination-worktrees"
    destination_root.mkdir()
    transport = LocalFederation(FamilyMigrations(destination))
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        destination_authorization="Bearer destination-only",
        create_worktrees=True,
        destination_folder=str(destination_root),
    )

    result = asyncio.run(FamilyMigrations(source).migrate(parent.id, request, transport))

    assert result["status"] == "completed"
    assert transport.authorizations
    assert set(transport.authorizations) == {"Bearer destination-only"}
    record = FamilyMigrations(source).get(request.request_id)
    assert "destination-only" not in json.dumps(record)


def test_run_persists_stage_boundaries_and_byte_progress(tmp_path):
    source = Controller(tmp_path / "source")
    destination = Controller(tmp_path / "destination")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    destination_root = tmp_path / "destination-worktrees"
    destination_root.mkdir()
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(destination_root),
    )
    migrations = FamilyMigrations(source)
    migrations.reserve(parent.id, request)
    observed = []

    async def notify():
        observed.append(migrations.get(request.request_id)["stage"])

    result = asyncio.run(
        migrations.run(request, LocalFederation(FamilyMigrations(destination)), notify=notify)
    )

    assert result["status"] == "completed"
    for stage in (
        "stopping",
        "packaging",
        "transferring",
        "committing",
        "cleaning_source",
        "completed",
    ):
        assert stage in observed
    record = migrations.get(request.request_id)
    assert record["bytes_done"] == record["bytes_total"]
    assert record["bytes_total"] > 0
    assert record["message"] == "Family migration completed"


def test_cancellation_before_commit_restores_durable_alive_agents(tmp_path):
    source = Controller(tmp_path / "source")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    child = add_agent(source, folder, parent=parent, name="child")
    source.processes.running = {str(parent.id), str(child.id)}
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(tmp_path / "destination-worktrees"),
    )
    migrations = FamilyMigrations(source)
    migrations.reserve(parent.id, request)
    blocked = asyncio.Event()

    class BlockingFederation:
        async def request(self, *args, **kwargs):
            blocked.set()
            await asyncio.Event().wait()

    async def exercise():
        task = asyncio.create_task(migrations.run(request, BlockingFederation()))
        await blocked.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())

    record = migrations.get(request.request_id)
    assert record["stage"] == record["status"] == "interrupted"
    assert record["alive_ids"] == [str(parent.id), str(child.id)]
    assert record["commit_may_have_been_sent"] is False
    assert source.processes.running == {str(parent.id), str(child.id)}
    assert source.stops == [str(child.id), str(parent.id)]
    assert source.wakes == [str(parent.id), str(child.id)]


def test_cancellation_after_commit_send_marks_unknown_and_keeps_source_stopped(tmp_path):
    source = Controller(tmp_path / "source")
    destination = Controller(tmp_path / "destination")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    source.processes.running = {str(parent.id)}
    destination_root = tmp_path / "destination-worktrees"
    destination_root.mkdir()
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(destination_root),
    )
    migrations = FamilyMigrations(source)
    migrations.reserve(parent.id, request)
    commit_started = asyncio.Event()
    transport = LocalFederation(FamilyMigrations(destination))

    class BlockingCommitFederation:
        async def request(self, node, method, path, query, body, authorization):
            if path.endswith("/commit"):
                commit_started.set()
                await asyncio.Event().wait()
            return await transport.request(node, method, path, query, body, authorization)

    async def exercise():
        task = asyncio.create_task(migrations.run(request, BlockingCommitFederation()))
        await commit_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())

    record = migrations.get(request.request_id)
    assert record["stage"] == record["status"] == "outcome_unknown"
    assert record["commit_may_have_been_sent"] is True
    assert source.processes.running == set()
    assert source.wakes == []


def test_startup_recovery_interrupts_precommit_jobs_and_restores_liveness(tmp_path):
    source = Controller(tmp_path / "source")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    source.processes.running = {str(parent.id)}
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(tmp_path / "destination-worktrees"),
    )
    migrations = FamilyMigrations(source)
    migrations.reserve(parent.id, request)
    migrations._progress(
        str(request.request_id),
        "packaging",
        "Packaging family state",
        fields={"alive_ids": [str(parent.id)], "commit_may_have_been_sent": False},
    )
    source.stop(str(parent.id))

    migrations.recover()

    record = migrations.get(request.request_id)
    assert record["stage"] == record["status"] == "interrupted"
    assert source.processes.running == {str(parent.id)}
    assert source.wakes == [str(parent.id)]


def test_startup_recovery_marks_postcommit_uncertainty_without_waking(tmp_path):
    source = Controller(tmp_path / "source")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    source.processes.running = {str(parent.id)}
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(tmp_path / "destination-worktrees"),
    )
    migrations = FamilyMigrations(source)
    migrations.reserve(parent.id, request)
    migrations._progress(
        str(request.request_id),
        "committing",
        "Committing family on destination",
        fields={
            "alive_ids": [str(parent.id)],
            "commit_may_have_been_sent": True,
        },
    )
    source.stop(str(parent.id))

    migrations.recover()

    record = migrations.get(request.request_id)
    assert record["stage"] == record["status"] == "outcome_unknown"
    assert source.processes.running == set()
    assert source.wakes == []


def test_startup_recovery_clears_queued_job_without_waking_agents(tmp_path):
    source = Controller(tmp_path / "source")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(tmp_path / "destination-worktrees"),
    )
    migrations = FamilyMigrations(source)
    migrations.reserve(parent.id, request)

    migrations.recover()

    record = migrations.get(request.request_id)
    assert record["stage"] == record["status"] == "interrupted"
    assert source.wakes == []


def test_destination_detail_is_preserved_in_failed_progress(tmp_path):
    source = Controller(tmp_path / "source")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(tmp_path / "destination-worktrees"),
    )

    class RefusingFederation:
        async def request(self, *args, **kwargs):
            return {"status": 409, "_body": json.dumps({"detail": "destination disk full"}).encode()}

    migrations = FamilyMigrations(source)
    migrations.reserve(parent.id, request)
    with pytest.raises(RuntimeError, match="destination disk full"):
        asyncio.run(migrations.run(request, RefusingFederation()))

    record = migrations.get(request.request_id)
    assert record["stage"] == "failed"
    assert record["error"] == "destination disk full"
    assert record["message"] == "Family migration failed"


def test_source_success_is_idempotent_and_deletes_children_first(tmp_path):
    source = Controller(tmp_path / "source")
    destination = Controller(tmp_path / "destination")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    child = add_agent(source, folder, parent=parent, name="child")
    source.processes.running = {str(parent.id)}
    destination_root = tmp_path / "destination-worktrees"
    destination_root.mkdir()
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(destination_root),
    )
    migrations = FamilyMigrations(source)

    first = asyncio.run(
        migrations.migrate(
            parent.id,
            request,
            LocalFederation(FamilyMigrations(destination)),
            "Bearer destination",
        )
    )
    second = asyncio.run(
        migrations.migrate(
            parent.id,
            request,
            LocalFederation(FamilyMigrations(destination)),
            "Bearer destination",
        )
    )

    assert first == second
    assert first["removed_from_source"] == [str(parent.id), str(child.id)]
    assert not source.store.path(parent.id).exists()
    assert not source.store.path(child.id).exists()
    assert destination.store.get(child.id).parent_id == parent.id
    restored_parent = destination.store.get(parent.id)
    assert destination.processes.alive(restored_parent)
    assert restored_parent.last_error is None


def test_cleanup_failure_persists_receipt_progress_and_recovers_after_restart(
    tmp_path, monkeypatch
):
    source = Controller(tmp_path / "source")
    destination = Controller(tmp_path / "destination")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    child = add_agent(source, folder, parent=parent, name="child")
    destination_root = tmp_path / "destination-worktrees"
    destination_root.mkdir()
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(destination_root),
    )
    migrations = FamilyMigrations(source)
    original_remove = source.store.remove
    calls = []

    def fail_after_first_remove(agent_id):
        calls.append(str(agent_id))
        if len(calls) == 2:
            raise OSError("injected source deletion failure")
        return original_remove(agent_id)

    monkeypatch.setattr(source.store, "remove", fail_after_first_remove)
    with pytest.raises(OSError, match="injected source deletion failure"):
        asyncio.run(
            migrations.migrate(
                parent.id,
                request,
                LocalFederation(FamilyMigrations(destination)),
                "Bearer destination",
            )
        )

    failed = migrations.get(request.request_id)
    assert failed["status"] == failed["stage"] == "cleanup_pending"
    assert failed["destination_committed"] is True
    assert failed["destination"]["status"] == "committed"
    assert failed["cleanup_removed"] == [str(child.id)]
    assert failed["cleanup_remaining"] == [str(parent.id)]
    assert not source.store.path(child.id).exists()
    assert source.store.path(parent.id).exists()

    monkeypatch.setattr(source.store, "remove", original_remove)
    restarted = FamilyMigrations(source)
    restarted.recover()

    completed = restarted.get(request.request_id)
    assert completed["status"] == completed["stage"] == "completed"
    assert completed["cleanup_remaining"] == []
    assert completed["cleanup_removed"] == [str(parent.id), str(child.id)]
    assert completed["result"]["removed_from_source"] == [str(parent.id), str(child.id)]
    assert not source.store.path(parent.id).exists()
    assert not source.store.path(child.id).exists()


def test_recovery_treats_already_missing_source_records_as_cleaned(tmp_path):
    source = Controller(tmp_path / "source")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(tmp_path / "destination-worktrees"),
    )
    migrations = FamilyMigrations(source)
    migrations.reserve(parent.id, request)
    receipt = {"status": "committed", "agent_ids": [str(parent.id)]}
    record = migrations.get(request.request_id)
    record.update(
        status="cleanup_pending",
        stage="cleanup_pending",
        destination=receipt,
        destination_committed=True,
        cleanup_remaining=[str(parent.id)],
        cleanup_removed=[],
    )
    migrations._save_record(record)
    source.store.remove(parent.id)  # Simulate a crash after deletion but before progress persisted.

    FamilyMigrations(source).recover()

    completed = migrations.get(request.request_id)
    assert completed["status"] == "completed"
    assert completed["cleanup_remaining"] == []
    assert completed["result"]["destination"] == receipt


def test_destination_applies_to_compatible_existing_workspace_without_cloning(tmp_path):
    source = Controller(tmp_path / "source")
    destination = Controller(tmp_path / "destination")
    source_folder = repository(tmp_path / "repo")
    parent = add_agent(source, source_folder, name="parent")
    (source_folder / "tracked.txt").write_text("changed\n")
    (source_folder / "untracked.bin").write_bytes(b"new")
    root = tmp_path / "existing"
    root.mkdir()
    existing = root / source_folder.name
    git(tmp_path, "clone", str(source_folder), str(existing))

    migrations = FamilyMigrations(source)
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=False,
        destination_folder=str(root),
    )
    result = asyncio.run(
        migrations.migrate(
            parent.id,
            request,
            LocalFederation(FamilyMigrations(destination)),
            "Bearer destination",
        )
    )

    assert result["status"] == "completed"
    restored = destination.store.get(parent.id)
    assert Path(restored.folder) == existing
    assert (existing / "tracked.txt").read_text() == "changed\n"
    assert (existing / "untracked.bin").read_bytes() == b"new"


def test_migration_rejects_non_git_directories_instead_of_creating_empty_ones(tmp_path):
    source = Controller(tmp_path / "source")
    folder = tmp_path / "plain"
    folder.mkdir()
    agent = add_agent(source, folder)

    with pytest.raises(ValueError, match="non-Git directory"):
        FamilyMigrations(source)._build_package([agent], set(), str(uuid4()))


@pytest.mark.parametrize("launch_failure", ["dead", "error"])
def test_destination_rollback_when_truthy_wake_does_not_launch(
    tmp_path, monkeypatch, launch_failure
):
    source = Controller(tmp_path / "source")
    destination = Controller(tmp_path / "destination")
    folder = repository(tmp_path / "repo")
    parent = add_agent(source, folder, name="parent")
    source.processes.running = {str(parent.id)}
    registered = tmp_path / "registered.dat"
    registered.write_bytes(b"registered exact bytes")
    source.files.add(parent.id, FileRequest(path=str(registered), label="evidence"))

    def truthy_failed_wake(agent_id, message=""):
        destination.wakes.append(agent_id)
        fields = {"status": Status.running, "auto_resume": True}
        if launch_failure == "error":
            fields["last_error"] = "launch failed"
        return destination.store.update(agent_id, fields)

    destination.wake = truthy_failed_wake
    monkeypatch.setattr("swarm.family_migration.DESTINATION_RESTART_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr("swarm.family_migration.DESTINATION_RESTART_POLL_SECONDS", 0.001)
    root = tmp_path / "restored"
    root.mkdir()
    request = FamilyMigrationRequest(
        request_id=uuid4(),
        destination_node="destination",
        create_worktrees=True,
        destination_folder=str(root),
    )

    with pytest.raises(RuntimeError, match="could not restart"):
        asyncio.run(
            FamilyMigrations(source).migrate(
                parent.id,
                request,
                LocalFederation(FamilyMigrations(destination)),
            )
        )

    assert source.store.get(parent.id).id == parent.id
    assert source.processes.alive(source.store.get(parent.id))
    assert source.wakes == [str(parent.id)]
    assert destination.wakes == [str(parent.id)]
    assert not destination.store.path(parent.id).exists()
    assert not (destination.store.sessions_dir / f"migrated-{parent.id}.jsonl").exists()
    assert not (
        destination.store.home
        / "files"
        / "migrated"
        / str(request.request_id)
        / str(parent.id)
    ).exists()
    assert not (root / folder.name).exists()


def test_destination_rejects_unsafe_destination_roots(tmp_path):
    destination = FamilyMigrations(Controller(tmp_path / "home"))
    root = tmp_path / "root"
    root.mkdir()

    with pytest.raises(ValueError, match="absolute path"):
        destination.begin(
            MigrationBegin(
                request_id=uuid4(),
                size=1,
                sha256="0" * 64,
                create_worktrees=True,
                destination_folder="relative",
            )
        )

    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError, match="without symlinks"):
        destination.begin(
            MigrationBegin(
                request_id=uuid4(),
                size=1,
                sha256="0" * 64,
                create_worktrees=False,
                destination_folder=str(alias),
            )
        )
