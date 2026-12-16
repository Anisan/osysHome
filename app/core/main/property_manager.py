"""PropertyManager: decode/encode, history, value persistence."""
from __future__ import annotations

import datetime
import json
from enum import Enum
from typing import Optional

from dateutil import parser
from dateutil.parser._parser import ParserError
from flask_login import current_user
from sqlalchemy import delete

from app.configuration import Config
from app.database import (
    session_scope,
    get_now_to_utc,
    convert_local_to_utc,
    convert_utc_to_local,
)
from app.core.lib.constants import SYSTEM_STATS_SOURCE
from app.core.lib.common import incrementCoreSystemStatsMetric
from app.core.lib.history_optimize import (
    parse_optimize_config,
    should_save_history_on_write,
    plan_rollup,
    rollup_needed,
)
from app.core.lib.converters.color_value import (
    parse as parse_color_value,
    to_universal as to_universal_color,
    from_universal as from_universal_color,
    encode as encode_color_value,
    decode as decode_color_value,
    detect_format as detect_color_format,
    merge_xy_luminance,
)
from app.core.models.Clasess import Value, History
from app.core.main.batch_writer import ValueUpdate, _batch_writer
from app.core.main.execution_source import _append_username_to_source
from app.logging_config import getLogger

_logger = getLogger('object')


class TypeOperation(Enum):
    """ Type operation """
    Get = "get"
    Set = "set"
    Call = "call"
    Edit = "edit"

_USERS_ADMIN_SET_PROPERTIES = frozenset({
    'role', 'password', 'apikey', 'home_page', 'timezone', 'image', 'lastLogin',
})

