<p align="center">
  <img src="public/geode_logo.png" alt="Geode Logo" width="200"/>
</p>

<h1 align="center">Geode</h1>

<p align="center">
  <strong>A wrapper for Minecraft Bedrock Dedicated Server</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Minecraft-Bedrock%20Edition-green?style=flat" alt="Minecraft Bedrock"/>
  <img src="https://img.shields.io/badge/Python-3.11+-blue?style=flat" alt="Python 3.11+"/>
  <img src="https://img.shields.io/badge/Docker-Ready-2496ED?style=flat&logo=docker" alt="Docker Ready"/>
</p>

---

## What is Geode?

Geode wraps the official **Bedrock Dedicated Server**, giving you vanilla gameplay with extensive management features: automatic backups, scheduled restarts, live map rendering, and a REST API for control.

## Features

| Feature                     | Status                |
|-----------------------------|-----------------------|
| Auto-update Bedrock Server  | ✅                     |
| Scheduled automatic backups | ✅                     |
| Cloud storage (GCS, S3)     | ✳️ (GCS only)         |
| Restore backups             | ✅                     |
| Map rendering via Unmined   | ✅                     |
| Scheduled server restarts   | ✅                     |
| REST API for server control | ✅                     |
| Discord relay integration   | 🚧 Under construction |
| Web GUI dashboard           | 🚧 Under construction |
| Player statistics tracking  | 🚧 Under construction |

---

## Quick Start

### Prerequisites

- Docker & Docker Compose
- (Optional) Google Cloud or AWS account for cloud backups

### Run with Docker Compose (Recommended)

```bash
# Clone the repository
git clone https://github.com/your-org/geode.git
cd geode

# Create your config file
cp config.default.yml config.yml

# Edit configuration
nano config.yml

# Start the server
docker-compose up -d
```

Geode will automatically download the latest Bedrock Dedicated Server and start it on port `19132`.

### Run with Docker

```bash
# Build the image
docker build -t geode .

# Run with local backups
docker run -d \
  -p 19132:19132/udp \
  -p 19132:19132/tcp \
  -p 8000:8000 \
  -v ./config.yml:/geode/config.yml \
  -v ./server:/server \
  geode

# Run with Google Cloud backups
docker build --build-arg CLOUD_SERVICE=gcloud -t geode:gcloud .
docker run -d \
  -e GOOGLE_APPLICATION_CREDENTIALS=/credentials/keyfile.json \
  -v /path/to/keyfile.json:/credentials/keyfile.json \
  -p 19132:19132/udp \
  -p 8000:8000 \
  geode:gcloud
```

---

## Configuration

### Main Configuration

Edit `config.yml` to configure backups, restarts, Discord relay, and other settings. See `config.default.yml` for all available options.

### Server Runtime (BDS or Endstone)

