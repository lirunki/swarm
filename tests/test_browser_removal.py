"""Removal regressions: fake CDP/processes only; never launch a real browser."""

from uuid import uuid4

import pytest
from test_browser_registry import FakeControls, FakeLauncher, operation

from swarm import edgemcp_launcher, wsl_edge
from swarm.browser_registry import BrowserRegistry, BrowserRegistryConflict
from swarm.remote_browser import BrowserError


@pytest.fixture
def removal(tmp_path):
    launcher = FakeLauncher()
    launcher.physical = "alive"
    launcher.process_state = lambda *args: launcher.physical
    registry = BrowserRegistry(tmp_path, {}, launcher=launcher, browser_factory=FakeControls)
    launched = registry.launch(operation(0, name="Dedicated", executable=None, headless=True))
    return registry, launcher, launched["operation"]["browser_id"]


def test_pending_before_launch_with_no_process_can_remove(tmp_path, monkeypatch):
    from swarm.browser_registry import BrowserRegistryUncertain
    from swarm.remote_browser import RemoteBrowser

    launcher = FakeLauncher()
    registry = BrowserRegistry(tmp_path, {}, launcher=launcher, browser_factory=FakeControls)

    def fail_before_launch(*args):
        raise BrowserError("interrupted before launch")

    monkeypatch.setattr(RemoteBrowser, "launch", fail_before_launch)
    with pytest.raises(BrowserRegistryUncertain):
        registry.launch(operation(0, name="Interrupted", executable=None, headless=True))
    browser_id = registry._read()["browsers"][0]["id"]
    assert registry.remove(operation(0, id=browser_id))["browsers"] == []
    assert launcher.launches == []
    assert launcher.stops == []


@pytest.mark.parametrize("action", ["launch", "stop"])
def test_pending_launch_gone_resolves_receipts(removal, action):
    registry, launcher, browser_id = removal
    with registry._lock():
        state = registry._read()
        state["receipts"][0].update(status="pending", revision=None, action=action)
        registry._write(state)
    launcher.physical = "gone"
    launcher.identities.clear()  # Both launcher and owned CDP have exited.
    assert registry.remove(operation(1, id=browser_id))["browsers"] == []
    assert all(r["status"] == "completed" for r in registry._read()["receipts"])
    assert len(launcher.launches) == 1
    assert launcher.stops == []


def test_unreachable_alive_retains_entry_and_force_needs_new_uuid(removal):
    registry, launcher, browser_id = removal
    launcher.identities.clear()
    request = operation(1, id=browser_id)
    with pytest.raises(BrowserError, match="unverified"):
        registry.remove(request)
    with pytest.raises(BrowserRegistryConflict, match="different payload"):
        registry.remove({**request, "force": True})
    assert registry._read()["browsers"]


def test_force_unregisters_when_restart_ownership_cannot_be_verified(removal):
    registry, launcher, browser_id = removal
    launcher.identities.clear()
    launcher.force_stop = lambda *args: (_ for _ in ()).throw(
        RuntimeError(
            "Cannot verify process ownership after controller restart. "
            "Close the dedicated browser manually, then retry Remove; profile files are preserved."
        )
    )
    profile = registry._manager(registry._read()["browsers"][0]).profile

    result = registry.remove(operation(1, id=browser_id, force=True))

    assert result["browsers"] == []
    assert profile.exists()


def test_verified_force_only_and_preserves_profile(removal):
    registry, launcher, browser_id = removal
    launcher.identities.clear()
    calls = []

    def force(*args):
        calls.append(args)
        launcher.physical = "gone"

    launcher.force_stop = force
    profile = registry._manager(registry._read()["browsers"][0]).profile
    assert registry.remove(operation(1, id=browser_id, force=True))["browsers"] == []
    assert len(calls) == 1
    assert profile.exists()


