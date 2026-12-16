"""Оптимизация истории свойств: write-фильтры и in-place rollup.

Конфиг в params.history_optimize (без смены схемы БД).
Чистая логика без доступа к БД — удобно для unit-тестов.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any, Optional


VALID_MODES = frozenset({"none", "collapse_same", "interval", "agg_bucket", "tiered"})
VALID_AGGS = frozenset({None, "avg", "minmax"})
ROLLUP_SOURCE_PREFIX = "rollup:"


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_tier(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    after_days = _as_float(raw.get("after_days"))
    interval_sec = _as_float(raw.get("interval_sec"))
    if after_days is None or after_days < 0:
        after_days = 0.0
    if interval_sec is None or interval_sec <= 0:
        return None
    agg = raw.get("agg")
    if agg in ("", "null", "none", "last"):
        agg = None
    if agg not in VALID_AGGS:
        return None
    return {
        "after_days": float(after_days),
        "interval_sec": float(interval_sec),
        "agg": agg,
    }


def parse_optimize_config(params: Any) -> Optional[dict]:
    """Разбирает params.history_optimize в нормализованный dict.

    Returns:
        None — ключа нет или структура невалидна.
        dict — нормализованный конфиг (даже при enabled=False / mode=none).
    """
    if not isinstance(params, dict):
        return None
    raw = params.get("history_optimize")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return None

    mode = str(raw.get("mode") or "none").strip().lower()
    if mode not in VALID_MODES:
        mode = "none"

    write_raw = raw.get("write") if isinstance(raw.get("write"), dict) else {}
    write = {
        "skip_unchanged": _as_bool(write_raw.get("skip_unchanged"), False),
        "deadband": _as_float(write_raw.get("deadband")),
        "interval_sec": _as_float(write_raw.get("interval_sec")),
    }
    if write["interval_sec"] is not None and write["interval_sec"] <= 0:
        write["interval_sec"] = None

    tiers: list[dict] = []
    tiers_raw = raw.get("tiers")
    if isinstance(tiers_raw, list):
        for item in tiers_raw:
            tier = _normalize_tier(item)
            if tier:
                tiers.append(tier)
    tiers.sort(key=lambda t: t["after_days"])

    # Короткие режимы: один виртуальный tier, если tiers пуст
    if not tiers and mode in {"interval", "agg_bucket"}:
        interval_sec = _as_float(raw.get("interval_sec")) or 300.0
        after_days = _as_float(raw.get("after_days"))
        if after_days is None:
            after_days = 0.0
        agg = raw.get("agg")
        if mode == "interval":
            agg = None
        elif agg in ("", "null", "none", "last"):
            agg = None
        if agg not in VALID_AGGS:
            agg = "avg" if mode == "agg_bucket" else None
        tiers = [{
            "after_days": float(after_days),
            "interval_sec": float(interval_sec),
            "agg": agg,
        }]

    max_points = _as_int(raw.get("max_points"))
    if max_points is not None and max_points <= 0:
        max_points = None

    return {
        "enabled": _as_bool(raw.get("enabled"), False),
        "mode": mode,
        "collapse_same": _as_bool(raw.get("collapse_same"), mode == "collapse_same"),
        "max_points": max_points,
        "write": write,
        "tiers": tiers,
    }


def _values_equal(a: Any, b: Any) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    # Числа: 1 и 1.0 считаем равными
    try:
        fa = float(a)
        fb = float(b)
        if math.isfinite(fa) and math.isfinite(fb):
            return fa == fb
    except (TypeError, ValueError):
        pass
    return str(a) == str(b)


def should_save_history_on_write(
    config: Optional[dict],
    old_value: Any,
    new_value: Any,
    last_history_ts: Optional[datetime],
    now: Optional[datetime] = None,
) -> bool:
    """Нужно ли писать точку в History при setValue.

    Значение свойства обновляется всегда; фильтры только для History.
    """
    if not config:
        return True
    write = config.get("write") or {}
    if not write:
        return True

    if write.get("skip_unchanged") and _values_equal(old_value, new_value):
        return False

    deadband = write.get("deadband")
    if deadband is not None:
        try:
            if abs(float(new_value) - float(old_value)) < float(deadband):
                return False
        except (TypeError, ValueError):
            pass

    interval_sec = write.get("interval_sec")
    if interval_sec is not None and last_history_ts is not None:
        ts_now = now or datetime.utcnow()
        try:
            age = (ts_now - last_history_ts).total_seconds()
        except TypeError:
            age = None
        if age is not None and age < float(interval_sec):
            return False

    return True


def _try_float(value: Any) -> Optional[float]:
    try:
        f = float(value)
        if math.isfinite(f):
            return f
    except (TypeError, ValueError):
        pass
    return None


def collapse_same_rows(rows: list[dict]) -> list[dict]:
    """Схлопывает подряд идущие одинаковые value — оставляет первую точку серии."""
    if not rows:
        return []
    result = [rows[0]]
    prev = rows[0].get("value")
    for row in rows[1:]:
        cur = row.get("value")
        if _values_equal(prev, cur):
            continue
        result.append(row)
        prev = cur
    return result


def _bucket_index(added: datetime, interval_sec: float, epoch: datetime) -> int:
    try:
        delta = (added - epoch).total_seconds()
    except TypeError:
        return 0
    return int(math.floor(delta / interval_sec))


def _reduce_bucket(bucket_rows: list[dict], agg: Optional[str]) -> list[dict]:
    """Сжимает один бакет в 1–2 точки (оригиналы или синтетика)."""
    if not bucket_rows:
        return []
    if len(bucket_rows) == 1:
        return list(bucket_rows)

    if agg is None:
        # last sample — сохраняем исходный id последней точки
        return [bucket_rows[-1]]

    nums = [(r, _try_float(r.get("value"))) for r in bucket_rows]
    if any(v is None for _, v in nums):
        # нечисловые — last
        return [bucket_rows[-1]]

    if agg == "avg":
        values = [v for _, v in nums]
        avg = sum(values) / len(values)
        # время — середина окна по first/last
        t0 = bucket_rows[0]["added"]
        t1 = bucket_rows[-1]["added"]
        try:
            mid = t0 + (t1 - t0) / 2
        except TypeError:
            mid = t1
        return [{
            "id": None,
            "value": str(avg),
            "added": mid,
            "source": f"{ROLLUP_SOURCE_PREFIX}avg",
        }]

    if agg == "minmax":
        min_row = min(nums, key=lambda x: x[1])[0]
        max_row = max(nums, key=lambda x: x[1])[0]
        if min_row is max_row or _values_equal(min_row.get("value"), max_row.get("value")):
            return [{
                "id": None,
                "value": str(min_row.get("value")),
                "added": min_row["added"],
                "source": f"{ROLLUP_SOURCE_PREFIX}minmax",
            }]
        # порядок по времени
        points = [
            {
                "id": None,
                "value": str(min_row.get("value")),
                "added": min_row["added"],
                "source": f"{ROLLUP_SOURCE_PREFIX}minmax:min",
            },
            {
                "id": None,
                "value": str(max_row.get("value")),
                "added": max_row["added"],
                "source": f"{ROLLUP_SOURCE_PREFIX}minmax:max",
            },
        ]
        points.sort(key=lambda r: r["added"])
        return points

    return [bucket_rows[-1]]


def _apply_tiers(rows: list[dict], tiers: list[dict], now: datetime) -> list[dict]:
    if not rows:
        return []
    if not tiers:
        return list(rows)

    # Границы зон: age < first.after_days → raw; далее по возрастанию after_days
    # Для точки выбираем самый «жёсткий» tier с after_days <= age_days
    epoch = datetime(1970, 1, 1)

    # Группируем: raw vs (tier_index, bucket)
    raw: list[dict] = []
    # key: (tier_idx, bucket_idx) -> rows
    buckets: dict[tuple[int, int], list[dict]] = {}

    for row in rows:
        added = row.get("added")
        if added is None:
            raw.append(row)
            continue
        try:
            age_days = (now - added).total_seconds() / 86400.0
        except TypeError:
            raw.append(row)
            continue

        tier_idx = None
        for i, tier in enumerate(tiers):
            if age_days >= tier["after_days"]:
                tier_idx = i
            else:
                break

        if tier_idx is None:
            raw.append(row)
            continue

        tier = tiers[tier_idx]
        bidx = _bucket_index(added, tier["interval_sec"], epoch)
        key = (tier_idx, bidx)
        buckets.setdefault(key, []).append(row)

    result = list(raw)
    for (tier_idx, _), bucket_rows in buckets.items():
        bucket_rows.sort(key=lambda r: r.get("added") or epoch)
        agg = tiers[tier_idx]["agg"]
        result.extend(_reduce_bucket(bucket_rows, agg))

    result.sort(key=lambda r: r.get("added") or epoch)
    return result


def apply_max_points(rows: list[dict], max_points: Optional[int]) -> list[dict]:
    if not max_points or max_points <= 0 or len(rows) <= max_points:
        return list(rows)
    return list(rows[-max_points:])


def plan_rollup(
    rows: list[dict],
    config: Optional[dict],
    now: Optional[datetime] = None,
) -> tuple[set[Any], list[dict]]:
    """Строит план in-place rollup.

    Args:
        rows: точки с ключами id, value, added, source (желательно по added ASC).
        config: результат parse_optimize_config.
        now: UTC сейчас.

    Returns:
        keep_ids: id исходных строк, которые оставляем.
        insert_rows: новые строки {value, added, source} без id.
    """
    if not rows:
        return set(), []

    ts_now = now or datetime.utcnow()
    ordered = sorted(rows, key=lambda r: r.get("added") or datetime.min)

    if not config or not config.get("enabled"):
        keep = {r["id"] for r in ordered if r.get("id") is not None}
        return keep, []

    mode = config.get("mode") or "none"
    if mode == "none" and not config.get("collapse_same") and not config.get("max_points"):
        keep = {r["id"] for r in ordered if r.get("id") is not None}
        return keep, []

    working = list(ordered)

    do_collapse = bool(config.get("collapse_same")) or mode == "collapse_same"
    if do_collapse:
        working = collapse_same_rows(working)

    if mode in {"interval", "agg_bucket", "tiered"}:
        tiers = config.get("tiers") or []
        working = _apply_tiers(working, tiers, ts_now)
    elif mode == "collapse_same":
        pass  # уже схлопнули
    elif mode == "none":
        pass

    working = apply_max_points(working, config.get("max_points"))

    keep_ids: set[Any] = set()
    insert_rows: list[dict] = []
    for row in working:
        rid = row.get("id")
        if rid is not None:
            keep_ids.add(rid)
        else:
            insert_rows.append({
                "value": row.get("value"),
                "added": row.get("added"),
                "source": row.get("source") or f"{ROLLUP_SOURCE_PREFIX}point",
            })

    return keep_ids, insert_rows


def rollup_needed(config: Optional[dict]) -> bool:
    """Нужно ли запускать фоновый rollup в cleanHistory."""
    if not config or not config.get("enabled"):
        return False
    mode = config.get("mode") or "none"
    if mode != "none":
        return True
    if config.get("collapse_same"):
        return True
    if config.get("max_points"):
        return True
    return False
