"""
A class for managing objects storage with thread-safe operations.

This class provides functionality to store, retrieve, clean, and manage objects with their properties and methods.
It includes background cleaning of object history, object locking mechanism for thread safety,
and various statistics collection about object usage.

Attributes:
    logger (Logger): Logger instance for logging operations.
    objects (dict): Dictionary storing object managers.
    stats (dict): Dictionary storing statistics about object usage.
    name_lock (dict): Dictionary storing threading conditions for object locking.
    clean_objects (dict): Dictionary storing cleaning information for objects.
    _stop_event (threading.Event): Event to control the cleaning thread.
    cleaner_thread (threading.Thread): Thread for periodic cleaning of object history.

The class provides methods for:
- Getting objects by name with thread-safe locking
- Managing object cleaning and statistics
- Handling object permissions
- Creating and managing object managers
- Loading and reloading objects
- Clearing storage
- Handling object change events

Note:
    This class is designed to be thread-safe and includes background maintenance tasks.
"""
import threading
from contextlib import nullcontext
from datetime import datetime
from app.configuration import Config
from app.database import row2dict, session_scope, get_now_to_utc
from app.core.main.ObjectManager import ObjectManager, PropertyManager, MethodManager
from app.core.models.Clasess import Class, Property, Method, Object, Value, History
from app.logging_config import getLogger
from app.core.main.PluginsHelper import plugins