class PropertyManager():
    """
    Initializes an ObjectManager instance with the given parameters.

    Args:
        object_id (int): The ID of the object.
        property (Property): The property object containing property details.
        value (Value): The value object containing value details or None.

    Attributes:
        property_id: ID of the property.
        value_id: ID of the value if exists, otherwise None.
        name: Name of the property.
        description: Description of the property.
        object_id: ID of the object.
        object_name: Name of the object (for logging).
        history: History count of the property or 0 if not specified.
        changed: Timestamp when the value was changed, None if no value.
        method: Method associated with the property (initialized to None).
        linked: List of linked items if exists, None otherwise.
        source: Source of the value if exists, None otherwise.
        __value: Decoded value of the property.
        type: Type of the property.
        count_read: Count of read operations (initialized to 0).
        count_write: Count of write operations (initialized to 0).
        readed: Timestamp of when the property was last read (UTC).
    """
    def __init__(self, object_id:int, property: Property, value: Value, object_name: str = None):
        self.property_id = property.id
        self.value_id = value.id if value else None
        self.name = property.name
        self.description = property.description
        self.object_id = object_id
        self.object_name = object_name or 'Unknown'
        self.history = property.history or 0
        self.changed = value.changed if value else None
        self.method = None
        self.linked = None
        self.source = value.source if value else None
        if value and value.linked:
            links = value.linked.split(',')
            self.linked = links
        self.__value = None
        self.type = property.type
        self.params = None
        self._last_db_history_at = None  # момент последней записи в History (write-фильтры)
        # Parse params from JSON if exists
        if property.params:
            try:
                self.params = json.loads(property.params) if isinstance(property.params, str) else property.params
            except Exception:
                self.params = None
        
        # Extract common parameters
        self.icon = None
        self.color = None
        self.sort_order = None
        self.default_value = None
        self.read_only = False
        self.protected = False
        
        if self.params and isinstance(self.params, dict):
            self.icon = self.params.get('icon')
            self.color = self.params.get('color')
            self.sort_order = self.params.get('sort_order')
            self.default_value = self.params.get('default_value')
            self.read_only = self.params.get('read_only', False)
            self.protected = bool(self.params.get('protected', False))
        
        if value:
            self.__value = self._decodeValue(value.value, True)
        # Note: if value is None (no record in DB), default_value will be used in getValue()
            
        self.count_read = 0
        self.count_write = 0
        self.readed = get_now_to_utc()
        self._history: list[dict] = []

    def _get_color_scales(self):
        return {
            "hue_scale": self.params.get("hue_scale", 360) if self.params else 360,
            "sat_scale": self.params.get("sat_scale", 100) if self.params else 100,
            "color_temp_unit": self.params.get("color_temp_unit", "kelvin") if self.params else "kelvin",
        }

    def _get_color_read_format(self):
        if self.params and self.params.get("read_format"):
            return str(self.params.get("read_format")).lower()
        return "canonical"

    def _ensure_universal_color(self, value):
        """Приводит legacy/строковое значение к универсальному dict для type=color."""
        if value is None or value == "None" or value == "":
            return None
        if isinstance(value, dict):
            try:
                return to_universal_color(value)
            except Exception:
                return value
        try:
            return decode_color_value(value)
        except Exception:
            parsed_color = parse_color_value(value, write_format="auto", scales=self._get_color_scales())
            return to_universal_color(parsed_color)

    def _color_to_output(self, value, read_format=None):
        if value is None:
            return None
        if isinstance(value, str) or (isinstance(value, dict) and "rgb" not in value and "xy" not in value):
            value = self._ensure_universal_color(value)
        target_format = (read_format or self._get_color_read_format() or "canonical").lower()
        return from_universal_color(value, target_format, scales=self._get_color_scales())

    def getColorValue(self, read_format=None):
        return self._color_to_output(self.__value, read_format=read_format)

    def _format_output_value(self, value):
        """Форматирует внутреннее значение для выдачи наружу (get/history)."""
        if value is None:
            return None
        if self.type == 'color':
            return self._color_to_output(value)
        if self.type == 'datetime':
            try:
                return convert_utc_to_local(value)
            except Exception as ex:
                _logger.exception(ex)
        return value

    def _decodeValue(self, value, init=False):
        if value is None:
            return None
        converted_value = None
        # Конвертация строки в указанный тип
        try:
            if value == 'None':
                converted_value = None
            elif self.type == "int":
                if value != '':
                    try:
                        converted_value = int(value)
                    except ValueError:
                        if init:
                            try:
                                converted_value = int(float(value))
                            except (TypeError, ValueError):
                                _logger.warning(
                                    f"Error parsing int during initialization ({self.object_name}.{self.name}, value={value})",
                                    exc_info=True,
                                )
                                converted_value = value
                        else:
                            raise
                    # Validate min/max if specified
                    if not init and self.params:
                        min_val = self.params.get('min')
                        max_val = self.params.get('max')
                        if min_val is not None and converted_value < min_val:
                            raise ValueError(f"Value {converted_value} is less than minimum {min_val}")
                        if max_val is not None and converted_value > max_val:
                            raise ValueError(f"Value {converted_value} is greater than maximum {max_val}")
                        # Validate step/discreteness if specified
                        if 'step' in self.params:
                            step = self.params['step']
                            if step > 0:
                                base = self.params.get('min', 0)
                                if (converted_value - base) % step != 0:
                                    raise ValueError(
                                        f"Value {converted_value} is not aligned with step {step} "
                                        f"(base: {base}). Allowed values: {base}, {base+step}, {base+2*step}..."
                                    )
                else:
                    converted_value = None
            elif self.type == "float":
                if value != '':
                    converted_value = float(value)
                    # Apply decimals rounding if specified
                    if self.params and 'decimals' in self.params:
                        decimals = int(self.params['decimals'])
                        converted_value = round(converted_value, decimals)
                    # Validate min/max if specified
                    if not init and self.params:
                        min_val = self.params.get('min')
                        max_val = self.params.get('max')
                        if min_val is not None and converted_value < float(min_val):
                            raise ValueError(f"Value {converted_value} is less than minimum {min_val}")
                        if max_val is not None and converted_value > float(max_val):
                            raise ValueError(f"Value {converted_value} is greater than maximum {max_val}")
                        # Validate step/discreteness if specified
                        if 'step' in self.params:
                            step = float(self.params['step'])
                            if step > 0:
                                base = float(self.params.get('min', 0.0))
                                remainder = abs((converted_value - base) % step)
                                # Account for floating point precision errors
                                if remainder > 1e-9 and abs(remainder - step) > 1e-9:
                                    raise ValueError(
                                        f"Value {converted_value} is not aligned with step {step} (base: {base})"
                                    )
                else:
                    converted_value = None
            elif self.type == "str":
                converted_value = value
                # Validate regexp if specified
                if not init and self.params and 'regexp' in self.params:
                    import re
                    pattern = self.params['regexp']
                    if not re.match(pattern, str(converted_value)):
                        raise ValueError(f"Value '{converted_value}' does not match pattern '{pattern}'")
            elif self.type == "datetime":
                if isinstance(value, str):
                    converted_value = parser.parse(value)
                else:
                    converted_value = value
                if converted_value and not init:
                    converted_value = convert_local_to_utc(converted_value)
            elif self.type == "dict":
                if isinstance(value, dict):
                    converted_value = value
                else:
                    converted_value = json.loads(value)
            elif self.type == "list":
                if isinstance(value, list):
                    converted_value = value
                else:
                    converted_value = json.loads(value)
            elif self.type == "bool":
                if isinstance(value, str):
                    if value.lower() in ['true', '1', 't', 'y', 'yes', 'on']:
                        converted_value = True
                    elif value.lower() in ['false', '0', 'f', 'n', 'no', 'off']:
                        converted_value = False
                    else:
                        raise ValueError(f"Invalid boolean value: {value}")
                else:
                    converted_value = bool(value)
            elif self.type == "enum":
                # For enum, validate against allowed values
                # При динамическом options_source whitelist только в UI — не требуем enum_values
                converted_value = value
                if (
                    not init
                    and self.params
                    and not self.params.get("options_source")
                    and "enum_values" in self.params
                ):
                    enum_values = self.params['enum_values']
                    if enum_values and isinstance(enum_values, dict):
                        if str(converted_value) not in enum_values:
                            raise ValueError(f"Value '{converted_value}' is not in allowed enum values: {list(enum_values.keys())}")
                    else:
                        _logger.warning(f"Property {self.name}: enum_values is not a dict or empty")
            elif self.type == "color":
                if init:
                    converted_value = self._ensure_universal_color(value)
                else:
                    write_format = "auto"
                    if self.params and self.params.get("write_format"):
                        write_format = str(self.params.get("write_format")).lower()
                    if write_format != "auto":
                        detected = detect_color_format(value)
                        if detected not in ("canonical", write_format):
                            raise ValueError(
                                f"Color write format mismatch for '{self.name}': expected '{write_format}', got '{detected}'"
                            )
                    parsed_color = parse_color_value(value, write_format=write_format, scales=self._get_color_scales())
                    if not init and self.__value not in (None, 'None', ''):
                        try:
                            existing_color = self._ensure_universal_color(self.__value)
                            parsed_color = merge_xy_luminance(parsed_color, existing_color)
                        except Exception:
                            pass
                    converted_value = to_universal_color(parsed_color)
            else:
                converted_value = value
            
            # Universal validation - allowed_values (works for any type except enum which has enum_values)
            if not init and self.params and 'allowed_values' in self.params and self.type != 'enum':
                allowed = self.params['allowed_values']
                if not isinstance(allowed, list):
                    _logger.warning(f"Property {self.name}: allowed_values must be a list, got {type(allowed)}")
                else:
                    # For numeric/bool types, compare values directly
                    if self.type in ['int', 'float', 'bool']:
                        if converted_value not in allowed:
                            raise ValueError(
                                f"Value {converted_value} is not in allowed values: {allowed}"
                            )
                    else:
                        # For string-like types and others, compare as strings
                        if str(converted_value) not in [str(v) for v in allowed]:
                            raise ValueError(
                                f"Value '{converted_value}' is not in allowed values: {allowed}"
                            )
        except (ParserError, json.JSONDecodeError) as ex:
            # Parsing errors (datetime, JSON) should be handled gracefully during init
            if init and self.type == "color":
                try:
                    converted_value = self._ensure_universal_color(value)
                except Exception as color_ex:
                    _logger.warning(
                        f"Error parsing color during initialization ({self.object_name}.{self.name}, value={value}): {color_ex}",
                        exc_info=True,
                    )
                    converted_value = value
            elif init:
                _logger.warning(
                    f"Error parsing value during initialization ({self.object_name}.{self.name}, type={self.type}, value={value}): {str(ex)}",
                    exc_info=True
                )
                # During initialization, return the original value if parsing fails
                converted_value = value
            else:
                # During set operations, raise the exception to prevent invalid values
                _logger.error(
                    f"Error parsing value ({self.object_name}.{self.name}, type={self.type}, value={value}): {str(ex)}",
                    exc_info=True
                )
                raise ValueError(f"Failed to parse value '{value}' for property '{self.name}': {str(ex)}") from ex
        except ValueError as ex:
            if init:
                _logger.warning(
                    f"Error validating value during initialization ({self.object_name}.{self.name}, type={self.type}, value={value}): {str(ex)}",
                    exc_info=True,
                )
                converted_value = value
            else:
                raise
        except Exception as ex:
            # Other errors (parsing, type conversion) are logged but we don't want to silently fail
            # If init=True, we might want to be more lenient (e.g., during initialization from DB)
            if init and self.type == "color":
                try:
                    converted_value = self._ensure_universal_color(value)
                except Exception as color_ex:
                    _logger.warning(
                        f"Error decoding color during initialization ({self.object_name}.{self.name}, value={value}): {color_ex}",
                        exc_info=True,
                    )
                    converted_value = value
            elif init:
                _logger.warning(
                    f"Error decoding value during initialization ({self.object_name}.{self.name}, value={value}): {str(ex)}",
                    exc_info=True
                )
                # During initialization, return the original value if conversion fails
                converted_value = value
            else:
                # During set operations, raise the exception to prevent invalid values
                _logger.error(
                    f"Error decoding value ({self.object_name}.{self.name}, value={value}): {str(ex)}",
                    exc_info=True
                )
                raise ValueError(f"Failed to decode value '{value}' for property '{self.name}': {str(ex)}") from ex
        return converted_value

    def _encodeValue(self, value=None):
        # convert to string
        if value is None:
            value = self.__value
        if value is None:
            return 'None'
        try:
            if self.type == "int":
                return str(value)
            elif self.type == "float":
                return str(value)
            elif self.type == "str":
                return str(value)
            elif self.type == "datetime":
                return value.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            elif self.type == "dict":
                return json.dumps(value)
            elif self.type == "list":
                return json.dumps(value)
            elif self.type == "enum":
                return str(value)
            elif self.type == "color":
                return encode_color_value(value)
            else:
                return value
        except Exception as ex:
            _logger.exception(ex, exc_info=True)
        return str(value)

    def _saveValue(self, save_history:bool=None, history_only:bool=False, history_changed:datetime.datetime=None, history_source:str=None, history_value=None, explicit_date:bool=False):
        if self.value_id is None:
            with session_scope() as session:
                valRec = Value()
                valRec.object_id = self.object_id
                valRec.name = self.name
                session.add(valRec)
                session.commit()
                self.value_id = valRec.id

        if history_only:
            # Режим только истории - используем переданные параметры
            stringValue = self._encodeValue(history_value) if history_value is not None else 'None'
            changed_dt = history_changed
            source_str = history_source or ''
        else:
            # Обычный режим - используем текущие значения
            stringValue = self._encodeValue()
            changed_dt = self.changed
            source_str = self.source

        # Определяем, нужно ли сохранять историю
        should_save_history = False
        if (self.history > 0 and (save_history is None or save_history)) or \
           (self.history < 0 and save_history is not None and save_history):
            should_save_history = True

        # Proxy fan-out is an internal "mirror" of a real source change.
        # Do not create History records for proxy-origin updates unless
        # explicitly requested by the caller.
        if (
            should_save_history
            and save_history is None
            and isinstance(source_str, str)
            and source_str.startswith("proxy:")
        ):
            should_save_history = False

        if should_save_history:
            self._last_db_history_at = changed_dt or get_now_to_utc()

        is_internal = (source_str == SYSTEM_STATS_SOURCE)

        value_update = ValueUpdate(
            value_id=self.value_id,
            value=stringValue,
            changed=changed_dt,
            source=source_str,
            save_history=should_save_history,
            history_value=stringValue if should_save_history else None,
            history_only=history_only,
            explicit_date=explicit_date,
            internal=is_internal
        )

        # Добавляем в батчер (асинхронная запись)
        _batch_writer.add(value_update)

    def cleanHistory(self):
        """Чистит историю по дням и применяет in-place rollup из params.history_optimize.

        Returns:
            dict: deleted, all, optimized_deleted, optimized_inserted
        """
        empty = {
            "deleted": 0,
            "all": 0,
            "optimized_deleted": 0,
            "optimized_inserted": 0,
        }
        if self.value_id is None:
            return empty

        with session_scope() as session:
            count = session.query(History).where(History.value_id == self.value_id).count()
            deleted_count = 0
            if self.history != 0:
                period = abs(self.history)
                dt = get_now_to_utc() - datetime.timedelta(days=period)
                sql = delete(History).where(History.value_id == self.value_id, History.added < dt)
                result = session.execute(sql)
                deleted_count = result.rowcount or 0
                session.commit()
            elif count > 0:
                sql = delete(History).where(History.value_id == self.value_id)
                result = session.execute(sql)
                deleted_count = result.rowcount or 0
                session.commit()
                return {
                    "deleted": deleted_count,
                    "all": 0,
                    "optimized_deleted": 0,
                    "optimized_inserted": 0,
                }

            remaining = max(0, count - deleted_count)
            opt_deleted = 0
            opt_inserted = 0

            opt_cfg = parse_optimize_config(self.params)
            if self.history != 0 and rollup_needed(opt_cfg):
                opt_deleted, opt_inserted, remaining = self._applyHistoryRollup(session, opt_cfg)

            return {
                "deleted": deleted_count,
                "all": remaining,
                "optimized_deleted": opt_deleted,
                "optimized_inserted": opt_inserted,
            }

    def _applyHistoryRollup(self, session, opt_cfg: dict, max_rows: int = 50000):
        """In-place rollup для текущего value_id. Возвращает (deleted, inserted, remaining)."""
        rows_db = (
            session.query(History)
            .where(History.value_id == self.value_id)
            .order_by(History.added.asc())
            .limit(max_rows)
            .all()
        )
        if not rows_db:
            return 0, 0, 0

        rows = [
            {
                "id": r.id,
                "value": r.value,
                "added": r.added,
                "source": r.source,
            }
            for r in rows_db
        ]
        keep_ids, insert_rows = plan_rollup(rows, opt_cfg, get_now_to_utc())
        all_ids = {r["id"] for r in rows if r.get("id") is not None}
        delete_ids = list(all_ids - keep_ids)

        deleted = 0
        if delete_ids:
            # Удаляем пачками, совместимо с SQLite/MySQL/Postgres
            chunk = 500
            for i in range(0, len(delete_ids), chunk):
                part = delete_ids[i:i + chunk]
                result = session.execute(delete(History).where(History.id.in_(part)))
                deleted += result.rowcount or 0

        inserted = 0
        if insert_rows:
            mappings = []
            for item in insert_rows:
                mappings.append({
                    "value_id": self.value_id,
                    "value": item.get("value"),
                    "added": item.get("added"),
                    "source": item.get("source"),
                })
            session.bulk_insert_mappings(History, mappings)
            inserted = len(mappings)

        if deleted or inserted:
            session.commit()

        remaining = session.query(History).where(History.value_id == self.value_id).count()
        return deleted, inserted, remaining

    def _pruneMemoryHistory(self):
        """Удаляет записи истории старше окна MEMORY_HISTORY_WINDOW_SEC."""
        if not self._history:
            return
        window_sec = getattr(Config, 'MEMORY_HISTORY_WINDOW_SEC', 3600)
        now = get_now_to_utc()
        pruned = []
        for entry in self._history:
            ts = entry.get('timestamp')
            if ts is None:
                continue
            try:
                age = (now - ts).total_seconds()
            except TypeError:
                continue
            if age <= window_sec:
                pruned.append(entry)
        self._history = pruned

    def _addMemoryHistoryEntry(self, value, source, changed, history_only: bool):
        """Добавляет запись об изменении значения свойства в память."""
        self._pruneMemoryHistory()
        entry = {
            'value': self._encodeValue(value) if value is not None else None,
            'changed': changed,
            'source': source,
            'history_only': history_only,
            'timestamp': changed if changed else get_now_to_utc(),
        }
        self._history.append(entry)
        max_count = getattr(Config, 'MEMORY_HISTORY_MAX_ENTRIES', 100)
        if len(self._history) > max_count:
            self._history = self._history[-max_count:]

    @staticmethod
    def _formatMemoryHistoryDt(dt):
        """Форматирует datetime UTC → локальное строковое представление."""
        if not dt:
            return None
        try:
            return str(convert_utc_to_local(dt))
        except Exception:
            return str(dt)

    def _serializeMemoryHistoryEntry(self, entry: dict) -> dict:
        """Сериализует запись истории свойства для API/UI."""
        return {
            'value': entry.get('value'),
            'source': entry.get('source') or '',
            'history_only': bool(entry.get('history_only')),
            'changed': self._formatMemoryHistoryDt(entry.get('changed')),
            'timestamp': self._formatMemoryHistoryDt(entry.get('timestamp')),
        }

    def getMemoryHistory(self, serialize: bool = True):
        """Возвращает историю изменений значения свойства в памяти.

        Args:
            serialize: Если True — даты как локальные строки (для API/UI).

        Returns:
            list[dict]: Записи с value, source, history_only, changed, timestamp.
        """
        self._pruneMemoryHistory()
        if serialize:
            return [self._serializeMemoryHistoryEntry(e) for e in self._history]
        return list(self._history)

    def setValue(self, value, source='', changed=None, save_history:bool=None, bypass_rate_limit:bool=False, track_stats:bool=True):
        # Check if property is read-only
        if self.read_only:
            raise PermissionError(f"Property '{self.name}' is read-only and cannot be modified")
        
        # Определяем дату для установки значения
        if changed is not None:
            new_changed = changed
            # Нормализуем дату к наивному UTC для сравнения
            if new_changed.tzinfo is not None:
                from zoneinfo import ZoneInfo
                new_changed = new_changed.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
            else:
                # Наивную дату считаем локальной (пользователь/система) и приводим к UTC
                new_changed = convert_local_to_utc(new_changed)
        else:
            new_changed = get_now_to_utc()
        
        # Проверяем, нужно ли обновлять значение или только историю
        # Если указана дата и она старше текущей даты значения, обновляем только историю
        history_only = False
        if changed is not None and self.changed is not None:
            # Нормализуем self.changed для сравнения (если есть таймзона)
            compare_changed = self.changed
            if compare_changed.tzinfo is not None:
                from zoneinfo import ZoneInfo
                compare_changed = compare_changed.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
            if new_changed < compare_changed:
                history_only = True
        
        # Подготавливаем значения для истории (нужны в любом случае)
        old_value = self.__value
        temp_value = self._decodeValue(value)
        temp_source = _append_username_to_source(
            source or '', getattr(current_user, 'username', None)
        )

        # Write-фильтры history_optimize: только History, значение обновляется
        effective_save_history = save_history
        if effective_save_history is None:
            opt_cfg = parse_optimize_config(self.params)
            if opt_cfg is not None and not should_save_history_on_write(
                opt_cfg,
                old_value,
                temp_value,
                self._last_db_history_at,
                new_changed,
            ):
                effective_save_history = False
        
        # Если не history_only, проверяем rate limit и обновляем значение
        if not history_only:
            # Check rate limit
            if self.params and 'rate_limit' in self.params and not bypass_rate_limit:
                rate_limit = float(self.params['rate_limit'])
                if rate_limit > 0 and self.changed:
                    time_since_last = (get_now_to_utc() - self.changed).total_seconds()
                    if time_since_last < rate_limit:
                        remaining = rate_limit - time_since_last
                        raise ValueError(
                            f"Property '{self.name}' can be changed only once per {rate_limit} seconds. "
                            f"Please wait {remaining:.1f} more seconds."
                        )

            self.__value = temp_value
            self.source = temp_source
            self.changed = new_changed

        # История в памяти — всегда, даже если запись в БД упала
        try:
            self._addMemoryHistoryEntry(temp_value, temp_source, new_changed, history_only)
        except Exception as ex:
            _logger.exception(ex, exc_info=True)

        # save Value To DB
        try:
            if history_only:
                # Сохраняем только историю с указанной датой
                # Если changed был указан явно, explicit_date=True
                self._saveValue(
                    effective_save_history,
                    history_only=True,
                    history_changed=new_changed,
                    history_source=temp_source,
                    history_value=temp_value,
                    explicit_date=(changed is not None),
                )
            else:
                # Если changed был указан явно, explicit_date=True
                self._saveValue(effective_save_history, explicit_date=(changed is not None))
        except Exception as ex:
            _logger.exception(ex, exc_info=True)

        if not history_only and track_stats:
            self.count_write = self.count_write + 1
            if not (self.params and self.params.get("internal")):
                incrementCoreSystemStatsMetric(
                    "property_writes",
                    1,
                    description="Total property writes (event-driven)",
                    source=SYSTEM_STATS_SOURCE,
                )

    def getValue(self, track_stats:bool=True):
        if track_stats:
            self.readed = get_now_to_utc()
            self.count_read = self.count_read + 1
            if not (self.params and self.params.get("internal")):
                incrementCoreSystemStatsMetric(
                    "property_reads",
                    1,
                    description="Total property reads (event-driven)",
                    source=SYSTEM_STATS_SOURCE,
                )

        if self.__value is None and self.default_value is not None:
            # Decode default_value with the same logic as regular value
            try:
                return self._decodeValue(str(self.default_value), init=True)
            except Exception as ex:
                _logger.error(f"Error decoding default_value for {self.name}: {ex}")
                return self.default_value

        return self._format_output_value(self.__value)

    def getStoredValue(self):
        """Реально сохранённое значение без подстановки default_value.

        Нужно для истории/подмешивания: default из params класса — не установка.
        """
        return self._format_output_value(self.__value)

    def wasValueSet(self) -> bool:
        """True, если значение хотя бы раз устанавливали (есть datetime changed)."""
        return self.changed is not None

    @property
    def value(self):
        return self.getValue()

    @value.setter
    def value(self, value):
        self.setValue(value)

    def bindMethod(self, name):
        self.method = name

    def to_dict(self):
        result = {
            "property_id": self.property_id,
            "value_id": self.value_id,
            "name": self.name,
            "description": self.description,
            "history": self.history,
            "changed": str(convert_utc_to_local(self.changed)) if self.changed else None,
            "method": self.method,
            "linked": self.linked,
            "source": self.source,
            "type": self.type,
            "value": self.value if self.type != 'datetime' else str(self.value),
            "count_read": self.count_read,
            "count_write": self.count_write,
            "readed": str(convert_utc_to_local(self.readed))
        }
        
        # Add common parameters
        if self.icon:
            result["icon"] = self.icon
        if self.color:
            result["color"] = self.color
        if self.sort_order is not None:
            result["sort_order"] = self.sort_order
        if self.read_only:
            result["read_only"] = self.read_only
        if self.protected:
            result["protected"] = self.protected
        
        # Add params for enum type
        if self.type == 'enum' and self.params and 'enum_values' in self.params:
            enum_values = self.params['enum_values']
            if enum_values and isinstance(enum_values, dict):
                result["enum_values"] = enum_values
                # Add text description if available
                if self.value and str(self.value) in enum_values:
                    result["text"] = enum_values[str(self.value)]
        
        # Add validation parameters
        if self.params:
            if 'min' in self.params:
                result["min"] = self.params['min']
            if 'max' in self.params:
                result["max"] = self.params['max']
            if 'decimals' in self.params:
                result["decimals"] = self.params['decimals']
            if 'regexp' in self.params:
                result["regexp"] = self.params['regexp']
            if 'step' in self.params:
                result["step"] = self.params['step']
            if 'allowed_values' in self.params:
                result["allowed_values"] = self.params['allowed_values']
            if 'rate_limit' in self.params:
                result["rate_limit"] = self.params['rate_limit']
            if 'depends_on' in self.params:
                result["depends_on"] = self.params['depends_on']
            if self.type == 'color':
                if 'read_format' in self.params:
                    result["read_format"] = self.params['read_format']
                if 'write_format' in self.params:
                    result["write_format"] = self.params['write_format']
                if 'color_temp_unit' in self.params:
                    result["color_temp_unit"] = self.params['color_temp_unit']
                if 'hue_scale' in self.params:
                    result["hue_scale"] = self.params['hue_scale']
                if 'sat_scale' in self.params:
                    result["sat_scale"] = self.params['sat_scale']
        
        return result

    def __str__(self):
        return f"PropertyManager(name='{self.name}', description='{self.description}', value='{self.value}')"

    def __repr__(self):
        return self.__str__()


"""
Manages method information and execution tracking.

This class encapsulates information about methods, including their execution status and results.
It provides methods to convert the method data to a dictionary and string representations.

Attributes:
    methods (list): List of method dictionaries including parent methods.
    name (str): Name of the method (taken from the first method in the list).
    description (str): Description of the method (taken from the first method in the list).
    source (str): Source of the method (None by default).
    count_executed (int): Number of times the method has been executed.
    executed (datetime): Timestamp of last execution (None if never executed).
    exec_params (any): Parameters used in last execution.
    exec_result (any): Result from last execution.
    exec_time (int): Time taken for last execution (in milliseconds).
"""
