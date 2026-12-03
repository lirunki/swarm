import base64
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import UUID

import pytest

from swarm import edgemcp_launcher
from swarm.edgemcp_browser import EdgeBrowser
from swarm.remote_browser import BrowserError, RemoteBrowser


class FakeLauncher:
    def __init__(self):
        self.launches = []
        self.probes = []
        self.version = None
        self.browser_id = None
        self.next_browser_id = "11111111-1111-4111-8111-111111111111"
        self.stops = []
        self.stop_error = None

    def probe(self, port):
        identity = self.probe_identity(port)
        return identity["browser"] if identity else None

    def probe_identity(self, port, timeout=1):
        self.probes.append(port)
        if self.version is None:
            return None
        return {"browser": self.version, "browser_id": self.browser_id}

    def launch(self, port, **options):
        self.launches.append((port, options))
        expected = options.get("expected_browser_id")
        if self.version is not None and expected != self.browser_id:
            raise RuntimeError("CDP port belongs to a different browser")
        self.version = "Chromium/Fake"
        self.browser_id = self.next_browser_id
        return {
            "started": len(self.launches) == 1,
            "already_running": len(self.launches) != 1,
            "browser": self.version,
            "browser_id": self.browser_id,
        }

    def stop_browser(self, port, browser_id, timeout=5):
        self.stops.append((port, browser_id, timeout))
        if self.stop_error is not None:
            raise RuntimeError(self.stop_error)
        if self.version is not None and self.browser_id != browser_id:
            raise RuntimeError("CDP port belongs to a different browser")
        stopped = self.version is not None
        self.version = None
        self.browser_id = None
        return {"running": False, "stopped": stopped}


class Domain:
    def __init__(self, tab, name):
        object.__setattr__(self, "tab", tab)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "callbacks", {})

    def __setattr__(self, name, value):
        if callable(value):
            self.callbacks[name] = value
        else:
            object.__setattr__(self, name, value)

    def __getattr__(self, method):
        def call(**kwargs):
            self.tab.calls.append((self.name, method, kwargs))
            if self.name == "Runtime" and method == "evaluate":
                expression = kwargs["expression"]
                if "window.innerWidth" in expression:
                    value = {"width": 800, "height": 600}
                elif "window.getSelection" in expression:
                    value = "copied text"
                else:
                    value = 1
                return {"result": {"value": value}}
            if self.name == "Page" and method == "captureScreenshot":
                return {"data": base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()}
            if self.name == "Page" and method == "getNavigationHistory":
                return {
                    "entries": [
                        {"id": 10, "url": "https://before.test/"},
                        {"id": 11, "url": "https://after.test/"},
                    ],
                    "currentIndex": 1,
                }
            return {}

        return call


class FakeTab:
    def __init__(self, target_id, url="https://example.test/", title="Example"):
        self.id, self.type = target_id, "page"
        self._kwargs = {"id": target_id, "type": "page", "url": url, "title": title}
        self.calls = []
        self.started = False
        self.stopped = False
        self.Page = Domain(self, "Page")
        self.Runtime = Domain(self, "Runtime")
        self.Input = Domain(self, "Input")

    def start(self):
        self.started = True
        self.stopped = False

    def stop(self):
        self.stopped = True

    def wait(self, timeout):
        self.calls.append(("Tab", "wait", {"timeout": timeout}))


class FakePychromeBrowser:
    def __init__(self, owner, url):
        self.owner, self.url = owner, url

    def list_tab(self, timeout=None):
        return list(self.owner.tabs.values())

    def activate_tab(self, target_id, timeout=None):
        self.owner.activated.append((target_id, timeout))

    def new_tab(self, url=None, timeout=None):
        tab = FakeTab("new-page", url, "")
        self.owner.tabs[tab.id] = tab
        return tab

    def close_tab(self, target_id, timeout=None):
        self.owner.closed.append((target_id, timeout))
        self.owner.tabs.pop(target_id)


class FakePychrome:
    def __init__(self):
        self.tabs = {"page-1": FakeTab("page-1")}
        self.activated = []
        self.closed = []
        self.urls = []

    def Browser(self, url):
        self.urls.append(url)
        return FakePychromeBrowser(self, url)


@pytest.fixture
def harness(tmp_path):
    settings = {"enabled": True, "headless": True, "executable": "/browser", "cdp_port": 0}
    launcher = FakeLauncher()
    pychrome = FakePychrome()
    remote = RemoteBrowser(
        tmp_path,
        settings,
        launcher=launcher,
        browser_factory=lambda port: EdgeBrowser(port, pychrome),
    )
    return remote, launcher, pychrome


def test_disabled_status_does_not_probe_import_or_create_state(tmp_path):
    launcher = FakeLauncher()
    remote = RemoteBrowser(tmp_path, {"enabled": False, "cdp_port": 0}, launcher=launcher)

    assert remote.status() == {
        "enabled": False,
        "running": False,
        "state": "disabled",
        "error": None,
    }
    with pytest.raises(BrowserError, match="disabled"):
        remote.launch()
    with pytest.raises(BrowserError, match="disabled"):
        remote.request("tabs")
    assert launcher.probes == launcher.launches == []
    assert not (tmp_path / "remote-browser").exists()


