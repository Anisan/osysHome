"""Thread-local execution source chain helpers for methods/properties."""
from __future__ import annotations

import threading
from typing import Optional

from app.configuration import Config

_SOURCE_SEP = " -> "
_execution_local = threading.local()


def get_execution_source() -> Optional[str]:
    """Текущий контекст выполнения метода в этом потоке (для наследования source)."""
    stack = getattr(_execution_local, "stack", None)
    if stack:
        return stack[-1]
    return None


def _push_execution_source(source: str) -> None:
    stack = getattr(_execution_local, "stack", None)
    if stack is None:
        stack = []
        _execution_local.stack = stack
    stack.append(source)


def _pop_execution_source() -> None:
    stack = getattr(_execution_local, "stack", None)
    if stack:
        stack.pop()


def _truncate_source_chain(source: str) -> str:
    """Ограничивает длину цепочки source (как REACTIVE_MAX_DEPTH)."""
    max_parts = Config.REACTIVE_MAX_DEPTH if Config.REACTIVE_MAX_DEPTH is not None else 20
    parts = source.split(_SOURCE_SEP)
    if len(parts) <= max_parts:
        return source
    keep_tail = max(1, max_parts - 2)
    return _SOURCE_SEP.join([parts[0], "..."] + parts[-keep_tail:])


def _source_root_key(segment: str) -> str:
    """Корень метки: 'WS:eraser' / 'WS:' / 'WS' → 'WS';
    'property:Obj.status' / 'method:Obj.m' — без изменений."""
    segment = (segment or "").strip()
    if not segment:
        return ""
    if segment.startswith("property:") or segment.startswith("method:"):
        return segment
    return segment.split(":", 1)[0]


def _source_chain_led_to(
    incoming: str, parent: Optional[str], object_name: Optional[str] = None
) -> str:
    """Что привело к вызову: явный source и/или родительский контекст."""
    incoming = (incoming or "").strip()
    if not incoming:
        if parent:
            return parent
        return f"self:{object_name}" if object_name else "self"
    if not parent:
        return incoming
    if incoming == parent or incoming.startswith(parent + _SOURCE_SEP):
        return incoming
    if parent.startswith(incoming + _SOURCE_SEP):
        return parent
    parent_first = parent.split(_SOURCE_SEP, 1)[0]
    incoming_first = incoming.split(_SOURCE_SEP, 1)[0]
    # Тот же источник (WS vs WS:/WS:title) — не дублируем корень, оставляем цепочку вызовов
    if (
        _source_root_key(parent_first) == _source_root_key(incoming_first)
        and not incoming.startswith("property:")
        and not incoming.startswith("method:")
    ):
        return parent
    return f"{parent}{_SOURCE_SEP}{incoming}"


def _source_execution_context(led_to: str, object_name: str, method_name: str) -> str:
    """Контекст во время выполнения метода (видят вложенные setProperty/callMethod)."""
    link = f"method:{object_name}.{method_name}"
    if led_to == link or led_to.endswith(_SOURCE_SEP + link):
        return led_to
    return f"{led_to}{_SOURCE_SEP}{link}"


def _append_username_to_source(source: str, username: Optional[str]) -> str:
    """Добавляет username к первому звену: 'WS -> method:Obj.m' → 'WS:user -> method:Obj.m'."""
    if not username:
        return source
    parts = source.split(_SOURCE_SEP) if source else [""]
    first = parts[0]
    if first == username or first.endswith(f":{username}"):
        return source
    parts[0] = f"{first}:{username}" if first else username
    return _SOURCE_SEP.join(parts)


def _source_matches_link(source: str, link: str) -> bool:
    """Проверка, что текущее звено source исходит от плагина/link (с учётом :username).

    Сравнивается последнее звено цепочки, а не её корень:

    - прямой отчёт устройства — ``source == "z2m"`` → подавляем обратный
      вызов плагина (защита от эха);
    - запись из метода, который лишь был запущен плагином, —
      ``source == "z2m -> method:Relay01.switch"`` → НЕ подавляем: это команда,
      которую нужно доставить физическому устройству.
    """
    if not source or not link:
        return False
    last = source.split(_SOURCE_SEP)[-1]
    return last == link or last.startswith(link + ":")


