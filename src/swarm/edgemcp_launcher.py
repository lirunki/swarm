"""EdgeMCP's dedicated browser launcher, adapted for explicit settings.

Adapted from EdgeMCP commit c09dc257886305539ea90bc454ceda63b9b150a6.
The browser intentionally outlives this process. Retained launch attempts prevent
retrying a slow launch from creating a second browser.
"""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from . import paths, wsl_edge
from .browser_settings import BrowserSettings

_LOCK = threading.Lock()
_ATTEMPTS: dict[tuple[int, str], object] = {}
_READY: set[tuple[int, str]] = set()

_LINUX_BROWSER_COMMANDS = (
    (
        "Microsoft Edge",
        (
            "msedge",
            "microsoft-edge",
            "microsoft-edge-stable",
            "msedge-stable",
            "msedge-beta",
        ),
    ),
    ("Google Chrome", ("google-chrome", "google-chrome-stable", "googlechrome")),
    ("Chromium", ("chromium-browser", "chromium")),
)
_LINUX_BROWSER_DIRECTORIES = ("/usr/bin", "/usr/local/bin", "/snap/bin")
_WSL_EDGE_PATHS = (
    "/mnt/c/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
    "/mnt/c/Program Files/Microsoft/Edge/Application/msedge.exe",
)


class DefiniteLaunchFailure(RuntimeError):
    """The launch is proven not to have left a browser running."""

    definite = True
    started = False


class BrowserPortOccupied(DefiniteLaunchFailure):
    """The requested port was occupied before this launch could start."""

    code = "port_occupied"


def _validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("CDP port must be an integer from 1 to 65535")
    return port


def canonical_cdp_host(host: str = "127.0.0.1") -> str:
    """Return one canonical, explicit CDP IP address (with localhost as an alias)."""
    if host == "localhost":
        return "127.0.0.1"
    if not isinstance(host, str) or not host or "%" in host:
        raise ValueError("CDP host must be an IP address")
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError("CDP host must be an IP address") from exc
    if address.is_unspecified or address.is_multicast or str(address) == "255.255.255.255":
        raise ValueError("CDP host must be a unicast IP address")
    return str(address)


