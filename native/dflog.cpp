// Быстрый парсер бинарных логов ArduPilot DataFlash (*.bin).
//
// Логика декодирования повторяет pymavlink.DFReader.DFReader_binary:
//   - сообщение начинается с 0xA3 0x95 <type>;
//   - формат каждого типа задаётся сообщением FMT (type 0x80);
//   - множители форматов c/C/e/E (0.01) и L (1e-7) применяются так же, как в pymavlink;
//   - нераспознанные байты пропускаются по одному до следующего заголовка.
//
// Результат хранится по столбцам: для каждого типа сообщения — массив значений
// каждого поля. Python получает указатели на эти массивы через ctypes (см.
// native_reader.py), поэтому копирование и разбор происходят без Python-цикла.

#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <memory>
#include <string>
#include <unordered_map>
#include <vector>

#if defined(_WIN32)
#define DF_API extern "C" __declspec(dllexport)
#else
#define DF_API extern "C" __attribute__((visibility("default")))
#endif

namespace {

enum Kind : int { KIND_DOUBLE = 0, KIND_INT64 = 1, KIND_UINT64 = 2, KIND_STRING = 3 };

struct FieldSpec {
    std::string name;
    char code = 0;
    int offset = 0;   // смещение внутри тела сообщения (без 3 байт заголовка)
    int size = 0;
    Kind kind = KIND_DOUBLE;
    double divisor = 0.0;  // 0 — без множителя
};

struct Format {
    int type = 0;
    int length = 0;  // полная длина сообщения, включая 3 байта заголовка
    std::string name;
    std::vector<FieldSpec> fields;
    int table = -1;  // индекс таблицы с данными этого имени
    std::vector<int> column_of_field;
};

struct Column {
    std::string name;
    Kind kind = KIND_DOUBLE;
    std::vector<double> d;
    std::vector<int64_t> i;
    std::vector<uint64_t> u;
    std::string blob;               // строки через '\0'
    std::vector<uint8_t> present;   // пусто, пока все значения присутствуют
    int64_t rows = 0;

    void push_missing() {
        if (present.empty()) present.assign(static_cast<size_t>(rows), 1);
        switch (kind) {
            case KIND_DOUBLE: d.push_back(NAN); break;
            case KIND_INT64: i.push_back(0); break;
            case KIND_UINT64: u.push_back(0); break;
            case KIND_STRING: blob.push_back('\0'); break;
        }
        present.push_back(0);
        ++rows;
    }

    void mark_present() {
        if (!present.empty()) present.push_back(1);
        ++rows;
    }
};

struct Table {
    std::string name;
    std::vector<Column> columns;
    std::unordered_map<std::string, int> column_index;
    std::vector<int64_t> seq;  // порядковый номер сообщения в файле
    int64_t rows = 0;

    int column_for(const std::string& col_name, Kind kind) {
        auto it = column_index.find(col_name);
        if (it != column_index.end()) return it->second;
        Column c;
        c.name = col_name;
        c.kind = kind;
        // Столбец появился после переопределения FMT: ранние строки отсутствуют.
        for (int64_t r = 0; r < rows; ++r) c.push_missing();
        columns.push_back(std::move(c));
        int idx = static_cast<int>(columns.size()) - 1;
        column_index[col_name] = idx;
        return idx;
    }
};

struct Log {
    std::vector<Table> tables;
    std::unordered_map<std::string, int> table_index;
    std::unique_ptr<Format> formats[256];
    std::vector<std::unique_ptr<Format>> retired;  // переопределённые форматы живут до конца разбора
    int64_t message_count = 0;
    int64_t skipped_bytes = 0;
    std::string error;

