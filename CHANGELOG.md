# Changelog

All notable changes, newest first. Versions follow [semantic versioning](https://semver.org/); before 1.0, a minor version (0.2) may change behaviour, and its notes say how to upgrade.

<a id="v0.3.0"></a>

## Unreleased (0.3.0)

- Administrators can create scoped read-only tokens in **Settings → API Access**. The [external API](docs/EXTERNAL-API.md) reports health, inventory, current metrics, open alerts and sites. Existing installations start with no tokens.
- **Behaviour change:** Migration `0016` adds API token storage at startup. Take a backup before upgrading. The Vantage CLI excludes API tokens from backups and clears them on restore, so issue replacements after a restore. To roll back, use the previous version with the pre-upgrade backup.
- New page **Settings → Network** (admins). **Your reverse proxy** takes the address of a proxy you run in front of Vantage (Nginx Proxy Manager, Traefik, Caddy…). Vantage then reads each visitor's own address from the proxy's `X-Forwarded-For`, so one visitor's failed logins no longer lock out everyone behind the proxy, and the audit log shows the real address. Before, every visitor behind such a proxy counted as the proxy, and nothing could change that. **Public host names** does what `VANTAGE_PUBLIC_HOSTS` does, without editing the compose file or restarting. **Check** shows how your browser's requests arrive and whether live updates get through, each problem with a fix. Ready-to-paste proxy config is filled in with your names. Both lists apply at once. Nothing to change on upgrade: with nothing saved, Vantage behaves as before, and a `VANTAGE_PUBLIC_HOSTS` set in the compose file still wins.
- **Add device** can now find devices for you: open **Find devices on a network**, enter a range such as `10.0.0.0/24` and press **Scan**. Vantage pings each address once and lists those that answer, with their DNS name and whether they are already a device; **Add** opens the form with the address filled in. Only ping is sent, at most 254 addresses per scan, and only when an admin presses Scan. Nothing to change on upgrade.
- **Behaviour change:** When a device's check fails (SNMP, API, HTTP…), Vantage now pings the device and adds what it saw to the error: "host answers ping" or "host doesn't answer ping". The check's own error still says why it failed; the ping only tells you whether the device is reachable at all. The answer is also exported as `vantage_instance_reachable` for alert rules. The ping takes at most 4 seconds after a failed check, so a device whose check hung for its whole interval starts its next check up to 4 seconds late. When and how a device goes DOWN is unchanged, so existing alerts behave as before. Nothing to change on upgrade. Your firewalls may now see ping from the Vantage server to a device whose check fails, and on a host where the backend may not send ping, the note is simply left out.
- **Behaviour change:** Devices that Prometheus scrapes (Linux host, SMART, cloudflared, pfSense) get the same ping note when a scrape fails: "Prometheus can't scrape it · host answers ping" or "· host doesn't answer ping", and `vantage_instance_reachable` for alert rules. Once a minute the backend asks Prometheus for `up` (one query) and pings only the devices with a failing target, so your firewalls may now see ping from the Vantage server to them. The note can lag a scrape by up to two minutes. Nothing to change on upgrade.
- Frontend dependencies: @tanstack/react-query 5.109.0. Build and test tooling: vite 8.4.6, @vitejs/plugin-react 6.4.0, typescript-eslint 8.77 and minimatch 11.0.31 (GHSA-p9q2-3w37-w9wr, medium; used only by the build and lint tools, not part of the image's served files).
- Upgrading: take a backup first (migration `0016`, see above), then pull both images and recreate the stack. No setting or compose change is needed; the new Network settings and the API tokens start empty, so Vantage behaves as before until you use them.

<a id="v0.2.2"></a>

## 0.2.2 (2026-12-26)

- **Behaviour change:** Login and the admin CLI commands `reset-password` and `unlock` now ignore username case. For example, you can sign in to `Admin` as `admin`. Vantage still stores and displays usernames as entered and already prevents new accounts from differing only in case. If accounts created before 0.1.0 differ only in case, use the exact capitalisation of each username. Any other capitalisation matches none of them. Nothing to change on upgrade.
- A slow or locked database no longer freezes the whole backend (a follow-up to #177). Alert evaluation, notification delivery, the self-check's system alerts, the master-key check, the dashboard's live traffic rate and the `/metrics` scrape now make their database calls on their own threads instead of on the backend's event loop. Before, any of them waiting on the database (a full connection pool, a row lock, SQLite's busy wait) stalled every request with it, `/healthz/live` included. Now that wait stalls only the task that's waiting. An evaluator stuck in the database fires "Alert evaluation stopped" and is restarted on a fresh thread. Vantage's own alerts (Prometheus unreachable, metrics not collected, evaluator stalled, master key mismatch) are written one at a time, so a write that timed out can't land after a newer one, and an alert whose opening timed out is opened on the next check. Nothing to change on upgrade.
- SNMP: a device that answers a walk with an OID that doesn't increase (a firmware bug that would loop forever) now fails the poll with "SNMP walk got an OID that does not increase" again. Newer pysnmp versions (7.1.38 and later, which a fresh image build installs) report it in their own way, which showed as a generic SNMP error. Nothing to change on upgrade.
- Frontend image: nginx 1.31 (was 1.27). Its configuration is unchanged.
- Frontend dependencies: react-router 7.18.8 and @tanstack/react-query 5.108.9. Build and test tooling: vite 8.4.4 (a critical advisory in vite's development server, which Vantage's images don't run), TypeScript 5.9, semver, tailwindcss, ESLint and Prettier updates, none of them part of the image's served files. Backend: `cryptography` may now be 51.x.
- Frontend test tooling: jsdom 31 (GHSA-wp8c-jm64-5g84 in parse5, high; used only by the frontend tests, not part of the image's served files). Building the frontend from source now needs Node 22.22.2 or later (was 22.12); the images already build with the newest Node 22.
- Upgrading needs no action: pull both images and recreate the stack. No migration, no setting or compose change.

<a id="v0.2.1"></a>

## 0.2.1 (2026-12-08)

- The backend no longer locks up under parallel requests (issue #177). Each request kept the write to its session's "last seen" time uncommitted until it finished, so on a dashboard refresh the browser's parallel requests queued behind each other's locks; a request waiting on Prometheus or a device held that lock, and its database connection, the whole time. On PostgreSQL this could deadlock the backend (`QueuePool limit ... reached`, connections waiting behind one left "idle in transaction", even `/healthz/live` timing out); on SQLite it showed as "database is locked". The refresh is now committed as soon as the request is authenticated. Nothing to change on upgrade.
- OPNsense: the States figure on the overview card (`vantage_opnsense_pf_states`) now shows on OPNsense versions that report the state count as an object (`"current-entries": {"total": 500}`, seen on 26.7). Plain numbers still work. Closes #175.
- Frontend build tooling: minimatch 11.0.10 (GHSA-3924-r96c-gp9w, low; used only by ESLint, not part of the image's served files).
- Upgrading needs no action: pull both images and recreate the stack. No migration, no setting or compose change.

<a id="v0.2.0"></a>

## 0.2.0 (2026-12-03)

- Every install has an id (a new `settings` row `install_id`, made by migration 0015 and kept in backups; a restore takes the backup's). Every series Vantage exposes, and every scrape target it hands to Prometheus, now carries `vantage_install=<id>`, and a new `vantage_build_info{version, commit}` gauge reports the running version.
- Every query Vantage sends to Prometheus (cards, maps, alert rules, the self-check) is scoped to its install id, so several installs, or other data, can share one Prometheus without mixing. A query the scoping can't place with confidence is refused (400 `query not supported`) instead of being sent unscoped.
- The "Metrics not being collected" check no longer looks for a scrape job named `vantage-backend`: it reads this install's `vantage_build_info`, so the job can have any name. When it fires, it says why: `never_seen` (Prometheus never stored this install's metrics: the scrape job, the token or relabeling) or `stale` (it stopped), with a fix in the banner and in the Telegram message. `GET /alerts/delivery-status` gains this `reason`.
- New `VANTAGE_PROMETHEUS_MODE` (`bundled` or `external`) for how queries are matched to the install. Unset, it follows `VANTAGE_PROMETHEUS_URL`: `bundled` when the URL is unset or the bundled default (`http://prometheus:9090`), `external` for any other URL. Queries using `info()` are refused (400 `query not supported`): Prometheus joins `target_info` series inside it that can't be scoped to the install.
- **Settings → Prometheus** (admins): optional authentication from Vantage to your Prometheus, none (default), basic or bearer. The password or token is stored encrypted, never shown again, and backed up and rotated with the other secrets. Both of Vantage's connections to Prometheus use it at once, with no restart. The "Prometheus is unreachable" banner learns two causes: `auth_failed` (Prometheus answered 401 or 403) and `credentials_unreadable` (the stored secret can't be read with this master key). Nothing to change on upgrade: auth stays off until you set it.
- **Lite install: bring your own Prometheus.** A new release asset, `compose-lite.yml` (with its checksum in `SHA256SUMS`), is the standalone stack without the bundled Prometheus: your Prometheus scrapes Vantage and keeps the history, and Vantage queries it at `VANTAGE_PROMETHEUS_URL` (required in that file). Its nginx forwards exactly `/sd/targets` and `/metrics` on the HTTPS port, still behind the Prometheus token; no other backend path becomes reachable. The scrape config, copying the token and certificate out, Prometheus on the same machine and several installs sharing one Prometheus: [Bring your own Prometheus](docs/OPERATIONS.md#bring-your-own-prometheus). New frontend setting `VANTAGE_PROMETHEUS_ENDPOINTS` (default `false`; only the lite file sets it), new `standalone-init --no-prometheus-config`.
- Settings → About shows the metric history: the bundled Prometheus' retention, or "Managed by your Prometheus" in the lite install. `GET /about` gains `prometheus_mode` and `prometheus_retention` (null with your own Prometheus).
- Frontend dependencies: react-router 7.18.7 (GHSA-2rq8-3rm6-2w8f, GHSA-qhgm-jj2j-75wj; neither is reachable in Vantage, which renders nothing on a server and uses no route loaders or actions). Build and test tooling: ws 8.23.1 and cross-spawn 7.1.2, neither part of the image's served files.
- Upgrading needs no action (unless you use your own Prometheus, see the behaviour change below): pull both images and recreate the stack; migration 0015 adds the install id. With the bundled Prometheus (the default URL) the scoping also accepts series stored before the upgrade (they carry no `vantage_install`), so chart history stays visible, and the new label doesn't change any alert's fingerprint, so open alerts keep their identity. New series carry the label from the first scrape after the restart.
- After upgrading, look over your alert rules: a rule saved before 0.2.0 whose query the scoping refuses (one using `info()`, for example) now fails: from the third failed check the rule shows an error on the Alerts page and its open alerts move to No data. Rewrite the query; common rules (`up == 0`, thresholds, `rate()`) are unaffected.
- Going back to 0.1.1 needs the backup taken before the upgrade: 0.1.1 refuses to start on a database migration 0015 has upgraded ("Can't locate revision identified by '0015'"). Restore that backup with the 0.1.1 images ([Backups](docs/OPERATIONS.md#backups)).

**Behaviour change:** if you already point `VANTAGE_PROMETHEUS_URL` at another Prometheus, the scoping is now exact (`external`), so series stored before this upgrade (they carry no `vantage_install`) no longer show in charts or alert rules. If that Prometheus holds only this install's data and you want that history, set `VANTAGE_PROMETHEUS_MODE=bundled`. With the bundled Prometheus nothing changes.

<a id="v0.1.1"></a>

## 0.1.1 (2026-11-14)

- Behind a reverse proxy, the live connection is also accepted when the browser's `Origin` host is listed in `VANTAGE_PUBLIC_HOSTS`, even if the proxy rewrote `Host`. A missing `Origin` is still refused. Nothing to change on upgrade. Closes #155.
- The backend logs a WARNING (at most once a minute per reason) saying why a live-connection handshake was refused, with the Origin and Host values.
- The "Live connection lost" banner says live updates are paused and points to the new Reverse proxy section in `docs/OPERATIONS.md` (Nginx Proxy Manager, Traefik, Caddy, nginx).
- First-run setup explains the master key (what it protects, where it is, that it needs a copy outside the server) and asks you to tick "I have backed up my master key" before the admin account can be created. The tick is only a reminder in the browser; nothing is stored.
- The version is shown in the UI: "Vantage <version>" in the sidebar footer and a new **Settings → About** page (open to viewers too) with the release version ("Built as 0.1.1-rc.1" next to it when the images were built as a release candidate), the server's and the web app's source commits and build dates, database schema, Prometheus version and uptime. A warning appears when the web app and the server come from different builds (a stale browser tab or a half-pulled upgrade). New read-only `GET /api/v1/about`; `GET /api/v1/me` gains `server_version` and `server_commit`.
- Final releases ship the exact images of their tested release candidate (promoted by digest, not rebuilt). Both compose files therefore tell the backend which release it is: the backend's new `VANTAGE_RELEASE` setting, next to the image tags in the standalone `compose.yml`, and generated from the image version in the setup.sh bundle (it follows `VANTAGE_VERSION` in `.env`). Images now carry their source commit (`org.opencontainers.image.revision`).
- Upgrading needs no action: pull both images and recreate the stack. No migration. With a compose file from 0.1.0 (no `VANTAGE_RELEASE`), Settings → About shows the version the images were built as (`0.1.1-rc.N`) instead of 0.1.1; take this release's compose file (standalone `compose.yml`, or the bundle with `./setup.sh`, see [OPERATIONS.md](docs/OPERATIONS.md#upgrading)) to see 0.1.1.

**Behaviour change:** viewers can no longer arrange dashboards. Dashboards are shared by everyone, so a viewer moving a card moved it for all users. Creating, renaming, moving, editing and deleting dashboards is now admin only (the API answers 403 to viewers, and the UI hides the buttons); viewers still see every dashboard. No migration; on upgrade, existing viewers just lose the edit buttons.

<a id="v0.1.0"></a>

## 0.1.0 (2026-11-12)

The first release.

**Platform**
- Devices are added from the UI: pick a type, fill the generated form, test the connection (with a firewall hint when it times out), save. Secrets are encrypted at rest (AES-GCM, bound to their row) and never returned.
- FastAPI backend, Prometheus underneath (HTTP service discovery, a fixed bootstrap config), React frontend served by nginx over HTTPS. One `setup.sh` creates the keys, the certificate and `.env`, and starts the stack.
- A standalone compose file for Portainer, Dockge and similar (`compose.yml` on each release, also shown in the README) that needs no files on the host: a one-shot `init` container creates the master key, the Prometheus token, a self-signed certificate and the Prometheus config in volumes. Release downloads also come without a version in their name (`vantage-deploy.tar.gz`, `compose.yml`), so the README links always fetch the latest release.
- Runs under Docker in an unprivileged Proxmox LXC: the backend's ping permission (`net.ipv4.ping_group_range`) is `0 65535` instead of the kernel maximum, which such a container refused, and the backend user's group has a fixed ID (10001) inside it.
- First-run setup needs a one-time setup code that `setup.sh` prints (or `python -m app.cli setup-code`), so nobody else on the network can create the first admin.
- Users with admin and viewer roles, persistent login lockout, sessions stored hashed, an audit log (with usernames) for every change.
- Every outbound connection goes through the SSRF guard (private ranges by default; loopback, link-local, metadata and the host's own addresses always refused; DNS resolved once).

**Integrations:** Linux host (node_exporter), SMART (smartctl_exporter), Proxmox VE, pfSense (Telegraf), SNMP device (v1, v2c, v3), MikroTik SwOS, cloudflared, Cloudflare account, Emby, HTTP check, ping check.

- An optional exporter bundle to run on a NAS (node_exporter + smartctl_exporter); on UGREEN UGOS Pro and Synology DSM it is pasted into the Docker app's web UI, no SSH.

**Dashboard**
- Several dashboards as tabs; cards dragged, resized and shown in less detail when small; a phone layout. A new device's cards are put on the main dashboard.
- Hardware-shaped cards: switch front panel, pfSense interfaces (VLANs grouped) and gateways, Proxmox nodes and guests (with tags), drive health, Emby (with a live "Now playing" list, never stored).
- Each device has its own colour on its cards; WAN throughput with live rates.
- Header health (Healthy / Warning / Critical) with a list of what's wrong.

**Network maps**
- A Map page with one or more maps that admins draw: devices (card, cloud, switch, NAS and access-point shapes, icons from the dashboard-icons set), front panels with RJ45 jacks and SFP cages, cables with speed, style and VLANs, Proxmox hosts with their guests filled in, text, tables, a VLAN list and a legend.
- Live port and device state, cable rates on hover; on a phone, a list of the map's devices and problems instead of the drawing.

**Alerts**
- Rules from templates or PromQL, one alert per series, Telegram channels.
- An alert resolves only after two clean checks on two different polls; a missing value moves it to No data instead of resolving it.
- Delivery through an outbox with retries for 24 hours (at least once, never lost); a banner when messages are stuck.
- Vantage's own alerts: Prometheus unreachable (saying why and how to fix it), metrics not collected, evaluator stalled, master key mismatch. `/healthz` for an external watchdog.

**Operations:** one timezone, chosen by an admin, for every page, message and log line (the clock stays the host's); backup, offline restore and master-key rotation (`app.cli`), guarded by a maintenance lock; signed multi-arch images on GitHub Container Registry with an SBOM; an install bundle per release.

**License:** MIT (the release candidates up to 0.1.0-rc.2 were Apache 2.0).
