import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from swarm.adapters import PiAdapter, resume_prompt
from swarm.controller import Controller
from swarm.models import Agent, CreateAgent, Status, WakeRequest, now
from swarm.provisioning import Worker
from swarm.store import Store


class FakeProcesses:
    def __init__(self, store=None):
        self.store = store
        self.running = set()
        self.launches = []
        self.messages = []

    def alive(self, agent):
        return str(agent.id) in self.running

    def pid(self, agent):
        return 4321 if self.alive(agent) else None

    def launch(self, agent, prompt):
        self.running.add(str(agent.id))
        self.launches.append((agent, prompt))
        return 4321

    def launch_setup(self, agent):
        cwd = Path.cwd()
        try:
            Worker(self.store, str(agent.id), pi="/bin/echo").run(
                execute=lambda command, env: self.launch(
                    self.store.get(agent.id), command[-1]
                )
            )
        finally:
            os.chdir(cwd)
        return self.pid(agent)

    def send_prompt(self, agent, prompt):
        self.messages.append((agent, prompt))

    def stop(self, agent):
        self.running.discard(str(agent.id))

    def health(self):
        return {"tmux": True, "pi": True}


@pytest.fixture
def ctrl(tmp_path):
    store = Store(tmp_path / "home")
    return Controller(store, FakeProcesses(store))


def finish(ctrl, record):
    ctrl.tick()
    return ctrl.store.get(record.id)


def add(ctrl, status, **fields):
    return ctrl.store.create(
        Agent(
            name=status,
            goal="Make progress",
            folder=fields.pop("folder", str(ctrl.store.home)),
            managed=True,
            status=status,
            **fields,
        )
    )


def test_startup_repair_clears_only_missing_parent_links(ctrl):
    parent = add(ctrl, "idle")
    valid_child = add(ctrl, "idle", parent_id=parent.id)
    missing_parent = Agent(name="missing", goal="Make progress", folder=str(ctrl.store.home)).id
    orphan = add(ctrl, "idle", parent_id=missing_parent)
    standalone = add(ctrl, "idle")

    assert ctrl.repair_missing_parents() == 1
    assert ctrl.store.get(valid_child.id).parent_id == parent.id
    assert ctrl.store.get(orphan.id).parent_id is None
    assert ctrl.store.get(standalone.id).parent_id is None
    assert ctrl.repair_missing_parents() == 0


def test_startup_repair_preserves_parent_link_when_record_exists_but_is_invalid(ctrl):
    parent = add(ctrl, "idle")
    child = add(ctrl, "idle", parent_id=parent.id)
    ctrl.store.path(parent.id).write_text("invalid record", encoding="utf-8")

    assert ctrl.repair_missing_parents() == 0
    assert ctrl.store.get(child.id).parent_id == parent.id


def test_recovery_prompts_running_only_and_never_duplicates_live_agent(ctrl):
    running = add(ctrl, "running", activity="Testing", notes="Parser done")
    add(ctrl, "waiting", wait_reason="Need API key")
    add(ctrl, "idle")
    add(ctrl, "done")
    add(ctrl, "dormant")
    add(ctrl, "idle", auto_resume=False)
    ctrl.recover()
    assert len(ctrl.processes.launches) == 3
    launches = {a.status: prompt for a, prompt in ctrl.processes.launches}
    assert "Resume where you were" in launches[Status.running]
    assert "Parser done" in launches[Status.running]
    assert launches[Status.waiting] is None
    assert launches[Status.idle] is None
    assert ctrl.store.get(running.id).status == Status.running
    ctrl.recover()
    assert len(ctrl.processes.launches) == 3


def test_timer_is_one_shot_and_external_dormancy_is_preserved(ctrl):
    timer = add(ctrl, "dormant", wake_at=now() - timedelta(seconds=1))
    external = add(ctrl, "dormant", wait_reason="PR merged event")
    ctrl.tick()
    ctrl.tick()
    assert len(ctrl.processes.launches) == 1
    assert ctrl.store.get(timer.id).wake_at is None
    assert ctrl.store.get(timer.id).status == Status.running
    assert ctrl.store.get(external.id).status == Status.dormant


def test_explicit_stop_disables_recovery(ctrl):
    agent = add(ctrl, "running")
    ctrl.recover()
    stopped = ctrl.stop(str(agent.id))
    assert stopped.status == Status.idle and not stopped.auto_resume
    ctrl.recover()
    assert len(ctrl.processes.launches) == 1
    ctrl.wake(str(agent.id), "Continue with the agreed design")
    assert ctrl.store.get(agent.id).auto_resume
    assert len(ctrl.processes.launches) == 2


def test_wake_request_distinguishes_omitted_from_explicit_empty():
    assert WakeRequest().message is None
    assert WakeRequest(message="").message == ""