Geode runs plain Bedrock Dedicated Server by default. It can instead run BDS through [Endstone](https://github.com/EndstoneMC/endstone), which keeps vanilla gameplay and adds a plugin API:

```yaml
server:
  runtime: endstone   # or: bds (default)
  bds:
    version: null      # runtime: bds. null follows the latest release; "1.26.70.3" holds it
  endstone:
    version: null      # runtime: endstone. null follows the latest release; "0.11.17" holds it
```

Endstone lives in its own virtual environment at `/endstone`. Mount a volume there so it survives image rebuilds:

```bash
-v geode-endstone:/endstone
```

With Endstone, the BDS version follows the Endstone release, so a new Mojang release is only installed once Endstone supports it.

Updates on either runtime (on Geode start with `updates.auto_update_on_start`, when the server has been empty for 20 minutes with `updates.auto_update_if_empty`, or through `POST /updates/apply`) go through one flow: back up the world, install, start, and if the server does not start, reinstall the previous version and restore the world backup. On Endstone the BDS files are snapshotted first and restored too. `GET /updates` shows the installed, available and pinned versions and the last result. Geode refuses to start on a pin older than the installed BDS, since a world opened by a newer BDS may not load on an older one. Endstone sends Sentry crash reports and bStats usage statistics by default.

### Extensions (plugins and addons)

Geode installs, pins, updates and removes the extensions listed under `server.extensions`:

```yaml
server:
  extensions:
    - name: endweave            # lets clients on other protocol versions join
      kind: plugin              # Endstone plugin: needs runtime: endstone
      source: {pypi: endstone-endweave}
    - name: amethyst
      kind: addon               # behaviour/resource packs
      source: {github: ProtocolPav/amethyst, asset: "amethyst-v*.zip"}
      version: null             # null follows the latest release; "2.20.1" pins it
      strict: true              # roll an update back if it does not load afterwards
      load_check:               # optional log patterns (regular expressions)
        expect: '\[Amethyst\] Loaded'
        errors: '\[Amethyst\] Error loading'
```

- **Plugins** come from PyPI or a wheel in a GitHub release, and are installed into Endstone's environment together with Endstone, so an incompatible plugin fails the install before anything changes.
- **Addons** come from a GitHub release (`.zip`, `.mcaddon` or `.mcpack`). They are installed into the world (`worlds/<level-name>/behavior_packs/` and `resource_packs/`), never at the server root, and enabled in the world's `world_behavior_packs.json` / `world_resource_packs.json`.
- Each start installs what is missing or pinned and removes extensions with `enabled: false`. Updates go through the update flow with the server (`GET /updates`, `POST /updates/apply`).
- After an update Geode checks each extension loaded: Endstone logs `Enabling <plugin>`, and BDS lists each behaviour pack in its pack stack. A `strict` extension that did not load rolls the update back; the others are reported in the update result.
- A GitHub release may carry a `target.json` asset naming the oldest BDS it runs on (`{"minecraft": "1.26.34"}`), as Amethyst's releases do. Geode passes over releases for a newer BDS than the server runs, and refuses to install a pinned one. The same file at the root of the release zip is checked on install.
- `load_check` adds the extension's own log lines to the check: a line that must appear (`expect`) and lines that mean it failed (`errors`).
- `GET /extensions` lists the managed extensions with their state and load problems, and the plugins and packs installed by hand, which Geode never changes. Removing an entry from the list leaves what it installed in place.
- Set `GITHUB_TOKEN` for a higher GitHub API rate limit if you use many GitHub sources.

### Custom Map Rendering

Geode uses [Unmined](https://unmined.net/) for world map rendering. Customize via Docker volumes:

```bash
# Custom map styles (replace entire /map directory)
-v ./my-map-configs:/map

# Custom block styles for rendering
-v ./custom.blockstyles.txt:/unmined/config/custom.blockstyles.txt
```

### Server Properties

Standard Bedrock server files are located in `/server`:
- `server.properties` - Server configuration
- `allowlist.json` - Whitelisted players
- `permissions.json` - Operator permissions
- `endstone.toml`, `plugins/` - Endstone configuration and plugins (runtime `endstone` only)

---

## API Reference

> ⚠️ **NEVER expose port 8000 to the internet!**
> 
> The API has no authentication (as of now) and provides full server control. Instead, run a web GUI that connects to port 8000 locally, or place behind a reverse proxy with proper authentication.

### Common Endpoints

```http
GET  /info              # Server status, version, uptime
POST /controls/start    # Start the server
POST /controls/stop     # Stop the server
POST /controls/restart  # Restart the server
GET  /controls/logs     # Live log stream (SSE)
GET  /updates           # Installed, available and pinned versions, last update result
POST /updates/apply     # Apply the available update (backup first, rollback on Endstone)
```

Full API documentation available at `/api/docs` when the server is running.

---

## Roadmap
The goal for Geode is to be super easy to install and run. As of now, it is quite involved. There is also currently no GUI to manage your server.

These are *some* future roadmap items, in no particular order:
- [ ] Simple Web GUI dashboard
- [ ] World management
- [ ] Run multiple BDS instances at once
- [ ] Resource & Behaviour Pack management
- [ ] Automated crash recovery improvements
- [ ] Local database for config instead of `config.yml`
- [ ] Server & Geode statistics (Backup times, Server load, etc.)
- [ ] More Cloud Storage options (Google Drive, Dropbox?)
- [ ] Simple, lightweight plugin support (For extensive game management, use Mojang's Scripting API)
- [ ] Automatically update and install [Amethyst](https://github.com/ProtocolPav/amethyst), an addon designed to work together
- [ ] Support for No-[Nexuscore](https://github.com/ProtocolPav/nexuscore)

---

## Acknowledgments

- [Bedrock Dedicated Server](https://www.minecraft.net/en-us/download/server/bedrock) by Mojang
- [Endstone](https://github.com/EndstoneMC/endstone) as an optional server runtime
- [Unmined](https://unmined.net/) for map rendering
- [Sanic](https://sanic.readthedocs.io/) async web framework
