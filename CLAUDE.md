# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Geode is a Python (3.12, async) wrapper around Mojang's Bedrock Dedicated Server (BDS). It runs BDS as a subprocess, parses its stdout into events, and adds backups, map rendering (Unmined), scheduled loops, Discord relay via the Nexuscore API, and a Sanic REST API on port 8000 (OpenAPI docs at `/api/docs`). The API has no authentication.

## Commands

Dependencies are managed with `uv` (workspace with the `nexuscore-client` member).

```bash
uv sync                      # install deps (+ dev group)
uv sync --extra gcloud       # include Google Cloud Storage backend
docker build -t geode .      # local backups image
docker build --build-arg CLOUD_SERVICE=gcloud -t geode:gcloud .
uv run generate-api          # regenerate nexuscore-client from http://localhost:8000/api/openapi.json (a running Nexuscore)
```

Tests: `uv run pytest` (`tests/`, log fixtures in `tests/fixtures/`). No linter or formatter is configured.

Running: the entrypoint is `src/webserver.py` (Docker runs `uv run python -u ./src/webserver.py` from `/geode` with `PYTHONPATH=/geode`). Running outside Docker is impractical: BDS only runs on x86_64 Linux, and the code uses paths relative to the CWD — `../server/` (BDS install, worlds, `server.properties`, `backups/`), `../unmined/` (Unmined CLI + rendered maps), `./config.yml` (falls back to `./config.default.yml`), `./map/*.json` (Unmined map settings), `./geode.log`. Every server start runs `runtime.prepare()`, which installs the server if missing or switches to the pinned version (`server.bds.version` / `server.endstone.version`; version list from Bedrock-OSS/BDS-Versions), refusing a pin older than the installed BDS, then `extensions.prepare()`; `installation.ensure_unmined()` installs Unmined if missing. Upgrades only go through `UpdateManager`: once at Geode start with `updates.auto_update_on_start`, and with `updates.auto_update_if_empty` once the activity tracker has seen no players online for 20 minutes.

Scope: Geode is the admin/control layer (lifecycle, updates, backups, crash relay, HTTP API). In-game features (chat, joins/leaves, whitelist, quests) belong to Amethyst; Geode does not parse player events and reads who is online from Nexuscore.

Environment variables: `CLOUD_SERVICE` (`local` | `gcloud`, selects backup backend), `NEXUSCORE_CLIENT_ID` / `NEXUSCORE_CLIENT_SECRET` (see `.env.example`), `GOOGLE_APPLICATION_CREDENTIALS` for GCS.

CI: `cloudbuild.yml` builds and pushes the `gcloud` image to Artifact Registry and publishes a Pub/Sub deploy message.

## Architecture