def test_launch_uses_stable_private_state_and_fixed_profile(harness, tmp_path, monkeypatch):
    remote, launcher, _ = harness
    monkeypatch.setenv("EDGE_PROFILE_DIR", str(tmp_path / "personal"))

    first = remote.launch("same-request")
    again = remote.launch("same-request")
    other = remote.launch("other-request")

    assert (
        first
        == again
        == {
            "running": True,
            "started": True,
            "browser": "Chromium/Fake",
        }
    )
    assert other == {"running": True, "started": False, "browser": "Chromium/Fake"}
    assert len(launcher.launches) == 2
    port, options = launcher.launches[0]
    assert 1 <= port <= 65535
    assert options == {
        "executable": "/browser",
        "profile": tmp_path / "remote-browser" / "profile",
        "headless": True,
        "expected_browser_id": None,
    }
    state = json.loads((tmp_path / "remote-browser/state.json").read_text())
    assert state["browser_id"] == "11111111-1111-4111-8111-111111111111"
    assert str(options["profile"]) != os.environ["EDGE_PROFILE_DIR"]
    assert (tmp_path / "remote-browser").stat().st_mode & 0o777 == 0o700
    assert options["profile"].stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "remote-browser/state.json").stat().st_mode & 0o777 == 0o600
    assert remote.status()["running"] is True
    assert remote.status()["browser"] == "Chromium/Fake"


def test_fresh_launch_relocates_after_definite_preflight_port_collision(tmp_path, monkeypatch):
    ports = iter([41001, 41002])
    monkeypatch.setattr("swarm.remote_browser._free_port", lambda: next(ports))

    class CollisionLauncher(FakeLauncher):
        def __init__(self):
            super().__init__()
            self.spawns = 0

        def launch(self, port, **options):
            if port == 41001:
                self.launches.append((port, options))
                raise edgemcp_launcher.BrowserPortOccupied("occupied")
            self.spawns += 1
            return super().launch(port, **options)

    launcher = CollisionLauncher()
    remote = RemoteBrowser(
        tmp_path, {"enabled": True, "headless": False, "cdp_port": 0}, launcher=launcher
    )

    result = remote.launch("same-launch")

    assert result["running"] is True
    assert [port for port, _options in launcher.launches] == [41001, 41002]
    assert launcher.spawns == 1
    assert json.loads(remote.state_path.read_text()) == {
        "version": 1,
        "port": 41002,
        "browser_id": "11111111-1111-4111-8111-111111111111",
    }
    assert remote.launch("same-launch") == result
    assert launcher.spawns == 1


@pytest.mark.parametrize("executable", ["/chromium", "/msedge", "wsl:msedge"])
def test_launch_relocates_after_port_collision_with_saved_unbound_state(
    tmp_path, monkeypatch, executable
):
    saved_port, first_port, replacement_port = 42500, 42501, 42502
    ports = iter([first_port, replacement_port])
    monkeypatch.setattr("swarm.remote_browser._free_port", lambda: next(ports))

    class CollisionLauncher:
        def __init__(self):
            self.launches = []
            self.free_ports = []
            self.browser_id = None

        def probe_identity(self, port, timeout=1):
            if self.browser_id is None:
                return None
            assert port == replacement_port
            return {"browser": "Microsoft Edge/Fake", "browser_id": self.browser_id}

        def free_port(self, *, executable=None, excluded=None):
            assert executable == "wsl:msedge"
            self.free_ports.append(set(excluded))
            return next(ports)

        def launch(self, port, **options):
            self.launches.append((port, options))
            if len(self.launches) == 1:
                raise edgemcp_launcher.BrowserPortOccupied("occupied")
            self.browser_id = "11111111-1111-4111-8111-111111111111"
            return {
                "started": True,
                "already_running": False,
                "browser": "Microsoft Edge/Fake",
                "browser_id": "11111111-1111-4111-8111-111111111111",
            }

    launcher = CollisionLauncher()
    remote = RemoteBrowser(
        tmp_path,
        {"enabled": True, "headless": False, "cdp_port": 0, "executable": executable},
        launcher=launcher,
    )
    remote._write_state(saved_port)

    result = remote.launch("saved-collision")

    assert result["running"] is True
    assert [port for port, _options in launcher.launches] == [first_port, replacement_port]
    assert launcher.launches[0][1]["expected_browser_id"] is None
    assert launcher.launches[1][1]["expected_browser_id"] is None
    assert json.loads(remote.state_path.read_text()) == {
        "version": 1,
        "port": replacement_port,
        "browser_id": "11111111-1111-4111-8111-111111111111",
    }
    if executable == "wsl:msedge":
        assert launcher.free_ports == [{saved_port}, {first_port}]
    assert remote.launch("saved-collision") == result
    assert len(launcher.launches) == 2


def test_wsl_selects_windows_port_before_first_launch(tmp_path):
    events = []
    port = 42700

    class WslLauncher:
        def free_port(self, *, executable=None, excluded=None):
            events.append(("select", executable, set(excluded or ())))
            return port

        def launch(self, selected_port, **_options):
            events.append(("launch", selected_port))
            return {
                "started": True,
                "already_running": False,
                "browser": "Microsoft Edge/Fake",
                "browser_id": "11111111-1111-4111-8111-111111111111",
            }

    remote = RemoteBrowser(
        tmp_path,
        {"enabled": True, "headless": False, "cdp_port": 0, "executable": "wsl:msedge"},
        launcher=WslLauncher(),
    )

    assert remote.launch()["running"] is True
    assert events == [("select", "wsl:msedge", set()), ("launch", port)]
    assert json.loads(remote.state_path.read_text())["port"] == port