    int table_for(const std::string& name) {
        auto it = table_index.find(name);
        if (it != table_index.end()) return it->second;
        Table t;
        t.name = name;
        tables.push_back(std::move(t));
        int idx = static_cast<int>(tables.size()) - 1;
        table_index[name] = idx;
        return idx;
    }
};

std::string null_term(const uint8_t* p, size_t n) {
    size_t len = 0;
    while (len < n && p[len] != 0) ++len;
    return std::string(reinterpret_cast<const char*>(p), len);
}

std::vector<std::string> split_columns(const std::string& s) {
    std::vector<std::string> out;
    if (s.empty()) return out;
    size_t start = 0;
    while (true) {
        size_t pos = s.find(',', start);
        if (pos == std::string::npos) {
            out.push_back(s.substr(start));
            break;
        }
        out.push_back(s.substr(start, pos - start));
        start = pos + 1;
    }
    return out;
}

// Возвращает false для символа, который pymavlink не поддерживает.
bool spec_for_code(char c, FieldSpec& f) {
    switch (c) {
        case 'b': f.size = 1; f.kind = KIND_INT64; return true;
        case 'B': f.size = 1; f.kind = KIND_INT64; return true;
        case 'M': f.size = 1; f.kind = KIND_INT64; return true;
        case 'h': f.size = 2; f.kind = KIND_INT64; return true;
        case 'H': f.size = 2; f.kind = KIND_INT64; return true;
        case 'i': f.size = 4; f.kind = KIND_INT64; return true;
        case 'I': f.size = 4; f.kind = KIND_INT64; return true;
        case 'q': f.size = 8; f.kind = KIND_INT64; return true;
        case 'Q': f.size = 8; f.kind = KIND_UINT64; return true;
        case 'f': f.size = 4; f.kind = KIND_DOUBLE; return true;
        case 'd': f.size = 8; f.kind = KIND_DOUBLE; return true;
        case 'g': f.size = 2; f.kind = KIND_DOUBLE; return true;
        // Как в pymavlink: делим на 1/mul, это точнее умножения на mul.
        case 'c': f.size = 2; f.kind = KIND_DOUBLE; f.divisor = 1.0 / 0.01; return true;
        case 'C': f.size = 2; f.kind = KIND_DOUBLE; f.divisor = 1.0 / 0.01; return true;
        case 'e': f.size = 4; f.kind = KIND_DOUBLE; f.divisor = 1.0 / 0.01; return true;
        case 'E': f.size = 4; f.kind = KIND_DOUBLE; f.divisor = 1.0 / 0.01; return true;
        case 'L': f.size = 4; f.kind = KIND_DOUBLE; f.divisor = 1.0 / 1.0e-7; return true;
        case 'n': f.size = 4; f.kind = KIND_STRING; return true;
        case 'N': f.size = 16; f.kind = KIND_STRING; return true;
        case 'Z': f.size = 64; f.kind = KIND_STRING; return true;
        case 'a': f.size = 64; f.kind = KIND_STRING; return true;  // int16[32]
        default: return false;
    }
}

template <typename T>
T read_le(const uint8_t* p) {
    T v;
    std::memcpy(&v, p, sizeof(T));  // DataFlash всегда little-endian, как и x86/ARM
    return v;
}

double half_to_double(uint16_t h) {
    const int sign = (h >> 15) & 1;
    const int exp = (h >> 10) & 0x1f;
    const int mant = h & 0x3ff;
    double v;
    if (exp == 0) {
        v = std::ldexp(static_cast<double>(mant), -24);
    } else if (exp == 31) {
        v = mant ? NAN : INFINITY;
    } else {
        v = std::ldexp(static_cast<double>(mant | 0x400), exp - 25);
    }
    return sign ? -v : v;
}

std::unique_ptr<Format> build_format(int type, const std::string& name, int length,
                                     const std::string& fmt, const std::string& cols) {
    auto f = std::make_unique<Format>();
    f->type = type;
    f->name = name;
    f->length = length;
    std::vector<std::string> names = split_columns(cols);
    int offset = 0;
    for (size_t k = 0; k < fmt.size(); ++k) {
        FieldSpec spec;
        spec.code = fmt[k];
        if (!spec_for_code(fmt[k], spec)) return nullptr;
        spec.offset = offset;
        spec.name = k < names.size() ? names[k] : std::string();
        offset += spec.size;
        f->fields.push_back(spec);
    }
    // pymavlink распаковывает тело struct.unpack и падает при несовпадении длины.
    if (offset != length - 3) {
        f->length = -1;  // помечаем: сообщения этого типа не разбираются
    }
    return f;
}

void store_value(Column& col, const FieldSpec& spec, const uint8_t* p) {
    switch (spec.code) {
        case 'b': case 'M': col.i.push_back(read_le<int8_t>(p)); break;
        case 'B': col.i.push_back(read_le<uint8_t>(p)); break;
        case 'h': col.i.push_back(read_le<int16_t>(p)); break;
        case 'H': col.i.push_back(read_le<uint16_t>(p)); break;
        case 'i': col.i.push_back(read_le<int32_t>(p)); break;
        case 'I': col.i.push_back(read_le<uint32_t>(p)); break;
        case 'q': col.i.push_back(read_le<int64_t>(p)); break;
        case 'Q': col.u.push_back(read_le<uint64_t>(p)); break;
        case 'f': col.d.push_back(static_cast<double>(read_le<float>(p))); break;
        case 'd': col.d.push_back(read_le<double>(p)); break;
        case 'g': col.d.push_back(half_to_double(read_le<uint16_t>(p))); break;
        case 'c': col.d.push_back(read_le<int16_t>(p) / spec.divisor); break;
        case 'C': col.d.push_back(read_le<uint16_t>(p) / spec.divisor); break;
        case 'e': col.d.push_back(read_le<int32_t>(p) / spec.divisor); break;
        case 'E': col.d.push_back(read_le<uint32_t>(p) / spec.divisor); break;
        case 'L': col.d.push_back(read_le<int32_t>(p) / spec.divisor); break;
        case 'n': case 'N': case 'Z':
            col.blob += null_term(p, static_cast<size_t>(spec.size));
            col.blob.push_back('\0');
            break;
        case 'a': {
            std::string s = "[";
            for (int k = 0; k < 32; ++k) {
                if (k) s += ", ";
                s += std::to_string(read_le<int16_t>(p + 2 * k));
            }
            s += "]";
            col.blob += s;
            col.blob.push_back('\0');
            break;
        }
        default: break;
    }
    col.mark_present();
}

void bind_format_to_table(Log& log, Format& f) {
    f.table = log.table_for(f.name);
    Table& t = log.tables[f.table];
    f.column_of_field.assign(f.fields.size(), -1);
    // При повторе имени pymavlink отдаёт значение последнего поля с этим именем.
    std::unordered_map<std::string, size_t> last;
    for (size_t k = 0; k < f.fields.size(); ++k) last[f.fields[k].name] = k;
    for (size_t k = 0; k < f.fields.size(); ++k) {
        const FieldSpec& spec = f.fields[k];
        if (spec.name.empty() || last[spec.name] != k) continue;
        f.column_of_field[k] = t.column_for(spec.name, spec.kind);
    }
}

void append_row(Log& log, Format& f, const uint8_t* body, int64_t seq) {
    Table& t = log.tables[f.table];
    std::vector<uint8_t> filled(t.columns.size(), 0);
    for (size_t k = 0; k < f.fields.size(); ++k) {
        int c = f.column_of_field[k];
        if (c < 0) continue;
        Column& col = t.columns[c];
        if (col.kind != f.fields[k].kind) continue;  // тип поля поменялся при переопределении FMT
        store_value(col, f.fields[k], body + f.fields[k].offset);
        filled[c] = 1;
    }
    for (size_t c = 0; c < t.columns.size(); ++c) {
        if (!filled[c]) t.columns[c].push_missing();
    }
    t.seq.push_back(seq);
    ++t.rows;
}

void parse_buffer(Log& log, const uint8_t* data, size_t len) {
    const uint8_t HEAD1 = 0xA3, HEAD2 = 0x95;
    // Встроенный формат FMT, как в DFReader_binary.
    log.formats[0x80] = build_format(0x80, "FMT", 89, "BBnNZ", "Type,Length,Name,Format,Columns");
    bind_format_to_table(log, *log.formats[0x80]);

    size_t offset = 0;
    int64_t seq = 0;
    while (true) {
        // Поиск заголовка известного типа.
        while (true) {
            if (len - offset < 3 || len < 3) return;
            if (data[offset] == HEAD1 && data[offset + 1] == HEAD2 && log.formats[data[offset + 2]]) break;
            ++offset;
            ++log.skipped_bytes;
        }
        Format& f = *log.formats[data[offset + 2]];
        size_t body_off = offset + 3;
        size_t remaining = len - body_off;
        if (f.length < 3 || remaining < static_cast<size_t>(f.length - 3)) {
            if (f.length >= 3) return;  // данные кончились посреди сообщения
            offset = body_off;          // формат с неверной длиной: как ошибка unpack в pymavlink
            continue;
        }
        const uint8_t* body = data + body_off;

        if (f.type == 0x80) {
            int ftype = body[0];
            int flen = body[1];
            std::string name = null_term(body + 2, 4);
            std::string fmt = null_term(body + 6, 16);
            std::string cols = null_term(body + 22, 64);
            auto nf = build_format(ftype, name, flen, fmt, cols);
            if (!nf) {
                offset = body_off;  // pymavlink тоже не продвигается за тело при ошибке FMT
                continue;
            }
            bind_format_to_table(log, *nf);
            if (log.formats[ftype]) log.retired.push_back(std::move(log.formats[ftype]));
            log.formats[ftype] = std::move(nf);
        }
        // Строку пишем по формату, которым её прочитали (f жив даже после переопределения).
        append_row(log, f, body, seq);
        ++seq;
        ++log.message_count;
        offset = body_off + static_cast<size_t>(f.length - 3);
    }
}

}  // namespace

