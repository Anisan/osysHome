# Installation & First Run

This section describes how to set up osysHome from scratch through to the web UI.

The fastest path is `install.bat` / `install.sh`: they download the core, recommended plugins, create a venv, install dependencies, and write `config.yaml`. No manual `git clone` is required.

---

## Easy install (recommended)

### Prerequisites

| OS | Needed beforehand |
|----|-------------------|
| Windows 10+ | Python 3, `curl`, `tar` (built-in) |
| Linux / macOS | Python 3, `wget`, `unzip` |

Git is **not** required for this method.

### Windows

```bat
curl -L -o install.bat https://raw.githubusercontent.com/Anisan/osysHome/master/install.bat
install.bat
start.bat
```

The script creates an `osysHome` folder, changes into it, downloads the master archive, and installs dependencies and plugins.

### Linux / macOS

```bash
wget https://raw.githubusercontent.com/Anisan/osysHome/master/install.sh
chmod +x install.sh
./install.sh
./start.sh
```

### What the script does

1. Downloads and extracts the osysHome repository  
2. Creates a `venv` and installs `requirements.txt`  
3. Downloads plugins: Modules, Objects, Users, Scheduler, wsServer, Dashboard, Docs  
4. Copies `sample_config.yaml` → `config.yaml`  

Edit `config.yaml` (database, `secret_key`) before production. Then continue from [section 7](#7-first-run) (open the UI).

---

## Manual install

Use the steps below if you want full control or already have a clone of the repository.

### 1. System Requirements

- **Python 3.10 or newer**
- **Git**
- OS: Linux, Windows 10+, macOS
- ~200 MB free disk space
- Network access (for plugins that work with external APIs)

---

### 2. Get the Source Code

```bash
git clone https://github.com/Anisan/osysHome.git
cd osysHome
```

> If you downloaded an archive — simply extract it and navigate to the project folder.

---

### 3. Create a Virtual Environment

It is recommended to install dependencies in an isolated virtual environment:

**Linux / macOS:**
```bash
python3 -m venv venv
source venv/bin/activate
```

**Windows (PowerShell):**
```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
```

After activation you will see `(venv)` at the beginning of your terminal prompt.

---

### 4. Install Dependencies

```bash
pip install -r requirements.txt
```

Installation takes 1–5 minutes depending on your internet speed. Once complete, all core libraries will be available.

---

### 5. Prepare Plugin Directory

Create the `plugins` directory if it does not exist yet:

```bash
mkdir plugins
```

> Plugin-specific installation instructions are documented in each plugin directory (`plugins/<PluginName>/README*.md`).

---

### 6. Create Configuration File

Copy the configuration template:

**Linux / macOS:**
```bash
cp sample_config.yaml config.yaml
```

**Windows:**
```powershell
Copy-Item sample_config.yaml config.yaml
```

Then open `config.yaml` in any text editor and review the essential settings:

```yaml
application:
  default_language: 'en'         # interface language
  default_timezone: 'Europe/Moscow'
  secret_key: 'replace-with-your-secret'  # must be changed!
  app_port: 5000

database:
  db_name: 'app.db'              # SQLite database, created automatically
```

All configuration parameters are described in detail in the [Configuration](configuration.md) section.

---

## 7. First Run

```bash
python main.py
```

On the first run the system automatically:
1. Creates the `app.db` database (SQLite)
2. Applies all schema migrations
3. Loads and initializes all active plugins
4. Starts the web server on the port defined in `config.yaml` (default **5000**)

You will see output similar to this in the terminal:

```
INFO  [main] Starting osysHome...
INFO  [PluginsHelper] Loading plugins...
INFO  [PluginName] Plugin initialized
...
INFO  [main] Running on http://0.0.0.0:5000
```

---

## 8. Log In

Open a browser and navigate to:

```
http://localhost:5000
```

On the first run you will be prompted to create an administrator account. Enter a login and password — they will be saved in the database.

> After creating the account you will be taken to the main web interface.

---

## 9. Next Steps

| Task | Document |
|------|----------|
| Configure system parameters | [Configuration](configuration.md) |
| Understand objects and properties | [Core Concepts](core-concepts.md) |
| Configure and use plugins | [Plugins](plugins.md) |
| Create an automation | [Automations](automation.md) |

---

## Running as a System Service (Linux)

If you want osysHome to start automatically when the server boots, use the ready-made unit:

```bash
sudo cp deploy/systemd/osyshome.service /etc/systemd/system/
# Edit User, WorkingDirectory, ExecStart if not using /opt/osyshome
sudo systemctl daemon-reload
sudo systemctl enable --now osyshome
sudo systemctl status osyshome
```

Unit file: [`deploy/systemd/osyshome.service`](../deploy/systemd/osyshome.service)

For HTTPS, nginx, and firewall: [Production Deploy](DEPLOY_PRODUCTION.md).

In `config.yaml`, specify the service name if you want to manage it from the UI:

```yaml
service:
  autorestart: true
  name: 'osyshome'
```