def test_saved_unbound_state_selects_available_port_before_launch(tmp_path, monkeypatch):
    old_port, available_port = 42701, 42702
    launcher = FakeLauncher()
    remote = RemoteBrowser(
        tmp_path,
        {"enabled": True, "headless": False, "cdp_port": 0},
        launcher=launcher,
    )
    remote._write_state(old_port)
    selected = []

    def choose(executable, excluded):
        selected.append((executable, set(excluded)))
        return available_port

    monkeypatch.setattr(remote, "_new_port", choose)

    assert remote.launch()["running"] is True
    assert selected == [(None, {old_port})]
    assert [port for port, _options in launcher.launches] == [available_port]
    assert json.loads(remote.state_path.read_text())["port"] == available_port


def test_wsl_launch_retries_more_than_five_windows_port_collisions(tmp_path):
    ports = iter(range(42600, 42608))

    class WslCollisionLauncher:
        def __init__(self):
            self.launches = []
            self.selected = []

        def free_port(self, *, executable=None, excluded=None):
            assert executable == "wsl:msedge"
            excluded = set(excluded or ())
            while True:
                port = next(ports)
                if port not in excluded:
                    self.selected.append((port, excluded))
                    return port

        def launch(self, port, **options):
            self.launches.append((port, options))
            if len(self.launches) <= 6:
                raise edgemcp_launcher.wsl_edge.WslEdgeLaunchError(
                    "The requested Windows loopback port is occupied",
                    started=False,
                    definite=True,
                    code="port_occupied",
                )
            return {
                "started": True,
                "already_running": False,
                "browser": "Microsoft Edge/Fake",
                "browser_id": "11111111-1111-4111-8111-111111111111",
            }

    launcher = WslCollisionLauncher()
    remote = RemoteBrowser(
        tmp_path,
        {"enabled": True, "headless": False, "cdp_port": 0, "executable": "wsl:msedge"},
        launcher=launcher,
    )

    assert remote.launch()["running"] is True
    assert [port for port, _options in launcher.launches] == list(range(42600, 42607))
    assert len(launcher.selected) == 7
    assert json.loads(remote.state_path.read_text())["port"] == 42606


def test_fresh_launch_stops_after_five_occupied_candidates(tmp_path, monkeypatch):
    ports = iter([42001, 42002, 42003, 42004, 42005])
    monkeypatch.setattr("swarm.remote_browser._free_port", lambda: next(ports))

    class OccupiedLauncher(FakeLauncher):
        def launch(self, port, **options):
            self.launches.append((port, options))
            raise edgemcp_launcher.BrowserPortOccupied(f"occupied {port}")

    launcher = OccupiedLauncher()
    remote = RemoteBrowser(tmp_path, {"enabled": True, "cdp_port": 0}, launcher=launcher)

    with pytest.raises(BrowserError, match="occupied 42005") as caught:
        remote.launch()

    assert [port for port, _options in launcher.launches] == [42001, 42002, 42003, 42004, 42005]
    assert caught.value.definite is True
    assert caught.value.started is False
    assert caught.value.code == "port_occupied"
    assert json.loads(remote.state_path.read_text()) == {"version": 1, "port": 42005}


def test_uncertain_or_started_launch_failure_never_relocates(tmp_path, monkeypatch):
    monkeypatch.setattr("swarm.remote_browser._free_port", lambda: 43001)

    class UncertainLauncher(FakeLauncher):
        def launch(self, port, **options):
            self.launches.append((port, options))
            error = RuntimeError("launch timed out")
            error.definite = False
            error.started = True
            error.code = "port_occupied"
            raise error

    launcher = UncertainLauncher()
    remote = RemoteBrowser(tmp_path, {"enabled": True, "cdp_port": 0}, launcher=launcher)

    with pytest.raises(BrowserError, match="timed out") as caught:
        remote.launch()

    assert [port for port, _options in launcher.launches] == [43001]
    assert caught.value.definite is False and caught.value.started is True
    assert json.loads(remote.state_path.read_text())["port"] == 43001


def test_owned_state_foreign_port_is_refused_without_relocation(harness, monkeypatch):
    remote, launcher, _ = harness
    remote.launch()
    original_state = remote.state_path.read_bytes()
    launcher.browser_id = "33333333-3333-4333-8333-333333333333"
    monkeypatch.setattr(
        "swarm.remote_browser._free_port",
        lambda: pytest.fail("an owned state must not select a replacement port"),
    )

    with pytest.raises(BrowserError, match="different browser"):
        remote.launch("foreign-binding")

    assert remote.state_path.read_bytes() == original_state
    assert len(launcher.launches) == 2


def test_owned_collision_never_relocates(harness, monkeypatch):
    remote, launcher, _ = harness
    remote.launch()
    saved = remote.state_path.read_bytes()
    port = remote._read_port()
    monkeypatch.setattr(remote, "_new_port", lambda *args: pytest.fail("owned port moved"))
    assert remote._port() == port

    def occupied(*args, **kwargs):
        assert args == (port,)
        assert kwargs["expected_browser_id"] == launcher.browser_id
        raise edgemcp_launcher.BrowserPortOccupied("owned port occupied")

    monkeypatch.setattr(launcher, "launch", occupied)
    with pytest.raises(BrowserError, match="owned port occupied"):
        remote.launch()
    assert remote.state_path.read_bytes() == saved


