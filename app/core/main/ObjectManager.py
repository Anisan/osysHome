"""ObjectManager facade: runtime objects, properties, methods.

Модули:
- execution_source — цепочка source
- batch_writer — BatchWriter / ValueUpdate
- property_manager — PropertyManager
- method_manager — MethodManager
"""
from __future__ import annotations

import datetime
import json
import logging
import time
from typing import Optional

from flask_login import current_user

from app.configuration import Config
from app.database import (
    session_scope,
    row2dict,
    get_now_to_utc,
    convert_local_to_utc,
    convert_utc_to_local,
)
from app.core.lib.common import (
    getModule,
    getModulesByAction,
    addNotify,
    writeCoreSystemStatsMetric,
    incrementCoreSystemStatsMetric,
    flushBufferedCoreSystemStatsMetrics,
    scheduleSystemStatsWsNotify,
    invalidateSystemStatsEnabledCache,
)
from app.core.lib.constants import CategoryNotify, SYSTEM_STATS_OBJECT, SYSTEM_STATS_SOURCE
from app.core.main.reactive_chain import chain_enter, chain_exit, chain_format
from app.core.models.Clasess import Property, Value, History
from app.core.lib.common import setTimeout
from app.core.lib.execute import execute_and_capture_output
from app.logging_config import getLogger
from app.core.MonitoredThreadPool import AdaptiveThreadPoolRouter

from app.core.main.execution_source import (
    _SOURCE_SEP,
    get_execution_source,
    _push_execution_source,
    _pop_execution_source,
    _truncate_source_chain,
    _source_chain_led_to,
    _source_execution_context,
    _append_username_to_source,
    _source_matches_link,
)
from app.core.main.batch_writer import (
    ValueUpdate,
    BatchWriter,
    _batch_writer,
    shutdown_batch_writer,
    get_batch_writer_stats,
    flush_batch_writer_sync,
)
from app.core.main.property_manager import (
    TypeOperation,
    PropertyManager,
    _USERS_ADMIN_SET_PROPERTIES,
)
from app.core.main.method_manager import MethodManager

_logger = getLogger('object')


class ObjectLoggerAdapter(logging.LoggerAdapter):
    """Logger adapter that adds object name to log messages"""
    def process(self, msg, kwargs):
        object_name = self.extra.get('object_name', 'Unknown')
        return f'[{object_name}] {msg}', kwargs


def _is_pool_shutdown_error(exc: BaseException) -> bool:
    """RuntimeError пула при завершении процесса (shutting down / after shutdown)."""
    msg = str(exc).lower()
    return "shutting down" in msg or "after shutdown" in msg


# Глобальный роутер потоков для linkedProperty/proxy задач.
_poolLinkedProperty = AdaptiveThreadPoolRouter(
    pool_name="linkedProperty",
    trusted_queue_size=Config.POOL_MAX_SIZE if Config.POOL_MAX_SIZE is not None else ((Config.POOL_SIZE if Config.POOL_SIZE is not None else 10) * 5),
    medium_queue_size=max(10, (Config.POOL_MAX_SIZE if Config.POOL_MAX_SIZE is not None else (Config.POOL_SIZE if Config.POOL_SIZE is not None else 10) * 5)),
    safe_queue_size=max(5, (Config.POOL_MAX_SIZE if Config.POOL_MAX_SIZE is not None else (Config.POOL_SIZE if Config.POOL_SIZE is not None else 10) * 5)),
    promotion_success_threshold_medium=1,
    promotion_success_threshold=20,
    max_failure_ratio_for_promotion=0.05,
    timeout_like_degrade_threshold=3,
    quarantine_duration_seconds=300,
)


def get_linked_property_pool_stats():
    """Публичная статистика роутера пулов linkedProperty."""
    return _poolLinkedProperty.get_stats()