// ---------------------------------------------------------------------------
// C API для ctypes
// ---------------------------------------------------------------------------

namespace {

// Чтение кусками: без ftell (на Windows он 32-битный и ломается на файлах > 2 ГБ).
Log* parse_file(FILE* fp) {
    auto* log = new Log();
    if (!fp) {
        log->error = "cannot open file";
        return log;
    }
    std::vector<uint8_t> buf;
    const size_t chunk = 16u << 20;
    size_t used = 0;
    while (true) {
        buf.resize(used + chunk);
        size_t got = std::fread(buf.data() + used, 1, chunk, fp);
        used += got;
        if (got < chunk) break;
    }
    buf.resize(used);
    std::fclose(fp);
    try {
        parse_buffer(*log, buf.data(), buf.size());
    } catch (const std::exception& ex) {
        log->error = ex.what();
    }
    return log;
}

}  // namespace

DF_API void* df_open(const char* path) { return parse_file(std::fopen(path, "rb")); }

#if defined(_WIN32)
// Путь в UTF-16: fopen на Windows не понимает UTF-8 (папки с кириллицей).
DF_API void* df_open_w(const wchar_t* path) { return parse_file(_wfopen(path, L"rb")); }
#endif

DF_API void df_close(void* h) { delete static_cast<Log*>(h); }

