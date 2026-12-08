"""Run allowlisted, read-only shell commands inside the memory folder.

There is no shell: the command line is split into words, every word is
checked, and each stage of a `|` pipeline runs as its own process.
On Linux, when bubblewrap is installed, each process also runs in a jail
that sees only the memory folder, read-only, with no network.
"""

import glob
import shlex
import shutil
import subprocess
from pathlib import Path

TIMEOUT = 15  # seconds per stage
MAX_OUTPUT = 60_000  # characters returned to Claude

# Allowed commands, each with the flags it may not use
# (they would run other programs, write files or follow output forever).
ALLOWED = {
    "ls": set(),
    "cat": set(),
    "head": set(),
    "tail": {"-f", "-F", "--follow"},
    "wc": set(),
    "grep": set(),
    "rg": {"--pre", "--pre-glob", "-z", "--search-zip"},
    "find": {"-exec", "-execdir", "-ok", "-okdir", "-delete",
             "-fprint", "-fprint0", "-fprintf", "-fls"},
    "tree": {"-o"},
    "sort": {"-o", "--output", "--compress-program"},
    "jq": set(),
    "git": {"-c", "-C", "--git-dir", "--work-tree", "--exec-path",
            "--output", "-o", "--ext-diff", "--textconv", "--no-index"},
}
GIT_SUBCOMMANDS = {"log", "show", "diff", "grep", "blame", "ls-files"}

CLEAN_ENV = {
    "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin",
    "LC_ALL": "C.UTF-8",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


class Refused(Exception):
    """The command is not allowed."""


def run(command: str, root: Path) -> str:
    """Run a command line in `root` and return its output as text."""
    stages = parse(command)
    data = b""
    for i, argv in enumerate(stages):
        argv = expand_globs(argv, root)
        try:
            done = subprocess.run(
                jail(root) + argv,
                cwd=root,
                input=data if i else None,
                stdin=None if i else subprocess.DEVNULL,
                capture_output=True,
                env=CLEAN_ENV,
                timeout=TIMEOUT,
            )
        except FileNotFoundError:
            return f"{argv[0]}: not installed on the server"
        except subprocess.TimeoutExpired:
            return f"timed out after {TIMEOUT}s"
        data = done.stdout

    out = data.decode(errors="replace")
    err = done.stderr.decode(errors="replace").strip()
    if err:
        out += f"\n[stderr] {err}"
    if done.returncode not in (0, 1):  # 1 = "no match" for grep and rg
        out += f"\n[exit code {done.returncode}]"
    if len(out) > MAX_OUTPUT:
        out = out[:MAX_OUTPUT] + f"\n[output cut at {MAX_OUTPUT} characters; narrow the command]"
    return out or "(no output)"


def parse(command: str) -> list[list[str]]:
    """Split a command line into checked pipeline stages."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError as e:
        raise Refused(f"cannot parse command: {e}")

    stages, current = [], []
    for word in words:
        if word == "|":
            stages.append(current)
            current = []
        elif word and set(word) <= set("();<>|&"):
            raise Refused(f"'{word}' is not allowed; only '|' pipes are supported")
        else:
            current.append(word)
    stages.append(current)

    for argv in stages:
        check(argv)
    return stages


def check(argv: list[str]) -> None:
    """Raise Refused unless argv is an allowed, read-only command."""
    if not argv:
        raise Refused("empty command")
    name, args = argv[0], argv[1:]
    if name not in ALLOWED:
        raise Refused(f"'{name}' is not allowed. Allowed: {', '.join(sorted(ALLOWED))}")
    if name == "git" and (not args or args[0] not in GIT_SUBCOMMANDS):
        raise Refused(f"git subcommand must be one of: {', '.join(sorted(GIT_SUBCOMMANDS))}")

    for arg in args:
        for flag in ALLOWED[name]:
            if _uses_flag(arg, flag):
                raise Refused(f"'{flag}' is not allowed with {name}")
        if _leaves_folder(arg):
            raise Refused(f"'{arg}': paths must stay inside the memory folder")


def _uses_flag(arg: str, flag: str) -> bool:
    if arg == flag or arg.startswith(flag + "="):
        return True
    # short flags can be bundled or glued to a value: -uo, -ofile
    short = len(flag) == 2 and arg.startswith("-") and not arg.startswith("--")
    return short and flag[1] in arg[1:]


def _leaves_folder(arg: str) -> bool:
    candidates = [arg]
    if arg.startswith("-"):
        candidates += [arg.split("=", 1)[-1], arg[2:]]  # --file=x, -fx
    for value in candidates:
        if value.startswith(("/", "~")) or ".." in Path(value).parts or ".git" in Path(value).parts:
            return True
    return False


def expand_globs(argv: list[str], root: Path) -> list[str]:
    """Expand *, ? and [ ] in arguments, like a shell would, inside root."""
    out = argv[:1]
    for arg in argv[1:]:
        matches = []
        if not arg.startswith("-") and any(c in arg for c in "*?["):
            matches = sorted(glob.glob(arg, root_dir=root))
        out += matches or [arg]
    return out


def jail(root: Path) -> list[str]:
    """Prefix that runs a command in a bubblewrap jail, when available."""
    if not shutil.which("bwrap"):
        return []
    return [
        "bwrap",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--ro-bind", str(root), str(root),
        "--proc", "/proc",
        "--dev", "/dev",
        "--unshare-all",
        "--die-with-parent",
        "--chdir", str(root),
    ]


def describe() -> str:
    return (
        "Allowed commands: " + ", ".join(sorted(ALLOWED))
        + f" (git: {', '.join(sorted(GIT_SUBCOMMANDS))}). "
        "Pipes with '|' work; redirects, ';' and '&&' do not. Globs are expanded. "
        "Paths are relative to the memory folder."
    )
