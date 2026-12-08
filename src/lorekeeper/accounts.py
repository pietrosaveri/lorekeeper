"""Accounts: people, passwords, sessions, invites and tokens.

Stored in SQLite in a data folder outside the memory folder, so Claude can
never read it through `run`. Passwords are hashed with scrypt, personal MCP
tokens and session tokens are stored as SHA-256 hashes, and each person's
Claude token is encrypted with a key kept next to the database.
"""

import hashlib
import hmac
import secrets
import sqlite3
import threading
import time
from pathlib import Path

from cryptography.fernet import Fernet

SESSION_DAYS = 30
MIN_PASSWORD = 8

SCHEMA = """
create table if not exists users (
    id integer primary key,
    name text not null,
    email text unique not null,
    password text not null,
    role text not null,          -- owner | member
    mcp_token text unique,       -- sha256 of the personal token
    claude_token blob            -- encrypted `claude setup-token` token
);
create table if not exists sessions (token text primary key, user_id integer, expires real);
create table if not exists invites (code text primary key, used_by integer);
"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def _check_password(password: str, stored: str) -> bool:
    salt = bytes.fromhex(stored.split("$")[0])
    return hmac.compare_digest(_hash_password(password, salt), stored)


class Accounts:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = sqlite3.connect(data_dir / "accounts.db", check_same_thread=False,
                                   isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

        key_file = data_dir / "secret.key"
        if not key_file.exists():
            key_file.write_bytes(Fernet.generate_key())
            key_file.chmod(0o600)
        self._fernet = Fernet(key_file.read_bytes())

    def _q(self, sql: str, *args) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # --- people -----------------------------------------------------------------

    def has_users(self) -> bool:
        return bool(self._q("select 1 from users limit 1"))

    def create_user(self, name: str, email: str, password: str, invite: str = "") -> dict:
        """The first account is the owner; everyone after needs an unused invite."""
        name, email = name.strip(), email.strip().lower()
        if not name or "@" not in email:
            raise ValueError("Enter your name and a valid email.")
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"The password needs at least {MIN_PASSWORD} characters.")
        if self._q("select 1 from users where email = ?", email):
            raise ValueError("An account with this email already exists.")

        role = "member" if self.has_users() else "owner"
        if role == "member" and not self._q(
                "select 1 from invites where code = ? and used_by is null", invite):
            raise ValueError("This invite link is not valid or was already used.")

        self._q("insert into users (name, email, password, role) values (?, ?, ?, ?)",
                name, email, _hash_password(password), role)
        user = self.user_by_email(email)
        if role == "member":
            self._q("update invites set used_by = ? where code = ?", user["id"], invite)
        return user

    def user_by_email(self, email: str) -> dict | None:
        rows = self._q("select * from users where email = ?", email.strip().lower())
        return dict(rows[0]) if rows else None

    def users(self) -> list[dict]:
        return [dict(r) for r in self._q("select * from users order by id")]

    def delete_user(self, user_id: int) -> None:
        self._q("delete from sessions where user_id = ?", user_id)
        self._q("delete from users where id = ? and role != 'owner'", user_id)

    # --- sessions (browser login) ----------------------------------------------

    def login(self, email: str, password: str) -> str | None:
        user = self.user_by_email(email)
        if not user or not _check_password(password, user["password"]):
            return None
        token = secrets.token_urlsafe(32)
        self._q("insert into sessions values (?, ?, ?)",
                _hash(token), user["id"], time.time() + SESSION_DAYS * 86400)
        return token

    def user_for_session(self, token: str) -> dict | None:
        rows = self._q("select users.* from sessions join users on users.id = sessions.user_id "
                       "where sessions.token = ? and sessions.expires > ?", _hash(token), time.time())
        return dict(rows[0]) if rows else None

    def logout(self, token: str) -> None:
        self._q("delete from sessions where token = ?", _hash(token))

    # --- invites ----------------------------------------------------------------

    def new_invite(self) -> str:
        code = secrets.token_urlsafe(16)
        self._q("insert into invites (code) values (?)", code)
        return code

    # --- personal MCP tokens ----------------------------------------------------

    def new_mcp_token(self, user_id: int) -> str:
        """Create a personal token, replacing (revoking) any previous one."""
        token = "lk_" + secrets.token_urlsafe(32)
        self._q("update users set mcp_token = ? where id = ?", _hash(token), user_id)
        return token

    def revoke_mcp_token(self, user_id: int) -> None:
        self._q("update users set mcp_token = null where id = ?", user_id)

    def user_for_mcp_token(self, token: str) -> dict | None:
        rows = self._q("select * from users where mcp_token = ?", _hash(token))
        return dict(rows[0]) if rows else None

    # --- Claude login, for summaries on the uploader's own plan ----------------

    def set_claude_token(self, user_id: int, token: str) -> None:
        value = self._fernet.encrypt(token.strip().encode()) if token.strip() else None
        self._q("update users set claude_token = ? where id = ?", value, user_id)

    def claude_token(self, user_id: int) -> str:
        rows = self._q("select claude_token from users where id = ?", user_id)
        value = rows[0]["claude_token"] if rows else None
        return self._fernet.decrypt(value).decode() if value else ""