def test_remove_force_after_graceful_failure_passes_exact_proof(harness, monkeypatch):
    remote, launcher, _ = harness
    saved_proof = {"pid": 123, "birth": "456", "exe": "/browser", "session": "owned-session"}
    launcher.process_identity = lambda port, profile: saved_proof
    remote.launch()
    state = remote._read_state()
    marker = remote.profile / "keep.txt"
    marker.write_text("profile data")
    events = []
    physical = "alive"

    def process_state(*args):
        assert args == (state["port"], remote.profile, saved_proof)
        return physical

    def stop(port, browser_id, timeout=5):
        events.append(("graceful", port, browser_id, timeout))
        raise RuntimeError("graceful close failed")

    def force(*args):
        nonlocal physical
        assert args == (state["port"], remote.profile, saved_proof)
        events.append(("force", args))
        physical = "gone"
        launcher.version = None

    monkeypatch.setattr(launcher, "process_state", process_state, raising=False)
    monkeypatch.setattr(launcher, "stop_browser", stop)
    monkeypatch.setattr(launcher, "force_stop", force, raising=False)
    assert remote.remove("force-request", force=True) == {"running": False, "forced": True}
    assert events == [
        ("graceful", state["port"], state["browser_id"], 5),
        ("force", (state["port"], remote.profile, saved_proof)),
    ]
    assert marker.read_text() == "profile data"
    assert remote._read_state() == state


def test_remove_foreign_force_refusal_retains_profile_and_state(harness, monkeypatch):
    remote, launcher, _ = harness
    remote.launch()
    state = remote._read_state()
    saved = remote.state_path.read_bytes()
    marker = remote.profile / "keep.txt"
    marker.write_text("profile data")
    launcher.browser_id = "33333333-3333-4333-8333-333333333333"
    monkeypatch.setattr(launcher, "process_state", lambda *args: "unknown", raising=False)
    calls = []

    def refuse(*args):
        calls.append(args)
        raise RuntimeError("Foreign process; refuse force")

    monkeypatch.setattr(launcher, "force_stop", refuse, raising=False)
    with pytest.raises(BrowserError, match="refuse force"):
        remote.remove("foreign-force", force=True)
    assert calls == [(state["port"], remote.profile)]
    assert launcher.stops == []
    assert marker.read_text() == "profile data"
    assert remote.state_path.read_bytes() == saved


def test_remove_unknown_without_force_helper_never_kills(harness, monkeypatch):
    remote, launcher, _ = harness
    remote.launch()
    saved = remote.state_path.read_bytes()
    launcher.version = None
    monkeypatch.setattr(launcher, "process_state", lambda *args: "unknown", raising=False)
    monkeypatch.setattr(os, "kill", lambda *args: pytest.fail("unsafe PID kill"))
    with pytest.raises(BrowserError, match="verification is unavailable"):
        remote.remove("unknown-force", force=True)
    assert launcher.stops == []
    assert remote.profile.is_dir()
    assert remote.state_path.read_bytes() == saved


def test_remove_gone_pending_launch_succeeds_without_force(harness, monkeypatch):
    remote, launcher, _ = harness
    remote._port()
    saved = remote.state_path.read_bytes()
    assert remote._read_state()["browser_id"] is None
    monkeypatch.setattr(launcher, "process_state", lambda *args: "gone", raising=False)
    monkeypatch.setattr(
        launcher, "force_stop", lambda *args: pytest.fail("unexpected force"), raising=False
    )
    assert remote.remove("gone-pending") == {"running": False}
    assert launcher.stops == launcher.launches == []
    assert launcher.probes == [remote._read_state()["port"]]
    assert remote.profile.is_dir()
    assert remote.state_path.read_bytes() == saved


def test_remove_dead_wrapper_live_owned_endpoint_closes_gracefully(harness, monkeypatch):
    remote, launcher, _ = harness
    remote.launch()
    state = remote._read_state()
    monkeypatch.setattr(launcher, "process_state", lambda *args: "gone", raising=False)
    assert remote.remove("dead-wrapper") == {"running": False, "stopped": True}
    assert launcher.stops == [(state["port"], state["browser_id"], 5)]
    assert launcher.version is None


@pytest.mark.parametrize("force, initial_proof", [(False, "gone"), (False, "unknown"), (True, "alive")])
def test_remove_wrapper_gone_owned_endpoint_survives_close(harness, monkeypatch, force, initial_proof):
    remote, launcher, _ = harness
    remote.launch()
    saved = remote.state_path.read_bytes()
    physical = initial_proof
    calls = []

    def stop(*args, **kwargs):
        calls.append("graceful")
        if force:
            raise RuntimeError("graceful close failed")
        return {"running": False, "stopped": True}

    def kill_wrapper(*args):
        nonlocal physical
        calls.append("force-wrapper")
        physical = "gone"

    monkeypatch.setattr(launcher, "process_state", lambda *args: physical, raising=False)
    monkeypatch.setattr(launcher, "stop_browser", stop)
    monkeypatch.setattr(launcher, "force_stop", kill_wrapper, raising=False)
    monkeypatch.setattr(os, "kill", lambda *args: pytest.fail("unexpected process kill"))
    with pytest.raises(BrowserError, match="exit could not be confirmed; entry retained"):
        remote.remove("surviving-delegate", force=force)
    assert calls == (["graceful", "force-wrapper"] if force else ["graceful"])
    assert launcher.version is not None
    assert remote.state_path.read_bytes() == saved


