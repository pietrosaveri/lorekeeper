"""The web portal and the HTTP MCP endpoint, served by one app.

/login, /signup, /logout   accounts (the first account is the owner; others need an invite)
/upload                    drag-and-drop upload; files are ingested one at a time
/account                   personal MCP token, Claude login for summaries
/admin                     invites, people and token revocation (owner only)
/mcp                       the MCP server; needs a personal token, sent as
                           "Authorization: Bearer <token>" or as ?token=<token>
"""

import html
import queue
import shutil
import threading
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs

from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

from . import ingest, server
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
    """Uploads wait in inbox/ and are ingested one at a time, in upload order."""

    def __init__(self, root: Path, accounts: Accounts):
        self.root, self.accounts = root, accounts
        self.recent = deque(maxlen=100)  # newest first, shown on the upload page
        self._queue = queue.Queue()
        threading.Thread(target=self._work, daemon=True).start()

    def add(self, path: Path, user: dict, note: str, batch: str) -> None:
        job = {"file": path.name, "by": user["name"], "status": "waiting"}
        self.recent.appendleft(job)
        self._queue.put((job, path, user, note, batch))

    def _work(self) -> None:
        while True:
            job, path, user, note, batch = self._queue.get()
            job["status"] = "processing"
            try:
                meta = ingest.ingest(self.root, path, user["name"], note=note, batch=batch,
                                     token=self.accounts.claude_token(user["id"]))
                job["status"] = f"done · seq {meta['seq']}"
                if meta["needs_review"]:
                    job["status"] += " · needs review: " + "; ".join(meta["review_notes"])
            except Exception as error:
                job["status"] = f"failed: {error}"
            finally:
                shutil.rmtree(path.parent, ignore_errors=True)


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
        nav = f"""<nav><a href="/upload">Upload</a><a href="/account">Account</a>{admin}
                  <form method=post action=/logout><button class=link>Log out</button></form></nav>"""
    return HTMLResponse(f"""<!doctype html>
<html><head><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1">
<title>{e(title)} · Lorekeeper</title><style>{CSS}</style></head>
<body><header><b>Lorekeeper</b>{nav}</header><main><h1>{e(title)}</h1>{body}</main></body></html>""")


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
pre { background: #f0f0f0; padding: 10px; border-radius: 6px; white-space: pre-wrap; word-break: break-all; }
#chosen { background: none; margin: 8px 0 0; text-align: left; }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #e5e5e5; vertical-align: top; }
.error { color: #b3261e; } .ok { color: #146c2e; }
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
