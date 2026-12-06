import pytest
from test_federation_integration import running_server

from swarm.server import create_app

playwright = pytest.importorskip("playwright.sync_api", reason="optional browser checks")
expect = playwright.expect


@pytest.fixture
def tasks_page(tmp_path, monkeypatch):
    with playwright.sync_playwright() as runner:
        try:
            browser = runner.chromium.launch(headless=True)
        except playwright.Error as exc:
            if any(
                message in str(exc)
                for message in ("Executable doesn't exist", "error while loading shared libraries")
            ):
                pytest.skip("Optional Chromium runtime unavailable")
            raise
        try:
            app = create_app(tmp_path / "home", pi=str(tmp_path / "no-pi"), recover=False)
            controller = app.state.controller
            # Exercise the real create endpoint, but leave agents queued instead of launching Pi.
            monkeypatch.setattr(controller, "tick", controller.refresh)
            with running_server(app) as port:
                base_url = f"http://127.0.0.1:{port}"
                api = runner.request.new_context(
                    base_url=base_url, extra_http_headers={"Connection": "close"}
                )
                page = browser.new_page(base_url=base_url)
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                try:
                    page.goto("/")
                    yield page, api
                    assert not errors
                finally:
                    page.close()
                    api.dispose()
        finally:
            browser.close()


def test_search_stored_procedures_and_preview_plain_text(tasks_page, tmp_path):
    page, _ = tasks_page
    library = tmp_path / "home" / "stored_procedures"
    library.mkdir()
    (library / "stored_procedures.md").write_text(
        "- [Inventory](inventory.py) — Count local items.\n"
    )
    (library / "inventory.py").write_text("# <script>not HTML</script>\n")
    (library / "inventory.py.md").write_text("Usage: inventory.py INPUT\n")
    page.locator("#notifications-button").click()
    page.get_by_role("button", name="Stored procedures", exact=True).click()
    catalog = page.locator("#stored-procedures-dialog")
    search = catalog.get_by_role("searchbox")
    search.fill("unknown")
    expect(catalog.locator("#stored-procedures-list")).to_have_text("No stored procedures found.")
    search.fill("local items")
    catalog.get_by_role("button", name="Inventory — Count local items.").click()
    detail = page.get_by_role("dialog", name="Inventory", exact=True)
    expect(detail.locator("#stored-procedure-doc")).to_have_text("Usage: inventory.py INPUT")
    expect(detail.locator("#stored-procedure-source")).to_have_text("# <script>not HTML</script>")
    assert detail.locator("script").count() == 0
    detail.get_by_role("button", name="Back to procedures").click()
    expect(catalog).to_be_visible()
    expect(search).to_have_value("local items")