class ObjectStorage():
    def __init__(self):
        self.logger = getLogger('object_storage')
        # Обычный dict: enumeration по RAM без полного sync_missing на каждый items/len.
        # Полная синхронизация — через sync_missing / sync_cache / preload.
        self.objects = {}
        self.stats = {}
        self.name_lock_global = threading.Lock()
        self.name_lock = {}
        self.clean_objects = {}
        self.reactive_loop_count = 0
        self.preload_progress = None
        # Runtime-индексы (обновляются при load/reload/remove)
        self._index_by_class = {}  # class_name -> set[object_name]
        self._index_by_link = {}  # link -> set[(object_name, property_name)]
        self._index_lock = threading.RLock()

        self._stop_event = threading.Event()
        self._preload_stop_event = threading.Event()
        self._preload_thread = None
        self.cleaner_thread = threading.Thread(target=self.clean_task, daemon=True)
        self.cleaner_thread.start()

    def _invoke_lifecycle(self, om: ObjectManager, hook: str) -> None:
        if hook not in om.methods or om._lifecycle_running:
            return
        om._lifecycle_running = True
        try:
            om.callMethod(hook, source=f"system:{hook}")
        except Exception:
            self.logger.exception("Lifecycle hook %s failed for object %s", hook, om.name)
        finally:
            om._lifecycle_running = False

    def invoke_lifecycle_all(self, hook: str) -> None:
        for _, om in list(self.objects.items()):
            self._invoke_lifecycle(om, hook)

    def _touch_stats(self, name: str) -> None:
        """Обновить счётчики get без глобальной сериализации."""
        stats = self.stats.get(name)
        if stats is None:
            self.stats[name] = {'count_get': 1, 'last_get': get_now_to_utc()}
            return
        stats['count_get'] = stats.get('count_get', 0) + 1
        stats['last_get'] = get_now_to_utc()

    def _index_remove_object(self, name: str) -> None:
        with self._index_lock:
            for class_name, names in list(self._index_by_class.items()):
                if name in names:
                    names.discard(name)
                    if not names:
                        del self._index_by_class[class_name]
            for link, entries in list(self._index_by_link.items()):
                filtered = {e for e in entries if e[0] != name}
                if filtered:
                    self._index_by_link[link] = filtered
                else:
                    del self._index_by_link[link]

    def _index_add_object(self, om: ObjectManager) -> None:
        """Зарегистрировать объект в индексах class/link."""
        with self._index_lock:
            for class_name in getattr(om, 'parents', None) or []:
                self._index_by_class.setdefault(class_name, set()).add(om.name)
            # класс самого объекта — первый parent обычно; также description class
            for prop_name, prop in (om.properties or {}).items():
                linked = getattr(prop, 'linked', None) or []
                for link in linked:
                    self._index_by_link.setdefault(link, set()).add((om.name, prop_name))

    def get_objects_by_class_index(self, class_name: str) -> list:
        """Быстрый lookup по индексу классов (только уже загруженные объекты)."""
        with self._index_lock:
            names = list(self._index_by_class.get(class_name, ()))
        return [self.objects[n] for n in names if n in self.objects]

    def get_properties_by_link_index(self, link: str) -> list:
        """Быстрый lookup свойств по link (только загруженный кэш)."""
        with self._index_lock:
            entries = list(self._index_by_link.get(link, ()))
        result = []
        for obj_name, prop_name in entries:
            om = self.objects.get(obj_name)
            if om and prop_name in om.properties:
                result.append((om, om.properties[prop_name]))
        return result

    def index_add_link(self, object_name: str, property_name: str, link: str) -> None:
        with self._index_lock:
            self._index_by_link.setdefault(link, set()).add((object_name, property_name))

    def index_remove_link(self, object_name: str, property_name: str, link: str) -> None:
        with self._index_lock:
            entries = self._index_by_link.get(link)
            if not entries:
                return
            entries.discard((object_name, property_name))
            if not entries:
                del self._index_by_link[link]

    def _replace_object_manager(self, session, obj: Object) -> ObjectManager:
        old_om = self.objects.get(obj.name)
        if old_om:
            self._invoke_lifecycle(old_om, "onStop")
            self._index_remove_object(obj.name)
            try:
                from app.core.lib.execute import invalidate_method_code_cache
                for mname in list(old_om.methods.keys()):
                    invalidate_method_code_cache(f"<Method:{old_om.name}.{mname}>")
            except Exception:
                pass
        om = self._createObjectManager(session, obj)
        self.objects[obj.name] = om
        self._index_add_object(om)
        om.clear_runtime()
        self._invoke_lifecycle(om, "onInit")
        return om

    def _load_or_reload_object(self, session, obj: Object) -> ObjectManager:
        if obj.name in self.objects:
            om = self._replace_object_manager(session, obj)
        else:
            om = self._createObjectManager(session, obj)
            self.objects[obj.name] = om
            self._index_add_object(om)
            self._invoke_lifecycle(om, "onInit")
        if obj.name not in self.stats:
            self.stats[obj.name] = {
                'count_get': 1,
                'last_get': get_now_to_utc(),
            }
        if obj.name in self.clean_objects:
            del self.clean_objects[obj.name]
        return om

    def clean_task(self):

        while not self._stop_event.is_set():
            try:
                now = datetime.now()

                object_keys = list(self.objects.keys())
                if not object_keys:
                    self._stop_event.wait(60)
                    continue

                self.logger.debug("Check objects for clean history")

                for key, obj in list(self.objects.items()):
                    if self.clean_objects.get(key) is None or now.date() > self.clean_objects.get(key,{}).get("dt").date():
                        res = obj.cleanHistory()
                        count_deleted = 0
                        for name, item in res.items():
                            deleted = item.get("deleted", 0)
                            opt_del = item.get("optimized_deleted", 0)
                            opt_ins = item.get("optimized_inserted", 0)
                            if deleted > 0 or opt_del > 0 or opt_ins > 0:
                                self.logger.info(
                                    'Clean history %s.%s (history - %s days). '
                                    'Deleted:%s optimized_del:%s optimized_ins:%s',
                                    key, name, item.get("history"), deleted, opt_del, opt_ins,
                                )
                            count_deleted += deleted + opt_del
                        self.clean_objects[key] = {"dt": now, "count": count_deleted, "result": res}
                        break
            except Exception as e:
                self.logger.exception(f'Error in clean task: {e}', exc_info=True)
            self._stop_event.wait(60.0)

    def getObjectByName(self, name: str) -> ObjectManager:
        # Fast path: cache hit без глобальных блокировок
        om = self.objects.get(name)
        if om is not None:
            self._touch_stats(name)
            return om

        with self.name_lock_global:
            if name not in self.name_lock:
                self.name_lock[name] = threading.Condition()
            condition = self.name_lock[name]

        with condition:
            om = self.objects.get(name)
            if om is not None:
                self._touch_stats(name)
                return om

            with session_scope() as session:
                obj = session.query(Object).filter_by(name=name).one_or_none()
                obj_name = getattr(obj, "name", None) if obj is not None else None
                if obj is not None and isinstance(obj_name, str) and obj_name:
                    om = self._createObjectManager(session, obj)
                    self.objects[obj_name] = om
                    self._index_add_object(om)
                    self.stats[obj_name] = {'count_get': 1, 'last_get': get_now_to_utc()}
                    self._invoke_lifecycle(om, "onInit")
                    condition.notify_all()
                    return self.objects[name]

            self.logger.warning(f'Object "{name}" not found')
            return None

    def items(self):
        return self.objects.items()

    def values(self):
        return self.objects.values()

    def ensure_all_loaded(self) -> int:
        """Явно подгрузить все объекты из БД в runtime-кэш. Возвращает число новых."""
        return self.sync_missing()

    def getCleanerStat(self):
        stats = []
        for key, item in self.clean_objects.items():
            obj = self.getObjectByName(key)
            details = item.get("result") or {}
            opt_deleted = 0
            opt_inserted = 0
            days_deleted = 0
            for prop_stat in details.values():
                if not isinstance(prop_stat, dict):
                    continue
                days_deleted += int(prop_stat.get("deleted") or 0)
                opt_deleted += int(prop_stat.get("optimized_deleted") or 0)
                opt_inserted += int(prop_stat.get("optimized_inserted") or 0)
            stats.append({
                'id': obj.object_id,
                'name': obj.name,
                'description': obj.description,
                'cleared': item["dt"],
                'count': item["count"],
                'days_deleted': days_deleted,
                'optimized_deleted': opt_deleted,
                'optimized_inserted': opt_inserted,
                'details': details,
            })
        return stats

    def _all_props_internal(self, obj):
        """Проверяет, что все свойства объекта имеют params.internal == true."""
        for prop in obj.properties.values():
            params = prop.params
            if not params or not params.get('internal'):
                return False
        return True

    def getStats(self, exclude_internal: bool = False):
        stats = {}
        for name,obj in self.objects.items():
            if exclude_internal:
                from app.core.lib.constants import SYSTEM_STATS_EXCLUDED_OBJECTS as EXCLUDED_OBJECTS
                if name in EXCLUDED_OBJECTS or self._all_props_internal(obj):
                    continue
            count_read = 0
            count_write = 0
            count_exec = 0
            stat_obj = obj.getStats()
            for _,prop in stat_obj["stat_properties"].items():
                count_read = count_read + prop['count_read']
                count_write = count_write + prop['count_write']
            for _,method in stat_obj["stat_methods"].items():
                count_exec = count_exec + method['count_executed']
            stats[name] = {
                'id': obj.object_id,
                'name': obj.name,
                'description': obj.description,
                'getObject':self.stats[name]['count_get'],
                'lastGetObject':self.stats[name]['last_get'],
                'getProperty':count_read,
                'setProperty':count_write,
                'callMethod':count_exec,
            }
        return stats

    def getAdvancedStats(self):
        stats = {}
        for name,obj in self.objects.items():
            stats[name] = {
                'id': obj.object_id,
                'name': obj.name,
                'description': obj.description,
                'count_get':self.stats[name]['count_get'],
                'last_get':self.stats[name]['last_get'],
                **self.stats[name],
                **obj.getStats()
            }
        return stats

    def methodsSort(self, methods):
        """Sort methods by hierarchy

        Args:
            methods (list[Method]): List of methods

        Returns:
            list[Method]: Sorted list of methods
        """
        result = []
        for method in methods[:]:
            if method.call_parent is None or method.call_parent == -1:
                result.append(method)
            elif method.call_parent == 0:
                result = []
                result.append(method)
            elif method.call_parent == 1:
                result.insert(-1, method)
        return result

    def merge_dicts(self, dict1, dict2):
        """
        Рекурсивно объединяет два словаря.
        При совпадении ключей значение берется из второго словаря.
        Если значения являются словарями, они объединяются рекурсивно.
        """
        if dict1 is None:
            return dict2
        if dict2 is None:
            return dict1
        result = dict1.copy()  # Создаем копию первого словаря
        for key, value in dict2.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                # Если ключ есть в обоих словарях и значения — это словари, объединяем рекурсивно
                result[key] = self.merge_dicts(result[key], value)
            else:
                # Иначе берем значение из второго словаря
                result[key] = value
        return result

    def get_permissions(self, om:ObjectManager):
        name = om.__dict__.get('name')
        if '_permissions' not in self.objects:
            return None
        _objectPermissions = self.objects['_permissions']
        if 'properties' not in _objectPermissions.__dict__:
            return None

        _permissions = None
        properties_dict = _objectPermissions.__dict__.get('properties', {})
        key = "object:*"
        if key in properties_dict:
            property_manager = properties_dict[key]
            _permissions = property_manager.__dict__.get('_PropertyManager__value')
        for className in om.__dict__.get('parents',[]):
            _permissionsClass = None
            key = "class:" + className
            if key in properties_dict:
                property_manager = properties_dict[key]
                _permissionsClass = property_manager.__dict__.get('_PropertyManager__value')
            if _permissionsClass:
                _permissions = self.merge_dicts(_permissions, _permissionsClass)
        _permissionsObject = None
        key = "object:" + name
        if key in properties_dict:
            property_manager = properties_dict[key]
            _permissionsObject = property_manager.__dict__.get('_PropertyManager__value')
        if _permissionsObject:
            _permissions = self.merge_dicts(_permissions, _permissionsObject)

        return _permissions

    def _createObjectManager(self, session, obj):
        """Create object manager for given object
        Args:
        session (Session): Session object
        obj (Object): Object to create object manager for
        Returns:
        ObjectManager: Object manager for given object
        """
        obj_name = getattr(obj, "name", None)
        if not isinstance(obj_name, str) or not obj_name:
            raise TypeError(
                f"ObjectManager requires obj.name as non-empty str, got {obj_name!r}"
            )
        self.logger.debug("Create object manager - %s", obj_name)
        om = ObjectManager(obj)
        # load properties
        properties = self._getPropertiesClass(session, obj.class_id, [])
        property_obj = session.query(Property).filter(Property.object_id == obj.id).all()
        properties = properties + property_obj

        # Пакетная загрузка Value для объекта (вместо N запросов по имени свойства)
        values_by_name = {}
        all_values = session.query(Value).filter(Value.object_id == obj.id).all()
        for val in all_values:
            values_by_name.setdefault(val.name, []).append(val)

        # Пакетная загрузка Method по method_id свойств
        method_ids = {prop.method_id for prop in properties if prop.method_id}
        methods_by_id = {}
        if method_ids:
            for method in session.query(Method).filter(Method.id.in_(list(method_ids))).all():
                methods_by_id[method.id] = method

        for prop in properties:
            values = values_by_name.get(prop.name) or []
            if values:
                value = values[0]
                if len(values) > 1:
                    self.logger.warning(f"Warning! More than one value with same name and object id. {obj.name}.{prop.name}")
                    for item in values[1:]:
                        # move history
                        session.query(History).filter(History.value_id == item.id).update({History.value_id: value.id}, synchronize_session='fetch')
                        # delete clone
                        session.query(Value).filter(Value.id == item.id).delete()
                    session.commit()
                    self.logger.info(f"Fixed! Remove dublicate {obj.name}.{prop.name}")
            else:
                value = None

            pm = PropertyManager(obj.id, prop, value, obj.name)
            if prop.method_id:
                method = methods_by_id.get(prop.method_id)
                if method:
                    pm.bindMethod(method.name)
                else:
                    self.logger.warning(
                        "Property %s.%s references missing method id %s",
                        obj.name, prop.name, prop.method_id,
                    )
            om._addProperty(pm)
        # load methods
        methods = self._getMethodsClass(session, obj.class_id, [])
        methods = methods + session.query(Method).filter(Method.object_id == obj.id).all()
        group_methods = {}
        for method in methods:
            if method.name not in group_methods:
                group_methods[method.name] = []
            group_methods[method.name].append(method)

        # Пакетная загрузка Class для owner имён
        class_ids = {
            m.class_id for group in group_methods.values() for m in group if m.class_id
        }
        class_names_by_id = {}
        if class_ids:
            for cls in session.query(Class).filter(Class.id.in_(list(class_ids))).all():
                class_names_by_id[cls.id] = cls.name

        for _, group in group_methods.items():
            if len(group) > 1:
                group = self.methodsSort(group)
            group = [row2dict(item) for item in group]
            for item in group:
                if item['class_id']:
                    item['owner'] = class_names_by_id.get(item['class_id']) or obj.name
                else:
                    item['owner'] = obj.name
            mm = MethodManager(group)
            om._addMethod(mm)

        # get templates from class
        templates = self._getTemplateClass(session, obj.class_id,{})
        templates[obj.name] = obj.template
        om._setTemplates(templates)

        parents = []
        parents = self._getParents(session, obj.class_id, parents)
        om.parents = parents
        om.set_permission(self.get_permissions(om))
        return om

    def _getParents(self, session, id, parents):
        if id:
            cls = session.query(Class).filter(Class.id == id).one_or_none()
            if cls:
                parents.append(cls.name)
                if cls.parent_id:
                    return self._getParents(session, cls.parent_id, parents)
        return parents

    def _getPropertiesClass(self, session, id, properties):
        if id:
            props = session.query(Property).filter(Property.class_id == id).all()
            properties = properties + props
            cls = session.query(Class).filter(Class.id == id).one_or_none()
            if cls and cls.parent_id:
                return self._getPropertiesClass(session, cls.parent_id, properties)
        return properties

    def _getMethodsClass(self, session, id, methods):
        if id:
            meth = session.query(Method).filter(Method.class_id == id).all()
            methods = meth + methods
            cls = session.query(Class).filter(Class.id == id).one_or_none()
            if cls and cls.parent_id:
                return self._getMethodsClass(session, cls.parent_id, methods)
        return methods

    def _getTemplateClass(self, session, id, templates):
        if id:
            cls = session.query(Class).filter(Class.id == id).one_or_none()
            templates[cls.name] = cls.template
            if cls and cls.parent_id:
                return self._getTemplateClass(session, cls.parent_id, templates)
        return templates

    # remove object
    def remove_object(self, object_name):
        self.logger.debug(f"Remove object - name:{object_name}")
        if object_name in self.objects:
            self._invoke_lifecycle(self.objects[object_name], "onStop")
            self._index_remove_object(object_name)
            del self.objects[object_name]
            if object_name in self.stats:
                del self.stats[object_name]
            if object_name in self.clean_objects:
                del self.clean_objects[object_name]

    def rename_object(self, old_name: str, new_name: str, object_id: int) -> None:
        self.logger.debug(f"Rename object - {old_name} -> {new_name}")
        if old_name in self.objects:
            self._invoke_lifecycle(self.objects[old_name], "onStop")
            self._index_remove_object(old_name)
            del self.objects[old_name]
        if old_name in self.stats:
            del self.stats[old_name]
        if old_name in self.clean_objects:
            del self.clean_objects[old_name]
        self.reload_object(object_id)
        self.changeObject("rename", old_name, None, None, new_name)

    def remove_objects_by_class(self, class_id):
        self.logger.debug(f"Remove objects by class - id:{class_id}")
        with session_scope() as session:
            objs = session.query(Object).filter(Object.class_id == class_id).all()
            for obj in objs:
                self.remove_object(obj.name)
            childs = session.query(Class).filter(Class.parent_id == class_id).all()
            for child in childs:
                self.remove_objects_by_class(child.id)

    def sync_missing(self) -> int:
        """Load objects that exist in DB but are not yet in runtime cache."""
        loaded = 0
        with session_scope() as session:
            objs = session.query(Object).order_by(Object.name).all()
            for obj in objs:
                if obj.name in self.objects:
                    continue
                om = self._createObjectManager(session, obj)
                self.objects[obj.name] = om
                self._index_add_object(om)
                if obj.name not in self.stats:
                    self.stats[obj.name] = {'count_get': 1, 'last_get': get_now_to_utc()}
                self._invoke_lifecycle(om, "onInit")
                loaded += 1
        if loaded:
            self.logger.debug("Synced %s missing object(s) into runtime cache", loaded)
        return loaded

    def sync_removed(self) -> int:
        """Evict cached objects that were deleted from DB."""
        with session_scope() as session:
            db_names = {name for (name,) in session.query(Object.name).all()}
        removed = 0
        for name in list(self.objects.keys()):
            if name not in db_names:
                self.remove_object(name)
                removed += 1
        if removed:
            self.logger.debug("Evicted %s stale object(s) from runtime cache", removed)
        return removed

    def sync_cache(self) -> None:
        """Align runtime cache with DB: evict deleted, load missing."""
        self.sync_removed()
        self.sync_missing()

    # reload object
    def reload_object(self, object_id):
        self.logger.debug(f"Reload object - id:{object_id}")
        from app.core.main.ObjectManager import flush_batch_writer_sync
        flush_batch_writer_sync()
        with session_scope() as session:
            obj = session.query(Object).filter(Object.id == object_id).one_or_none()
            if obj:
                self._load_or_reload_object(session, obj)

    def reload_objects_by_class(self, class_id):
        self.logger.debug(f"Reload objects by class - id:{class_id}")
        from app.core.main.ObjectManager import flush_batch_writer_sync
        flush_batch_writer_sync()
        with session_scope() as session:
            objs = session.query(Object).filter(Object.class_id == class_id).order_by(Object.name).all()
            for obj in objs:
                self._load_or_reload_object(session, obj)
            childs = session.query(Class).filter(Class.parent_id == class_id).all()
            for child in childs:
                self.reload_objects_by_class(child.id)

    # preload all storage objects
    def preload_objects(self):
        self.sync_missing()

    def start_background_preload(self, app=None) -> None:
        if not Config.OBJECT_PRELOAD_ENABLED:
            return
        if self._preload_thread and self._preload_thread.is_alive():
            return
        self._preload_stop_event.clear()
        self._preload_thread = threading.Thread(
            target=self._background_preload_worker,
            args=(app,),
            daemon=True,
            name="ObjectPreload",
        )
        self._preload_thread.start()

    def stop_background_preload(self) -> None:
        self._preload_stop_event.set()
        thread = self._preload_thread
        if thread and thread.is_alive():
            thread.join(timeout=5.0)

    def _background_preload_worker(self, app) -> None:
        ctx = app.app_context() if app is not None else nullcontext()
        batch_size = Config.OBJECT_PRELOAD_BATCH_SIZE or 10
        interval = Config.OBJECT_PRELOAD_INTERVAL_SEC or 0.5
        try:
            with ctx:
                with session_scope() as session:
                    names = [o.name for o in session.query(Object).order_by(Object.name).all()]
                total = len(names)
                for i in range(0, total, batch_size):
                    if self._preload_stop_event.is_set():
                        break
                    batch = names[i:i + batch_size]
                    for name in batch:
                        if self._preload_stop_event.is_set():
                            break
                        if name in self.objects:
                            continue
                        self.getObjectByName(name)
                    preloaded = sum(1 for n in names if n in self.objects)
                    self.preload_progress = {"loaded": preloaded, "total": total}
                    self.logger.info("Preloaded %s/%s objects", preloaded, total)
                    if self._preload_stop_event.wait(interval):
                        break
                self.preload_progress = None
        except Exception:
            self.logger.exception("Background object preload failed")
            self.preload_progress = None

    def clear(self):
        self.logger.info("Clear storage")
        self.objects.clear()
        self.stats.clear()
        with self._index_lock:
            self._index_by_class.clear()
            self._index_by_link.clear()
        self.sync_cache()

    def changeObject(self, event, object_name, property_name, method_name, new_value):
        # send event to plugins
        self.logger.info(f"Change object event: {event} Object:{object_name} Property:{property_name} Method:{method_name} New value:{new_value}")
        for _,plugin in plugins.items():
            plugin_obj = plugin["instance"]
            if hasattr(plugin_obj, "changeObject"):
                try:
                    plugin["instance"].changeObject(event, object_name, property_name, method_name, new_value)
                except Exception as ex:
                    self.logger.exception(ex)


objects_storage = ObjectStorage()