def test_remove_dead_wrapper_foreign_listener_is_not_stopped(harness, monkeypatch):
    remote, launcher, _ = harness
    remote.launch()
    launcher.browser_id = "33333333-3333-4333-8333-333333333333"
    monkeypatch.setattr(launcher, "process_state", lambda *args: "gone", raising=False)
    monkeypatch.setattr(launcher, "stop_browser", lambda *args, **kwargs: pytest.fail("foreign close"))
    monkeypatch.setattr(launcher, "force_stop", lambda *args: pytest.fail("foreign kill"), raising=False)
    assert remote.remove("foreign-after-wrapper", force=True) == {"running": False}
    assert launcher.version is not None


@pytest.mark.parametrize("probe_error", [False, True])
def test_remove_dead_wrapper_unknown_endpoint_retains_state(harness, monkeypatch, probe_error):
    remote, launcher, _ = harness
    remote._port()
    saved = remote.state_path.read_bytes()
    monkeypatch.setattr(launcher, "process_state", lambda *args: "gone", raising=False)
    if probe_error:
        def fail_probe(*args):
            raise OSError("CDP probe failed")
        monkeypatch.setattr(launcher, "probe_identity", fail_probe)
    else:
        launcher.version = "Chromium/Unknown"
        launcher.browser_id = "33333333-3333-4333-8333-333333333333"
    with pytest.raises(BrowserError):
        remote.remove("unknown-endpoint")
    assert launcher.stops == []
    assert remote.state_path.read_bytes() == saved


@pytest.mark.parametrize("after_close", [False, True])
def test_remove_dead_wrapper_probe_error_retains_owned_state(harness, monkeypatch, after_close):
    remote, launcher, _ = harness
    remote.launch()
    saved = remote.state_path.read_bytes()
    probe = launcher.probe_identity
    stop = launcher.stop_browser
    closed = False

    def probe_identity(*args):
        if not after_close or closed:
            raise RuntimeError("CDP identity unavailable")
        return probe(*args)

    def stop_browser(*args, **kwargs):
        nonlocal closed
        result = stop(*args, **kwargs)
        closed = True
        return result

    monkeypatch.setattr(launcher, "process_state", lambda *args: "gone", raising=False)
    monkeypatch.setattr(launcher, "probe_identity", probe_identity)
    monkeypatch.setattr(launcher, "stop_browser", stop_browser)
    with pytest.raises(BrowserError):
        remote.remove("probe-error")
    assert len(launcher.stops) == int(after_close)
    assert remote.state_path.read_bytes() == saved


@pytest.mark.parametrize("physical", ["unknown", "gone"])
def test_remove_verified_cdp_close_succeeds(harness, monkeypatch, physical):
    remote, launcher, _ = harness
    remote.launch()
    monkeypatch.setattr(launcher, "process_state", lambda *args: physical, raising=False)
    assert remote.remove("verified-close") == {"running": False, "stopped": True}
    assert len(launcher.stops) == 1


def test_actual_edgemcp_adapter_tabs_selection_screenshot_and_input(harness):
    remote, _, pychrome = harness
    remote.launch()

    assert remote.request("tabs") == {
        "tabs": [{"id": "page-1", "url": "https://example.test/", "title": "Example"}],
        "selected": None,
    }
    assert remote.request("select", {"target_id": "page-1"}) == {"ok": True}
    assert pychrome.activated == [("page-1", 5)]
    tab = pychrome.tabs["page-1"]
    assert set(tab.Runtime.callbacks) == {
        "executionContextCreated",
        "executionContextDestroyed",
        "executionContextsCleared",
    }
    assert remote.request("screenshot", query={"target_id": "page-1"}).startswith(b"\x89PNG")
    assert remote.request("copy", {"target_id": "page-1"}) == {"text": "copied text"}

    remote.request("click", {"target_id": "page-1", "x_ratio": 0.5, "y_ratio": 0.25})
    mouse = [
        kwargs
        for domain, method, kwargs in tab.calls
        if domain == "Input" and method == "dispatchMouseEvent"
    ]
    assert [(event["type"], event["x"], event["y"]) for event in mouse[-2:]] == [
        ("mousePressed", 400, 150),
        ("mouseReleased", 400, 150),
    ]

    remote.request(
        "drag",
        {
            "target_id": "page-1",
            "start": {"x_ratio": 0, "y_ratio": 0},
            "end": {"x_ratio": 1, "y_ratio": 1},
        },
    )
    mouse = [
        kwargs
        for domain, method, kwargs in tab.calls
        if domain == "Input" and method == "dispatchMouseEvent"
    ]
    assert [event["type"] for event in mouse[-3:]] == [
        "mousePressed",
        "mouseMoved",
        "mouseReleased",
    ]

    remote.request("text", {"target_id": "page-1", "text": "hello"})
    remote.request("key", {"target_id": "page-1", "key": "a", "modifiers": ["ctrl"]})
    keys = [
        kwargs
        for domain, method, kwargs in tab.calls
        if domain == "Input" and method == "dispatchKeyEvent"
    ]
    assert [event["type"] for event in keys[-2:]] == ["keyDown", "keyUp"]
    assert keys[-2]["text"] == ""


