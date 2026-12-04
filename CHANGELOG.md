# MeshDash R3.2.0

## Security (all panels should update)
- **The API no longer answers strangers.** Before this release 25 read routes were open to anyone who could reach a panel — including `/api/channels`, which returned the **private channel keys**, plus message history, raw packets, the live event stream and tasks — and `POST /api/alert` let anyone make the radio **transmit**. A single deny-by-default gate (`core/access.py`) now covers every route; only the login/setup pages, static files, the public map and declared plugin public paths stay open.
- **Channel keys no longer leave the panel** in the community heartbeat (`channels_json` used to include them).
- **Share Map widgets work again.** Since R3.1.10 every plugin route required a login, so public widgets answered 401. Plugins now declare their public paths (`"public_paths"` in `manifest.json`); everything else stays behind login.
- **Share Map: script injection fixed.** Widget auto-refresh inserted node names into the page unescaped; a node named with HTML could run script on your public widget pages.
- **Remote-access (C2) actions** no longer fail the CSRF check (that cookie is minted by the panel for its own HTTP client and never reaches a browser).
- Account page: the Suspend button called a route that did not exist.
- **Container health checks keep working:** anonymous `GET /api/status` now returns only `api_status`, `connection_state` and `is_system_ready`, and a new public `GET /api/health` is what the Dockerfiles use.
- **Web Telemetry 1.0.4:** its watchdog heartbeat crashed on start, so the plugin was flagged hung two minutes after every boot.
- **Fixed crashes that were hiding in the code base:** offline map download/upload/files routes, account TOTP setup, MQTT/MeshCore local-node announcement, message ACK status updates, background sync after reconnect, plugin logs and the C2 status page all referenced names that were never imported.
- **Heads-up for integrations:** scripts that read the API without logging in (e.g. Home Assistant polling `/api/nodes`) now need an API token — create one in *AI Connector → API tokens* and send it as `X-Api-Key: mdk_…`.

## Privacy — one set of rules for everything a stranger can see
- New **Privacy** page. The public map, friends links, Share Map widgets, the community map, public-mode panels and AI tokens limited to the public view all pass through the same engine (`core/privacy.py`).
- Built from an **allow-list**: a field reaches the public only when it is chosen on purpose, so new fields can never leak by accident.
- **Blurring that can't be worn down**: every node has its own secret grid offset, and hysteresis stops GPS wobble flipping a node between cells (the flip line is how fixed grids get narrowed down).
- **Home zones** (nodes inside are hidden or shown as an area), a **time delay** for strangers, a mode per node (exact / blurred / area / hidden), and a node's own position-precision setting is never exceeded.
- **Friends links**: a private link with one step more detail, with expiry and revoke.
- **Heat map mode** with a minimum number of nodes per cell, a side-by-side "what strangers see" preview, and a privacy check-up.
- **Public map** at `/public` when you publish it.

## AI Connector (Model Context Protocol)
- Claude (web, desktop and phone), ChatGPT, Cursor, VS Code and any MCP app can talk to your mesh at `/mcp`. Sign-in is OAuth 2.1 (dynamic registration, PKCE, refresh rotation) with a consent page where you choose full or public view, or use an API token.
- Tools: mesh overview, nodes, node history, messages, event journal, health check, traceroutes — plus tools from plugins (`MCP_TOOLS`). Prompts: morning report, why is this node unreachable, what changed. Resources for overview, events and health.
- **Nothing transmits without you.** Messages, traceroutes and position requests are requests: you approve or decline them in the panel or from a push notification. Per-action policy, an hourly cap, a dry-run mode, and an audit log of every question and action.
- New **event journal**: new nodes, nodes back or gone quiet, low batteries, possible emergencies, radio connection changes, busy channel.
- **API tokens** (`mdk_…`) with read / act / admin scopes and full or public view, usable on the REST API and `/mcp`.