def _http_authority(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _local_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _port_is_locally_available(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            # Reuse closed TCP connections, not an active listener. Without this,
            # a just-stopped browser's TIME_WAIT connections look like a live port.
            if sys.platform != "win32":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False


def free_port(*, executable: str | None = None, excluded: set[int] | None = None) -> int:
    """Choose a currently free launch port in the browser's host namespace."""
    excluded = excluded or set()
    if executable != wsl_edge.SENTINEL:
        for _ in range(20):
            candidate = _local_free_port()
            if candidate not in excluded:
                return candidate
    else:
        # A WSL socket chosen on Linux need not be free on Windows. Ask Windows
        # first, then reject candidates which are simultaneously busy in WSL.
        # Windows can return ports from dynamic/excluded ranges which its later
        # Edge bind rejects; sample a bounded number of alternatives.
        for _ in range(20):
            candidate = wsl_edge.choose_port()
            if candidate not in excluded and _port_is_locally_available(candidate):
                return candidate
    raise DefiniteLaunchFailure("Could not choose a free browser CDP port")


def _allowed_advertised_host(advertised: str | None, requested: str) -> bool:
    if advertised == "localhost":
        return True
    try:
        address = ipaddress.ip_address(advertised or "")
    except ValueError:
        return False
    return str(address) == requested or address.is_loopback


def _lexical_absolute(path: str | os.PathLike[str]) -> Path:
    """Make a path absolute without resolving a browser wrapper symlink."""
    expanded = Path(path).expanduser()
    return expanded if expanded.is_absolute() else Path.cwd() / expanded


def _native_header(path: Path) -> tuple[Path, bytes] | None:
    """Read only the header of a resolved regular file without following its final link."""
    try:
        target = path.resolve(strict=True)
        descriptor = os.open(
            target,
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
        )
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return None
            return target, os.read(descriptor, 128)
        finally:
            os.close(descriptor)
    except (OSError, RuntimeError):
        return None


def _launchable_path(path: str | os.PathLike[str], *, platform: str | None = None) -> Path | None:
    """Validate the ultimate file but retain the supplied wrapper path."""
    platform = platform or sys.platform
    supplied = _lexical_absolute(path)
    if platform != "win32" and supplied.suffix.lower() in {".exe", ".cmd", ".bat"}:
        return None
    native = _native_header(supplied)
    if native is None:
        return None
    target, header = native
    if platform == "win32":
        supported = target.suffix.lower() == ".exe" and header.startswith(b"MZ")
    elif platform == "darwin":
        supported = header[:4] in {
            b"\xfe\xed\xfa\xce",
            b"\xce\xfa\xed\xfe",
            b"\xfe\xed\xfa\xcf",
            b"\xcf\xfa\xed\xfe",
            b"\xca\xfe\xba\xbe",
            b"\xbe\xba\xfe\xca",
        } or BrowserSettings._sane_shebang(header)
    else:
        supported = header.startswith(b"\x7fELF") or BrowserSettings._sane_shebang(header)
    if not supported or (platform != "win32" and not os.access(supplied, os.X_OK)):
        return None
    return supplied


def _rooted(root: Path, absolute: str) -> Path:
    return Path(absolute) if root == Path("/") else root / absolute.lstrip("/")


def _wsl_powershell_available(environ: dict[str, str], root: Path, search_path: str | None) -> bool:
    path_value = search_path if search_path is not None else environ.get("PATH")
    if shutil.which("powershell.exe", path=path_value):
        return True
    for candidate in (
        "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/pwsh.exe",
    ):
        try:
            if _rooted(root, candidate).is_file():
                return True
        except OSError:
            pass
    return False


def discover_browsers(
    *,
    platform: str | None = None,
    environ: dict[str, str] | None = None,
    search_path: str | None = None,
    root: str | os.PathLike[str] = "/",
) -> dict[str, list[dict[str, object]]]:
    """Discover launchable local browsers without launching or probing any of them."""
    platform = platform or sys.platform
    environ = dict(os.environ if environ is None else environ)
    root_path = Path(root)
    browsers: list[dict[str, object]] = []
    unavailable: list[dict[str, object]] = []
    seen: set[str] = set()

    def add(name: str, candidate: str | os.PathLike[str]) -> None:
        path = _launchable_path(candidate, platform=platform)
        if path is None or str(path) in seen:
            return
        seen.add(str(path))
        browsers.append({"name": name, "executable": str(path), "supported": True})

    if platform == "win32":
        for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            if environ.get(variable):
                add(
                    "Microsoft Edge",
                    Path(environ[variable]) / "Microsoft/Edge/Application/msedge.exe",
                )
        for name, command in (("Microsoft Edge", "msedge.exe"), ("Google Chrome", "chrome.exe")):
            found = shutil.which(
                command, path=search_path if search_path is not None else environ.get("PATH")
            )
            if found:
                add(name, found)
        return {"browsers": browsers, "unavailable": unavailable}

    if platform == "darwin":
        for name, candidate in (
            ("Microsoft Edge", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            ("Google Chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            (
                "Microsoft Edge",
                Path.home() / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ),
        ):
            add(name, candidate)
        for name, command in (
            ("Microsoft Edge", "microsoft-edge"),
            ("Google Chrome", "google-chrome"),
            ("Chromium", "chromium"),
        ):
            found = shutil.which(
                command, path=search_path if search_path is not None else environ.get("PATH")
            )
            if found:
                add(name, found)
        return {"browsers": browsers, "unavailable": unavailable}

    path_value = search_path if search_path is not None else environ.get("PATH")
    for name, commands in _LINUX_BROWSER_COMMANDS:
        for command in commands:
            found = shutil.which(command, path=path_value)
            if found:
                add(name, found)
            for directory in _LINUX_BROWSER_DIRECTORIES:
                add(name, _rooted(root_path, f"{directory}/{command}"))

    if paths.is_wsl(platform=platform, environ=environ, root=root_path):
        windows_edge: Path | None = None
        for windows_path in _WSL_EDGE_PATHS:
            candidate = _rooted(root_path, windows_path)
            try:
                exists = candidate.is_file()
            except OSError:
                exists = False
            if exists:
                windows_edge = candidate
                break
        if windows_edge is not None:
            if _wsl_powershell_available(environ, root_path, search_path):
                browsers.append(
                    {
                        "name": "Microsoft Edge via WSL",
                        "executable": wsl_edge.SENTINEL,
                        "supported": True,
                    }
                )
            else:
                unavailable.append(
                    {
                        "name": "Windows Microsoft Edge",
                        "executable": str(windows_edge),
                        "reason": "Use native Windows Swarm or install Edge/Chromium inside WSL.",
                    }
                )
    return {"browsers": browsers, "unavailable": unavailable}


def _find_browser(configured: str | None) -> Path | str:
    if configured == wsl_edge.SENTINEL:
        if sys.platform == "linux" and paths.is_wsl():
            return configured
        raise RuntimeError("wsl:msedge is available only from WSL on Linux")
    if configured:
        path = _launchable_path(configured)
        if path is None:
            supplied = _lexical_absolute(configured)
            if sys.platform != "win32" and supplied.suffix.lower() in {".exe", ".cmd", ".bat"}:
                raise RuntimeError("Run with Windows Python to launch a Windows browser")
            if not supplied.exists():
                raise RuntimeError("Configured browser executable does not exist")
            raise RuntimeError(
                "Configured browser executable must be a native browser executable or "
                "executable shebang wrapper"
            )
        return path

    discovery = discover_browsers()
    for item in discovery["browsers"]:
        candidate = str(item["executable"])
        # WSL Edge is an explicit opt-in and is never the native auto default.
        if candidate != wsl_edge.SENTINEL:
            return Path(candidate)
    raise RuntimeError("Edge or Chromium was not found; configure a browser executable")


def probe_identity(port: int, timeout: float = 1, host: str = "127.0.0.1") -> dict[str, str] | None:
    """Return validated CDP browser metadata, or None when nothing is listening."""
    _validate_port(port)
    host = canonical_cdp_host(host)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except ConnectionRefusedError:
        return None
    except OSError as exc:
        raise RuntimeError(f"Cannot check CDP endpoint {host}:{port}: {exc}") from exc

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    endpoint = f"http://{_http_authority(host, port)}/json/version"
    try:
        with opener.open(endpoint, timeout=timeout) as response:
            if response.geturl() != endpoint:
                raise ValueError("redirected response")
            data = response.read(65537)
            if len(data) > 65536:
                raise ValueError("oversized response")
            metadata = json.loads(data)
            version = metadata.get("Browser", "")
            websocket = metadata.get("webSocketDebuggerUrl", "")
        parsed = urlsplit(websocket)
        path_prefix = "/devtools/browser/"
        browser_id = parsed.path.removeprefix(path_prefix)
        if (
            parsed.scheme != "ws"
            or not _allowed_advertised_host(parsed.hostname, host)
            or parsed.port != port
            or parsed.username is not None
            or parsed.password is not None
            or not parsed.path.startswith(path_prefix)
            or "/" in browser_id
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("invalid browser websocket URL")
        canonical_browser_id = str(UUID(browser_id))
        if browser_id != canonical_browser_id:
            raise ValueError("non-canonical browser ID")
        browser_id = canonical_browser_id
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise RuntimeError(
            f"Port {port} is occupied but is not a ready browser CDP endpoint"
        ) from exc
    prefixes = ("Edg/", "Microsoft Edge/", "Chrome/", "Chromium/", "HeadlessChrome/")
    if not isinstance(version, str) or not version.startswith(prefixes):
        raise RuntimeError(f"Port {port} is occupied by a non-browser service")
    return {"browser": version, "browser_id": browser_id}


def probe(port: int, timeout: float = 1) -> str | None:
    """Return the browser version, preserving EdgeMCP's original probe API."""
    identity = probe_identity(port, timeout)
    return identity["browser"] if identity else None


def stop_browser(port: int, browser_id: str, timeout: float = 5) -> dict:
    """Gracefully close one verified browser-level CDP endpoint."""
    port = _validate_port(port)
    try:
        browser_id = str(UUID(browser_id))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError("Expected browser ID must be a UUID") from exc
    if timeout <= 0:
        raise ValueError("Stop timeout must be positive")

    identity = probe_identity(port)
    if identity is None:
        return {"running": False, "stopped": False}
    if identity["browser_id"] != browser_id:
        raise RuntimeError(f"CDP port {port} belongs to a different browser")

    # websocket-client is already a pychrome dependency. Keep it lazy so status and
    # disabled configurations do not import browser-control dependencies.
    import websocket

    endpoint = f"ws://127.0.0.1:{port}/devtools/browser/{browser_id}"
    connection = websocket.create_connection(
        endpoint,
        timeout=timeout,
        suppress_origin=True,
        http_proxy_host=None,
    )
    try:
        connection.send(json.dumps({"id": 1, "method": "Browser.close", "params": {}}))
    finally:
        connection.close()

    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Browser stop could not be confirmed; retry status before acting")
        try:
            identity = probe_identity(port, timeout=min(1, remaining))
        except (RuntimeError, OSError):
            # Chromium can reset HTTP while its listener is closing. This is not
            # proof of exit; keep observing, without sending Browser.close again.
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))
            continue
        if identity is None:
            return {"running": False, "stopped": True}
        if identity["browser_id"] != browser_id:
            return {
                "running": False,
                "stopped": True,
                "error": "The stopped browser's CDP port now belongs to a different browser",
            }
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))


