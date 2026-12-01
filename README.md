[![Mailing list : test](http://img.shields.io/badge/Telegram-blue.svg?style=for-the-badge&logo=telegram)](https://t.me/osysHome)
[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/Anisan/osysHome)
[![Publish Docker image](https://github.com/Anisan/osysHome/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/Anisan/osysHome/actions/workflows/docker-publish.yml)
[![Tests](https://github.com/Anisan/osysHome/actions/workflows/tests.yml/badge.svg)](https://github.com/Anisan/osysHome/actions/workflows/tests.yml)

![header](https://github.com/Anisan/osysHome/blob/master/app/static/assets/images/logo.png?raw=true)

**Language:** **English** | [Русский](README.ru.md)

# osysHome 

osysHome (Object System smartHome) is smart home system developed in Python that offers users flexible and powerful tools to automate and manage their living space. The osysHome system is based on object-oriented programming, which ensures modularity, ease of use and ease of expansion of functionality.

* Support for various communication protocols
* Modular architecture
* Intuitive interface
* Automation and scripts
* Security and privacy
* Extensibility and integration
* Built-in documentation

## Easy install (recommended)

Scripts download the core, recommended plugins, create a venv, install dependencies, and write `config.yaml`. No prior `git clone` is required.

**Windows** — needs Python 3, `curl`, and `tar` (included in Windows 10+):

```bat
curl -L -o install.bat https://raw.githubusercontent.com/Anisan/osysHome/master/install.bat
install.bat
start.bat
```

**Linux / macOS** — needs Python 3, `wget`, and `unzip`:

```bash
wget https://raw.githubusercontent.com/Anisan/osysHome/master/install.sh
chmod +x install.sh
./install.sh
./start.sh
```

Edit `config.yaml` (database and `secret_key`) before production use.

Installed plugins: Modules, Objects, Users, Scheduler, wsServer, Dashboard, Docs.

## Manual install

* git clone https://github.com/Anisan/osysHome.git
* cd osysHome
* Create virtual environment
    * Linux: python3 -m venv venv 
    * Windows: python -m venv venv 
* Activate virtual environment
    * Linux: source venv/bin/activate
    * Windows: venv\Scripts\activate
* pip install -r requirements.txt
* mkdir plugins

## Install recommended modules

* git clone https://github.com/Anisan/osysHome-Modules.git plugins/Modules
* git clone https://github.com/Anisan/osysHome-Objects.git plugins/Objects
* git clone https://github.com/Anisan/osysHome-Users.git plugins/Users
* git clone https://github.com/Anisan/osysHome-Scheduler.git plugins/Scheduler
* git clone https://github.com/Anisan/osysHome-wsServer.git plugins/wsServer
* git clone https://github.com/Anisan/osysHome-Dashboard.git plugins/Dashboard

## Settings

* Create settings file
    * Linux: cp sample_config.yaml config.yaml
    * Windows: copy sample_config.yaml config.yaml
* Change settings db in config.yaml

## Start

* Linux: `./start.sh` or `python3 main.py`
* Windows: `start.bat` or `python main.py`

## Update

* git pull https://github.com/Anisan/osysHome.git
* Restart osysHome

## Install module

* Open directory plugins
* Create directory module
* Copy module in directory module
* Restart osysHome

## Update module

* Copy module in directory module
* Restart osysHome

## Systemd (Linux)

```bash
sudo cp deploy/systemd/osyshome.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now osyshome
```

Unit file: [`deploy/systemd/osyshome.service`](deploy/systemd/osyshome.service)

## Docker

```bash
docker compose up -d
```

Image: [Docker Hub](https://hub.docker.com/r/anisan1981/osyshome). Data volumes — see [`docker-compose.yml`](docker-compose.yml).

## Production (HTTPS + nginx)

Do not expose port `5000` on the router. Use nginx on port 443 in front of the app.

| Resource | Description |
|----------|-------------|
| [`docs/DEPLOY_PRODUCTION.md`](docs/DEPLOY_PRODUCTION.md) | Full guide (TLS, firewall, checks) |
| [`deploy/`](deploy/README.md) | nginx, systemd, Docker overlay configs |
