# osysHome — Документация

**osysHome** (Object System smartHome) — это открытая платформа для автоматизации умного дома на Python. Система построена вокруг объектно-ориентированной модели устройств и расширяется через плагины.

---

## С чего начать

Если вы только знакомитесь с системой, читайте документы в этом порядке:

| Шаг | Документ | Что узнаете |
|-----|----------|-------------|
| 1 | [Установка и первый запуск](getting-started.ru.md) | Как развернуть систему с нуля (`install.bat` / `install.sh` или вручную) |
| 2 | [Конфигурация](configuration.ru.md) | Как настроить `config.yaml` |
| 3 | [Основные концепции](core-concepts.ru.md) | Что такое классы, объекты, свойства и методы |
| 4 | [Связывание свойств с плагинами](binding.ru.md) | Как виртуальные объекты связываются с реальными устройствами |
| 5 | [Веб-интерфейс](web-interface.ru.md) | Как работать с системой через браузер |
| 6 | [Автоматизации](automation.ru.md) | Как создавать сценарии и расписания |
| 7 | [Плагины](plugins.ru.md) | Как устроена система плагинов на высоком уровне |
| 8 | [Разработка плагинов](plugin-development.ru.md) | Как написать собственный плагин |

### Production и эксплуатация

| Документ | Содержание |
|----------|------------|
| [Production-развёртывание (nginx + HTTPS)](DEPLOY_PRODUCTION.ru.md) | TLS, systemd, Docker, Let's Encrypt |
| [Безопасность и доступ](SECURITY_ACCESS.ru.md) | Аутентификация, роли, API-ключи |
| [Конфигурация](configuration.ru.md) | Справочник `config.yaml` |
| [Оптимизация записи на диск](DISK_WRITE_OPTIMIZATION.ru.md) | Raspberry Pi / microSD: логи, BatchWriter, SQLite |

---

## Справочник свойств

| Тема | Документ |
|------|----------|
| Параметры `params` (все типы) | [PARAMS_DOCUMENTATION.md](PARAMS_DOCUMENTATION.md) |
| Тип `enum` | [ENUM_TYPE_USAGE.md](ENUM_TYPE_USAGE.md) |
| Тип `color` | [COLOR_TYPE_USAGE.ru.md](COLOR_TYPE_USAGE.ru.md) |

## UI шаблонов

| Тема | Документ |
|------|----------|
| Content modal (`showContentModal`) | [CONTENT_MODAL.ru.md](CONTENT_MODAL.ru.md) |
| WebSocket UI-биндинги | [WEBSOCKET_UI_BINDINGS.md](WEBSOCKET_UI_BINDINGS.md) |

---

## Архитектура системы

```
osysHome
├── app/                  — ядро системы (Flask, БД, ObjectManager)
│   ├── core/
│   │   ├── main/         — BasePlugin, PluginsHelper, ObjectManager
│   │   ├── lib/          — публичное API: object.py, common.py
│   │   └── models/       — модели БД: Class, Object, Property, Value, Method
│   ├── api/              — REST API
│   └── admin/            — административные маршруты
├── plugins/              — плагины (каждый — отдельная папка)
├── docs/                 — документация (эта папка)
├── config.yaml           — основной файл конфигурации
└── main.py               — точка входа
```

### Ключевые компоненты

- **ObjectManager** — движок, хранящий состояние всех устройств в БД и оперативной памяти  
- **BasePlugin** — базовый класс, от которого наследуют все плагины  
- **PluginsHelper** — обнаружение, загрузка и запуск плагинов при старте  
- **Система плагинов** — механизм расширения для протоколов и интеграций  
- **Web UI** — браузерный интерфейс управления состоянием системы  
- **Триггеры БД** — `__db_triggers__` на моделях, установка в `sync_db` ([DB_TRIGGERS.ru.md](DB_TRIGGERS.ru.md))  


---

## Интеграции

Поддержка интеграций реализуется через плагины.  
Документация по конкретным плагинам находится в самих плагинах: `plugins/<PluginName>/README*.md`.

---

## Системные требования

- Python 3.10+
- SQLite (по умолчанию) или PostgreSQL / MySQL
- Linux / Windows / macOS
- Браузер для веб-интерфейса
