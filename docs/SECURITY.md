# Security

This file collects Vantage's security rules. The hard rules are in `AGENTS.md`.

## Reporting a vulnerability

Please report security problems privately, never in a public issue, discussion or pull
request.

1. Open the repository's **Security** tab and choose **Report a vulnerability**
   ([direct link](https://github.com/levi-xy/vantage/security/advisories/new)). This uses
   GitHub's private vulnerability reporting: only you and the maintainers can see the report.
2. Describe the problem, the affected version (image tag) and how to reproduce it. A proof of
   concept helps, but keep it to what's needed to show the problem.
3. Don't include real IP addresses, hostnames, credentials or other data from your network;
   use placeholders such as `192.0.2.10` or `example-token`.

What to expect: Vantage is maintained by one person in their spare time, so there is no fixed
response time, but security reports come before other work. You'll get an answer in the
report's thread, a fix in a new release, and credit in the advisory if you want it. Please
give a reasonable time for a fix before you publish details.

In scope: the backend, the frontend, the published images and the deploy files in this
repository. Out of scope: weaknesses that need an attacker who already controls the Docker
host or the Vantage admin account, and the accepted risks listed under
[Accepted risks](#accepted-risks).

## Threat model

Vantage is a self-hosted, read-only dashboard for a household or a small team. It runs
as a Docker Compose stack (frontend nginx, backend, Prometheus) on one host and reads
devices on private networks.

**Assets**, most valuable first:

- **Device credentials** (API tokens, passwords, SNMP communities and keys) and the
  **Telegram bot token**: encrypted at rest with the master key, write-only in the API.
- **The master key** (`deploy/secrets/master.key`): decrypts every stored credential.
- **Admin accounts and sessions**: an admin can add devices, which makes the backend
  connect to internal addresses (within the network guard's policy).
- **The Prometheus token**: lets its holder read `/sd/targets` and `/metrics`. In the
  lite install it is also held by your own Prometheus ([below](#lite-install-your-own-prometheus)).
- **Inventory and metrics** include device names, addresses, ports and traffic.
  Logged-in users can read these data. [External API](EXTERNAL-API.md) clients
  can read a subset with an installation-wide scoped bearer token. Treat device,
  site and rule names as visible to clients with the corresponding scope.
- **External API tokens** grant read access until expiry or revocation. The
  admin browser generates each token with Web Crypto. Only its SHA-256 digest
  is stored for verification. Use HTTPS, exclude Authorization headers and
  request bodies from proxy logs, and revoke exposed tokens immediately.
  The Vantage CLI excludes tokens from backups and clears them on restore.
  Native database backups need separate precautions (see below).
- **Availability** of the dashboard and of alerting.

**Attackers** considered:

- **Someone on the network** who can reach the dashboard port but has no account:
  password guessing, session theft over plain HTTP, request forgery, and racing the
  owner to create the first admin on a fresh install.
- **A web page an admin visits**: cross-site requests, cross-site WebSocket hijacking,
  DNS rebinding.
- **A logged-in viewer** trying to become admin, read secrets, or slow the backend down
  for everyone.
- **A compromised or hostile device or exporter**: oversized or malformed answers,
  redirects, slow responses.
- **A compromised admin account**: limited to what an admin can do through the API; it
  must not yield stored secrets, connections outside the guard's policy, or code
  execution.

Out of scope: anyone with a shell on the Docker host or in its `docker` group (they can
read the master key and the database), a malicious image or upstream dependency, and
physical access.

**Trust boundaries:**

1. **Browser → frontend nginx → backend.** Everything from the browser is untrusted.
   Only the frontend port is published; the backend and Prometheus aren't. By default it
   listens on every address of the host (`VANTAGE_BIND_ADDRESS=0.0.0.0`), so the LAN can
   reach it; set one address to limit it to that network. Never expose it to the internet.
2. **Backend → devices and cloud APIs.** Every outbound connection goes through
   `net_guard` (below); device answers are untrusted input.
3. **Prometheus → exporters.** Prometheus connects on its own, outside `net_guard`:
   `/sd/targets` hands it only targets the guard accepts, and the scrape job carries
   size limits.
4. **Backend ↔ Prometheus.** Prometheus reads `/sd/targets` and `/metrics` with the
   Prometheus token; the backend queries Prometheus on the compose network only. In the
   lite install both cross the network instead: your Prometheus reads the two paths
   through the frontend's HTTPS port, and the backend queries it at
   `VANTAGE_PROMETHEUS_URL` ([below](#lite-install-your-own-prometheus)).
5. **Host shell → containers.** The admin CLI trusts anyone who can run
   `docker compose exec`.

## Controls in short

- **First-run setup:** the first admin can only be created with a one-time setup code
  printed on the server (below).
- **Authentication:** Argon2id password hashes; sessions are random tokens in an
  httpOnly, `SameSite=Strict`, `Secure` (by default) cookie, stored only as a SHA-256
  hash, with an absolute and an idle timeout; per-user and per-client login limits.
- **Authorisation** uses `admin` and `viewer` roles for session routes. The last
  admin cannot be removed. Only admins manage external tokens. Each external
  GET requires its own bearer scope, even if a session cookie is present.
- **Request forgery:** a CSRF token on every state-changing request, cross-site writes
  refused by `Sec-Fetch-Site`, the WebSocket's `Origin` must match `Host`, and the
  optional `VANTAGE_PUBLIC_HOSTS` allowlist refuses API requests for unknown host names
  (DNS rebinding).
- **Secrets:** AES-GCM under the master key, bound to their row, never in a response,
  log line, error message or audit entry.
- **Outbound connections:** the SSRF guard: public addresses denied unless declared, no
  automatic redirects, fixed timeouts.
- **Resource limits:** the query budget and concurrency caps, WebSocket caps, bounded
  queues, Prometheus scrape limits.
- **Transport:** HTTPS by default (self-signed unless you bring a certificate).
- **Containers:** non-root users, every capability dropped, `no-new-privileges`,
  read-only root filesystems, secrets as files with tight modes.
- **Audit:** every change, login and lockout is in `audit_log`, secrets redacted.

## Audit redaction rules

Every create, update and delete writes an `audit_log` row through
`backend/app/core/audit.py`. Secret values never reach that table. Before an entry is
stored, every secret field in `changes` is replaced with the literal `"<changed>"`.

A field is treated as secret, at any nesting depth, when any of these hold:

- **Name heuristic.** The key is normalised to lowercase letters and digits only, so
  `API-Key`, `apiKey` and `api_key` all become `apikey`. The key is secret if the
  normalised form contains any of: `secret`, `token`, `password`, `passwd`,
  `passphrase`, `community`, `key`, `psk`, `authorization`, `credential`. This is broad
  on purpose. A harmless name like `keyboard_layout` is redacted too, because
  over-redaction is the safe direction.
- **Schema.** The key is a `SecretStr` or `SecretBytes` field of the Pydantic schema the
  caller passes, such as an integration's `config_schema`. Optional fields, aliases and
  nested models are included.
- **Explicit list.** The caller lists the key in `secret_keys`.
- **Value type.** The value is a `SecretStr` or `SecretBytes`, or raw bytes such as an
  encrypted blob, whatever its key.

Further rules:

- **Present secret keys.** A secret key that is present is always `"<changed>"`, even
  when its value is `None` or empty. For updates, the old and new values collapse into a
  single `"<changed>"`.
- **Omitted keys.** An omitted key is not recorded at all. On PATCH, an omitted secret
  means "unchanged", so callers pass only the fields that were actually sent.
- **Keys.** Keys must be strings. Bytes keys are decoded first. Any other key type is
  refused, because turning it into a string could get it past the name checks.
- **Values.** Values of unknown types are refused rather than stored as text, because an
  object's text form could contain a secret.
- **Fail closed.** Changes to `instance` and `channel` targets must come with the schema
  that marks their secret fields. If no schema is given, `record()` raises.
- **Logins.** Successful logins and logouts are audited, with no secret data. Failed
  logins that reached the password check are audited as `login_failed`. The username is
  stored only when it matches an existing user (`target_id` is then that user's id).
  Otherwise it is recorded as `"<unknown>"`, because the typed text is
  attacker-controlled and is sometimes a password. The submitted password is never
  passed in.
- **Locked-out logins.** A login refused with 429 because the account is locked (its
  `login_failures` window is full) is audited as `login_failed` with the user as target
  and `changes` = `{"username": <stored username>, "locked": true}`, whether the password
  was right or wrong, so an admin can see that someone kept trying. The submitted
  username is never stored: a case variant such as `ADMIN` is recorded as the account it
  counted on. To keep a spray from filling the table, at most one such entry is written
  per account per minute (plain `login_failed` entries don't suppress it). This is best
  effort: parallel requests may each write one. Refusals by the per-client limit, and
  for usernames that match no user, are not recorded.
- **Tests.** `backend/tests/test_audit.py` sends known secret values through every
  audited flow. It then scans the raw `audit_log` rows and the `GET /api/v1/audit`
  response to prove none of the values appear.

## Client address and trusted proxies

The login rate limit counts failures per username (5 per 15 minutes) and per client
address (50 per 15 minutes). An IPv6 client counts as its whole /64, since one host
usually controls a /64 and could otherwise rotate addresses for fresh budgets.

**Per-user counts for existing accounts are in the database** (`login_failures`, one
row per failed attempt: a user id and a time, nothing else). The limit is a sliding
15-minute window over those rows. There is no cap on how many accounts are tracked, so
no spray of other usernames can push an account's count out, and lockouts survive a
restart. Each attempt's row is committed before the password check, so parallel
guesses can't get past the limit; a refused attempt (429) deletes its own row, and rows
that left the window are pruned on the user's next attempt. A username that differs
from an account's only in case counts on that account (login still compares names
exactly), so case variants behave the same for existing and unknown names. A successful
login clears the user's rows.

Usernames that match no account, and client addresses, are counted in memory. The
in-memory limiter tracks at most 10,000 keys. When it is full it drops expired keys,
then keys still under their limit with the most attempts left (limit minus recent
failures; least recently used first among equals), 5% of the table per scan. It never
drops a key that is locked out. If too few keys can be dropped, new login attempts are
refused with 429 (fail closed) until the first lockout ends, at most 15 minutes. That
result is cached, so refused attempts don't rescan the table. Already logged-in sessions
are not affected. A large enough spray (about 38,000 attempts from about 760 addresses
in simulation) can still push out a near-limit key here, but those are only junk
usernames and client addresses: a real account's count is not in this table.

The in-memory limiter is cleared by **restarting the backend**; database lockouts are
not. A legitimately locked-out user gets back in right away with
`docker compose exec backend python -m app.cli unlock <username>` (see the admin CLI
below). Being caught by the per-address limit or the fail-closed state needs
`docker compose restart backend`. Anyone who can do either already has shell access to
the host, so this gives nothing to a network attacker.

On a LAN reached over IPv6, every host in one /64 shares one per-client budget, the
same way hosts behind one NAT address share one on IPv4.

The client address comes from one helper,
`backend/app/core/client_address.py` (used through `get_client_address` in
`backend/app/api/deps.py`), so everything that needs it agrees:

- **Trust is decided by the TCP peer only.** If the direct peer's address is in
  `VANTAGE_TRUSTED_PROXIES`, the client address is read from the `X-Real-IP` header.
  Otherwise the peer address is used and every forwarding header is ignored. Nothing a
  client puts in a header can make the backend trust it.
- **One header, overwritten by the proxy.** Only `X-Real-IP` is read. The bundled nginx
  sets it with `proxy_set_header X-Real-IP $remote_addr;`, which replaces any value the
  client sent.
- **`X-Forwarded-For` only behind a listed upstream proxy.** An admin can list their own
  reverse proxy in front of Vantage in Settings → Network. Only when the address found
  above is one of them is the single `X-Forwarded-For` header read, from the right:
  entries that are listed proxies are skipped, and the first other one is the client.
  Entries further left were written by the client and are never reached. A missing or
  repeated header, an entry that isn't an address, or nothing but listed proxies keeps
  the proxy's address. Ranges wider than /16 (IPv4) or /48 (IPv6) can't be saved: a
  client inside a listed range that reaches nginx directly could name its own address,
  so list the proxy's exact address. The proxy must append its own peer to the header;
  one that passes the client's header on unchanged lets the client pick its address.
  Never list an address that every client appears as, such as the Docker network's
  gateway when Docker's userland proxy forwards the port. With nothing listed, the header
  is never read.
- **Bad values fall back.** A missing header, a header sent more than once, or a value
  that is not an IP address means the peer address is used.
- **One spelling per client.** IPv4-mapped IPv6 (`::ffff:192.0.2.1`) is treated as
  IPv4 and IPv6 zone suffixes are dropped, both for the trust check and the limiter key.
- **Default: trust nobody.** Unset or empty, the client address is always the peer.
  Invalid entries (not a CIDR, host bits set) stop the backend at startup.
- **uvicorn's own proxy handling is off** (`--no-proxy-headers` in the backend image),
  so the peer address the app sees is the real TCP peer.

`deploy/docker-compose.yml` pins the compose network to `192.168.255.240/28` with the
gateway at `192.168.255.241`, gives the frontend (nginx) the fixed address
`192.168.255.242`, hands out every other container's address from `192.168.255.248/29`,
and sets `VANTAGE_TRUSTED_PROXIES=192.168.255.242/32`. Only nginx can therefore name the
client. The gateway is pinned because Docker versions differ when it is left out
(Docker 29.1 picked `192.168.255.248`, from inside `ip_range`), so the address
host-loopback clients appear to come from would depend on the Docker version.

Why this range: a fixed subnet can clash with a network the host already uses. Docker's
own compose examples use `172.16.238.0/24`, and the low `172.16.0.0/12` and `10.0.0.0/8`
ranges are common on corporate LANs and VPNs. `192.168.255.240/28` is a small block at
the very top of `192.168.0.0/16`, where home routers rarely put their LANs, and Docker
only reaches that part of its default pools after about 30 other networks. If it still
clashes, `docker compose up` fails with "Pool overlaps with other one on this address
space", or the backend can't reach devices in that range. To fix it, pick another
unused /28 and change these together in `deploy/docker-compose.yml`: the network's
`subnet` and `ip_range` (the upper half of the subnet), its `gateway` (the first usable
address of the subnet), the frontend's `ipv4_address` (another address in the lower
half), and the `VANTAGE_TRUSTED_PROXIES` default (that address as a /32).

Changing the network of an existing install: run `docker compose down`, then
`docker compose up -d` (volumes, and so the data, are kept). A plain `docker compose up -d`
replaces the network but reconnects the running containers without the frontend's fixed
address: nginx then keeps restarting with "host not found in upstream". The same applies
once to installs created before the gateway was pinned. If that already happened,
`docker compose up -d --force-recreate` fixes it.

Limits:

- If you put another reverse proxy in front of the bundled nginx and don't list it in
  Settings → Network, nginx's `$remote_addr` is that proxy, so all clients share one
  per-client budget (the per-username limit still applies).
- With `VANTAGE_BIND_ADDRESS=127.0.0.1`, everything reaching the dashboard
  through the host's loopback (a browser on the host, an SSH tunnel, or an HTTPS reverse
  proxy running on the host) arrives through Docker's userland proxy and appears to
  come from the network gateway (`192.168.255.241`). All of those clients share one
  per-client budget. The same can happen for connections over IPv6. The per-username
  limit still applies to each account.
- Never list a range that ordinary clients can reach the backend from: a trusted peer
  can claim any client address.

## First-run setup

Until the first admin exists, `POST /api/v1/setup` is the one request that creates an
account without logging in, so it must not belong to whoever reaches the page first.
It needs a one-time **setup code** that only someone with a shell on the server can get:

```bash
docker compose exec backend python -m app.cli setup-code
```

`setup.sh` runs this after the stack is up and prints the code next to the address
(the one exception to "`setup.sh` never prints a secret"). The standalone compose install
(`deploy/compose.standalone.yml`) never makes a code by itself: the admin runs the
command in the backend container's console, so the code stays out of the container
logs that stack managers keep and show.

- **One-time, one code.** A code is 16 characters from a 31-character alphabet without
  look-alikes (about 79 bits), shown as `ABCD-EFGH-JKMN-PQRS`. Each run replaces the
  previous code. A successful setup deletes it in the same transaction that creates the
  admin; once any user exists the command stores nothing and setup answers 409 as before.
- **Only a hash is stored.** The `settings` row `setup_code` holds the code's SHA-256
  and `created_at`. It is runtime state: left out of backups and not restored, like
  the maintenance lock. Typed variants (lower case, without dashes) are accepted; the
  comparison is constant-time.
- **Refusals.** A missing or wrong code, or no code stored at all, answers 403
  `{"detail", "reason": "setup_code_invalid"}` and creates nothing. Wrong codes count on
  the per-client login limit (50 per 15 minutes, then 429), which on top of the code's
  size makes guessing hopeless.
- **Never echoed.** The code is printed only by the CLI (and `setup.sh`); it is not in
  any response, log line or audit entry. The CLI's audit entry is a `create` on
  `setup_code` with `actor_type` `cli` and no value.

## Recovering a lost admin password

Setup only works while no users exist, so a lost password is recovered with the admin
CLI, run on the server from the `deploy/` directory:

```bash
docker compose exec backend python -m app.cli reset-password <username>
```

It asks for the new password twice, at a hidden prompt, sets it, and ends **all** of
that user's sessions, so every browser still logged in as them is logged out on its
next request. The same CLI has:

```bash
docker compose exec backend python -m app.cli create-user <username> --role admin
docker compose exec backend python -m app.cli list-users
docker compose exec backend python -m app.cli unlock <username>
```

`list-users` shows id, username, role, created and last-login times, never hashes.

- **No login needed.** Shell access to the host is the trust boundary: anyone who can
  run `docker compose exec` can already read the database and the master key.
- **Passwords never on the command line.** There is no password argument or
  environment variable, since both end up in shell history or process listings. For
  scripts, `--password-stdin` reads one line from stdin instead (use
  `docker compose exec -T` so stdin is piped). The CLI refuses rather than read a
  password with echo on: `--password-stdin` on a terminal, or a prompt without one.
- **A reset beats a racing login.** Login only writes its session if the user's hash
  is still the one it just verified (a conditional update of the user row). A login
  that checked the old password while a reset was committing gets 401, and a password
  rehash on login can never overwrite the new hash. A login that committed first has
  its session deleted by the reset.
- **Same rules as setup and login.** Usernames match the setup wizard's pattern and are
  stored as typed; login compares them exactly, so `reset-password` does too.
  `create-user` refuses a name that differs from an existing one only in case, since
  a failed login with either counts on the existing account. It warns when no admin exists afterwards,
  since browser setup is then closed. Passwords are 12 to 1024 characters and are
  hashed with the same Argon2 parameters as login.
- **Audited.** A reset or an unlock is an `update` on the user (with
  `changes.failed_logins_cleared`, a count), a new user a `create`. The entry's
  `actor_type` is `cli` and its `user_id` is empty (`changes.source` is `"cli"` too,
  as in entries from before `actor_type` existed). The password is recorded only
  as `"<changed>"`; neither it nor its hash reaches the table, the output or any log.
  Error messages don't repeat what was typed (an unknown username, an unknown
  argument), because a mistyped command may hold a password.
- **What it loads.** The app's settings, database and audit writer. The user commands
  and `backup` don't load the master key, so a broken key file doesn't block recovery;
  only `restore` and `rotate-master-key` (below) need it.
  It never starts the web server, the poll scheduler or the collector, and never
  creates or migrates a database: it stops if the SQLite file or the tables are
  missing (the backend applies migrations when it starts).
- **Login lockouts.** `unlock <username>` clears the user's failed-login count, and so
  does `reset-password` (failures counted against the old password say nothing about
  the new one). Neither can clear the per-address limit, which is in the backend's
  memory: if logins from one address are still refused, `docker compose restart
  backend` clears it (see above).

## Backup, restore and master-key rotation

Run from `deploy/`. `-T` matters: it pipes stdin/stdout instead of a terminal.

```bash
# Backup: one gzip-compressed JSON file of every table.
docker compose exec -T backend python -m app.cli backup - > vantage-backup.json.gz
# or inside the data volume: ... python -m app.cli backup /data/backups/vantage.json.gz

# Restore, with the backend stopped, into an empty database (one that was started once,
# so the tables exist), then start the backend again.
docker compose stop backend
docker compose run --rm -T backend python -m app.cli restore - < vantage-backup.json.gz
docker compose up -d backend

# Rotate the master key, with the backend stopped.
openssl rand -base64 32 > secrets/master.key.new
docker compose stop backend
docker compose run --rm -T backend python -m app.cli rotate-master-key --new-key-file - \
    < secrets/master.key.new
mv secrets/master.key secrets/master.key.old && mv secrets/master.key.new secrets/master.key
docker compose up -d --force-recreate backend
```

Backup runs while Vantage runs. **Restore and rotation are offline**: they refuse to run
while the backend runs, and the backend doesn't start while one of them runs (see
"Maintenance lock" below). `docker compose run --rm` starts a one-off container from the
backend image with the command given, so the backend itself stays stopped.

- **The master key is never in a backup.** Stored credentials stay encrypted in the file,
  so a backup without its key is useless for them. Back up `deploy/secrets/master.key`
  separately and keep it apart from the backup files; the CLI prints this reminder
  after every backup. The file still holds password hashes and the audit log: treat
  it as sensitive. A backup written to a path is created with mode `0600` and never
  overwrites an existing file; `backup -` refuses to write to a terminal.
- **Restore is one transaction and doesn't clobber.** It needs the backend stopped (see
  "Maintenance lock"). It refuses a database that holds any row unless `--overwrite` is
  given (which deletes everything first). It parses the
  file strictly (only JSON, exactly Vantage's tables and columns, every value
  type-checked, enum columns limited to their allowed values, 1 GiB uncompressed cap)
  and only restores a backup from the same schema revision. A backup from an older
  version is refused in v0.1: restore it with the Vantage version that made it, then
  upgrade. It reports how many stored secrets decrypt with the server's key,
  and exits 1 (data restored) if some don't. A restored database carries its own key
  check value (see "Master key mismatch"), checked against the server's key: a backup
  whose secrets are on more than one key is refused (nothing changes); one made
  consistently with another key is restored, and the backend stays in key_mismatch mode
  until it runs with that key. Restore is audited (`target_type`
  `database`, `actor_type` `cli`). **CLI restore skips login sessions** (a session
  revoked after the backup, or a stolen cookie, would come back): everyone logs in again
  after a restore. The audit entry records how many were skipped. External API
  tokens are excluded from CLI backups and cleared by CLI restore. Reissue them for clients.
- **Rotation is all or nothing.** `rotate-master-key` needs the current key (the one the
  backend runs with) and the new one. In one transaction, with the database locked
  against writes, it decrypts every `instances.secrets` and `channels.secrets` blob with
  the current key, re-encrypts it with the new one and reads everything back with the
  new key before committing. The key check value moves to the new key in the same
  transaction, so a backend still running on the old key goes into key_mismatch mode
  instead of failing on every secret. If any blob doesn't decrypt, nothing changes. It refuses
  to run if a table gains a binary column it doesn't know about. One audit entry
  (`target_type` `master_key`, `actor_type` `cli`) records only the per-table counts.
  Stop the backend first (`docker compose stop backend`; the command refuses while it
  runs) and run the command with `docker compose run --rm`, so nothing is written with
  the old key in between; then
  swap the key file (give the new one the same owner and mode as `master.key`) and
  start the backend. Keep the old
  key as long as you keep backups made before the rotation.
- **Keys and secrets are never printed**, logged or audited, and error messages never
  quote the backup's content.
- **Postgres.** The commands work on Postgres too (backup in a repeatable-read snapshot,
  restore and rotation under table locks, id sequences reset after a restore). For
  native backups, keep the master key separately.
- **Native database restores can revive revoked access.** A full `pg_dump`,
  SQLite copy or volume snapshot includes token hashes and login sessions.
  Restoring an older copy can make a revoked, unexpired token or session valid
  again. With PostgreSQL, use `pg_dump --exclude-table-data=api_tokens --exclude-table-data=sessions`
  and restore into an empty database. For a full native restore, keep the
  backend stopped and clear the rows in `api_tokens` (revision 0016 onward)
  and `sessions` in the restored database before restarting. Keep the table
  definitions. Issue fresh tokens and have users sign in again.

### Maintenance lock

Restore and master-key rotation must never run next to a live backend: the backend would
keep polling and writing with the old data or the old key in between. Two `settings`
rows enforce that (both runtime state: a backup leaves them out, a restore keeps them):

- **`maintenance_lock`** `{operation, started_at, host, pid, token}`. `restore` and
  `rotate-master-key` take it with a plain INSERT, which fails while the row exists, so
  only one command holds it at a time. A second one is refused with the holder's
  operation, start time, host and pid. The command releases it when its transaction has
  ended, whether it succeeded or failed (also on Ctrl-C).
- **`backend_heartbeat`** `{state, at, host, pid, token}`. The backend rewrites it every
  10 seconds and then reads the lock; a clean shutdown (`docker compose stop`) deletes
  it, so a command can run at once afterwards. The compose file gives the backend 20
  seconds to shut down (`stop_grace_period`) before Docker kills it; a backend killed
  before it got there leaves a heartbeat that blocks the commands for up to 30 seconds.

After taking the lock the command reads the heartbeat. One younger than 30 seconds means
the backend runs: the command releases the lock and refuses ("stop it first"), with
nothing changed. There is no `--force`. Each side commits its own row before reading the
other's, so a backend starting at the same moment as a command never lets both go on.
A backend killed without a clean shutdown leaves a heartbeat that goes stale after 30
seconds; wait that long.

**The startup gate.** The backend container's first step, before the migrations, is
`python -m app.cli startup-gate`. It writes the heartbeat (`starting`), then reads the
lock. With a lock present it logs

```
maintenance in progress: restore since 2026-11-02T10:00:00+00:00 (<host>, pid 7). Start
Vantage again when it finishes, or run app.cli maintenance-unlock if it was interrupted
```

and exits 1: nothing is migrated or started. Docker's restart policy (`unless-stopped`)
retries with a growing delay (up to a minute), so a backend that was started by mistake,
or by a host reboot, during a restore comes up by itself once the lock is gone. A
database without tables (a fresh install) passes.

Known gap: the gate's `starting` heartbeat goes stale after 30 seconds, and the backend
writes its own only once the migrations are done and it has started. If an upgrade's
migrations take longer than that, a command started in that window isn't refused. The
backend then sees its lock on its first heartbeat and goes into maintenance mode, and
the database's own locks keep the two from writing at the same time, but don't start a
restore or rotation while an upgrade is still migrating.

**Maintenance mode.** If a lock appears while the backend runs (for example a command
started while the backend was hung, so its heartbeat looked stale), the backend notices
on its next heartbeat (within 10 seconds) and:

- pauses polling, live rates, alert evaluation and notification delivery, and skips the
  master-key check (it would write the check value, a system alert and its messages);
  the first check after maintenance runs before anything resumes;
- refuses every state-changing API request with
  `503 {"detail": "<short message>", "reason": "maintenance"}`, nothing written; reads,
  login, logout and PromQL queries keep working;
- answers `/healthz` with `503 {"reason": "maintenance"}`, first in its order.

The first heartbeat without a lock resumes everything.

**A stuck lock.** A command that was killed (`kill -9`, the container removed, the host
lost power) can't release its lock, and the lock never expires on its own: the backend
then refuses to start, and its log shows the message above. Its transaction was rolled
back by the database, so nothing half-done is left. Make sure the command really is gone
(`docker compose ps -a`, `docker ps`), then remove the lock:

```bash
docker compose run --rm backend python -m app.cli maintenance-unlock
# Removed the maintenance lock held by restore since ... (<host>, pid 7).
docker compose up -d backend
```

`maintenance-unlock` prints which command held the lock and records an audit entry
(`target_type` `maintenance_lock`, `actor_type` `cli`). Run the interrupted command again
if it didn't finish.

### Master key mismatch (`key_mismatch`)

The database holds a key check value: a `settings` row `key_check` with a fixed, known
value encrypted with the master key under its own context, so no other blob can stand
in for it. The backend decrypts it at startup and every 15 seconds. When that fails, the
key in `deploy/secrets/master.key` (or `VANTAGE_MASTER_KEY`) isn't the one the stored
device and channel credentials were encrypted with: the key file was replaced, lost, or
belongs to another installation, or a backup was restored with a different key.

The backend then runs in **key_mismatch mode** instead of refusing to start, so you can
still log in and see what's wrong:

- reads, logins and the UI keep working; a banner on every page says the master key
  doesn't match;
- polling, live rates and notification delivery stop (queued messages wait; they are
  sent once the key matches);
- every secret write (an instance or channel created or edited with credentials) is
  refused with `503 {"detail": "<short message>", "reason": "key_mismatch"}` and nothing
  is written; it is checked again inside each write's own transaction, so a database can
  never hold secrets under two keys;
- `/healthz` answers `503 {"reason": "key_mismatch"}` (first in its order), so an
  external monitor sees it even though no channel can send;
- the log repeats an ERROR line every 5 minutes, with per-table counts of the blobs that
  decrypt (never values);
- a system alert "Master key mismatch" is stored; its messages are recorded `failed`
  with `error_kind` `credentials_unreadable` (the channel credentials can't be decrypted
  either), never silently dropped. Once the alert resolves, its RESOLVED message stands
  in for them: they no longer count for `notifications_stuck` or the delivery banner.

On an upgrade from a version without the check value, it is created when every stored
secret decrypts with the current key (or none is stored). If none decrypt, the mode is
`wrong_key`; if only some do, `mixed_key` (the log names the per-table counts).

**To fix it**, put the right key back and restart: copy the key that belongs to this
database to `deploy/secrets/master.key` (same owner and mode as before) and run
`docker compose up -d --force-recreate backend`. The next check passes, the system alert
resolves and polling resumes. If the right key is lost, the stored credentials can't be
recovered: restore a backup together with its key, or **delete the affected devices and
channels** (deleting needs no key) and re-add them. Once no stored secret is left, the
next check (within 15 s) seals the check value again with the running key (logged at
WARNING), the mode ends, and the devices and channels can be re-added with their
credentials. The same applies to a `mixed_key` database: delete the devices and channels
whose credentials don't decrypt, or run with the key most of them were written with and
re-enter the rest. A restore of a backup holding no secrets takes the server's key the
same way.

## User management

Admins manage users in the UI (`/api/v1/users`); every user can change their own
password (`POST /api/v1/me/password`). The CLI above and the API share the same rules
(`backend/app/core/users.py`):

- **Passwords are write-only.** No response carries a password or its hash, and audit
  entries record only `"password": "<changed>"`.
- **Duplicate usernames are refused ignoring case**, by the same check as
  `create-user`. Usernames are stored as typed and compared exactly at login; the
  case-insensitive check is application code shared by the CLI and the API (there is
  no case-insensitive index). Only a real duplicate is reported as "already exists";
  any other database error is reported as an error.
- **A reset ends sessions.** An admin resetting a user's password ends all of that
  user's sessions and clears their failed logins. It writes the user row before it
  deletes sessions, like the CLI, so a racing login either fails or loses its session.
  Changing your own password follows the same order.
- **Changing your own password** needs the current one and ends your other sessions
  (this one stays). A wrong current password counts as a failed login on your
  account, so a stolen session can't guess it faster than the login form allows. The
  flip side: someone holding a stolen session can lock the account's password login
  this way. That's no new exposure, since anyone can already lock it with failed logins.
- **There is always an admin.** The last admin can't be demoted or deleted (409). The
  check runs after the change, in the same transaction, with the admin rows locked
  (Postgres), so two admins demoting each other at once can't leave none. An admin
  can't delete their own account; another admin has to.
- **A role change takes effect on the user's next request**; their sessions stay.
- **Audited.** Create, role change, reset, own password change and delete are each an
  entry with `actor_type` `user` and the acting admin (or user) as `user_id`. A failed
  login is a `user` entry with an empty `user_id` (nobody is logged in), and entries
  keep their place with an empty `user_id` once the acting user is deleted.

## Network guard

Every outbound connection to a device or cloud API goes through the SSRF guard in
`backend/app/core/net_guard.py` (Contract 5 in `AGENTS.md`). In short:

- A hostname is resolved once, every answer is checked, and the connection goes to
  the checked address, so DNS rebinding can't redirect it.
- Allowed by default: RFC 1918, RFC 6598 (CGNAT) and IPv6 ULA (`fc00::/7`), plus
  extra CIDRs an admin configures.
- Always denied: loopback, link-local, `0.0.0.0/8`, multicast, `240.0.0.0/4`,
  `fec0::/10`, `::/96`, cloud metadata addresses (`169.254.169.254`, `fd00:ec2::254`,
  `100.100.100.200`, `168.63.129.16`) and the Vantage host's own addresses.
  IPv4-mapped, NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`) and 6to4 forms of denied
  addresses are denied too.
- The public internet is reachable only for an integration's declared cloud hosts,
  over HTTPS with certificate verification, and a cloud host must resolve to public
  addresses only. For cloud hosts, NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`), 6to4
  (`2002::/16`) and `192.0.0.0/24` addresses are never treated as public, because a
  translated address can carry a private IPv4 address.
- Redirects are not followed automatically; timeouts are connect 5 s, total 15 s.
- ICMP ping goes through the same guard (`GuardedPingClient`): the host is resolved
  once, every answer is checked, and only the checked address is pinged. A declared
  cloud host is never pinged, so ping reaches allowed private ranges only. At most 10
  echo requests per run, at least 0.2 s apart, and every run ends within 15 s; DNS
  gets at most 5 s of that. The client uses unprivileged ICMP datagram sockets,
  connected to the checked address and without `SO_BROADCAST` (so the kernel refuses
  a broadcast address it knows about). A reply counts only if it comes from the
  checked address and echoes the run's random nonce and the expected sequence number.
  Integration code never opens sockets. The compose files set the
  `net.ipv4.ping_group_range` sysctl to `0 65535` on the backend
  container (its own network namespace only), so the backend keeps running as a
  non-root user with every capability dropped, `NET_RAW` included. The range covers
  the backend's fixed group (10001, `backend/Dockerfile`) and stays inside the group IDs
  an unprivileged LXC maps (0 to 65535), which refuses a wider range.
- **Network scan** (`POST /discovery/scan`, Add device): an admin can ping every
  address of an IPv4 range once, at most a /24, by hand only. Each address goes through
  the same guard and ping client, so refused addresses get no packet; at most 32 pings
  run at once and the scan ends within 30 s; one scan at a time. Hosts that answer get
  a reverse DNS lookup (through the system resolver, like any name resolution) and
  nothing else: no port probes, no SNMP with guessed communities. Results aren't
  stored; the audit entry holds the range and the number found, never the addresses.
  A sweep can trip a firewall's intrusion detection.
- **Reachability check:** after a failed poll cycle (or, for a scraped device, while
  Prometheus' `up` for one of its targets is 0, read once a minute through the scoped
  query client), the backend pings the device's first configured host through the same
  guard and ping client (at most 2 echo requests, 4 s). A host the guard refuses is not
  pinged; nothing else is sent, and only hosts an admin already configured are ever
  pinged.

### Known limitation: the Docker host's LAN address

"The Vantage host's own addresses" are discovered from inside the process: the
addresses the hostname resolves to and the source address of the default route.
When Vantage runs in Docker, that is the **container's** address. The Docker host's
own LAN address (and the bridge gateway, e.g. `172.17.0.1`) are ordinary private
addresses from the container's point of view and are **not** denied automatically.
An admin who adds a device pointing at the Docker host can therefore reach services
listening on it. If that matters in your setup, bind host services to addresses the
container can't reach, or firewall the Docker bridge.

The same applies to ICMP ping: a ping check can target the Docker host's LAN address
or the bridge gateway (an address in `172.16.0.0/12`, such as `172.17.0.1`). The harm
is low, since an echo reply only shows that the address is up and how long the round
trip took, and carries no data from the host, but it does let an admin confirm those
addresses exist.

## Query proxy

Cards read metrics through `POST /api/v1/query` (any logged-in user, CSRF checked);
the browser never talks to Prometheus, which has no published port.

The backend reaches the bundled Prometheus at `VANTAGE_PROMETHEUS_URL` (default
`http://prometheus:9090`, the compose network) through `net_guard` with the default
policy, like every outbound connection. The compose network is RFC 1918, so the guard
allows it; a URL the guard refuses (loopback, for example) makes every query answer 503
`metrics backend refused by the network guard`, and the guard's reason is logged. Running
the backend outside Compose, the default name `prometheus` doesn't resolve: point
`VANTAGE_PROMETHEUS_URL` at a private (RFC 1918) address of your Prometheus, never
`localhost`. When the probe fails, the "Prometheus is unreachable" banner names the cause
from a fixed list (name not found, address refused by the guard, connection refused,
timeout, server error, connection failed) and how to fix it; the address itself never
reaches the browser. On
top of the guard, the URL comes only from server config (an `http`/`https` URL without
credentials, checked at startup), the API paths are fixed, a request supplies only the
PromQL text and numbers (sent as form fields), redirects aren't followed and proxy
environment variables are ignored.

**Install scope.** Every PromQL query Vantage sends (cards, maps, About, alert rules and
their witness and probe queries, the self-check, the startup seed) goes through
`PrometheusClient.query`, which first rewrites it (`backend/app/query/scope.py`) so that
**every vector selector** carries `vantage_install` matching this install's id (the
`settings` row `install_id`, made once). Every series Vantage exposes (`/metrics`,
`/sd/targets`) carries the label, so one Prometheus can hold several installs, or other
data, and Vantage reads only its own. In the bundled Prometheus the matcher also accepts
series without the label (`vantage_install=~"<id>|"`), so history stored before the label
existed stays visible; with `VANTAGE_PROMETHEUS_MODE=external` the match is exact. Unset,
the mode is `bundled` only when `VANTAGE_PROMETHEUS_URL` is unset or the bundled default
(`http://prometheus:9090`); any other URL is `external`, so pointing Vantage at a shared
Prometheus never falls back to the tolerant matcher by accident. `info()` is refused: it
joins `target_info` series no selector names, which the rewriter can't scope. A
`vantage_install` matcher in a query is replaced, never kept: a query can't widen its
scope. The rewriter **fails closed**: a query it can't place with confidence (unknown
characters, a quoted label name, an expression inside `[...]`, a `by` after a non-aggregation)
is refused with 400 `query not supported` and never sent. The label is left out of alert
fingerprints, so alerts opened before it existed keep their identity.

Budget (constants in `backend/app/query/proxy.py`); a query over it gets a 4xx with a
short message and never reaches Prometheus:

| Limit | Value |
|---|---|
| PromQL length | 2,000 characters |
| Range (`end - start`) | 31 days |
| Step | at least 15 s (default: range / 300, but at least 15 s) |
| Points per series | 1,100 |
| Series per result | 500 (Prometheus is asked for at most 501) |
| Prometheus' answer | 8 MiB |
| Time | 10 s evaluation timeout in Prometheus, 15 s for the whole call |

An instant query can still return a matrix (a range selector such as `up[30d]`), which
the step budget doesn't bound: the points-per-series limit is applied to that answer too.
The series limit is also sent to Prometheus as its `limit` parameter, which Prometheus
honours from 3.2 on (the compose file pins 3.2.1); the backend counts the series again
either way.

**Concurrency.** At most 12 queries run at once over all users, and at most 4 per login
session. A query over either cap gets 429 (`Retry-After: 1`) at once, without waiting.
The frontend runs at most 4 queries at a time per tab and retries a 429 up to 5 times,
each after a random 0.5-1.5 s wait (other failures keep their 2 retries). The alert evaluator has its own Prometheus client (its own connection pool)
and doesn't count against these caps, so browser queries can't starve alert evaluation.
A rule whose query fails keeps its current state; the failure is logged once (the rule
id and the proxy's short message, never Prometheus' text), and so is the recovery.

Prometheus' own error text is never passed on: the client sees `invalid PromQL query`
(400), `query could not be executed` (422), `query timed out` (504),
`metrics backend unavailable` (503) or `metrics backend error` (502).

### Authentication to Prometheus

Settings → Prometheus can give the backend credentials for your Prometheus: none (the
default), basic (user name and password) or a bearer token. The password or token is
encrypted like every other secret: in the `settings` row `prometheus_auth`, under its own
row context, so it moves with `rotate-master-key` and is checked by restore's key checks.
It is write-only: no API response, log line, audit entry or error carries it, not even a
masked part (the audit log says `<changed>`). Saving it is a secret write, so it is refused
in key_mismatch mode; clearing it (`none`) is always allowed, so a credential that can no
longer be read can be removed. If the stored secret can't be decrypted, Vantage sends no
query at all (it never sends a half-configured request) and the "Prometheus is unreachable"
banner says `credentials_unreadable`. A 401 or 403 from Prometheus shows as `auth_failed`.
The address and the network guard are unchanged; basic auth over plain `http://` is allowed
but the page warns about it.

## Alert channels (Telegram)

Alert channels are managed at `/api/v1/channels` (admin only, CSRF checked; in the UI
**Settings → Notification channels**). A Telegram channel stores a chat ID (plain config) and a bot token,
which is a secret like an instance's: encrypted with the master key into
`channels.secrets` (bound to the row), write-only (responses carry only
`secrets_set: {"bot_token": true|false}`, never the value or a masked fragment),
unchanged when a PATCH omits it, and recorded in the audit log only as `"<changed>"`.

Sending (`backend/app/alerts/channels.py`) is `POST
https://api.telegram.org/bot<token>/sendMessage` through `net_guard` with
`api.telegram.org` as the only declared cloud host, so the guard allows it only over
HTTPS with certificate and hostname verification, and only when every address it
resolves to is public. Redirects aren't followed, the guard's timeouts apply, and the
text is capped at Telegram's 4,096 characters and sent as plain text (no `parse_mode`).

Telegram puts the token in the URL path, so extra care keeps it out of logs and errors:

- The token's format is validated (`<digits>:<letters, digits, _ and ->`), so it can't
  add `/`, `?` or `#` and change which URL is requested.
- Send errors are built from fixed text, the exception type and Telegram's short
  `description`, then scrubbed of the token; an httpx exception's own text (which can
  hold the URL) is never used or chained.
