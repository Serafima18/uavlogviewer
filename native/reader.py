"""Загрузка C++-парсера DataFlash (dflog) через ctypes.

Библиотека собирается скриптами native/build.sh (Linux/macOS) или
native/build_windows.bat (Windows). Если её нет, LogProcessor автоматически
использует медленный путь через pymavlink.
"""
import ctypes
import os
import sys
from typing import Dict, Optional

import numpy as np

KIND_DOUBLE, KIND_INT64, KIND_UINT64, KIND_STRING = 0, 1, 2, 3
_DTYPES = {KIND_DOUBLE: np.float64, KIND_INT64: np.int64, KIND_UINT64: np.uint64}
ABI_VERSION = 1

_library = None
_library_error: Optional[str] = None


def _candidate_paths():
    names = ['dflog.dll', 'libdflog.dll'] if sys.platform.startswith('win') else (
        ['libdflog.dylib', 'libdflog.so'] if sys.platform == 'darwin' else ['libdflog.so']
    )
    folders = [os.path.dirname(os.path.abspath(__file__))]
    bundle_dir = getattr(sys, '_MEIPASS', None)  # запуск из PyInstaller-сборки
    if bundle_dir:
        folders.insert(0, os.path.join(bundle_dir, 'native'))
        folders.insert(1, bundle_dir)
    for folder in folders:
        for name in names:
            yield os.path.join(folder, name)


def _bind(lib):
    h = ctypes.c_void_p
    signatures = {
        'df_open': ([ctypes.c_char_p], h),
        'df_close': ([h], None),
        'df_error': ([h], ctypes.c_char_p),
        'df_message_count': ([h], ctypes.c_int64),
        'df_skipped_bytes': ([h], ctypes.c_int64),
        'df_table_count': ([h], ctypes.c_int),
        'df_table_name': ([h, ctypes.c_int], ctypes.c_char_p),
        'df_table_rows': ([h, ctypes.c_int], ctypes.c_int64),
        'df_table_seq': ([h, ctypes.c_int], ctypes.c_void_p),
        'df_column_count': ([h, ctypes.c_int], ctypes.c_int),
        'df_column_name': ([h, ctypes.c_int, ctypes.c_int], ctypes.c_char_p),
        'df_column_kind': ([h, ctypes.c_int, ctypes.c_int], ctypes.c_int),
        'df_column_data': ([h, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int64)], ctypes.c_void_p),
        'df_column_present': ([h, ctypes.c_int, ctypes.c_int], ctypes.c_void_p),
        'df_abi_version': ([], ctypes.c_int),
    }
    for name, (argtypes, restype) in signatures.items():
        func = getattr(lib, name)
        func.argtypes = argtypes
        func.restype = restype
    if hasattr(lib, 'df_open_w'):  # только в сборке для Windows
        lib.df_open_w.argtypes = [ctypes.c_wchar_p]
        lib.df_open_w.restype = h


def load_library():
    """Возвращает загруженную библиотеку или None (причина — в library_error())."""
    global _library, _library_error
    if _library is not None or _library_error is not None:
        return _library
    errors = []
    for path in _candidate_paths():
        if not os.path.isfile(path):
            continue
        try:
            lib = ctypes.CDLL(path)
            _bind(lib)
            if lib.df_abi_version() != ABI_VERSION:
                errors.append(f'{path}: несовместимая версия библиотеки')
                continue
            _library = lib
            return lib
        except (OSError, AttributeError) as error:
            errors.append(f'{path}: {error}')
    _library_error = '; '.join(errors) or 'библиотека dflog не собрана (см. native/build.*)'
    return None


def library_error():
    return _library_error


def _copy_array(address, nbytes, dtype):
    count = nbytes // np.dtype(dtype).itemsize
    if count == 0 or not address:
        return np.empty(0, dtype=dtype)
    buffer = (ctypes.c_char * nbytes).from_address(address)
    return np.frombuffer(buffer, dtype=dtype, count=count).copy()


def _decode(raw: bytes) -> str:
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('ISO-8859-1')


class NativeTable:
    """Столбцы одного типа сообщений: name -> (values, present_mask или None)."""

    def __init__(self, name, rows, seq, columns):
        self.name = name
        self.rows = rows
        self.seq = seq
        self.columns: Dict[str, tuple] = columns


def read_dataflash(path):
    """Разбирает .bin целиком. Возвращает (tables, stats) или бросает RuntimeError."""
    lib = load_library()
    if lib is None:
        raise RuntimeError(library_error())

    path = os.path.abspath(path)
    if sys.platform.startswith('win') and hasattr(lib, 'df_open_w'):
        handle = lib.df_open_w(path)  # UTF-16: пути с кириллицей
    else:
        handle = lib.df_open(os.fsencode(path))
    if not handle:
        raise RuntimeError('df_open вернул NULL')
    try:
        error = lib.df_error(handle).decode('utf-8', 'replace')
        if error:
            raise RuntimeError(error)
        tables = {}
        for t in range(lib.df_table_count(handle)):
            rows = int(lib.df_table_rows(handle, t))
            if rows == 0:
                continue
            name = lib.df_table_name(handle, t).decode('utf-8', 'replace')
            seq = _copy_array(lib.df_table_seq(handle, t), rows * 8, np.int64)
            columns = {}
            for c in range(lib.df_column_count(handle, t)):
                col_name = lib.df_column_name(handle, t, c).decode('utf-8', 'replace')
                kind = lib.df_column_kind(handle, t, c)
                nbytes = ctypes.c_int64(0)
                address = lib.df_column_data(handle, t, c, ctypes.byref(nbytes))
                if kind == KIND_STRING:
                    blob = ctypes.string_at(address, nbytes.value) if nbytes.value else b''
                    parts = blob.split(b'\0')[:rows]
                    values = np.empty(rows, dtype=object)
                    values[:] = [_decode(item) for item in parts]
                else:
                    values = _copy_array(address, nbytes.value, _DTYPES[kind])
                present_address = lib.df_column_present(handle, t, c)
                present = None
                if present_address:
                    present = _copy_array(present_address, rows, np.uint8).astype(bool)
                columns[col_name] = (values, present)
            tables[name] = NativeTable(name, rows, seq, columns)
        stats = {
            'messages': int(lib.df_message_count(handle)),
            'skipped_bytes': int(lib.df_skipped_bytes(handle)),
        }
        return tables, stats
    finally:
        lib.df_close(handle)
