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
