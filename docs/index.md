# osysHome — Documentation

**osysHome** (Object System smartHome) is an open-source Python smart home automation platform. The system is built around an object-oriented device model and extended through plugins.

---

## Getting Started

If you are new to the system, read the documents in this order:

| Step | Document | What you'll learn |
|------|----------|-------------------|
| 1 | [Installation & First Run](getting-started.md) | Deploy from scratch (`install.bat` / `install.sh` or manual) |
| 2 | [Configuration](configuration.md) | How to configure `config.yaml` |
| 3 | [Core Concepts](core-concepts.md) | What classes, objects, properties, and methods are |
| 4 | [Property–Plugin Binding](binding.md) | How virtual objects are linked to real physical devices |
| 5 | [Web Interface](web-interface.md) | How to use the system through a browser |
| 6 | [Automations](automation.md) | How to create scenarios and schedules |
| 7 | [Plugins](plugins.md) | How the plugin system works at a high level |
| 8 | [Plugin Development](plugin-development.md) | How to write your own plugin |

### Production & operations

| Document | What you'll learn |
|----------|-------------------|
| [Production Deploy (nginx + HTTPS)](DEPLOY_PRODUCTION.md) | TLS, systemd, Docker, Let's Encrypt |
| [Security & Access](SECURITY_ACCESS.md) | Authentication, roles, API keys |
| [Configuration](configuration.md) | `config.yaml` reference |
| [Disk write optimization](DISK_WRITE_OPTIMIZATION.md) | Raspberry Pi / microSD: logs, BatchWriter, SQLite |

---

## Property reference

| Topic | Document |
|-------|----------|
| `params` (all types) | [PARAMS_DOCUMENTATION.md](PARAMS_DOCUMENTATION.md) |
| `enum` type | [ENUM_TYPE_USAGE.md](ENUM_TYPE_USAGE.md) |
| `color` type | [COLOR_TYPE_USAGE.md](COLOR_TYPE_USAGE.md) |

## Template UI

| Topic | Document |
|-------|----------|
| Content modal (`showContentModal`) | [CONTENT_MODAL.md](CONTENT_MODAL.md) |
| WebSocket UI bindings | [WEBSOCKET_UI_BINDINGS.md](WEBSOCKET_UI_BINDINGS.md) |

---

## System Architecture

```
osysHome
├── app/                  — core system (Flask, DB, ObjectManager)
│   ├── core/
│   │   ├── main/         — BasePlugin, PluginsHelper, ObjectManager
│   │   ├── lib/          — public API: object.py, common.py
│   │   └── models/       — DB models: Class, Object, Property, Value, Method
│   ├── api/              — REST API
│   └── admin/            — admin routes
├── plugins/              — plugins (each is a separate folder)
├── docs/                 — documentation (this folder)
├── config.yaml           — main configuration file
└── main.py               — entry point
```

### Key Components

- **ObjectManager** — engine that stores all device state in the DB and in-memory cache
- **BasePlugin** — base class inherited by all plugins
- **PluginsHelper** — plugin discovery, loading, and startup
- **Plugin system** — extension mechanism for protocols and integrations
- **Web UI** — browser interface for managing system state
- **DB triggers** — model `__db_triggers__` installed by `sync_db` ([DB_TRIGGERS.md](DB_TRIGGERS.md))

---

## Integrations

Integration support is implemented via plugins.  
Plugin-specific setup is documented inside each plugin directory under `plugins/<PluginName>/README*.md`.

---

## System Requirements

- Python 3.10+
- SQLite (default) or PostgreSQL / MySQL
- Linux / Windows / macOS
- A browser for the web interface
