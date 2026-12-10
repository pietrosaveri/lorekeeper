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
import shutil
import threading
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs, quote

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

        error = ""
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
                self.jobs.add(folder / name, user, form.get("note", ""),
                              "initial" if form.get("initial") else "")
            if not error:
                return RedirectResponse("/upload", 303)

        return page("Upload", f"""
            {alert(error)}
            <form method=post enctype=multipart/form-data>
              <label id=zone class=zone>
                <input id=files name=files type=file multiple hidden>
                <b>Drop files here</b> or click to choose
                <pre id=chosen></pre>
              </label>
              <label>Note (optional)
                <input name=note placeholder="e.g. this replaces the old price list; older than the 2024 contract">
              </label>
              <label class=check><input name=initial type=checkbox> First big upload: files are
                named in order (001_, 002_ ...), oldest first</label>
              <button>Upload</button>
            </form>
            <h2>Recent uploads</h2>
            <table><thead><tr><th>File</th><th>By</th><th>Status</th></tr></thead>
              <tbody id=jobs></tbody></table>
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

        new_token = ""
        if request.method == "POST":
            form = await request.form()
            action = form.get("action")
            if action == "token":
                new_token = self.accounts.new_mcp_token(user["id"])
            elif action == "claude":
                self.accounts.set_claude_token(user["id"], form.get("claude_token", ""))
            user = self.user(request)

        mcp_url = f"{request.base_url}mcp"
        if new_token:
            token_box = f"""
              <p class=ok>Your new token. Copy it now: it is shown only once.
                 Any earlier token no longer works.</p>
              <pre>{e(new_token)}</pre>
              <p><b>Claude Code</b>: run in a terminal</p>
              <pre>claude mcp add --transport http lorekeeper {e(mcp_url)} --header "Authorization: Bearer {e(new_token)}"</pre>
              <p><b>Claude app</b> (web, desktop, phone): add a custom connector with this URL.
                 It works once the server is online with HTTPS.</p>
              <pre>{e(mcp_url)}?token={e(new_token)}</pre>"""
        else:
            state = "You have a token." if user["mcp_token"] else "You have no token yet."
            token_box = f"<p>{state} Creating a new one replaces the old one.</p>"

        claude_state = ("Linked: summaries of your uploads use your Claude plan."
                        if user["claude_token"] else
                        "Not linked: you cannot upload until you link it, because the "
                        "summary of each file you upload uses your own Claude plan.")
        return page("Account", f"""
            <p>{e(user['name'])} · {e(user['email'])} · {e(user['role'])}</p>
            <h2>Connect Claude</h2>
            {token_box}
            <form method=post><input type=hidden name=action value=token>
              <button>Create a new token</button></form>
            <h2>Your Claude login</h2>
            <p>{claude_state}</p>
            <form method=post><input type=hidden name=action value=claude>
              <label><span>Run <code>claude setup-token</code> in a terminal and paste the token
                (leave empty to unlink)</span>
                <input name=claude_token type=password autocomplete=off></label>
              <button>Save</button></form>""", user)

    # --- files --------------------------------------------------------------------

    async def files(self, request: Request):
        """Browse the memory. The owner can also correct text files; each save is a
        commit under their name, so it shows in the history and can be undone."""
        user = self.user(request)
        if not user:
            return RedirectResponse("/login", 303)
        rel = request.query_params.get("path", "").strip("/")
        try:
            path = memory.resolve(self.root, rel)
        except ValueError:
            path = None
        if path is None or not path.exists() or (rel.split("/")[0] == "inbox"):
            return page("Files", "<p class=error>Not found.</p>", user)
        if path.is_dir():
            return page("Files", crumbs(rel) + self.listing(path, rel), user)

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
        return page(path.name, crumbs(rel) + notice
                    + self.file_view(path, rel, can_edit, editing, draft), user)

    def listing(self, folder: Path, rel: str) -> str:
        rows = []
        entries = sorted(folder.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        for entry in entries:
            if entry.name.startswith(".") or (not rel and entry.name == "inbox"):
                continue
            target = f"{rel}/{entry.name}".strip("/")
            details = ""
            if entry.is_dir():
                details = f"{sum(1 for p in entry.iterdir() if not p.name.startswith('.'))} items"
            elif entry.suffix == ".md":
                meta, _ = memory.split_frontmatter(entry.read_text(errors="replace"))
                bits = [meta.get("title"), meta.get("status"),
                        f"seq {meta['seq']}" if "seq" in meta else None,
                        "needs review" if meta.get("needs_review") else None]
                details = " · ".join(e(str(b)) for b in bits if b)
            else:
                details = f"{entry.stat().st_size / 1024:,.0f} KB"
            name = e(entry.name) + ("/" if entry.is_dir() else "")
            rows.append(f'<tr><td><a href="/files?path={quote(target)}">{name}</a></td>'
                        f"<td>{details}</td></tr>")
        return ("<table><thead><tr><th>Name</th><th>Details</th></tr></thead><tbody>"
                + ("".join(rows) or "<tr><td colspan=2>Empty.</td></tr>") + "</tbody></table>")

    def file_view(self, path: Path, rel: str, can_edit: bool, editing: bool, draft) -> str:
        raw = f"/files/raw?path={quote(rel)}"
        parts = []
        if path.suffix.lower() in media.IMAGE_TYPES:
            parts.append(f'<p><a href="{raw}"><img src="{raw}" class=page alt=""></a></p>')
        elif path.suffix in memory.TEXT_TYPES:
            text = path.read_text(errors="replace")
            if editing:
                parts.append(f"""
                  <form method=post>
                    <input type=hidden name=seen value={digest(path)}>
                    <textarea name=text rows=28 spellcheck=false>{e(draft if draft is not None else text)}</textarea>
                    <p class=hint>Saving commits the file under your name; it keeps its seq,
                       because a correction is not a newer document.</p>
                    <div class=row><button>Save</button>
                      <a href="/files?path={quote(rel)}">Cancel</a></div>
                  </form>""")
            else:
                if can_edit:
                    parts.append(f'<p><a class=button href="/files?path={quote(rel)}&edit=1">Edit</a></p>')
                parts.append(f"<pre class=file>{e(text)}</pre>")
            meta, _ = memory.split_frontmatter(text) if path.suffix == ".md" else ({}, "")
            if meta.get("original"):
                parts.append(f'<p>Original: <a href="/files/raw?path={quote(meta["original"])}">'
                             f'{e(meta["original"])}</a></p>')
            if meta.get("pages") and not editing:
                pages = sorted((self.root / meta["pages"]).glob("page-*.png"))
                thumbs = "".join(
                    f'<a href="/files/raw?path={quote(meta["pages"] + "/" + p.name)}">'
                    f'<img src="/files/raw?path={quote(meta["pages"] + "/" + p.name)}" '
                    f'loading=lazy alt="{e(p.name)}"></a>' for p in pages)
                parts.append(f"<h2>Pages</h2><div class=thumbs>{thumbs}</div>")
        else:
            parts.append(f'<p><a class=button href="{raw}">Open {e(path.name)}</a></p>')

        if not editing:
            log = memory.history(self.root, rel, limit=20)
            parts.append(f"<h2>History</h2><pre>{e(log)}</pre>")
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

def page(title: str, body: str, user: dict | None = None) -> HTMLResponse:
    nav = ""
    if user:
        admin = '<a href="/admin">People</a>' if user["role"] == "owner" else ""
        nav = f"""<nav><a href="/upload">Upload</a><a href="/files">Files</a>
                  <a href="/account">Account</a>{admin}
                  <form method=post action=/logout><button class=link>Log out</button></form></nav>"""
    return HTMLResponse(f"""<!doctype html>
<html><head><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1">
<title>{e(title)} · Lorekeeper</title><style>{CSS}</style></head>
<body><header><b>Lorekeeper</b>{nav}</header><main><h1>{e(title)}</h1>{body}</main></body></html>""")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def crumbs(rel: str) -> str:
    links, so_far = ['<a href="/files">memory</a>'], ""
    for part in [p for p in rel.split("/") if p]:
        so_far = f"{so_far}/{part}".strip("/")
        links.append(f'<a href="/files?path={quote(so_far)}">{e(part)}</a>')
    return f'<p class=crumbs>{" / ".join(links)}</p>'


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
"""

UPLOAD_JS = """
const zone = document.getElementById('zone'), input = document.getElementById('files');
zone.ondragover = ev => { ev.preventDefault(); zone.classList.add('over'); };
zone.ondragleave = () => zone.classList.remove('over');
zone.ondrop = ev => { ev.preventDefault(); zone.classList.remove('over');
                      input.files = ev.dataTransfer.files; show(); };
input.onchange = show;
function show() {
  document.getElementById('chosen').textContent = [...input.files].map(f => f.name).sort().join('\\n');
}
function esc(text) { const d = document.createElement('div'); d.textContent = text; return d.innerHTML; }
async function poll() {
  const response = await fetch('/jobs');
  if (response.ok) {
    const jobs = await response.json();
    document.getElementById('jobs').innerHTML = jobs.map(j =>
      `<tr><td>${esc(j.file)}</td><td>${esc(j.by)}</td><td>${esc(j.status)}</td></tr>`).join('')
      || '<tr><td colspan=3>Nothing uploaded since the server started.</td></tr>';
  }
  setTimeout(poll, 3000);
}
poll();
"""