- httpx logs every request URL at INFO level. The backend sets the `httpx` and
  `httpcore` loggers to WARNING when it starts, so those lines aren't written at all;
  a log filter on both loggers still rewrites `/bot<token>` to `/bot<redacted>` if
  their level is ever lowered.
- Alert messages wait in the `alert_notifications` outbox until delivered
  (`backend/app/alerts/delivery.py`). A failed attempt stores only a fixed `error_kind`
  code (`timeout`, `rate_limited`, `unauthorized`, ...), never Telegram's answer or the
  token; log lines carry the channel id, row ids, attempt count and that code. The stored
  message text is built from the alert's filtered labels and holds no secret. Delivery is
  at least once: a crash right after Telegram accepted a message can send it twice.

Recommended: give the bot only what it needs (a bot that can post to one chat), and allow
outbound HTTPS to `api.telegram.org` in your firewall only if you use Telegram alerts.

## Live updates (WebSocket)

`/api/v1/ws` uses the session cookie with the same expiry and idle rules as the HTTP
API, re-checked every 30 s while the socket is open. A socket whose session ended is
closed with code 4401; the frontend then stops reconnecting and returns to the login
page (it also asks `GET /me` when a handshake fails, since a refused handshake looks
like a network error to the browser). The handshake needs an `Origin` that matches
`Host` (cross-site WebSocket hijacking). At most 200 sockets are open in total and 8 per
login session; a socket over a cap is closed with 1013 before it receives anything.
Each socket has a bounded queue, and a client that doesn't keep up is dropped. Clients
can only send `ping`.