def test_tabs_missing_or_invalid_constructor_metadata_falls_back_to_empty_strings(harness):
    remote, _, pychrome = harness
    remote.launch()
    pychrome.tabs["page-1"]._kwargs = {"url": object(), "title": None}
    pychrome.tabs["page-2"] = FakeTab("page-2")
    del pychrome.tabs["page-2"]._kwargs

    result = remote.request("tabs")

    assert result["tabs"] == [
        {"id": "page-1", "url": "", "title": ""},
        {"id": "page-2", "url": "", "title": ""},
    ]
    assert all(
        isinstance(tab["url"], str) and isinstance(tab["title"], str) for tab in result["tabs"]
    )


def test_screenshot_response_is_bounded_to_8_mib(harness, monkeypatch):
    remote, _, _ = harness
    remote.launch()
    controls = remote._controls()
    oversized = b"\x89PNG\r\n\x1a\n" + b"x" * (8 * 1024 * 1024)
    monkeypatch.setattr(controls, "screenshot", lambda _target_id: oversized)

    with pytest.raises(BrowserError, match="8 MiB"):
        remote.request("screenshot", {"target_id": "page-1"})


def test_tab_lifecycle_navigation_and_close_only_detaches(harness):
    remote, _, pychrome = harness
    remote.launch()

    made = remote.request("new", {"url": "https://example.test/new"})
    assert made == {"id": "new-page", "url": "https://example.test/new"}
    new_tab = pychrome.tabs["new-page"]
    remote.request("back", {"target_id": "new-page"})
    remote.request("forward", {"target_id": "new-page"})
    remote.request("reload", {"target_id": "new-page"})
    assert [
        (method, kwargs.get("entryId"))
        for domain, method, kwargs in new_tab.calls
        if method == "navigateToHistoryEntry"
    ] == [
        ("navigateToHistoryEntry", 10),
    ]

    remote.close()
    assert new_tab.stopped is True
    assert pychrome.closed == []  # detaching does not close a tab or browser
    assert remote.status()["running"] is True

    remote.request("close", {"target_id": "new-page"})
    assert pychrome.closed == [("new-page", 10)]


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://u:p@example.test/",
        "",
    ],
)
def test_remote_web_route_validation_rejects_unsafe_urls(harness, url):
    remote, _, _ = harness
    remote.launch()
    with pytest.raises(ValueError):
        remote.request("new", {"url": url})


def test_remote_web_route_validation_is_bounded_and_fixed(harness):
    remote, _, _ = harness
    remote.launch()

    with pytest.raises(ValueError, match="16384"):
        remote.request("text", {"target_id": "page-1", "text": "x" * 17000})
    with pytest.raises(ValueError, match="1-4096"):
        remote.request("text", {"target_id": "page-1", "text": ""})
    with pytest.raises(ValueError, match="numbers from 0 to 1"):
        remote.request("click", {"target_id": "page-1", "x_ratio": True, "y_ratio": 0})
    with pytest.raises(ValueError, match="Invalid modifiers"):
        remote.request("key", {"target_id": "page-1", "key": "x", "modifiers": ["super"]})
    with pytest.raises(ValueError, match="Unsupported"):
        remote.request("eval", {"target_id": "page-1", "expression": "document.cookie"})


def test_stop_helper_sends_browser_close_on_verified_browser_websocket(monkeypatch):
    browser_id = "88888888-8888-4888-8888-888888888888"
    identity = {"browser": "Chromium/123", "browser_id": browser_id}
    probes = iter([identity, None])
    sent = []

    class Connection:
        def send(self, payload):
            sent.append(json.loads(payload))

        def close(self):
            sent.append("closed")

    connections = []

    def connect(url, **options):
        connections.append((url, options))
        return Connection()

    monkeypatch.setattr(edgemcp_launcher, "probe_identity", lambda port, timeout=1: next(probes))
    import websocket

    monkeypatch.setattr(websocket, "create_connection", connect)

    assert edgemcp_launcher.stop_browser(49150, browser_id) == {
        "running": False,
        "stopped": True,
    }
    assert connections == [
        (
            f"ws://127.0.0.1:49150/devtools/browser/{browser_id}",
            {"timeout": 5, "suppress_origin": True, "http_proxy_host": None},
        )
    ]
    assert sent == [{"id": 1, "method": "Browser.close", "params": {}}, "closed"]


def test_launcher_keeps_one_attempt_and_accepts_chromium(tmp_path, monkeypatch):
    executable = tmp_path / "chromium"
    executable.write_bytes(b"\x7fELFfake")
    executable.chmod(0o700)
    profile = tmp_path / "profile"
    process = type("Process", (), {"pid": 1234, "poll": lambda self: None})()
    commands = []
    identity = {
        "browser": "Chromium/123",
        "browser_id": "22222222-2222-4222-8222-222222222222",
    }
    probes = iter([None, identity, identity])

    monkeypatch.setattr(
        edgemcp_launcher,
        "probe_identity",
        lambda port, timeout=1: next(probes),
    )
    monkeypatch.setattr(
        edgemcp_launcher.subprocess,
        "Popen",
        lambda command, **options: commands.append((command, options)) or process,
    )
    port = 49151
    edgemcp_launcher._ATTEMPTS.pop((port, str(profile.resolve())), None)
    edgemcp_launcher._READY.discard((port, str(profile.resolve())))

    first = edgemcp_launcher.launch(
        port,
        executable=str(executable),
        profile=profile,
        headless=True,
        timeout=1,
    )
    second = edgemcp_launcher.launch(
        port,
        executable=str(executable),
        profile=profile,
        headless=True,
        timeout=1,
    )

    assert first["started"] is True
    assert first["browser_id"] == identity["browser_id"]
    assert second["started"] is False and second["already_running"] is True
    assert len(commands) == 1
    command, options = commands[0]
    assert f"--remote-debugging-port={port}" in command
    assert "--remote-debugging-address=127.0.0.1" in command
    assert f"--user-data-dir={profile.resolve()}" in command
    assert "--headless=new" in command
    if "ANDROID_ROOT" in os.environ and sys.platform != "win32":
        for flag in (
            "--single-process",
            "--no-zygote",
            "--disable-gpu",
            "--disable-gpu-compositing",
        ):
            assert flag in command
    else:
        assert "--single-process" not in command
    assert "DevToolsActivePort" not in " ".join(command)
    assert options["shell"] is False