def _linux_identity(pid: int) -> dict:
    root = Path("/proc") / str(pid)
    fields = (root / "stat").read_text().rsplit(")", 1)[1].split()
    if fields[0] == "Z":
        return {"pid": pid, "birth": fields[19], "exe": "", "args": [], "zombie": True}
    return {
        "pid": pid,
        "birth": fields[19],
        "exe": str((root / "exe").resolve(strict=True)),
        "args": (root / "cmdline").read_bytes().split(b"\0"),
    }


def process_identity(port: int, profile: str | os.PathLike[str]) -> dict | None:
    with _LOCK:
        process = _ATTEMPTS.get((port, str(Path(profile).expanduser().resolve())))
    if sys.platform != "linux" or not isinstance(process, subprocess.Popen):
        return None
    try:
        identity = _linux_identity(process.pid)
        return {key: identity[key] for key in ("pid", "birth", "exe")}
    except (OSError, ValueError, IndexError):
        return None


def _saved_state(saved: dict, profile: str | os.PathLike[str]) -> str:
    try:
        identity = _linux_identity(saved["pid"])
        if identity["birth"] != saved["birth"] or identity.get("zombie"):
            return "gone"
        argument = f"--user-data-dir={Path(profile).expanduser().resolve()}".encode()
        return (
            "alive"
            if identity["exe"] == saved["exe"] and argument in identity["args"]
            else "unknown"
        )
    except FileNotFoundError:
        return "unknown" if (Path("/proc") / str(saved.get("pid"))).exists() else "gone"
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return "unknown"