DF_API const char* df_error(void* h) { return static_cast<Log*>(h)->error.c_str(); }

DF_API int64_t df_message_count(void* h) { return static_cast<Log*>(h)->message_count; }

DF_API int64_t df_skipped_bytes(void* h) { return static_cast<Log*>(h)->skipped_bytes; }

DF_API int df_table_count(void* h) { return static_cast<int>(static_cast<Log*>(h)->tables.size()); }

DF_API const char* df_table_name(void* h, int t) { return static_cast<Log*>(h)->tables[t].name.c_str(); }

DF_API int64_t df_table_rows(void* h, int t) { return static_cast<Log*>(h)->tables[t].rows; }

DF_API const int64_t* df_table_seq(void* h, int t) { return static_cast<Log*>(h)->tables[t].seq.data(); }

DF_API int df_column_count(void* h, int t) {
    return static_cast<int>(static_cast<Log*>(h)->tables[t].columns.size());
}

DF_API const char* df_column_name(void* h, int t, int c) {
    return static_cast<Log*>(h)->tables[t].columns[c].name.c_str();
}

DF_API int df_column_kind(void* h, int t, int c) { return static_cast<Log*>(h)->tables[t].columns[c].kind; }

DF_API const void* df_column_data(void* h, int t, int c, int64_t* nbytes) {
    Column& col = static_cast<Log*>(h)->tables[t].columns[c];
    switch (col.kind) {
        case KIND_DOUBLE: *nbytes = static_cast<int64_t>(col.d.size() * sizeof(double)); return col.d.data();
        case KIND_INT64: *nbytes = static_cast<int64_t>(col.i.size() * sizeof(int64_t)); return col.i.data();
        case KIND_UINT64: *nbytes = static_cast<int64_t>(col.u.size() * sizeof(uint64_t)); return col.u.data();
        case KIND_STRING: *nbytes = static_cast<int64_t>(col.blob.size()); return col.blob.data();
    }
    *nbytes = 0;
    return nullptr;
}

// NULL, если значение есть во всех строках.
DF_API const uint8_t* df_column_present(void* h, int t, int c) {
    Column& col = static_cast<Log*>(h)->tables[t].columns[c];
    return col.present.empty() ? nullptr : col.present.data();
}

DF_API int df_abi_version() { return 1; }