def test_tasks_library_crud_and_search(tasks_page, tmp_path):
    page, api = tasks_page
    seed = api.post("/api/tasks", data={"name": "Daily briefing"})
    assert seed.status == 201, seed.text()
    page.locator("#notifications-button").click()
    page.locator("#notifications-dialog").get_by_role("button", name="Tasks", exact=True).click()
    library = page.get_by_role("dialog", name="Tasks", exact=True)
    editor = page.locator("#task-editor-dialog")
    listing = library.locator("#task-list")
    expect(listing.get_by_role("button", name="Daily briefing")).to_be_visible()

    library.get_by_role("button", name="Add Task").click()
    expect(editor.get_by_role("heading")).to_have_text("Add Task")
    expect(editor.get_by_role("button", name="Delete Task")).to_be_hidden()
    folder = str(tmp_path / "work folder")
    fields = {
        "name": "Draft report",
        "prompt": "Summarize the report for {audience:staff}",
        "folder": folder,
        "input_files": "notes.txt\narchive/data.csv",
        "cleanup_prompt": "Write a handoff for {audience}",
    }
    for name, value in fields.items():
        editor.locator(f'[name="{name}"]').fill(value)
    editor.get_by_role("button", name="Save Task").click()
    expect(editor).to_be_hidden()
    task = listing.get_by_role("button", name="Draft report", exact=True)
    task.click()
    expect(editor.get_by_role("heading")).to_have_text("Edit Task")
    for name, value in fields.items():
        expect(editor.locator(f'[name="{name}"]')).to_have_value(value)

    editor.get_by_label("Name", exact=True).fill("Final report")
    editor.get_by_label("Agent cleanup prompt").fill("Archive Q&A notes")
    editor.get_by_role("button", name="Save Task").click()
    expect(editor).to_be_hidden()
    renamed = listing.get_by_role("button", name="Final report", exact=True)
    expect(renamed).to_be_visible()
    expect(task).to_have_count(0)

    search = library.get_by_role("searchbox", name="Search Tasks")
    search.fill("does not exist")
    expect(listing).to_have_text("No Tasks found.")
    search.fill("q&a")  # Search updated content, not the label, and exercise URL encoding.
    expect(listing.get_by_role("button")).to_have_text(["Final report"])
    renamed.click()
    expect(editor.get_by_label("Agent cleanup prompt")).to_have_value("Archive Q&A notes")
    page.once("dialog", lambda confirmation: confirmation.accept())
    editor.get_by_role("button", name="Delete Task").click()
    expect(editor).to_be_hidden()
    expect(listing).to_have_text("No Tasks found.")
    search.clear()
    expect(listing.get_by_role("button")).to_have_text(
        ["Daily briefing", "Long-lived Bot (bundled)"]
    )
    saved = api.get("/api/tasks")
    assert saved.ok, saved.text()
    assert [task for task in saved.json()["tasks"] if not task.get("read_only")] == [seed.json()]


def test_bundled_task_is_viewable_but_not_editable(tasks_page):
    page, _ = tasks_page
    page.locator("#notifications-button").click()
    page.locator("#notifications-dialog").get_by_role("button", name="Tasks", exact=True).click()
    page.locator("#task-list").get_by_role("button", name="Long-lived Bot (bundled)").click()
    editor = page.get_by_role("dialog", name="Bundled Task (read only)")
    expect(editor.locator('[name="prompt"]')).to_have_attribute("readonly", "")
    expect(editor.locator('button[type="submit"]')).to_be_hidden()
    expect(editor.locator("#task-delete")).to_be_hidden()


def test_manual_nested_path_opts_in_to_folder_creation(tasks_page, tmp_path):
    page, _ = tasks_page
    page.get_by_role("button", name="Add", exact=True).click()
    page.get_by_role("menuitem", name="New agent").click()
    create = page.locator("#create-dialog")
    path = str(tmp_path / "missing" / "nested" / "workspace")
    page.once("dialog", lambda dialog: dialog.accept(path))
    create.get_by_role("button", name="Enter path…").click()
    expect(create.locator('[name="folder"]')).to_have_value(path)
    expect(create.locator('[name="create_folder"]')).to_be_checked()


def test_bundled_bot_prefills_name_and_creatable_workspace(tasks_page):
    page, _ = tasks_page
    page.get_by_role("button", name="Add", exact=True).click()
    page.get_by_role("menuitem", name="New agent").click()
    create = page.locator("#create-dialog")
    create.locator("#create-task").select_option(label="Long-lived Bot")
    expect(create.locator('[name="name"]')).to_have_value("New Bot")
    expect(create.locator('[name="folder"]')).to_have_value("~/swarm-bots/New Bot")
    expect(create.locator('[name="create_folder"]')).to_be_checked()
    create.locator("#create-task-parameters").click()
    dialog = page.locator("#task-parameters-dialog")
    dialog.locator('[name="botName"]').fill("My Bot")
    dialog.get_by_role("button", name="Apply parameters").click()
    expect(create.locator('[name="name"]')).to_have_value("My Bot")
    expect(create.locator('[name="folder"]')).to_have_value("~/swarm-bots/My Bot")


