from pymavlink import mavutil
from collections import defaultdict
import csv
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

try:
    from native import reader as native_reader
except ImportError:  # пакет native может отсутствовать в урезанной сборке
    native_reader = None


GPS_EPOCH_UNIX = 315964800       # 1980-01-06 00:00:00 UTC
SECONDS_PER_WEEK = 604800

# Моменты введения високосных секунд (UTC) и итоговая разница GPS-UTC после них.
LEAP_SECONDS = (
    (1981, 7, 1, 1), (1982, 7, 1, 2), (1983, 7, 1, 3), (1985, 7, 1, 4),
    (1988, 1, 1, 5), (1990, 1, 1, 6), (1991, 1, 1, 7), (1992, 7, 1, 8),
    (1993, 7, 1, 9), (1994, 7, 1, 10), (1996, 1, 1, 11), (1997, 7, 1, 12),
    (1999, 1, 1, 13), (2006, 1, 1, 14), (2009, 1, 1, 15), (2012, 7, 1, 16),
    (2015, 7, 1, 17), (2017, 1, 1, 18),
)
# Граница в шкале GPS: UTC-момент + новое значение разницы.
_LEAP_GPS_BOUNDS = np.array(
    [datetime(y, m, d, tzinfo=timezone.utc).timestamp() + off for y, m, d, off in LEAP_SECONDS]
)
_LEAP_OFFSETS = np.array([0] + [off for *_, off in LEAP_SECONDS], dtype=float)

# Тип сборки из VER.BU (AP_Vehicle_Type.h) -> ключ таблицы режимов.
VEHICLE_BY_BUILD = {1: 'Rover', 2: 'Copter', 3: 'Plane', 4: 'Tracker', 7: 'Sub', 12: 'Blimp', 13: 'Copter'}
VEHICLE_BY_TEXT = (
    ('arducopter', 'Copter'), ('apm:copter', 'Copter'), ('heli', 'Copter'),
    ('arduplane', 'Plane'), ('apm:plane', 'Plane'),
    ('ardurover', 'Rover'), ('apm:rover', 'Rover'), ('rover', 'Rover'),
    ('ardusub', 'Sub'), ('antennatracker', 'Tracker'), ('blimp', 'Blimp'),
)


def gps_week_ms_to_unix(gps_week, gps_ms):
    """GPS-неделя + мс от начала недели -> UTC-секунды Unix (с учётом leap seconds).

    Работает со скалярами и с массивами numpy. Некорректные пары дают NaN.
    """
    week = np.asarray(gps_week, dtype=float)
    ms = np.asarray(gps_ms, dtype=float)
    valid = (week > 0) & (ms >= 0) & (ms < SECONDS_PER_WEEK * 1000)
    gps_seconds = GPS_EPOCH_UNIX + week * SECONDS_PER_WEEK + ms / 1000.0
    leap = _LEAP_OFFSETS[np.searchsorted(_LEAP_GPS_BOUNDS, gps_seconds, side='right')]
    result = np.where(valid, gps_seconds - leap, np.nan)
    return float(result) if result.ndim == 0 else result


class MessageTable:
    """Все сообщения одного типа в виде столбцов numpy."""

    def __init__(self, name: str, rows: int, seq: np.ndarray):
        self.name = name
        self.rows = rows
        self.seq = seq
        self.raw: Dict[str, np.ndarray] = {}        # все поля, включая TimeUS/TimeMS
        self.present: Dict[str, Optional[np.ndarray]] = {}
        self.fields: List[str] = []                 # поля данных (без TimeUS/TimeMS)
        self.time_s = np.full(rows, np.nan)          # TimeUS в секундах
        self.time_raw = np.full(rows, -1, dtype=np.int64)  # TimeUS в микросекундах
        self.gps_native = np.full(rows, np.nan)      # GPS-время из GWk/GMS самого сообщения
        self.gps = np.full(rows, np.nan)             # итоговое GPS-время (с сопряжением)

    def add_column(self, name, values, present=None):
        self.raw[name] = values
        self.present[name] = present

    def has_value(self, name) -> np.ndarray:
        present = self.present.get(name)
        return np.ones(self.rows, dtype=bool) if present is None else present

    def is_numeric(self, name) -> bool:
        return self.raw[name].dtype.kind in 'iuf'

    def value(self, name, row):
        if not self.has_value(name)[row]:
            return None
        return self.raw[name][row].item() if hasattr(self.raw[name][row], 'item') else self.raw[name][row]


