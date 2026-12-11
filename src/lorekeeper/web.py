"""The web portal and the HTTP MCP endpoint, served by one app.

/login, /signup, /logout   accounts (the first account is the owner; others need an invite)
/upload                    drag-and-drop upload; files are ingested one at a time
/files                     browse the memory, pages and history; the owner can correct text files
/account                   personal MCP token, Claude login for summaries
/admin                     invites, people and token revocation (owner only)
/mcp                       the MCP server; needs a personal token, sent as
                           "Authorization: Bearer <token>" or as ?token=<token>
"""

import hashlib
import html
import json
import queue
import re
import shutil
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs, quote

from markdown_it import MarkdownIt
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

from . import ingest, media, memory, server
from .accounts import SESSION_DAYS, Accounts

COOKIE = "lorekeeper_session"
MAX_UPLOAD_MB = 200
e = html.escape


def create_app(root: Path, data_dir: Path, host: str = "127.0.0.1", allowed_hosts: str = ""):
    """`allowed_hosts`: comma-separated public hostnames, checked against the Host
    header of /mcp requests when the server runs behind a proxy."""
    root = root.resolve()
    accounts = Accounts(data_dir)
    security = None
    if allowed_hosts:
        hosts = [h.strip() for h in allowed_hosts.split(",") if h.strip()]
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=hosts,
            allowed_origins=[f"https://{h}" for h in hosts])
    app = server.build(root).streamable_http_app(host=host, transport_security=security)
    app.router.routes.extend(Portal(root, accounts, Jobs(root, accounts)).routes())
    return TokenAuth(app, accounts)


class TokenAuth:
    """Lets a request reach /mcp only with a valid personal token, and tells
    the MCP tools who is calling."""

    def __init__(self, app, accounts: Accounts):
        self.app, self.accounts = app, accounts

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/mcp"):
            token = self.token(scope)
            user = self.accounts.user_for_mcp_token(token) if token else None
            if user is None:
                response = JSONResponse({"error": "a valid personal token is required"}, 401)
                return await response(scope, receive, send)
            scope["lorekeeper.user"] = {"id": user["id"], "name": user["name"], "role": user["role"]}
        await self.app(scope, receive, send)

    @staticmethod
    def token(scope) -> str:
        auth = dict(scope["headers"]).get(b"authorization", b"").decode()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return parse_qs(scope.get("query_string", b"").decode()).get("token", [""])[0]