## Sign-in
- **Passkeys** (Face ID, Touch ID, Windows Hello, security keys) — no new dependencies; clone detection via the signature counter.
- **Single sign-on** with any OpenID Connect provider (Authentik, Keycloak, Authelia, Google, Microsoft, Okta…): groups map to roles on every sign-in, an allowed-groups list, and an SSO identity can never take over an existing local account. Passwords can be limited to admins as a break-glass.
- **Guest passes**: one click makes a temporary account that stops working on its own.
- **Per-user limits**: radios, plugins, channels and direct messages — enforced on the API, the live stream, message history and menus.

## New plugins
- **Automation Studio** — every "when this happens, do that" rule in one place (messages, mesh events, telemetry thresholds, geofences, schedules → reply, message, webhook, push, journal). Replay any rule over the last hours of real traffic before it goes live. Safety: practice mode by default, a bot-loop guard, an airtime guard that learns your channel's normal use for each hour of the week, EU duty-cycle checks and an hourly cap. Imports Auto-Reply rules.
- **MQTT Hub** — an MQTT server inside MeshDash plus bridges with topic renaming, filters, hop-limit clamping, loop protection and a live log. Honours each node owner's "OK to MQTT" choice.
- **Solar Health** — learns each solar node's charging from real sunshine (Open-Meteo), warns days before a node goes flat, and spots panels charging weaker than they used to. Keeps its own long-term history.
- **Coverage** — who each radio hears directly and how well, a phone walk test, and repeater-site suggestions from terrain with line-of-sight and Fresnel checks.
- **Share Map 1.1.0** — widgets follow the privacy rules and work publicly again.

## For developers
- Plugins can declare `public_paths`, `geolocation_pages` and `MCP_TOOLS`.
- `tests/test_r32.py`: 18 tests for the privacy engine, tokens and permissions, passkeys, the automation engine, MQTT inspection, the solar model and line of sight.

# MeshDash R3.1.14

## Bug Fixes
- **Map status/files endpoints fixed.** `/api/map/status` and `/api/map/files` returned HTTP 500 (a missing import from the R2→R3 file split). All map config routes work again.
- **Config parser hardened.** Unparseable config lines are no longer logged with their values — anything that looks like a key, secret, password, token or PSK is redacted to `<redacted>` before it reaches the log.
- **Login no longer 500s on unknown password hashes.** A corrupt or unrecognised hash format now fails closed (401) instead of crashing the login route.
- **Cold Nodes plugin (2.0.7).** The bulk-delete route used an unresolved type annotation that broke `/openapi.json` for the whole panel, and its admin guard didn't use the real auth dependency. Both fixed; anonymous callers are now rejected before the guard runs.
- **Connection state noise silenced.** Re-asserting the same state (e.g. `connected → connected` on every health check) is a no-op instead of two warnings per cycle (~6/minute on a busy panel).
- **Health-check strike counter fixed.** After a teardown the counter now resets, so the next failure cycle logs `1/3` instead of `4/3`.

# MeshDash R3.1.10 (unreleased)

## Security (all panels should update)
- **Authentication fix.** An authentication bypass let some protected API routes run for requests that were not logged in. All earlier versions are affected: please update. Logged-out requests are now always rejected (redirect to `/login` for pages, 401 for API calls).
- **Admin-only system actions.** Configuration, updates, restarts, plugin management and similar system actions now require a logged-in operator or admin. Public-mode viewers and spectator accounts can't use them.
- **Secrets stay on the server.** The settings API no longer returns secret values; saving the form with them blank keeps the stored ones.