def test_foreign_listener_is_not_followed_after_owned_exit(removal):
    registry, launcher, browser_id = removal
    port = next(iter(launcher.identities))
    launcher.identities[port]["browser_id"] = str(uuid4())
    with pytest.raises(BrowserError, match="unowned"):
        registry.remove(operation(1, id=browser_id))
    assert launcher.stops == []
    launcher.physical = "gone"
    assert registry.remove(operation(1, id=browser_id))["browsers"] == []
    assert launcher.stops == []


def test_running_pending_launch_adopts_only_verified_listener(removal):
    registry, launcher, browser_id = removal
    manager = registry._manager(registry._read()["browsers"][0])
    manager._write_state(manager._read_state()["port"])
    launcher.owns_listener = lambda *args: True
    original = launcher.stop_browser

    def stop(*args, **kwargs):
        result = original(*args, **kwargs)
        launcher.physical = "gone"
        return result

    launcher.stop_browser = stop
    assert registry.remove(operation(1, id=browser_id))["browsers"] == []
    assert len(launcher.launches) == 1
    assert len(launcher.stops) == 1


def test_stale_request_never_stops(removal):
    registry, launcher, browser_id = removal
    with pytest.raises(BrowserRegistryConflict, match="stale"):
        registry.remove(operation(0, id=browser_id, force=True))
    assert launcher.stops == []


def test_stop_alias_unregisters(removal):
    registry, launcher, browser_id = removal
    original = launcher.stop_browser

    def stop(*args, **kwargs):
        result = original(*args, **kwargs)
        launcher.physical = "gone"
        return result

    launcher.stop_browser = stop
    assert registry.stop(operation(1, id=browser_id))["browsers"] == []


def test_restart_force_verifies_birth_executable_and_exact_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(edgemcp_launcher, "_ATTEMPTS", {})
    saved = {"pid": 123, "birth": "456", "exe": "/browser"}
    identity = {**saved, "args": [f"--user-data-dir={tmp_path}".encode()]}
    monkeypatch.setattr(edgemcp_launcher, "_linux_identity", lambda pid: identity)
    calls = []
    monkeypatch.setattr(edgemcp_launcher.os, "pidfd_open", lambda pid: 999)
    monkeypatch.setattr(edgemcp_launcher.os, "close", lambda fd: None)

    def kill(fd, sig):
        calls.append((fd, sig))
        identity["birth"] = "new-process"

    monkeypatch.setattr(edgemcp_launcher.signal, "pidfd_send_signal", kill)
    edgemcp_launcher.force_stop(9222, tmp_path, saved)
    assert len(calls) == 1
    identity.update(saved, args=[f"--user-data-dir={tmp_path}-foreign".encode()])
    with pytest.raises(RuntimeError, match="no kill"):
        edgemcp_launcher.force_stop(9222, tmp_path, saved)
    assert len(calls) == 1


def test_force_without_saved_proof_never_signals(monkeypatch, tmp_path):
    monkeypatch.setattr(edgemcp_launcher, "_ATTEMPTS", {})
    monkeypatch.setattr(edgemcp_launcher.os, "kill", lambda *args: pytest.fail("unsafe kill"))
    with pytest.raises(RuntimeError, match="Close the dedicated browser manually"):
        edgemcp_launcher.force_stop(9222, tmp_path)


def test_wsl_force_refuses_unknown_without_windows_actions(monkeypatch):
    inspections = []

    def inspect(*args, **kwargs):
        inspections.append(kwargs)
        return {"state": "unknown", "pid": None, "birth": None}

    monkeypatch.setattr(wsl_edge, "_inspect", inspect)
    handle = wsl_edge.WindowsEdgeHandle(123, 456, "dedicated", "msedge", 9222, "a" * 16)
    with pytest.raises(RuntimeError, match="no process was killed"):
        handle.force_stop()
    assert inspections == [{"stop": True}]
    assert "Stop-Process -Force" in wsl_edge._FORCE_SCRIPT
    assert "$ownerBirth -ne $birthValue" in wsl_edge._FORCE_SCRIPT
    assert "Get-AuthenticodeSignature" in wsl_edge._FORCE_SCRIPT