def process_state(port: int, profile: str | os.PathLike[str], saved: dict | None = None) -> str:
    """Physical launch proof, independent of the current CDP listener."""
    key = (port, str(Path(profile).expanduser().resolve()))
    with _LOCK:
        process = _ATTEMPTS.get(key)
    if process is None:
        return _saved_state(saved, profile) if saved and sys.platform == "linux" else "unknown"
    return "gone" if process.poll() is not None else "alive"


def owns_listener(port: int, profile: str | os.PathLike[str], saved: dict | None = None) -> bool:
    """Verify listener socket ownership before adopting an unfinished launch UUID."""
    with _LOCK:
        process = _ATTEMPTS.get((port, str(Path(profile).expanduser().resolve())))
    if isinstance(process, wsl_edge.WindowsEdgeHandle):
        return process.owns_port() is True
    if sys.platform != "linux":
        return False
    proof = process_identity(port, profile) if process is not None else saved
    if not proof or _saved_state(proof, profile) != "alive":
        return False
    try:
        root = Path("/proc") / str(proof["pid"])
        sockets = {os.readlink(fd) for fd in (root / "fd").iterdir()}
        for table in ("tcp", "tcp6"):
            for row in (root / "net" / table).read_text().splitlines()[1:]:
                fields = row.split()
                if (
                    fields[3] == "0A"
                    and int(fields[1].split(":")[1], 16) == port
                    and f"socket:[{fields[9]}]" in sockets
                ):
                    return _saved_state(proof, profile) == "alive"
    except (OSError, ValueError, KeyError, IndexError):
        pass
    return False


