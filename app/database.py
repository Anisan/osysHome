# -*- coding: utf-8 -*-
"""Database module, including the SQLAlchemy database object and DB-related utilities."""
import time
import random
import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask_login import current_user
from sqlalchemy.orm import relationship
from sqlalchemy.orm import sessionmaker, scoped_session
from contextlib import contextmanager
from sqlalchemy import create_engine, exc, event

from app.configuration import Config
from .extensions import db
from .logging_config import getLogger


try:
    # the declarative API is a part of the ORM layer since SQLAlchemy 1.4
    from sqlalchemy.orm import declarative_base
except ImportError:
    # however it used to be an extension before SQLAlchemy 1.4
    from sqlalchemy.ext.declarative import declarative_base

Base = declarative_base()

# Alias common SQLAlchemy names
Column = db.Column
relationship = relationship
Model = db.Model

# From Mike Bayer's "Building the app" talk
# https://speakerdeck.com/zzzeek/building-the-app
def parse_int_id(value):
    """Convert request/path id to int or None (psycopg3-safe for Integer columns)."""
    if value is None or value == '' or value == 'None':
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, (str, bytes)):
        text = value.decode() if isinstance(value, bytes) else value
        text = text.strip()
        if text.isdigit() or (text.startswith('-') and text[1:].isdigit()):
            return int(text)
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class SurrogatePK(object):
    """A mixin that adds a surrogate integer 'primary key' column named ``id`` \
        to any declarative-mapped class.
    """

    __table_args__ = {'extend_existing': True}

    id = db.Column(db.Integer, primary_key=True)

    @classmethod
    def get_by_id(cls, record_id):
        """Get record by ID."""
        record_id = parse_int_id(record_id)
        if record_id is not None:
            return db.session.get(cls, record_id)


def reference_col(tablename, nullable=False, pk_name='id', **kwargs):
    """Column that adds primary key foreign key reference.

    Usage: ::

        category_id = reference_col('category')
        category = relationship('Category', backref='categories')
    """
    return db.Column(
        db.ForeignKey('{0}.{1}'.format(tablename, pk_name)),
        nullable=nullable, **kwargs)


# define the database
_is_sqlite = 'sqlite' in (Config.SQLALCHEMY_DATABASE_URI or '')
_engine_kwargs = {
    'pool_size': Config.SQLALCHEMY_POOL_SIZE,
    'max_overflow': Config.SQLALCHEMY_POOL_SIZE + 10,
}
if not _is_sqlite:
    # Внешние СУБД: проверять соединения и пересоздавать после простоя
    _engine_kwargs['pool_pre_ping'] = True
    _engine_kwargs['pool_recycle'] = int(
        getattr(Config, 'SQLALCHEMY_POOL_RECYCLE', None) or 280
    )
else:
    # SQLite: таймаут ожидания блокировки (секунды)
    _engine_kwargs['connect_args'] = {'timeout': 30}

engine = create_engine(Config.SQLALCHEMY_DATABASE_URI, **_engine_kwargs)

# SQLite PRAGMA из config.yaml (database.sqlite.*); WAL по умолчанию
_SQLITE_JOURNAL_MODES = {'DELETE', 'TRUNCATE', 'PERSIST', 'MEMORY', 'WAL', 'OFF'}
_SQLITE_SYNCHRONOUS = {'OFF', 'NORMAL', 'FULL', 'EXTRA', '0', '1', '2', '3'}
_SQLITE_TEMP_STORE = {'DEFAULT', 'FILE', 'MEMORY', '0', '1', '2'}

if 'sqlite' in Config.SQLALCHEMY_DATABASE_URI:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        journal_mode = str(getattr(Config, 'SQLITE_JOURNAL_MODE', None) or 'WAL').upper()
        if journal_mode in _SQLITE_JOURNAL_MODES:
            cursor.execute(f"PRAGMA journal_mode={journal_mode}")

        synchronous = getattr(Config, 'SQLITE_SYNCHRONOUS', None)
        if synchronous is not None and str(synchronous).strip() != '':
            sync_val = str(synchronous).strip().upper()
            if sync_val in _SQLITE_SYNCHRONOUS:
                cursor.execute(f"PRAGMA synchronous={sync_val}")

        temp_store = getattr(Config, 'SQLITE_TEMP_STORE', None)
        if temp_store is not None and str(temp_store).strip() != '':
            temp_val = str(temp_store).strip().upper()
            if temp_val in _SQLITE_TEMP_STORE:
                cursor.execute(f"PRAGMA temp_store={temp_val}")

        cache_size = getattr(Config, 'SQLITE_CACHE_SIZE', None)
        if cache_size is not None:
            cursor.execute(f"PRAGMA cache_size={int(cache_size)}")

        mmap_size = getattr(Config, 'SQLITE_MMAP_SIZE', None)
        if mmap_size is not None:
            cursor.execute(f"PRAGMA mmap_size={int(mmap_size)}")

        wal_autocheckpoint = getattr(Config, 'SQLITE_WAL_AUTOCHECKPOINT', None)
        if wal_autocheckpoint is not None:
            cursor.execute(f"PRAGMA wal_autocheckpoint={int(wal_autocheckpoint)}")

        cursor.close()

Base.metadata.create_all(engine)
Base.metadata.bind = engine
DBSession = sessionmaker(bind=engine)
# Один scoped_session на процесс (не создавать factory на каждый вызов)
_ScopedSession = scoped_session(DBSession)

logger = getLogger('session')

# Функция для логирования SQL-запросов
def log_sql_statement(conn, cursor, statement, parameters, context, executemany):
    if Config.SQLALCHEMY_ECHO:
        logger.debug(f"Executing SQL: {statement} with params: {parameters}")

