import json
from pathlib import Path

from fastapi.testclient import TestClient

from swarm.model_config_sharing import ModelConfigSharing
from swarm.server import create_app


def write_pi_config(agent_dir: Path):
    agent_dir.mkdir()
    (agent_dir / "settings.json").write_text(
        json.dumps(
            {
                "defaultProvider": "alpha",
                "defaultModel": "chat",
                "defaultThinkingLevel": "high",
                "enabledModels": ["alpha/*", "beta/model"],
                "modelThinkingLevels": {"alpha/chat": "high", "beta/model": "low"},
                "unrelated": "keep",
            }
        )
    )
    (agent_dir / "models.json").write_text(
        json.dumps(
            {
                "$schema": "schema",
                "providers": {
                    "alpha": {"apiKey": "literal-alpha", "models": [{"id": "chat"}]},
                    "beta": {"baseUrl": "https://beta.example", "models": [{"id": "model"}]},
                },
            }
        )
    )
    (agent_dir / "auth.json").write_text(
        json.dumps(
            {
                "alpha": {"type": "api_key", "key": "secret-alpha"},
                "gamma": {"type": "oauth", "access": "access", "refresh": "refresh"},
            }
        )
    )


def test_publication_is_opt_in_and_catalog_is_redacted(tmp_path, monkeypatch):
    agent_dir = tmp_path / "pi-agent"
    write_pi_config(agent_dir)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    sharing = ModelConfigSharing(tmp_path / "swarm")

    assert sharing.status() == {"enabled": False, "providers": [], "has_settings": False}
    published = sharing.set_publication(True)

    assert [item["name"] for item in published["providers"]] == ["alpha", "beta", "gamma"]
    assert published["providers"][0] == {
        "name": "alpha",
        "has_models": True,
        "has_auth": True,
        "is_default": True,
        "model_count": 1,
    }
    assert "secret-alpha" not in json.dumps(published)
    assert oct((tmp_path / "swarm" / "model-config-sharing.json").stat().st_mode & 0o777) == "0o600"


def test_partial_export_and_merge_import_preserve_unselected_configuration(tmp_path, monkeypatch):
    source_dir = tmp_path / "source-agent"
    write_pi_config(source_dir)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(source_dir))
    source = ModelConfigSharing(tmp_path / "source-home")
    source.set_publication(True)
    package = source.export({"providers": ["alpha"], "include_settings": True})

    assert package["auth"]["alpha"]["key"] == "secret-alpha"
    assert set(package["models"]) == {"alpha"}
    assert package["settings"]["defaultProvider"] == "alpha"
    assert package["settings"]["enabledModels"] == ["alpha/*"]

    destination_dir = tmp_path / "destination-agent"
    destination_dir.mkdir()
    (destination_dir / "settings.json").write_text(
        json.dumps(
            {
                "unrelated": "destination",
                "enabledModels": ["existing/*"],
                "modelThinkingLevels": {"existing/model": "medium"},
            }
        )
    )
    (destination_dir / "models.json").write_text(
        json.dumps({"providers": {"existing": {"baseUrl": "http://localhost"}}})
    )
    (destination_dir / "auth.json").write_text(
        json.dumps({"existing": {"type": "api_key", "key": "existing-secret"}})
    )
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(destination_dir))
    destination = ModelConfigSharing(tmp_path / "destination-home")

    result = destination.import_package({"mode": "merge", "package": package})

    assert result["imported_providers"] == ["alpha"]
    assert set(json.loads((destination_dir / "models.json").read_text())["providers"]) == {
        "existing",
        "alpha",
    }
    auth = json.loads((destination_dir / "auth.json").read_text())
    assert auth["existing"]["key"] == "existing-secret"
    assert auth["alpha"]["key"] == "secret-alpha"
    imported_settings = json.loads((destination_dir / "settings.json").read_text())
    assert imported_settings["unrelated"] == "destination"
    assert imported_settings["enabledModels"] == ["existing/*", "alpha/*"]
    assert imported_settings["modelThinkingLevels"] == {
        "existing/model": "medium",
        "alpha/chat": "high",
    }
    for name in ("settings.json", "models.json", "auth.json"):
        assert oct((destination_dir / name).stat().st_mode & 0o777) == "0o600"


def test_replace_import_removes_unselected_model_configuration(tmp_path, monkeypatch):
    agent_dir = tmp_path / "agent"
    write_pi_config(agent_dir)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    sharing = ModelConfigSharing(tmp_path / "home")
    package = {
        "version": 1,
        "providers": ["delta"],
        "settings": {"defaultProvider": "delta", "defaultModel": "one"},
        "models": {"delta": {"models": [{"id": "one"}]}},
        "auth": {"delta": {"type": "api_key", "key": "delta-secret"}},
    }

    sharing.import_package({"mode": "replace", "package": package})

    assert set(json.loads((agent_dir / "models.json").read_text())["providers"]) == {"delta"}
    assert set(json.loads((agent_dir / "auth.json").read_text())) == {"delta"}
    settings = json.loads((agent_dir / "settings.json").read_text())
    assert settings["defaultProvider"] == "delta"
    assert settings["unrelated"] == "keep"
    assert "enabledModels" not in settings


def test_failed_enablement_does_not_publish_invalid_configuration(tmp_path, monkeypatch):
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "models.json").write_text("not json")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    sharing = ModelConfigSharing(tmp_path / "home")

    try:
        sharing.set_publication(True)
    except RuntimeError:
        pass
    else:
        raise AssertionError("invalid configuration unexpectedly published")

    assert sharing.status() == {"enabled": False, "providers": [], "has_settings": False}


def test_import_rejects_settings_for_unselected_providers(tmp_path, monkeypatch):
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    sharing = ModelConfigSharing(tmp_path / "home")
    package = {
        "version": 1,
        "providers": ["alpha"],
        "settings": {"defaultProvider": "other"},
        "models": {"alpha": {}},
        "auth": {},
    }

    try:
        sharing.import_package({"mode": "merge", "package": package})
    except ValueError as exc:
        assert "defaultProvider" in str(exc)
    else:
        raise AssertionError("unselected default provider was accepted")


def test_api_never_returns_secrets_until_explicit_export(tmp_path, monkeypatch):
    agent_dir = tmp_path / "agent"
    write_pi_config(agent_dir)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    app = create_app(tmp_path / "home", recover=False, allowed_hosts=["testserver"])

    with TestClient(app) as client:
        assert client.get("/api/model-config-sharing").json()["enabled"] is False
        response = client.post("/api/model-config-sharing/export", json={"providers": ["alpha"], "include_settings": True})
        assert response.status_code == 400
        published = client.post("/api/model-config-sharing/publish", json={"enabled": True}).json()
        assert "secret-alpha" not in json.dumps(published)
        package = client.post(
            "/api/model-config-sharing/export",
            json={"providers": ["alpha"], "include_settings": True},
        ).json()
        assert package["auth"]["alpha"]["key"] == "secret-alpha"
