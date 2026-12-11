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
    session = controller.store.sessions_dir / f"{name}-{uuid4()}.jsonl"
    session.write_bytes((name + " session\n").encode())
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
            session_id=str(uuid4()),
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
    assert Path(restored_child.session_file).read_bytes().startswith(b"child session")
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
