"""The memory folder: layout, safe paths, frontmatter, seq numbers and git."""

import base64
import fcntl
import logging
import os
import re
import shutil
import subprocess
import threading
import unicodedata
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import yaml

FOLDERS = ["knowledge", "raw", "pages", "archive", "inbox"]
TOP_FILES = ["INSTRUCTIONS.md", "CURRENT_STATE.md", "TIMELINE.md"]
TEMPLATES = Path(__file__).parent / "templates"


# --- layout -----------------------------------------------------------------

def init(root: Path) -> None:
    """Create the folder layout and starter files, and commit them."""
    root.mkdir(parents=True, exist_ok=True)
    if not (root / ".git").exists():
        git(root, "init", "-q", "-b", "main")
    for name in FOLDERS:
        (root / name).mkdir(exist_ok=True)
        (root / name / ".gitkeep").touch()
    for name in TOP_FILES:
        if not (root / name).exists():
            shutil.copy(TEMPLATES / name, root / name)
    gitignore = root / ".gitignore"
    if not gitignore.exists():  # files waiting in inbox/ are not part of the memory
        gitignore.write_text("inbox/*\n!inbox/.gitkeep\n.DS_Store\n")
    # only the layout: anything else (say, a half-done ingest) is not committed here
    git(root, "add", "--", ".gitignore", *TOP_FILES, *(f"{n}/.gitkeep" for n in FOLDERS))
    if git(root, "diff", "--cached", "--name-only"):
        git(root, "commit", "-q", "-m", "Set up company memory")


def resolve(root: Path, rel: str) -> Path:
    """Turn a path from Claude into an absolute path inside root, or refuse."""
    root = root.resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or ".git" in path.relative_to(root).parts:
        raise ValueError(f"'{rel}' is outside the memory folder")
    return path


# --- frontmatter --------------------------------------------------------------

def split_frontmatter(text: str) -> tuple[dict, str]:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return yaml.safe_load(text[4:end]) or {}, text[end + 5:]
    return {}, text


def join_frontmatter(meta: dict, body: str) -> str:
    head = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
    return f"---\n{head}---\n\n{body.lstrip()}"


def title_from(path: Path) -> str:
    """'003_pricing-sheet-2024.md' -> 'Pricing sheet 2024'."""
    name = re.sub(r"^\d+_", "", path.stem).replace("-", " ").replace("_", " ").strip()
    return name[:1].upper() + name[1:]


def slug_from(path: Path) -> str:
    """'003_Listino Prezzi Società.pdf' -> 'listino-prezzi-societa'.

    The slug names a document across versions: the same slug means the same document.
    """
    name = re.sub(r"^\d+_", "", path.stem)
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "file"


def next_seq(root: Path) -> int:
    """One more than the highest seq in knowledge/ and archive/knowledge/."""
    highest = 0
    for folder in ("knowledge", "archive/knowledge"):
        for md in (root / folder).rglob("*.md"):
            meta, _ = split_frontmatter(md.read_text(errors="replace"))
            if isinstance(meta.get("seq"), int):
                highest = max(highest, meta["seq"])
    return highest + 1


# --- writing ------------------------------------------------------------------