def test_stop_detaches_controls_and_closes_only_the_owned_browser(harness):
    remote, launcher, pychrome = harness
    remote.launch()
    remote.request("select", {"target_id": "page-1"})

    result = remote.stop("stop-owned")

    assert result == {"running": False, "stopped": True}
    assert pychrome.tabs["page-1"].stopped is True
    assert len(launcher.stops) == 1
    assert launcher.stops[0][1] == "11111111-1111-4111-8111-111111111111"
    assert remote.profile.exists()


def test_stop_uses_owned_state_even_if_configuration_was_disabled(harness):
    remote, launcher, _ = harness
    remote.launch()
    remote.settings["enabled"] = False

    assert remote.status()["running"] is False
    assert remote.stop("disabled-but-owned") == {"running": False, "stopped": True}
    assert len(launcher.stops) == 1


def test_stop_already_off_is_idempotent_without_dispatch(harness):
    remote, launcher, _ = harness
    remote.launch()
    launcher.version = None
    launcher.browser_id = None

    first = remote.stop("already-off")
    again = remote.stop("already-off")

    assert first == again == {"running": False, "stopped": False}
    assert launcher.stops == []


def test_stop_foreign_identity_never_dispatches(harness):
    remote, launcher, _ = harness
    remote.launch()
    launcher.browser_id = "33333333-3333-4333-8333-333333333333"

    with pytest.raises(BrowserError, match="unowned browser"):
        remote.stop("foreign")

    assert launcher.stops == []


def test_stop_receipt_cannot_stop_a_new_browser_on_exact_retry(harness):
    remote, launcher, _ = harness
    remote.launch()
    stopped = remote.stop("stable-stop-request")
    launcher.version = "Chromium/New"
    launcher.browser_id = "55555555-5555-4555-8555-555555555555"

    assert remote.stop("stable-stop-request") == stopped
    assert len(launcher.stops) == 1
    assert launcher.version == "Chromium/New"


def test_uncertain_stop_is_never_automatically_resent(harness):
    remote, launcher, _ = harness
    remote.launch()
    launcher.stop_error = "Browser stop could not be confirmed"

    with pytest.raises(BrowserError, match="could not be confirmed"):
        remote.stop("uncertain-stop")
    launcher.stop_error = None
    with pytest.raises(BrowserError, match="outcome is uncertain"):
        remote.stop("uncertain-stop")

    assert len(launcher.stops) == 1


def test_foreign_browser_identity_refuses_status_launch_and_controls(harness):
    remote, launcher, pychrome = harness
    remote.launch("owned")
    launcher.browser_id = "33333333-3333-4333-8333-333333333333"

    status = remote.status()
    assert status["running"] is False and status["state"] == "error"
    assert "unowned browser" in status["error"]
    with pytest.raises(BrowserError, match="unowned browser"):
        remote.request("tabs")
    with pytest.raises(BrowserError, match="different browser"):
        remote.launch("another")
    assert pychrome.urls == []

    launcher.browser_id = json.loads(remote.state_path.read_text())["browser_id"]
    remote.request("select", {"target_id": "page-1"})
    launcher.browser_id = "33333333-3333-4333-8333-333333333333"
    remote.close()
    assert pychrome.tabs["page-1"].stopped is False


def test_legacy_port_only_state_refuses_preexisting_listener(tmp_path):
    root = tmp_path / "remote-browser"
    profile = root / "profile"
    profile.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    profile.chmod(0o700)
    state_path = root / "state.json"
    state_path.write_text(json.dumps({"version": 1, "port": 49152}), encoding="ascii")
    state_path.chmod(0o600)
    launcher = FakeLauncher()
    launcher.version = "Chromium/Fake"
    launcher.browser_id = "44444444-4444-4444-8444-444444444444"
    remote = RemoteBrowser(
        tmp_path,
        {"enabled": True, "headless": True, "cdp_port": 0},
        launcher=launcher,
    )

    status = remote.status()
    assert status["running"] is False and status["state"] == "error"
    with pytest.raises(BrowserError, match="different browser"):
        remote.launch()
    assert launcher.launches


def test_cached_launch_checks_liveness_and_receipts_are_bounded(harness):
    remote, launcher, _ = harness
    first = remote.launch("cached")
    launcher.version = None
    launcher.next_browser_id = "55555555-5555-4555-8555-555555555555"

    replacement = remote.launch("cached")

    assert first["started"] is True
    assert replacement["started"] is False
    assert len(launcher.launches) == 2
    assert json.loads(remote.state_path.read_text())["browser_id"] == launcher.next_browser_id

    for number in range(300):
        remote.launch(f"receipt-{number}")
    assert len(remote._launch_results) == 256
    assert "cached" not in remote._launch_results
    assert "receipt-0" not in remote._launch_results
    assert "receipt-299" in remote._launch_results


