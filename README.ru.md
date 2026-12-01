[![Mailing list : test](http://img.shields.io/badge/Telegram-blue.svg?style=for-the-badge&logo=telegram)](https://t.me/osysHome)
[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/Anisan/osysHome)
[![Publish Docker image](https://github.com/Anisan/osysHome/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/Anisan/osysHome/actions/workflows/docker-publish.yml)
[![Tests](https://github.com/Anisan/osysHome/actions/workflows/tests.yml/badge.svg)](https://github.com/Anisan/osysHome/actions/workflows/tests.yml)

![header](https://github.com/Anisan/osysHome/blob/master/app/static/assets/images/logo.png?raw=true)

**Язык:** [English](README.md) | **Русский**

# osysHome

osysHome (Object System smartHome) — система умного дома на Python с гибкими инструментами автоматизации и управления. В основе — объектно-ориентированная модель: модульность, удобство использования и простое расширение функциональности.

* Поддержка различных протоколов связи
* Модульная архитектура
* Понятный интерфейс
* Автоматизация и сценарии
* Безопасность и приватность
* Расширяемость и интеграции
* Встроенная документация

## Быстрая установка (рекомендуется)

Скрипты сами скачивают ядро и рекомендуемые плагины, создают venv, ставят зависимости (включая `requirements.txt` плагинов) и создают `config.yaml`. Предварительный `git clone` не нужен.

**Windows** — нужны Python 3, `curl` и `tar` (есть в Windows 10+):

```bat
curl -L -o install.bat https://raw.githubusercontent.com/Anisan/osysHome/master/install.bat
install.bat
start.bat
```

**Linux / macOS** — нужны Python 3, `wget` и `unzip`:

```bash
wget https://raw.githubusercontent.com/Anisan/osysHome/master/install.sh
chmod +x install.sh
./install.sh
./start.sh
```

Перед продакшеном отредактируйте `config.yaml` (БД и `secret_key`).

Устанавливаемые плагины: Modules, Objects, Users, Scheduler, wsServer, Dashboard, Docs.

## Ручная установка

* git clone https://github.com/Anisan/osysHome.git
* cd osysHome
* Создать виртуальное окружение
    * Linux: python3 -m venv venv
    * Windows: python -m venv venv
* Активировать виртуальное окружение
    * Linux: source venv/bin/activate
    * Windows: venv\Scripts\activate
* pip install -r requirements.txt
* mkdir plugins

## Установка рекомендуемых модулей

* git clone https://github.com/Anisan/osysHome-Modules.git plugins/Modules
* git clone https://github.com/Anisan/osysHome-Objects.git plugins/Objects
* git clone https://github.com/Anisan/osysHome-Users.git plugins/Users
* git clone https://github.com/Anisan/osysHome-Scheduler.git plugins/Scheduler
* git clone https://github.com/Anisan/osysHome-wsServer.git plugins/wsServer
* git clone https://github.com/Anisan/osysHome-Dashboard.git plugins/Dashboard
* git clone https://github.com/Anisan/osysHome-Docs.git plugins/Docs

## Настройки

* Создать файл конфигурации
    * Linux: cp sample_config.yaml config.yaml
    * Windows: copy sample_config.yaml config.yaml
* Настроить параметры БД в config.yaml

## Запуск

* Linux: `./start.sh` или `python3 main.py`
* Windows: `start.bat` или `python main.py`

## Обновление

* git pull https://github.com/Anisan/osysHome.git
* Перезапустить osysHome

## Установка модуля

* Открыть каталог plugins
* Создать каталог модуля
* Скопировать модуль в этот каталог
* Перезапустить osysHome

## Обновление модуля

* Скопировать модуль в каталог модуля
* Перезапустить osysHome

## Systemd (Linux)

```bash
sudo cp deploy/systemd/osyshome.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now osyshome
```

Unit-файл: [`deploy/systemd/osyshome.service`](deploy/systemd/osyshome.service)

## Docker

```bash
docker compose up -d
```

Образ: [Docker Hub](https://hub.docker.com/r/anisan1981/osyshome). Тома данных — см. [`docker-compose.yml`](docker-compose.yml).

## Production (HTTPS + nginx)

Не открывайте порт `5000` на роутере. Перед приложением используйте nginx на порту 443.

| Ресурс | Описание |
|--------|----------|
| [`docs/DEPLOY_PRODUCTION.ru.md`](docs/DEPLOY_PRODUCTION.ru.md) | Полное руководство (TLS, firewall, проверки) |
| [`deploy/`](deploy/README.md) | Конфиги nginx, systemd, Docker overlay |