@contextmanager
def write_lock(root: Path):
    """One write at a time, so seq numbers stay unique and in order."""
    with open(root / ".git" / "lorekeeper.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write_note(root: Path, rel: str, content: str, user: str, summary: str = "") -> dict:
    """Write a markdown file under knowledge/ with server-set frontmatter, then commit.

    Any frontmatter inside `content` is dropped: seq, dates and authorship
    are set here. Fields the file already had (original, supersedes, ...) are kept.
    """
    root = root.resolve()
    path = resolve(root, rel)
    if not path.is_relative_to(root / "knowledge") or path.suffix != ".md":
        raise ValueError("write_file only writes .md files under knowledge/")

    with write_lock(root):
        old = split_frontmatter(path.read_text())[0] if path.exists() else {}
        _, body = split_frontmatter(content)
        meta = old | {
            "title": old.get("title") or title_from(path),
            "summary": summary or old.get("summary", ""),
            "seq": next_seq(root),
            "uploaded": date.today().isoformat(),
            "uploaded_by": user,
            "status": "current",
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(join_frontmatter(meta, body))

        rel_path = path.relative_to(root).as_posix()
        verb = "Update" if old else "Add"
        commit(root, [rel_path], f"seq {meta['seq']}: {verb} {rel_path}", user)
    return meta


TEXT_TYPES = (".md", ".txt", ".csv", ".json")


def editable(root: Path, rel: str) -> bool:
    """Text files people may correct by hand: not originals, page images or the inbox."""
    path = resolve(root, rel)
    parts = path.relative_to(root.resolve()).parts
    return (path.is_file() and path.suffix in TEXT_TYPES
            and parts[0] != "inbox" and "raw" not in parts and "pages" not in parts)


def save_edit(root: Path, rel: str, text: str, user: str) -> bool:
    """Save a person's correction to a text file and commit it under their name.

    The text is kept exactly as written, frontmatter included: a correction is
    not a newer document, so it gets no new seq. Returns False if nothing changed.
    """
    root = root.resolve()
    if not editable(root, rel):
        raise ValueError(f"{rel} cannot be edited: originals, page images and the inbox are never changed")
    path = resolve(root, rel)
    text = text.replace("\r\n", "\n")
    if path.suffix == ".md":
        try:
            split_frontmatter(text)
        except yaml.YAMLError as e:
            raise ValueError(f"the frontmatter between the --- lines is not valid YAML: {e}")

    with write_lock(root):
        if path.read_text() == text:
            return False
        path.write_text(text)
        rel_path = path.relative_to(root).as_posix()
        commit(root, [rel_path], f"Edit {rel_path}", user)
    return True


def supersede(root: Path, slug: str, replaced_by: str) -> str:
    """Move a current document (markdown, original, pages) to archive/.

    Returns the archived markdown path. Call inside write_lock.
    """
    md = root / "knowledge" / f"{slug}.md"
    meta, body = split_frontmatter(md.read_text())
    tag = f"{slug}.seq{meta.get('seq', 0)}"

    def move(rel: str | None, new_rel: str) -> str | None:
        if rel and (root / rel).exists():
            (root / new_rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(root / rel, root / new_rel)
            return new_rel
        return rel

    if meta.get("original"):
        meta["original"] = move(meta["original"], f"archive/raw/{tag}{Path(meta['original']).suffix}")
    if meta.get("pages"):
        meta["pages"] = move(meta["pages"], f"archive/pages/{tag}")
    meta["status"] = "superseded"
    meta["superseded_by"] = replaced_by

    archived = f"archive/knowledge/{tag}.md"
    (root / archived).parent.mkdir(parents=True, exist_ok=True)
    (root / archived).write_text(join_frontmatter(meta, body))
    md.unlink()
    return archived


# --- git ----------------------------------------------------------------------

def git(root: Path, *args: str, author: str = "") -> str:
    env = os.environ | ({"GIT_AUTHOR_NAME": author} if author else {})
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, env=env)
    if done.returncode:
        raise RuntimeError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout


def commit(root: Path, paths: list[str], message: str, user: str) -> None:
    """Commit the given paths, or every change when paths is empty, then push."""
    git(root, "add", "-A", "--", *(paths or ["."]))
    git(root, "commit", "-q", "-m", message, author=user)
    push_soon(root)


# --- mirror to GitHub ---------------------------------------------------------
#
# With LOREKEEPER_REMOTE (an https URL) and LOREKEEPER_GITHUB_TOKEN set, every
# commit is pushed there in the background: a failed push (GitHub down, no
# network) never fails an upload, and the next commit or restart pushes it all.

REMOTE = os.environ.get("LOREKEEPER_REMOTE", "")
TOKEN_VAR = "LOREKEEPER_GITHUB_TOKEN"
log = logging.getLogger("lorekeeper.push")
_push_lock = threading.Lock()
_pushing: set[Path] = set()  # roots with a push running
_again: set[Path] = set()    # roots committed to while their push ran


def set_remote(root: Path, url: str = "") -> None:
    """Point `origin` at `url` (default LOREKEEPER_REMOTE); no URL, no mirror."""
    url = url or REMOTE
    if not url:
        return
    if "origin" in git(root, "remote").split():
        git(root, "remote", "set-url", "origin", url)
    else:
        git(root, "remote", "add", "origin", url)


def push(root: Path) -> None:
    """Push the current branch to origin. The token goes in through the
    environment, so it is never written to .git/config or shown in `ps`."""
    env = os.environ.copy()
    token = env.pop(TOKEN_VAR, "")
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}
    env |= {"GIT_TERMINAL_PROMPT": "0"}
    done = subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=root,
                          capture_output=True, text=True, env=env, timeout=300)
    if done.returncode:
        raise RuntimeError(done.stderr.strip() or "git push failed")


def push_soon(root: Path) -> None:
    """Push in the background if origin is set. Commits made during a push are
    sent by one more push right after it, never by pushes running side by side."""
    root = root.resolve()
    if "origin" not in git(root, "remote").split():
        return
    with _push_lock:
        if root in _pushing:
            _again.add(root)
            return
        _pushing.add(root)
    threading.Thread(target=_push_loop, args=(root,), name="lorekeeper-push").start()


def _push_loop(root: Path) -> None:
    while True:
        try:
            push(root)
        except Exception as error:
            log.warning("push to GitHub failed, will retry on the next commit: %s", error)
        with _push_lock:
            if root not in _again:
                _pushing.discard(root)
                return
            _again.discard(root)


def history(root: Path, path: str = "", rev: str = "", limit: int = 20) -> str:
    """Git log (of everything or one file), or a file as it was at `rev`."""
    root = root.resolve()
    rel = resolve(root, path).relative_to(root).as_posix() if path else ""
    if rev:
        if not rel:
            raise ValueError("give a path to see a file at a revision")
        if rev.startswith("-") or not re.fullmatch(r"[\w./~^@{}-]+", rev):
            raise ValueError(f"'{rev}' is not a valid revision")
        return git(root, "show", f"{rev}:{rel}")
    args = ["log", f"-n{limit}", "--date=short", "--format=%h  %ad  %an  %s"]
    if rel:
        args += ["--follow", "--", rel]
    return git(root, *args) or "(no history)"


def default_user(root: Path) -> str:
    try:
        return git(root, "config", "user.name").strip() or "unknown"
    except RuntimeError:
        return "unknown"
