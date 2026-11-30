"""Admin CLI (M1.6): user recovery, backups (M8.2), on the server, without logging in.

Run it where the backend runs::

    docker compose exec backend python -m app.cli reset-password <username>
    docker compose exec backend python -m app.cli create-user <username> --role admin
    docker compose exec backend python -m app.cli list-users
    docker compose exec backend python -m app.cli unlock <username>
    docker compose exec backend python -m app.cli setup-code
    docker compose exec -T backend python -m app.cli backup - > vantage-backup.json.gz
    docker compose stop backend
    docker compose run --rm -T backend python -m app.cli restore - < vantage-backup.json.gz
    docker compose run --rm -T backend python -m app.cli rotate-master-key \
        --new-key-file - < secrets/master.key.new
    docker compose run --rm backend python -m app.cli maintenance-unlock
    python -m app.cli standalone-init   (the standalone compose file's init service)
    python -m app.cli standalone-init --no-prometheus-config   (the lite compose file's)

``restore`` and ``rotate-master-key`` are offline (P0-6): they hold the maintenance lock
(``app.core.maintenance``) for their whole transaction and refuse to run while the
backend's heartbeat is fresh. ``startup-gate`` is the backend container's first step: it
exits 1 while the lock is held, so the backend doesn't start next to one of them.

Shell access to the host is the trust boundary, so no login is needed.

What it loads, and what it doesn't:

* The app's own settings (``load_settings``), database engine and session factory,
  Argon2 hasher (``Passwords``, the same parameters as login) and audit writer.
* The master key only for ``restore`` (to check the restored secrets decrypt) and
  ``rotate-master-key`` (which needs the running key by definition). The user commands
  and ``backup`` never load it (a backup copies the encrypted blobs as they are), so a
  broken key file doesn't block recovery. No key is ever printed, logged or audited.
* Not the web app, the poll scheduler or the collector: ``app.main`` is never imported.
* It never creates or migrates a database. A SQLite file that doesn't exist, or a
  database without the tables, is an error (the backend applies migrations on start).

Passwords come from a hidden prompt (asked twice) or, with ``--password-stdin``, one
line of stdin. Never from an argument or an environment variable. They are never
printed, logged or audited: the audit entry records the password as ``"<changed>"``.
Error messages never repeat what was typed, since a mistyped command may hold a password.
"""

import argparse
import getpass as getpass_module
import os
import secrets
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, NoReturn

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy import Engine, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.api.auth import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH, USERNAME_PATTERN
from app.cli import backup_restore as backups
from app.cli import standalone_init
from app.core import audit, maintenance, setup_code, timezone, users
from app.core.auth import Passwords
from app.core.config import ConfigError, Settings, load_settings
from app.core.crypto import MasterKeyError, SecretBox, decode_key, load_master_key, read_key_file
from app.core.db import make_engine, make_session_factory
from app.core.login_failures import UserLoginFailures
from app.models import Role, User

# CLI entries have ``actor_type = "cli"`` and an empty ``user_id`` (the operator is
# whoever has a shell on the host). ``changes.source`` is still recorded too, so entries
# read the same as the ones written before ``actor_type`` existed (M3.5).
AUDIT_SOURCE = "cli"
_REQUIRED_TABLES = ("users", "sessions", "login_failures", "settings", "audit_log")

# Printed after reset-password and unlock, which clear the user's failed-login count
# (kept in the database). The per-client limit (failures from one address) is in the
# backend's memory, so only a restart clears that.
LIMITER_HINT = (
    "The user's failed-login count was cleared. If logins from one address are still "
    "refused (too many failures from that address), restart the backend to clear the "
    "per-address limit: docker compose restart backend"
)


class CliError(Exception):
    """A failure to report to the operator. The message never contains a secret."""


# --- validation: the same rules as the setup wizard / login API -------------------------