def force_stop(port: int, profile: str | os.PathLike[str], saved: dict | None = None) -> None:
    """Kill only a retained direct child or a bridge-verified Windows handle."""
    key = (port, str(Path(profile).expanduser().resolve()))
    with _LOCK:
        process = _ATTEMPTS.get(key)
    if process is None and saved and sys.platform == "linux" and hasattr(os, "pidfd_open"):
        if _saved_state(saved, profile) == "gone":
            return
        descriptor = os.pidfd_open(saved["pid"])
        try:
            if _saved_state(saved, profile) != "alive":
                raise RuntimeError(
                    "Dedicated profile, executable and process birth could not be verified; no kill"
                )
            signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        finally:
            os.close(descriptor)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if _saved_state(saved, profile) == "gone":
                return
            time.sleep(0.1)
        raise RuntimeError("Process exit is unconfirmed; entry retained")
    if process is None:
        raise RuntimeError(
            "Cannot verify process ownership after controller restart. "
            "Close the dedicated browser manually, then retry Remove; profile files are preserved."
        )
    if process.poll() is not None:
        return
    if isinstance(process, wsl_edge.WindowsEdgeHandle):
        process.force_stop()
    elif isinstance(process, subprocess.Popen):
        process.kill()
        process.wait(timeout=5)
    else:
        raise RuntimeError("Cannot verify dedicated browser process; no process was killed")