@pytest.mark.parametrize("required", [False, True], ids=["all-defaults", "required-and-default"])
def test_task_parameters_and_agent_create_payload(tasks_page, tmp_path, required):
    page, api = tasks_page
    name = "Report review"
    folder = tmp_path / "review"
    folder.mkdir()
    prompt = "Review {topic} for {audience:staff}" if required else "Review for {audience:staff}"
    template = {
        "name": name,
        "prompt": prompt,
        "folder": str(folder),
        "input_files": ["inputs/{audience}.md", "shared notes.txt"],
        "cleanup_prompt": "Write a handoff for {audience}",
    }
    if required:
        template["folder"] += "/{topic}"
        (folder / "quarterly").mkdir()
    seeded = api.post("/api/tasks", data=template)
    assert seeded.status == 201, seeded.text()
    task = seeded.json()

    page.get_by_role("button", name="Add", exact=True).click()
    page.get_by_role("menuitem", name="New agent").click()
    create = page.locator("#create-dialog")
    task_picker = create.locator("#create-task")
    goal = create.get_by_label("Goal", exact=True)
    working_folder = create.locator('[name="folder"]')
    files = create.locator('[name="input_files"]')
    cleanup = create.locator('[name="cleanup_prompt"]')
    launch = create.get_by_role("button", name="Launch agent")
    params_button = create.get_by_role("button", name="Parameters…")
    params = page.get_by_role("dialog", name="Task parameters")
    apply = params.get_by_role("button", name="Apply parameters")

    task_picker.select_option(label=name)
    expect(create.get_by_label("Name", exact=True)).to_have_value(name)
    if required:
        expect(create.get_by_role("status")).to_contain_text("Set required Task parameters")
        launch.click()
        expect(create.get_by_role("alert")).to_contain_text("parameters before launching")
        assert api.get("/api/state").json()["agents"] == []
        params_button.click()
        topic = params.get_by_label("topic", exact=True)
        expect(topic).to_have_value("")
        expect(params.get_by_label("audience", exact=True)).to_have_value("staff")
        apply.click()
        expect(params).to_be_visible()
        assert not topic.evaluate("el => el.validity.valid")
        topic.fill("quarterly")
        apply.click()
        expect(params).to_be_hidden()
        folder /= "quarterly"

    expect(goal).to_have_value("Review quarterly for staff" if required else "Review for staff")
    expect(working_folder).to_have_value(str(folder))
    expect(files).to_have_value("inputs/staff.md\nshared notes.txt")
    expect(cleanup).to_have_value("Write a handoff for staff")

    manual_goal = "Review the revised publication checklist"
    goal.fill(manual_goal)
    params_button.click()
    if required:
        expect(params.get_by_label("topic", exact=True)).to_have_value("quarterly")
    audience = params.get_by_label("audience", exact=True)
    expect(audience).to_have_value("staff")
    audience.fill("editors")
    apply.click()
    expect(params).to_be_hidden()
    expect(goal).to_have_value(manual_goal)
    expect(files).to_have_value("inputs/editors.md\nshared notes.txt")
    expect(cleanup).to_have_value("Write a handoff for editors")
    files.fill("  inputs/editors.md\n\n  shared notes.txt  \n")

    with page.expect_response(
        lambda response: response.url.endswith("/api/agents") and response.request.method == "POST"
    ) as launched:
        launch.click()
    response = launched.value
    assert response.status == 201, response.text()
    payload = {
        "name": name,
        "goal": manual_goal,
        "folder": str(folder),
        "input_files": ["inputs/editors.md", "shared notes.txt"],
        "cleanup_prompt": "Write a handoff for editors",
    }
    assert response.request.post_data_json == payload | {
        "create_worktree": False,
        "automatic_worktree_path": False,
    }
    agent = response.json()
    assert {key: agent[key] for key in payload} == payload
    expect(create).to_be_hidden()
    expect(page.locator(f'[data-agent-id="{agent["id"]}"]')).to_be_visible()
    # Applying and launching from a Task must not mutate the reusable template.
    assert api.get(f"/api/tasks/{task['id']}").json() == task