- **`src/webserver.py`** — Sanic app. `before_server_start` creates the single `Geode` instance, starts BDS, and registers it with `app.ext.dependency(...)`, so route handlers receive it by declaring a `geode: Geode` parameter. `before_server_stop` calls `Geode.preempt()` (cancels operations, then emits `preemption`) and waits until BDS reports `stopped`.
- **`src/geode.py` (`Geode`)** — top-level orchestrator: holds `BedrockServer`, `ConfigHandler`, `LoopHandler`, `UpdateManager` and the `OperationRunner` (`geode.operations`); implements startup, preemption, scheduled messages, and the periodic loops (declared with `@looper.loop(name, interval, delay)` at class level), which submit operations rather than doing the work.
- **`src/runtimes/`** — `ServerRuntime` (install/update, command, env, version, log prefix), chosen once from `server.runtime` by `get_runtime()`: `BdsRuntime` (plain BDS) or `EndstoneRuntime` (Endstone launcher in its own venv at `server.endstone.path`). A runtime difference outside this package means the base class is missing a method.
- **`src/updates.py` (`UpdateManager`, `geode.updates`)** — applies updates the same way on every runtime: backup (`geode.operations.backup_now()`: the update runs as an operation holding the world lane), snapshot `runtime.rollback_files` (Endstone's BDS files; none on BDS, which reinstalls by version), `runtime.install_versions()`, start; if the server does not reach `started` or a `strict` extension does not load, reinstall the previous versions, restore the snapshot and the world backup. Runtimes never upgrade in `prepare()`: they install what is missing or pinned. Runs as the `update` operation, from `/updates/apply`, the update-when-empty loop and `Geode.start_server()`.
- **`src/extensions/` (`ExtensionManager`, `server.extensions`)** — the extensions in `server.extensions`: Endstone plugins (PyPI or GitHub wheel, installed via `runtime.change_plugins()`, which keeps Endstone's version and runs `uv pip check`) and world-level addons (`addons.py`: packs in `worlds/<level>/behavior_packs|resource_packs/<name>/` with a `.geode-extension.json` marker, enabled in `world_*_packs.json`; never the server root). Same version interface as the runtimes, keyed by extension name, so `UpdateManager` updates them with the server; `prepare()` runs after `runtime.prepare()` on every start. `load_problems()` reads `BedrockServer.startup_log` (`Enabling <plugin>`, BDS pack stack). Unmarked packs and unknown plugins are unmanaged: listed by `GET /extensions`, never changed.
- **`src/parsing.py`** — `default_parsers()` and `parse_line()`; parsers can be limited to statuses (the backup parsers only run during `backup` / `map_update`).
- **`src/server.py` (`BedrockServer`)** — owns the server subprocess (own process group; stops and crashes come from its exit code). Writes commands to stdin (`send_command`) and reads stdout in a task. Each line is matched against a list of `EventParser` regexes; a match emits a named event (`server.start`, `backup.query`, `broadcast.message`, …) through a pyventus `AsyncIOEventEmitter`, handled by `@events.on(...)` methods on the same class. To react to new BDS output, add an `EventParser` and a matching `@events.on` handler; `emit()` is also used internally to trigger behaviour (e.g. `broadcast.*`, `preemption`). Code that needs the answer to a command uses `server.expect(*event_names)` (a future, created before sending; fails with `ServerStopped` if the process exits).
- **Server status**: `BedrockServer.status` is `stopped | starting | started | stopping` and describes only the server. Work in progress is an operation, never a status. `server.saving` is set while the world lane holds saves; the `backup.*` parsers only run then.
- **`src/operations/` (`OperationRunner`, `geode.operations`)** — one queue for `backup`, `map_render`, `restore`, `update`, `start`, `stop`, `restart`. Each `Operation` has an id, state (`queued | running | succeeded | failed | cancelled`), step, triggers, result. Three `Lane`s, served by priority (lifecycle, then backups, then renders) then arrival: **world** (`world.copy_live_world`: `save hold` → `save query` → copy into a snapshot → `save resume`, every wait time-limited, the hold always released; or a whole lifecycle operation), **upload** (zip + upload a snapshot), **render** (unmined on a snapshot). A stop waits only for the world step in progress. A request joins a queued operation of the same kind (an update also a running one). Snapshots (`snapshots.py`) live in `../server/backups/snapshots/`, are reference-counted and the latest is kept; a backup's snapshot carries a `pending-upload` marker until uploaded, so `retry_pending_uploads()` re-uploads after preemption or a crash. Map renders reuse the latest snapshot when nobody played since. `ActivityTracker` (`activity.py`) polls Nexuscore every 60s: online count, `empty_since`, `changed_since(t)` (unreachable counts as changed), `players.*` events. Failed operations are relayed to Discord. Exposed at `GET /operations` and `/operations/<id>`; action routes return `202` with the operation.
- **`src/handlers/`** — `backup.py` (the steps operations use: copy world files truncated to the lengths BDS reports, copy extra files, zip and upload a snapshot, run Unmined on a snapshot), `restoration.py`, `loop.py` (named asyncio loops with interval/delay/repetitions; errors retry after 30s), `relay.py` (Discord relay via Nexuscore), `config.py` (`ConfigHandler`, a dict over the YAML config).
- **`src/cloud_services/`** — `CloudService` ABC; `get_cloud_service()` loads `src.cloud_services.{CLOUD_SERVICE}_service.{Capitalized}Service` dynamically, so a new backend must follow that module/class naming.
- **`src/routes/`** — one Sanic blueprint per area, combined in `routes/__init__.py`. Endpoints document themselves with `sanic_ext.openapi.definition` and validate bodies with `@validate(json=Model)`; request/response models live in `src/models/` and extend `src.utils.base.BaseModel` (pydantic, with `doc_schema()` for OpenAPI).
- **`src/api_client.py`** — `ManagedAPIClient` fetches/caches an OAuth client-credentials token from `http://nexuscore:8000` (expects a `nexuscore` host on the Docker network) and returns an `AuthenticatedClient`.
- **`nexuscore-client/`** — generated by `openapi-python-client` (config in `openapi_config.yaml`); regenerate with `uv run generate-api` rather than hand-editing. Calls look like `some_endpoint.asyncio(client=await self.api.get(), ...)`.
- **`public/minecraft-ui/`** — static web UI served by `routes/minecraft_ui.py` at `/minecraft`.
