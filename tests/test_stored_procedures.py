import hashlib

from fastapi.testclient import TestClient

from swarm.server import create_app
from swarm.stored_procedures import StoredProcedures


def test_procedure_catalog_search_preview_and_no_execution(tmp_path):
    app = create_app(tmp_path, recover=False, allowed_hosts=["testserver"])
    library = tmp_path / "stored_procedures"
    with TestClient(app) as client:
        assert client.get("/api/stored-procedures").json() == {"procedures": []}
        library.mkdir()
        script = "raise RuntimeError('This script must not run')\n"
        (library / "inventory.py").write_text(script)
        (library / "inventory.py.md").write_text("Usage: inventory.py report.csv\n")
        (library / "counter.sh").write_text("#!/bin/sh\n# Has --help\n")
        (library / "stored_procedures.md").write_text(
            "# Index\n"
            "- [Inventory CSV](inventory.py) — Summarizes a local inventory CSV.\n"
            "- [Counter](counter.sh) — Counts lines.\n"
            "- [Missing](missing.py) — Is not present.\n"
        )
        base = "/api/stored-procedures"
        response = client.get(base, params={"q": "LOCAL INVENTORY"})
        assert [item["script"] for item in response.json()["procedures"]] == ["inventory.py"]
        result = client.get(base + "/inventory.py").json()
        assert result["source"] == script
        assert result["sha256"] == hashlib.sha256(script.encode()).hexdigest()
        assert result["documentation"] == "Usage: inventory.py report.csv\n"
        assert client.get(base + "/counter.sh").json()["documentation"] is None
        assert client.post(base).status_code == 405


def test_library_only_exposes_indexed_regular_files(tmp_path):
    library = tmp_path / "stored_procedures"
    library.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("outside")
    (library / "linked.py").symlink_to(outside)
    (library / "plain.py").write_text("plain")
    (library / "plain.py.md").symlink_to(outside)
    (library / "unlisted.py").write_text("unlisted")
    (library / "stored_procedures.md").write_text(
        "- [Escape](../outside.py) — Outside the library.\n"
        "- [Link](linked.py) — A linked script.\n"
        "- [Plain](plain.py) — A regular script.\n"
    )
    procedures = StoredProcedures(tmp_path)
    assert [entry["script"] for entry in procedures.list()] == ["plain.py"]
    assert procedures.get("plain.py")["documentation"] is None
    for path in ("linked.py", "../outside.py", "unlisted.py", "stored_procedures.md"):
        assert procedures.get(path) is None


def test_execute_strict_and_transferred_sources(tmp_path):
    library = tmp_path / "stored_procedures"
    library.mkdir()
    source = "import sys\nprint('local:' + ','.join(sys.argv[1:]))\n"
    transferred = "import sys\nprint('remote:' + ','.join(sys.argv[1:]))\n"
    (library / "hello.py").write_text(source)
    (library / "stored_procedures.md").write_text(
        "- [Hello](hello.py) — Prints its arguments.\n"
    )
    procedures = StoredProcedures(tmp_path)
    local_hash = hashlib.sha256(source.encode()).hexdigest()
    result = procedures.execute("hello.py", {
        "mode": "strict", "source_sha256": local_hash, "arguments": ["a", "b"]
    })
    assert result["exit_code"] == 0 and result["stdout"] == "local:a,b\n"
    remote_hash = hashlib.sha256(transferred.encode()).hexdigest()
    result = procedures.execute("hello.py", {
        "mode": "transfer", "source_sha256": remote_hash, "source": transferred,
        "arguments": ["x"],
    })
    assert result["exit_code"] == 0 and result["stdout"] == "remote:x\n"


def test_transfer_mode_does_not_require_destination_publication(tmp_path):
    procedures = StoredProcedures(tmp_path)
    source = "print('portable')\n"
    result = procedures.execute("portable.py", {
        "mode": "transfer", "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "source": source, "arguments": [],
    })
    assert result["exit_code"] == 0 and result["stdout"] == "portable\n"


def test_execution_environment_excludes_controller_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_SECRET_TEST", "must-not-leak")
    library = tmp_path / "stored_procedures"
    library.mkdir()
    source = "import os\nprint(os.environ.get('SWARM_SECRET_TEST', 'absent'))\n"
    (library / "environment.py").write_text(source)
    (library / "stored_procedures.md").write_text(
        "- [Environment](environment.py) — Checks environment isolation.\n"
    )
    result = StoredProcedures(tmp_path).execute("environment.py", {
        "mode": "strict", "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "arguments": [],
    })
    assert result["stdout"] == "absent\n"


def test_strict_execution_preserves_user_cli_profile_without_secret_environment(
    tmp_path, monkeypatch
):
    profile = tmp_path / "user-home"
    config = tmp_path / "xdg-config"
    profile.mkdir()
    config.mkdir()
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("GH_TOKEN", "must-not-leak")
    library = tmp_path / "stored_procedures"
    library.mkdir()
    source = (
        "import os\n"
        "print(os.environ.get('HOME', 'missing'))\n"
        "print(os.environ.get('XDG_CONFIG_HOME', 'missing'))\n"
        "print(os.environ.get('GH_TOKEN', 'absent'))\n"
        "print(os.environ.get('TMPDIR', 'missing'))\n"
    )
    (library / "profile.py").write_text(source)
    (library / "stored_procedures.md").write_text(
        "- [Profile](profile.py) — Checks strict profile access.\n"
    )
    procedures = StoredProcedures(tmp_path)
    source_hash = hashlib.sha256(source.encode()).hexdigest()
    strict = procedures.execute(
        "profile.py", {"mode": "strict", "source_sha256": source_hash, "arguments": []}
    )
    lines = strict["stdout"].splitlines()
    assert lines[:3] == [str(profile), str(config), "absent"]
    assert lines[3].startswith(str(tmp_path / "procedure-runs"))

    transferred = procedures.execute(
        "profile.py",
        {
            "mode": "transfer",
            "source_sha256": source_hash,
            "source": source,
            "arguments": [],
        },
    )
    transferred_lines = transferred["stdout"].splitlines()
    assert transferred_lines[0].startswith(str(tmp_path / "procedure-runs"))
    assert transferred_lines[1:3] == ["missing", "absent"]
    assert transferred_lines[3].startswith(str(tmp_path / "procedure-runs"))


def test_execute_api_rejects_hash_drift(tmp_path):
    app = create_app(tmp_path, recover=False, allowed_hosts=["testserver"])
    library = tmp_path / "stored_procedures"
    library.mkdir()
    (library / "hello.py").write_text("print('hello')\n")
    (library / "stored_procedures.md").write_text(
        "- [Hello](hello.py) — Prints hello.\n"
    )
    with TestClient(app) as client:
        response = client.post("/api/stored-procedures/hello.py/execute", json={
            "mode": "strict", "source_sha256": "0" * 64, "arguments": []
        })
        assert response.status_code == 409