def test_probe_identity_validates_websocket_url_and_probe_keeps_string_api():
    browser_id = "66666666-6666-4666-8666-666666666666"

    class Handler(BaseHTTPRequestHandler):
        websocket_port_offset = 0

        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
            content = json.dumps(
                {
                    "Browser": "Chromium/123",
                    "webSocketDebuggerUrl": (
                        f"ws://127.0.0.1:{self.server.server_port + self.websocket_port_offset}"
                        f"/devtools/browser/{browser_id}"
                    ),
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, _format, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert edgemcp_launcher.probe_identity(server.server_port) == {
            "browser": "Chromium/123",
            "browser_id": str(UUID(browser_id)),
        }
        assert edgemcp_launcher.probe(server.server_port) == "Chromium/123"
        Handler.websocket_port_offset = 1
        with pytest.raises(RuntimeError, match="not a ready browser CDP endpoint"):
            edgemcp_launcher.probe_identity(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_native_launcher_classifies_occupied_preflight_without_spawning(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    spawned = []
    monkeypatch.setattr(
        edgemcp_launcher,
        "probe_identity",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("not CDP")),
    )
    monkeypatch.setattr(
        edgemcp_launcher.subprocess,
        "Popen",
        lambda *_args, **_kwargs: spawned.append(True),
    )
    key = (49154, str(profile.resolve()))
    edgemcp_launcher._ATTEMPTS.pop(key, None)
    edgemcp_launcher._READY.discard(key)

    with pytest.raises(edgemcp_launcher.BrowserPortOccupied) as caught:
        edgemcp_launcher.launch(key[0], executable=None, profile=profile)

    assert caught.value.definite is True
    assert caught.value.started is False
    assert caught.value.code == "port_occupied"
    assert spawned == []


def test_native_launcher_relocatable_when_port_races_with_browser_spawn(tmp_path, monkeypatch):
    import errno

    profile = tmp_path / "profile"
    monkeypatch.setattr(edgemcp_launcher, "probe_identity", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(edgemcp_launcher, "_find_browser", lambda _executable: "/browser")
    monkeypatch.setattr(edgemcp_launcher, "_port_is_locally_available", lambda _port: True)
    monkeypatch.setattr(
        edgemcp_launcher.subprocess,
        "Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(errno.EADDRINUSE, "occupied")),
    )
    key = (49155, str(profile.resolve()))
    edgemcp_launcher._ATTEMPTS.pop(key, None)
    edgemcp_launcher._READY.discard(key)

    with pytest.raises(edgemcp_launcher.BrowserPortOccupied) as caught:
        edgemcp_launcher.launch(key[0], executable="/browser", profile=profile)

    assert caught.value.code == "port_occupied"
    assert caught.value.definite is True
    assert caught.value.started is False


def test_launcher_rejects_unrecorded_existing_browser(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    identity = {
        "browser": "Chromium/123",
        "browser_id": "77777777-7777-4777-8777-777777777777",
    }
    monkeypatch.setattr(edgemcp_launcher, "probe_identity", lambda port, timeout=1: identity)
    key = (49153, str(profile.resolve()))
    edgemcp_launcher._ATTEMPTS.pop(key, None)
    edgemcp_launcher._READY.discard(key)

    with pytest.raises(RuntimeError, match="unowned browser"):
        edgemcp_launcher.launch(
            key[0],
            executable=None,
            profile=profile,
            expected_browser_id=None,
        )
    reused = edgemcp_launcher.launch(
        key[0],
        executable=None,
        profile=profile,
        expected_browser_id=identity["browser_id"],
    )
    assert reused["already_running"] is True


@pytest.mark.parametrize("failure_name", ["TimeoutException", "CallMethodException"])
def test_capture_read_only_fallback_handles_android_surface_failures(harness, failure_name):
    import pychrome

    remote, launcher, fake = harness
    setattr(fake, failure_name, getattr(pychrome, failure_name))
    remote.launch("capture-fallback")
    calls = []

    def capture(**kwargs):
        calls.append(kwargs)
        if kwargs["fromSurface"]:
            raise getattr(pychrome, failure_name)("sensitive raw diagnostic")
        return {"data": base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()}

    object.__setattr__(fake.tabs["page-1"].Page, "captureScreenshot", capture)
    assert remote.request("screenshot", query={"target_id": "page-1"}).startswith(b"\x89PNG")
    assert [call["fromSurface"] for call in calls] == [True, False]
    assert [call["_timeout"] for call in calls] == [10, 5]
    assert not any(domain == "Input" for domain, _, _ in fake.tabs["page-1"].calls)


def test_capture_exhausted_timeout_is_sanitized_and_detaches(harness):
    import pychrome

    from swarm.edgemcp_browser import ScreenshotUnavailable

    remote, launcher, fake = harness
    fake.TimeoutException = pychrome.TimeoutException
    remote.launch("capture-timeout")
    calls = []

    def capture(**kwargs):
        calls.append(kwargs)
        raise pychrome.TimeoutException("secret browser diagnostic")

    object.__setattr__(fake.tabs["page-1"].Page, "captureScreenshot", capture)
    with pytest.raises(ScreenshotUnavailable, match="foreground") as error:
        remote.request("screenshot", query={"target_id": "page-1"})
    assert "secret browser diagnostic" not in str(error.value)
    assert len(calls) == 2
    assert fake.tabs["page-1"].stopped
