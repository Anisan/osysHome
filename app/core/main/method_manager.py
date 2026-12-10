"""MethodManager: in-memory method metadata and history."""
from __future__ import annotations

import datetime
import json
from collections import deque
from typing import Optional

from app.configuration import Config
from app.database import get_now_to_utc, convert_utc_to_local
from app.logging_config import getLogger

_logger = getLogger('object')


class MethodManager():
    def __init__(self, methods):
        self.methods = methods  # include parents
        self.name = methods[0]["name"]
        self.description = methods[0]["description"]
        self.source = None
        self.count_executed = 0
        self.executed = None
        self.exec_params = None
        self.exec_result = None
        self.exec_time = None
        self._call_history: list[dict] = []
        self.params = None
        self.protected = False
        raw_params = methods[0].get("params") if methods else None
        if raw_params:
            try:
                self.params = json.loads(raw_params) if isinstance(raw_params, str) else raw_params
            except Exception:
                self.params = None
        if isinstance(self.params, dict):
            self.protected = bool(self.params.get("protected", False))

    def to_dict(self):
        result = {
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "methods": self.methods,
            "count_executed": self.count_executed,
            "executed": str(convert_utc_to_local(self.executed)) if self.executed else None,
            "exec_params": self.exec_params,
            "exec_result": self.exec_result,
            "exec_time": self.exec_time
        }
        if self.protected:
            result["protected"] = True
        return result

    def __str__(self):
        return f"MethodManager(name='{self.name}', description='{self.description}')"

    def __repr__(self):
        return self.__str__()

    def _pruneMemoryHistory(self):
        """Удаляет записи вызовов старше окна MEMORY_METHOD_CALLS_WINDOW_SEC."""
        if not self._call_history:
            return
        window_sec = getattr(Config, 'MEMORY_METHOD_CALLS_WINDOW_SEC', 3600)
        now = get_now_to_utc()
        pruned = []
        for entry in self._call_history:
            ts = entry.get('timestamp')
            if ts is None:
                continue
            try:
                age = (now - ts).total_seconds()
            except TypeError:
                continue
            if age <= window_sec:
                pruned.append(entry)
        self._call_history = pruned

    @staticmethod
    def _safeJsonValue(value):
        """Приводит args/result к JSON-совместимому виду."""
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, dict):
            return {str(k): MethodManager._safeJsonValue(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [MethodManager._safeJsonValue(v) for v in value]
        return str(value)

    def _addMemoryHistoryEntry(self, name, source, args, result, timestamp, exec_time=None):
        """Добавляет запись о вызове метода в память."""
        self._pruneMemoryHistory()
        entry = {
            'method': name,
            'source': source,
            'args': args,
            'result': result,
            'timestamp': timestamp,
            'exec_time': exec_time,
        }
        self._call_history.append(entry)
        max_count = getattr(Config, 'MEMORY_METHOD_CALLS_MAX_ENTRIES', 100)
        if len(self._call_history) > max_count:
            self._call_history = self._call_history[-max_count:]

    def _serializeMemoryHistoryEntry(self, entry: dict) -> dict:
        """Сериализует запись истории вызова метода для API/UI."""
        ts = entry.get('timestamp')
        try:
            ts_str = str(convert_utc_to_local(ts)) if ts else None
        except Exception:
            ts_str = str(ts) if ts else None
        return {
            'method': entry.get('method'),
            'source': entry.get('source') or '',
            'args': self._safeJsonValue(entry.get('args')),
            'result': self._safeJsonValue(entry.get('result')),
            'timestamp': ts_str,
            'exec_time': entry.get('exec_time'),
        }

    def getMemoryHistory(self, serialize: bool = True):
        """Возвращает историю вызовов метода в памяти.

        Args:
            serialize: Если True — даты/args/result в JSON-совместимом виде.

        Returns:
            list[dict]: Записи с method, source, args, result, timestamp, exec_time.
        """
        self._pruneMemoryHistory()
        if serialize:
            return [self._serializeMemoryHistoryEntry(e) for e in self._call_history]
        return list(self._call_history)


"""
Manages object properties and methods with permission control.

This class provides functionality to handle object properties and methods with
built-in permission checking. It maintains properties and methods dictionaries,
handles property value updates with history tracking, and performs permission
checks before allowing any operations.

Attributes:
    object_id: The ID of the managed object.
    name: The name of the managed object.
    description: Description of the managed object.
    properties: Dictionary of property managers.
    methods: Dictionary of method managers.
"""
