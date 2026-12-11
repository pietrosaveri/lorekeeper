"""Ingest tests with text files and a fake `claude`, so they run offline and fast."""

import json
import stat

import pytest

from lorekeeper import ingest, memory


def fake_claude(tmp_path, analysis: dict, state: str = "# Current state\n\n- updated"):
    """A script that answers like `claude -p`: JSON for analysis, a file for the state."""
    script = tmp_path / "claude"
    script.write_text(
        "#!/bin/sh\n"
        "prompt=$(cat)\n"
        'case "$prompt" in *current_file*) cat <<\'EOF\'\n'
        f"```markdown\n{state}\n```\nEOF\n;;\n"
        "*) cat <<'EOF'\n"
        f"{json.dumps(analysis)}\nEOF\n;; esac\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


@pytest.fixture
def root(tmp_path):
    memory.init(tmp_path / "mem")
    return tmp_path / "mem"


def doc(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text)
    return path


def test_slug_is_stable_across_names():
    from pathlib import Path
    assert memory.slug_from(Path("003_Listino Prezzi Società.PDF")) == "listino-prezzi-societa"
    assert memory.slug_from(Path("listino-prezzi-societa.pdf")) == "listino-prezzi-societa"


def test_ingest_writes_original_markdown_log_and_commit(root, tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CLAUDE", fake_claude(tmp_path, {
        "summary": "Prices for 2025.", "supersedes": None, "confident": False,
        "change": "Pro plan now 59 EUR"}))
    meta = ingest.ingest(root, doc(tmp_path, "001_Prices.md", "Pro: 59 EUR"), "Anna", batch="initial", token="t")

    assert meta["seq"] == 1 and meta["title"] == "Prices" and meta["batch"] == "initial"
    assert (root / "raw/prices.md").read_text() == "Pro: 59 EUR"
    assert "Pro: 59 EUR" in (root / "knowledge/prices.md").read_text()
    assert "seq 1 · " in (root / "TIMELINE.md").read_text()
    assert (root / "CURRENT_STATE.md").read_text() == "# Current state\n\n- updated\n"  # fence removed
    assert "Upload 001_Prices.md - Anna" in memory.history(root, "knowledge/prices.md")
    assert not meta["needs_review"]


def test_same_name_is_a_new_version(root, tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CLAUDE", fake_claude(tmp_path, {"summary": "s"}))
    ingest.ingest(root, doc(tmp_path, "Prices.md", "v1"), "Anna", token="t")
    meta = ingest.ingest(root, doc(tmp_path, "prices.md", "v2"), "Bo", token="t")

    old, _ = memory.split_frontmatter((root / "archive/knowledge/prices.seq1.md").read_text())
    assert old["status"] == "superseded" and old["superseded_by"] == "knowledge/prices.md"
    assert (root / "archive/raw/prices.seq1.md").read_text() == "v1"
    assert meta["seq"] == 2 and meta["supersedes"] == "archive/knowledge/prices.seq1.md"


def test_unsure_supersession_replaces_nothing(root, tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CLAUDE", fake_claude(tmp_path, {"summary": "s"}))
    ingest.ingest(root, doc(tmp_path, "prices.md", "v1"), "Anna", token="t")
    monkeypatch.setattr(ingest, "CLAUDE", fake_claude(tmp_path, {
        "summary": "s", "supersedes": "prices", "confident": False}))
    meta = ingest.ingest(root, doc(tmp_path, "tariffs.md", "v2"), "Anna", token="t")

    assert (root / "knowledge/prices.md").exists()
    assert meta["needs_review"] and "may replace knowledge/prices.md" in meta["review_notes"][0]


def test_confident_supersession_archives_the_old_document(root, tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CLAUDE", fake_claude(tmp_path, {"summary": "s"}))
    ingest.ingest(root, doc(tmp_path, "prices.md", "v1"), "Anna", token="t")
    monkeypatch.setattr(ingest, "CLAUDE", fake_claude(tmp_path, {
        "summary": "s", "supersedes": "prices", "confident": True}))
    meta = ingest.ingest(root, doc(tmp_path, "tariffs-2026.md", "v2"), "Anna", token="t")

    assert not (root / "knowledge/prices.md").exists()
    assert meta["supersedes"] == "archive/knowledge/prices.seq1.md"


def test_failed_summary_still_saves_and_flags(root, tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CLAUDE", str(tmp_path / "missing-claude"))
    meta = ingest.ingest(root, doc(tmp_path, "notes.md", "text"), "Anna", token="t")
    assert (root / "knowledge/notes.md").exists()
    assert meta["needs_review"] and meta["summary"] == ""


def test_no_server_login_fallback(root, tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CLAUDE", fake_claude(tmp_path, {"summary": "s"}))
    meta = ingest.ingest(root, doc(tmp_path, "notes.md", "text"), "Anna")  # no token
    assert meta["summary"] == "" and "has not linked a Claude login" in meta["review_notes"][0]


def test_inbox_is_emptied_and_untracked(root, tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CLAUDE", fake_claude(tmp_path, {"summary": "s"}))
    (root / "inbox/b.md").write_text("second")
    (root / "inbox/a.md").write_text("first")
    results = ingest.ingest_inbox(root, "Anna", token="t")
    assert [m["original"] for m in results] == ["raw/a.md", "raw/b.md"]
    assert [p.name for p in (root / "inbox").iterdir()] == [".gitkeep"]
    assert memory.git(root, "status", "--porcelain") == ""
