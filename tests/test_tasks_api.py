from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from test_auth import login, password_file
from test_password_relay import http
from test_password_relay import pair as pair

from swarm.server import create_app
from swarm.tasks import MAX_TASK_BODY, Tasks

BASE = "/api/tasks"
SAMPLE = {"name": "Backup", "prompt": "Summarize the report", "folder": "./not-created"}
BOT_ID = "4e614ce8-6414-4752-9616-4b225a477f84"
BOT_PATH = f"{BASE}/{BOT_ID}"


def app_for(home, **kwargs):
    return create_app(home, recover=False, allowed_hosts=["testserver"], **kwargs)


def test_crud_search_and_persistence(tmp_path):
    home = tmp_path / "home"
    with TestClient(app_for(home)) as client:
        bot = client.get(BOT_PATH).json()
        assert client.get(BASE).json() == {"tasks": [bot]}
        response = client.post(BASE, json=SAMPLE | {"name": "  Backup  "})
        assert response.status_code == 201
        first = response.json()
        assert UUID(first["id"]).version == 4
        assert first == SAMPLE | {
            "id": first["id"],
            "input_files": [],
            "cleanup_prompt": None,
            "parameters": [],
        }
        path = f"{BASE}/{first['id']}"
        assert client.post(path + "/render", json={"values": {}}).json() == first
        updated = client.patch(
            path,
            json={
                "folder": r"C:\Work\ßcrape",
                "input_files": ["not-present.csv"],
                "cleanup_prompt": "Write a recap",
            },
        )
        assert updated.status_code == 200 and updated.json()["id"] == first["id"]
        assert client.get(path).json() == updated.json()
        assert client.post(BASE, json=SAMPLE | {"name": "alpha"}).status_code == 201
        assert [item["name"] for item in client.get(BASE).json()["tasks"]] == [
            "alpha",
            "Backup",
            "Long-lived Bot",
        ]
        for query in (" baCKUP ", "SSCRAPE", "Present.csv", "RECAP"):
            assert client.get(BASE, params={"q": query}).json() == {"tasks": [updated.json()]}
        assert len(client.get(BASE, params={"q": "summarize"}).json()["tasks"]) == 2
        assert client.get(BASE, params={"q": "no-task-with-this-title"}).json() == {"tasks": []}
        assert client.get("/api/state").json()["agents"] == []

    with TestClient(app_for(home)) as client:
        assert client.get(path).json() == updated.json()
        response = client.patch(path, json={"cleanup_prompt": None, "input_files": []})
        assert response.json()["cleanup_prompt"] is None and response.json()["input_files"] == []
        deleted = client.delete(path)
        assert deleted.status_code == 204 and deleted.content == b""
        for method, suffix, body in (
            ("GET", "", None),
            ("PATCH", "", {"name": "Other"}),
            ("DELETE", "", None),
            ("POST", "/render", {"values": {}}),
        ):
            assert client.request(method, path + suffix, json=body).status_code == 404
        assert client.get(BASE + "/not-a-uuid").status_code == 404
        assert [item["name"] for item in client.get(BASE).json()["tasks"]] == [
            "alpha",
            "Long-lived Bot",
        ]