# Подключаем обработчик к движку SQLAlchemy
@event.listens_for(engine, 'before_cursor_execute')
def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
    log_sql_statement(conn, cursor, statement, parameters, context, executemany)

def model_exists(model_class):
    # The recommended way to check for existence
    import sqlalchemy
    return sqlalchemy.inspect(engine).has_table(model_class.__tablename__)
    # return model_class.metadata.tables[model_class.__tablename__].exists(engine)

def getSession():
    """Return a thread-local session from the module-level scoped_session."""
    return _ScopedSession()


# Глубина вложенности session_scope в текущем потоке (общий scoped_session).
_session_scope_depth = threading.local()


def _scope_depth() -> int:
    return getattr(_session_scope_depth, "depth", 0)


def _scope_depth_inc() -> int:
    depth = _scope_depth() + 1
    _session_scope_depth.depth = depth
    return depth


def _scope_depth_dec() -> int:
    depth = max(0, _scope_depth() - 1)
    _session_scope_depth.depth = depth
    return depth


@contextmanager
def session_scope():
    """When accessing the database, use the following syntax:
    >>> with session_scope() as session:
    >>>     session.query(...)
    :return: the session for accessing the database.

    Reentrant in the same thread: nested scopes share one session;
    commit/close/remove run only on the outermost exit.
    Any exception rolls back and is re-raised (errors are not swallowed).
    """
    session = _ScopedSession()
    depth = _scope_depth_inc()
    try:
        yield session
        if depth == 1:
            session.commit()
    except Exception as e:
        try:
            session.rollback()
        except Exception:
            pass
        logger.exception('No commit has been made, due to the following error: {}'.format(e))
        raise
    finally:
        remaining = _scope_depth_dec()
        if remaining == 0:
            session.close()
            _ScopedSession.remove()


def row2dict(row, timezone: str = None):
    """Converts a database-object to a python dict.
    This function can be used to serialize an object into JSON, as this cannot be
    directly done (but a dict can).
    :param row: any object
    :param timezone: (optional) IANA timezone to convert datetime columns from UTC.
        Defaults to None - timezone of the current user/browser is used (as before).
        Pass 'UTC' when the payload is converted later per client (WebSocket).
    :return: dict
    """
    # None / empty / 'auto' / invalid → get_user_timezone() (same resolver as convert_*)
    utc_tz = ZoneInfo("UTC")
    target_tz = ZoneInfo(resolve_timezone(timezone))
    d = {}
    for column in row.__table__.columns:
        value = getattr(row, column.name)
        # UTC → target timezone for datetime columns
        if isinstance(value, datetime):
            utc_time = value.replace(tzinfo=utc_tz)
            d[column.name] = utc_time.astimezone(target_tz).replace(tzinfo=None)
        else:
            d[column.name] = value
    return d

def convert_utc_to_local(utc_time, timezone:str=None):
    """
    Convert UTC to local time user
    """
    if utc_time is None:
        return None
    timezone = resolve_timezone(timezone)
    if utc_time.tzinfo is None:
        utc_time = utc_time.replace(tzinfo=ZoneInfo("UTC"))
    local_timezone = ZoneInfo(timezone)
    local_time = utc_time.astimezone(local_timezone)
    return local_time.replace(tzinfo=None)

def convert_local_to_utc(local_time, timezone:str=None):
    """
    Convert local time user to UTC
    """
    if local_time is None:
        return None
    timezone = resolve_timezone(timezone)
    local_timezone = ZoneInfo(timezone)
    aware_local_time = local_time.replace(tzinfo=local_timezone)
    utc_time = aware_local_time.astimezone(ZoneInfo("UTC"))
    return utc_time.replace(tzinfo=None)

def get_default_timezone():
    from app.configuration import Config
    return Config.DEFAULT_TIMEZONE

def _is_valid_iana_timezone(name: str) -> bool:
    if not name:
        return False
    try:
        ZoneInfo(str(name))
        return True
    except Exception:
        return False

def _timezone_from_browser():
    """IANA zone from X-Timezone header or osys_tz cookie (web UI)."""
    try:
        from flask import has_request_context, request
        from urllib.parse import unquote
        if not has_request_context():
            return None
        raw = request.headers.get("X-Timezone") or request.cookies.get("osys_tz")
        if not raw:
            return None
        tz = unquote(str(raw).strip())
        if _is_valid_iana_timezone(tz):
            return tz
    except Exception:
        pass
    return None

def resolve_timezone(timezone: str = None) -> str:
    """Normalize to a valid IANA name (never ``auto`` / invalid).

    Explicit valid IANA is kept; ``None`` / empty / ``auto`` / garbage
    fall through to get_user_timezone().
    """
    if timezone is not None:
        tz_str = str(timezone).strip()
        if tz_str and tz_str.lower() != "auto" and _is_valid_iana_timezone(tz_str):
            return tz_str
    return get_user_timezone()

def get_user_timezone() -> str:
    """Resolve UI timezone: explicit user IANA → browser → DEFAULT_TIMEZONE.

    User property ``auto`` (or empty) means prefer browser cookie/header.
    Cron/scheduler must keep using get_default_timezone(), not this helper.
    """
    try:
        if current_user is not None:
            tz = getattr(current_user, "timezone", None)
            if tz:
                tz_str = str(tz).strip()
                if tz_str.lower() != "auto" and _is_valid_iana_timezone(tz_str):
                    return tz_str
    except Exception:
        pass
    browser_tz = _timezone_from_browser()
    if browser_tz:
        return browser_tz
    return get_default_timezone()

def get_now_to_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)