class ObjectManager:
    """ 
        Object manager

        Contain properties and methods
    """
    def __init__(self, obj: Object):
        object.__setattr__(self, "__inited", False)
        object.__setattr__(self, "__permissions", None)
        object.__setattr__(self, "__templates", {})
        object.__setattr__(self, "_runtime", {})
        object.__setattr__(self, "_lifecycle_running", False)
        object.__setattr__(self, "_render_env", None)
        object.__setattr__(self, "_render_template_name", None)
        object.__setattr__(self, "_render_template", None)
        self.object_id = obj.id
        self.name = obj.name
        self.description = obj.description
        params = None
        if getattr(obj, "params", None):
            try:
                params = json.loads(obj.params) if isinstance(obj.params, str) else obj.params
            except Exception:
                params = None
        object.__setattr__(self, "params", params if isinstance(params, dict) else None)
        object.__setattr__(
            self,
            "protected",
            bool(params.get("protected")) if isinstance(params, dict) else False,
        )
        # Create logger adapter with object name context
        self._logger = ObjectLoggerAdapter(_logger, {'object_name': self.name})
        self.properties = {}
        self.methods = {}

    @property
    def runtime(self) -> dict:
        return object.__getattribute__(self, "_runtime")

    def clear_runtime(self) -> None:
        object.__getattribute__(self, "_runtime").clear()

    def _record_reactive_loop(self, chain: str) -> None:
        self._runtime["last_reactive_loop"] = {
            "chain": chain,
            "at": str(get_now_to_utc()),
        }
        from app.core.main.ObjectsStorage import objects_storage
        objects_storage.reactive_loop_count += 1
        incrementCoreSystemStatsMetric(
            "reactive_loops",
            1,
            description="Reactive loop counter",
            source=SYSTEM_STATS_SOURCE,
        )
        self._logger.error("[ReactiveLoop] %s", chain)
        if Config.REACTIVE_LOOP_NOTIFY:
            addNotify(
                name=f"reactive_loop:{self.name}",
                description=chain,
                category=CategoryNotify.Warning,
                source="Objects",
            )

    def _addProperty(self, property: PropertyManager) -> None:
        if property.value_id is None:
            with session_scope() as session:
                valRec = Value()
                valRec.object_id = property.object_id
                valRec.name = property.name
                session.add(valRec)
                session.commit()
                property.value_id = valRec.id
        self.properties[property.name] = property

    def set_permission(self, permissions):
        object.__setattr__(self, "__permissions", permissions)
        object.__setattr__(self, "__inited", True)

    def _check_permissions(self, operation:TypeOperation, property_name:str=None, method_name:str=None):
        if not object.__getattribute__(self, "__inited"):
            return True

        name = object.__getattribute__(self, "name")

        if name == "_permissions" and operation == TypeOperation.Get:
            return True

        # permissions check
        username = getattr(current_user, 'username', None)
        if username is None:
            return True

        role = getattr(current_user, 'role', None)

        if role == 'root':
            return True

        if property_name and 'Users' in getattr(self, 'parents', []):
            if property_name == 'password' and operation == TypeOperation.Get:
                raise PermissionError(
                    f"User {username}({role}) don't have permission to {operation.name} "
                    f"obj:{name} property:{property_name} (sensitive)"
                )
            if operation == TypeOperation.Set and role == 'admin':
                if property_name in _USERS_ADMIN_SET_PROPERTIES:
                    return True
            if property_name == 'password' and operation == TypeOperation.Set and role != 'admin':
                raise PermissionError(
                    f"User {username}({role}) don't have permission to {operation.name} "
                    f"obj:{name} property:{property_name} (sensitive)"
                )
            if property_name == 'apikey' and operation in (TypeOperation.Get, TypeOperation.Set):
                if role != 'admin' and username != name:
                    raise PermissionError(
                        f"User {username}({role}) don't have permission to {operation.name} "
                        f"obj:{name} property:{property_name} (sensitive)"
                    )

        _permissions = object.__getattribute__(self, "__permissions")
        if _permissions is None:
            if role in ["user","editor","admin"]:
                return True
            else:
                raise PermissionError(f"User {username}({role}) don't have permission to {operation.name} obj:{name} property:{property_name} method:{method_name} permissions:None")

        permissions = None

        if "self" in _permissions:
            permissions = _permissions["self"]

        if property_name:
            if "properties" in _permissions and property_name in _permissions["properties"]:
                permissions = _permissions["properties"][property_name]

        if method_name:
            if "methods" in _permissions and method_name in _permissions["methods"]:
                permissions = _permissions["methods"][method_name]

        if permissions:
            permissions = permissions.get(operation.value, None)

        if permissions:
            denied_users = permissions.get("denied_users",None)
            if denied_users:
                if username in denied_users or "*" in denied_users:
                    raise PermissionError(f"User {username}({role}) don't have permission to {operation.name} obj:{name} property:{property_name} method:{method_name} permissions:{json.dumps(permissions)}")
            access_users = permissions.get("access_users",None)
            if access_users:
                if username in access_users or "*" in access_users:
                    return True
            denied_roles = permissions.get("denied_roles",None)
            if denied_roles:
                if role in denied_roles or "*" in denied_roles:
                    raise PermissionError(f"User {username}({role}) don't have permission to {operation.name} obj:{name} property:{property_name} method:{method_name} permissions:{json.dumps(permissions)}")
            access_roles = permissions.get("access_roles",None)
            if access_roles:
                if role in access_roles or "*" in access_roles:
                    return True

        if role in ["user","editor","admin"]:
            return True

        raise PermissionError(f"User {username}({role}) don't have permission to {operation.name} obj:{name} property:{property_name} method:{method_name} permissions:{json.dumps(permissions)}")

    def _validate_dependencies(self, property_name: str, new_value, depends_on):
        """
        Validate property dependencies before setting value
        
        Args:
            property_name: Name of the property being set
            new_value: New value to set
            depends_on: Dependency configuration
            
        Format examples:
        1. Simple: {"property": "mode", "value": "manual"}
        2. Condition: {"property": "enabled", "value": True, "condition": "equals"}
        3. Multiple: [
            {"property": "mode", "value": "manual"},
            {"property": "enabled", "value": True}
        ]
        4. Complex: {
            "property": "temperature",
            "condition": "greater_than",
            "value": 0,
            "error_message": "Temperature must be positive when heating is on"
        }
        """
        # Handle list of dependencies
        if isinstance(depends_on, list):
            for dep in depends_on:
                self._validate_single_dependency(property_name, new_value, dep)
            return
        
        # Handle single dependency
        self._validate_single_dependency(property_name, new_value, depends_on)

    def _validate_single_dependency(self, property_name: str, new_value, dependency: dict):
        """Validate a single dependency"""
        if not isinstance(dependency, dict):
            self._logger.warning(f"Dependency for {property_name} must be a dict, got {type(dependency)}")
            return
        
        dep_property = dependency.get('property')
        dep_value = dependency.get('value')
        condition = dependency.get('condition', 'equals')
        error_message = dependency.get('error_message')
        
        if not dep_property:
            self._logger.warning(f"Dependency for {property_name} is missing 'property' field")
            return
        
        if dep_property not in self.properties:
            self._logger.warning(f"Dependency property '{dep_property}' not found for {property_name}")
            return
        
        current_dep_value = self.getProperty(dep_property)
        
        # Check condition
        is_valid = False
        try:
            if condition == 'equals':
                is_valid = current_dep_value == dep_value
            elif condition == 'not_equals':
                is_valid = current_dep_value != dep_value
            elif condition == 'greater_than':
                is_valid = current_dep_value > dep_value
            elif condition == 'less_than':
                is_valid = current_dep_value < dep_value
            elif condition == 'greater_or_equal':
                is_valid = current_dep_value >= dep_value
            elif condition == 'less_or_equal':
                is_valid = current_dep_value <= dep_value
            elif condition == 'in':
                is_valid = current_dep_value in dep_value
            elif condition == 'not_in':
                is_valid = current_dep_value not in dep_value
            else:
                self._logger.warning(f"Unknown condition '{condition}' in dependency for {property_name}")
                return
        except Exception as e:
            self._logger.warning(f"Error checking dependency condition for {property_name}: {e}")
            return
        
        if not is_valid:
            if error_message:
                raise ValueError(error_message)
            else:
                raise ValueError(
                    f"Cannot set '{property_name}' to '{new_value}': "
                    f"depends on '{dep_property}' {condition} '{dep_value}', "
                    f"but current value is '{current_dep_value}'"
                )

    def setProperty(self, name:str, value, source:str='', save_history:bool=None, changed:datetime.datetime=None, track_stats:bool=True):
        """ Set property value

        Args:
            name (str): property name
            value (str): property value
            source (str): source of the value
            save_history (bool): save history of the value (default is None)
            changed (datetime.datetime, optional): Date/time for the value. Used when saving history. Defaults to None (current time).
            track_stats (bool): increment count_write/count_read counters

        Returns:
            bool: Result
        """
        try:
            self._logger.debug("ObjectManager::setProperty %s.%s - %s", self.name, name, str(value))
            self._check_permissions(TypeOperation.Set, name, None)

            if name not in self.properties:
                with session_scope() as session:
                    property_db = Property()
                    property_db.object_id = self.object_id
                    property_db.name = name
                    property_db.type = type(value).__name__
                    session.add(property_db)
                    session.commit()
                    prop = PropertyManager(self.object_id, property_db, None, self.name)
                    self._addProperty(prop)
            prop = self.properties[name]
            
            # Check dependencies before setting value
            if prop.params and 'depends_on' in prop.params:
                self._validate_dependencies(name, value, prop.params['depends_on'])

            if not chain_enter(self.name, name):
                self._record_reactive_loop(chain_format())
                return False

            try:
                old = prop.getValue()
                if source is None or source == '':
                    source = get_execution_source() or ''
                prop.setValue(value, source, changed=changed, save_history=save_history, track_stats=track_stats)
                value = prop.getValue()
                if prop.method:
                    args = {
                        'VALUE': value, 'NEW_VALUE': value, 'OLD_VALUE': old, 'PROPERTY': name, 'SOURCE': source,
                    }
                    # Внутри метода — только звено property:Obj.prop (родительский контекст уже в стеке).
                    # Снаружи — source свойства + property:Obj.prop
                    prop_link = f"property:{self.name}.{name}"
                    in_method = bool(get_execution_source())
                    if in_method:
                        method_source = prop_link
                    elif source:
                        method_source = f"{source}{_SOURCE_SEP}{prop_link}"
                    else:
                        method_source = prop_link
                    self.callMethod(prop.method, args, method_source)
            finally:
                chain_exit()

            is_system_stats_write = (
                self.name == SYSTEM_STATS_OBJECT
                or str(source or "").startswith(SYSTEM_STATS_SOURCE)
            )

            try:
                from app.graceful_shutdown import is_shutting_down
                if is_shutting_down():
                    # Значение уже записано; linked/proxy в пул не ставим
                    if self.name == "SystemVar" and name == "system_stats":
                        invalidateSystemStatsEnabledCache()
                    return True
            except ImportError:
                pass

            # link
            if prop.linked and not is_system_stats_write:
                for link in prop.linked:
                    if _source_matches_link(str(source or ""), link):
                        continue
                    # get plugin
                    plugin = getModule(link)
                    if plugin:
                        try:
                            # def task_wrapper(plugin, object_name, property_name, property_value):
                            #     def wrapper():
                            #         plugin.changeLinkedProperty(object_name, property_name, property_value)
                            #     return wrapper

                            # _poolLinkedProperty.submit(task_wrapper(plugin, self.name, name, value), task_id=f"{self.name, name}")

                            _poolLinkedProperty.submit(
                                plugin.changeLinkedProperty,
                                f"{link}_{self.name}.{name}",
                                link,
                                self.name,
                                name,
                                value,
                                coalesce_key=f"linked:{link}:{self.name}.{name}",
                            )
                        except RuntimeError as e:
                            # «shutting down» не содержит подстроку «shutdown»
                            if _is_pool_shutdown_error(e):
                                _logger.debug(
                                    "Skip linked submit during shutdown: %s", e
                                )
                            else:
                                _logger.exception(e)
                        except Exception as e:
                            _logger.exception(e)

            # send event to proxy / property subscribers
            if is_system_stats_write:
                # Keep WebSocket updates for SystemStats subscriptions, but
                # skip generic proxy fan-out to avoid thread-pool overload.
                scheduleSystemStatsWsNotify(self.name, name, value)
            else:
                from app.core.main.proxy_bus import iter_property_listeners
                for plugin in iter_property_listeners(self.name, name):
                    try:
                        _poolLinkedProperty.submit(
                            plugin.changeProperty,
                            f"proxy_{plugin.name}_{self.name}.{name}",
                            f"proxy:{plugin.name}",
                            self.name,
                            name,
                            value,
                            ignore_owner_limit=True,
                            coalesce_key=f"proxy:{plugin.name}:{self.name}.{name}",
                        )

                    except RuntimeError as e:
                        if _is_pool_shutdown_error(e):
                            _logger.debug(
                                "Skip proxy submit during shutdown: %s", e
                            )
                        else:
                            _logger.exception(e)
                    except Exception as e:
                        _logger.exception(e)
            if self.name == "SystemVar" and name == "system_stats":
                invalidateSystemStatsEnabledCache()
            return True
        except (ValueError, PermissionError) as ex:
            # Validation errors (constraint violations) should be logged
            # and propagated to callers that want to handle them.
            self._logger.warning(
                "Validation error in setProperty %s.%s: %s",
                self.name,
                name,
                str(ex),
            )
            raise
        except Exception as ex:
            self._logger.exception(ex, exc_info=True)
            return False

    def updateProperty(self, name:str, value, source:str='', track_stats:bool=True) -> bool:
        """Update property

        Args:
            name (str): Name property
            value (_type_): New value
            source (str, optional): Source. Defaults to ''.
            track_stats (bool): increment count_write/count_read counters

        Returns:
            bool: Result
        """

        try:
            # cast value and validate constraints
            oldValue = self.getProperty(name)
            if name in self.properties:
                prop = self.properties[name]
                # Decode and validate value (init=False to enforce constraints)
                value = prop._decodeValue(value, init=False)
                if prop.type == "color":
                    oldValue = prop.getColorValue(read_format="canonical")
            if oldValue != value:
                return self.setProperty(name, value, source, track_stats=track_stats)
            return True
        except ValueError as ex:
            # Validation errors (constraint violations) should be logged and prevent updating the value
            self._logger.warning(f"Validation error in updateProperty {self.name}.{name}: {str(ex)}")
            return False
        except Exception as ex:
            self._logger.exception(ex, exc_info=True)
        return False

    def getProperty(self, name:str, data:str = 'value'):
        """Get value of property

        Args:
            name (str): Name property
            data (str, optional): Data type. Defaults to 'value'.
                (changed, changed_utc, source, text, icon, color, sort_order, read_only).
                ``changed`` is user/browser local; ``changed_utc`` is naive UTC as stored.

        Returns:
            any: Value
        """
        self._check_permissions(TypeOperation.Get, name, None)
        
        if name == 'description':
            return self.description

        if name in self.properties:
            prop = self.properties[name]
            # For enum type, handle 'text' data request
            if data == 'text' and prop.type == 'enum':
                current_value = prop.getValue()
                if current_value and prop.params and 'enum_values' in prop.params:
                    enum_values = prop.params['enum_values']
                    if enum_values and isinstance(enum_values, dict):
                        return enum_values.get(str(current_value), current_value)
                return current_value

            if data == 'enum' and prop.type == 'enum':
                if 'enum_values' in prop.params:
                    enum_values = prop.params['enum_values']
                    return enum_values
                return None

            if prop.type == 'color':
                color_formats = {'canonical', 'xy', 'rgb', 'hex', 'hs', 'hsv', 'hsl', 'hsb', 'color_temp', 'zigbee2mqtt'}
                if data in color_formats:
                    return prop.getColorValue(read_format=data)
                if data == 'value':
                    return prop.getValue()

            if data == 'changed_utc':
                return getattr(prop, 'changed', None)

            value = getattr(prop, data, None)
            if data == 'changed' and value:
                try:
                    return convert_utc_to_local(value)
                except Exception as ex:
                    _logger.exception(ex)
            return value
        return None

    def getChanged(self, name:str):
        """Get datetime changing property (user/browser local).

        Args:
            name (str): name property

        Returns:
            datetime: Datetime changing property
        """
        return self.getProperty(name, 'changed')

    def getParam(self, name: str, key: str = None):
        """Читает ключ из ``params`` объекта, свойства или метода.

        Args:
            name (str): Ключ params объекта, либо имя свойства/метода
                если передан ``key``.
            key (str, optional): Ключ params свойства/метода. Если None —
                ``name`` трактуется как ключ params самого объекта.

        Returns:
            Any: Значение ``params[key]``, либо None.
        """
        if not isinstance(name, str) or not name:
            return None
        try:
            if key is None:
                params = getattr(self, "params", None)
                if isinstance(params, dict):
                    return params.get(name)
                return None

            if not isinstance(key, str) or not key:
                return None

            prop = self.properties.get(name) if self.properties else None
            if prop is not None:
                params = getattr(prop, "params", None)
                if isinstance(params, dict):
                    return params.get(key)
                return None

            method = self.methods.get(name) if self.methods else None
            if method is not None:
                params = getattr(method, "params", None)
                if isinstance(params, dict):
                    return params.get(key)
                return None

            return None
        except Exception as ex:
            self._logger.exception("getParam %s %s: %s", name, key, ex)
        return None

    def __getattr__(self, name):
        if name in self.methods:
            def dynamic_method(args=None, source: str = '') -> str:
                return self.callMethod(name, args=args, source=source)
            return dynamic_method
        if name in self.__dict__['properties']:
            if not self._check_permissions(TypeOperation.Get, name, None):
                raise (f"You don't have permission to get property {name}")
            prop = self.__dict__['properties'][name]
            return prop.value
        else:
            raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")

    def __setattr__(self, name, value):
        if name.startswith('_') or name in (
            'properties', 'methods', 'object_id', 'name', 'description', 'parents',
            'params', 'protected',
        ):
            super().__setattr__(name, value)
            return

        self._check_permissions(TypeOperation.Set, name, None)
        self.setProperty(name, value)

    def _addMethod(self, method: MethodManager):
        self.methods[method.name] = method

    def _bindMethod(self, prop_name, method_name):
        if method_name not in self.methods:
            _logger.warning("Method %s does not exist.", method_name)
            return
        self.properties[prop_name].bindMethod(method_name)

    def callMethod(self, name, args=None, source:str = '') -> str:
        """Call a method on the object.
        Args:
            name (str): The name of the method to call.
            args (list): The arguments to pass to the method.
            source (str): The source of the call.
        Returns:
            str: The result of the method call.
        """
        if name not in self.methods:
            _logger.warning("Method %s does not exist.", name)
            return None

        start = time.perf_counter()

        self._check_permissions(TypeOperation.Call, None, name)

        # Цепочка: что привело к вызову + контекст для вложенных вызовов (только thread-local стек)
        parent_ctx = get_execution_source()
        led_to = _truncate_source_chain(
            _source_chain_led_to(source or '', parent_ctx, self.name)
        )
        execution_ctx = _truncate_source_chain(
            _source_execution_context(led_to, self.name, name)
        )
        # В код метода и UI — цепочка без текущего метода (она в имени записи)
        source_for_code = led_to
        _push_execution_source(execution_ctx)
        try:
            # vars(self) первым: иначе self.params (метаданные объекта)
            # затрёт аргументы вызова метода в params.
            variables = {
                **vars(self),
                'self': self,
                'params': args,
                'logger': _logger,
                'source': source_for_code,
                'runtime': self._runtime,
            }
            methods = self.methods[name].methods
            output = ''
            method_context = {
                'object': self.name,
                'method': name,
                'owner': None,
                'source': source_for_code,
            }
            for method in methods:
                method_context['owner'] = method.get('owner')
                res, error = execute_and_capture_output(
                    method['code'],
                    variables,
                    code_filename=f"<Method:{self.name}.{name}>",
                    method_context=method_context,
                )
                if error:
                    self._logger.error(
                        "Error executing method %s.%s: %s",
                        method['owner'], name, res,
                    )
                    output += "Error method in " + method['owner'] + "\n" + res
                    break
                if res:
                    output += res + "\n"

            stored_source = _append_username_to_source(
                led_to, getattr(current_user, 'username', None)
            )

            self.methods[name].source = stored_source
            self.methods[name].executed = get_now_to_utc()
            self.methods[name].exec_params = args
            self.methods[name].exec_result = output
            self.methods[name].count_executed = self.methods[name].count_executed + 1
            if self.name != SYSTEM_STATS_OBJECT:
                incrementCoreSystemStatsMetric(
                    "methods_executed",
                    1,
                    description="Total method calls (event-driven)",
                    source=SYSTEM_STATS_SOURCE,
                )

            end = time.perf_counter()
            self.methods[name].exec_time = int((end - start) * 1000)  # в миллисекунды

            self.methods[name]._addMemoryHistoryEntry(
                name,
                stored_source,
                args,
                output,
                self.methods[name].executed,
                self.methods[name].exec_time,
            )

            # send event to proxy (async — не блокировать callMethod)
            from app.core.main.proxy_bus import iter_property_listeners
            for plugin in iter_property_listeners(self.name, None):
                executed = getattr(plugin, "executedMethod", None)
                if not callable(executed):
                    continue
                try:
                    _poolLinkedProperty.submit(
                        executed,
                        f"proxy_exec_{plugin.name}_{self.name}.{name}",
                        f"proxy:{plugin.name}",
                        self.name,
                        name,
                        ignore_owner_limit=True,
                        coalesce_key=f"proxy_exec:{plugin.name}:{self.name}.{name}",
                    )
                except RuntimeError as e:
                    if _is_pool_shutdown_error(e):
                        _logger.debug("Skip executedMethod submit during shutdown: %s", e)
                    else:
                        _logger.exception(e)
                except Exception as e:
                    _logger.exception(e)

            return output
        except Exception as ex:
            self._logger.exception(ex)
            return str(ex)
        finally:
            _pop_execution_source()

    def _setTemplates(self, templates):
        object.__setattr__(self, "__templates", templates)
        self._reset_render_cache()

    def _reset_render_cache(self):
        object.__setattr__(self, "_render_env", None)
        object.__setattr__(self, "_render_template_name", None)
        object.__setattr__(self, "_render_template", None)

    def _resolve_render_template_name(self, templates):
        render_template = self.name
        if templates.get(render_template):
            return render_template

        for parent in self.parents:
            if templates.get(parent):
                return parent

        return None

    def has_render_template(self) -> bool:
        templates = object.__getattribute__(self, "__templates")
        return self._resolve_render_template_name(templates) is not None

    def _get_render_template(self, templates):
        template_name = self._resolve_render_template_name(templates)
        if not template_name:
            return None

        cached_template = object.__getattribute__(self, "_render_template")
        cached_template_name = object.__getattribute__(self, "_render_template_name")
        env = object.__getattribute__(self, "_render_env")

        if cached_template is not None and cached_template_name == template_name and env is not None:
            return cached_template

        from jinja2 import Environment, DictLoader
        from app.core.lib.object import getProperty

        env = Environment(loader=DictLoader(templates))
        env.globals.update(getProperty=getProperty)
        template = env.get_template(template_name)

        object.__setattr__(self, "_render_env", env)
        object.__setattr__(self, "_render_template_name", template_name)
        object.__setattr__(self, "_render_template", template)
        return template

    def render(self) -> str:
        """Render object template

        Returns:
            str: html view object
        """
        try:
            templates = object.__getattribute__(self, "__templates")
            template = self._get_render_template(templates)
            result = template.render(object=self) if template else ''
            if result == 'None':
                result = ''
            return result
        except Exception as ex:
            self._logger.error(ex, exc_info=True)
            return str(ex)

    def setPropertyTimeout(self, propName:str, value, timeout:int, source=''):
        """Set the value of a Property with a Timeout

        Args:
            propName (str): Name property
            value(Any): Value
            timeout(int): Timeout in sec
            source(str): Source
        """
        self._check_permissions(TypeOperation.Set, propName, None)

        src = f',"{source}"' if source else ',"Scheduler"'
        code = f'setProperty("{self.name}.{propName}","{str(value)}"{src})'
        setTimeout(self.name + "_" + propName + "_timeout", code, timeout)

    def updatePropertyTimeout(self, propName:str, value, timeout:int, source=''):
        """Update property by its name if value changed on timeout.

        Args:
            propName (str): Name property
            value(Any): Value
            timeout(int): Timeout in sec
            source(str): Source
        """
        self._check_permissions(TypeOperation.Set, propName, None)

        src = f',"{source}"' if source else ',"Scheduler"'
        code = f'updateProperty("{self.name}.{propName}","{str(value)}"{src})'
        setTimeout(self.name + "_" + propName + "_timeout", code, timeout)

    def callMethodTimeout(self, methodName:str, timeout:int, source:str = ''):
        """Call method with a timeout

        Args:
            methodName (str): Name method
            timeout (int): Timeout in sec
            source (str, optional): Source. Defaults to ''.
        """
        self._check_permissions(TypeOperation.Call, None, methodName)

        # callMethod(name, args={}, source='') — source только keyword/3-й аргумент;
        # иначе строка попадает в args и в цепочке остаётся «self».
        src = source or "Scheduler"
        code = f'callMethod("{self.name}.{methodName}", source="{src}")'
        setTimeout(self.name + "_" + methodName + "_timeout", code, timeout)

    def getHistory(self, name:str, dt_begin:datetime = None, dt_end:datetime = None, limit:int = None, order_desc: bool = False, func=None) -> list:
        """Get history of a property

        Args:
            name (str): Name property
            dt_begin (datetime, optional): Begin local datetime. Defaults to None.
            dt_end (datetime, optional): End local datetime. Defaults to None.
            limit (int, optional): Limit. Defaults to None.
            order_desc (bool, optional): Order desc. Defaults to False.
            func (function, optional): Function to apply to the data. Defaults to None.

        Returns:
            list: List of history
        """
        self._check_permissions(TypeOperation.Get, name, None)

        if name not in self.properties:
            return None
        prop:PropertyManager = self.properties[name]
        value_id = prop.value_id

        dt_begin = convert_local_to_utc(dt_begin)
        dt_end = convert_local_to_utc(dt_end)

        with session_scope() as session:
            result = History.getHistory(session, value_id, dt_begin,dt_end,limit,order_desc,row2dict)
            for item in result:
                decoded = prop._decodeValue(item["value"], init=True)
                item['value'] = prop._format_output_value(decoded)
                del item["value_id"]

            from app.core.lib.common import is_datetime_in_range

            def _naive_utc(dt):
                if dt is None:
                    return None
                if getattr(dt, "tzinfo", None) is not None:
                    from zoneinfo import ZoneInfo
                    return dt.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
                return dt

            # Подмешиваем текущее значение только если его реально ставили
            # (есть changed), оно в диапазоне и этой точки ещё нет в History.
            # Важно: берём getStoredValue(), а не prop.value — иначе в историю
            # попадает default_value из params класса сразу после создания объекта.
            if prop.wasValueSet() and is_datetime_in_range(prop.changed, dt_begin, dt_end, True):
                changed_utc = _naive_utc(prop.changed)
                already_in_history = any(
                    _naive_utc(item.get("added")) == changed_utc
                    for item in result
                )
                if not already_in_history:
                    result.append({
                        "value": prop.getStoredValue(),
                        "added": convert_utc_to_local(prop.changed),
                        "source": prop.source,
                    })
            if func:
                result = [func(r) for r in result]
            return result

    def getHistoryAggregate(self, name:str, dt_begin:datetime = None, dt_end:datetime = None, func:str = None):
        """Get aggregate history of a property

        Args:
            name (str): Name property
            dt_begin (datetime, optional): Begin local datetime. Defaults to None.
            dt_end (datetime, optional): End local datetime. Defaults to None.
            func (str, optional): Aggregate function (min,max,sum,avg,count). Defaults to None, return all aggregate value.

        Returns:
            any : Result function
        """
        self._check_permissions(TypeOperation.Get, name, None)

        if name not in self.properties:
            return None
        prop:PropertyManager = self.properties[name]
        value_id = prop.value_id

        with session_scope() as session:
            if func == 'count':
                dt_begin = convert_local_to_utc(dt_begin)
                dt_end = convert_local_to_utc(dt_end)
                result = History.get_count(session, value_id, dt_begin,dt_end)
                return result
            data = self.getHistory(name, dt_begin, dt_end)
            if not data:
                return None
            data = [item['value'] for item in data]
            if func == 'min':
                result = min(data)
            elif func == 'max':
                result = max(data)
            elif func == 'sum':
                result = sum(data)
            elif func == 'avg':
                result = sum(data) / len(data) if data else 0
            else:
                result = {
                    "count": len(data),
                    "min": min(data),
                    "max": max(data),
                    "sum": sum(data),
                    "avg": sum(data) / len(data) if data else 0
                }
            return result

    """
    Cleans the history of all properties in the object manager.

    Iterates over all properties and cleans their history, returning a count of deleted items
    and the remaining history for each property.

    Returns:
        dict: A dictionary with property names as keys and dictionaries as values.
              Each value dictionary contains:
                - "history": The remaining history of the property
                - "deleted": Count of deleted history items
                - "all": Total count of history items (deleted + remaining)
    """
    def cleanHistory(self):
        """Clean history of all properties"""
        count = {}
        for key, prop in self.properties.items():
            res = prop.cleanHistory()
            if res is None:
                # SQLite locked or session_scope swallowed OperationalError
                res = {
                    "deleted": 0,
                    "all": 0,
                    "optimized_deleted": 0,
                    "optimized_inserted": 0,
                }
            if isinstance(res, tuple):
                deleted_count, remaining = res
                opt_deleted = 0
                opt_inserted = 0
            else:
                deleted_count = res.get("deleted", 0)
                remaining = res.get("all", 0)
                opt_deleted = res.get("optimized_deleted", 0)
                opt_inserted = res.get("optimized_inserted", 0)
            count[key] = {
                "history": prop.history,
                "deleted": deleted_count,
                "all": remaining,
                "optimized_deleted": opt_deleted,
                "optimized_inserted": opt_inserted,
            }
        return count

    def getPropertyMemoryHistory(self, name: str = None, serialize: bool = True):
        """История изменений значений свойств в памяти.

        Args:
            name: Имя свойства или None для всех свойств.
            serialize: JSON-совместимый формат (даты как локальные строки).

        Returns:
            dict[str, list[dict]]: Имя свойства → список записей.
            Пустой dict, если свойство не найдено.
        """
        result = {}
        if name is not None:
            prop = self.properties.get(name)
            if prop is None:
                return {}
            result[name] = prop.getMemoryHistory(serialize=serialize)
            return result
        for prop_name, prop in self.properties.items():
            history = prop.getMemoryHistory(serialize=serialize)
            if history:
                result[prop_name] = history
        return result

    def getMethodCallMemoryHistory(self, name: str = None, serialize: bool = True):
        """История вызовов методов в памяти.

        Args:
            name: Имя метода или None для всех методов.
            serialize: JSON-совместимый формат.

        Returns:
            dict[str, list[dict]]: Имя метода → список записей.
            Пустой dict, если метод не найден.
        """
        result = {}
        if name is not None:
            method = self.methods.get(name)
            if method is None:
                return {}
            result[name] = method.getMemoryHistory(serialize=serialize)
            return result
        for method_name, method in self.methods.items():
            history = method.getMemoryHistory(serialize=serialize)
            if history:
                result[method_name] = history
        return result

    def getMemoryHistory(self, property_name: str = None, method_name: str = None, serialize: bool = True):
        """Агрегированная история значений и вызовов методов в памяти.

        Args:
            property_name: Фильтр по свойству (None — все со записями).
            method_name: Фильтр по методу (None — все со записями).
            serialize: JSON-совместимый формат.

        Returns:
            dict: ``properties``, ``methods``, ``object``.
        """
        return {
            "object": self.name,
            "properties": self.getPropertyMemoryHistory(property_name, serialize=serialize),
            "methods": self.getMethodCallMemoryHistory(method_name, serialize=serialize),
        }

    def getStats(self):
        stat_props = {}
        stat_methods = {}
        for name, prop in self.properties.items():
            from app.core.utilities.strings import truncate_string
            value = truncate_string(str(prop.value), 30)
            stat_props[name] = {
                'id': prop.property_id,
                'description': prop.description,
                'value': value,
                'source': prop.source,
                'count_read': prop.count_read,
                'count_write': prop.count_write,
                'last_read': prop.readed,
                'last_write': prop.changed,
            }
        for name, method in self.methods.items():
            stat_methods[name] = {
                'count_executed': method.count_executed,
                'last_executed': method.executed,
                'exec_time': method.exec_time,
                'source': method.source,
                'params': method.exec_params,
            }
        return {
            "stat_properties": stat_props,
            "stat_methods": stat_methods,
        }

    def to_dict(self):
        properties_dict = {name: prop.to_dict() for name, prop in self.properties.items()}
        methods_dict = {name: method.to_dict() for name, method in self.methods.items()}

        return {
            "name": self.name,
            "id": self.object_id,
            "description": self.description,
            "templates": object.__getattribute__(self, "__templates"),
            "properties": properties_dict,
            "methods": methods_dict,
            "parents": self.parents,
            "permissions": object.__getattribute__(self, "__permissions"),
            "runtime": dict(object.__getattribute__(self, "_runtime")),
        }

    def __str__(self):
        return f"ObjectManager(name='{self.name}', description='{self.description}')"

    def __repr__(self):
        return self.__str__()
