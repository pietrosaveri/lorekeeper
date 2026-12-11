"""Phase 4: accounts, login, invites, upload, tokens and /mcp auth."""

import re
import sqlite3
import time

import pytest
from starlette.testclient import TestClient

from lorekeeper import ingest, memory, web
from test_ingest import fake_claude


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CLAUDE", fake_claude(tmp_path, {"summary": "A note."}))
    root, data = tmp_path / "mem", tmp_path / "data"
    memory.init(root)
    app = web.create_app(root, data)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client, root, data


def signup(client, name, email, invite=""):
    url = f"/signup?invite={invite}" if invite else "/signup"
    return client.post(url, data={"name": name, "email": email, "password": "password123"})


def invite_code(client) -> str:
    page = client.post("/admin", data={"action": "invite"}).text
    return re.search(r"invite=([\w-]+)", page).group(1)


def test_first_account_is_owner_and_others_need_an_invite(setup):
    owner, root, data = setup
    assert signup(owner, "Pietro", "p@x.it").url.path == "/upload"
    assert "People" in owner.get("/upload").text  # owner sees the admin link

    stranger = TestClient(owner.app, base_url="http://127.0.0.1")
    assert "Ask the owner for an invite" in stranger.get("/signup").text
    assert "not valid" in signup(stranger, "Eve", "e@x.it", invite="made-up").text

    code = invite_code(owner)
    assert signup(stranger, "Anna", "a@x.it", invite=code).url.path == "/upload"
    assert "People" not in stranger.get("/upload").text
    assert stranger.get("/admin").url.path == "/login"  # members cannot manage people

    late = TestClient(owner.app, base_url="http://127.0.0.1")
    assert "not valid" in signup(late, "Bo", "b@x.it", invite=code).text  # invites work once


def test_login_and_logout(setup):
    client, _, _ = setup
    signup(client, "Pietro", "p@x.it")
    client.post("/logout")
    assert client.get("/upload").url.path == "/login"
    assert "Wrong email or password" in client.post("/login", data={"email": "p@x.it", "password": "nope"}).text
    assert client.post("/login", data={"email": "P@X.it", "password": "password123"}).url.path == "/upload"


def test_upload_needs_a_linked_claude_login(setup):
    client, _, _ = setup
    signup(client, "Pietro", "p@x.it")
    assert "Link your Claude login before uploading" in client.get("/upload").text
    client.post("/account", data={"action": "claude", "claude_token": "t"})
    assert "Drop files here" in client.get("/upload").text


def test_upload_is_ingested_with_the_uploaders_name(setup):
    client, root, _ = setup
    signup(client, "Pietro", "p@x.it")
    client.post("/account", data={"action": "claude", "claude_token": "t"})
    client.post("/upload", files=[("files", ("002_b.md", b"second")), ("files", ("001_a.md", b"first"))],
                data={"note": "", "initial": "on"})

    for _ in range(100):  # the worker thread ingests in the background
        jobs = client.get("/jobs").json()
        if all(j["status"].startswith("done") for j in jobs) and len(jobs) == 2:
            break
        time.sleep(0.1)
    assert [j["status"] for j in jobs] == ["done · seq 2", "done · seq 1"]  # sorted by name
    assert (root / "knowledge" / "a.md").exists() and (root / "raw" / "b.md").exists()
    assert "Pietro" in memory.history(root, "knowledge/a.md")
    assert [p.name for p in (root / "inbox").iterdir()] == [".gitkeep"]
    assert "2 files uploaded" in client.get("/upload?sent=2").text


