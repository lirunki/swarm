import json
from pathlib import Path
from urllib.error import URLError

import pytest

from swarm.adapters import (
    COMPACT_TOOL_CALLS_EXTENSION,
    MAILBOX_EXTENSION,
    OBSERVATIONAL_MEMORY_SQUARES_EXTENSION,
    STORED_PROCEDURES_EXTENSION,
    THINKING_PRUNER_EXTENSION,
    PiAdapter,
)
from swarm.agent_client import DEFAULT_TIMEOUT, AgentClient, validate_api_url
from swarm.cli import main
from swarm.models import Agent


class Response:
    def __init__(self, payload, status=200):
        self.payload = json.dumps(payload).encode()
        self.status = status

    def getcode(self):
        return self.status

    def read(self, size=-1):
        return self.payload if size < 0 else self.payload[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class Opener:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def install_opener(monkeypatch, responses):
    opener = Opener(responses)
    monkeypatch.setattr("swarm.agent_client.build_opener", lambda *handlers: opener)
    return opener


def decoded_call(opener, index=0):
    request, timeout = opener.calls[index]
    body = None if request.data is None else json.loads(request.data)
    return request.get_method(), request.full_url, body, timeout


def test_pi_adapter_includes_packaged_extensions(tmp_path, monkeypatch):
    session = tmp_path / "session.jsonl"
    session.touch()
    agent = Agent(name="Pi", goal="Test", folder=str(tmp_path), session_file=str(session))
    monkeypatch.setattr(PiAdapter, "available", lambda self: True)
    command = PiAdapter().command(agent, None)
    extension_args = [
        command[index + 1] for index, value in enumerate(command[:-1]) if value == "--extension"
    ]
    assert extension_args == [
        str(MAILBOX_EXTENSION),
        str(THINKING_PRUNER_EXTENSION),
        str(OBSERVATIONAL_MEMORY_SQUARES_EXTENSION),
        str(COMPACT_TOOL_CALLS_EXTENSION),
        str(STORED_PROCEDURES_EXTENSION),
    ]
    assert all(Path(extension).is_file() for extension in extension_args)


def test_spawn_uses_managed_parent_and_complete_payload(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SWARM_API_URL", raising=False)
    opener = install_opener(
        monkeypatch, [Response({"agent": {"id": "child"}, "reused": False}, status=201)]
    )
    monkeypatch.setenv("SWARM_AGENT_ID", "parent/id")
    repository = tmp_path / "repo"
    worktree = tmp_path / "new-worktree"

    main(
        [
            "spawn",
            "--request-id",
            "stable-task-v1",
            "--name",
            "Coder",
            "--goal",
            "Ship it",
            "--repository",
            str(repository),
            "--worktree",
            str(worktree),
            "--branch",
            "agent/parser",
            "--context",
            "fork",
            "--model",
            "provider/model",
            "--instructions",
            "Run tests",
        ]
    )

    assert json.loads(capsys.readouterr().out)["reused"] is False
    method, url, body, _ = decoded_call(opener)
    assert (method, url) == (
        "POST",
        "http://127.0.0.1:8787/api/agents/parent%2Fid/children",
    )
    assert body == {
        "request_id": "stable-task-v1",
        "name": "Coder",
        "goal": "Ship it",
        "instructions": "Run tests",
        "repository": str(repository),
        "worktree": str(worktree),
        "branch": "agent/parser",
        "base": "HEAD",
        "context": "fork",
        "model": "provider/model",
    }


@pytest.mark.parametrize(
    ("arguments", "method", "suffix", "body"),
    [
        (["agent", "list"], "GET", "", None),
        (["agent", "status", "child/a"], "GET", "/child%2Fa", None),
        (
            ["agent", "message", "child", "hello"],
            "POST",
            "/child/message",
            {"message": "hello"},
        ),
        (
            ["agent", "wake", "child", "--message", "go"],
            "POST",
            "/child/wake",
            {"message": "go"},
        ),
        (["agent", "stop", "child"], "POST", "/child/stop", {"force": False}),
        (["agent", "stop", "child", "--force"], "POST", "/child/stop", {"force": True}),
        (["agent", "wait", "child"], "POST", "/child/wait", {}),
    ],
)
def test_agent_commands_use_only_http(arguments, method, suffix, body, monkeypatch, capsys):
    monkeypatch.delenv("SWARM_API_URL", raising=False)
    opener = install_opener(monkeypatch, [Response({"ok": True})])
    main(["--parent-id", "operator", *arguments])
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    actual_method, url, actual_body, timeout = decoded_call(opener)
    assert actual_method == method
    assert url == f"http://127.0.0.1:8787/api/agents/operator/children{suffix}"
    assert actual_body == body
    assert timeout == DEFAULT_TIMEOUT


def test_procedure_resolves_unique_online_backend_name(monkeypatch, capsys):
    monkeypatch.delenv("SWARM_API_URL", raising=False)
    opener = install_opener(
        monkeypatch,
        [
            Response(
                {
                    "enabled": True,
                    "relay_online": True,
                    "nodes": [
                        {
                            "id": "swarm-cydonia",
                            "name": "cydonia",
                            "online": True,
                            "capabilities": {"remote_procedures": True},
                        }
                    ],
                }
            ),
            Response({"procedures": []}),
        ],
    )

    main(["procedure", "list", "--backend", "cydonia"])

    assert json.loads(capsys.readouterr().out) == {"procedures": []}
    assert decoded_call(opener, 0)[:2] == (
        "GET",
        "http://127.0.0.1:8787/api/federation/nodes",
    )
    assert decoded_call(opener, 1)[:2] == (
        "GET",
        "http://127.0.0.1:8787/api/federation/swarm-cydonia/proxy/api/stored-procedures",
    )


def test_procedure_rejects_unknown_or_ambiguous_backend_names(monkeypatch, capsys):
    monkeypatch.delenv("SWARM_API_URL", raising=False)
    nodes = {
        "enabled": True,
        "relay_online": True,
        "nodes": [
            {"id": "peer-a", "name": "Cydonia", "online": True},
            {"id": "peer-b", "name": "cydonia", "online": True},
            {"id": "peer-offline", "name": "mars", "online": False},
        ],
    }
    opener = install_opener(monkeypatch, [Response(nodes), Response(nodes)])

    with pytest.raises(SystemExit):
        main(["procedure", "list", "--backend", "CYDONIA"])
    assert "ambiguous" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["procedure", "list", "--backend", "mars"])
    assert "online federated backend was not found" in capsys.readouterr().err
    assert len(opener.calls) == 2


def test_procedure_cli_preserves_opaque_leading_dash_arguments(monkeypatch, capsys):
    monkeypatch.delenv("SWARM_API_URL", raising=False)
    opener = install_opener(
        monkeypatch,
        [
            Response({"script": "token.sh", "source": "#!/bin/sh", "sha256": "a" * 64}),
            Response({"status": "completed", "exit_code": 0, "stdout": "", "stderr": ""}),
        ],
    )

    main(
        [
            "procedure",
            "run",
            "token.sh",
            "--backend",
            "local",
            "--mode",
            "strict",
            "--argument=--output",
            "--argument=/tmp/file with spaces",
            "--argument=--hostname",
            "--argument=microsoft.ghe.com",
            "--argument=--verify-repo",
            "--argument=bic/lobster",
        ]
    )

    assert json.loads(capsys.readouterr().out)["status"] == "completed"
    _, _, body, _ = decoded_call(opener, 1)
    assert body["arguments"] == [
        "--output",
        "/tmp/file with spaces",
        "--hostname",
        "microsoft.ghe.com",
        "--verify-repo",
        "bic/lobster",
    ]


def test_procedure_run_resolves_source_and_destination_names_once(monkeypatch, capsys):
    monkeypatch.delenv("SWARM_API_URL", raising=False)
    opener = install_opener(
        monkeypatch,
        [
            Response(
                {
                    "enabled": True,
                    "relay_online": True,
                    "nodes": [
                        {"id": "swarm-source", "name": "source", "online": True},
                        {"id": "swarm-destination", "name": "destination", "online": True},
                    ],
                }
            ),
            Response({"script": "inventory.py", "source": "print('ok')", "sha256": "a" * 64}),
            Response({"status": "completed", "exit_code": 0, "stdout": "ok\n", "stderr": ""}),
        ],
    )

    main(
        [
            "procedure",
            "run",
            "inventory.py",
            "--backend",
            "destination",
            "--source-backend",
            "source",
            "--mode",
            "transfer",
        ]
    )

    assert json.loads(capsys.readouterr().out)["status"] == "completed"
    assert len(opener.calls) == 3
    assert "/swarm-source/proxy/api/stored-procedures/inventory.py" in decoded_call(opener, 1)[1]
    method, url, body, _ = decoded_call(opener, 2)
    assert method == "POST"
    assert "/swarm-destination/proxy/api/stored-procedures/inventory.py/execute" in url
    assert body["mode"] == "transfer"
    assert body["source"] == "print('ok')"


def test_orchestration_requires_parent_and_absolute_paths(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SWARM_AGENT_ID", raising=False)
    with pytest.raises(SystemExit):
        main(["agent", "list"])
    assert "managed context" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        main(
            [
                "--parent-id",
                "p",
                "spawn",
                "--request-id",
                "key",
                "--name",
                "n",
                "--goal",
                "g",
                "--repository",
                "relative",
                "--worktree",
                str(tmp_path / "worktree"),
                "--branch",
                "new",
            ]
        )
    assert "--repository must be an absolute path" in capsys.readouterr().err


def test_client_allows_only_loopback_http_s_and_disables_proxy_redirects(monkeypatch):
    handlers = []
    monkeypatch.setattr(
        "swarm.agent_client.build_opener", lambda *values: handlers.extend(values) or Opener([])
    )
    assert validate_api_url("http://[::1]:8787/") == "http://[::1]:8787"
    AgentClient("http://localhost:8787")
    assert handlers[0].proxies == {}
    assert handlers[1].redirect_request(None, None, 302, "", {}, "http://127.0.0.1") is None
    for url in ("https://example.com", "http://example.com", "http://user@localhost:8787"):
        with pytest.raises(ValueError):
            validate_api_url(url)


def test_transport_error_gives_idempotent_spawn_guidance(monkeypatch):
    opener = install_opener(monkeypatch, [URLError("lost response")])
    client = AgentClient("http://127.0.0.1:8787", opener=opener)
    with pytest.raises(RuntimeError, match="same --request-id"):
        client.spawn("parent", {"request_id": "stable"})


def test_serve_passes_public_api_url(tmp_path, monkeypatch):
    captured = {}

    def create_app(home, **kwargs):
        captured.update(home=home, **kwargs)
        return object()

    monkeypatch.setattr("swarm.server.create_app", create_app)
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: captured.update(app=app, run=kwargs))
    main(["--home", str(tmp_path), "serve", "--host", "::1", "--port", "9000"])
    assert captured["api_url"] == "http://[::1]:9000"


def test_serve_builds_federation_config_and_remote_restart_capability(tmp_path, monkeypatch):
    captured = {}
    secret = tmp_path / "relay.key"
    secret.write_text("mesh-secret-0123456789-abcdefghijkl\n")
    secret.chmod(0o600)

    def create_app(home, **kwargs):
        captured.update(home=home, **kwargs)
        return object()

    monkeypatch.setattr("swarm.server.create_app", create_app)
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: captured.update(app=app, run=kwargs))
    main(
        [
            "--home",
            str(tmp_path / "home"),
            "serve",
            "--port",
            "9000",
            "--relay-url",
            "wss://relay.example/v1/connect",
            "--relay-node-id",
            "desktop-a",
            "--relay-name",
            "Desktop A",
            "--relay-api-key-file",
            str(secret),
            "--allow-remote-restart",
        ]
    )
    federation = captured["federation_config"]
    assert federation.node_id == "desktop-a"
    assert federation.name == "Desktop A"
    assert federation.api_key == "mesh-secret-0123456789-abcdefghijkl"
    assert federation.local_api_url == "http://127.0.0.1:9000"
    assert federation.allow_remote_restart


def test_relay_serve_accepts_two_rotation_key_files(tmp_path, monkeypatch):
    captured = {}
    keys = []
    for number in (1, 2):
        path = tmp_path / f"key-{number}"
        path.write_text(f"secret-{number}-0123456789-abcdefghijklmnop\n")
        path.chmod(0o600)
        keys.append(path)
    monkeypatch.setattr(
        "swarm.relay.create_relay_app",
        lambda values: captured.update(keys=values) or object(),
    )
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: captured.update(app=app, run=kwargs))
    main(
        [
            "relay",
            "serve",
            "--certfile",
            str(tmp_path / "cert.pem"),
            "--keyfile",
            str(tmp_path / "tls.key"),
            "--api-key-file",
            str(keys[0]),
            "--api-key-file",
            str(keys[1]),
        ]
    )
    assert captured["keys"] == [
        "secret-1-0123456789-abcdefghijklmnop",
        "secret-2-0123456789-abcdefghijklmnop",
    ]
    assert captured["run"]["workers"] == 1
    assert captured["run"]["ssl_certfile"] == str(tmp_path / "cert.pem")