def test_explicit_empty_wake_launches_offline_session_without_prompt(ctrl):
    agent = add(ctrl, "idle", auto_resume=False)

    woken = ctrl.wake(str(agent.id), "")

    assert woken.status == Status.running
    assert woken.auto_resume
    assert ctrl.processes.launches[-1][0].id == agent.id
    assert ctrl.processes.launches[-1][1] is None


def test_explicit_empty_wake_does_not_message_live_session(ctrl):
    agent = add(ctrl, "waiting", wait_reason="Need review")
    ctrl.processes.running.add(str(agent.id))

    ctrl.wake(str(agent.id), "")

    assert ctrl.processes.messages == []
    assert ctrl.store.get(agent.id).status == Status.running
    assert ctrl.store.get(agent.id).wait_reason == ""


def test_omitted_and_nonempty_wake_instructions_keep_existing_behavior(ctrl):
    automated = add(ctrl, "idle")
    ctrl.wake(str(automated.id))
    assert "Resume where you were" in ctrl.processes.launches[-1][1]

    live = add(ctrl, "waiting")
    ctrl.processes.running.add(str(live.id))
    ctrl.wake(str(live.id), "Continue with the review")
    assert ctrl.processes.messages[-1][1] == "Continue with the review"


def test_observed_or_invalid_agents_never_execute(ctrl):
    agent = ctrl.store.create(
        Agent(name="External", goal="Observe", folder="/tmp", status="running")
    )
    invalid = add(ctrl, "running")
    ctrl.store.scan()
    ctrl.store.path(invalid.id).write_text("partial edit")
    ctrl.recover()
    assert not ctrl.processes.launches
    with pytest.raises(ValueError, match="adopted"):
        ctrl.wake(str(agent.id))


def test_session_header_is_captured_and_snapshot_updated(ctrl, tmp_path):
    session = tmp_path / "test.jsonl"
    session.write_text(json.dumps({"type": "session", "id": "actual-id"}) + "\n")
    agent = add(ctrl, "idle", session_file=str(session))
    ctrl.tick()
    assert ctrl.store.get(agent.id).session_id == "actual-id"
    assert "actual-id" in (ctrl.store.home / "state.json").read_text()


def test_no_silent_replacement_of_missing_pi_history(ctrl, tmp_path):
    agent = add(
        ctrl, "running", session_file=str(tmp_path / "missing.jsonl"), session_id="known-session"
    )
    with pytest.raises(RuntimeError, match="missing"):
        PiAdapter("/bin/echo").command(agent, resume_prompt(agent))


def test_wake_converts_windows_pi_session_to_portable_copy(ctrl, tmp_path, monkeypatch):
    import swarm.sessions as module

    monkeypatch.setattr(module, "is_wsl", lambda: True)
    monkeypatch.setattr(module, "cygwin", lambda: False)
    monkeypatch.setattr("swarm.importers.pi_history.agent_path", str)
    mount = tmp_path / "mnt"
    monkeypatch.setattr(module, "WSL_MOUNT_ROOT", mount)
    windows_home = mount / "c" / "Users" / Path.home().name
    sessions_root = windows_home / ".pi" / "agent" / "sessions"
    sessions_root.mkdir(parents=True)
    project = windows_home / "work"
    project.mkdir()
    session = sessions_root / "windows.jsonl"
    from uuid import uuid4

    session_id = str(uuid4())
    session.write_text(
        "\n".join(
            json.dumps(entry)
            for entry in [
                {
                    "type": "session",
                    "version": 3,
                    "id": session_id,
                    "cwd": rf"C:\\Users\\{Path.home().name}\\work",
                },
                {
                    "type": "message",
                    "message": {"role": "user", "content": "Resume safely"},
                },
            ]
        )
        + "\n"
    )
    agent = add(
        ctrl,
        "idle",
        folder=str(project),
        session_file=str(session),
        session_id=session_id,
    )

    ctrl.wake(str(agent.id), "Resume where you were")
    updated = ctrl.store.get(agent.id)
    assert updated.import_source and updated.import_source.backend == "pi"
    assert updated.import_source.session_file == str(session.resolve())
    assert Path(updated.session_file).is_relative_to(ctrl.store.sessions_dir)
    assert ctrl.processes.launches[-1][0].session_file == updated.session_file


def test_real_git_worktree_metadata_and_branch_isolation(ctrl, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
        capture_output=True,
    )
    folder = tmp_path / "isolated"
    queued = ctrl.create(
        CreateAgent(
            name="Coder",
            goal="Ship",
            folder=str(folder),
            repository=str(repo),
            branch="swarm/task",
            create_worktree=True,
        )
    )
    assert queued.spawn_state == "provisioning"
    assert queued.creation["state"] == "queued"
    assert not folder.exists() and not ctrl.processes.launches
    agent = finish(ctrl, queued)
    assert agent.spawn_state == "ready" and agent.creation["state"] == "completed"
    assert agent.branch == "swarm/task" and agent.worktree == str(folder)
    assert agent.repository == str(repo)
    assert (folder / ".git").is_file()
    branch = subprocess.check_output(
        ["git", "-C", str(repo), "branch", "--show-current"], text=True
    ).strip()
    assert branch != agent.branch