## Host allowlist (DNS rebinding)

A web page can rebind its own host name to the dashboard's address and then send
requests the browser treats as same-origin for that page. Over HTTPS the certificate
check normally stops this; over plain HTTP (`VANTAGE_HTTPS=false`) nothing does, and
before the first admin exists a rebinding page could drive the setup page in a
browser. Creating the admin still needs the one-time setup code printed on the server
(see [First-run setup](#first-run-setup)), so a page that doesn't know it can't.

List the names the dashboard is reached by in Settings → Network (applies at once; a
list without the name of the saving request is refused, so an admin can't lock
themselves out), or set `VANTAGE_PUBLIC_HOSTS`, which then wins (comma-separated,
`host` or `host:port`, IPv6 in brackets; a name without a port allows any port). The
backend then answers 400 to any `/api/*` request, and refuses the WebSocket handshake,
when the `Host` header isn't listed. Unset, any `Host` is accepted, so existing installs
keep working. Strongly recommended with `VANTAGE_HTTPS=false`: `setup.sh` warns when
HTTPS is off and the list is empty. `/healthz`, `/healthz/live`, `/sd/targets` and
`/metrics` aren't affected (monitors and Prometheus reach them by other names). The check
runs before everything else, so a request with an unknown `Host` gets the 400 even in
maintenance mode, never the maintenance 503.

## Prometheus scrape limits

The `vantage-targets` job in `deploy/prometheus/prometheus.yml` carries generic limits
(AGENTS.md Contract 4): at most 50,000 samples, 64 labels per series, 2,048 characters
per label value and a 16 MB body per scrape. A scrape over a limit fails as a whole and
the target shows as down, so one broken or hostile exporter can't fill Prometheus'
memory or disk. Nothing device-specific is in that file. The lite install's documented
scrape config carries the same limits (a test keeps them equal), but there they are in
your Prometheus' config, for you to keep.

## Lite install (your own Prometheus)

The lite compose file (`deploy/compose.lite.yml`, OPERATIONS.md "Bring your own
Prometheus") leaves the bundled Prometheus out. What changes:

- **Two backend paths on the HTTPS port.** With `VANTAGE_PROMETHEUS_ENDPOINTS=true` (set
  by the lite file only; the standalone and `setup.sh` installs leave it off) the
  frontend's nginx forwards exactly `/sd/targets` and `/metrics`: exact-match locations
  whose `proxy_pass` names the same fixed path, so nginx never passes the raw request
  path on and no other backend route becomes reachable through them (suffixes, dot
  segments and encoded variants get the web app or a 404). The backend still demands the
  Prometheus token for both (401 without it, compared in constant time), as it does on
  the internal network. CI probes every backend route outside `/api/` through nginx in
  both installs.
- **The token is held by an outside Prometheus.** Whoever can read your Prometheus'
  config or its token file can read Vantage's targets (device addresses, names, sites)
  and its polled metrics. Keep the file readable only by the Prometheus user. The token
  gives nothing else: no login, no API, no device credentials. Replacing it means
  deleting the `prometheus-token` volume and copying the new file out again.
- **TLS stays verified.** The documented scrape config pins Vantage's certificate with
  `ca_file`; `insecure_skip_verify` would let anyone on the path read the token. With
  `VANTAGE_HTTPS=false` (an explicit opt-out) the token crosses the network in clear text;
  the frontend logs a warning at start, and that is only safe behind your own TLS proxy. The
  backend's queries to your Prometheus are plain HTTP unless `VANTAGE_PROMETHEUS_URL` is
  `https://`; optional basic or bearer auth to it is under
  [Authentication to Prometheus](#authentication-to-prometheus).
- **History is protected by your Prometheus, not by Vantage.** Vantage's roles and
  sessions guard its own API only. Anyone who can query your Prometheus can read every
  series Vantage hands it (inventory and metrics, the asset above), and its backups,
  retention and access control are yours to run. Vantage's own backups don't include
  the history in either install.
- **Limits and labels are yours to keep.** The scrape limits ([below](#prometheus-scrape-limits))
  live in your config now; dropping them lets one hostile exporter flood your
  Prometheus. `honor_labels: true`, or relabeling that rewrites `vantage_*` labels, would
  let an exporter's own labels replace the target labels Vantage sets: a device could
  then pose as another device or another install. The default keeps them as
  `exported_<name>`. Every query stays scoped to this install's `vantage_install`
  ([Query proxy](#query-proxy)), exactly (`external` mode).
- **Your Prometheus connects to the exporters.** Trust boundary 3 holds as before:
  `/sd/targets` hands out only targets the network guard accepts, but your Prometheus
  resolves and connects on its own, from wherever it runs.

## Accepted risks

Known and deliberately accepted; listed so nobody rediscovers them as bugs.

- **Login timing.** For an existing username, login writes a `login_failures` row before
  the Argon2 check; an unknown username only runs a dummy Argon2 check. The difference
  is a few milliseconds against tens of milliseconds of hashing, and both answer the
  same 401/429, but it could hint at which usernames exist.
- **The setup code is shown on the terminal.** `setup.sh` prints it so the person
  installing can type it in; it is in that terminal's scrollback until setup is done.
  It is useless once the admin exists, and anyone who can read that terminal on the
  server is out of scope anyway.
- **Account lockout as denial of service.** Anyone who can reach the login form can lock
  an account's password login with 5 wrong guesses per 15 minutes. Recover with
  `docker compose exec backend python -m app.cli unlock <username>`; existing sessions
  keep working.
- **Viewers see everything that isn't secret.** Every logged-in user can read every
  metric through `/query` and every instance's non-secret config, including host names,
  ports and URL query strings. Never put a credential in a URL; use the secret fields.
- **Admins can reach the compose network.** It is RFC 1918, which the guard allows, so
  an admin can point a device at the Prometheus or frontend container (and, through
  nginx, at the API). Such requests carry no session or Prometheus token, Prometheus'
  admin API is off, and the backend's own addresses are denied, so they reveal no more
  than the metrics a logged-in admin can already query.
- **Scrape targets and DNS.** Prometheus resolves host names itself when scraping, after
  `/sd/targets` checked them, so only IP-literal scrape targets are fully protected
  against DNS rebinding. Use IP addresses for exporters where that matters.
- **SNMP v1/v2c is cleartext and spoofable.** The community string crosses the network
  readable, and answers can be forged by anyone on the path. Prefer SNMPv3 with
  authentication and privacy.
- **Restore trusts the file's content.** `app.cli restore` checks structure and types
  strictly, but users, roles, password hashes and devices come back as stored. Only
  restore backups you made yourself and kept safe.
- **Reverse proxies must pass `Host` unchanged.** The WebSocket `Origin` check (and
  `VANTAGE_PUBLIC_HOSTS`) compare against the `Host` header the backend receives. A
  proxy in front of Vantage must keep it: nginx `proxy_set_header Host $http_host`,
  Apache `ProxyPreserveHost On`, Traefik `passHostHeader: true` (its default).
  Otherwise live updates are refused, unless the `Origin`'s host is listed in
  Settings → Network or `VANTAGE_PUBLIC_HOSTS` (an admin-set allowlist, so a foreign page
  can't use it; the session cookie is still required). A missing `Origin` is always
  refused, and so is one that can't be parsed or carries `user:password@` (browsers never
  send either). Each refusal logs one WARNING per reason per minute with the Origin's
  host and port and the Host value, never userinfo; Settings → Network's check shows
  the last one the same way. See
  [OPERATIONS.md](OPERATIONS.md#reverse-proxy).
- **One backend worker only.** Rate limits, the query and WebSocket caps, instance
  status and the alert evaluator live in one process's memory. Several workers or
  replicas would multiply the limits and duplicate alerts; the image runs one.
- **Non-root installs leave secret files readable inside private directories.**
  Without root, `setup.sh` can't give `master.key`, `prometheus_token` and `tls.key` to
  the container users, so they are mode 0644 inside 0700 directories. Other host users
  can't enter the directories, but members of the `docker` group can read the files
  (they can read everything in the containers anyway). Run `setup.sh` as root for
  owner-only modes.

- **Standalone install: keys in Docker volumes, next to the data.** The standalone
  compose file (`deploy/compose.standalone.yml`, for Portainer and Dockge) keeps the
  master key, the Prometheus token and the TLS key in named volumes. They sit under the
  Docker data root (`/var/lib/docker/volumes`) beside the `backend-data` volume with the
  encrypted credentials, so one copy of that folder (a host backup or snapshot, a disk
  taken out of the server) holds both the credentials and the key that opens them. The
  files get the owners and modes `setup.sh` gives them as root (the key 0400 for the
  backend user, the token 0440 for backend and Prometheus, the TLS key 0400 for nginx),
  each service mounts only the volumes it reads, read-only, and the volumes folder is
  root-only on the host; root and members of the `docker` group can read them, as with
  any install. To keep the key off that disk, back it up separately and leave the Docker
  data root out of host backups (or encrypt them), or use the `setup.sh` install and
  keep `secrets/` where you choose. The one-shot `init` container that creates the files
  runs as root with only `CHOWN` and `FOWNER`, without network, on a read-only root,
  with the data volume read-only.

## Self-monitoring and /healthz

**The limitation first: if the Vantage backend or its host is down, Vantage can't tell
you.** Nothing below runs then. The same goes for the notification dispatcher itself being
stuck: its messages never leave, so only `/healthz` (`notifications_stuck`) shows it. Point an external monitor on another machine (Uptime
Kuma, cron + curl, a hosted dead-man's switch) at `https://<vantage>/healthz` and alert on
anything but 200. For example, every 5 minutes from another host:

```sh
curl -fsS -o /dev/null --max-time 10 https://vantage.example.com:8443/healthz \
    || echo "Vantage unhealthy" | mail -s "Vantage" admin@example.com
```

(Add `--cacert` with your certificate if it's self-signed, rather than `-k`.)

### What Vantage checks itself (`backend/app/alerts/selfcheck.py`)

| Failure | Detected by | After | Result |
|---|---|---|---|
| Prometheus unreachable (refused, timeout, HTTP 5xx) | the evaluator's per-tick probe | 2 min of failed probes | system alert "Prometheus unreachable" |
| Prometheus up but not scraping Vantage | age of the newest `vantage_build_info` sample of this install (any scrape job name) | older than 2 min, or none for 2 min | system alert "Metrics not being collected", with the reason `never_seen` (no sample within the last hour: scrape job, token or relabeling) or `stale` (seen before, the scrape stopped) |
| Alert evaluation hung or crashed | a watchdog task: the evaluator's last progress (a query answered or failed, a tick finished), so a slow but working tick isn't a stall | 90 s (3 intervals) | system alert "Alert evaluation stopped"; the evaluator is restarted once |
| One rule's query keeps failing | per-rule counter | 3 ticks in a row | the rule shows the error on the Alerts page; no message (a configuration problem) |

A rule's own bad PromQL or too-many-series never counts as "Prometheus unreachable".
System alerts have no rule, open and resolve by themselves (they can't be closed by
hand), go through the same outbox to every channel with **Send Vantage's own alerts**
(`system_alerts`, on by default), and show as a banner in the UI while firing.

Shared failures send one message instead of a storm. While Prometheus is unreachable (or
not collecting, for alerts on polled devices) every affected alert records NO DATA with
that reason, but its message is stored *folded* into the system alert's message; when
Prometheus returns, still-true alerts go back to FIRING silently and the RESOLVED
message counts them ("5 alerts still firing, 2 recovering"). A device's other alerts are
folded into its instance-down message the same way ("3 other alerts on this device can't
be checked"), and while a device is failing but not yet marked down, its alerts' NO DATA
messages are held.
Outages shorter than 2 minutes change nothing. An intermittent Prometheus (down 2 minutes,
back for a tick, down again) gives a FIRING/RESOLVED pair about every 2.5 minutes; the
restart happens at most once until a tick really finishes again.

### `/healthz` and `/healthz/live`

Both are unauthenticated and carry nothing but a fixed code.

- `GET /healthz`: `200 {"status": "ok"}`, or `503 {"reason": "<code>"}` with exactly one
  code. When several apply, the first in this order wins: `maintenance` (a restore or
  key rotation holds the maintenance lock, see "Maintenance lock"), `key_mismatch` (the
  master key doesn't match the stored secrets, see "Master key mismatch"),
  `evaluator_stalled`
  (nothing else is being checked then), `prometheus_unreachable`, `metrics_not_collected`,
  `notifications_stuck` (an alert message undelivered for more than 15 minutes, or failed
  within 24 hours: the UI banner's rule). The conditions are kept in memory, so they start
  over when the backend restarts.
- `GET /healthz/live`: `200` whenever the web server runs. `setup.sh` waits on this one,
  so a fresh install whose Prometheus isn't up yet still finishes. The compose file has
  no container healthcheck; if you add one, use `/healthz/live`: a 503 from `/healthz`
  means "something Vantage depends on is down", and restarting the backend wouldn't fix
  it.