class _NewUsername(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(pattern=USERNAME_PATTERN)


class _NewPassword(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: SecretStr = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)


def _validate_username(username: str) -> str:
    try:
        return _NewUsername(username=username).username
    except ValidationError:
        # Not pydantic's message: it would repeat the input.
        raise CliError(
            "invalid username: 1 to 64 characters, letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        ) from None


def _validate_password(password: str) -> None:
    try:
        _NewPassword(password=SecretStr(password))
    except ValidationError:
        raise CliError(
            f"the password must be {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters long"
        ) from None


# --- input and output ----------------------------------------------------------------


@dataclass
class Console:
    """Where the CLI reads and writes. Tests swap these out."""

    stdin: IO[str] = field(default_factory=lambda: sys.stdin)
    stdout: IO[str] = field(default_factory=lambda: sys.stdout)
    stderr: IO[str] = field(default_factory=lambda: sys.stderr)
    getpass: Callable[[str], str] = getpass_module.getpass
    # Binary stdin/stdout, for backup files given as "-". None = the process's own.
    binary_stdin: IO[bytes] | None = None
    binary_stdout: IO[bytes] | None = None

    def bytes_in(self) -> IO[bytes]:
        return self.binary_stdin if self.binary_stdin is not None else sys.stdin.buffer

    def bytes_out(self) -> IO[bytes]:
        return self.binary_stdout if self.binary_stdout is not None else sys.stdout.buffer

    def out(self, line: str) -> None:
        print(line, file=self.stdout)

    def err(self, line: str) -> None:
        print(line, file=self.stderr)


def _read_password(console: Console, from_stdin: bool) -> str:
    """The new password: one stdin line, or a hidden prompt asked twice."""
    try:
        return _read_password_unchecked(console, from_stdin)
    except (UnicodeError, OSError):
        # Not the exception text: a decode error quotes the offending byte and position.
        raise CliError(
            "could not read the password (stdin must be UTF-8 text); nothing was changed"
        ) from None


def _read_password_unchecked(console: Console, from_stdin: bool) -> str:
    if from_stdin:
        if console.stdin.isatty():
            # A terminal echoes what is typed into stdin. `docker compose exec` gives one
            # by default; piping needs `exec -T`.
            raise CliError(
                "--password-stdin needs piped input, not a terminal (it would echo the "
                "password): pipe it in with docker compose exec -T, or leave out "
                "--password-stdin to get a hidden prompt"
            )
        # One line. Read a little past the limit so an over-long line is still refused
        # rather than silently cut short.
        line = console.stdin.readline(MAX_PASSWORD_LENGTH + 2)
        if line.endswith("\n"):
            line = line[:-1]
            if line.endswith("\r"):
                line = line[:-1]
        return line
    if not console.stdin.isatty():
        # getpass would fall back to reading stdin with echo on; refuse instead.
        raise CliError(
            "no terminal to prompt for the password on: run with a terminal "
            "(docker compose exec without -T) or pipe it in with --password-stdin"
        )
    first = console.getpass("New password: ")
    second = console.getpass("Repeat new password: ")
    if not secrets.compare_digest(first.encode(), second.encode()):
        raise CliError("the passwords don't match; nothing was changed")
    return first


# --- database ------------------------------------------------------------------------


def _open_engine(settings: Settings) -> Engine:
    """The configured database, refusing to create or use one that isn't set up.

    Messages never include the database URL: it may contain a password.
    """
    try:
        url = make_url(settings.database_url)
    except ArgumentError:
        raise CliError("VANTAGE_DATABASE_URL is not a valid database URL") from None
    if url.get_backend_name() == "sqlite":
        # Connecting to a missing SQLite file would create an empty one.
        path = url.database
        if not path or path == ":memory:" or path.startswith("file:"):
            raise CliError("VANTAGE_DATABASE_URL must point at the backend's SQLite file")
        if not Path(path).is_file():
            raise CliError(
                "database file not found: check VANTAGE_DATABASE_URL (inside the backend "
                "container it is set for you) and start the backend once to create it"
            )
    engine = make_engine(settings.database_url)
    try:
        tables = set(inspect(engine).get_table_names())
    except SQLAlchemyError:
        engine.dispose()
        raise CliError("could not open the database: check VANTAGE_DATABASE_URL") from None
    if not tables.issuperset(_REQUIRED_TABLES):
        engine.dispose()
        raise CliError(
            "the database has no Vantage tables yet: start the backend once (it applies "
            "the migrations), then try again"
        )
    return engine


@dataclass
class Context:
    console: Console
    engine: Engine
    session_factory: sessionmaker[Session]
    passwords: Passwords
    # The running master key; loaded only by the commands that need it.
    master_key: Callable[[], bytes]
    # The maintenance lock this command holds (restore, rotate-master-key).
    lock_token: str | None = None


def _find_user(db: Session, username: str) -> User | None:
    # Exact match, like login (usernames are stored as typed and compared as is).
    return db.scalar(select(User).where(User.username == username))


def _no_such_user() -> CliError:
    # The typed name isn't repeated: a mistyped command may have a password there.
    return CliError("no user with that username (usernames are case-sensitive; see list-users)")


# --- commands ------------------------------------------------------------------------


def reset_password(ctx: Context, username: str, from_stdin: bool) -> None:
    with ctx.session_factory() as db:
        if _find_user(db, username) is None:
            raise _no_such_user()
    password = _read_password(ctx.console, from_stdin)
    _validate_password(password)
    password_hash = ctx.passwords.hash(password)
    del password

    with ctx.session_factory() as db:
        user = _find_user(db, username)
        if user is None:  # deleted while the operator was typing
            raise _no_such_user()
        # Writes the user row before ending every session, so a login racing this reset
        # can't keep a session (see app.core.users). Old cookies stop working on their
        # next request, and the failed logins (guesses at the old password) are cleared.
        result = users.set_password(db, user.id, password_hash)
        if result is None:  # deleted in the meantime
            raise _no_such_user()
        ended, cleared = result.sessions_ended, result.failed_logins_cleared
        audit.record(
            db,
            actor_type=audit.ActorType.CLI,
            action=audit.Action.UPDATE,
            target_type="user",
            target_id=user.id,
            user_id=None,
            # The password itself is never passed in; the key is redacted regardless.
            changes={
                "password": audit.REDACTED,
                "sessions_ended": ended,
                "failed_logins_cleared": cleared,
                "source": AUDIT_SOURCE,
            },
        )
        db.commit()
        ctx.console.out(
            f"Password reset for {user.username!r}; ended {ended} session(s), "
            f"cleared {cleared} failed login(s)."
        )
    ctx.console.out(LIMITER_HINT)


def unlock(ctx: Context, username: str) -> None:
    """Clear the user's failed-login count, so a locked-out user can log in at once."""
    with ctx.session_factory() as db:
        user = _find_user(db, username)
        if user is None:
            raise _no_such_user()
        cleared = UserLoginFailures.clear(db, user.id)
        audit.record(
            db,
            actor_type=audit.ActorType.CLI,
            action=audit.Action.UPDATE,
            target_type="user",
            target_id=user.id,
            user_id=None,
            changes={"failed_logins_cleared": cleared, "source": AUDIT_SOURCE},
        )
        db.commit()
        ctx.console.out(f"Unlocked {user.username!r}; cleared {cleared} failed login(s).")
    ctx.console.out(LIMITER_HINT)


def create_user(ctx: Context, username: str, role: Role, from_stdin: bool) -> None:
    username = _validate_username(username)

    taken = CliError("a user with that username already exists")
    with ctx.session_factory() as db:
        # Case-insensitive, like the user API (app.core.users).
        if users.username_taken(db, username):
            raise taken
    password = _read_password(ctx.console, from_stdin)
    _validate_password(password)
    password_hash = ctx.passwords.hash(password)
    del password

    with ctx.session_factory() as db:
        try:
            # Also closes network setup, like setup does: once a user exists it stays
            # closed even if every user is later deleted.
            user = users.add_user(db, username=username, password_hash=password_hash, role=role)
            audit.record(
                db,
                actor_type=audit.ActorType.CLI,
                action=audit.Action.CREATE,
                target_type="user",
                target_id=user.id,
                user_id=None,
                changes={
                    "username": user.username,
                    "role": user.role,
                    "password": audit.REDACTED,
                    "source": AUDIT_SOURCE,
                },
            )
            users.commit_new_user(db, username)
        except users.UsernameTaken:
            raise taken from None
        ctx.console.out(f"Created {role.value} {user.username!r} (id {user.id}).")
        has_admin = db.scalar(select(User.id).where(User.role == Role.ADMIN).limit(1))
        if has_admin is None:
            ctx.console.err(
                "warning: there is no admin user, and setup in the browser is now closed. "
                "Create one with: python -m app.cli create-user <username> --role admin"
            )


def new_setup_code(ctx: Context, quiet: bool) -> None:
    """Make a fresh one-time setup code and print it (maintainer-approved 2026-11-10).

    Only while setup is open (no user, never closed); otherwise prints that setup is
    done (nothing with ``--quiet``) and stores nothing. Replaces any earlier code. Only
    its hash is stored; the code is printed once and never logged or audited. Safe
    while the backend runs: one short transaction.
    """
    with ctx.session_factory() as db:
        if not users.setup_open(db):
            if not quiet:
                ctx.console.out("Setup is already done; no setup code is needed.")
            return
        code = setup_code.generate()
        setup_code.store(db, code)
        audit.record(
            db,
            actor_type=audit.ActorType.CLI,
            action=audit.Action.CREATE,
            target_type="setup_code",
            target_id=None,
            user_id=None,
            changes={"source": AUDIT_SOURCE},
        )
        db.commit()
    if not quiet:
        ctx.console.out(
            "One-time setup code (enter it when you create the admin account; it works "
            "once, and running this again replaces it):"
        )
    ctx.console.out(code)


def list_users(ctx: Context) -> None:
    with ctx.session_factory() as db:
        # Only these columns are loaded, so the hash never leaves the database.
        rows = db.execute(
            select(User.id, User.username, User.role, User.created_at, User.last_login_at).order_by(
                User.id
            )
        ).all()
        zone = timezone.zone_of(db)
    header = ("ID", "USERNAME", "ROLE", "CREATED_AT", "LAST_LOGIN_AT")
    table = [header] + [
        (
            str(row.id),
            row.username,
            Role(row.role).value,
            timezone.local(row.created_at, zone).isoformat(timespec="seconds"),
            timezone.local(row.last_login_at, zone).isoformat(timespec="seconds")
            if row.last_login_at
            else "never",
        )
        for row in rows
    ]
    widths = [max(len(r[i]) for r in table) for i in range(len(header))]
    for r in table:
        ctx.console.out(
            "  ".join(cell.ljust(w) for cell, w in zip(r, widths, strict=True)).rstrip()
        )


# --- backup, restore, master-key rotation (M8.2) -------------------------------------

RESTART_HINT = "Start the backend again: docker compose up -d backend"
# Base64 of 32 bytes is 44 characters; a little room for a newline and whitespace.
_MAX_KEY_INPUT = 256


def backup(ctx: Context, target: str) -> None:
    if target == "-":
        out = ctx.console.bytes_out()
        if out.isatty():
            raise CliError(
                "won't write a backup to a terminal: redirect it to a file "
                "(docker compose exec -T backend python -m app.cli backup - > file.json.gz)"
            )
        summary = backups.write_backup(ctx.engine, out)
        out.flush()
        say = ctx.console.err  # stdout is the backup itself
        where = "standard output"
    else:
        path = Path(target)
        try:
            if not path.parent.exists():
                path.parent.mkdir(mode=0o700)
            # O_EXCL: never overwrite an existing file. 0600: the file holds password
            # hashes and encrypted credentials.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise CliError("the backup file already exists; choose a new name") from None
        except OSError:
            raise CliError(
                "can't create the backup file there (inside the container, write under "
                "/data/backups/)"
            ) from None
        try:
            with os.fdopen(fd, "wb") as handle:
                summary = backups.write_backup(ctx.engine, handle)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        say = ctx.console.out
        where = str(path)
    say(f"Backup written to {where}: {summary.rows} row(s), schema revision {summary.revision}.")
    say(
        "It contains password hashes and encrypted credentials: store it somewhere only "
        "admins can read."
    )
    say(backups.KEY_REMINDER)


def restore(ctx: Context, source: str, overwrite: bool) -> bool:
    """Returns False when the data was restored but its secrets don't open with the key."""
    box = SecretBox(ctx.master_key())
    try:
        if source == "-":
            parsed = backups.read_backup(ctx.console.bytes_in())
        else:
            with open(source, "rb") as handle:
                parsed = backups.read_backup(handle)
    except OSError:
        raise CliError("can't read the backup file; nothing was changed") from None
    result = backups.restore(ctx.engine, parsed, box, overwrite=overwrite)
    ctx.console.out(
        f"Restored {result.rows} row(s) from a backup at schema revision {parsed.revision}. "
        f"Login sessions are not restored ({result.sessions_skipped} skipped): everyone "
        "logs in again."
    )
    ctx.console.out(RESTART_HINT)
    if result.secrets_undecryptable or not result.key_matches:
        ctx.console.err(
            f"warning: {result.secrets_undecryptable} of {result.secrets_total} stored "
            "secret(s) can't be decrypted with this server's master key: the backup was "
            "made with a different key, and the backend runs in key_mismatch mode (no "
            "polls, no secret writes) until it has that key. The data is restored; put "
            "the matching key in "
            "deploy/secrets/master.key and recreate the backend "
            "(docker compose up -d --force-recreate backend)."
        )
        return False
    ctx.console.out(
        f"All {result.secrets_total} stored secret(s) decrypt with this server's master key."
    )
    return True


def _read_new_key(console: Console, source: str) -> bytes:
    label = "the new key"
    if source != "-":
        return read_key_file(Path(source), "the new key file", label)
    stream = console.bytes_in()
    if stream.isatty():
        raise CliError(
            "--new-key-file - needs piped input, not a terminal (it would echo the key): "
            "docker compose exec -T backend ... < secrets/master.key.new"
        )
    try:
        raw = stream.read(_MAX_KEY_INPUT + 1)
    except OSError:
        raise CliError("can't read the new key from stdin; nothing was changed") from None
    if len(raw) > _MAX_KEY_INPUT:
        raise CliError(f"{label} must be one line: 32 random bytes, base64-encoded")
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        text = ""
    return decode_key(text, label)


def rotate_master_key(ctx: Context, new_key_source: str) -> None:
    new_key = _read_new_key(ctx.console, new_key_source)
    old_key = ctx.master_key()
    if backups.same_key(old_key, new_key):
        raise CliError("the new key is the same as the current one; nothing was changed")
    counts = backups.rotate_master_key(ctx.engine, SecretBox(old_key), SecretBox(new_key))
    del old_key, new_key
    detail = ", ".join(f"{table}: {n}" for table, n in counts.items())
    ctx.console.out(
        f"Re-encrypted {sum(counts.values())} stored secret(s) with the new key ({detail})."
    )
    ctx.console.out(
        "Next: keep the backend stopped (docker compose stop backend, if it still runs: "
        "it can't read them with the old key), replace deploy/secrets/master.key with "
        "the new key, then start it (docker compose up -d --force-recreate backend). "
        "Keep the old key as long as you keep backups made before this rotation; they "
        "need it."
    )


# --- maintenance lock (P0-6) ---------------------------------------------------------

UNLOCK_HINT = (
    "if it was interrupted (the command is no longer running), remove the lock with: "
    "docker compose run --rm backend python -m app.cli maintenance-unlock"
)


def _offline(ctx: Context, operation: str) -> None:
    """Take the maintenance lock for ``operation``; raises :class:`CliError` when another
    command holds it or the backend runs."""
    try:
        token = maintenance.acquire(ctx.engine, operation)
    except maintenance.LockHeld as exc:
        who = exc.holder.describe() if exc.holder else "another command"
        raise CliError(
            f"maintenance in progress: {who}. Wait for it to finish, or, {UNLOCK_HINT}"
        ) from None
    except maintenance.BackendRunning as exc:
        raise CliError(
            f"the backend is running (heartbeat {max(0, round(exc.age_seconds))} s ago): stop "
            "it first (docker compose stop backend), then run this command with docker "
            "compose run --rm backend python -m app.cli ...; nothing was changed"
        ) from None
    ctx.lock_token = token


def _release(ctx: Context) -> None:
    token, ctx.lock_token = ctx.lock_token, None
    if token is None:
        return
    try:
        maintenance.release(ctx.engine, token)
    except SQLAlchemyError:
        ctx.console.err(
            "warning: could not remove the maintenance lock; the backend won't start until "
            "it is gone: docker compose run --rm backend python -m app.cli maintenance-unlock"
        )


def maintenance_unlock(ctx: Context) -> None:
    holder = maintenance.unlock(ctx.engine)
    if holder is None:
        ctx.console.out("No maintenance lock is held.")
        return
    with ctx.session_factory() as db:
        audit.record(
            db,
            actor_type=audit.ActorType.CLI,
            action=audit.Action.DELETE,
            target_type="maintenance_lock",
            target_id=None,
            user_id=None,
            changes={"operation": holder.operation, "source": AUDIT_SOURCE},
        )
        db.commit()
    ctx.console.out(f"Removed the maintenance lock held by {holder.describe()}.")
    ctx.console.out(
        "If that command was still running, its changes are either complete or rolled back "
        "(it runs in one transaction); check its output. Start Vantage with: "
        "docker compose up -d"
    )


def startup_gate(console: Console, settings: Settings) -> int:
    """The backend container's first step: 0 to go on, 1 while the lock is held.

    A database that doesn't exist yet, or has no tables, passes (a fresh install: the
    migrations come next). Never creates a database.
    """
    try:
        url = make_url(settings.database_url)
    except ArgumentError:
        raise CliError("VANTAGE_DATABASE_URL is not a valid database URL") from None
    if url.get_backend_name() == "sqlite":
        path = url.database
        if path and path != ":memory:" and not path.startswith("file:"):
            if not Path(path).is_file():
                return 0
    engine = make_engine(settings.database_url)
    try:
        if "settings" not in set(inspect(engine).get_table_names()):
            return 0
        holder = maintenance.startup_gate(engine)
    finally:
        engine.dispose()
    if holder is None:
        return 0
    console.err(
        f"maintenance in progress: {holder.describe()}. Start Vantage again when it "
        "finishes, or run app.cli maintenance-unlock if it was interrupted"
    )
    return 1


# --- argument parsing ----------------------------------------------------------------

# argparse repeats the offending value in these messages; a mistyped command may carry a
# password there (``--password hunter2``), so the value is cut off.
_ECHOING_ERRORS = ("unrecognized arguments", "invalid choice", "ignored explicit argument")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        for marker in _ECHOING_ERRORS:
            index = message.find(marker)
            if index >= 0:
                message = message[: index + len(marker)] + " (not shown; see --help)"
                if marker == "unrecognized arguments":
                    message += (
                        ". Passwords are never taken as arguments: use the prompt or "
                        "--password-stdin"
                    )
                break
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    # allow_abbrev=False everywhere: otherwise "--password" would be taken as an
    # abbreviation of "--password-stdin".
    parser = _Parser(
        prog="python -m app.cli",
        description="Vantage admin tasks. Run on the server; no login needed.",
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    stdin_help = "read the new password from one line of stdin instead of prompting"

    reset = commands.add_parser(
        "reset-password",
        help="set a new password and end the user's sessions",
        description="Set a new password for a user and end all of their sessions.",
        allow_abbrev=False,
    )
    reset.add_argument("username")
    reset.add_argument("--password-stdin", action="store_true", help=stdin_help)

    create = commands.add_parser(
        "create-user",
        help="create a user",
        description="Create a user.",
        allow_abbrev=False,
    )
    create.add_argument("username")
    create.add_argument("--role", required=True, choices=[r.value for r in Role])
    create.add_argument("--password-stdin", action="store_true", help=stdin_help)

    commands.add_parser(
        "list-users",
        help="list users (never shows password hashes)",
        description="List users.",
        allow_abbrev=False,
    )

    unlock_cmd = commands.add_parser(
        "unlock",
        help="clear a user's failed logins so they can log in again now",
        description=(
            "Clear a user's failed-login count (the per-user login lockout). The "
            "per-address limit lives in the backend's memory: a restart clears it."
        ),
        allow_abbrev=False,
    )
    unlock_cmd.add_argument("username")

    code_cmd = commands.add_parser(
        "setup-code",
        help="print a one-time code for creating the first admin in the browser",
        description=(
            "Make a new one-time setup code and print it (the code alone on the last "
            "line). The setup page asks for it when creating the first admin. Replaces "
            "any earlier code; does nothing once setup is done."
        ),
        allow_abbrev=False,
    )
    code_cmd.add_argument(
        "--quiet", action="store_true", help="print only the code (nothing once setup is done)"
    )

    backup_cmd = commands.add_parser(
        "backup",
        help="export the whole database to a file (secrets stay encrypted)",
        description=(
            "Export every table to one gzip-compressed JSON file. Stored secrets stay "
            "encrypted; the master key is not included and must be backed up separately."
        ),
        allow_abbrev=False,
    )
    backup_cmd.add_argument(
        "file", help="new file to write (e.g. /data/backups/vantage.json.gz), or - for stdout"
    )

    restore_cmd = commands.add_parser(
        "restore",
        help="import a backup into an empty database",
        description=(
            "Import a backup made at the same database schema revision, in one "
            "transaction. Refuses a database that already holds data unless --overwrite. "
            "Stop the backend first (docker compose stop backend) and run this with "
            "docker compose run --rm; then start the backend again."
        ),
        allow_abbrev=False,
    )
    restore_cmd.add_argument("file", help="backup file to read, or - for stdin")
    restore_cmd.add_argument(
        "--overwrite",
        action="store_true",
        help="delete everything currently in the database and replace it with the backup",
    )

    rotate = commands.add_parser(
        "rotate-master-key",
        help="re-encrypt every stored secret with a new master key",
        description=(
            "Re-encrypt every stored secret from the current master key to a new one, all "
            "or nothing. Stop the backend first (docker compose stop backend) and run this "
            "with docker compose run --rm; then replace the master key file and start the "
            "backend again."
        ),
        allow_abbrev=False,
    )
    rotate.add_argument(
        "--new-key-file",
        required=True,
        help="file with the new key (openssl rand -base64 32), or - to read it from stdin",
    )

    commands.add_parser(
        "maintenance-unlock",
        help="remove a maintenance lock left by an interrupted restore or key rotation",
        description=(
            "Remove the maintenance lock and print which command held it. Only for a lock "
            "left by a command that was killed: the lock never expires on its own, and "
            "the backend doesn't start while it is held."
        ),
        allow_abbrev=False,
    )
    init = commands.add_parser(
        "standalone-init",
        help="(standalone compose init service) create the key, token, certificate and "
        "Prometheus config in their volumes",
        description=(
            "Create whatever is missing of the master key, the Prometheus token, a "
            "self-signed TLS pair and prometheus.yml in the volumes mounted under "
            "/vantage-init, and give each file its owner and mode. Never replaces an "
            "existing file and never prints a secret."
        ),
        allow_abbrev=False,
    )
    init.add_argument(
        "--no-prometheus-config",
        action="store_true",
        help="leave out prometheus.yml (the lite install: you run your own Prometheus)",
    )
    commands.add_parser(
        "startup-gate",
        help="(backend container start) exit 1 while a maintenance command holds the lock",
        description=(
            "Run by the backend container before the migrations: writes the backend "
            "heartbeat, then exits 1 if a maintenance lock is held."
        ),
        allow_abbrev=False,
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    console: Console | None = None,
    settings: Settings | None = None,
    passwords: Passwords | None = None,
    master_key: bytes | None = None,
) -> int:
    """Run one command. Returns the exit code: 0 on success, 1 on failure, 2 on bad usage."""
    console = console or Console()
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # usage errors and --help
        return exc.code if isinstance(exc.code, int) else 2
    engine: Engine | None = None
    ctx: Context | None = None
    if args.command == "standalone-init":
        # Before the settings: there is no master key or token yet, and no database.
        try:
            standalone_init.run(console.out, prometheus_config=not args.no_prometheus_config)
        except standalone_init.InitError as exc:
            console.err(f"error: {exc}")
            return 1
        except OSError as exc:
            # The errno text and the path only: no file content.
            console.err(f"error: {exc.strerror or 'file operation failed'}: {exc.filename}")
            return 1
        return 0
    try:
        settings = settings or load_settings()
        if args.command == "startup-gate":
            return startup_gate(console, settings)
        engine = _open_engine(settings)
        ctx = Context(
            console=console,
            engine=engine,
            session_factory=make_session_factory(engine),
            passwords=passwords or Passwords(),
            master_key=(lambda: master_key) if master_key is not None else load_master_key,
        )
        if args.command == "reset-password":
            reset_password(ctx, args.username, args.password_stdin)
        elif args.command == "create-user":
            create_user(ctx, args.username, Role(args.role), args.password_stdin)
        elif args.command == "unlock":
            unlock(ctx, args.username)
        elif args.command == "setup-code":
            new_setup_code(ctx, args.quiet)
        elif args.command == "backup":
            backup(ctx, args.file)
        elif args.command == "restore":
            _offline(ctx, "restore")
            if not restore(ctx, args.file, args.overwrite):
                return 1
        elif args.command == "rotate-master-key":
            _offline(ctx, "rotate-master-key")
            rotate_master_key(ctx, args.new_key_file)
        elif args.command == "maintenance-unlock":
            maintenance_unlock(ctx)
        else:
            list_users(ctx)
    except (CliError, ConfigError, MasterKeyError, backups.BackupError) as exc:
        # None of these messages holds a secret: ConfigError and MasterKeyError name the
        # variable or file, never its value; BackupError never quotes the file's content.
        console.err(f"error: {exc}")
        return 1
    except (KeyboardInterrupt, EOFError):
        console.err("cancelled; nothing was changed")
        return 1
    except (UnicodeError, OSError):
        # Not the exception text: a decode error quotes the offending byte.
        console.err("error: reading input or writing output failed")
        return 1
    except SQLAlchemyError:
        # Not the exception text: it can include the URL or row values.
        console.err("error: the database refused the change; nothing was changed")
        return 1
    finally:
        # The lock is released whatever happened (success, error, Ctrl-C), before the
        # engine goes. Only a killed process leaves it behind.
        if ctx is not None:
            _release(ctx)
        if engine is not None:
            engine.dispose()
    return 0