def test_mcp_needs_a_valid_personal_token(setup):
    client, _, data = setup
    signup(client, "Pietro", "p@x.it")
    assert client.post("/mcp", json={}).status_code == 401
    assert client.post("/mcp?token=lk_wrong", json={}).status_code == 401

    token = re.search(r"lk_[\w-]+", client.post("/account", data={"action": "token"}).text).group(0)
    accepted = client.post("/mcp", json={}, headers={"Authorization": f"Bearer {token}"})
    assert accepted.status_code != 401  # past auth; the MCP layer answers the empty request

    # a new token replaces the old one
    new = re.search(r"lk_[\w-]+", client.post("/account", data={"action": "token"}).text).group(0)
    assert client.post("/mcp", json={}, headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.post("/mcp", json={}, headers={"Authorization": f"Bearer {new}"}).status_code != 401


def test_claude_token_is_stored_encrypted(setup):
    client, _, data = setup
    signup(client, "Pietro", "p@x.it")
    client.post("/account", data={"action": "claude", "claude_token": "sk-ant-oat-secret"})
    stored = sqlite3.connect(data / "accounts.db").execute("select claude_token from users").fetchone()[0]
    assert b"sk-ant-oat-secret" not in stored
    assert "Linked" in client.get("/account").text


def test_claude_token_is_shown_masked_and_removed_only_on_purpose(setup):
    client, _, _ = setup
    signup(client, "Pietro", "p@x.it")
    client.post("/account", data={"action": "claude", "claude_token": "sk-ant-oat01-abcdefghijklmnop-wxyz"})
    page = client.get("/account").text
    assert "sk-ant…wxyz" in page and "abcdefghijklmnop" not in page

    empty = client.post("/account", data={"action": "claude", "claude_token": "  "}).text
    assert "Paste your Claude token" in empty and "sk-ant…wxyz" in empty  # still linked

    client.post("/account", data={"action": "claude_remove"})
    assert "Not linked yet" in client.get("/account").text
    assert "Link your Claude login before uploading" in client.get("/upload").text


def test_files_browse_view_and_owner_edit(setup):
    owner, root, _ = setup
    signup(owner, "Pietro", "p@x.it")
    memory.write_note(root, "knowledge/prices.md", "Pro: 49 EUR", "Anna", "Prices.")

    listing = owner.get("/files?path=knowledge").text
    assert "prices.md" in listing and "Prices" in listing and "seq 1" in listing
    view = owner.get("/files?path=knowledge/prices.md").text
    assert "Pro: 49 EUR" in view and "Edit" in view and "Anna" in view  # history shows the author

    form = owner.get("/files?path=knowledge/prices.md&edit=1").text
    seen = re.search(r"name=seen value=(\w+)", form).group(1)
    text = (root / "knowledge/prices.md").read_text().replace("49", "59")
    saved = owner.post("/files?path=knowledge/prices.md", data={"text": text, "seen": seen}).text
    assert "Saved and committed" in saved
    assert "Pro: 59 EUR" in (root / "knowledge/prices.md").read_text()
    assert "Pietro  Edit knowledge/prices.md" in memory.history(root, "knowledge/prices.md")

    stale = owner.post("/files?path=knowledge/prices.md", data={"text": "x", "seen": seen}).text
    assert "changed since you opened it" in stale  # the file moved on after `seen`
    bad = owner.post("/files?path=knowledge/prices.md",
                     data={"text": "---\ntitle: [oops\n---\n", "seen": web.digest(root / "knowledge/prices.md")}).text
    assert "not valid YAML" in bad


def test_files_column_view_and_previews(setup):
    owner, root, _ = setup
    signup(owner, "Pietro", "p@x.it")
    memory.write_note(root, "knowledge/prices.md", "# Prices\n\n<!-- page 2 -->\n<script>x</script> **Pro**",
                      "Anna", "Prices.")
    (root / "raw" / "deck.pdf").write_bytes(b"%PDF-1.4")
    (root / "raw" / "logo.png").write_bytes(b"png")

    view = owner.get("/files?path=knowledge/prices.md").text
    assert view.count("class=col>") == 2  # the root column and knowledge/
    assert 'class="sel dir"' in view and 'class="sel"' in view  # the path is highlighted
    assert "<h1>Prices</h1>" in view and "<strong>Pro</strong>" in view and "Page 2" in view
    assert "<script>x</script>" not in view  # raw HTML in documents stays text
    assert "&lt;script&gt;" in owner.get("/files?path=knowledge/prices.md&view=text").text

    assert '<iframe src="/files/raw?path=raw/deck.pdf"' in owner.get("/files?path=raw/deck.pdf").text
    assert '<img src="/files/raw?path=raw/logo.png"' in owner.get("/files?path=raw/logo.png").text
    assert owner.get("/files?path=raw").text.count("class=col>") == 2  # a folder: its contents, no preview


def test_members_and_originals_cannot_be_edited(setup):
    owner, root, _ = setup
    signup(owner, "Pietro", "p@x.it")
    memory.write_note(root, "knowledge/prices.md", "Pro: 49 EUR", "Anna", "Prices.")
    (root / "raw" / "prices.txt").write_text("original")
    assert "Edit</a>" not in owner.get("/files?path=raw/prices.txt").text

    member = TestClient(owner.app, base_url="http://127.0.0.1")
    signup(member, "Anna", "a@x.it", invite=invite_code(owner))
    assert "Edit</a>" not in member.get("/files?path=knowledge/prices.md").text
    seen = web.digest(root / "knowledge/prices.md")
    member.post("/files?path=knowledge/prices.md", data={"text": "hacked", "seen": seen})
    assert "Pro: 49 EUR" in (root / "knowledge/prices.md").read_text()


def test_raw_files_are_served_safely(setup):
    client, root, _ = setup
    assert client.get("/files/raw?path=TIMELINE.md").url.path == "/login"  # login required
    signup(client, "Pietro", "p@x.it")
    (root / "raw" / "page.html").write_text("<script>alert(1)</script>")
    response = client.get("/files/raw?path=raw/page.html")
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["content-security-policy"] == "sandbox"
    for bad in ["../../etc/passwd", ".git/config", "inbox/.gitkeep"]:
        assert client.get(f"/files/raw?path={bad}").status_code == 404


def wait_for_jobs(client, count):
    for _ in range(100):  # the worker thread ingests in the background
        jobs = client.get("/jobs").json()
        if len(jobs) == count and all(j["status"] not in ("waiting", "processing") for j in jobs):
            return jobs
        time.sleep(0.1)
    return jobs


def test_waiting_uploads_resume_after_a_restart(setup, tmp_path):
    client, root, data = setup
    signup(client, "Pietro", "p@x.it")
    client.post("/account", data={"action": "claude", "claude_token": "t"})

    # left in inbox/ by a server that stopped: an old upload without .job.json,
    # and one that was being ingested both times the server stopped
    (root / "inbox" / "old").mkdir()
    (root / "inbox" / "old" / "notes.md").write_text("Waiting.")
    (root / "inbox" / "stuck").mkdir()
    (root / "inbox" / "stuck" / "huge.md").write_text("Too big.")
    (root / "inbox" / "stuck" / ".job.json").write_text(
        '{"user_id": 1, "note": "", "batch": "", "tries": 2}')

    with TestClient(web.create_app(root, data), base_url="http://127.0.0.1") as restarted:
        restarted.post("/login", data={"email": "p@x.it", "password": "password123"})
        jobs = {j["file"]: j for j in wait_for_jobs(restarted, 2)}
    assert jobs["notes.md"]["status"] == "done · seq 1" and jobs["notes.md"]["by"] == "Pietro"
    assert jobs["huge.md"]["status"].startswith("failed: the server stopped twice")
    assert "Pietro" in memory.history(root, "knowledge/notes.md")
    assert [p.name for p in (root / "inbox").iterdir()] == [".gitkeep"]


def test_setup_commits_only_the_layout(setup):
    _, root, _ = setup
    (root / "raw" / "half-done.pdf").write_bytes(b"%PDF-1.4")  # an ingest that was cut off
    memory.init(root)  # what a restart does
    assert "half-done" not in memory.git(root, "ls-files")