class LogProcessor:
    def __init__(self, logfile_path):
        self.logfile_path: str = logfile_path
        self.tables: Dict[str, MessageTable] = {}
        self.message_descriptions: Dict[str, str] = self._load_message_descriptions()
        self.time_offset: Optional[float] = None
        self.manual_time_sync: Optional[Dict[str, Any]] = None
        self.parser_name: str = ''
        self.parse_seconds: float = 0.0
        self.vehicle_type: Optional[str] = None

    # ------------------------------------------------------------------
    # Чтение лога
    # ------------------------------------------------------------------

    def parse_log(self):
        self.tables = {}
        self.time_offset = None
        self.manual_time_sync = None
        started = time.perf_counter()

        native_error = None
        if (
            native_reader is not None
            and self.logfile_path.lower().endswith('.bin')
        ):
            try:
                self._load_native()
                self.parser_name = 'C++ (dflog)'
            except RuntimeError as error:
                native_error = str(error)
                self.tables = {}
        if not self.tables:
            if native_error:
                print(f'C++-парсер недоступен ({native_error}); используется pymavlink')
            self._load_pymavlink()
            self.parser_name = 'pymavlink'

        self._compute_timestamps()
        self.vehicle_type = self._detect_vehicle_type()
        self.parse_seconds = time.perf_counter() - started
        print(f'Лог прочитан за {self.parse_seconds:.2f} с ({self.parser_name})')

    def _load_native(self):
        tables, _stats = native_reader.read_dataflash(self.logfile_path)
        for name, native_table in tables.items():
            table = MessageTable(name, native_table.rows, native_table.seq)
            for column, (values, present) in native_table.columns.items():
                table.add_column(column, values, present)
            self.tables[name] = table

    def _load_pymavlink(self):
        mav = mavutil.mavlink_connection(self.logfile_path, input='bin')
        rows = defaultdict(list)
        seqs = defaultdict(list)
        fieldnames = {}
        seq = 0
        try:
            while True:
                msg = mav.recv_match()
                if msg is None:
                    break
                msg_type = msg.get_type()
                if msg_type == 'BAD_DATA':
                    continue
                names = fieldnames.get(msg_type)
                if names is None:
                    names = fieldnames[msg_type] = list(msg.get_fieldnames())
                rows[msg_type].append([getattr(msg, field, None) for field in names])
                seqs[msg_type].append(seq)
                seq += 1
        finally:
            mav.close()

        for msg_type, values in rows.items():
            table = MessageTable(msg_type, len(values), np.asarray(seqs[msg_type], dtype=np.int64))
            for index, field in enumerate(fieldnames[msg_type]):
                column = [row[index] if index < len(row) else None for row in values]
                array, present = self._column_to_array(column)
                table.add_column(field, array, present)
            self.tables[msg_type] = table

    @staticmethod
    def _column_to_array(values):
        present = np.array([value is not None for value in values], dtype=bool)
        sample = [value for value in values if value is not None]
        if sample and all(isinstance(v, (int, np.integer)) and not isinstance(v, bool) for v in sample):
            if all(-2**63 <= int(v) < 2**63 for v in sample):
                array = np.array([0 if v is None else int(v) for v in values], dtype=np.int64)
                return array, None if present.all() else present
        if sample and all(isinstance(v, (int, float, np.integer, np.floating)) for v in sample):
            array = np.array([np.nan if v is None else float(v) for v in values], dtype=float)
            return array, None if present.all() else present
        array = np.empty(len(values), dtype=object)
        array[:] = ['' if v is None else (v if isinstance(v, str) else str(list(v)) if hasattr(v, 'tolist') else str(v)) for v in values]
        return array, None if present.all() else present

    # ------------------------------------------------------------------
    # Временные шкалы
    # ------------------------------------------------------------------

    def _compute_timestamps(self):
        for table in self.tables.values():
            self._prepare_table(table)

        # Старые логи: GPS без TimeUS и без поля T берёт бортовое время
        # последнего предшествующего сообщения с TimeUS (как и раньше).
        need_borrow = [
            t for t in self.tables.values()
            if np.isnan(t.time_s).all() and np.isfinite(t.gps_native).any()
        ]
        if need_borrow:
            seq_parts, time_parts, raw_parts = [], [], []
            for t in self.tables.values():
                valid = np.isfinite(t.time_s)
                seq_parts.append(t.seq[valid])
                time_parts.append(t.time_s[valid])
                raw_parts.append(t.time_raw[valid])
            all_seq = np.concatenate(seq_parts) if seq_parts else np.empty(0, dtype=np.int64)
            order = np.argsort(all_seq, kind='stable')
            all_seq = all_seq[order]
            all_time = np.concatenate(time_parts)[order] if time_parts else np.empty(0)
            all_raw = np.concatenate(raw_parts)[order] if raw_parts else np.empty(0, dtype=np.int64)
            for t in need_borrow:
                idx = np.searchsorted(all_seq, t.seq, side='left') - 1
                ok = (idx >= 0) & np.isfinite(t.gps_native)
                t.time_s[ok] = all_time[idx[ok]]
                t.time_raw[ok] = all_raw[idx[ok]]

        offsets = []
        for t in self.tables.values():
            pair = np.isfinite(t.gps_native) & np.isfinite(t.time_s)
            if pair.any():
                offsets.append(t.gps_native[pair] - t.time_s[pair])
        if offsets:
            offsets = np.concatenate(offsets)
            center = float(np.median(offsets))
            inliers = offsets[np.abs(offsets - center) < 10.0]
            if len(inliers):
                self.time_offset = float(np.median(inliers))
            print(f'Синхронизация GPS/TimeUS: {len(offsets)} точек, смещение {self.time_offset} сек')
        else:
            print('Синхронизация GPS/TimeUS недоступна')

        self._recalculate_timestamps()

    def _prepare_table(self, table: MessageTable):
        raw = table.raw
        if 'TimeUS' in raw and raw['TimeUS'].dtype.kind in 'iuf':
            ok = table.has_value('TimeUS')
            values = raw['TimeUS']
            table.time_raw = np.where(ok, values, -1).astype(np.int64)
            table.time_s = np.where(ok, values / 1_000_000.0, np.nan)
        elif 'TimeMS' in raw and table.name != 'GPS' and raw['TimeMS'].dtype.kind in 'iuf':
            ok = table.has_value('TimeMS')
            values = raw['TimeMS']
            table.time_raw = np.where(ok, (values * 1000), -1).astype(np.int64)
            table.time_s = np.where(ok, values / 1000.0, np.nan)
        elif table.name == 'GPS' and 'T' in raw and raw['T'].dtype.kind in 'iu':
            # Старый формат GPS: TimeMS — это время GPS-недели, а T — бортовое время, мс.
            ok = table.has_value('T')
            values = raw['T']
            table.time_raw = np.where(ok, values * 1000, -1).astype(np.int64)
            table.time_s = np.where(ok, values / 1000.0, np.nan)

        week_name = ms_name = None
        if 'GWk' in raw and 'GMS' in raw:
            week_name, ms_name = 'GWk', 'GMS'
        elif table.name == 'GPS' and 'Week' in raw and 'TimeMS' in raw:
            week_name, ms_name = 'Week', 'TimeMS'
        if week_name and raw[week_name].dtype.kind in 'iuf' and raw[ms_name].dtype.kind in 'iuf':
            ok = table.has_value(week_name) & table.has_value(ms_name)
            gps = gps_week_ms_to_unix(raw[week_name], raw[ms_name])
            table.gps_native = np.where(ok, gps, np.nan)

        table.fields = [name for name in raw if name not in ('TimeUS', 'TimeMS')]
        if table.name == 'GPS':
            if 'Week' in raw and 'GWk' not in raw:
                raw['GWk'] = raw['Week']
                table.present['GWk'] = table.present.get('Week')
                table.fields.append('GWk')
            if 'TimeMS' in raw and 'GMS' not in raw:
                raw['GMS'] = raw['TimeMS']
                table.present['GMS'] = table.present.get('TimeMS')
                table.fields.append('GMS')

    def _gps_to_seconds(self, gps_week, gps_ms):
        """Скалярная обёртка: 0.0 для некорректных значений (как раньше)."""
        value = gps_week_ms_to_unix(gps_week, gps_ms)
        return 0.0 if not np.isfinite(value) else value

    def _timeus_to_gps(self):
        """Добавляет GPS-время сообщениям, у которых есть TimeUS, но нет GPS."""
        self._recalculate_timestamps()

    def set_manual_time_sync(self, gps_week, gps_ms, time_us):
        """Ручное сопряжение: пара (GWk, GMS) == TimeUS (мкс). Возвращает смещение, сек."""
        gps_week = int(gps_week)
        gps_ms = int(gps_ms)
        time_us = int(time_us)
        gps_seconds = self._gps_to_seconds(gps_week, gps_ms)
        if gps_seconds <= 0 or time_us < 0:
            raise ValueError('Некорректные значения GPS или TimeUS для ручной синхронизации')

        offset = gps_seconds - time_us / 1_000_000.0
        self.manual_time_sync = {
            'GWk': gps_week,
            'GMS': gps_ms,
            'TimeUS': time_us,
            'offset': offset,
        }
        self._recalculate_timestamps()
        return offset

    def clear_manual_time_sync(self):
        """Сбрасывает ручную метку и возвращает автоматическое сопряжение."""
        self.manual_time_sync = None
        self._recalculate_timestamps()

    def get_active_offset(self) -> Optional[float]:
        if self.manual_time_sync is not None:
            return self.manual_time_sync['offset']
        return self.time_offset

    def _recalculate_timestamps(self):
        """Итоговое GPS-время.

        Без ручной метки: собственное GPS-время сообщения (GWk/GMS), иначе TimeUS + смещение.
        С ручной меткой: все сообщения, включая GPS, переводятся по одному смещению,
        чтобы вся шкала времени согласовывалась с выбранной точкой.
        """
        offset = self.get_active_offset()
        manual = self.manual_time_sync is not None
        for t in self.tables.values():
            derived = t.time_s + offset if offset is not None else np.full(t.rows, np.nan)
            if manual:
                t.gps = np.where(np.isfinite(derived), derived, t.gps_native)
            else:
                t.gps = np.where(np.isfinite(t.gps_native), t.gps_native, derived)

    def _time_array(self, table: MessageTable, time_type: str):
        if time_type == 'GPS':
            return table.gps
        return table.time_s

    # ------------------------------------------------------------------
    # Данные для графиков
    # ------------------------------------------------------------------

    def _split_name(self, parameter_name):
        msg_type, field_name = parameter_name.split('.', 1)
        table = self.tables.get(msg_type)
        if table is None or field_name not in table.raw:
            return None, None
        return table, field_name

    def _parameter_mask(self, parameter_name, table, field_name, time_type):
        mask = table.has_value(field_name) & np.isfinite(self._time_array(table, time_type))
        if parameter_name in ('GPS.Week', 'GPS.GWk'):
            mask &= table.raw[field_name] != 0
        return mask

    def get_parameter_rows(self, parameter_name, time_type='TimeUS'):
        """Индексы строк таблицы, попадающих на график параметра."""
        table, field_name = self._split_name(parameter_name)
        if table is None:
            return None
        return np.flatnonzero(self._parameter_mask(parameter_name, table, field_name, time_type))

    def get_parameter_data(self, parameter_name, time_type='TimeUS'):
        """Массивы X/Y для параметра вида 'MSG_TYPE.FIELD_NAME' по выбранной шкале времени."""
        try:
            table, field_name = self._split_name(parameter_name)
            if table is None or not table.is_numeric(field_name):
                return None, None
            mask = self._parameter_mask(parameter_name, table, field_name, time_type)
            if not mask.any():
                return None, None
            x_data = self._time_array(table, time_type)[mask]
            y_data = table.raw[field_name][mask]
            return np.asarray(x_data, dtype=float), np.asarray(y_data)
        except Exception as e:
            print(f'Ошибка получения данных для {parameter_name}: {e}')
            return None, None

    def get_record(self, msg_type, row):
        """Одна запись в прежнем формате {'record_id', 'timestamp', 'data'}."""
        table = self.tables.get(msg_type)
        if table is None or not (0 <= row < table.rows):
            return None
        timestamp = {}
        if np.isfinite(table.time_s[row]):
            timestamp['TimeUS'] = float(table.time_s[row])
            timestamp['TimeUS_raw'] = int(table.time_raw[row])
        if np.isfinite(table.gps[row]):
            timestamp['GPS'] = float(table.gps[row])
        return {
            'record_id': int(row),
            'timestamp': timestamp,
            'data': {name: table.value(name, row) for name in table.fields},
        }

    def get_parameter_record(self, parameter_name, point_index, time_type='TimeUS'):
        """Исходная запись, соответствующая индексу точки на графике параметра."""
        try:
            rows = self.get_parameter_rows(parameter_name, time_type)
            if rows is None or point_index < 0 or point_index >= len(rows):
                return None
            return self.get_record(parameter_name.split('.', 1)[0], int(rows[point_index]))
        except (ValueError, TypeError):
            return None

    def get_time_bounds(self, time_type='TimeUS'):
        """Минимальное и максимальное время по всему логу."""
        lo, hi = None, None
        for t in self.tables.values():
            values = self._time_array(t, time_type)
            values = values[np.isfinite(values)]
            if len(values):
                lo = float(values.min()) if lo is None else min(lo, float(values.min()))
                hi = float(values.max()) if hi is None else max(hi, float(values.max()))
        return lo, hi

    # ------------------------------------------------------------------
    # Режимы полёта (MODE)
    # ------------------------------------------------------------------

    def _detect_vehicle_type(self):
        ver = self.tables.get('VER')
        if ver is not None and 'BU' in ver.raw and ver.rows:
            build = int(ver.raw['BU'][0])
            if build in VEHICLE_BY_BUILD:
                return VEHICLE_BY_BUILD[build]
        msg = self.tables.get('MSG')
        if msg is not None and 'Message' in msg.raw:
            for text in msg.raw['Message'][:50]:
                lowered = str(text).lower()
                for needle, vehicle in VEHICLE_BY_TEXT:
                    if needle in lowered:
                        return vehicle
        return None

    def get_mode_intervals(self, time_type='TimeUS', field='Mode'):
        """Список (начало, конец, номер_режима) по сообщениям MODE."""
        table = self.tables.get('MODE')
        if table is None:
            return []
        if field not in table.raw:
            field = 'ModeNum' if 'ModeNum' in table.raw else None
        if field is None:
            return []
        times = self._time_array(table, time_type)
        mask = np.isfinite(times) & table.has_value(field)
        times = times[mask]
        modes = table.raw[field][mask]
        if not len(times):
            return []
        order = np.argsort(times, kind='stable')
        times, modes = times[order], modes[order]
        _, log_end = self.get_time_bounds(time_type)
        intervals = []
        for i, (start, mode) in enumerate(zip(times, modes)):
            end = float(times[i + 1]) if i + 1 < len(times) else max(float(log_end or start), float(start))
            intervals.append((float(start), end, int(mode)))
        return intervals

    # ------------------------------------------------------------------
    # Описания и дерево параметров
    # ------------------------------------------------------------------

    def _load_message_descriptions(self):
        """Загружает описания MAVLink-сообщений и полей из utils/mavlink_params.json."""
        descriptions = {}
        try:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            path = os.path.join(base_dir, 'utils', 'mavlink_params.json')
            if os.path.exists(path):
                with open(path, 'r', encoding='utf-8') as f:
                    descriptions = json.load(f)
            else:
                print(f'Файл описаний не найден: {path}')
        except Exception as e:
            print(f'Не удалось загрузить описания MAVLink: {e}')
        return descriptions

    def _available_time_types(self, table):
        result = []
        if np.isfinite(table.time_s).any():
            result.append('TimeUS')
        if np.isfinite(table.gps).any():
            result.append('GPS')
        return result

    TIME_FIELDS = ('TimeUS', 'TimeMS')

    def _declared_formats(self):
        """Типы сообщений и их поля, описанные в логе сообщениями FMT.

        Прошивка описывает в начале лога все типы, которые умеет писать, даже если
        записей этого типа в логе нет. По ним дерево показывает, каких параметров нет.
        """
        fmt = self.tables.get('FMT')
        if fmt is None or 'Name' not in fmt.raw or 'Columns' not in fmt.raw:
            return {}
        declared = {}
        for row in range(fmt.rows):
            name = fmt.value('Name', row)
            columns = fmt.value('Columns', row)
            if not name or columns is None:
                continue
            declared[str(name)] = [c for c in str(columns).split(',') if c]
        return declared

    def get_available_parameters(self):
        """Дерево параметров для ParameterTreeWidget.

        has_data=True — параметр есть в логе (числовое поле хотя бы с одним значением);
        has_data=False — тип/поле описаны в FMT, но записей или значений в логе нет.
        Текстовые поля (имена, сообщения) в дерево не попадают: их нельзя построить.
        """
        tree = {}
        for msg_type, table in self.tables.items():
            if not table.rows:
                continue
            tree[msg_type] = {
                'description': self.message_descriptions.get(msg_type, 'Описание недоступно'),
                'available_timestamps': self._available_time_types(table),
                'has_data': True,
                'records': int(table.rows),
                'fields': {},
            }
            for field_name in table.fields:
                full_name = f'{msg_type}.{field_name}'
                values = table.has_value(field_name)
                if table.is_numeric(field_name):
                    has_data = bool(values.any())
                elif values.any():
                    continue  # текстовое поле со значениями
                else:
                    has_data = False
                tree[msg_type]['fields'][field_name] = {
                    'full_name': full_name,
                    'has_data': has_data,
                    'description': self.message_descriptions.get(full_name, ''),
                }

        for msg_type, columns in self._declared_formats().items():
            fields = [c for c in columns if c not in self.TIME_FIELDS]
            if msg_type in tree:
                # Поле описано в FMT, но столбца в данных нет совсем.
                for field_name in fields:
                    tree[msg_type]['fields'].setdefault(field_name, {
                        'full_name': f'{msg_type}.{field_name}',
                        'has_data': False,
                        'description': self.message_descriptions.get(f'{msg_type}.{field_name}', ''),
                    })
                continue
            tree[msg_type] = {
                'description': self.message_descriptions.get(msg_type, 'Описание недоступно'),
                'available_timestamps': [],
                'has_data': False,
                'records': 0,
                'fields': {
                    field_name: {
                        'full_name': f'{msg_type}.{field_name}',
                        'has_data': False,
                        'description': self.message_descriptions.get(f'{msg_type}.{field_name}', ''),
                    }
                    for field_name in fields
                },
            }
        return tree

    def get_time_types_available(self):
        """Все типы времени, доступные в текущем логе."""
        result = set()
        for table in self.tables.values():
            result.update(self._available_time_types(table))
        return [name for name in ('TimeUS', 'GPS') if name in result]

    def get_message_statistics(self):
        """Краткая статистика по типам сообщений."""
        return {
            msg_type: {'available_timestamps': self._available_time_types(table)}
            for msg_type, table in self.tables.items()
        }

    # ------------------------------------------------------------------
    # Экспорт CSV
    # ------------------------------------------------------------------

    def _normalize_time_bounds(
        self,
        start_time: Optional[float],
        end_time: Optional[float],
    ) -> Tuple[Optional[float], Optional[float]]:
        """Нормализует границы диапазона: пустые оставляет пустыми, перепутанные меняет местами."""
        if start_time is None and end_time is None:
            return None, None
        if start_time is None:
            return None, float(end_time)
        if end_time is None:
            return float(start_time), None

        start_value = float(start_time)
        end_value = float(end_time)
        return (start_value, end_value) if start_value <= end_value else (end_value, start_value)

    def _iter_parameter_rows(
        self,
        parameter_name: str,
        start_time: Optional[float],
        end_time: Optional[float],
        time_type: str = 'TimeUS',
    ):
        """Строки экспорта для одного параметра; границы заданы в шкале time_type."""
        table, field_name = self._split_name(parameter_name)
        if table is None:
            return []
        msg_type = table.name
        start_time, end_time = self._normalize_time_bounds(start_time, end_time)

        filter_time = self._time_array(table, time_type)
        mask = table.has_value(field_name) & np.isfinite(table.time_s) & np.isfinite(filter_time)
        if start_time is not None:
            mask &= filter_time >= start_time
        if end_time is not None:
            mask &= filter_time <= end_time
        rows_idx = np.flatnonzero(mask)
        rows_idx = rows_idx[np.argsort(table.time_raw[rows_idx], kind='stable')]

        values = table.raw[field_name][rows_idx].tolist()
        times_s = table.time_s[rows_idx].tolist()
        times_raw = table.time_raw[rows_idx].tolist()
        gps = table.gps[rows_idx]
        gps_values = np.where(np.isfinite(gps), gps, -1).tolist()

        return [
            {
                'timeus_seconds': t_s,
                'TimeUS': t_raw,
                'TimeGPS': -1 if g == -1 else g,
                'group': msg_type,
                'name': field_name,
                'value': value,
            }
            for t_s, t_raw, g, value in zip(times_s, times_raw, gps_values, values)
        ]

    def get_export_rows(self, parameter_name: str, start_time: Optional[float], end_time: Optional[float],
                        time_type: str = 'TimeUS'):
        """Строки экспорта для одного параметра."""
        return self._iter_parameter_rows(parameter_name, start_time, end_time, time_type)

    def _sanitize_filename(self, name: str) -> str:
        """Удаляет из имени файла символы, недопустимые в большинстве файловых систем."""
        invalid = '<>:"/\\|?*'
        sanitized = ''.join('_' if ch in invalid else ch for ch in name)
        sanitized = sanitized.strip().strip('.')
        return sanitized or 'export'

    def export_parameters_combined(
        self,
        parameter_names: List[str],
        start_time: Optional[float],
        end_time: Optional[float],
        output_path: str,
        delimiter: str = ';',
        time_type: str = 'TimeUS',
    ):
        """Экспортирует все выбранные параметры в один общий CSV-файл."""
        rows = []
        for parameter_name in parameter_names:
            rows.extend(self._iter_parameter_rows(parameter_name, start_time, end_time, time_type))

        rows.sort(key=lambda item: item['TimeUS'])
        output_file = Path(output_path)
        output_file.parent.mkdir(parents=True, exist_ok=True)

        with output_file.open('w', newline='', encoding='utf-8-sig') as csvfile:
            writer = csv.writer(csvfile, delimiter=delimiter)
            writer.writerow(['TimeUS', 'TimeGPS', 'ГруппаПараметра', 'ИмяПараметра', 'Значение'])
            for row in rows:
                writer.writerow([
                    row['TimeUS'],
                    row['TimeGPS'],
                    row['group'],
                    row['name'],
                    row['value'],
                ])

        return {
            'path': str(output_file),
            'row_count': len(rows),
            'parameter_count': len(parameter_names),
        }

    def export_parameters_separate(
        self,
        parameter_names: List[str],
        start_time: Optional[float],
        end_time: Optional[float],
        output_directory: str,
        delimiter: str = ';',
        time_type: str = 'TimeUS',
    ):
        """Экспортирует каждый выбранный параметр в отдельный CSV-файл."""
        output_dir = Path(output_directory)
        output_dir.mkdir(parents=True, exist_ok=True)

        results = []
        total_rows = 0

        for parameter_name in parameter_names:
            rows = self._iter_parameter_rows(parameter_name, start_time, end_time, time_type)
            total_rows += len(rows)

            msg_type, field_name = parameter_name.split('.', 1)
            file_name = self._sanitize_filename(f'{msg_type}_{field_name}') + '.csv'
            file_path = output_dir / file_name

            with file_path.open('w', newline='', encoding='utf-8-sig') as csvfile:
                writer = csv.writer(csvfile, delimiter=delimiter)
                writer.writerow(['TimeUS', 'TimeGPS', 'Значение'])
                for row in rows:
                    writer.writerow([row['TimeUS'], row['TimeGPS'], row['value']])

            results.append({
                'parameter_name': parameter_name,
                'path': str(file_path),
                'row_count': len(rows),
            })

        return {
            'directory': str(output_dir),
            'file_count': len(results),
            'row_count': total_rows,
            'files': results,
        }