def test_bundled_bot_is_searchable_renderable_and_not_writable(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        bot = client.get(BOT_PATH).json()
        assert bot["name"] == "Long-lived Bot" and bot["read_only"] is True
        assert client.get(BASE, params={"q": "loopback"}).json() == {"tasks": [bot]}
        assert [p["name"] for p in bot["parameters"]] == [
            "botName",
            "soul",
            "agentSeed",
        ]
        assert bot["parameters"][0]["default"] == "New Bot"
        defaults = client.post(BOT_PATH + "/render", json={"values": {}}).json()
        assert defaults["agent_name"] == "New Bot" and defaults["create_folder"] is True
        assert defaults["folder"] == "~/swarm-bots/New Bot"
        data = client.post(BOT_PATH + "/render", json={"values": {"botName": "Atlas"}}).json()
        assert "You are Atlas" in data["prompt"] and "AGENTS.override.md" in data["prompt"]
        assert data["agent_name"] == "Atlas" and data["folder"] == "~/swarm-bots/Atlas"
        assert client.patch(BOT_PATH, json={"name": "Overwrite"}).status_code == 409
        assert client.delete(BOT_PATH).status_code == 409
        assert client.get(BOT_PATH).json() == bot
        assert not (tmp_path / "tasks.json").exists()


def test_only_name_is_required_and_blank_fields_can_be_saved(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        assert client.post(BASE, json={}).status_code == 400
        response = client.post(BASE, json={"name": "Minimal"})
        assert response.status_code == 201
        saved = response.json()
        assert saved == {
            "id": saved["id"],
            "name": "Minimal",
            "prompt": "",
            "folder": "",
            "input_files": [],
            "cleanup_prompt": None,
            "parameters": [],
        }
        path = f"{BASE}/{saved['id']}"
        assert client.post(path + "/render", json={"values": {}}).json() == saved
        assert client.patch(path, json=SAMPLE).status_code == 200
        blank = {"prompt": "", "folder": "  ", "cleanup_prompt": ""}
        assert client.patch(path, json=blank).json() == saved | SAMPLE | blank
        assert client.post(BASE, json={"name": "Blank"} | blank).status_code == 201


def test_parameters_are_discovered_and_rendered_literally_without_saving(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        literal = "{{who}} {{file2:ignored}} {{{nested}}} {invalid:x\ny} {invalid:x{ y}"
        template = {
            "name": "Literal {name}",
            "prompt": "{who}{who} " + literal,
            "folder": "/{_folder: My Documents:Archive }",
            "input_files": ["{who}/{file2}", "{_folder}", "static"],
            "cleanup_prompt": "{cleanup:} {who} {file2:é}",
        }
        response = client.post(BASE, json=template)
        assert response.status_code == 201
        saved = response.json()
        path = f"{BASE}/{saved['id']}"
        assert saved["parameters"] == [
            {"name": "who", "default": None},
            {"name": "_folder", "default": " My Documents:Archive "},
            {"name": "file2", "default": "é"},
            {"name": "cleanup", "default": ""},
        ]
        who = r"{file2} \1"
        rendered = client.post(path + "/render", json={"values": {"who": who}})
        assert rendered.status_code == 200
        assert rendered.json() == saved | {
            "prompt": who * 2 + " " + literal,
            "folder": "/ My Documents:Archive ",
            "input_files": [who + "/é", " My Documents:Archive ", "static"],
            "cleanup_prompt": " " + who + " é",
        }
        override = client.post(
            path + "/render", json={"values": {"who": "", "file2": "override", "cleanup": "!"}}
        )
        assert override.status_code == 200
        assert override.json()["cleanup_prompt"] == "!  override"
        assert override.json()["input_files"][0] == "/override"
        assert client.get(path).json() == saved
        assert saved in client.get(BASE).json()["tasks"]
        for invalid in (
            {},
            {"values": []},
            {"values": {"file2": "override"}},
            {"values": {"who": who, "extra": "x"}},
            {"values": {"who": 0}},
        ):
            assert client.post(path + "/render", json=invalid).status_code == 400
        assert client.patch(path, json={"prompt": "{new}"}).json()["parameters"] == [
            {"name": "new", "default": None},
            saved["parameters"][1],
            saved["parameters"][0],
            *saved["parameters"][2:],
        ]


def test_conflicting_explicit_defaults_are_rejected_without_saving(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        template = {"name": "Defaults", "prompt": "{x:}{x:}", "folder": "{x}"}
        rejected = client.post(BASE, json=template | {"folder": "{x:other}"})
        assert rejected.status_code == 400
        assert client.get(BASE, params={"q": "Defaults"}).json() == {"tasks": []}

        saved = client.post(BASE, json=template).json()
        path = f"{BASE}/{saved['id']}"
        assert saved["parameters"] == [{"name": "x", "default": ""}]
        assert client.patch(path, json={"input_files": ["{x: }/"]}).status_code == 400
        assert client.get(path).json() == saved
        assert client.post(path + "/render", json={"values": {}}).json() == saved | {
            "prompt": "",
            "folder": "",
        }


def test_validation_limits_and_corruption_do_not_destroy_data(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        for fields in (
            {"id": str(uuid4())},
            {"parameters": []},
            {"name": "  "},
            {"folder": None},
            {"prompt": 0},
            {"input_files": "test"},
            {"input_files": [""]},
            {"cleanup_prompt": []},
        ):
            assert client.post(BASE, json=SAMPLE | fields).status_code == 400
        for payload in (b"not-json", b"[]", b"x" * (MAX_TASK_BODY + 1), b"[" * 10000):
            assert client.post(BASE, content=payload).status_code == 400
        saved = client.post(BASE, json=SAMPLE | {"prompt": "{x}" * 1000}).json()
        path = f"{BASE}/{saved['id']}"
        assert client.post(path + "/render", json={"values": {"x": "x" * 1000}}).status_code == 400
        assert client.patch(path, json={"folder": False}).status_code == 400
        assert client.get(path).json() == saved

        registry = tmp_path / "tasks.json"
        broken = '{"private-value":'
        registry.write_text(broken, encoding="utf-8")
        for response in (client.get(BASE), client.post(BASE, json=SAMPLE)):
            assert response.status_code == 409 and "private-value" not in response.text
        assert registry.read_text(encoding="utf-8") == broken


def test_mutations_across_store_instances_do_not_lose_updates(tmp_path):
    registry = Tasks(tmp_path)
    task_id = registry.create(SAMPLE)["id"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        left = pool.submit(Tasks(tmp_path).update, task_id, {"name": "Updated"})
        right = pool.submit(Tasks(tmp_path).update, task_id, {"folder": "/updated"})
        left.result()
        right.result()
        created = list(pool.map(lambda _: Tasks(tmp_path).create(SAMPLE), range(12)))
    assert len({task["id"] for task in created}) == 12
    assert len([item for item in registry.list() if not item.get("read_only")]) == 13
    assert registry.get(task_id)["name"] == "Updated"
    assert registry.get(task_id)["folder"] == "/updated"


def test_task_routes_require_operator_auth(tmp_path):
    app = app_for(tmp_path / "home", password_file=password_file(tmp_path))
    with TestClient(app, client=("127.0.0.1", 10000)) as client:
        owner = login(client)
        service = app.state.access.service_file.read_text(encoding="utf-8").strip()
        created = client.post(BASE, json=SAMPLE, headers=owner)
        assert created.status_code == 201 and created.headers["cache-control"] == "no-store"
        path = f"{BASE}/{created.json()['id']}"
        for method, endpoint in (
            ("GET", BASE),
            ("POST", BASE),
            ("GET", path),
            ("PATCH", path),
            ("DELETE", path),
            ("POST", path + "/render"),
        ):
            assert client.request(method, endpoint, json={}).status_code == 401
            assert (
                client.request(
                    method, endpoint, json={}, headers={"Authorization": "Bearer " + service}
                ).status_code
                == 403
            )
        assert client.get(path, headers=owner).json() == created.json()


def test_federated_tasks_are_authenticated_and_destination_local(pair):
    app_a, app_b, base, headers = pair
    remote = "/api/federation/beta/proxy"
    endpoint = remote + BASE
    assert http(base, endpoint)[0] == 401
    assert http(base, endpoint, headers=headers)[0] == 401
    svc_a = app_a.state.access.service_file.read_text().strip()
    assert http(base, endpoint, headers={"Authorization": "Bearer " + svc_a})[0] == 403
    svc_b = app_b.state.access.service_file.read_text().strip()
    assert (
        http(base, endpoint, headers=headers | {"X-Swarm-Authorization": "Bearer " + svc_b})[0]
        == 401
    )
    status, auth = http(
        base,
        remote + "/api/auth/login",
        "POST",
        {"password": "beta-separate-test-password"},
        headers,
    )
    assert status == 200
    both = headers | {"X-Swarm-Authorization": "Bearer " + auth["token"]}
    status, task = http(base, endpoint, "POST", SAMPLE, both)
    assert status == 201
    status, bot = http(base, BOT_PATH, headers=headers)
    assert status == 200 and bot["read_only"] is True
    assert http(base, BASE, headers=headers) == (200, {"tasks": [bot]})
    assert http(base, endpoint + "?q=Backup", headers=both) == (200, {"tasks": [task]})
    assert Tasks(app_b.state.controller.store.home).get(task["id"]) == task
    path = f"{endpoint}/{task['id']}"
    assert http(base, path, "PATCH", {"prompt": "{target:beta}"}, both)[0] == 200
    assert http(base, path + "/render", "POST", {"values": {}}, both)[1]["prompt"] == "beta"
    assert http(base, path, "DELETE", headers=both)[0] == 204
    assert http(base, endpoint, headers=both) == (200, {"tasks": [bot]})
