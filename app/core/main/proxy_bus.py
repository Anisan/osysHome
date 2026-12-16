"""Шина подписок на изменения свойств / вызовы методов.

Плагины с action ``proxy`` остаются глобальными слушателями (broadcast).
Дополнительно плагин может подписаться на конкретный объект/свойство
через :func:`subscribe`, не объявляя ``proxy`` в actions.
"""
from __future__ import annotations

import threading
from typing import Any, List, Optional, Set

from app.core.lib.common import getModule, getModulesByAction

_lock = threading.RLock()
# Ключ: "Object.prop" | "Object.*" | "*.prop" | "*.*" → имена плагинов
_subscriptions: dict[str, Set[str]] = {}


def subscribe(
    plugin_name: str,
    object_name: str = "*",
    property_name: str = "*",
) -> None:
    """Подписать плагин на изменения свойства (или маску)."""
    key = f"{object_name}.{property_name}"
    with _lock:
        _subscriptions.setdefault(key, set()).add(plugin_name)


def unsubscribe(
    plugin_name: str,
    object_name: str = "*",
    property_name: str = "*",
) -> None:
    """Снять подписку плагина."""
    key = f"{object_name}.{property_name}"
    with _lock:
        names = _subscriptions.get(key)
        if not names:
            return
        names.discard(plugin_name)
        if not names:
            del _subscriptions[key]


def clear_subscriptions(plugin_name: Optional[str] = None) -> None:
    """Очистить все подписки или только для одного плагина."""
    with _lock:
        if plugin_name is None:
            _subscriptions.clear()
            return
        for key in list(_subscriptions):
            _subscriptions[key].discard(plugin_name)
            if not _subscriptions[key]:
                del _subscriptions[key]


def iter_property_listeners(
    object_name: str,
    property_name: Optional[str],
) -> List[Any]:
    """Глобальные proxy-плагины + точечные подписчики (без дублей)."""
    seen: Set[str] = set()
    result: List[Any] = []

    for plugin in getModulesByAction("proxy"):
        name = getattr(plugin, "name", None) or str(id(plugin))
        if name in seen:
            continue
        seen.add(name)
        result.append(plugin)

    keys = ["*.*", f"{object_name}.*"]
    if property_name:
        keys.append(f"*.{property_name}")
        keys.append(f"{object_name}.{property_name}")

    with _lock:
        names: Set[str] = set()
        for key in keys:
            names |= _subscriptions.get(key, set())

    for pname in names:
        if pname in seen:
            continue
        plugin = getModule(pname)
        if plugin is not None:
            seen.add(pname)
            result.append(plugin)

    return result
