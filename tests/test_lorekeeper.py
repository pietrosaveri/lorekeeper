import pytest

from lorekeeper import memory, sandbox


@pytest.fixture
def root(tmp_path):
    memory.init(tmp_path)
    (tmp_path / "knowledge" / "pricing.md").write_text("---\ntitle: Pricing\nseq: 4\n---\n\nPro plan: 49 EUR\n")
    return tmp_path


# --- sandbox ----------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "ls knowledge",
    "grep -rn 49 knowledge",
    "cat knowledge/*.md",
    "grep -r Pro knowledge | wc -l",
    "find . -name '*.md'",
    "git log --oneline",
])
def test_allowed_commands_run(root, command):
    out = sandbox.run(command, root)
    assert "not allowed" not in out


@pytest.mark.parametrize("command", [
    "rm -rf knowledge",
    "cat /etc/passwd",
    "cat ../secret",
    "cat ~/.ssh/id_rsa",
    "grep -f/etc/passwd x",
    "cat .git/config",
    "find . -exec rm {} ;",
    "find . -delete",
    "sort -o out.txt TIMELINE.md",
    "sort -uo out.txt TIMELINE.md",
    "git -c core.pager=sh log",
    "git push",
    "git diff --no-index a b",
    "ls > out.txt",
    "ls; rm x",
    "ls && rm x",
    "ls $(rm x)",
    "rg --pre sh x",
])
def test_dangerous_commands_are_refused(root, command):
    with pytest.raises(sandbox.Refused):
        sandbox.run(command, root)


def test_pipes_and_globs(root):
    assert sandbox.run("cat knowledge/*.md | grep Pro", root).strip() == "Pro plan: 49 EUR"


# --- memory -----------------------------------------------------------------

def test_init_creates_layout(root):
    for name in memory.FOLDERS + memory.TOP_FILES:
        assert (root / name).exists()


def test_resolve_refuses_escapes(root):
    for bad in ["../x", "/etc/passwd", ".git/config", "knowledge/../../x"]:
        with pytest.raises(ValueError):
            memory.resolve(root, bad)


def test_write_note_sets_frontmatter_and_commits(root):
    meta = memory.write_note(root, "knowledge/003_client-list.md", "---\nseq: 999\n---\nAcme", "Anna", "Our clients.")
    assert meta["seq"] == 5  # one more than the highest existing seq, not 999
    assert meta["title"] == "Client list"
    assert meta["uploaded_by"] == "Anna"
    assert "Acme" in (root / "knowledge" / "003_client-list.md").read_text()
    assert "seq 5: Add knowledge/003_client-list.md" in memory.history(root)
    assert "Anna" in memory.history(root, "knowledge/003_client-list.md")


def test_rewrite_keeps_fields_and_gets_new_seq(root):
    memory.write_note(root, "knowledge/a.md", "v1", "Anna", "First.")
    meta = memory.write_note(root, "knowledge/a.md", "v2", "Bo")
    assert meta["seq"] == 6 and meta["summary"] == "First."
    old = memory.history(root, "knowledge/a.md", "HEAD~1")
    assert "v1" in old and "v2" not in old


def test_write_note_only_under_knowledge(root):
    for bad in ["raw/x.md", "TIMELINE.md", "knowledge/x.txt", "archive/x.md"]:
        with pytest.raises(ValueError):
            memory.write_note(root, bad, "x", "Anna")


def test_history_refuses_option_revs(root):
    with pytest.raises(ValueError):
        memory.history(root, "TIMELINE.md", "--output=/tmp/x")


# --- mirror to GitHub ---------------------------------------------------------

def test_commits_are_pushed_to_the_remote(root, tmp_path):
    import threading
    remote = tmp_path.parent / f"{tmp_path.name}-remote.git"
    memory.git(tmp_path.parent, "init", "-q", "--bare", str(remote))
    memory.set_remote(root, str(remote))
    memory.write_note(root, "knowledge/a.md", "one", "Anna")
    memory.write_note(root, "knowledge/b.md", "two", "Bo")
    for thread in threading.enumerate():
        if thread.name == "lorekeeper-push":
            thread.join()
    assert memory.git(remote, "rev-parse", "main") == memory.git(root, "rev-parse", "HEAD")


def test_no_remote_no_push(root):
    memory.write_note(root, "knowledge/a.md", "one", "Anna")  # does not fail without origin
    assert memory.git(root, "remote") == ""