def launch(
    port: int,
    *,
    executable: str | None,
    profile: str | os.PathLike[str],
    headless: bool = False,
    timeout: float = 15,
    expected_browser_id: str | None = None,
) -> dict:
    """Ensure a loopback browser CDP listener exists on an explicit port."""
    port = _validate_port(port)
    if timeout <= 0:
        raise ValueError("Launch timeout must be positive")
    profile_path = Path(profile).expanduser().resolve()
    key = (port, str(profile_path))
    if expected_browser_id is not None:
        try:
            expected_browser_id = str(UUID(expected_browser_id))
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError("Expected browser ID must be a UUID") from exc

    launch_started = time.monotonic()
    with _LOCK:
        try:
            identity = probe_identity(port)
        except RuntimeError as exc:
            if key not in _ATTEMPTS:
                raise BrowserPortOccupied(
                    f"CDP port {port} is occupied before browser launch"
                ) from exc
            if key in _READY:
                raise
            identity = None
        if identity:
            if expected_browser_id is not None:
                if identity["browser_id"] != expected_browser_id and (
                    key not in _ATTEMPTS or key in _READY
                ):
                    raise BrowserPortOccupied(f"CDP port {port} belongs to a different browser")
            elif key not in _ATTEMPTS:
                raise BrowserPortOccupied(
                    f"CDP port {port} is already occupied by an unowned browser"
                )
            if executable == wsl_edge.SENTINEL:
                existing = _ATTEMPTS.get(key)
                if existing is not None and hasattr(existing, "owns_port"):
                    owner = existing.owns_port()
                else:
                    owner = wsl_edge.owns_port(port, profile_path)
                if owner is not True:
                    message = (
                        f"Windows CDP port {port} belongs to a different process"
                        if owner is False
                        else f"Windows CDP port {port} ownership could not be verified"
                    )
                    raise wsl_edge.WslEdgeLaunchError(
                        message,
                        started=existing is not None,
                        definite=existing is None,
                        code="ownership_conflict" if owner is False else "ownership_unknown",
                    )
            if key in _ATTEMPTS:
                _READY.add(key)
            return {
                "started": False,
                "already_running": True,
                "browser": identity["browser"],
                "browser_id": identity["browser_id"],
            }
        if key in _READY:
            _READY.discard(key)
            previous = _ATTEMPTS.pop(key, None)
            if previous:
                previous.poll()
            if executable == wsl_edge.SENTINEL:
                wsl_edge.forget(port, profile_path)

        process = _ATTEMPTS.get(key)
        started = process is None
        if process is None:
            try:
                browser = _find_browser(executable)
            except RuntimeError as exc:
                raise DefiniteLaunchFailure(str(exc)) from exc
            if browser == wsl_edge.SENTINEL:
                process = wsl_edge.launch(
                    port, profile_path, executable=wsl_edge.SENTINEL, headless=headless
                )
            else:
                # This exact bind catches non-CDP listeners which appeared after
                # the HTTP probe. It occurs before Popen, so failure has no launch
                # side effect and is safe for a fresh RemoteBrowser to relocate.
                if not _port_is_locally_available(port):
                    raise BrowserPortOccupied(f"CDP port {port} is occupied before browser launch")
                profile_path.mkdir(parents=True, exist_ok=True, mode=0o700)
                if os.name != "nt":
                    profile_path.chmod(0o700)
                command = [
                    str(browser),
                    f"--remote-debugging-port={port}",
                    "--remote-debugging-address=127.0.0.1",
                    f"--user-data-dir={profile_path}",
                    "--no-first-run",
                    "--no-default-browser-check",
                ]
                if headless:
                    command.append("--headless=new")
                # Android/Termux may not be able to launch Chromium's GPU and
                # utility subprocesses from this app namespace. Software-only
                # single-process mode keeps CDP page rendering/screenshot capture
                # working there, at the cost of disabling system proxy resolution.
                if sys.platform != "win32" and "ANDROID_ROOT" in os.environ:
                    command.extend(
                        (
                            "--single-process",
                            "--no-zygote",
                            "--disable-gpu",
                            "--disable-gpu-compositing",
                        )
                    )
                command.append("about:blank")
                options = dict(
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    shell=False,
                )
                if sys.platform == "win32":
                    options["creationflags"] = (
                        subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                    )
                else:
                    options["start_new_session"] = True
                try:
                    process = subprocess.Popen(command, **options)
                except OSError as exc:
                    if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
                        raise BrowserPortOccupied(
                            f"CDP port {port} became occupied before browser launch"
                        ) from exc
                    raise DefiniteLaunchFailure(f"Could not start browser: {exc}") from exc
            _ATTEMPTS[key] = process

        deadline = launch_started + timeout
        last_error = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                identity = probe_identity(port, timeout=min(1, remaining / 2))
            except RuntimeError as exc:
                last_error = str(exc)
                identity = None
            if identity:
                if executable == wsl_edge.SENTINEL:
                    owner = process.owns_port() if hasattr(process, "owns_port") else None
                    if owner is not True:
                        message = (
                            f"Windows CDP port {port} belongs to a different process"
                            if owner is False
                            else f"Windows CDP port {port} ownership could not be verified"
                        )
                        raise wsl_edge.WslEdgeLaunchError(
                            message,
                            started=True,
                            definite=False,
                            code="ownership_conflict" if owner is False else "ownership_unknown",
                        )
                _READY.add(key)
                return {
                    "started": started,
                    "already_running": False,
                    "browser": identity["browser"],
                    "browser_id": identity["browser_id"],
                    "launch_pid": process.pid,
                }
            code = process.poll()
            if code is not None and (executable == wsl_edge.SENTINEL or code != 0):
                _ATTEMPTS.pop(key, None)
                if executable == wsl_edge.SENTINEL:
                    wsl_edge.forget(port, profile_path)
                elif not _port_is_locally_available(port):
                    raise BrowserPortOccupied(
                        f"CDP port {port} became occupied before browser startup completed"
                    )
                raise DefiniteLaunchFailure(
                    f"Browser exited with code {code} before CDP became ready on port {port}"
                )
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        detail = f" Last probe: {last_error}." if last_error else ""
        if executable == wsl_edge.SENTINEL:
            raise RuntimeError(
                f"Windows Edge launched but WSL cannot reach 127.0.0.1:{port}. "
                "Enable WSL mirrored networking or a Windows-to-WSL loopback forward. "
                f"The launch remains pending and will not be repeated in this process.{detail}"
            )
        raise RuntimeError(
            f"Browser CDP did not become ready on loopback port {port} within {timeout:g}s. "
            f"Launch PID: {process.pid}. The launch may still be running; retries in this "
            f"process will wait for it rather than spawning another instance.{detail}"
        )
