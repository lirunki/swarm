"""Small synchronous wrapper around EdgeMCP's existing browser controls.

Browser controls and launching are adapted from EdgeMCP commit
c09dc257886305539ea90bc454ceda63b9b150a6. This module adds only settings,
a stable private CDP port, and route-shaped request validation; it has no MCP,
SSH, custom CDP protocol, or browser-stream implementation.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from . import edgemcp_launcher
from .edgemcp_browser import EdgeBrowser

_MAX_REQUEST = 16 * 1024
_MAX_SCREENSHOT = 8 * 1024 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class BrowserError(RuntimeError):
    """Browser launch or control failed."""


def _private_directory(path: Path) -> None:
    try:
        path.mkdir(parents=True, mode=0o700)
        created = True
    except FileExistsError:
        created = False
    if path.is_symlink() or not path.is_dir():
        raise BrowserError(f"Unsafe browser directory: {path.name}")
    if os.name != "nt":
        if created:
            path.chmod(0o700)
        info = path.stat()
        if info.st_uid != os.getuid():
            raise BrowserError(f"Unsafe browser directory owner: {path.name}")
        if stat.S_IMODE(info.st_mode) != 0o700:
            raise BrowserError(f"Unsafe browser directory mode: {path.name}")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


class RemoteBrowser:
    """Public synchronous API for Swarm's dedicated Edge/Chromium profile."""

    def __init__(
        self,
        home: str | os.PathLike[str],
        settings: Any,
        *,
        launcher: Any = edgemcp_launcher,
        browser_factory: Callable[[int], EdgeBrowser] = EdgeBrowser,
    ):
        self.home = Path(home).expanduser().resolve()
        self.root = self.home / "remote-browser"
        self.profile = self.root / "profile"
        self.state_path = self.root / "state.json"
        self.settings = settings
        self._launcher = launcher
        self._browser_factory = browser_factory
        self._browser: EdgeBrowser | None = None
        self._launch_results: dict[str, dict] = {}
        self._stop_results: dict[str, dict | None] = {}
        self._lock = threading.RLock()
        self._last_error: str | None = None

    def _config(self) -> dict[str, Any]:
        source = self.settings.config if hasattr(self.settings, "config") else self.settings
        value = source() if callable(source) else source
        if not isinstance(value, Mapping):
            raise BrowserError("Remote browser configuration is invalid")
        port = value.get("cdp_port", 0)
        if type(port) is not int or port != 0:
            raise BrowserError("cdp_port must be 0")
        return {
            "enabled": value.get("enabled") is True,
            "headless": value.get("headless") is True,
            "executable": value.get("executable", value.get("exe")),
        }

    def _read_state(self) -> dict[str, Any] | None:
        try:
            info = self.state_path.lstat()
            _private_directory(self.root)
            if self.profile.exists() or self.profile.is_symlink():
                _private_directory(self.profile)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise BrowserError("Unsafe remote browser state")
            if os.name != "nt" and (
                info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise BrowserError("Unsafe remote browser state")
            if info.st_size > 4096:
                raise BrowserError("Invalid remote browser state")
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
            port = (
                value.get("port") if isinstance(value, dict) and value.get("version") == 1 else None
            )
            browser_id = value.get("browser_id") if isinstance(value, dict) else None
            if type(port) is not int or not 1 <= port <= 65535:
                raise BrowserError("Invalid remote browser state")
            if browser_id is not None:
                try:
                    canonical_browser_id = str(UUID(browser_id))
                    if browser_id != canonical_browser_id:
                        raise ValueError("non-canonical browser ID")
                    browser_id = canonical_browser_id
                except (ValueError, AttributeError, TypeError) as exc:
                    raise BrowserError("Invalid remote browser state") from exc
            result = {"port": port, "browser_id": browser_id}
            if isinstance(value.get("process"), dict):
                result["process"] = value["process"]
            return result
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError, ValueError) as exc:
            raise BrowserError("Invalid remote browser state") from exc

    def _read_port(self) -> int | None:
        state = self._read_state()
        return state["port"] if state else None

    def _write_state(self, port: int, browser_id: str | None = None) -> None:
        _private_directory(self.root)
        temporary = self.root / f".state-{uuid4().hex}.tmp"
        value = {"version": 1, "port": port}
        identify = getattr(self._launcher, "process_identity", None)
        if identify:
            proof = identify(port, self.profile)
            if proof:
                value["process"] = proof
        if browser_id is not None:
            value["browser_id"] = str(UUID(browser_id))
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(descriptor, json.dumps(value).encode("ascii"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, self.state_path)
        if os.name != "nt":
            self.state_path.chmod(0o600)

    def _new_port(self, executable: str | None, excluded: set[int]) -> int:
        if executable == "wsl:msedge" and hasattr(self._launcher, "free_port"):
            port = self._launcher.free_port(executable=executable, excluded=excluded)
            if type(port) is not int or not 1 <= port <= 65535 or port in excluded:
                raise RuntimeError("Browser launcher returned an invalid free port")
            return port
        for _ in range(20):
            port = _free_port()
            if port not in excluded:
                return port
        raise RuntimeError("Could not choose a distinct free browser CDP port")

    def _port(self, executable: str | None = None) -> int:
        state = self._read_state()
        if state is not None:
            return state["port"]
        _private_directory(self.root)
        _private_directory(self.profile)
        port = self._new_port(executable, set())
        self._write_state(port)
        return port

    @staticmethod
    def _browser_error(exc: Exception) -> BrowserError:
        error = BrowserError(str(exc))
        # Keep the launcher's side-effect classification intact for registry
        # lifecycle handling; never infer safety from exception text.
        for attribute in ("definite", "started", "code"):
            if hasattr(exc, attribute):
                setattr(error, attribute, getattr(exc, attribute))
        return error

    def discovery(self) -> dict:
        """List local browser choices without creating profiles or launching processes."""
        return self._launcher.discover_browsers()

    def status(self) -> dict:
        """Report state without launching or attaching pychrome."""
        with self._lock:
            config = self._config()
            if not config["enabled"]:
                return {
                    "enabled": False,
                    "running": False,
                    "state": "disabled",
                    "error": self._last_error,
                }
            state = self._read_state()
            if state is None:
                return {"enabled": True, "running": False, "state": "stopped", "error": None}
            try:
                identity = self._launcher.probe_identity(state["port"])
                if identity is not None and (
                    state["browser_id"] is None or identity["browser_id"] != state["browser_id"]
                ):
                    raise RuntimeError(f"CDP port {state['port']} belongs to an unowned browser")
            except (RuntimeError, ValueError) as exc:
                self._last_error = str(exc)
                return {
                    "enabled": True,
                    "running": False,
                    "state": "error",
                    "error": self._last_error,
                }
            if identity is None:
                physical = getattr(self._launcher, "process_state", None)
                if physical:
                    args = (state["port"], self.profile)
                    outcome = (
                        physical(*args, state["process"])
                        if state.get("process")
                        else physical(*args)
                    )
                    if outcome != "gone":
                        return {
                            "enabled": True,
                            "running": False,
                            "state": "error",
                            "error": "CDP unreachable; dedicated process exit is unverified",
                        }
            self._last_error = None
            running = identity is not None
            return {
                "enabled": True,
                "running": running,
                "state": "running" if running else "stopped",
                "error": None,
                **({"browser": identity["browser"]} if identity else {}),
            }

    def launch(self, request_id: Any | None = None) -> dict:
        """Explicitly launch (or reuse) the dedicated browser."""
        with self._lock:
            config = self._config()
            if not config["enabled"]:
                raise BrowserError("Remote browser is disabled")
            key = str(request_id) if request_id is not None else None
            if key is not None and key in self._launch_results:
                if self.status()["running"]:
                    return dict(self._launch_results[key])
                self._launch_results.pop(key, None)
            state = self._read_state()
            try:
                if state is None:
                    port = self._port(config["executable"])
                    state = {"port": port, "browser_id": None}
                else:
                    port = state["port"]
                    if state["browser_id"] is None:
                        # Only unbound saved state may move to a fresh candidate.
                        # Keep owned state intact: the launcher must validate its
                        # recorded identity before reusing or rejecting the port.
                        port = self._new_port(config["executable"], {port})
                        self._write_state(port, None)
                        state = {"port": port, "browser_id": None}
            except (RuntimeError, ValueError, OSError) as exc:
                self._last_error = str(exc)
                raise self._browser_error(exc) from exc
            expected_browser_id = state["browser_id"]
            attempted_ports = {port}
            _private_directory(self.profile)
            # Windows may reserve a port between PowerShell's temporary bind
            # and Edge opening its CDP listener. Give WSL Edge a larger bounded
            # retry budget because each candidate is selected in Windows' socket
            # namespace; keep native launch retries conservative.
            max_attempts = 20 if config["executable"] == "wsl:msedge" else 5
            for attempt in range(max_attempts):
                try:
                    launched = self._launcher.launch(
                        port,
                        executable=config["executable"],
                        profile=self.profile,
                        headless=config["headless"],
                        expected_browser_id=expected_browser_id,
                    )
                    break
                except (RuntimeError, ValueError, OSError) as exc:
                    can_relocate = (
                        expected_browser_id is None
                        and getattr(exc, "code", None) == "port_occupied"
                        and getattr(exc, "definite", None) is True
                        and getattr(exc, "started", None) is False
                        and attempt < max_attempts - 1
                    )
                    if can_relocate:
                        try:
                            port = self._new_port(config["executable"], attempted_ports)
                            attempted_ports.add(port)
                            # Persist the replacement before crossing the launch
                            # boundary. The profile remains the same and no owned
                            # browser identity is invented or carried forward.
                            self._write_state(port, None)
                            expected_browser_id = None
                            continue
                        except (RuntimeError, ValueError, OSError) as selection_error:
                            exc = selection_error
                    self._write_state(port, expected_browser_id)
                    self._last_error = str(exc)
                    raise self._browser_error(exc) from exc
            try:
                returned_browser_id = launched.get("browser_id")
                browser_id = str(UUID(returned_browser_id))
                if returned_browser_id != browser_id:
                    raise ValueError("non-canonical browser ID")
            except (ValueError, AttributeError, TypeError) as exc:
                self._last_error = "Browser launcher returned an invalid browser identity"
                raise BrowserError(self._last_error) from exc
            self._write_state(port, browser_id)
            result = {
                "running": True,
                "started": bool(launched.get("started")),
                "browser": launched.get("browser", ""),
            }
            self._last_error = None
            if key is not None:
                if len(self._launch_results) >= 256:
                    self._launch_results.pop(next(iter(self._launch_results)))
                self._launch_results[key] = dict(result)
            return result

    def stop(self, request_id: Any) -> dict:
        """Gracefully stop only the browser identity recorded in dedicated state."""
        key = str(request_id)
        with self._lock:
            if key in self._stop_results:
                previous = self._stop_results[key]
                if previous is None:
                    raise BrowserError(
                        "Browser stop outcome is uncertain; check status with a new request"
                    )
                return dict(previous)

            state = self._read_state()
            if state is None:
                self._detach_controls()
                result = {"running": False, "stopped": False}
                self._remember_stop(key, result)
                return result
            browser_id = state["browser_id"]
            if browser_id is None:
                raise BrowserError("Remote browser state has no owned browser identity")
            try:
                identity = self._launcher.probe_identity(state["port"])
            except (RuntimeError, ValueError) as exc:
                raise BrowserError(str(exc)) from exc
            if identity is None:
                physical = getattr(self._launcher, "process_state", None)
                args = (state["port"], self.profile)
                outcome = (
                    (physical(*args, state["process"]) if state.get("process") else physical(*args))
                    if physical
                    else "gone"
                )
                if outcome != "gone":
                    raise BrowserError(
                        "CDP is unreachable but process exit is unverified; close the dedicated browser manually or request verified force"
                    )
                self._detach_controls()
                result = {"running": False, "stopped": False}
                self._last_error = None
                self._remember_stop(key, result)
                return result
            if identity["browser_id"] != browser_id:
                self._last_error = f"CDP port {state['port']} belongs to an unowned browser"
                raise BrowserError(self._last_error)

            # Mark the request before any potentially ambiguous I/O. A retry in this
            # process must never send Browser.close again, even if a new browser has
            # since appeared on the retained port.
            self._remember_stop(key, None)
            self._detach_controls()
            try:
                result = self._launcher.stop_browser(state["port"], browser_id, timeout=5)
            except (RuntimeError, ValueError, OSError) as exc:
                raise BrowserError(str(exc)) from exc
            self._stop_results[key] = dict(result)
            self._last_error = result.get("error")
            return result

    def remove(self, request_id: Any, *, force: bool = False) -> dict:
        """Close the owned browser without touching its profile or foreign listeners."""
        with self._lock:
            state = self._read_state()
            if state is None:
                self._detach_controls()
                return {"running": False}
            physical = getattr(self._launcher, "process_state", None)

            def proof() -> str:
                if not physical:
                    return "unknown"
                if state.get("process"):
                    return physical(state["port"], self.profile, state["process"])
                return physical(state["port"], self.profile)

            def endpoint_gone() -> bool:
                try:
                    identity = self._launcher.probe_identity(state["port"])
                except (RuntimeError, ValueError, OSError):
                    return False
                # A dead launch wrapper does not prove its delegated browser
                # exited. Without a recorded UUID, any endpoint is ambiguous.
                return identity is None or (
                    state["browser_id"] is not None
                    and identity["browser_id"] != state["browser_id"]
                )

            def confirmed_gone() -> bool:
                return proof() == "gone" and endpoint_gone()

            if confirmed_gone():
                self._detach_controls()
                return {"running": False}
            try:
                if state["browser_id"] is None:
                    owns = getattr(self._launcher, "owns_listener", None)
                    args = (state["port"], self.profile)

                    def owns_current() -> bool:
                        if not owns:
                            return False
                        return (
                            owns(*args, state["process"]) if state.get("process") else owns(*args)
                        )

                    if owns_current():
                        identity = self._launcher.probe_identity(state["port"])
                        if identity and owns_current():
                            self._write_state(state["port"], identity["browser_id"])
                            state = self._read_state()
                result = self.stop(request_id)
                deadline = time.monotonic() + 2
                while proof() == "alive" and time.monotonic() < deadline:
                    time.sleep(0.05)
                if proof() == "alive":
                    raise BrowserError(
                        "Dedicated browser process is still alive; retry Remove or request verified force with a new request_id"
                    )
                # A browser UUID and successful close provide graceful proof;
                # an unfinished launch without an identity needs physical proof.
                if state["browser_id"] is None:
                    raise BrowserError("Pending launch process ownership is unknown")
                if not endpoint_gone():
                    raise BrowserError("Owned browser exit could not be confirmed; entry retained")
                return result
            except (BrowserError, RuntimeError, ValueError, OSError):
                if confirmed_gone():
                    self._detach_controls()
                    return {"running": False}
                if not force:
                    raise
                helper = getattr(self._launcher, "force_stop", None)
                if helper is None:
                    raise BrowserError(
                        "Force ownership verification is unavailable; close the dedicated browser manually"
                    ) from None
                try:
                    if state.get("process"):
                        helper(state["port"], self.profile, state["process"])
                    else:
                        helper(state["port"], self.profile)
                except (RuntimeError, ValueError, OSError) as exc:
                    raise BrowserError(str(exc)) from exc
                if not confirmed_gone():
                    raise BrowserError("Forced browser exit could not be confirmed; entry retained")
                self._detach_controls()
                return {"running": False, "forced": True}

    def _remember_stop(self, key: str, result: dict | None) -> None:
        if len(self._stop_results) >= 256:
            self._stop_results.pop(next(iter(self._stop_results)))
        self._stop_results[key] = None if result is None else dict(result)

    def _detach_controls(self) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None

    @staticmethod
    def _payload(value: Any) -> dict:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("Request data must be an object")
        try:
            encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, UnicodeError) as exc:
            raise ValueError("Request data must be JSON-compatible") from exc
        if len(encoded) > _MAX_REQUEST:
            raise ValueError("Request data must not exceed 16384 bytes")
        return value

    @staticmethod
    def _target(data: dict) -> str:
        target = data.get("target_id")
        if not isinstance(target, str) or not target:
            raise ValueError("target_id must be a non-empty string")
        return target

    @staticmethod
    def _ratio(value: Any, message: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
            raise ValueError(message)
        return float(value)

    def _controls(self) -> EdgeBrowser:
        status = self.status()
        if not status["enabled"] or not status["running"]:
            raise BrowserError(status.get("error") or "Remote browser is not running")
        if self._browser is None:
            state = self._read_state()
            if state is None or state["browser_id"] is None:
                raise BrowserError("Remote browser is not owned")
            self._browser = self._browser_factory(state["port"])
        return self._browser

    def request(self, action: str, body: Any = None, *, query: Any = None) -> dict | bytes:
        """Run one EdgeMCP Remote Web action and return JSON data or screenshot PNG."""
        with self._lock:
            if not self._config()["enabled"]:
                raise BrowserError("Remote browser is disabled")
            if body is not None and query is not None:
                raise ValueError("Supply body or query, not both")
            data = self._payload(query if query is not None else body)
            allowed = {
                "tabs",
                "screenshot",
                "new",
                "select",
                "close",
                "back",
                "forward",
                "reload",
                "resize",
                "click",
                "drag",
                "text",
                "key",
                "copy",
            }
            if not isinstance(action, str) or action not in allowed:
                raise ValueError("Unsupported browser action")

            resize: tuple[str, int, int] | None = None
            if action == "resize":
                if set(data) != {"target_id", "width", "height"}:
                    raise ValueError("resize requires only target_id, width, and height")
                target = self._target(data)
                width, height = data.get("width"), data.get("height")
                if type(width) is not int or not 320 <= width <= 3840:
                    raise ValueError("width must be an integer from 320 to 3840")
                if type(height) is not int or not 240 <= height <= 2160:
                    raise ValueError("height must be an integer from 240 to 2160")
                if width * height > 8_294_400:
                    raise ValueError("width times height must not exceed 8294400")
                resize = (target, width, height)

            controls = self._controls()
            if action == "tabs":
                return controls.tabs()
            if action == "screenshot":
                content = controls.screenshot(self._target(data))
                if not isinstance(content, bytes) or not content.startswith(_PNG_SIGNATURE):
                    raise BrowserError("Browser screenshot was not a PNG")
                if len(content) > _MAX_SCREENSHOT:
                    raise BrowserError("Browser screenshot exceeds the 8 MiB API limit")
                return content
            if action == "new":
                url = data.get("url")
                if not isinstance(url, str) or not url.strip() or len(url) > 4096:
                    raise ValueError("url must contain 1-4096 characters")
                parsed = urlsplit(url)
                if parsed.scheme not in ("http", "https") or not parsed.hostname:
                    raise ValueError("url must use http or https")
                if parsed.username is not None or parsed.password is not None:
                    raise ValueError("url must not contain user information")
                return controls.new(url)

            if resize is not None:
                return controls.resize(*resize)

            target = self._target(data)
            if action == "select":
                return controls.select(target)
            if action == "close":
                return controls.close_tab(target)
            if action in ("back", "forward", "reload", "copy"):
                return getattr(controls, action)(target)
            if action == "click":
                message = "x_ratio and y_ratio must be numbers from 0 to 1"
                return controls.click(
                    target,
                    self._ratio(data.get("x_ratio"), message),
                    self._ratio(data.get("y_ratio"), message),
                )
            if action == "drag":
                start, end = data.get("start"), data.get("end")
                if not isinstance(start, dict) or not isinstance(end, dict):
                    raise ValueError("start and end must be coordinate objects")
                message = "drag coordinates must be numbers from 0 to 1"
                values = [
                    self._ratio(start.get("x_ratio"), message),
                    self._ratio(start.get("y_ratio"), message),
                    self._ratio(end.get("x_ratio"), message),
                    self._ratio(end.get("y_ratio"), message),
                ]
                return controls.drag(target, *values)
            if action == "text":
                text = data.get("text")
                if not isinstance(text, str) or not text or len(text) > 4096:
                    raise ValueError("text must contain 1-4096 characters")
                return controls.text(target, text)
            if action == "key":
                key, modifiers = data.get("key"), data.get("modifiers", [])
                if not isinstance(key, str) or not key or len(key) > 32:
                    raise ValueError("key must contain 1-32 characters")
                if not isinstance(modifiers, list) or any(
                    modifier not in ("ctrl", "alt", "shift", "meta") for modifier in modifiers
                ):
                    raise ValueError("Invalid modifiers")
                return controls.key(target, key, modifiers)
            raise ValueError("Unsupported browser action")

    def close(self) -> None:
        """Detach pychrome callbacks; intentionally leave the browser running."""
        with self._lock:
            if self._browser is not None:
                try:
                    owned = self.status()["running"]
                except BrowserError:
                    owned = False
                if owned:
                    self._browser.close()
                self._browser = None