## Updates can no longer leave a panel stuck
- **Restart in place.** Update and Restart now use `execv` instead of exiting cleanly and relying on a supervisor. Under systemd `Restart=on-failure` (or with no supervisor) the old clean exit left the panel down.
- **Verified before anything changes.** The update is streamed to a `.part` file, checked for zip integrity, sha256 (when the server publishes one), required files, and the version inside matching the version offered. Disk space and write access are checked first. A rejected download changes nothing.
- **Transactional install.** The release is staged and every `.py` compile-checked. Dependencies are resolved with `pip --dry-run` and installed only if `requirements.txt` changed. Every file about to be replaced or removed is backed up to `data/update_backups/`, then the swap is done file by file with atomic replaces. A failure undoes it immediately, and a power cut mid-install is undone on the next boot. Files a release removes are now deleted (tracked by `data/.release_manifest.json`).
- **Trial boot with automatic rollback.** The new version must start, stay up and serve the update/rollback/status routes. Otherwise the previous version is restored: on an unhandled startup crash, after 3 failed starts, if it isn't healthy within 5 minutes, or if critical routes are missing. A rolled-back version isn't installed again unless forced.
- **Paths no longer depend on the working directory.** The updater resolves the install from its own location. Previously, a panel started from another directory never applied its update, or applied it in the wrong place.
- `GET /api/system/update-status` and `POST /api/system/update-rollback` (manual rollback). The UI reports the outcome of the last update in the system log, and its restart screen waits for the real result instead of reloading blindly after 60s.
- The "Installing…" screen now actually appears (the broadcast used `g.main_event_loop` on a dict and silently failed). The radio is released properly before a restart (the coroutine was never awaited).

## Maps
- **OpenStreetMap is now the default basemap everywhere** (main map, overview, node detail, Geo Fence, Proximity Prune, ISS, Weather, Traceroute, Share Map). No API key needed. CARTO now requires a key, so **C2 Dark** uses CARTO only when `CARTO_BASEMAP_API_KEY` is set and shows OpenStreetMap otherwise; a map is never blank. All maps take their tile URL and attribution from `/api/map/carto-config.js` (`core/carto_basemap.browser_config`).
- CSP `img-src` now allows `tile.openstreetmap.org` (only `*.tile.openstreetmap.org` was allowed) and `server.arcgisonline.com`; Satellite tiles were being blocked.

## Reliability
- **Config writes are atomic** (temp file, fsync, replace, `.bak` kept) everywhere: settings, Web Setup, key removal. A crash mid-write used to leave an empty config, which re-ran setup and lost the community API key.
- **Web Setup keeps existing secrets** if the form leaves them empty.
- **`AUTH_SECRET_KEY` is saved once when missing.** It used to be regenerated on every start, which logged everyone out on every restart and update.
- **Fresh installs no longer run the R2→R3 self-heal.** A clean clone used to delete README.md, reinstall every dependency and crash on its first start.
- **Community heartbeat:** it uses the port the app actually listens on (`--port`), not a hard-coded 8000. It takes the node ID from the running app when the local API call fails, and logs its health on change instead of failing silently.
- **Docker runner (3.1.5):** the data restore no longer deletes `data/` when the copy fails.
- `scripts/meshdash.service`: a reference systemd unit for manual installs (`Restart=always`).
- `tests/test_update.py`: 33 tests covering every update failure path.

# MeshDash R3.1.3

## Bug Fixes
- **Version check without node**: The heartbeat/version check no longer requires a connected node (local_node_id) to work. Any running dashboard will always check for updates and report its version to the C2 server, even if no radio is connected. Previously, MQTT/WebSerial setups with invalid or missing node IDs would silently report "current" and never check for updates.
- **MQTT_NODE_ID hex parsing**: Non-hex MQTT node IDs (like `!md3989820`) no longer silently discard the node identity. The raw ID string is preserved as a fallback so `local_node_id` always gets set when MQTT_NODE_ID is configured.
- **Dashboard heartbeat ping**: The version check now sends `dashboard_version` and `X-Dashboard-Version` headers to the server, so the C2 backend knows which dashboards are online and what version they're running — even without a node connected.

# MeshDash R3.1.2

