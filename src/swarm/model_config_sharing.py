"""Opt-in sharing and atomic import of Pi model configuration.

The catalog endpoints expose only redacted provider metadata. Secret-bearing bundles
are returned only by the explicit export endpoint after publication is enabled and
are accepted only by the explicit import endpoint.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .discovery import _agent_dir
from .store import atomic_write

MAX_CONFIG_BYTES = 384 * 1024
MAX_PACKAGE_BYTES = 512 * 1024
MAX_PROVIDERS = 256
LOCK_TIMEOUT_SECONDS = 2.0
MODEL_SETTING_KEYS = {
    "defaultProvider",
    "defaultModel",
    "defaultThinkingLevel",
    "modelThinkingLevels",
    "enabledModels",
}
PROVIDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class ModelConfigError(ValueError):
    """Safe request or configuration validation failure."""


class ModelConfigConflict(RuntimeError):
    """Concurrent model configuration operation."""


class ModelConfigUnavailable(RuntimeError):
    """The local configuration cannot safely be read or written."""


class ModelConfigSharing:
    def __init__(self, home: Path):
        self.home = Path(home).expanduser().resolve()
        self.agent_dir = _agent_dir()
        self.state_path = self.home / "model-config-sharing.json"
        self.lock_path = self.home / "model-config-sharing.lock"

    @staticmethod
    def _safe_file(info: os.stat_result, maximum: int) -> bool:
        safe = stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= maximum
        if os.name != "nt":
            safe = safe and info.st_uid == os.getuid()
        return safe

    @contextmanager
    def _lock(self) -> Iterator[None]:
        descriptor: int | None = None
        locked = False
        try:
            self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(
                self.lock_path,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            if not self._safe_file(os.fstat(descriptor), 4096):
                raise OSError("unsafe lock")
            deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ModelConfigConflict("Pi model configuration is busy")
                    time.sleep(0.01)
            yield
        except ModelConfigConflict:
            raise
        except OSError as exc:
            raise ModelConfigUnavailable("Pi model configuration is unavailable") from exc
        finally:
            if descriptor is not None:
                if locked:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)

    def _read_json(self, path: Path, *, missing: Any) -> Any:
        descriptor: int | None = None
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            )
            info = os.fstat(descriptor)
            if not self._safe_file(info, MAX_CONFIG_BYTES):
                raise ValueError
            data = os.read(descriptor, MAX_CONFIG_BYTES + 1)
            if len(data) > MAX_CONFIG_BYTES or os.read(descriptor, 1):
                raise ValueError
            value = json.loads(data.decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError
            return value
        except FileNotFoundError:
            return missing
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
            raise ModelConfigUnavailable(f"Cannot safely read {path.name}") from exc
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def _publication_enabled(self) -> bool:
        state = self._read_json(self.state_path, missing={"version": 1, "enabled": False})
        if set(state) != {"version", "enabled"} or state["version"] != 1 or type(state["enabled"]) is not bool:
            raise ModelConfigUnavailable("Saved model publication setting is invalid")
        return state["enabled"]

    @staticmethod
    def _provider_name(value: Any) -> str:
        if not isinstance(value, str) or not PROVIDER.fullmatch(value):
            raise ModelConfigError("Provider names must use letters, numbers, dot, underscore, or hyphen")
        return value

    def set_publication(self, enabled: Any) -> dict[str, Any]:
        if type(enabled) is not bool:
            raise ModelConfigError("enabled must be a boolean")
        with self._lock():
            projection = self._status(enabled)
            atomic_write(
                self.state_path,
                json.dumps({"version": 1, "enabled": enabled}, separators=(",", ":")) + "\n",
            )
            if os.name != "nt":
                os.chmod(self.state_path, 0o600)
            return projection

    def _configuration(self) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        settings = self._read_json(self.agent_dir / "settings.json", missing={})
        models = self._read_json(self.agent_dir / "models.json", missing={})
        auth = self._read_json(self.agent_dir / "auth.json", missing={})
        providers = models.get("providers", {})
        if providers is None:
            providers = {}
        if not isinstance(providers, dict) or not all(isinstance(key, str) for key in providers):
            raise ModelConfigUnavailable("models.json providers are invalid")
        if len(providers) > MAX_PROVIDERS or len(auth) > MAX_PROVIDERS:
            raise ModelConfigUnavailable("Pi model configuration contains too many providers")
        return settings, models, auth

    def _status(self, enabled: bool) -> dict[str, Any]:
        if not enabled:
            return {"enabled": False, "providers": [], "has_settings": False}
        settings, models, auth = self._configuration()
        model_providers = models.get("providers") or {}
        default = settings.get("defaultProvider")
        names = sorted(set(model_providers) | set(auth), key=str.casefold)
        records = []
        for name in names:
            provider = model_providers.get(name)
            model_count = (
                len(provider.get("models", []))
                if isinstance(provider, dict) and isinstance(provider.get("models"), list)
                else 0
            )
            records.append(
                {
                    "name": name,
                    "has_models": name in model_providers,
                    "has_auth": name in auth,
                    "is_default": name == default,
                    "model_count": model_count,
                }
            )
        return {
            "enabled": True,
            "providers": records,
            "has_settings": any(key in settings for key in MODEL_SETTING_KEYS),
        }

    def status(self) -> dict[str, Any]:
        with self._lock():
            return self._status(self._publication_enabled())

    @classmethod
    def _request_size(cls, body: Any) -> None:
        try:
            size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        except (TypeError, ValueError, UnicodeError) as exc:
            raise ModelConfigError("Request must be JSON-compatible") from exc
        if size > MAX_PACKAGE_BYTES:
            raise ModelConfigError("Model configuration package exceeds 512 KiB")

    def export(self, body: Any) -> dict[str, Any]:
        self._request_size(body)
        if not isinstance(body, dict) or set(body) != {"providers", "include_settings"}:
            raise ModelConfigError("Export requires providers and include_settings")
        providers = body["providers"]
        if not isinstance(providers, list) or not providers or len(providers) > MAX_PROVIDERS:
            raise ModelConfigError("Choose between 1 and 256 providers")
        selected = [self._provider_name(value) for value in providers]
        if len(set(selected)) != len(selected) or type(body["include_settings"]) is not bool:
            raise ModelConfigError("Export provider selection is invalid")

        with self._lock():
            if not self._publication_enabled():
                raise ModelConfigError("This Swarm has not published its Pi model configuration")
            settings, models, auth = self._configuration()
            available = set(models.get("providers") or {}) | set(auth)
            if not set(selected) <= available:
                raise ModelConfigError("One or more selected providers are no longer published")
            exported_models = {
                key: value for key, value in (models.get("providers") or {}).items() if key in selected
            }
            exported_auth = {key: value for key, value in auth.items() if key in selected}
            exported_settings: dict[str, Any] = {}
            if body["include_settings"]:
                if settings.get("defaultProvider") in selected:
                    for key in ("defaultProvider", "defaultModel"):
                        if key in settings:
                            exported_settings[key] = settings[key]
                if "defaultThinkingLevel" in settings:
                    exported_settings["defaultThinkingLevel"] = settings["defaultThinkingLevel"]
                levels = settings.get("modelThinkingLevels")
                if isinstance(levels, dict):
                    exported_settings["modelThinkingLevels"] = {
                        key: value for key, value in levels.items()
                        if isinstance(key, str) and key.split("/", 1)[0] in selected
                    }
                enabled_models = settings.get("enabledModels")
                if isinstance(enabled_models, list):
                    exported_settings["enabledModels"] = [
                        value for value in enabled_models
                        if isinstance(value, str) and value.split("/", 1)[0] in selected
                    ]
            package = {
                "version": 1,
                "providers": selected,
                "settings": exported_settings,
                "models": exported_models,
                "auth": exported_auth,
            }
            self._request_size(package)
            return package

    @classmethod
    def _validate_package(cls, package: Any) -> dict[str, Any]:
        cls._request_size(package)
        if not isinstance(package, dict) or set(package) != {"version", "providers", "settings", "models", "auth"} or package.get("version") != 1:
            raise ModelConfigError("Unsupported Pi model configuration package")
        providers = package["providers"]
        if not isinstance(providers, list) or not providers or len(providers) > MAX_PROVIDERS:
            raise ModelConfigError("Package provider selection is invalid")
        selected = [cls._provider_name(value) for value in providers]
        if len(set(selected)) != len(selected):
            raise ModelConfigError("Package contains duplicate providers")
        for key in ("settings", "models", "auth"):
            if not isinstance(package[key], dict):
                raise ModelConfigError(f"Package {key} must be an object")
        if not set(package["models"]) <= set(selected) or not set(package["auth"]) <= set(selected):
            raise ModelConfigError("Package contains unselected provider data")
        settings = package["settings"]
        if not set(settings) <= MODEL_SETTING_KEYS:
            raise ModelConfigError("Package contains unsupported Pi settings")
        default_provider = settings.get("defaultProvider")
        if default_provider is not None and default_provider not in selected:
            raise ModelConfigError("Package defaultProvider is not selected")
        if "defaultModel" in settings and not isinstance(settings["defaultModel"], str):
            raise ModelConfigError("Package defaultModel must be a string")
        if "defaultThinkingLevel" in settings and not isinstance(settings["defaultThinkingLevel"], str):
            raise ModelConfigError("Package defaultThinkingLevel must be a string")
        enabled_models = settings.get("enabledModels")
        if enabled_models is not None and (
            not isinstance(enabled_models, list)
            or any(not isinstance(value, str) or value.split("/", 1)[0] not in selected for value in enabled_models)
        ):
            raise ModelConfigError("Package enabledModels contains an unselected provider")
        levels = settings.get("modelThinkingLevels")
        if levels is not None and (
            not isinstance(levels, dict)
            or any(not isinstance(key, str) or key.split("/", 1)[0] not in selected for key in levels)
        ):
            raise ModelConfigError("Package modelThinkingLevels contains an unselected provider")
        return {**package, "providers": selected}

    def import_package(self, body: Any) -> dict[str, Any]:
        self._request_size(body)
        if not isinstance(body, dict) or set(body) != {"mode", "package"}:
            raise ModelConfigError("Import requires mode and package")
        mode = body["mode"]
        if mode not in {"merge", "replace"}:
            raise ModelConfigError("Import mode must be merge or replace")
        package = self._validate_package(body["package"])

        with self._lock():
            settings, models, auth = self._configuration()
            if mode == "replace":
                next_models = {key: value for key, value in models.items() if key != "providers"}
                next_models["providers"] = dict(package["models"])
                next_auth = dict(package["auth"])
                next_settings = {key: value for key, value in settings.items() if key not in MODEL_SETTING_KEYS}
            else:
                next_models = dict(models)
                next_models["providers"] = {**(models.get("providers") or {}), **package["models"]}
                next_auth = {**auth, **package["auth"]}
                next_settings = dict(settings)
                selected = set(package["providers"])
                imported_settings = dict(package["settings"])
                if "enabledModels" in imported_settings:
                    retained = [
                        value for value in settings.get("enabledModels", [])
                        if isinstance(value, str) and value.split("/", 1)[0] not in selected
                    ]
                    imported_settings["enabledModels"] = retained + imported_settings["enabledModels"]
                if "modelThinkingLevels" in imported_settings:
                    retained_levels = {
                        key: value for key, value in settings.get("modelThinkingLevels", {}).items()
                        if isinstance(key, str) and key.split("/", 1)[0] not in selected
                    }
                    imported_settings["modelThinkingLevels"] = {
                        **retained_levels,
                        **imported_settings["modelThinkingLevels"],
                    }
                package = {**package, "settings": imported_settings}
            next_settings.update(package["settings"])

            outputs = {
                self.agent_dir / "settings.json": next_settings,
                self.agent_dir / "models.json": next_models,
                self.agent_dir / "auth.json": next_auth,
            }
            snapshots: dict[Path, bytes | None] = {}
            try:
                self.agent_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                for path, value in outputs.items():
                    content = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
                    data = content.encode("utf-8")
                    if len(data) > MAX_CONFIG_BYTES:
                        raise ModelConfigError(f"Imported {path.name} would exceed 384 KiB")
                    snapshots[path] = path.read_bytes() if path.exists() else None
                    atomic_write(path, data)
                    if os.name != "nt":
                        os.chmod(path, 0o600)
            except Exception as exc:
                for path, previous in snapshots.items():
                    try:
                        if previous is None:
                            path.unlink(missing_ok=True)
                        else:
                            atomic_write(path, previous)
                            if os.name != "nt":
                                os.chmod(path, 0o600)
                    except OSError:
                        pass
                if isinstance(exc, ModelConfigError):
                    raise
                raise ModelConfigUnavailable("Pi model configuration could not be saved") from exc
            return {
                "imported_providers": package["providers"],
                "mode": mode,
                "settings_imported": bool(package["settings"]),
            }
