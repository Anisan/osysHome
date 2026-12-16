"""BatchWriter: batched persistence of property values and history."""
from __future__ import annotations

import datetime
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

from app.configuration import Config
from app.database import session_scope, convert_utc_to_local, get_now_to_utc
from app.core.lib.common import (
    writeCoreSystemStatsMetric,
    incrementCoreSystemStatsMetric,
    flushBufferedCoreSystemStatsMetrics,
)
from app.core.lib.constants import PropertyType, SYSTEM_STATS_SOURCE
from app.core.models.Clasess import Value, History
from app.logging_config import getLogger

_logger = getLogger('object')


@dataclass
class ValueUpdate:
    """Структура для хранения обновления значения"""
    value_id: int
    value: str
    changed: datetime.datetime
    source: str
    save_history: bool
    history_value: Optional[str] = None
    history_only: bool = False  # Если True, обновляется только история, не само значение
    explicit_date: bool = False  # Если True, дата была указана явно (нужно проверять дубликаты)
    internal: bool = False  # Если True, запись от SystemStats — не учитывается во внешней статистике


class BatchWriter:
    """Батчер для групповой записи значений и истории в БД"""

    def __init__(
        self,
        flush_interval: float = 0.5,
        max_size: int = 0,
    ):
        """
        Args:
            flush_interval: Интервал в секундах для принудительной записи батча
            max_size: Flush при достижении N записей в батче (0 — только по таймеру)
        """
        self.flush_interval = flush_interval
        self.max_size = int(max_size or 0)
        self._lock = threading.Lock()
        self._batch: list[ValueUpdate] = []
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._flush_thread: Optional[threading.Thread] = None  # один in-flight async flush
        self._max_requeue = 10000  # лимит возврата батча в очередь при ошибке
        # Статистика
        self._total_added = 0  # Всего добавлено записей
        self._total_flushed = 0  # Всего выполнено записей в БД
        self._total_values_updated = 0  # Всего обновлено значений
        self._total_history_inserted = 0  # Всего вставлено записей истории
        self._total_errors = 0  # Всего ошибок (внешние батчи)
        self._total_internal_errors = 0  # Ошибки батчей только с internal-записями
        self._total_internal_added = 0  # Внутренних записей (SystemStats)
        self._total_internal_values_updated = 0  # Внутренних обновлений значений
        self._total_internal_history_inserted = 0  # Внутренних вставок истории
        self._flush_history: deque = deque(maxlen=100)  # История последних flush
        self._last_flush_time: Optional[datetime.datetime] = None
        self._last_error: Optional[str] = None
        self._last_error_time: Optional[datetime.datetime] = None
        self._start_worker()

    def _start_worker(self):
        """Запускает фоновый поток для периодической записи батчей"""
        def worker():
            while not self._stop_event.is_set():
                self._stop_event.wait(timeout=self.flush_interval)
                if not self._stop_event.is_set():
                    # Avoid empty flush entries from background worker.
                    # Tests expect flush_history only when _flush_internal() is called explicitly
                    # or when there is at least one pending batch item.
                    with self._lock:
                        should_flush = bool(self._batch)
                    if should_flush:
                        # Выполняем запись напрямую в этом потоке
                        self._flush_internal()

        self._worker_thread = threading.Thread(target=worker, daemon=True, name="BatchWriter")
        self._worker_thread.start()

    def add(self, value_update: ValueUpdate):
        """Добавляет запись в батч; при max_size > 0 может запустить асинхронный flush."""
        should_flush = False
        with self._lock:
            self._batch.append(value_update)
            self._total_added += 1
            if value_update.internal:
                self._total_internal_added += 1
            if self.max_size > 0 and len(self._batch) >= self.max_size:
                should_flush = True
        if should_flush:
            self.flush()

    def flush(self):
        """Принудительно записывает текущий батч (асинхронно, один in-flight)."""
        with self._lock:
            if self._flush_thread is not None and self._flush_thread.is_alive():
                return
            thread = threading.Thread(
                target=self._flush_internal, daemon=True, name="BatchWriterFlush"
            )
            self._flush_thread = thread
            thread.start()

    def flush_sync(self):
        """Принудительно и синхронно записывает текущий батч (для init-сценариев)"""
        self._flush_internal()

    def _append_flush_history(
        self,
        *,
        duration_seconds: float,
        batch_size: int,
        values_count: int,
        history_count: int,
        success: bool,
        error: Optional[str] = None,
    ):
        self._flush_history.append({
            "duration_seconds": round(duration_seconds, 4),
            "batch_size": batch_size,
            "values_count": values_count,
            "history_count": history_count,
            "success": success,
            "error": error,
            "timestamp": convert_utc_to_local(get_now_to_utc()).isoformat(),
        })

    def _flush_internal(self):
        """Внутренний метод для записи батча (вызывается в отдельном потоке)"""
        start_time = time.time()
        values_count = 0
        history_count = 0
        batch = None
        batch_size = 0

        try:
            with self._lock:
                if not self._batch:
                    execution_time = time.time() - start_time
                    self._append_flush_history(
                        duration_seconds=execution_time,
                        batch_size=0,
                        values_count=0,
                        history_count=0,
                        success=True,
                    )
                    return
                batch = self._batch[:]
                self._batch.clear()

            batch_size = len(batch)
            if not batch:
                execution_time = time.time() - start_time
                with self._lock:
                    self._append_flush_history(
                        duration_seconds=execution_time,
                        batch_size=0,
                        values_count=0,
                        history_count=0,
                        success=True,
                    )
                return

            with session_scope() as session:
                # Группируем обновления по value_id (последнее значение для каждого value_id)
                value_updates = {}
                history_records = []
                internal_by_value_id: dict[int, bool] = {}
                internal_history_count = 0

                for update_item in batch:
                    # Сохраняем последнее значение для каждого value_id только если не history_only
                    if not update_item.history_only:
                        value_updates[update_item.value_id] = {
                            'value': update_item.value,
                            'changed': update_item.changed,
                            'source': update_item.source
                        }
                        internal_by_value_id[update_item.value_id] = update_item.internal

                    # Собираем записи истории
                    if update_item.save_history and update_item.history_value is not None:
                        history_records.append({
                            'value_id': update_item.value_id,
                            'value': update_item.history_value,
                            'added': update_item.changed,
                            'source': update_item.source,
                            'explicit_date': update_item.explicit_date
                        })
                        if update_item.internal:
                            internal_history_count += 1

                # Bulk update для значений
                if value_updates:
                    values_count = len(value_updates)
                    # Используем bulk_update_mappings для эффективности
                    # Если не поддерживается, используем цикл с update
                    try:
                        update_mappings = [
                            {
                                'id': value_id,
                                'value': data['value'],
                                'changed': data['changed'],
                                'source': data['source']
                            }
                            for value_id, data in value_updates.items()
                        ]
                        session.bulk_update_mappings(Value, update_mappings)
                    except (AttributeError, TypeError):
                        # Fallback для старых версий SQLAlchemy
                        from sqlalchemy import update
                        for value_id, data in value_updates.items():
                            stmt = update(Value).where(Value.id == value_id).values(
                                value=data['value'],
                                changed=data['changed'],
                                source=data['source']
                            )
                            session.execute(stmt)

                # Bulk insert/update для истории
                if history_records:
                    history_count = 0
                    # Группируем по (value_id, added, source) для проверки дубликатов
                    history_by_key = {}
                    history_with_explicit_date = []
                    for record in history_records:
                        key = (record['value_id'], record['added'], record['source'])
                        history_by_key[key] = record
                        # Сохраняем информацию о том, была ли дата указана явно
                        # Проверяем дубликаты только для записей с явно указанной датой
                        if record.get('explicit_date', False):
                            history_with_explicit_date.append(key)
                    
                    # Проверяем существующие записи только для записей с явно указанной датой
                    # Если дата не указана явно (используется текущее время), вероятность дубликата крайне мала
                    existing_history = {}
                    if history_with_explicit_date:
                        # Собираем только записи с явно указанными датами для проверки
                        explicit_records = [history_by_key[key] for key in history_with_explicit_date]
                        value_ids = set(r['value_id'] for r in explicit_records)
                        added_dates = set(r['added'] for r in explicit_records)
                        sources = set(r['source'] for r in explicit_records)
                        existing_records = session.query(History).filter(
                            History.value_id.in_(value_ids),
                            History.added.in_(added_dates),
                            History.source.in_(sources)
                        ).all()
                        for record in existing_records:
                            key = (record.value_id, record.added, record.source)
                            existing_history[key] = record
                    
                    # Разделяем на обновления и вставки
                    history_inserts = []
                    
                    for key, record in history_by_key.items():
                        if key in existing_history:
                            # Обновляем существующую запись только если source совпадает
                            existing_record = existing_history[key]
                            existing_record.value = record['value']
                            # source уже совпадает, так как он в ключе
                            # Обновление применяется напрямую к объекту, будет сохранено при commit
                            history_count += 1
                        else:
                            # Вставляем новую запись (удаляем explicit_date из записи перед вставкой)
                            insert_record = {k: v for k, v in record.items() if k != 'explicit_date'}
                            history_inserts.append(insert_record)
                            history_count += 1
                    
                    # Выполняем bulk insert для новых записей
                    if history_inserts:
                        session.bulk_insert_mappings(History, history_inserts)
                    
                    # Обновления уже применены к объектам, они будут сохранены при commit

                session.commit()
                
                # Обновляем статистику при успехе
                execution_time = time.time() - start_time
                internal_values = sum(
                    1 for vid in value_updates if internal_by_value_id.get(vid, False)
                )
                with self._lock:
                    self._total_flushed += 1
                    self._total_values_updated += values_count
                    self._total_history_inserted += history_count
                    self._total_internal_values_updated += internal_values
                    self._total_internal_history_inserted += internal_history_count
                    self._last_flush_time = get_now_to_utc()
                    self._append_flush_history(
                        duration_seconds=execution_time,
                        batch_size=batch_size,
                        values_count=values_count,
                        history_count=history_count,
                        success=True,
                    )
                ext_values = values_count - internal_values
                ext_history = history_count - internal_history_count
                writeCoreSystemStatsMetric(
                    "batch_queue_size",
                    0,
                    description="Current batch queue size",
                    prop_type=PropertyType.Integer,
                    source=SYSTEM_STATS_SOURCE,
                )
                writeCoreSystemStatsMetric(
                    "batch_avg_flush_ms",
                    round(execution_time * 1000.0, 2),
                    description="Batch flush duration (ms, event-driven)",
                    prop_type=PropertyType.Float,
                    source=SYSTEM_STATS_SOURCE,
                )
                if ext_values > 0:
                    incrementCoreSystemStatsMetric(
                        "batch_values_updated",
                        ext_values,
                        description="External value updates",
                        source=SYSTEM_STATS_SOURCE,
                    )
                if ext_history > 0:
                    incrementCoreSystemStatsMetric(
                        "batch_history_inserted",
                        ext_history,
                        description="External history inserts",
                        source=SYSTEM_STATS_SOURCE,
                    )

        except Exception as ex:
            error_msg = str(ex)
            _logger.exception("Error in batch write: %s", ex, exc_info=True)
            execution_time = time.time() - start_time
            # Обновляем статистику ошибок
            with self._lock:
                if batch:
                    # Вернуть батч в очередь с лимитом размера (новые записи важнее)
                    combined = batch + self._batch
                    if len(combined) > self._max_requeue:
                        dropped = len(combined) - self._max_requeue
                        combined = combined[-self._max_requeue:]
                        _logger.warning(
                            "BatchWriter requeue truncated by %s items (max_requeue=%s)",
                            dropped, self._max_requeue,
                        )
                    self._batch = combined
                if batch and any(not item.internal for item in batch):
                    self._total_errors += 1
                    incrementCoreSystemStatsMetric(
                        "batch_total_errors",
                        1,
                        description="Total external batch write errors",
                        source=SYSTEM_STATS_SOURCE,
                    )
                elif batch:
                    self._total_internal_errors += 1
                self._last_error = error_msg
                self._last_error_time = get_now_to_utc()
                self._append_flush_history(
                    duration_seconds=execution_time,
                    batch_size=batch_size if batch else 0,
                    values_count=0,
                    history_count=0,
                    success=False,
                    error=error_msg,
                )
        finally:
            flushBufferedCoreSystemStatsMetrics()

    def shutdown(self, wait: bool = True):
        """Корректное завершение: остановить worker и синхронно сбросить батч."""
        self._stop_event.set()
        # Синхронный flush — async flush() здесь гонка и может не успеть до exit
        self.flush_sync()
        if wait and self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=2.0)
    
    def get_stats(self):
        """Возвращает статистику работы батчера"""
        with self._lock:
            current_batch_size = len(self._batch)
            flush_history = list(self._flush_history)
            successful_durations = [
                entry["duration_seconds"]
                for entry in flush_history
                if entry.get("success") and entry.get("batch_size", 0) > 0
            ]
            avg_flush_time = sum(successful_durations) / len(successful_durations) if successful_durations else 0
            min_flush_time = min(successful_durations) if successful_durations else 0
            max_flush_time = max(successful_durations) if successful_durations else 0

            ext_added = self._total_added - self._total_internal_added
            ext_values = self._total_values_updated - self._total_internal_values_updated
            ext_history = self._total_history_inserted - self._total_internal_history_inserted
            ext_flushed = max(self._total_flushed, 1)
            ext_errors = self._total_errors

            return {
                "flush_interval": self.flush_interval,
                "max_size": self.max_size,
                "current_batch_size": current_batch_size,
                "worker_thread_alive": self._worker_thread.is_alive() if self._worker_thread else False,
                "total_added": self._total_added,
                "total_flushed": self._total_flushed,
                "total_values_updated": self._total_values_updated,
                "total_history_inserted": self._total_history_inserted,
                "total_errors": self._total_errors,
                "total_internal_errors": self._total_internal_errors,
                "last_flush_time": convert_utc_to_local(self._last_flush_time).isoformat() if self._last_flush_time else None,
                "last_error": self._last_error,
                "last_error_time": convert_utc_to_local(self._last_error_time).isoformat() if self._last_error_time else None,
                "execution_time": {
                    "avg_seconds": round(avg_flush_time, 4),
                    "min_seconds": round(min_flush_time, 4),
                    "max_seconds": round(max_flush_time, 4),
                    "count": len(flush_history)
                },
                "flush_history": flush_history,
                "efficiency": {
                    "avg_batch_size": round(ext_added / ext_flushed, 2) if self._total_flushed > 0 else 0,
                    "error_rate": round((ext_errors / ext_flushed * 100), 2) if self._total_flushed > 0 else 0
                },
                "external": {
                    "total_added": ext_added,
                    "total_values_updated": ext_values,
                    "total_history_inserted": ext_history,
                    "total_errors": ext_errors,
                }
            }


# Глобальный экземпляр батчера
_batch_writer = BatchWriter(
    flush_interval=Config.BATCH_WRITER_FLUSH_INTERVAL,
    max_size=getattr(Config, 'BATCH_WRITER_MAX_SIZE', 0),
)


def shutdown_batch_writer():
    """Функция для корректного завершения работы батчера при остановке приложения"""
    _batch_writer.shutdown(wait=True)


def get_batch_writer_stats():
    """Публичная статистика глобального BatchWriter (для диагностики/мониторинга)."""
    return _batch_writer.get_stats()


def flush_batch_writer_sync():
    """Синхронный flush глобального BatchWriter (для диагностики на БД пользователя)."""
    _batch_writer.flush_sync()