## Bug Fixes
- **Self-heal restart loop**: Fixed infinite Docker restart loop when self-heal migration fails with PermissionError or FileExistsError. The bootstrap marker is now written *before* any risky file operations, breaking the loop immediately. Stale backup dirs from failed attempts are cleaned up on entry. All I/O errors (not just PermissionError) are caught gracefully with `sys.exit(0)` instead of `sys.exit(1)`.
- **`shutil.copytree` FileExistsError**: Backup copy now uses `dirs_exist_ok=True` to handle partial backup dirs from previous failed attempts.
- **web_telemetry plugin crash**: Added missing `import asyncio` that caused `NameError` on startup.
- **macOS venv Python version**: Self-heal now prefers `sys.executable` over `/usr/bin/python3` when running Python 3.10+, fixing the `anyio==4.13.0` incompatibility on macOS.
- **Weather plugin daily/weekly schedules**: User-entered hour/minute was treated as UTC instead of being converted from local time. One-time schedules worked because `datetime-local` inputs go through `Date` (which handles timezone), but daily/weekly just passed raw numbers. Fixed: frontend now converts local time → UTC before sending to backend, and display converts UTC → local with a "(UTC HH:MM)" note when different. Users with existing daily schedules should recreate them.

# MeshDash R3.1.1

## Maintenance & Polish
- Updated Docker labels and version references to R3.1.1
- Cleaned up documentation and installation references
- CI workflow now properly reports lint and syntax failures

# MeshDash R3.0

## Architecture: Complete Core Rebuild
Modular file structure with 15 route modules, 3 connection handlers, 119+ API endpoints across 17k lines of Python. Every subsystem split into a dedicated module for easier maintenance and contribution.

### Setup
API key creation and endpoint configuration handled from the dashboard UI. Create, rotate, and manage access without re-running the installer.

### Install Migration
Smart migration detects existing mesh-dash installations, creates timestamped backups of databases and plugins, and preserves all user data on upgrade. R2.x installations are detected and migrated automatically.

### Startup Detection
Cloud-installed systems authenticate and log straight in. Manual installs redirect to /setup for first-time configuration.

### Multi-Radio Slots
Connect up to 16 Meshtastic radios simultaneously. Each slot gets its own isolated SQLite database, dedicated SSE stream, and independent connection config. Mix Serial, TCP, BLE, MQTT, and MeshCore on one dashboard.

### MQTT Connection
Connect to mqtt.meshtastic.org as an observer without owning a physical radio. Filter by region and channel. Stable for receiving; under active development for transmitting.

### MeshCore Connection
Alternative protocol via the meshcore Python library. Connects to MeshCore nodes over Serial, TCP, or BLE. Beta status.

### WebSerial
Configuration moved from the setup wizard to dashboard settings. Connect and disconnect browser-USB sessions from inside the app.

### Auth Hardening
JWT tokens stored in HttpOnly, SameSite cookies. Bcrypt password hashing with automatic salt generation. CSRF double-submit cookie protection on all state-changing requests. Optional TOTP two-factor authentication via pyotp.

### Packet Source Detection
Received-from-source attribution (RF/MQTT/LOCAL) with confidence scoring. Heuristic-based classification. Beta status.

### Self-Healing Bootstrap
R3.0 detects stale R2.x installations and repairs them automatically. Creates backups before any migration.

### Docker
Official `rusjpmd/meshdash-runner` Docker image with standalone mode (built-in `/setup` wizard) and C2 cloud setup. Auto-downloads the latest version on boot, auto-updates on restart, and migrates V2.0 data volumes automatically.

### Plugin System
Drop-in folder architecture with FastAPI router, static file server, sidebar nav, and lifecycle management. Zero core modifications needed.

### Remote Access
Five access tiers (off, heartbeat, monitor, read, operator, full) with HMAC-signed outbound-only polling. No port forwarding required.

## Known Issues


- WebSerial is configured from the dashboard settings page, not during initial setup.
- Custom plugins from R2.x may need path updates for the new file structure. Plugins from the official store are compatible as-is.
- Packet source attribution (RF/MQTT/LOCAL) is in beta. May misclassify in mixed RF/MQTT environments.
- ALL RADIOS mode: Node Config is intentionally disabled. Select a specific radio from the topbar switcher to configure it.
- ALL RADIOS mode: Channel configuration reads from the primary radio only.
