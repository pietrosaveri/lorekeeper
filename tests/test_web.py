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
