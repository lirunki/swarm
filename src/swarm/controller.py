"""Registry orchestration, reboot recovery and durable one-shot wake timers."""

from __future__ import annotations

import json
import logging
import subprocess
import threading
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from .adapters import resume_prompt, session_header
from .agent_limits import (
    AgentLimits,
    AgentLimitsCorrupt,
    count_active,
    count_active_entries,
)
from .discovery import canonical_worktree_parent, sibling_worktree_path
from .files import AgentFiles
from .grouping import Groups
from .messaging import Messages
from .meta_compact import busy, require_not_busy
from .models import Agent, CreateAgent, Status
from .notifications import Notifications
from .paths import agent_path, local_path
from .processes import Processes
from .restarts import Restarts, require_not_restarting
from .restarts import active as restarting
from .starred_tabs import StarredTabs, StarredTabsCorrupt
from .store import Store
from .timers import ScheduledWakes, scheduled

log = logging.getLogger(__name__)


def git(folder: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(folder), *args], text=True, capture_output=True, timeout=30, check=False
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "git command failed")
    return result.stdout.strip()


def git_metadata(folder: Path) -> tuple[str, str, str]:
    """Return the shared repository, this worktree root, and checked-out branch."""
    worktree = git(folder, "rev-parse", "--show-toplevel")
    common = Path(git(folder, "rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = folder / common
    common = common.resolve()
    repository = str(common.parent if common.name == ".git" else common)
    return repository, worktree, git(folder, "branch", "--show-current")


class Controller:
    def __init__(self, store: Store, processes: Processes):
        self.store = store
        self.processes = processes
        self.lock = threading.RLock()
        self.files = AgentFiles(store)
        self.agent_limits = AgentLimits(store)
        self.starred_tabs = StarredTabs(store)
        self.groups = Groups(store)
        self.notifications = Notifications(store)
        self.wakes = ScheduledWakes(self)
        self.messages = Messages(self)
        self.restarts = Restarts(self)
        self.state: dict = {}
        self.background_activities: Callable[[], list[dict[str, Any]]] = lambda: []
        self.fingerprint = ""
        self.snapshot_fingerprint = ""

    def repair_missing_parents(self) -> int:
        """Clear family links whose parent record no longer exists on disk."""
        repaired = 0
        with self.lock:
            for agent in self.store.scan():
                parent_id = agent.parent_id
                if parent_id is None or self.store.path(parent_id).exists():
                    continue
                updated = self.store.transition(
                    agent.id,
                    lambda current, expected=parent_id: (
                        {"parent_id": None}
                        if current.parent_id == expected
                        and not self.store.path(expected).exists()
                        else None
                    ),
                )
                if updated is not None and updated.parent_id is None:
                    repaired += 1
                    log.info("Removed missing parent %s from agent %s", parent_id, agent.id)
        return repaired

    def create(self, request: CreateAgent) -> Agent:
        # No Git subprocess or Pi launch runs on the request path. Persist intent first.
        from .provisioning import MAX_QUEUED_SETUPS, is_setup, queued, save_queued, with_input_files

        with self.lock:
            if sum(is_setup(a) for a in self.store.scan()) >= MAX_QUEUED_SETUPS:
                raise ValueError("Too many agents are setting up; wait for a setup to finish")
            selected = local_path(request.folder)
            worktree_parent = canonical_worktree_parent(request.worktree_parent)
            folder = (
                sibling_worktree_path(selected, request.branch, worktree_parent)
                if (request.create_worktree and request.automatic_worktree_path)
                else selected
            )
            agent = Agent(
                name=request.name,
                goal=request.goal,
                input_files=request.input_files,
                cleanup_prompt=request.cleanup_prompt,
                folder=str(folder),
                repository=str(
                    selected if request.automatic_worktree_path else local_path(request.repository)
                )
                if request.create_worktree
                else "",
                worktree=str(folder) if request.create_worktree else "",
                branch=request.branch,
                model=request.model,
                managed=True,
            )
            agent = queued(
                agent,
                "create",
                request.model_dump(mode="json")
                | {
                    "folder": str(selected),
                    "repository": str(local_path(request.repository)) if request.repository else "",
                    "worktree_parent": str(worktree_parent) if worktree_parent else "",
                },
                with_input_files(
                    f"Read the swarm skill and your Swarm record. Work toward this goal:\n{agent.goal}",
                    agent.input_files,
                ),
                self.store,
            )
            save_queued(self.store, agent)
            self.queued_state(agent)
            return agent

    def queued_state(self, agent: Agent) -> None:
        """Publish a just-committed card without a fleet-wide tmux/filesystem scan."""
        entry = agent.model_dump(mode="json") | {
            "alive": False,
            "file_count": 0,
            "files_version": None,
            "file_search": [],
            "files_error": None,
        }
        entries = [a for a in self.state.get("agents", []) if a["id"] != str(agent.id)]
        entries.append(entry)
        agent_limits = self.state.get("agent_limits")
        if isinstance(agent_limits, dict):
            agent_limits = agent_limits | {"active_managed": count_active_entries(entries)}
        self.state = self.state | {
            "agents": entries,
            "agent_limits": agent_limits,
            "home": str(self.store.home),
            "errors": self.state.get("errors", {}),
            "health": self.state.get("health", {}),
            "notifications": self.state.get("notifications", {"count": 0, "revision": 0}),
        }

    def start_setup(self, agent: Agent) -> None:
        from .provisioning import is_setup, mark_failed

        try:
            agent = self.store.transition(
                agent.id,
                lambda current: (
                    {
                        "creation": current.creation
                        | {
                            "state": "starting",
                            "stage": "Starting setup terminal…",
                            "launch_attempts": current.creation.get("launch_attempts", 0) + 1,
                        },
                        "activity": "Starting setup terminal…",
                    }
                    if is_setup(current)
                    and current.creation.get("state") in {"queued", "starting"}
                    and current.auto_resume
                    and not getattr(current, "stop_pending", False)
                    else None
                ),
            )
            if agent is None:
                return
            pid = self.processes.launch_setup(agent)
            # The independent worker may already have progressed or failed; never reset its state.
            self.store.transition(
                agent.id,
                lambda current: (
                    {"pid": pid}
                    if current.spawn_state == "provisioning"
                    and not getattr(current, "stop_pending", False)
                    else None
                ),
            )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            if agent is not None:
                mark_failed(self.store, str(agent.id), f"Cannot start setup terminal: {exc}")

    def _launch(
        self,
        agent: Agent,
        prompt: str | None,
        *,
        restart_id: str | None = None,
        restart_identity: dict | None = None,
    ) -> bool:
        try:
            from .provisioning import with_pending_input_files
            from .sessions import Sessions

            if agent.parent_id:
                from .orchestration import reconcile_child_branch

                agent = reconcile_child_branch(self, agent)
            require_not_busy(agent)
            if restart_id is None:
                require_not_restarting(agent)
            elif str(getattr(agent, "restart_job_id", None)) != restart_id:
                raise RuntimeError("Restart ownership changed before launch")
            if agent.spawn_state not in {None, "ready"}:
                raise RuntimeError("Child workspace setup is incomplete; inspect its spawn error")
            if getattr(agent, "stop_pending", False):
                raise RuntimeError("Agent termination is pending")
            if agent.parent_id:
                from .orchestration import verify_workspace

                verify_workspace(agent)
            if restart_id is None:
                agent = Sessions(self.store).ensure_agent_portable(agent)
            if restart_id is not None and hasattr(self.processes, "launch_restart"):
                if restart_identity is None:
                    raise ValueError("Captured process identity is required for restart")
                pid = self.processes.launch_restart(agent, restart_identity)
            else:
                pid = self.processes.launch(agent, with_pending_input_files(agent, prompt))
            self.store.update(agent.id, {"pid": pid, "last_error": None})
            return True
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            log.warning("Cannot launch %s: %s", agent.id, exc)
            self.store.update(agent.id, {"pid": None, "last_error": str(exc)[:4096]})
            return False

    def recover(self) -> None:
        """Restore unscheduled sessions once; explicitly scheduled wakes use a durable outbox."""
        with self.lock:
            self.restarts.recover()
            agents, record_errors = self.store.scan_with_errors()
            for agent in agents:
                if f"{agent.id}.md" in record_errors:
                    continue
                if (agent.cleanup or {}).get("status") == "running":
                    # No completion can authorize removal after a server interruption.
                    self._fail_cleanup(agent, "Cleanup was interrupted; its outcome is unknown")
                    continue
                if agent.parent_id:
                    from .orchestration import reconcile_child_branch

                    agent = reconcile_child_branch(self, agent)
                if restarting(agent):
                    self.restarts.guard(agent)
                    continue
                if getattr(agent, "stop_pending", False):
                    try:
                        self.stop(str(agent.id))
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                        log.warning("Pending stop failed: %s", exc)
                    continue
                if (
                    f"{agent.id}.md" in record_errors
                    or not agent.managed
                    or not agent.auto_resume
                    or busy(agent)
                    or agent.status == Status.done
                ):
                    continue
                from .provisioning import reconcile

                if reconcile(self, agent):
                    continue
                if scheduled(agent):
                    self.wakes.attempt(agent)
                    continue  # Future timers stay asleep; overdue ones are delivered now.
                if agent.spawn_state not in {None, "ready"}:
                    continue
                if agent.status == Status.dormant:
                    continue
                if agent.parent_id:
                    from .orchestration import verify_workspace

                    try:
                        verify_workspace(agent)
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                        if not self.processes.alive(agent):
                            self.store.update(agent.id, {"last_error": str(exc)[:4096]})
                        continue
                if self.processes.alive(agent):
                    continue  # server restart != reboot; don't inject a duplicate prompt
                prompt = resume_prompt(agent) if agent.status == Status.running else None
                self._launch(agent, prompt)
            self.refresh()

    def wake(
        self, agent_id: str, message: str | None = None, *, preserve_child_wait: bool = False
    ) -> Agent:
        with self.lock:
            agent = self.store.get(agent_id)
            if agent.parent_id:
                from .orchestration import reconcile_child_branch

                agent = reconcile_child_branch(self, agent)
            require_not_busy(agent)
            require_not_restarting(agent)
            if not agent.managed:
                raise ValueError("observed agents must be explicitly adopted before waking")
            if agent.spawn_state not in {None, "ready"}:
                raise RuntimeError("Child workspace setup is incomplete; inspect its spawn error")
            if getattr(agent, "orchestration_stop", None) or getattr(agent, "stop_pending", False):
                raise RuntimeError("Child is stopping; wait until it has stopped")
            if agent.parent_id:
                from .orchestration import verify_workspace

                verify_workspace(agent)
            # Omitted instructions retain the safe automated-resume prompt used by
            # timers and API clients. Explicit "" means launch with no user prompt.
            prompt = resume_prompt(agent) if message is None else (message or None)
            agent = self.store.update(
                agent.id,
                {
                    "status": Status.running,
                    "wake_at": None,
                    "wait_reason": "",
                    "auto_resume": True,
                    "last_error": None,
                    "child_wait": getattr(agent, "child_wait", None)
                    if preserve_child_wait
                    else None,
                },
            )
            if self.processes.alive(agent):
                if prompt is not None:
                    try:
                        self.processes.send_prompt(agent, prompt)
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                        self.store.update(agent.id, {"last_error": str(exc)[:4096]})
            else:
                self._launch(agent, prompt)
            self.refresh()
            return self.store.get(agent.id)

    def insert_file_reference(self, agent_id: str, file_id: str) -> dict:
        # Original files may live on slow mounts; stat/map outside the global controller lock.
        ref = self.files.reference(agent_id, file_id)
        path = agent_path(ref.path)
        if any(ord(c) < 32 or ord(c) in (127, 0x2028, 0x2029) for c in path):
            raise ValueError("File path contains terminal control characters")
        text = " " + json.dumps(path, ensure_ascii=False) + " "
        with self.lock:
            agent = self.store.get(agent_id)
            require_not_busy(agent)
            require_not_restarting(agent)
            if agent.spawn_state not in {None, "ready"}:
                raise RuntimeError("Agent setup is incomplete; references cannot be inserted yet")
            if not agent.managed or not self.processes.alive(agent):
                raise RuntimeError(
                    "Agent is stopped or unmanaged; open/wake it explicitly before Insert"
                )
            if getattr(agent, "stop_pending", False) or getattr(agent, "orchestration_stop", None):
                raise RuntimeError("Agent is stopping; reference was not inserted")
            if not any(
                current.id == ref.id and current.path == ref.path
                for current in self.files.read(agent_id).files
            ):
                raise FileNotFoundError("File reference was removed before insertion")
            self.processes.paste_text(agent, text)
            return {"inserted": True, "file_id": str(ref.id), "path": path, "text": text}

    def stop(self, agent_id: str) -> Agent:
        with self.lock:
            agent = self.store.get(agent_id)
            require_not_busy(agent)
            if not agent.managed:
                raise ValueError("Swarm cannot stop an externally observed process")
            self.restarts.operator_stop(agent)
            # Persist intent first; a reboot during stop must not resurrect this process.
            agent = self.store.update(
                agent.id,
                {
                    "auto_resume": False,
                    "wake_at": None,
                    "status": Status.done if agent.status == Status.done else Status.idle,
                    "pid": None,
                    "child_wait": None,
                    "orchestration_stop": None,
                    "stop_pending": True,
                    **(
                        {
                            "spawn_state": "cancelled",
                            "activity": "Setup cancelled",
                            "creation": agent.creation
                            | {"state": "cancelled", "stage": "Setup cancelled"},
                        }
                        if agent.spawn_state == "provisioning" and getattr(agent, "creation", None)
                        else {}
                    ),
                },
            )
            self.processes.stop(agent)
            if self.processes.alive(agent):
                raise RuntimeError("Could not stop the agent; termination remains pending")
            agent = self.store.update(agent.id, {"stop_pending": False})
            self.refresh()
            return agent

    def _fail_cleanup(self, agent: Agent, error: str) -> None:
        cleanup = agent.cleanup or {}
        try:
            self.messages.cancel_cleanup(agent, cleanup.get("id"))
        except (OSError, ValueError):
            log.warning("Could not remove cleanup request for %s", agent.id, exc_info=True)
        detail = f"{error}. The agent record was kept."[:4096]
        self.store.update(
            agent.id,
            {
                "cleanup": cleanup | {"status": "failed", "error": detail},
                "last_error": detail,
                "auto_resume": False,
                "wake_at": None,
            },
        )

    @contextmanager
    def cleanup_forget(self, agent_id: str):
        """Run only for explicit forget, then hand the stopped agent to the remover under lock."""
        with self.lock:
            agent = self.store.get(agent_id)
            if not agent.cleanup_prompt:
                yield agent
                return
            require_not_busy(agent)
            require_not_restarting(agent)
            alive = self.processes.alive(agent)
            if alive and agent.status == Status.running:
                raise RuntimeError("Agent is actively running. Stop it before forgetting it.")
            # A terminal provisioning failure can leave a reserved session path but no
            # session file. There is no Pi session in which to run the cleanup prompt.
            if (
                agent.managed
                and agent.spawn_state in {"failed", "cancelled"}
                and not alive
            ):
                try:
                    if not agent.session_file:
                        raise FileNotFoundError
                    Path(agent.session_file).expanduser().lstat()
                except FileNotFoundError:
                    agent = self.store.update(
                        agent.id, {"cleanup": {"status": "skipped", "reason": "no_pi_session"}}
                    )
                    yield agent
                    return
            if (
                not agent.managed
                or agent.backend != "pi"
                or agent.spawn_state not in {None, "ready"}
                or getattr(agent, "stop_pending", False)
                or getattr(agent, "orchestration_stop", None)
                or not agent.session_id
                or session_header(agent.session_file) != agent.session_id
            ):
                raise RuntimeError(
                    "Cleanup requires a ready managed Pi session; the agent record was kept"
                )
            if agent.parent_id:
                from .orchestration import verify_workspace

                verify_workspace(agent)
            cleanup = {"id": str(uuid4()), "status": "running"}
            agent = self.store.update(
                agent.id,
                {
                    "cleanup": cleanup,
                    "auto_resume": False,
                    "wake_at": None,
                    "last_error": None,
                },
            )
            try:
                if not alive:
                    self.processes.launch(agent, None)
                    agent = self.store.get(agent.id)  # launch installs a new control epoch
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                self._fail_cleanup(agent, f"Could not start cleanup: {exc}")
                raise RuntimeError("Could not start cleanup; the agent record was kept") from exc
        try:
            self.messages.run_cleanup(agent, cleanup["id"])
            with self.lock:
                current = self.store.get(agent.id)
                if (
                    current.cleanup != cleanup
                    or current.session_file != agent.session_file
                    or current.session_id != agent.session_id
                    or current.cleanup_prompt != agent.cleanup_prompt
                    or session_header(current.session_file) != current.session_id
                    or getattr(current, "control_epoch", None)
                    != getattr(agent, "control_epoch", None)
                    or self.processes.alive(current)
                ):
                    raise RuntimeError("Agent changed during cleanup")
                agent = self.store.update(
                    agent.id,
                    {
                        "cleanup": cleanup | {"status": "completed"},
                        "status": current.status
                        if current.status != Status.running
                        else Status.idle,
                        "auto_resume": False,
                        "wake_at": None,
                        "pid": None,
                    },
                )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            with self.lock:
                current = self.store.get(agent.id)
                if current.cleanup == cleanup:
                    self._fail_cleanup(current, str(exc))
                    self.refresh()
            raise RuntimeError(f"Cleanup failed: {exc}. The agent record was kept.") from exc
        with self.lock:
            if self.store.get(agent.id) != agent:
                raise RuntimeError("Agent changed after cleanup; the agent record was kept")
            yield agent

    def forget(
        self,
        agent_id: str,
        *,
        _archive_owner: Mapping[str, Any] | None = None,
        _expected_record_sha: str | None = None,
        _archive_check: Callable[[Agent], None] | None = None,
    ) -> Agent:
        if _archive_owner is not None or _expected_record_sha is not None:
            return self._forget(
                agent_id,
                _archive_owner=_archive_owner,
                _expected_record_sha=_expected_record_sha,
                _archive_check=_archive_check,
            )
        with self.cleanup_forget(agent_id):
            return self._forget(agent_id)

    def _forget(
        self,
        agent_id: str,
        *,
        _archive_owner: Mapping[str, Any] | None = None,
        _expected_record_sha: str | None = None,
        _archive_check: Callable[[Agent], None] | None = None,
    ) -> Agent:
        """Stop an inactive owned worker and unregister it, preserving all history.

        The private archive arguments are reserved for the archive worker. They compare
        and unlink one exact, still-owned running lease without clearing the busy marker or
        invoking ordinary process-stop behavior.
        """
        with self.lock:
            agent = self.store.get(agent_id)
            if _archive_owner is not None or _expected_record_sha is not None:
                if _archive_owner is None or _expected_record_sha is None:
                    raise RuntimeError("Incomplete archive removal ownership")
                lease = getattr(agent, "agent_archive", None)
                if (
                    not isinstance(lease, dict)
                    or lease.get("request_id") != _archive_owner.get("request_id")
                    or lease.get("archive_id") != _archive_owner.get("archive_id")
                    or lease.get("status") != "running"
                ):
                    raise RuntimeError("Agent archive reservation ownership changed")
                if self.processes.alive(agent):
                    raise RuntimeError("Agent restarted while archival was in progress")

                def remove_archive_mailbox(current: Agent) -> None:
                    try:
                        self.messages.forget(current.id)
                    except (OSError, ValueError):
                        # The exact record is already unlinked under this sidecar. Mailbox
                        # cleanup is best effort and must not turn a verified archive into
                        # a failed, record-less job.
                        log.warning("Could not clear archived agent mailbox %s", current.id)

                removed = self.store.remove_if(
                    agent.id,
                    _expected_record_sha,
                    _archive_owner,
                    check=_archive_check,
                    removed=remove_archive_mailbox,
                )
                self.refresh()
                return removed

            require_not_busy(agent)
            require_not_restarting(agent)
            if agent.spawn_state == "provisioning":
                raise RuntimeError("Stop or cancel setup before forgetting this agent.")
            alive = self.processes.alive(agent)
            if alive and agent.status == Status.running:
                raise RuntimeError("Agent is actively running. Stop it before forgetting it.")
            if agent.managed:
                # Persist intent first: failed termination or a reboot must not resume work.
                agent = self.store.update(agent.id, {"auto_resume": False, "wake_at": None})
                if alive:
                    self.processes.stop(agent)
                if self.processes.alive(agent):
                    raise RuntimeError("Could not stop the agent; its dashboard record was kept.")
            # Never terminate a PID from a record; externally observed processes are not owned.
            removed = self.store.remove(agent.id)
            try:
                self.messages.forget(agent.id)
            except (OSError, ValueError):
                log.warning("Could not clear forgotten agent mailbox %s", agent.id, exc_info=True)
            self.refresh()
            return removed

    def tick(self) -> bool:
        with self.lock:
            self.restarts.recover()
            agents, record_errors = self.store.scan_with_errors()
            for agent in agents:
                if restarting(agent):
                    self.restarts.guard(agent)
                    continue
                if f"{agent.id}.md" in record_errors or busy(agent):
                    continue
                if getattr(agent, "stop_pending", False):
                    try:
                        self.stop(str(agent.id))
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                        log.warning("Pending stop failed: %s", exc)
                    continue
                from .provisioning import reconcile

                if reconcile(self, agent):
                    continue
                if self.wakes.attempt(agent):
                    continue
                fields = {}
                if agent.managed:
                    alive = self.processes.alive(agent)
                    pid = self.processes.pid(agent) if alive else None
                    if agent.pid != pid:
                        fields["pid"] = pid
                    if not alive and agent.pid and not agent.last_error and not scheduled(agent):
                        fields["last_error"] = (
                            "Agent process exited. Session retained; wake to resume."
                        )
                    session_id = session_header(agent.session_file)
                    if session_id and session_id != agent.session_id:
                        fields["session_id"] = session_id
                if fields:
                    agent = self.store.update(agent.id, fields)
                try:
                    self.messages.tick(agent)
                except (OSError, ValueError, RuntimeError):
                    log.exception("Mailbox remains queued; could not pump agent %s", agent.id)
            return self.refresh()

    def agent_limits_state(self) -> dict:
        """Read limits against one complete, authoritative registry snapshot."""
        with self.lock:
            agents, record_errors = self.store.scan_with_errors()
            if record_errors:
                raise AgentLimitsCorrupt(
                    "Registry contains unreadable records; agent limits are unavailable"
                )
            return self.agent_limits.get(count_active(agents, self.processes))

    def apply_agent_limits(self, body: object) -> dict:
        """Apply owner admission settings without starting or stopping any agent."""
        with self.lock:
            agents, record_errors = self.store.scan_with_errors()
            if record_errors:
                raise AgentLimitsCorrupt(
                    "Registry contains unreadable records; agent limits cannot be changed"
                )
            result = self.agent_limits.apply(body, count_active(agents, self.processes))
            self.refresh()
            return result

    def starred_tabs_state(self) -> dict:
        """Read user-star metadata independently of registry record health."""
        with self.lock:
            return self.starred_tabs.get()

    def apply_starred_tabs(self, body: object) -> dict:
        """Apply a user-star mutation without requiring the target to be online."""
        with self.lock:
            result = self.starred_tabs.apply(body)
            self.refresh()
            return result

    def apply_groups(self, body: object) -> dict:
        """Apply a grouping mutation against one controller-serialized registry view."""
        with self.lock:
            agents, record_errors = self.store.scan_with_errors()
            result = self.groups.apply(body, agents, records_valid=not record_errors)
            self.refresh()
            return result

    def apply_group_settings(self, body: object) -> dict:
        """Apply owner grouping policy against the same locked registry view."""
        with self.lock:
            agents, record_errors = self.store.scan_with_errors()
            result = self.groups.apply_settings(body, agents, records_valid=not record_errors)
            self.refresh()
            return result

    def refresh(self) -> bool:
        with self.lock:
            agents, record_errors = self.store.scan_with_errors()
            entries, errors = [], dict(record_errors)
            try:
                window_counts = (
                    self.processes.window_counts()
                    if hasattr(self.processes, "window_counts")
                    else {}
                )
            except (OSError, RuntimeError, subprocess.SubprocessError):
                window_counts = {}

            for agent in agents:
                try:
                    files = self.files.summary(agent.id)
                except (OSError, ValueError):
                    files = {
                        "file_count": 0,
                        "files_version": None,
                        "file_search": [],
                        "files_error": "File references could not be read",
                    }
                    errors[f"files/{agent.id}.json"] = files["files_error"]
                try:
                    messages = self.messages.summary(agent.id)
                except (OSError, ValueError):
                    messages = {
                        "message_count": 0,
                        "messages_revision": None,
                        "messages_error": "Mailbox could not be read",
                    }
                    errors[f"messages/{agent.id}.json"] = messages["messages_error"]
                entries.append(
                    agent.model_dump(mode="json")
                    | {
                        "alive": self.processes.alive(agent),
                        "tmux_extra_windows": max(0, window_counts[f"swarm-{agent.id}"] - 1)
                        if agent.managed and f"swarm-{agent.id}" in window_counts
                        else None,
                    }
                    | files
                    | messages
                )
            try:
                restart_jobs = self.restarts.list()["jobs"]
            except (OSError, ValueError):
                restart_jobs = []
                errors["restarts"] = "Restart jobs could not be read"
            try:
                notifications = self.notifications.summary()
            except (OSError, ValueError):
                notifications = {"count": 0, "revision": None}
                errors["notifications.json"] = "Notifications could not be read"
            agent_groups, grouping_settings, agent_groups_error = self.groups.refresh_with_settings(
                agents, records_valid=not record_errors
            )
            if agent_groups_error:
                errors["groups.json"] = agent_groups_error
            agent_limits = None
            agent_limits_error = None
            if record_errors:
                agent_limits_error = (
                    "Registry contains unreadable records; active managed count is unavailable"
                )
            else:
                try:
                    agent_limits = self.agent_limits.get(count_active_entries(entries))
                except AgentLimitsCorrupt:
                    agent_limits_error = "Saved agent limits could not be read"
            if agent_limits_error:
                errors["agent-limits.json"] = agent_limits_error
            starred_tabs = None
            starred_tabs_error = None
            try:
                starred_tabs = self.starred_tabs.get()
            except StarredTabsCorrupt:
                starred_tabs_error = "Saved starred tabs could not be read"
                errors["starred-tabs.json"] = starred_tabs_error
            try:
                background_activities = self.background_activities()
            except (OSError, ValueError):
                background_activities = []
                errors["background-activities"] = "Background activities could not be read"
            self.state = {
                "restart_jobs": restart_jobs,
                "background_activities": background_activities,
                "notifications": notifications,
                "agents": entries,
                "agent_groups": agent_groups,
                "grouping_settings": grouping_settings,
                "agent_groups_error": agent_groups_error,
                "grouping_settings_error": agent_groups_error,
                "agent_limits": agent_limits,
                "agent_limits_error": agent_limits_error,
                "starred_tabs": starred_tabs,
                "starred_tabs_error": starred_tabs_error,
                "errors": errors,
                "home": str(self.store.home),
                "health": self.processes.health(),
            }
            record_fingerprint = json.dumps(
                [a.model_dump(mode="json") for a in agents], sort_keys=True
            )
            if record_fingerprint != self.snapshot_fingerprint:
                self.store.snapshot(agents)
                self.snapshot_fingerprint = record_fingerprint
            fingerprint = json.dumps(self.state, sort_keys=True)
            changed = fingerprint != self.fingerprint
            self.fingerprint = fingerprint
            return changed