def test_automatic_worktree_path_creates_sibling_and_sanitizes_branch(ctrl, tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
        capture_output=True,
    )

    queued = ctrl.create(
        CreateAgent(
            name="Sibling coder",
            goal="Ship",
            folder=str(repo),
            branch="feature/nested",
            create_worktree=True,
            automatic_worktree_path=True,
        )
    )

    destination = tmp_path / "project_feature_nested"
    assert not destination.exists()
    agent = finish(ctrl, queued)
    assert agent.folder == str(destination)
    assert agent.worktree == str(destination)
    assert agent.repository == str(repo)
    assert agent.branch == "feature/nested"
    assert (destination / ".git").is_file()

    custom_parent = tmp_path / "custom worktrees"
    custom_queued = ctrl.create(
        CreateAgent(
            name="Custom parent coder",
            goal="Ship elsewhere",
            folder=str(repo),
            branch="feature/custom",
            create_worktree=True,
            automatic_worktree_path=True,
            worktree_parent=str(custom_parent),
        )
    )
    custom = finish(ctrl, custom_queued)
    assert custom.folder == str(custom_parent / "feature_custom")
    assert custom.repository == str(repo)
    assert (custom_parent / "feature_custom" / ".git").is_file()


def test_automatic_worktree_path_refuses_existing_destination(ctrl, tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
        capture_output=True,
    )
    destination = tmp_path / "project_feature"
    destination.mkdir()
    queued = ctrl.create(
        CreateAgent(
            name="Coder",
            goal="Ship",
            folder=str(repo),
            branch="feature",
            create_worktree=True,
            automatic_worktree_path=True,
        )
    )
    assert queued.creation["state"] == "queued"
    failed = finish(ctrl, queued)
    assert failed.spawn_state == "failed" and failed.creation["state"] == "failed"
    assert "destination already exists" in failed.last_error.lower()
    assert not ctrl.processes.launches


def test_timer_launch_failure_is_not_retried_every_tick(ctrl, monkeypatch):
    timer = add(ctrl, "dormant", wake_at=now() - timedelta(seconds=1))
    calls = []

    def fail(agent, prompt):
        calls.append(agent)
        raise RuntimeError("pi unavailable")

    monkeypatch.setattr(ctrl.processes, "launch", fail)
    ctrl.tick()
    ctrl.tick()
    assert len(calls) == 1
    assert "pi unavailable" in ctrl.store.get(timer.id).last_error


@pytest.mark.parametrize("status", ["idle", "waiting", "dormant", "done"])
def test_forget_inactive_owned_agent_stops_process_but_keeps_history(ctrl, tmp_path, status):
    session = tmp_path / "saved-pi.jsonl"
    session.write_text("saved conversation\n")
    agent = add(ctrl, status, session_file=str(session), wake_at=now() + timedelta(hours=1))
    ctrl.processes.running.add(str(agent.id))
    ctrl.refresh()
    removed = ctrl.forget(str(agent.id))
    assert removed.id == agent.id
    assert not ctrl.processes.alive(agent)
    assert not ctrl.store.path(agent.id).exists()
    assert session.read_text() == "saved conversation\n"
    assert not ctrl.state["agents"]
    assert not json.loads((ctrl.store.home / "state.json").read_text())["agents"]
    ctrl.recover()
    assert not ctrl.processes.launches


def test_forget_running_agent_is_guarded_against_stale_client_state(ctrl):
    agent = add(ctrl, "running")
    ctrl.processes.running.add(str(agent.id))
    with pytest.raises(RuntimeError, match="actively running"):
        ctrl.forget(str(agent.id))
    assert ctrl.processes.alive(agent)
    assert ctrl.store.get(agent.id).auto_resume


def test_forget_offline_stale_running_agent_is_allowed(ctrl):
    agent = add(ctrl, "running")
    ctrl.forget(str(agent.id))
    assert ctrl.store.scan() == []


def test_forget_failed_stop_keeps_record_and_disables_future_wakes(ctrl, monkeypatch):
    agent = add(ctrl, "dormant", wake_at=now() + timedelta(hours=1))
    ctrl.processes.running.add(str(agent.id))
    monkeypatch.setattr(ctrl.processes, "stop", lambda agent: None)
    with pytest.raises(RuntimeError, match="record was kept"):
        ctrl.forget(str(agent.id))
    retained = ctrl.store.get(agent.id)
    assert not retained.auto_resume and retained.wake_at is None
    assert ctrl.processes.alive(agent)


def test_forget_external_observation_never_kills_reported_pid(ctrl, monkeypatch):
    agent = ctrl.store.create(Agent(name="Observed", goal="Observe", folder="/tmp", pid=1))
    monkeypatch.setattr(
        ctrl.processes, "stop", lambda agent: pytest.fail("must not kill an unowned PID")
    )
    ctrl.forget(str(agent.id))
    assert ctrl.store.scan() == []