class Jobs:
    """Uploads wait in inbox/ and are ingested one at a time, in upload order.

    Each upload has its own folder with a .job.json beside the file, so uploads still
    waiting when the server restarts are picked up again. A file that was being
    ingested when the server stopped twice is given up on, so it cannot stop it again.
    """

    def __init__(self, root: Path, accounts: Accounts):
        self.root, self.accounts = root, accounts
        self.recent = deque(maxlen=100)  # newest first, shown on the upload page
        self._queue = queue.Queue()
        self._resume()
        threading.Thread(target=self._work, daemon=True).start()

    def add(self, path: Path, user: dict, note: str, batch: str) -> None:
        (path.parent / ".job.json").write_text(json.dumps(
            {"user_id": user["id"], "note": note, "batch": batch, "tries": 0}))
        self._put(path, user["name"])

    def _put(self, path: Path, by: str = "") -> None:
        job = {"file": path.name, "by": by, "status": "waiting"}
        self.recent.appendleft(job)
        self._queue.put((job, path))

    def _resume(self) -> None:
        inbox = self.root / "inbox"
        folders = sorted((d for d in inbox.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime) \
            if inbox.exists() else []
        for folder in folders:
            files = [f for f in folder.iterdir() if f.name != ".job.json"]
            if files:
                self._put(files[0])

    def _work(self) -> None:
        while True:
            job, path = self._queue.get()
            try:
                info, user = self._details(path)
                job["by"] = user["name"]
                if info["tries"] >= 2:
                    raise RuntimeError("the server stopped twice while ingesting it; "
                                       "upload it again, or split it")
                info["tries"] += 1
                (path.parent / ".job.json").write_text(json.dumps(info))
                job["status"] = "processing"
                meta = ingest.ingest(self.root, path, user["name"], note=info["note"],
                                     batch=info["batch"],
                                     token=self.accounts.claude_token(user["id"]))
                job["status"] = f"done · seq {meta['seq']}"
                if meta["needs_review"]:
                    job["status"] += " · needs review: " + "; ".join(meta["review_notes"])
            except Exception as error:
                job["status"] = f"failed: {error}"
            finally:
                shutil.rmtree(path.parent, ignore_errors=True)

    def _details(self, path: Path) -> tuple[dict, dict]:
        """The job's settings and its uploader. Uploads from before .job.json existed
        are counted as the owner's."""
        file = path.parent / ".job.json"
        info = json.loads(file.read_text()) if file.exists() else \
            {"user_id": None, "note": "", "batch": "", "tries": 0}
        users = self.accounts.users()
        user = next((u for u in users if u["id"] == info["user_id"]), None) or \
            next(u for u in users if u["role"] == "owner")
        return info, user


class Portal:
    def __init__(self, root: Path, accounts: Accounts, jobs: Jobs):
        self.root, self.accounts, self.jobs = root, accounts, jobs

    def routes(self) -> list[Route]:
        both = ["GET", "POST"]
        return [
            Route("/", self.home),
            Route("/login", self.login, methods=both),
            Route("/signup", self.signup, methods=both),
            Route("/logout", self.logout, methods=["POST"]),
            Route("/upload", self.upload, methods=both),
            Route("/jobs", self.job_list),
            Route("/files", self.files, methods=both),
            Route("/files/raw", self.raw_file),
            Route("/account", self.account, methods=both),
            Route("/admin", self.admin, methods=both),
        ]

    def user(self, request: Request) -> dict | None:
        token = request.cookies.get(COOKIE)
        return self.accounts.user_for_session(token) if token else None

    def signed_in(self, request: Request, token: str) -> RedirectResponse:
        response = RedirectResponse("/upload", 303)
        response.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True,
                            samesite="lax", secure=request.url.scheme == "https")
        return response

    # --- accounts -----------------------------------------------------------------

    async def home(self, request: Request):
        if not self.accounts.has_users():
            return RedirectResponse("/signup", 303)
        return RedirectResponse("/upload" if self.user(request) else "/login", 303)

    async def login(self, request: Request):
        error = ""
        if request.method == "POST":
            form = await request.form()
            token = self.accounts.login(form.get("email", ""), form.get("password", ""))
            if token:
                return self.signed_in(request, token)
            error = "Wrong email or password."
        return page("Log in", f"""
            {alert(error)}
            <form method=post>
              <label>Email <input name=email type=email required autofocus></label>
              <label>Password <input name=password type=password required></label>
              <button>Log in</button>
            </form>""")

    async def signup(self, request: Request):
        first = not self.accounts.has_users()
        invite = request.query_params.get("invite", "")
        if not first and not invite:
            return page("Sign up", "<p>Ask the owner for an invite link to create an account.</p>")

        error = ""
        if request.method == "POST":
            form = await request.form()
            try:
                self.accounts.create_user(form.get("name", ""), form.get("email", ""),
                                          form.get("password", ""), invite)
                token = self.accounts.login(form.get("email", ""), form.get("password", ""))
                return self.signed_in(request, token)
            except ValueError as problem:
                error = str(problem)
        intro = ("<p>This is the first account: it will be the owner.</p>" if first
                 else "<p>You were invited to the company memory.</p>")
        return page("Create your account", f"""
            {intro}{alert(error)}
            <form method=post>
              <label>Name <input name=name required autofocus></label>
              <label>Email <input name=email type=email required></label>
              <label>Password (at least 8 characters) <input name=password type=password required minlength=8></label>
              <button>Create account</button>
            </form>""")

    async def logout(self, request: Request):
        self.accounts.logout(request.cookies.get(COOKIE, ""))
        response = RedirectResponse("/login", 303)
        response.delete_cookie(COOKIE)
        return response

    # --- upload -------------------------------------------------------------------

    async def upload(self, request: Request):
        user = self.user(request)
        if not user:
            return RedirectResponse("/login", 303)

        if not user["claude_token"]:
            return page("Upload", """
                <p class=error>Link your Claude login before uploading: the summary of each
                file you upload is written with your own Claude plan.</p>
                <p><a href="/account">Go to Account → Your Claude login</a></p>""", user)

        error, sent = "", 0
        if request.method == "POST":
            form = await request.form()
            files = sorted((f for f in form.getlist("files") if getattr(f, "filename", "")),
                           key=lambda f: f.filename)
            for upload in files:
                name = Path(upload.filename).name
                if name.startswith("."):
                    continue
                folder = self.root / "inbox" / uuid.uuid4().hex
                folder.mkdir(parents=True)
                if not await save(upload, folder / name):
                    shutil.rmtree(folder)
                    error += f"{name} is larger than {MAX_UPLOAD_MB} MB. "
                    continue
                self.jobs.add(folder / name, user, form.get("note", ""), "")
                sent += 1
            if not error:
                return RedirectResponse(f"/upload?sent={sent}", 303)

        sent = sent or int(request.query_params.get("sent", "0") or 0)
        notice = alert(error)
        if sent:
            notice += (f"<p class=ok>{sent} file{'s' if sent != 1 else ''} uploaded. Each one is "
                       "read and summarised in turn, then appears in Files.</p>")
        return page("Upload", f"""
            {notice}
            <form method=post enctype=multipart/form-data class=upload>
              <label id=zone class=zone>
                <input id=files name=files type=file multiple hidden>
                <b>Drop files here</b>
                <span>or click to choose them</span>
                <span class=hint>Any document, spreadsheet, slide deck, image or text file,
                  up to {MAX_UPLOAD_MB} MB each.</span>
                <ul id=chosen></ul>
              </label>
              <label>Note for Claude (optional)
                <span class=hint>Anything that helps place these files, applied to all of them.</span>
                <input name=note placeholder="e.g. this replaces the old price list; older than the 2024 contract">
              </label>
              <div class=row>
                <button id=send disabled>Upload</button>
                <a class="button secondary" href="/files">Go to files</a>
              </div>
            </form>
            <div id=status></div>
            <script>{UPLOAD_JS}</script>""", user)

    async def job_list(self, request: Request):
        if not self.user(request):
            return JSONResponse([], 401)
        return JSONResponse(list(self.jobs.recent))

    # --- account ------------------------------------------------------------------

    async def account(self, request: Request):
        user = self.user(request)
        if not user:
            return RedirectResponse("/login", 303)

        new_token, notice = "", ""
        if request.method == "POST":
            form = await request.form()
            action = form.get("action")
            if action == "token":
                new_token = self.accounts.new_mcp_token(user["id"])
            elif action == "claude":
                if form.get("claude_token", "").strip():
                    self.accounts.set_claude_token(user["id"], form.get("claude_token", ""))
                    notice = "<p class=ok>Your Claude account is linked. You can upload now.</p>"
                else:
                    notice = alert("Paste your Claude token in the box first.")
            elif action == "claude_remove":
                self.accounts.set_claude_token(user["id"], "")
                notice = "<p class=ok>Your Claude token was removed.</p>"
            user = self.user(request)

        # Step 1: the Claude token that pays for upload summaries
        if user["claude_token"]:
            claude_box = f"""
              <p class=ok>✓ Linked. You can upload files.</p>
              <form method=post class=row
                    onsubmit="return confirm('Remove your Claude token? You will not be able to upload until you link it again.')">
                <input type=hidden name=action value=claude_remove>
                <span>Your token: <code>{e(mask(self.accounts.claude_token(user['id'])))}</code></span>
                <button class=small>Remove</button>
              </form>"""
        else:
            claude_box = """
              <p class=error>Not linked yet: you cannot upload until you do this.</p>
              <ol>
                <li>On your computer, open the <b>Terminal</b> app.</li>
                <li>Type <code>claude setup-token</code> and press Enter.</li>
                <li>A browser page opens: log in to Claude and approve.</li>
                <li>Back in the Terminal, copy the long code that starts with <code>sk-ant-</code>
                    and paste it below.</li>
              </ol>
              <p class=hint>If the Terminal answers "command not found", Claude Code is not
                 installed on this computer: ask whoever set up Lorekeeper to help.</p>
              <form method=post><input type=hidden name=action value=claude>
                <label>Your Claude token
                  <input name=claude_token type=password autocomplete=off required
                         placeholder="sk-ant-..."></label>
                <button>Link my Claude account</button></form>"""

        # Step 2: the personal key that lets Claude read the memory
        mcp_url = f"{request.base_url}mcp"
        if new_token:
            key_box = f"""
              <p class=ok>Here is your new access key. Copy what you need now: for your
                 safety it is shown only this once.</p>
              <h3>In the Claude app (web, desktop or phone)</h3>
              <ol>
                <li>Open <b>Settings → Connectors</b> and choose <b>Add custom connector</b>.</li>
                <li>Name it <b>Lorekeeper</b>, paste this address as the URL, and save.</li>
              </ol>
              <div class=copy><pre>{e(mcp_url)}?token={e(new_token)}</pre>
                <button type=button class=small data-copy>Copy</button></div>
              <h3>In Claude Code (for developers)</h3>
              <p>Run this in a terminal:</p>
              <div class=copy><pre>claude mcp add --transport http lorekeeper {e(mcp_url)} --header "Authorization: Bearer {e(new_token)}"</pre>
                <button type=button class=small data-copy>Copy</button></div>
              <p class=hint>Any key you made before no longer works.</p>"""
        elif user["mcp_token"]:
            key_box = """
              <p class=ok>✓ You have an access key.</p>
              <p>It was shown only once, when you made it. If you lost it, or want to connect
                 Claude again, make a new one: the old one stops working.</p>
              <form method=post onsubmit="return confirm('Make a new access key? The old one stops working, so Claude will lose access until you add the new one.')">
                <input type=hidden name=action value=token>
                <button>Make a new access key</button></form>"""
        else:
            key_box = """
              <p>You have no access key yet.</p>
              <form method=post><input type=hidden name=action value=token>
                <button>Make my access key</button></form>"""

        return page("Account", f"""
            {notice}
            <p>Signed in as <b>{e(user['name'])}</b> · {e(user['email'])} ·
               {"Owner" if user['role'] == "owner" else "Member"}</p>
            <section class=card>
              <h2>1. Link your Claude account</h2>
              <p>Every file you upload is read and summarised by Claude, using your own Claude
                 plan. This is why your Claude account must be linked before you upload.</p>
              {claude_box}
            </section>
            <section class=card>
              <h2>2. Let Claude use the company memory</h2>
              <p>This lets Claude search and read the company's documents when you ask it
                 something. It needs a personal access key. Keep the key private: anyone who
                 has it can read the company memory.</p>
              {key_box}
            </section>
            <script>{COPY_JS}</script>""", user)

    # --- files --------------------------------------------------------------------

    async def files(self, request: Request):
        """Browse the memory like Finder's column view: one column per folder on the
        path, and a preview of the selected file. The owner can also correct text
        files; each save is a commit under their name, so it shows in the history
        and can be undone."""
        user = self.user(request)
        if not user:
            return RedirectResponse("/login", 303)
        rel = request.query_params.get("path", "").strip("/")
        try:
            path = memory.resolve(self.root, rel)
        except ValueError:
            path = None
        if path is None or not path.exists() or (rel.split("/")[0] == "inbox"):
            return page("Files", alert("Not found.") + self.browser("", self.root, ""), user, wide=True)
        if path.is_dir():
            return page("Files", self.browser(rel, path, ""), user, wide=True)

        notice, draft = "", None
        can_edit = user["role"] == "owner" and memory.editable(self.root, rel)
        if request.method == "POST" and can_edit:
            form = await request.form()
            draft = form.get("text", "")
            if form.get("seen") != digest(path):
                notice = alert("This file changed since you opened it (an upload or another edit). "
                               "Copy your text, reload, and edit again.")
            else:
                try:
                    changed = memory.save_edit(self.root, rel, draft, user["name"])
                    notice = "<p class=ok>Saved and committed.</p>" if changed else "<p>No changes.</p>"
                    draft = None
                except ValueError as problem:
                    notice = alert(str(problem))

        editing = can_edit and (draft is not None or request.query_params.get("edit"))
        source = request.query_params.get("view") == "text"
        pane = notice + self.file_view(path, rel, can_edit, editing, draft, source)
        return page("Files", self.browser(rel, path, pane), user, wide=True)

    def browser(self, rel: str, path: Path, pane: str) -> str:
        """The columns of every folder from the root down to `path`, then `pane`."""
        parts = [p for p in rel.split("/") if p]
        depth = len(parts) + (1 if path.is_dir() else 0)
        columns = "".join(
            self.column("/".join(parts[:i]), parts[i] if i < len(parts) else "")
            for i in range(depth))
        pane = f"<div class=pane>{pane}</div>" if pane else ""
        return (crumbs(rel) + f"<div class=browser>{columns}{pane}</div>"
                + f"<script>{FILES_JS}</script>")

    def column(self, rel: str, selected: str) -> str:
        folder = self.root / rel
        rows = []
        entries = sorted(folder.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        for entry in entries:
            if entry.name.startswith(".") or (not rel and entry.name == "inbox"):
                continue
            target = f"{rel}/{entry.name}".strip("/")
            classes = ["sel" if entry.name == selected else "", "dir" if entry.is_dir() else ""]
            details, warn = describe(entry)
            if warn:
                classes.append("warn")
            rows.append(f'<a class="{" ".join(c for c in classes if c)}" '
                        f'href="/files?path={quote(target)}" title="{details}">'
                        f'<span>{e(entry.name)}</span>{"<i>›</i>" if entry.is_dir() else ""}</a>')
        return f'<div class=col>{"".join(rows) or "<p class=hint>Empty</p>"}</div>'

    def file_view(self, path: Path, rel: str, can_edit: bool, editing: bool, draft,
                  source: bool = False) -> str:
        here = f"/files?path={quote(rel)}"
        raw = f"/files/raw?path={quote(rel)}"
        kind = path.suffix.lower()
        inline = kind in media.IMAGE_TYPES or kind == ".pdf"
        text = path.read_text(errors="replace") if kind in memory.TEXT_TYPES else None
        try:
            meta, body = memory.split_frontmatter(text) if kind == ".md" else ({}, text)
        except Exception:
            meta, body = {}, text

        actions = [] if editing else \
            [f'<a class="button secondary" href="{raw}" target=_blank>Open in new tab</a>'
             if inline else f'<a class="button secondary" href="{raw}">Download</a>']
        if can_edit and not editing:
            actions.insert(0, f'<a class=button href="{here}&edit=1">Edit</a>')
        if kind == ".md" and not editing:
            actions.append(f'<a href="{here}">Formatted</a>' if source
                           else f'<a href="{here}&view=text">Show plain text</a>')
        modified = time.strftime("%d %b %Y %H:%M", time.localtime(path.stat().st_mtime))
        parts = [f"""<div class=pane-head><h2>{e(path.name)}</h2>
                       <p class=hint>{size(path.stat().st_size)} · changed {modified}</p>
                       {f"<div class=row>{''.join(actions)}</div>" if actions else ""}</div>"""]

        info = []
        for key in ("title", "summary", "status", "seq", "date"):
            if meta.get(key) not in (None, ""):
                info.append(f"<tr><th>{key.capitalize()}</th><td>{e(str(meta[key]))}</td></tr>")
        if meta.get("needs_review"):
            notes = "; ".join(str(n) for n in meta.get("review_notes") or [])
            info.append(f"<tr><th>Needs review</th><td class=error>{e(notes or 'yes')}</td></tr>")
        if meta.get("original"):
            info.append(f'<tr><th>Original</th><td><a href="/files?path={quote(meta["original"])}">'
                        f'{e(meta["original"])}</a></td></tr>')
        if info and not editing:
            parts.append(f"<table class=meta>{''.join(info)}</table>")

        if editing:
            parts.append(f"""
              <form method=post>
                <input type=hidden name=seen value={digest(path)}>
                <div class=row><button>Save</button><a href="{here}">Cancel</a></div>
                <p class=hint>Saving commits the file under your name; it keeps its seq,
                   because a correction is not a newer document.</p>
                <textarea name=text rows=30 spellcheck=false>{e(draft if draft is not None else text)}</textarea>
              </form>""")
        elif kind in media.IMAGE_TYPES:
            parts.append(f'<img src="{raw}" class=preview alt="">')
        elif kind == ".pdf":
            parts.append(f'<iframe src="{raw}" class=pdf title="{e(path.name)}"></iframe>')
        elif kind == ".md" and not source:
            parts.append(f"<div class=md>{render_markdown(body)}</div>")
        elif text is not None:
            parts.append(f"<pre class=file>{e(text)}</pre>")
        else:
            parts.append("<p class=hint>No preview for this kind of file.</p>")

        if meta.get("pages") and not editing:
            pages = sorted((self.root / meta["pages"]).glob("page-*.png"))
            thumbs = "".join(
                f'<a href="/files?path={quote(meta["pages"] + "/" + p.name)}">'
                f'<img src="/files/raw?path={quote(meta["pages"] + "/" + p.name)}" '
                f'loading=lazy alt="{e(p.name)}"></a>' for p in pages)
            parts.append(f"<h3>Pages</h3><div class=thumbs>{thumbs}</div>")

        if not editing:
            log = memory.history(self.root, rel, limit=20)
            parts.append(f"<details><summary>History</summary><pre>{e(log)}</pre></details>")
        return "".join(parts)

    async def raw_file(self, request: Request):
        """A file as stored. Images and PDFs open in the browser; anything else
        downloads, and nothing uploaded can run scripts in the portal's origin."""
        if not self.user(request):
            return RedirectResponse("/login", 303)
        rel = request.query_params.get("path", "")
        try:
            path = memory.resolve(self.root, rel)
        except ValueError:
            path = None
        if path is None or not path.is_file() or rel.split("/")[0] == "inbox":
            return HTMLResponse("Not found", 404)
        inline = path.suffix.lower() in media.IMAGE_TYPES | {".pdf"}
        return FileResponse(path, filename=path.name,
                            content_disposition_type="inline" if inline else "attachment",
                            headers={"X-Content-Type-Options": "nosniff",
                                     "Content-Security-Policy": "sandbox" if not inline else
                                     "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"})

    # --- admin --------------------------------------------------------------------

    async def admin(self, request: Request):
        user = self.user(request)
        if not user or user["role"] != "owner":
            return RedirectResponse("/login", 303)

        notice = ""
        if request.method == "POST":
            form = await request.form()
            action, target = form.get("action"), int(form.get("user_id") or 0)
            if action == "invite":
                link = f"{request.base_url}signup?invite={self.accounts.new_invite()}"
                notice = f"<p class=ok>Send this link to one person. It works once.</p><pre>{e(link)}</pre>"
            elif action == "revoke":
                self.accounts.revoke_mcp_token(target)
                notice = "<p class=ok>Token revoked.</p>"
            elif action == "delete":
                self.accounts.delete_user(target)
                notice = "<p class=ok>Account deleted.</p>"

        rows = "".join(f"""
            <tr><td>{e(u['name'])}</td><td>{e(u['email'])}</td><td>{e(u['role'])}</td>
              <td>{"yes" if u['mcp_token'] else "no"}</td>
              <td>{"" if u['role'] == "owner" else button("revoke", u['id'], "Revoke token")
                   + button("delete", u['id'], "Delete")}</td></tr>"""
                       for u in self.accounts.users())
        return page("People", f"""
            {notice}
            <form method=post><input type=hidden name=action value=invite>
              <button>Create an invite link</button></form>
            <table><thead><tr><th>Name</th><th>Email</th><th>Role</th><th>Token</th><th></th></tr></thead>
              <tbody>{rows}</tbody></table>""", user)


async def save(upload, path: Path) -> bool:
    """Write an uploaded file to disk; False if it is over the size limit."""
    size = 0
    with open(path, "wb") as out:
        while chunk := await upload.read(1 << 20):
            size += len(chunk)
            if size > MAX_UPLOAD_MB << 20:
                return False
            out.write(chunk)
    return True


# --- HTML -------------------------------------------------------------------------

def page(title: str, body: str, user: dict | None = None, wide: bool = False) -> HTMLResponse:
    nav = ""
    if user:
        admin = '<a href="/admin">People</a>' if user["role"] == "owner" else ""
        nav = f"""<nav><a href="/upload">Upload</a><a href="/files">Files</a>
                  <a href="/account">Account</a>{admin}
                  <form method=post action=/logout onsubmit="return confirm('Log out of Lorekeeper?')">
                    <button class=link>Log out</button></form></nav>"""
    return HTMLResponse(f"""<!doctype html>
<html><head><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1">
<title>{e(title)} · Lorekeeper</title><style>{CSS}</style></head>
<body><header><b>Lorekeeper</b>{nav}</header>
<main{" class=wide" if wide else ""}><h1>{e(title)}</h1>{body}</main></body></html>""")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def crumbs(rel: str) -> str:
    links, so_far = ['<a href="/files">memory</a>'], ""
    for part in [p for p in rel.split("/") if p]:
        so_far = f"{so_far}/{part}".strip("/")
        links.append(f'<a href="/files?path={quote(so_far)}">{e(part)}</a>')
    return f'<p class=crumbs>{" / ".join(links)}</p>'


def describe(entry: Path) -> tuple[str, bool]:
    """A one-line description of a file or folder for its tooltip, and whether
    it needs review."""
    if entry.is_dir():
        return f"{sum(1 for p in entry.iterdir() if not p.name.startswith('.'))} items", False
    if entry.suffix == ".md":
        try:
            meta, _ = memory.split_frontmatter(entry.read_text(errors="replace"))
        except Exception:
            meta = {}
        bits = [meta.get("title"), meta.get("status"),
                f"seq {meta['seq']}" if "seq" in meta else None,
                "needs review" if meta.get("needs_review") else None]
        return " · ".join(e(str(b)) for b in bits if b) or size(entry.stat().st_size), \
            bool(meta.get("needs_review"))
    return size(entry.stat().st_size), False


def size(bytes_: int) -> str:
    if bytes_ < 1024:
        return f"{bytes_} bytes"
    return f"{bytes_ / 1024:,.0f} KB" if bytes_ < 1 << 20 else f"{bytes_ / (1 << 20):,.1f} MB"


# Raw HTML in documents is shown as text, and pictures are not fetched from elsewhere.
MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"]).disable("image")


def render_markdown(text: str) -> str:
    text = re.sub(r"<!--\s*page\s+(\d+)\s*-->", r"\n\n---\n\n*Page \1*\n\n", text)
    text = re.sub(r"<!--\s*image\s*-->", "*[picture]*", text)
    return MARKDOWN.render(text)


def mask(secret: str) -> str:
    """Enough of a secret to recognise it, not to use it."""
    return f"{secret[:6]}…{secret[-4:]}" if len(secret) > 16 else "••••••"


def alert(message: str) -> str:
    return f"<p class=error>{e(message)}</p>" if message else ""


def button(action: str, user_id: int, label: str) -> str:
    return (f"<form method=post class=inline><input type=hidden name=action value={action}>"
            f"<input type=hidden name=user_id value={user_id}><button class=small>{label}</button></form>")


CSS = """
body { font: 15px/1.5 system-ui, sans-serif; margin: 0; color: #1d1d1f; background: #fafafa; }
header { display: flex; align-items: center; gap: 24px; padding: 12px 24px; background: #fff;
         border-bottom: 1px solid #e5e5e5; }
nav { display: flex; align-items: center; gap: 16px; margin-left: auto; }
nav form { margin: 0; }
a { color: #0b57d0; text-decoration: none; }
main { max-width: 760px; margin: 32px auto; padding: 0 24px; }
h1 { font-size: 24px; } h2 { font-size: 17px; margin-top: 32px; }
form { display: grid; gap: 12px; margin: 12px 0; }
form.inline { display: inline; margin: 0 4px 0 0; }
label { display: grid; gap: 4px; font-weight: 500; }
label.check { display: flex; gap: 8px; font-weight: 400; }
input:not([type=checkbox]) { font: inherit; padding: 8px 10px; border: 1px solid #ccc; border-radius: 6px; }
button { font: inherit; padding: 8px 16px; border: 0; border-radius: 6px; background: #1d1d1f;
         color: #fff; cursor: pointer; justify-self: start; }
button.small { padding: 4px 10px; font-size: 13px; background: #666; }
button.link { background: none; color: #0b57d0; padding: 0; }
.zone { border: 2px dashed #bbb; border-radius: 10px; padding: 32px; text-align: center;
        font-weight: 400; cursor: pointer; background: #fff; }
.zone.over { border-color: #0b57d0; background: #eef4ff; }
pre { background: #f0f0f0; padding: 10px; border-radius: 6px; white-space: pre-wrap; overflow-wrap: anywhere; }
#chosen { background: none; margin: 8px 0 0; text-align: left; }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #e5e5e5; vertical-align: top; }
.error { color: #b3261e; } .ok { color: #146c2e; }
.crumbs { color: #666; } .hint { color: #666; font-size: 13px; margin: 0; }
pre.file { max-height: 70vh; overflow: auto; }
textarea { font: 13px/1.5 ui-monospace, monospace; padding: 10px; border: 1px solid #ccc;
           border-radius: 6px; width: 100%; box-sizing: border-box; }
.row { display: flex; gap: 16px; align-items: center; }
a.button { display: inline-block; padding: 8px 16px; border-radius: 6px; background: #1d1d1f; color: #fff; }
img.page { max-width: 100%; border: 1px solid #e5e5e5; }
.thumbs { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 12px; }
.thumbs img { width: 100%; border: 1px solid #e5e5e5; }
h3 { font-size: 15px; margin: 20px 0 8px; }
a.button.secondary { background: #fff; color: #1d1d1f; border: 1px solid #ccc; padding: 7px 15px; }
button:disabled { background: #bbb; cursor: default; }
.card { background: #fff; border: 1px solid #e5e5e5; border-radius: 10px; padding: 4px 20px 16px; margin: 20px 0; }
.card h2 { margin-top: 16px; }
ol { padding-left: 20px; } li { margin: 4px 0; }
.copy { display: flex; gap: 8px; align-items: flex-start; }
.copy pre { flex: 1; margin: 0; }
form.row { display: flex; }
/* upload */
form.upload { gap: 16px; }
.zone { min-height: 300px; display: flex; flex-direction: column; justify-content: center;
        align-items: center; gap: 6px; font-size: 17px; }
.zone b { font-size: 22px; }
#chosen { list-style: none; padding: 0; margin: 12px 0 0; font-size: 14px; text-align: left;
          max-height: 240px; overflow: auto; width: 100%; max-width: 520px; }
#status p { margin: 6px 0; }
/* files: Finder-like column view */
main.wide { max-width: none; margin: 16px 0; }
main.wide h1 { margin: 0 0 4px; }
.browser { display: flex; height: calc(100vh - 160px); min-height: 400px; overflow-x: auto;
           background: #fff; border: 1px solid #e5e5e5; border-radius: 8px; }
.col { flex: 0 0 240px; overflow-y: auto; border-right: 1px solid #e5e5e5; padding: 4px 0; }
.col a { display: flex; justify-content: space-between; gap: 6px; padding: 3px 12px;
         color: #1d1d1f; font-size: 14px; white-space: nowrap; }
.col a span { overflow: hidden; text-overflow: ellipsis; }
.col a i { font-style: normal; color: #999; }
.col a:hover { background: #f0f0f0; }
.col a.warn span { color: #b3261e; }
.col a.sel, .col a.sel span, .col a.sel i { background: #0b57d0; color: #fff; }
.col .hint { padding: 3px 12px; }
.pane { flex: 1 0 520px; overflow-y: auto; padding: 12px 20px; }
.pane-head h2 { margin: 4px 0 0; overflow-wrap: anywhere; }
.pane-head .hint { margin: 2px 0 10px; }
.pane form { margin: 0; }
table.meta { margin: 12px 0; } table.meta th { width: 110px; color: #666; font-weight: 500; }
img.preview { max-width: 100%; border: 1px solid #e5e5e5; margin-top: 12px; }
iframe.pdf { width: 100%; height: calc(100vh - 330px); min-height: 400px; border: 1px solid #e5e5e5; margin-top: 12px; }
.md { margin-top: 12px; overflow-wrap: anywhere; }
.md pre { overflow-x: auto; } .md hr { border: 0; border-top: 1px solid #e5e5e5; }
details { margin-top: 20px; } summary { cursor: pointer; color: #666; }
"""

UPLOAD_JS = """
const zone = document.getElementById('zone'), input = document.getElementById('files');
zone.ondragover = ev => { ev.preventDefault(); zone.classList.add('over'); };
zone.ondragleave = () => zone.classList.remove('over');
zone.ondrop = ev => { ev.preventDefault(); zone.classList.remove('over');
                      input.files = ev.dataTransfer.files; show(); };
input.onchange = show;
function esc(text) { const d = document.createElement('div'); d.textContent = text; return d.innerHTML; }
function size(bytes) { return bytes < 1 << 20 ? Math.ceil(bytes / 1024) + ' KB'
                                             : (bytes / (1 << 20)).toFixed(1) + ' MB'; }
function show() {
  const files = [...input.files].sort((a, b) => a.name.localeCompare(b.name));
  document.getElementById('chosen').innerHTML = files.length
    ? `<li><b>${files.length} file${files.length > 1 ? 's' : ''} chosen</b></li>` +
      files.map(f => `<li>${esc(f.name)} <span class=hint>${size(f.size)}</span></li>`).join('')
    : '';
  document.getElementById('send').disabled = !files.length;
}
async function poll() {
  const response = await fetch('/jobs');
  if (response.ok) {
    const jobs = await response.json();
    const busy = jobs.filter(j => j.status === 'waiting' || j.status === 'processing').length;
    const failed = jobs.filter(j => j.status.startsWith('failed'));
    document.getElementById('status').innerHTML =
      (busy ? `<p>${busy} file${busy > 1 ? 's are' : ' is'} still being processed.</p>` : '') +
      failed.map(j => `<p class=error>${esc(j.file)} could not be added: ${esc(j.status.slice(8))}</p>`).join('');
  }
  setTimeout(poll, 3000);
}
poll();
"""

FILES_JS = """
const browser = document.querySelector('.browser');
if (browser) browser.scrollLeft = browser.scrollWidth;
document.querySelectorAll('.col a.sel').forEach(a => a.scrollIntoView({block: 'nearest', inline: 'nearest'}));
"""

COPY_JS = """
document.querySelectorAll('[data-copy]').forEach(b => b.onclick = async () => {
  await navigator.clipboard.writeText(b.previousElementSibling.textContent);
  b.textContent = 'Copied';
});
"""
