/**
 * Native C++ ZIP stream engine (zipstream)
 * ----------------------------------------
 * Read-only ZIP streamer: seeks the EPUB container in place. Never writes
 * extracted files to disk.
 *
 * Compilation & Tools Reference:
 *   Windows (MSVC x64 - Recommended):
 *     cl.exe /O2 /LD /utf-8 /EHsc /std:c++17 -DZIPSTREAM_DLL /I zlib_inc zipstream.cpp stack_chk.c /Fe:..\zipstream-win-x64.dll C:\msys64\ucrt64\lib\libz.a /link /OPT:REF /OPT:ICF
 *   Windows (MinGW GCC Fallback):
 *     g++ -shared -O3 -std=c++17 -DZIPSTREAM_DLL zipstream.cpp -o ..\zipstream-win-x64.dll -lz -static -s
 *   macOS (Zig cross-compile: ARM64 & x86_64):
 *     zig c++ -target aarch64-macos -O3 -w -std=c++17 -DZIPSTREAM_DLL -shared zipstream.cpp -o ..\zipstream-darwin-arm64.dylib -lc++ -L. -lz
 *     zig c++ -target x86_64-macos -O3 -w -std=c++17 -DZIPSTREAM_DLL -shared zipstream.cpp -o ..\zipstream-darwin-x64.dylib -lc++ -L. -lz
 *   Linux (GCC via WSL / native):
 *     g++ -shared -fPIC -O3 -std=c++17 -DZIPSTREAM_DLL -static-libgcc -static-libstdc++ -s zipstream.cpp -o ../zipstream-linux-x64.so -lz
 *
 * CLI (non-DLL builds):
 *   zipstream manifest <epub_path>
 *   zipstream single <epub_path> <inner_path>
 *   zipstream stream_html <epub_path>
 *   zipstream stats <html|css|image|all> <epub_path>
 */

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <limits>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>
#include <zlib.h>

#if defined(_WIN32) || defined(_WIN64)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <fcntl.h>
#include <io.h>
#include <windows.h>
#include <shellapi.h>
#define SET_BINARY_MODE(handle) _setmode(_fileno(handle), _O_BINARY)

#ifndef ZIPSTREAM_DLL
static std::vector<std::wstring> win_wide_args() {
    int argc = 0;
    LPWSTR* argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    std::vector<std::wstring> out;
    if (argv) {
        out.reserve(static_cast<size_t>(argc));
        for (int i = 0; i < argc; ++i) out.emplace_back(argv[i]);
        LocalFree(argv);
    }
    return out;
}

static std::string wide_to_utf8(const std::wstring& wide) {
    if (wide.empty()) return {};
    const int n = WideCharToMultiByte(
        CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), nullptr, 0, nullptr, nullptr);
    if (n <= 0) return {};
    std::string out(static_cast<size_t>(n), '\0');
    WideCharToMultiByte(
        CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), out.data(), n, nullptr, nullptr);
    return out;
}
#endif

static std::filesystem::path make_win_long_path(const std::filesystem::path& input) {
    std::filesystem::path abs = input;
    std::error_code ec;
    auto canon = std::filesystem::absolute(input, ec);
    if (!ec) abs = canon;
    std::wstring s = abs.wstring();
    std::replace(s.begin(), s.end(), L'/', L'\\');
    if (s.compare(0, 4, L"\\\\?\\") == 0) return std::filesystem::path(s);
    if (s.compare(0, 2, L"\\\\") == 0) {
        return std::filesystem::path(L"\\\\?\\UNC\\" + s.substr(2));
    }
    return std::filesystem::path(L"\\\\?\\" + s);
}
#else
#define SET_BINARY_MODE(handle) ((void)0)
#endif

static std::filesystem::path path_from_utf8(const char* raw_path) {
    if (!raw_path || !*raw_path) return {};
#if defined(_WIN32) || defined(_WIN64)
    const int n = MultiByteToWideChar(CP_UTF8, 0, raw_path, -1, nullptr, 0);
    if (n <= 1) return {};
    std::wstring wide(static_cast<size_t>(n - 1), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, raw_path, -1, wide.data(), n);
    return std::filesystem::path(wide);
#else
    // On POSIX, pass raw filesystem bytes directly (pairs with Python os.fsencode).
    return std::filesystem::path(raw_path);
#endif
}

#if defined(_WIN32) || defined(_WIN64)
#define ZIPSTREAM_API extern "C" __declspec(dllexport)
#else
#define ZIPSTREAM_API extern "C" __attribute__((visibility("default")))
#endif

// Defensive caps & ZIP format constants
static constexpr uint64_t kMaxZipMembers = 100000;
static constexpr uint64_t kMaxCentralDirBytes = 64ull * 1024ull * 1024ull;
static constexpr uint64_t kMaxSingleBytes = 512ull * 1024ull * 1024ull;
static constexpr uint64_t kMaxHtmlEntryBytes = 32ull * 1024ull * 1024ull;
static constexpr uint64_t kMaxHtmlStreamBytes = 256ull * 1024ull * 1024ull;
static constexpr uint64_t kMaxXmlBytes = 8ull * 1024ull * 1024ull;
static constexpr uint64_t kMaxPreReserveBytes = 32ull * 1024ull * 1024ull;
static constexpr uint64_t kInflateChunkMin = 64ull * 1024ull;

static constexpr uint16_t kZipEncrypted = 0x0001u;
static constexpr uint16_t kZipUtf8 = 0x0800u;
static constexpr uint32_t kSigLocal = 0x04034b50u;
static constexpr uint32_t kSigCentral = 0x02014b50u;
static constexpr uint32_t kSigEocd = 0x06054b50u;
static constexpr uint32_t kSigZip64Eocd = 0x06064b50u;
static constexpr uint32_t kSigZip64Locator = 0x07064b50u;

static constexpr size_t kEocdSize = 22;
static constexpr size_t kZip64LocatorSize = 20;
static constexpr size_t kZip64EocdMinSize = 56;
static constexpr size_t kCentralHeaderSize = 46;
static constexpr size_t kLocalHeaderSize = 30;

// Standard IBM CP437 mapping for bytes 0x80..0xFF (legacy ZIPs without UTF-8 bit 11).
static constexpr uint16_t kCp437High[128] = {
    0x00C7u, 0x00FCu, 0x00E9u, 0x00E2u, 0x00E4u, 0x00E0u, 0x00E5u, 0x00E7u,
    0x00EAu, 0x00EBu, 0x00E8u, 0x00EFu, 0x00EEu, 0x00ECu, 0x00C4u, 0x00C5u,
    0x00C9u, 0x00E6u, 0x00C6u, 0x00F4u, 0x00F6u, 0x00F2u, 0x00FBu, 0x00F9u,
    0x00FFu, 0x00D6u, 0x00DCu, 0x00A2u, 0x00A3u, 0x00A5u, 0x20A7u, 0x0192u,
    0x00E1u, 0x00EDu, 0x00F3u, 0x00FAu, 0x00F1u, 0x00D1u, 0x00AAu, 0x00BAu,
    0x00BFu, 0x2310u, 0x00ACu, 0x00BDu, 0x00BCu, 0x00A1u, 0x00ABu, 0x00BBu,
    0x2591u, 0x2592u, 0x2593u, 0x2502u, 0x2524u, 0x2561u, 0x2562u, 0x2556u,
    0x2555u, 0x2563u, 0x2551u, 0x2557u, 0x255Du, 0x255Cu, 0x255Bu, 0x2510u,
    0x2514u, 0x2534u, 0x252Cu, 0x251Cu, 0x2500u, 0x253Cu, 0x255Eu, 0x255Fu,
    0x255Au, 0x2554u, 0x2569u, 0x2566u, 0x2560u, 0x2550u, 0x256Cu, 0x2567u,
    0x2568u, 0x2564u, 0x2565u, 0x2559u, 0x2558u, 0x2552u, 0x2553u, 0x256Bu,
    0x256Au, 0x2518u, 0x250Cu, 0x2588u, 0x2584u, 0x258Cu, 0x2590u, 0x2580u,
    0x03B1u, 0x00DFu, 0x0393u, 0x03C0u, 0x03A3u, 0x03C3u, 0x00B5u, 0x03C4u,
    0x03A6u, 0x0398u, 0x03A9u, 0x03B4u, 0x221Eu, 0x03C6u, 0x03B5u, 0x2229u,
    0x2261u, 0x00B1u, 0x2265u, 0x2264u, 0x2320u, 0x2321u, 0x00F7u, 0x2248u,
    0x00B0u, 0x2219u, 0x00B7u, 0x221Au, 0x207Fu, 0x00B2u, 0x25A0u, 0x00A0u,
};

// RAII malloc-backed byte buffer so C ABI exports hand off ownership with zero extra copy.
class MallocBuffer {
private:
    uint8_t* data_ = nullptr;
    size_t size_ = 0;
    size_t cap_ = 0;

public:
    MallocBuffer() = default;
    ~MallocBuffer() { std::free(data_); }
    MallocBuffer(const MallocBuffer&) = delete;
    MallocBuffer& operator=(const MallocBuffer&) = delete;

    uint8_t* data() { return data_; }
    const uint8_t* data() const { return data_; }
    size_t size() const { return size_; }
    size_t capacity() const { return cap_; }
    bool empty() const { return size_ == 0; }

    void clear() { size_ = 0; }

    bool reserve(size_t want) {
        if (want <= cap_) return true;
        uint8_t* p = static_cast<uint8_t*>(std::realloc(data_, want));
        if (!p) return false;
        data_ = p;
        cap_ = want;
        return true;
    }

    bool ensure_additional(size_t extra, size_t max_cap) {
        if (extra > max_cap - size_) return false;
        const size_t needed = size_ + extra;
        if (needed <= cap_) return true;
        size_t next = cap_ ? cap_ : 4096;
        while (next < needed) {
            if (next >= max_cap / 2) {
                next = max_cap;
                break;
            }
            next *= 2;
        }
        if (next < needed) next = needed;
        if (next > max_cap) next = max_cap;
        return reserve(next);
    }

    void set_size(size_t n) { size_ = n; }

    bool append(const void* src, size_t n, size_t max_cap) {
        if (n == 0) return true;
        if (!ensure_additional(n, max_cap)) return false;
        std::memcpy(data_ + size_, src, n);
        size_ += n;
        return true;
    }

    int release_to_c(char** out, int* out_len) {
        if (!out || !out_len) return 1;
        *out = nullptr;
        *out_len = 0;
        if (size_ > static_cast<size_t>(std::numeric_limits<int>::max())) return 5;
        if (!data_) {
            data_ = static_cast<uint8_t*>(std::malloc(1));
            if (!data_) return 1;
            cap_ = 1;
        }
        *out = reinterpret_cast<char*>(data_);
        *out_len = static_cast<int>(size_);
        data_ = nullptr;
        size_ = 0;
        cap_ = 0;
        return 0;
    }
};

struct EntryMeta {
    std::string name;      // Always valid UTF-8 (CP437 transcoded when bit 11 is clear)
    std::string raw_name;  // Non-empty only when raw archive bytes differed from UTF-8 name
    uint16_t method = 0;
    uint16_t flags = 0;
    uint64_t comp_size = 0;
    uint64_t uncomp_size = 0;
    uint64_t local_offset = 0;
    uint32_t crc32 = 0;
};

struct PeekStats {
    std::string mode;
    int count = 0;
    size_t total_bytes = 0;
    uint32_t xor_crc = 0;
    double elapsed_ms = 0.0;
};

struct OpfPackage {
    std::string title;
    std::string language;
    std::string opf_path;
    std::string nav_href;
    std::string ncx_href;
    std::vector<std::string> spine;
};

// ---------------------------------------------------------------------------
// Low-level ASCII, endian, UTF-8, path, and JSON utilities
// ---------------------------------------------------------------------------

static inline bool is_ascii_ws(char ch) {
    return ch == ' ' || ch == '\t' || ch == '\r' || ch == '\n';
}

static inline char ascii_tolower(char ch) {
    const auto c = static_cast<unsigned char>(ch);
    if (c >= 'A' && c <= 'Z') return static_cast<char>(c - 'A' + 'a');
    return static_cast<char>(c);
}

static std::string ascii_lower_copy(const std::string& s) {
    std::string out;
    out.resize(s.size());
    for (size_t i = 0; i < s.size(); ++i) out[i] = ascii_tolower(s[i]);
    return out;
}

static bool ascii_ieq(const std::string& a, const std::string& b) {
    if (a.size() != b.size()) return false;
    for (size_t i = 0; i < a.size(); ++i) {
        if (ascii_tolower(a[i]) != ascii_tolower(b[i])) return false;
    }
    return true;
}

static bool ascii_ieq_cstr(const char* a, size_t n, const char* b) {
    const size_t m = std::strlen(b);
    if (n != m) return false;
    for (size_t i = 0; i < n; ++i) {
        if (ascii_tolower(a[i]) != ascii_tolower(b[i])) return false;
    }
    return true;
}

static bool has_ascii_prefix(const std::string& s, const char* prefix) {
    const size_t m = std::strlen(prefix);
    if (s.size() < m) return false;
    for (size_t i = 0; i < m; ++i) {
        if (ascii_tolower(s[i]) != ascii_tolower(prefix[i])) return false;
    }
    return true;
}

static bool has_ascii_suffix(const std::string& name, const char* suffix) {
    const size_t n = name.size();
    const size_t m = std::strlen(suffix);
    if (n < m) return false;
    for (size_t i = 0; i < m; ++i) {
        if (ascii_tolower(name[n - m + i]) != ascii_tolower(suffix[i])) return false;
    }
    return true;
}

static const char* posix_basename_ptr(const std::string& path, size_t& out_len) {
    const size_t slash = path.find_last_of("/\\");
    const size_t start = (slash == std::string::npos) ? 0 : slash + 1;
    out_len = path.size() - start;
    return path.data() + start;
}

static bool basename_ieq(const std::string& path, const char* target) {
    size_t len = 0;
    const char* base = posix_basename_ptr(path, len);
    return ascii_ieq_cstr(base, len, target);
}

// True when basename equals tok OR ends with separator ('_', '-', '.') + tok.
// Avoids false positives like "canav.xhtml" or "photoc.xhtml".
static bool basename_has_token_suffix(const std::string& path, const char* tok) {
    size_t len = 0;
    const char* base = posix_basename_ptr(path, len);
    const size_t m = std::strlen(tok);
    if (len < m) return false;
    if (!ascii_ieq_cstr(base + (len - m), m, tok)) return false;
    if (len == m) return true;
    const char sep = base[len - m - 1];
    return sep == '_' || sep == '-' || sep == '.';
}

static bool is_macosx_junk(const std::string& name) {
    if (has_ascii_prefix(name, "__macosx/")) return true;
    const std::string lower = ascii_lower_copy(name);
    if (lower.find("/__macosx/") != std::string::npos || lower.find("\\__macosx\\") != std::string::npos) {
        return true;
    }
    size_t base_len = 0;
    const char* base = posix_basename_ptr(name, base_len);
    return base_len >= 2 && base[0] == '.' && base[1] == '_';
}

static bool is_html_name(const std::string& name) {
    return has_ascii_suffix(name, ".xhtml") ||
           has_ascii_suffix(name, ".html") ||
           has_ascii_suffix(name, ".htm");
}

static bool is_css_name(const std::string& name) {
    return has_ascii_suffix(name, ".css");
}

static bool is_image_name(const std::string& name) {
    return has_ascii_suffix(name, ".jpg") || has_ascii_suffix(name, ".jpeg") ||
           has_ascii_suffix(name, ".png") || has_ascii_suffix(name, ".webp") ||
           has_ascii_suffix(name, ".gif") || has_ascii_suffix(name, ".svg") ||
           has_ascii_suffix(name, ".avif");
}

static bool is_dir_name(const std::string& name) {
    return name.empty() || name.back() == '/' || name.back() == '\\';
}

static inline uint16_t read_u16_le(const uint8_t* p) {
    return static_cast<uint16_t>(p[0] | (static_cast<uint16_t>(p[1]) << 8));
}

static inline uint32_t read_u32_le(const uint8_t* p) {
    return static_cast<uint32_t>(p[0]) |
           (static_cast<uint32_t>(p[1]) << 8) |
           (static_cast<uint32_t>(p[2]) << 16) |
           (static_cast<uint32_t>(p[3]) << 24);
}

static inline uint64_t read_u64_le(const uint8_t* p) {
    return static_cast<uint64_t>(read_u32_le(p)) |
           (static_cast<uint64_t>(read_u32_le(p + 4)) << 32);
}

static inline void write_u32_le(uint8_t* dst, uint32_t v) {
    dst[0] = static_cast<uint8_t>(v & 0xFFu);
    dst[1] = static_cast<uint8_t>((v >> 8) & 0xFFu);
    dst[2] = static_cast<uint8_t>((v >> 16) & 0xFFu);
    dst[3] = static_cast<uint8_t>((v >> 24) & 0xFFu);
}

// Strict RFC 3629 UTF-8 sequence length validator (returns 1..4, or 0 if invalid).
static int utf8_valid_seq(const char* s, size_t n, size_t i) {
    const auto b0 = static_cast<unsigned char>(s[i]);
    if (b0 < 0x80u) return 1;
    if (b0 >= 0xC2u && b0 <= 0xDFu) {
        if (i + 2 > n) return 0;
        const auto b1 = static_cast<unsigned char>(s[i + 1]);
        return ((b1 & 0xC0u) == 0x80u) ? 2 : 0;
    }
    if (b0 >= 0xE0u && b0 <= 0xEFu) {
        if (i + 3 > n) return 0;
        const auto b1 = static_cast<unsigned char>(s[i + 1]);
        const auto b2 = static_cast<unsigned char>(s[i + 2]);
        if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u) return 0;
        if (b0 == 0xE0u && b1 < 0xA0u) return 0;  // overlong
        if (b0 == 0xEDu && b1 > 0x9Fu) return 0;  // UTF-16 surrogate
        return 3;
    }
    if (b0 >= 0xF0u && b0 <= 0xF4u) {
        if (i + 4 > n) return 0;
        const auto b1 = static_cast<unsigned char>(s[i + 1]);
        const auto b2 = static_cast<unsigned char>(s[i + 2]);
        const auto b3 = static_cast<unsigned char>(s[i + 3]);
        if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u || (b3 & 0xC0u) != 0x80u) return 0;
        if (b0 == 0xF0u && b1 < 0x90u) return 0;  // overlong
        if (b0 == 0xF4u && b1 > 0x8Fu) return 0;  // > U+10FFFF
        return 4;
    }
    return 0;
}

static bool is_valid_utf8(const char* s, size_t n) {
    size_t i = 0;
    while (i < n) {
        const int len = utf8_valid_seq(s, n, i);
        if (len == 0) return false;
        i += static_cast<size_t>(len);
    }
    return true;
}

static bool append_utf8_codepoint(std::string& out, uint32_t cp) {
    if (cp == 0 || cp > 0x10FFFFu || (cp >= 0xD800u && cp <= 0xDFFFu)) return false;
    if (cp <= 0x7Fu) {
        out.push_back(static_cast<char>(cp));
    } else if (cp <= 0x7FFu) {
        out.push_back(static_cast<char>(0xC0u | (cp >> 6)));
        out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
    } else if (cp <= 0xFFFFu) {
        out.push_back(static_cast<char>(0xE0u | (cp >> 12)));
        out.push_back(static_cast<char>(0x80u | ((cp >> 6) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
    } else {
        out.push_back(static_cast<char>(0xF0u | (cp >> 18)));
        out.push_back(static_cast<char>(0x80u | ((cp >> 12) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | ((cp >> 6) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
    }
    return true;
}

// Decode a ZIP filename into valid UTF-8 so manifest JSON, stream frames, and lookups agree.
static std::string decode_zip_name(const char* raw, size_t len, uint16_t flags) {
    if (is_valid_utf8(raw, len)) {
        return std::string(raw, len);
    }
    std::string out;
    out.reserve(len + 16);
    if ((flags & kZipUtf8) == 0) {
        // Legacy ZIP without bit 11: decode high bytes using IBM CP437.
        for (size_t i = 0; i < len; ++i) {
            const auto b = static_cast<unsigned char>(raw[i]);
            if (b < 0x80u) {
                out.push_back(static_cast<char>(b));
            } else {
                append_utf8_codepoint(out, kCp437High[b - 0x80u]);
            }
        }
        return out;
    }
    // Bit 11 set, but malformed UTF-8: replace invalid bytes with U+FFFD consistently.
    size_t i = 0;
    while (i < len) {
        const int seq = utf8_valid_seq(raw, len, i);
        if (seq > 0) {
            out.append(raw + i, static_cast<size_t>(seq));
            i += static_cast<size_t>(seq);
        } else {
            out.append("\xEF\xBF\xBD", 3);
            ++i;
        }
    }
    return out;
}

static void append_json_str(std::string& out, const std::string& s) {
    out.push_back('"');
    size_t i = 0;
    while (i < s.size()) {
        const auto c = static_cast<unsigned char>(s[i]);
        switch (c) {
            case '"':  out += "\\\""; ++i; continue;
            case '\\': out += "\\\\"; ++i; continue;
            case '\b': out += "\\b";  ++i; continue;
            case '\f': out += "\\f";  ++i; continue;
            case '\n': out += "\\n";  ++i; continue;
            case '\r': out += "\\r";  ++i; continue;
            case '\t': out += "\\t";  ++i; continue;
            default: break;
        }
        if (c < 0x20u) {
            char buf[8];
            std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned int>(c));
            out += buf;
            ++i;
            continue;
        }
        const int len = utf8_valid_seq(s.data(), s.size(), i);
        if (len > 0) {
            out.append(s, i, static_cast<size_t>(len));
            i += static_cast<size_t>(len);
        } else {
            out += "\\ufffd";
            ++i;
        }
    }
    out.push_back('"');
}

static void append_json_str_array(std::string& out, const std::vector<std::string>& items) {
    out.push_back('[');
    for (size_t i = 0; i < items.size(); ++i) {
        if (i) out += ", ";
        append_json_str(out, items[i]);
    }
    out.push_back(']');
}

static int hex_nibble(char ch) {
    const auto c = static_cast<unsigned char>(ch);
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static std::string xml_unescape(const std::string& s) {
    std::string out;
    out.reserve(s.size());
    const size_t n = s.size();
    for (size_t i = 0; i < n; ++i) {
        if (s[i] != '&') {
            out.push_back(s[i]);
            continue;
        }
        if (s.compare(i, 5, "&amp;") == 0)  { out.push_back('&');  i += 4; continue; }
        if (s.compare(i, 4, "&lt;") == 0)   { out.push_back('<');  i += 3; continue; }
        if (s.compare(i, 4, "&gt;") == 0)   { out.push_back('>');  i += 3; continue; }
        if (s.compare(i, 6, "&quot;") == 0) { out.push_back('"');  i += 5; continue; }
        if (s.compare(i, 6, "&apos;") == 0) { out.push_back('\''); i += 5; continue; }
        if (i + 3 < n && s[i + 1] == '#') {
            size_t j = i + 2;
            uint32_t cp = 0;
            bool ok = false;
            if (s[j] == 'x' || s[j] == 'X') {
                ++j;
                const size_t start = j;
                while (j < n && s[j] != ';' && j - start < 8) {
                    const int d = hex_nibble(s[j]);
                    if (d < 0) break;
                    cp = (cp << 4) | static_cast<uint32_t>(d);
                    ++j;
                }
                ok = (j > start && j < n && s[j] == ';');
            } else {
                const size_t start = j;
                while (j < n && s[j] != ';' && j - start < 9) {
                    if (s[j] < '0' || s[j] > '9') break;
                    cp = cp * 10u + static_cast<uint32_t>(s[j] - '0');
                    ++j;
                }
                ok = (j > start && j < n && s[j] == ';');
            }
            if (ok && append_utf8_codepoint(out, cp)) {
                i = j;
                continue;
            }
        }
        out.push_back('&');
    }
    return out;
}

static std::string url_decode(const std::string& s) {
    std::string out;
    out.reserve(s.size());
    for (size_t i = 0; i < s.size(); ++i) {
        if (s[i] == '%' && i + 2 < s.size()) {
            const int hi = hex_nibble(s[i + 1]);
            const int lo = hex_nibble(s[i + 2]);
            if (hi >= 0 && lo >= 0) {
                out.push_back(static_cast<char>((hi << 4) | lo));
                i += 2;
                continue;
            }
        }
        out.push_back(s[i]);
    }
    return out;
}

static std::string strip_query_fragment(std::string s) {
    const size_t hash = s.find('#');
    if (hash != std::string::npos) s.resize(hash);
    const size_t q = s.find('?');
    if (q != std::string::npos) s.resize(q);
    return s;
}

static std::string posix_norm(const std::string& path) {
    std::vector<std::string> parts;
    std::string cur;
    for (size_t i = 0; i <= path.size(); ++i) {
        const bool sep = (i == path.size() || path[i] == '/' || path[i] == '\\');
        if (sep) {
            if (cur.empty() || cur == ".") {
                cur.clear();
                continue;
            }
            if (cur == "..") {
                if (!parts.empty()) parts.pop_back();
                cur.clear();
                continue;
            }
            parts.push_back(std::move(cur));
            cur.clear();
        } else {
            cur.push_back(path[i]);
        }
    }
    std::string out;
    for (size_t i = 0; i < parts.size(); ++i) {
        if (i) out.push_back('/');
        out += parts[i];
    }
    return out;
}

static std::string posix_dir(const std::string& path) {
    const std::string norm = posix_norm(path);
    const size_t slash = norm.rfind('/');
    if (slash == std::string::npos) return {};
    return norm.substr(0, slash);
}

static std::string posix_join(const std::string& dir, const std::string& rel) {
    size_t start = 0;
    while (start < rel.size() && (rel[start] == '/' || rel[start] == '\\')) ++start;
    if (dir.empty()) return posix_norm(rel.substr(start));
    return posix_norm(dir + "/" + rel.substr(start));
}

// Collapse runs of ASCII whitespace/newlines into a single space and trim ends.
static std::string normalize_ws(const std::string& s) {
    std::string out;
    out.reserve(s.size());
    bool in_ws = true;
    for (char ch : s) {
        if (static_cast<unsigned char>(ch) <= ' ') {
            if (!in_ws) {
                out.push_back(' ');
                in_ws = true;
            }
        } else {
            out.push_back(ch);
            in_ws = false;
        }
    }
    if (!out.empty() && out.back() == ' ') out.pop_back();
    return out;
}

static bool space_token_has(const std::string& hay, const char* tok) {
    size_t i = 0;
    while (i < hay.size()) {
        while (i < hay.size() && is_ascii_ws(hay[i])) ++i;
        const size_t j = i;
        while (i < hay.size() && !is_ascii_ws(hay[i])) ++i;
        if (ascii_ieq_cstr(hay.data() + j, i - j, tok)) return true;
    }
    return false;
}

// ---------------------------------------------------------------------------
// Minimal, comment/CDATA/namespace/quote-safe XML scanner for container & OPF
// ---------------------------------------------------------------------------

struct XmlTag {
    size_t start = 0;       // index of '<'
    size_t attr_start = 0;  // index immediately after qname
    size_t end = 0;         // index of '>'
    std::string local_name; // lowercased local name (namespace stripped)
    bool self_closing = false;
};

static bool next_xml_start_tag(const std::string& xml, size_t& pos, XmlTag& out) {
    const size_t n = xml.size();
    while (pos < n) {
        const size_t lt = xml.find('<', pos);
        if (lt == std::string::npos || lt + 1 >= n) {
            pos = n;
            return false;
        }
        // Skip XML comments <!-- ... -->
        if (xml.compare(lt, 4, "<!--") == 0) {
            const size_t end = xml.find("-->", lt + 4);
            pos = (end == std::string::npos) ? n : end + 3;
            continue;
        }
        // Skip CDATA <![CDATA[ ... ]]>
        if (xml.compare(lt, 9, "<![CDATA[") == 0) {
            const size_t end = xml.find("]]>", lt + 9);
            pos = (end == std::string::npos) ? n : end + 3;
            continue;
        }
        // Skip processing instructions <? ... ?>
        if (xml[lt + 1] == '?') {
            const size_t end = xml.find("?>", lt + 2);
            pos = (end == std::string::npos) ? n : end + 2;
            continue;
        }
        // Skip declarations <!DOCTYPE ...> (respecting internal [...] subset & quotes)
        if (xml[lt + 1] == '!') {
            size_t i = lt + 2;
            int bracket_depth = 0;
            char quote = 0;
            while (i < n) {
                const char c = xml[i];
                if (quote) {
                    if (c == quote) quote = 0;
                } else if (c == '"' || c == '\'') {
                    quote = c;
                } else if (c == '[') {
                    ++bracket_depth;
                } else if (c == ']' && bracket_depth > 0) {
                    --bracket_depth;
                } else if (c == '>' && bracket_depth == 0) {
                    ++i;
                    break;
                }
                ++i;
            }
            pos = i;
            continue;
        }
        // Skip closing tags </...>
        if (xml[lt + 1] == '/') {
            const size_t gt = xml.find('>', lt + 2);
            pos = (gt == std::string::npos) ? n : gt + 1;
            continue;
        }

        // Parse start tag qname
        size_t i = lt + 1;
        while (i < n && !is_ascii_ws(xml[i]) && xml[i] != '>' && xml[i] != '/') ++i;
        if (i == lt + 1) {
            pos = lt + 1;
            continue;
        }
        const size_t name_start = lt + 1;
        const size_t name_end = i;

        // Scan to matching '>' respecting quoted attribute values
        char quote = 0;
        while (i < n) {
            const char c = xml[i];
            if (quote) {
                if (c == quote) quote = 0;
            } else if (c == '"' || c == '\'') {
                quote = c;
            } else if (c == '>') {
                break;
            }
            ++i;
        }
        if (i >= n) {
            pos = n;
            return false;
        }

        size_t local_start = name_start;
        for (size_t k = name_end; k > name_start; --k) {
            if (xml[k - 1] == ':') {
                local_start = k;
                break;
            }
        }
        out.start = lt;
        out.attr_start = name_end;
        out.end = i;
        out.local_name.clear();
        out.local_name.reserve(name_end - local_start);
        for (size_t k = local_start; k < name_end; ++k) {
            out.local_name.push_back(ascii_tolower(xml[k]));
        }

        size_t back = i;
        while (back > name_end && is_ascii_ws(xml[back - 1])) --back;
        out.self_closing = (back > name_end && xml[back - 1] == '/');

        pos = i + 1;
        return true;
    }
    return false;
}

static std::string xml_attr(const std::string& xml, const XmlTag& tag, const char* key) {
    size_t i = tag.attr_start;
    const size_t limit = tag.end;
    std::string ns_fallback;
    while (i < limit) {
        while (i < limit && (is_ascii_ws(xml[i]) || xml[i] == '/')) ++i;
        if (i >= limit) break;

        const size_t name_start = i;
        while (i < limit && !is_ascii_ws(xml[i]) && xml[i] != '=' && xml[i] != '/' && xml[i] != '>') ++i;
        const size_t name_end = i;
        if (name_end == name_start) {
            ++i;
            continue;
        }

        while (i < limit && is_ascii_ws(xml[i])) ++i;
        if (i >= limit || xml[i] != '=') continue;
        ++i;
        while (i < limit && is_ascii_ws(xml[i])) ++i;
        if (i >= limit) break;

        size_t val_start = i;
        size_t val_end = i;
        if (xml[i] == '"' || xml[i] == '\'') {
            const char q = xml[i++];
            val_start = i;
            while (i < limit && xml[i] != q) ++i;
            val_end = i;
            if (i < limit && xml[i] == q) ++i;
        } else {
            val_start = i;
            while (i < limit && !is_ascii_ws(xml[i]) && xml[i] != '/' && xml[i] != '>') ++i;
            val_end = i;
        }

        const char* attr_ptr = xml.data() + name_start;
        const size_t attr_len = name_end - name_start;
        if (ascii_ieq_cstr(attr_ptr, attr_len, key)) {
            return xml_unescape(xml.substr(val_start, val_end - val_start));
        }
        if (ns_fallback.empty()) {
            for (size_t k = name_end; k > name_start; --k) {
                if (xml[k - 1] == ':') {
                    if (ascii_ieq_cstr(xml.data() + k, name_end - k, key)) {
                        ns_fallback = xml_unescape(xml.substr(val_start, val_end - val_start));
                    }
                    break;
                }
            }
        }
    }
    return ns_fallback;
}

static std::string xml_element_text(const std::string& xml, size_t content_start, const std::string& target_local) {
    const size_t n = xml.size();
    std::string out;
    size_t pos = content_start;
    int depth = 0;

    while (pos < n) {
        const size_t lt = xml.find('<', pos);
        if (lt == std::string::npos) {
            out += xml_unescape(xml.substr(pos));
            break;
        }
        if (lt > pos) {
            out += xml_unescape(xml.substr(pos, lt - pos));
        }
        if (lt + 1 >= n) break;

        if (xml.compare(lt, 4, "<!--") == 0) {
            const size_t end = xml.find("-->", lt + 4);
            pos = (end == std::string::npos) ? n : end + 3;
            continue;
        }
        if (xml.compare(lt, 9, "<![CDATA[") == 0) {
            const size_t end = xml.find("]]>", lt + 9);
            if (end == std::string::npos) {
                out.append(xml, lt + 9, n - (lt + 9));
                break;
            }
            out.append(xml, lt + 9, end - (lt + 9));
            pos = end + 3;
            continue;
        }
        if (xml[lt + 1] == '?') {
            const size_t end = xml.find("?>", lt + 2);
            pos = (end == std::string::npos) ? n : end + 2;
            continue;
        }
        if (xml[lt + 1] == '/') {
            size_t i = lt + 2;
            while (i < n && is_ascii_ws(xml[i])) ++i;
            const size_t ns = i;
            while (i < n && !is_ascii_ws(xml[i]) && xml[i] != '>') ++i;
            const size_t ne = i;
            const size_t gt = xml.find('>', i);
            size_t ls = ns;
            for (size_t k = ne; k > ns; --k) {
                if (xml[k - 1] == ':') { ls = k; break; }
            }
            if (ascii_ieq_cstr(xml.data() + ls, ne - ls, target_local.c_str())) {
                if (depth == 0) break;
                --depth;
            }
            pos = (gt == std::string::npos) ? n : gt + 1;
            continue;
        }

        // Nested start tag inside element (guard against unescaped literal '<')
        const auto next_c = static_cast<unsigned char>(xml[lt + 1]);
        const bool tag_name_start =
            (next_c >= 'A' && next_c <= 'Z') ||
            (next_c >= 'a' && next_c <= 'z') ||
            next_c == '_' || next_c == ':' || next_c >= 0x80u;
        if (!tag_name_start) {
            out.push_back('<');
            pos = lt + 1;
            continue;
        }
        size_t tag_pos = lt;
        XmlTag inner;
        if (!next_xml_start_tag(xml, tag_pos, inner)) break;
        if (!inner.self_closing && inner.local_name == target_local) ++depth;
        pos = tag_pos;
    }

    return normalize_ws(out);
}

static bool html_media_type(const std::string& mt) {
    const std::string lower = ascii_lower_copy(mt);
    return lower.find("html") != std::string::npos;
}

static bool ncx_media_type(const std::string& mt) {
    const std::string lower = ascii_lower_copy(mt);
    return lower.find("ncx") != std::string::npos;
}

static bool is_toc_or_nav_file(const std::string& href) {
    return basename_has_token_suffix(href, "nav.xhtml") ||
           basename_has_token_suffix(href, "nav.html") ||
           basename_has_token_suffix(href, "toc.xhtml") ||
           basename_has_token_suffix(href, "toc.html") ||
           basename_has_token_suffix(href, "toc.ncx");
}

static std::string parse_container_opf_path(const std::string& container_xml) {
    size_t pos = 0;
    XmlTag tag;
    std::string fallback_path;
    while (next_xml_start_tag(container_xml, pos, tag)) {
        if (tag.local_name != "rootfile") continue;
        const std::string full_path = posix_norm(url_decode(xml_attr(container_xml, tag, "full-path")));
        if (full_path.empty()) continue;
        const std::string media = ascii_lower_copy(xml_attr(container_xml, tag, "media-type"));
        if (media.empty() || media == "application/oebps-package+xml") {
            return full_path;
        }
        if (fallback_path.empty()) fallback_path = full_path;
    }
    return fallback_path;
}

// ---------------------------------------------------------------------------
// ZIP64 extra parser, CRC32 helper, and streaming raw-DEFLATE inflater
// ---------------------------------------------------------------------------

static void apply_zip64_extra(
    const uint8_t* extra,
    uint16_t extra_len,
    bool need_uncomp,
    bool need_comp,
    bool need_offset,
    EntryMeta& entry
) {
    size_t pos = 0;
    while (pos + 4 <= extra_len) {
        const uint16_t tag = read_u16_le(extra + pos);
        const uint16_t sz = read_u16_le(extra + pos + 2);
        pos += 4;
        if (sz > extra_len - pos) break;
        if (tag == 0x0001u) {
            size_t p = 0;
            if (need_uncomp && p + 8 <= sz) {
                entry.uncomp_size = read_u64_le(extra + pos + p);
                p += 8;
            }
            if (need_comp && p + 8 <= sz) {
                entry.comp_size = read_u64_le(extra + pos + p);
                p += 8;
            }
            if (need_offset && p + 8 <= sz) {
                entry.local_offset = read_u64_le(extra + pos + p);
            }
            break;
        }
        pos += sz;
    }
}

static uint32_t crc32_bytes(const uint8_t* data, size_t n) {
    uLong crc = crc32(0L, Z_NULL, 0);
    size_t off = 0;
    while (off < n) {
        const uInt chunk = static_cast<uInt>(std::min<size_t>(n - off, 1024ull * 1024ull));
        crc = crc32(crc, data + off, chunk);
        off += chunk;
    }
    return static_cast<uint32_t>(crc);
}

// Conservative upper bound on initial allocation so crafted headers cannot force huge upfront allocs.
static uint64_t safe_initial_output_hint(uint64_t comp_size, uint64_t declared_uncomp, uint64_t max_bytes) {
    const uint64_t ratio_cap = (comp_size > max_bytes / 16ull) ? max_bytes : std::max<uint64_t>(comp_size * 16ull, 4096ull);
    uint64_t hint = std::min<uint64_t>(declared_uncomp, ratio_cap);
    hint = std::min<uint64_t>(hint, max_bytes);
    return std::min<uint64_t>(hint, kMaxPreReserveBytes);
}

class ReusableInflater {
private:
    z_stream strm_{};
    bool initialized_ = false;

public:
    ReusableInflater() = default;
    ~ReusableInflater() {
        if (initialized_) inflateEnd(&strm_);
    }
    ReusableInflater(const ReusableInflater&) = delete;
    ReusableInflater& operator=(const ReusableInflater&) = delete;

    bool inflate_raw(
        const uint8_t* comp_data,
        size_t comp_size,
        MallocBuffer& out,
        uint64_t expected_size,
        uint64_t max_bytes
    ) {
        out.clear();
        if (max_bytes > static_cast<uint64_t>(std::numeric_limits<uInt>::max()) ||
            comp_size > static_cast<size_t>(std::numeric_limits<uInt>::max())) {
            return false;
        }
        if (comp_size == 0) {
            return expected_size == 0;
        }

        if (!initialized_) {
            std::memset(&strm_, 0, sizeof(strm_));
            if (inflateInit2(&strm_, -MAX_WBITS) != Z_OK) return false;
            initialized_ = true;
        } else if (inflateReset(&strm_) != Z_OK) {
            return false;
        }

        strm_.next_in = const_cast<Bytef*>(comp_data);
        strm_.avail_in = static_cast<uInt>(comp_size);

        if (expected_size == 0) {
            uint8_t dummy = 0;
            strm_.next_out = &dummy;
            strm_.avail_out = 1u;
            const int ret = inflate(&strm_, Z_FINISH);
            return ret == Z_STREAM_END && strm_.total_out == 0;
        }

        const size_t max_cap = static_cast<size_t>(max_bytes);
        const size_t init_cap = static_cast<size_t>(safe_initial_output_hint(comp_size, expected_size, max_bytes));
        if (init_cap > 0 && !out.reserve(init_cap)) {
            return false;
        }

        size_t produced = 0;
        for (;;) {
            if (produced < max_cap) {
                const size_t free_space = out.capacity() - produced;
                if (free_space == 0) {
                    const size_t grow = std::min<size_t>(
                        max_cap - produced,
                        std::max<size_t>(out.capacity(), static_cast<size_t>(kInflateChunkMin))
                    );
                    if (!out.ensure_additional(grow, max_cap)) {
                        out.clear();
                        return false;
                    }
                }
                const size_t avail = std::min<size_t>(out.capacity() - produced, max_cap - produced);
                strm_.next_out = out.data() + produced;
                strm_.avail_out = static_cast<uInt>(avail);
                const int ret = inflate(&strm_, Z_NO_FLUSH);
                produced += avail - static_cast<size_t>(strm_.avail_out);
                out.set_size(produced);

                if (ret == Z_STREAM_END) {
                    return true;
                }
                if (ret == Z_OK) {
                    continue;
                }
                if (ret == Z_BUF_ERROR && strm_.avail_out == 0) {
                    continue;
                }
                out.clear();
                return false;
            } else {
                // Reached max_bytes: verify the deflate stream ends here with no extra output.
                uint8_t overflow_probe = 0;
                strm_.next_out = &overflow_probe;
                strm_.avail_out = 1u;
                const int ret = inflate(&strm_, Z_NO_FLUSH);
                if (ret == Z_STREAM_END && strm_.avail_out == 1u) {
                    return true;
                }
                out.clear();
                return false;
            }
        }
    }
};

// ---------------------------------------------------------------------------
// ZipStream: in-place EPUB / ZIP reader
// ---------------------------------------------------------------------------

class ZipStream {
private:
    std::filesystem::path path_;
    std::ifstream file_;
    std::vector<EntryMeta> entries_;
    std::unordered_map<std::string, size_t> raw_index_;
    std::unordered_map<std::string, size_t> norm_index_;
    std::unordered_map<std::string, size_t> lower_index_;
    std::vector<uint8_t> comp_buf_;
    ReusableInflater inflater_;
    uint64_t file_size_ = 0;

    bool seek_abs(uint64_t pos) {
        file_.clear();
        if (pos > file_size_) return false;
        file_.seekg(static_cast<std::streamoff>(pos), std::ios::beg);
        return file_.good();
    }

    bool read_exact(void* dst, size_t n) {
        if (n == 0) return true;
        if (!dst) return false;
        if (n > static_cast<size_t>(std::numeric_limits<std::streamsize>::max())) return false;
        file_.clear();
        file_.read(reinterpret_cast<char*>(dst), static_cast<std::streamsize>(n));
        return file_.good() && static_cast<size_t>(file_.gcount()) == n;
    }

    bool check_sig_at(uint64_t pos, uint32_t sig) {
        if (pos > file_size_ || file_size_ - pos < 4) return false;
        uint8_t buf[4];
        return seek_abs(pos) && read_exact(buf, 4) && read_u32_le(buf) == sig;
    }

    void build_entry_index() {
        raw_index_.clear();
        norm_index_.clear();
        lower_index_.clear();
        raw_index_.reserve(entries_.size() * 2);
        norm_index_.reserve(entries_.size());
        lower_index_.reserve(entries_.size());

        // Last entry wins for duplicate archive names (matches standard ZIP tools).
        for (size_t i = 0; i < entries_.size(); ++i) {
            const EntryMeta& e = entries_[i];
            raw_index_[e.name] = i;
            if (!e.raw_name.empty()) {
                raw_index_[e.raw_name] = i;
            }
            const std::string norm = posix_norm(e.name);
            norm_index_[norm] = i;
            lower_index_[ascii_lower_copy(norm)] = i;
        }
    }

    bool is_active_entry(size_t idx) const {
        const auto it = raw_index_.find(entries_[idx].name);
        return it == raw_index_.end() || it->second == idx;
    }

    struct EocdInfo {
        uint64_t total_records = 0;
        uint64_t cd_size = 0;
        uint64_t cd_offset = 0;
        uint64_t cd_end_limit = 0;
        uint64_t base_offset = 0;
    };

    bool probe_eocd_candidate(uint64_t eocd_pos, const uint8_t* eocd_ptr, EocdInfo& out) {
        const uint16_t eocd_records_disk = read_u16_le(eocd_ptr + 8);
        const uint16_t eocd_total_records = read_u16_le(eocd_ptr + 10);
        const uint32_t eocd_cd_size = read_u32_le(eocd_ptr + 12);
        const uint32_t eocd_cd_offset = read_u32_le(eocd_ptr + 16);

        uint64_t total_records = eocd_total_records;
        uint64_t cd_size = eocd_cd_size;
        uint64_t cd_offset = eocd_cd_offset;
        uint64_t cd_end_limit = eocd_pos;
        uint64_t base_offset = 0;

        const bool zip64 = (eocd_total_records == 0xFFFFu ||
                            eocd_records_disk == 0xFFFFu ||
                            eocd_cd_offset == 0xFFFFFFFFu ||
                            eocd_cd_size == 0xFFFFFFFFu);
        if (zip64) {
            if (eocd_pos < kZip64LocatorSize) return false;
            uint8_t loc[kZip64LocatorSize];
            if (!seek_abs(eocd_pos - kZip64LocatorSize) || !read_exact(loc, sizeof(loc))) return false;
            if (read_u32_le(loc) != kSigZip64Locator) return false;
            const uint64_t z64_off = read_u64_le(loc + 8);
            if (z64_off > file_size_ || file_size_ - z64_off < kZip64EocdMinSize) return false;
            uint8_t z64[kZip64EocdMinSize];
            if (!seek_abs(z64_off) || !read_exact(z64, sizeof(z64))) return false;
            if (read_u32_le(z64) != kSigZip64Eocd) return false;
            total_records = read_u64_le(z64 + 32);
            cd_size = read_u64_le(z64 + 40);
            cd_offset = read_u64_le(z64 + 48);
            if (z64_off < cd_end_limit) cd_end_limit = z64_off;
        }

        if (total_records == 0 || total_records > kMaxZipMembers) return false;

        // Verify Central Directory signature; if prepended bytes exist, compute base_offset.
        if (!check_sig_at(cd_offset, kSigCentral)) {
            if (cd_size > 0 && cd_end_limit >= cd_size) {
                const uint64_t expected_cd = cd_end_limit - cd_size;
                if (expected_cd > cd_offset && check_sig_at(expected_cd, kSigCentral)) {
                    base_offset = expected_cd - cd_offset;
                    cd_offset = expected_cd;
                } else {
                    return false;
                }
            } else {
                return false;
            }
        }

        out.total_records = total_records;
        out.cd_size = cd_size;
        out.cd_offset = cd_offset;
        out.cd_end_limit = cd_end_limit;
        out.base_offset = base_offset;
        return true;
    }

    bool parse_central_directory() {
        file_.clear();
        file_.seekg(0, std::ios::end);
        const std::streamoff end = file_.tellg();
        if (end < static_cast<std::streamoff>(kEocdSize)) return false;
        file_size_ = static_cast<uint64_t>(end);

        const uint64_t search_len = (file_size_ > 65557ull) ? 65557ull : file_size_;
        const uint64_t search_start = file_size_ - search_len;
        std::vector<uint8_t> tail(static_cast<size_t>(search_len));
        if (!seek_abs(search_start) || !read_exact(tail.data(), tail.size())) return false;

        EocdInfo info{};
        bool found_eocd = false;

        // Pass 1: strict EOCD landing on exact EOF (fast path for standard archives).
        for (int64_t i = static_cast<int64_t>(search_len) - static_cast<int64_t>(kEocdSize); i >= 0; --i) {
            const size_t idx = static_cast<size_t>(i);
            if (read_u32_le(tail.data() + idx) != kSigEocd) continue;
            const uint16_t comment_len = read_u16_le(tail.data() + idx + 20);
            const uint64_t eocd_pos = search_start + static_cast<uint64_t>(i);
            if (eocd_pos + kEocdSize + comment_len != file_size_) continue;
            if (probe_eocd_candidate(eocd_pos, tail.data() + idx, info)) {
                found_eocd = true;
                break;
            }
        }

        // Pass 2: lenient EOCD fallback for archives with trailing padding/junk bytes.
        if (!found_eocd) {
            for (int64_t i = static_cast<int64_t>(search_len) - static_cast<int64_t>(kEocdSize); i >= 0; --i) {
                const size_t idx = static_cast<size_t>(i);
                if (read_u32_le(tail.data() + idx) != kSigEocd) continue;
                const uint16_t comment_len = read_u16_le(tail.data() + idx + 20);
                const uint64_t eocd_pos = search_start + static_cast<uint64_t>(i);
                if (eocd_pos + kEocdSize + comment_len > file_size_) continue;
                if (probe_eocd_candidate(eocd_pos, tail.data() + idx, info)) {
                    found_eocd = true;
                    break;
                }
            }
        }
        if (!found_eocd) return false;

        // Read the entire Central Directory in one shot for fast, zero-syscall parsing.
        const uint64_t max_avail = file_size_ - info.cd_offset;
        uint64_t read_len = info.cd_size;
        if (read_len == 0 || read_len > max_avail) {
            read_len = (info.cd_end_limit > info.cd_offset) ? (info.cd_end_limit - info.cd_offset) : max_avail;
        }
        if (read_len < kCentralHeaderSize || read_len > kMaxCentralDirBytes) return false;

        std::vector<uint8_t> cd_buf(static_cast<size_t>(read_len));
        if (!seek_abs(info.cd_offset) || !read_exact(cd_buf.data(), cd_buf.size())) return false;

        entries_.clear();
        entries_.reserve(static_cast<size_t>(std::min<uint64_t>(info.total_records, 4096)));

        size_t pos = 0;
        const size_t cd_len = cd_buf.size();
        for (uint64_t i = 0; i < info.total_records; ++i) {
            if (cd_len - pos < kCentralHeaderSize) break;
            const uint8_t* h = cd_buf.data() + pos;
            if (read_u32_le(h) != kSigCentral) break;

            const uint16_t flags = read_u16_le(h + 8);
            const uint16_t method = read_u16_le(h + 10);
            const uint32_t crc = read_u32_le(h + 16);
            const uint32_t comp32 = read_u32_le(h + 20);
            const uint32_t uncomp32 = read_u32_le(h + 24);
            const uint16_t name_len = read_u16_le(h + 28);
            const uint16_t extra_len = read_u16_le(h + 30);
            const uint16_t comment_len = read_u16_le(h + 32);
            const uint32_t loc_off32 = read_u32_le(h + 42);

            pos += kCentralHeaderSize;
            const size_t var_len = static_cast<size_t>(name_len) + extra_len + comment_len;
            if (var_len > cd_len - pos) break;

            const char* name_ptr = reinterpret_cast<const char*>(cd_buf.data() + pos);
            const uint8_t* extra_ptr = cd_buf.data() + pos + name_len;
            pos += var_len;

            EntryMeta entry;
            entry.name = decode_zip_name(name_ptr, name_len, flags);
            if (is_dir_name(entry.name)) continue;
            if (entry.name.size() != name_len || std::memcmp(entry.name.data(), name_ptr, name_len) != 0) {
                entry.raw_name.assign(name_ptr, name_len);
            }

            entry.method = method;
            entry.flags = flags;
            entry.crc32 = crc;
            entry.comp_size = comp32;
            entry.uncomp_size = uncomp32;
            entry.local_offset = loc_off32;

            if (extra_len > 0 &&
                (uncomp32 == 0xFFFFFFFFu || comp32 == 0xFFFFFFFFu || loc_off32 == 0xFFFFFFFFu)) {
                apply_zip64_extra(
                    extra_ptr,
                    extra_len,
                    uncomp32 == 0xFFFFFFFFu,
                    comp32 == 0xFFFFFFFFu,
                    loc_off32 == 0xFFFFFFFFu,
                    entry
                );
            }

            if (info.base_offset > 0) {
                if (entry.local_offset > file_size_ - info.base_offset) continue;
                entry.local_offset += info.base_offset;
            }

            entries_.push_back(std::move(entry));
        }

        if (entries_.empty()) return false;
        build_entry_index();
        return true;
    }

    bool load_text_entry(const std::string& inner_path, std::string& out, uint64_t max_bytes) {
        MallocBuffer buf;
        if (!decompress_entry_by_name(inner_path, buf, max_bytes)) return false;
        out.assign(reinterpret_cast<const char*>(buf.data()), buf.size());
        return true;
    }

    std::string resolve_opf_href(const std::string& opf_dir, const std::string& href) const {
        // Leading '/' in OPF href is technically invalid, but common in the wild as archive-root-relative.
        if (!href.empty() && (href.front() == '/' || href.front() == '\\')) {
            const std::string root_rel = posix_norm(href);
            if (!root_rel.empty() && find_entry_index(root_rel) != std::string::npos) {
                return root_rel;
            }
        }
        return posix_join(opf_dir, href);
    }

    bool parse_opf_package(const std::string& xml, const std::string& opf_path, OpfPackage& out) const {
        const std::string opf_dir = posix_dir(opf_path);
        struct ManifestItem {
            std::string href;
            std::string media;
            std::string props;
        };
        std::unordered_map<std::string, ManifestItem> manifest;
        std::vector<std::pair<std::string, std::string>> itemrefs;
        std::string spine_toc_id;

        size_t pos = 0;
        XmlTag tag;
        while (next_xml_start_tag(xml, pos, tag)) {
            if (tag.local_name == "title") {
                if (out.title.empty() && !tag.self_closing) {
                    out.title = xml_element_text(xml, tag.end + 1, "title");
                }
            } else if (tag.local_name == "language") {
                if (out.language.empty() && !tag.self_closing) {
                    out.language = xml_element_text(xml, tag.end + 1, "language");
                }
            } else if (tag.local_name == "item") {
                const std::string id = xml_attr(xml, tag, "id");
                // Strip #fragment/?query on raw URI BEFORE percent-decoding (%23 -> '#', %3F -> '?').
                std::string href = url_decode(strip_query_fragment(xml_attr(xml, tag, "href")));
                if (id.empty() || href.empty()) continue;
                href = resolve_opf_href(opf_dir, href);
                const std::string media = xml_attr(xml, tag, "media-type");
                const std::string props = xml_attr(xml, tag, "properties");
                if (out.nav_href.empty() && space_token_has(props, "nav")) out.nav_href = href;
                if (out.ncx_href.empty() && (ncx_media_type(media) || has_ascii_suffix(href, ".ncx"))) {
                    out.ncx_href = href;
                }
                manifest[id] = ManifestItem{std::move(href), media, props};
            } else if (tag.local_name == "spine") {
                if (spine_toc_id.empty()) {
                    spine_toc_id = xml_attr(xml, tag, "toc");
                }
            } else if (tag.local_name == "itemref") {
                std::string idref = xml_attr(xml, tag, "idref");
                if (!idref.empty()) {
                    itemrefs.emplace_back(std::move(idref), xml_attr(xml, tag, "linear"));
                }
            }
        }

        if (!spine_toc_id.empty()) {
            const auto it = manifest.find(spine_toc_id);
            if (it != manifest.end() && !it->second.href.empty()) {
                out.ncx_href = it->second.href;
            }
        }

        out.spine.reserve(itemrefs.size());
        for (const auto& ref : itemrefs) {
            const auto it = manifest.find(ref.first);
            if (it == manifest.end()) continue;
            const ManifestItem& item = it->second;
            const bool navish = space_token_has(item.props, "nav") || is_toc_or_nav_file(item.href);
            // Keep end-of-book notes/references even when marked linear="no".
            // Drop only nav/toc documents so they are not extra "chapters".
            if (!ref.second.empty() && ascii_ieq(ref.second, "no") && navish) continue;
            if (!is_html_name(item.href) && !html_media_type(item.media)) continue;
            out.spine.push_back(item.href);
        }

        return !out.spine.empty() || !out.title.empty() || !out.nav_href.empty() || !out.ncx_href.empty();
    }

    std::string pick_toc_file(const OpfPackage& opf) const {
        if (!opf.nav_href.empty()) {
            if (const EntryMeta* hit = find_entry(opf.nav_href)) return hit->name;
        }
        if (!opf.ncx_href.empty()) {
            if (const EntryMeta* hit = find_entry(opf.ncx_href)) return hit->name;
        }

        std::string exact_nav;
        std::string exact_toc_xhtml;
        std::string exact_toc_ncx;
        std::string suffix_nav;
        std::string suffix_toc_xhtml;
        std::string suffix_ncx;

        for (size_t i = 0; i < entries_.size(); ++i) {
            if (!is_active_entry(i)) continue;
            const auto& e = entries_[i];
            if (is_macosx_junk(e.name)) continue;
            if (basename_ieq(e.name, "nav.xhtml") || basename_ieq(e.name, "nav.html")) {
                if (exact_nav.empty()) exact_nav = e.name;
            } else if (basename_ieq(e.name, "toc.xhtml") || basename_ieq(e.name, "toc.html")) {
                if (exact_toc_xhtml.empty()) exact_toc_xhtml = e.name;
            } else if (basename_ieq(e.name, "toc.ncx")) {
                if (exact_toc_ncx.empty()) exact_toc_ncx = e.name;
            } else if (basename_has_token_suffix(e.name, "nav.xhtml") || basename_has_token_suffix(e.name, "nav.html")) {
                if (suffix_nav.empty()) suffix_nav = e.name;
            } else if (basename_has_token_suffix(e.name, "toc.xhtml") || basename_has_token_suffix(e.name, "toc.html")) {
                if (suffix_toc_xhtml.empty()) suffix_toc_xhtml = e.name;
            } else if (has_ascii_suffix(e.name, ".ncx")) {
                if (suffix_ncx.empty()) suffix_ncx = e.name;
            }
        }
        if (!exact_nav.empty()) return exact_nav;
        if (!exact_toc_xhtml.empty()) return exact_toc_xhtml;
        if (!exact_toc_ncx.empty()) return exact_toc_ncx;
        if (!suffix_nav.empty()) return suffix_nav;
        if (!suffix_toc_xhtml.empty()) return suffix_toc_xhtml;
        return suffix_ncx;
    }

    OpfPackage load_opf_package() {
        OpfPackage opf;
        std::string container_path;
        if (const EntryMeta* container = find_entry("META-INF/container.xml")) {
            container_path = container->name;
        } else {
            for (size_t i = 0; i < entries_.size(); ++i) {
                if (!is_active_entry(i)) continue;
                const auto& e = entries_[i];
                if (is_macosx_junk(e.name)) continue;
                if (basename_ieq(e.name, "container.xml") &&
                    ascii_lower_copy(e.name).find("meta-inf") != std::string::npos) {
                    container_path = e.name;
                    break;
                }
            }
        }

        std::string opf_path;
        if (!container_path.empty()) {
            std::string container_xml;
            if (load_text_entry(container_path, container_xml, kMaxXmlBytes)) {
                const std::string parsed = parse_container_opf_path(container_xml);
                if (!parsed.empty()) {
                    if (const EntryMeta* hit = find_entry(parsed)) {
                        opf_path = hit->name;
                    }
                }
            }
        }

        if (opf_path.empty()) {
            for (size_t i = 0; i < entries_.size(); ++i) {
                if (!is_active_entry(i)) continue;
                const auto& e = entries_[i];
                if (is_macosx_junk(e.name)) continue;
                if (has_ascii_suffix(e.name, ".opf")) {
                    opf_path = e.name;
                    break;
                }
            }
        }
        if (opf_path.empty()) return opf;

        std::string opf_xml;
        if (!load_text_entry(opf_path, opf_xml, kMaxXmlBytes)) return opf;
        opf.opf_path = opf_path;
        parse_opf_package(opf_xml, opf_path, opf);
        return opf;
    }

public:
    static bool is_html(const std::string& name) { return is_html_name(name); }
    static bool is_css(const std::string& name) { return is_css_name(name); }
    static bool is_image(const std::string& name) { return is_image_name(name); }

    explicit ZipStream(const std::filesystem::path& path) : path_(path) {
#if defined(_WIN32) || defined(_WIN64)
        file_.open(make_win_long_path(path_).c_str(), std::ios::binary);
        if (!file_.is_open()) {
            file_.clear();
            file_.open(path_.wstring().c_str(), std::ios::binary);
        }
#else
        file_.open(path_, std::ios::binary);
#endif
        if (!file_.is_open()) return;
        parse_central_directory();
    }

    bool is_valid() const { return file_.is_open() && !entries_.empty(); }

    const std::vector<EntryMeta>& entries() const { return entries_; }

    size_t find_entry_index(const std::string& inner_path) const {
        if (inner_path.empty()) return std::string::npos;
        auto it = raw_index_.find(inner_path);
        if (it != raw_index_.end()) return it->second;

        const std::string want = posix_norm(inner_path);
        it = norm_index_.find(want);
        if (it != norm_index_.end()) return it->second;

        const auto lit = lower_index_.find(ascii_lower_copy(want));
        if (lit != lower_index_.end()) return lit->second;

        if (inner_path.find('%') != std::string::npos) {
            const std::string decoded = posix_norm(url_decode(inner_path));
            if (decoded != want) {
                it = norm_index_.find(decoded);
                if (it != norm_index_.end()) return it->second;
                const auto dlit = lower_index_.find(ascii_lower_copy(decoded));
                if (dlit != lower_index_.end()) return dlit->second;
            }
        }
        return std::string::npos;
    }

    const EntryMeta* find_entry(const std::string& inner_path) const {
        const size_t idx = find_entry_index(inner_path);
        return (idx == std::string::npos) ? nullptr : &entries_[idx];
    }

    bool decompress_entry(const EntryMeta& entry, MallocBuffer& out, uint64_t max_bytes) {
        out.clear();
        if (entry.flags & kZipEncrypted) return false;
        if (entry.method != 0 && entry.method != 8) return false;
        if (entry.uncomp_size > max_bytes || entry.comp_size > max_bytes) return false;
        if (entry.local_offset > file_size_ || file_size_ - entry.local_offset < kLocalHeaderSize) {
            return false;
        }

        uint8_t lfh[kLocalHeaderSize];
        if (!seek_abs(entry.local_offset) || !read_exact(lfh, sizeof(lfh))) return false;
        if (read_u32_le(lfh) != kSigLocal) return false;
        if (read_u16_le(lfh + 8) != entry.method) return false;

        const uint16_t lfh_name_len = read_u16_le(lfh + 26);
        const uint16_t lfh_extra_len = read_u16_le(lfh + 28);
        const uint64_t header_bytes = static_cast<uint64_t>(kLocalHeaderSize) + lfh_name_len + lfh_extra_len;
        if (header_bytes > file_size_ - entry.local_offset) return false;

        const uint64_t data_off = entry.local_offset + header_bytes;
        if (entry.comp_size > file_size_ - data_off) return false;
        if (!seek_abs(data_off)) return false;

        if (entry.method == 0) {
            if (entry.uncomp_size != entry.comp_size) return false;
            const size_t n = static_cast<size_t>(entry.uncomp_size);
            if (n > 0) {
                if (!out.reserve(n)) return false;
                if (!read_exact(out.data(), n)) {
                    out.clear();
                    return false;
                }
                out.set_size(n);
            }
        } else {
            comp_buf_.resize(static_cast<size_t>(entry.comp_size));
            if (entry.comp_size && !read_exact(comp_buf_.data(), comp_buf_.size())) return false;
            if (!inflater_.inflate_raw(comp_buf_.data(), comp_buf_.size(), out, entry.uncomp_size, max_bytes)) {
                out.clear();
                return false;
            }
        }

        if (crc32_bytes(out.data(), out.size()) != entry.crc32) {
            out.clear();
            return false;
        }
        return true;
    }

    bool decompress_entry_by_name(const std::string& inner_path, MallocBuffer& out, uint64_t max_bytes) {
        const EntryMeta* e = find_entry(inner_path);
        if (!e) return false;
        return decompress_entry(*e, out, max_bytes);
    }

    std::string manifest_json() {
        std::vector<std::string> html_files;
        std::vector<std::string> images;
        std::vector<std::string> css;
        std::vector<uint8_t> html_seen(entries_.size(), 0);
        size_t active_entries = 0;

        for (size_t i = 0; i < entries_.size(); ++i) {
            if (!is_active_entry(i)) continue;
            ++active_entries;
            const auto& e = entries_[i];
            if (is_macosx_junk(e.name)) continue;
            if (is_html_name(e.name)) {
                html_files.push_back(e.name);
                html_seen[i] = 1;
            } else if (is_image_name(e.name)) {
                images.push_back(e.name);
            } else if (is_css_name(e.name)) {
                css.push_back(e.name);
            }
        }

        const OpfPackage opf = load_opf_package();
        std::string opf_file = opf.opf_path;
        if (opf_file.empty()) {
            for (size_t i = 0; i < entries_.size(); ++i) {
                if (!is_active_entry(i)) continue;
                const auto& e = entries_[i];
                if (is_macosx_junk(e.name)) continue;
                if (has_ascii_suffix(e.name, ".opf")) {
                    opf_file = e.name;
                    break;
                }
            }
        }

        std::vector<std::string> spine;
        spine.reserve(opf.spine.size());
        for (const auto& href : opf.spine) {
            const size_t idx = find_entry_index(href);
            if (idx != std::string::npos) {
                const std::string& exact_name = entries_[idx].name;
                spine.push_back(exact_name);
                if (!html_seen[idx]) {
                    html_files.push_back(exact_name);
                    html_seen[idx] = 1;
                }
            }
        }
        if (spine.empty()) spine = html_files;

        const std::string toc_file = pick_toc_file(opf);

        std::string out;
        out.reserve(512 + active_entries * 48);
        out += "{\n";
        out += "  \"status\": \"ok\",\n";
        out += "  \"total_entries\": " + std::to_string(active_entries) + ",\n";
        out += "  \"opf_file\": ";   append_json_str(out, opf_file); out += ",\n";
        out += "  \"toc_file\": ";   append_json_str(out, toc_file); out += ",\n";
        out += "  \"title\": ";      append_json_str(out, opf.title); out += ",\n";
        out += "  \"language\": ";   append_json_str(out, opf.language.empty() ? std::string("en") : opf.language); out += ",\n";
        out += "  \"spine\": ";      append_json_str_array(out, spine); out += ",\n";
        out += "  \"html\": ";       append_json_str_array(out, html_files); out += ",\n";
        out += "  \"images\": ";     append_json_str_array(out, images); out += ",\n";
        out += "  \"css\": ";        append_json_str_array(out, css); out += "\n";
        out += "}\n";
        return out;
    }

    void print_manifest() {
        const std::string json = manifest_json();
        std::cout.write(json.data(), static_cast<std::streamsize>(json.size()));
    }

    bool read_entry(const std::string& inner_path, MallocBuffer& out) {
        return decompress_entry_by_name(inner_path, out, kMaxSingleBytes);
    }

    bool stream_single(const std::string& inner_path) {
        MallocBuffer buffer;
        if (!read_entry(inner_path, buffer)) return false;
        SET_BINARY_MODE(stdout);
        if (!buffer.empty()) {
            std::cout.write(reinterpret_cast<const char*>(buffer.data()),
                            static_cast<std::streamsize>(buffer.size()));
        }
        std::cout.flush();
        return true;
    }

    bool build_html_frames(MallocBuffer& out) {
        out.clear();
        std::vector<uint8_t> selected(entries_.size(), 0);
        std::vector<size_t> targets;

        // Collect in priority order: OPF spine (including .xml XHTML), nav, then remaining HTML.
        const OpfPackage opf = load_opf_package();
        auto add_target = [&](size_t idx) {
            if (idx >= entries_.size() || selected[idx] || !is_active_entry(idx)) return;
            const EntryMeta& e = entries_[idx];
            if (e.uncomp_size == 0 || e.uncomp_size > kMaxHtmlEntryBytes) return;
            selected[idx] = 1;
            targets.push_back(idx);
        };

        for (const auto& href : opf.spine) {
            add_target(find_entry_index(href));
        }
        if (!opf.nav_href.empty()) {
            add_target(find_entry_index(opf.nav_href));
        }
        for (size_t i = 0; i < entries_.size(); ++i) {
            if (selected[i] || !is_active_entry(i) || is_macosx_junk(entries_[i].name)) continue;
            if (is_html_name(entries_[i].name)) add_target(i);
        }

        // Compute conservative pre-reserve hint AND decide if sorting by archive offset is safe.
        uint64_t declared_total = 0;
        uint64_t est_reserve = 0;
        bool exceeds_cap = false;
        for (size_t idx : targets) {
            const EntryMeta& e = entries_[idx];
            const uint64_t decl_frame = 8ull + e.name.size() + e.uncomp_size;
            if (decl_frame > kMaxHtmlStreamBytes - declared_total) {
                exceeds_cap = true;
            } else {
                declared_total += decl_frame;
            }
            const uint64_t safe_data = safe_initial_output_hint(e.comp_size, e.uncomp_size, kMaxHtmlEntryBytes);
            const uint64_t safe_frame = 8ull + e.name.size() + safe_data;
            if (safe_frame >= kMaxPreReserveBytes - est_reserve) {
                est_reserve = kMaxPreReserveBytes;
            } else {
                est_reserve += safe_frame;
            }
        }

        // Only reorder by archive offset when everything fits under the stream cap.
        // If a giant archive could hit 256 MB, preserve spine priority order so early chapters survive.
        if (!exceeds_cap) {
            std::sort(targets.begin(), targets.end(), [&](size_t a, size_t b) {
                return entries_[a].local_offset < entries_[b].local_offset;
            });
        }

        if (est_reserve > 0) {
            if (!out.reserve(static_cast<size_t>(est_reserve))) return false;
        }

        MallocBuffer buffer;
        const size_t max_stream = static_cast<size_t>(kMaxHtmlStreamBytes);
        size_t streamed_count = 0;

        for (size_t idx : targets) {
            const EntryMeta& e = entries_[idx];
            if (!decompress_entry(e, buffer, kMaxHtmlEntryBytes)) continue;
            if (buffer.size() > std::numeric_limits<uint32_t>::max() ||
                e.name.size() > std::numeric_limits<uint32_t>::max()) {
                continue;
            }
            const uint32_t name_len = static_cast<uint32_t>(e.name.size());
            const uint32_t data_len = static_cast<uint32_t>(buffer.size());
            const size_t frame_len = 8u + static_cast<size_t>(name_len) + static_cast<size_t>(data_len);
            if (frame_len > max_stream - out.size()) break;
            if (!out.ensure_additional(frame_len, max_stream)) return false;

            const size_t pos = out.size();
            write_u32_le(out.data() + pos, name_len);
            std::memcpy(out.data() + pos + 4, e.name.data(), name_len);
            write_u32_le(out.data() + pos + 4 + name_len, data_len);
            if (data_len) {
                std::memcpy(out.data() + pos + 8 + name_len, buffer.data(), data_len);
            }
            out.set_size(pos + frame_len);
            ++streamed_count;
        }

        return targets.empty() || streamed_count > 0;
    }

    bool stream_html_frames() {
        MallocBuffer framed;
        if (!build_html_frames(framed)) return false;
        SET_BINARY_MODE(stdout);
        if (!framed.empty()) {
            std::cout.write(reinterpret_cast<const char*>(framed.data()),
                            static_cast<std::streamsize>(framed.size()));
        }
        std::cout.flush();
        return true;
    }

    PeekStats peek_stats(const std::string& mode) {
        PeekStats stats{mode};
        const auto start = std::chrono::high_resolution_clock::now();
        MallocBuffer buffer;

        for (size_t i = 0; i < entries_.size(); ++i) {
            if (!is_active_entry(i)) continue;
            const auto& e = entries_[i];
            if (is_macosx_junk(e.name)) continue;
            bool match = false;
            if (mode == "html") match = is_html_name(e.name);
            else if (mode == "css") match = is_css_name(e.name);
            else if (mode == "image") match = is_image_name(e.name);
            else if (mode == "all") match = true;
            if (!match || e.uncomp_size == 0) continue;
            const uint64_t cap = is_html_name(e.name) ? kMaxHtmlEntryBytes : kMaxSingleBytes;
            if (decompress_entry(e, buffer, cap)) {
                stats.count++;
                stats.total_bytes += buffer.size();
                stats.xor_crc ^= e.crc32;
            }
        }
        const auto end = std::chrono::high_resolution_clock::now();
        stats.elapsed_ms = std::chrono::duration<double, std::milli>(end - start).count();
        return stats;
    }
};

// ---------------------------------------------------------------------------
// C ABI Exports
// ---------------------------------------------------------------------------

static void zipstream_reset_out(char** out, int* out_len) {
    if (out) *out = nullptr;
    if (out_len) *out_len = 0;
}

static int zipstream_alloc_copy(const void* data, size_t n, char** out, int* out_len) {
    if (!out || !out_len) return 1;
    *out = nullptr;
    *out_len = 0;
    if (n > static_cast<size_t>(std::numeric_limits<int>::max())) return 5;
    char* buf = static_cast<char*>(std::malloc(n ? n : 1));
    if (!buf) return 1;
    if (n && data) std::memcpy(buf, data, n);
    *out = buf;
    *out_len = static_cast<int>(n);
    return 0;
}

template <typename Fn>
static int zipstream_guard(char** out, int* out_len, Fn&& fn) {
    zipstream_reset_out(out, out_len);
    try {
        return fn();
    } catch (...) {
        zipstream_reset_out(out, out_len);
        return 99;
    }
}

ZIPSTREAM_API int zipstream_manifest(const char* epub_path, char** out, int* out_len) {
    return zipstream_guard(out, out_len, [&]() {
        if (!epub_path || !out || !out_len) return 1;
        ZipStream zs(path_from_utf8(epub_path));
        if (!zs.is_valid()) return 2;
        const std::string json = zs.manifest_json();
        return zipstream_alloc_copy(json.data(), json.size(), out, out_len);
    });
}

ZIPSTREAM_API int zipstream_single(const char* epub_path, const char* inner_path, char** out, int* out_len) {
    return zipstream_guard(out, out_len, [&]() {
        if (!epub_path || !inner_path || !out || !out_len) return 1;
        ZipStream zs(path_from_utf8(epub_path));
        if (!zs.is_valid()) return 2;
        MallocBuffer buffer;
        if (!zs.read_entry(inner_path, buffer)) return 3;
        return buffer.release_to_c(out, out_len);
    });
}

ZIPSTREAM_API int zipstream_stream_html(const char* epub_path, char** out, int* out_len) {
    return zipstream_guard(out, out_len, [&]() {
        if (!epub_path || !out || !out_len) return 1;
        ZipStream zs(path_from_utf8(epub_path));
        if (!zs.is_valid()) return 2;
        MallocBuffer framed;
        if (!zs.build_html_frames(framed)) return 4;
        return framed.release_to_c(out, out_len);
    });
}

ZIPSTREAM_API void zipstream_free(void* p) {
    std::free(p);
}

#ifndef ZIPSTREAM_DLL
int main(int argc, char** argv) {
    std::string command;
    std::filesystem::path epub_path;
    std::string path_utf8;
    std::string extra;

#if defined(_WIN32) || defined(_WIN64)
    (void)argc;
    (void)argv;
    auto wargs = win_wide_args();
    if (wargs.size() < 3) {
        std::cerr << "Usage:\n"
                  << "  zipstream manifest <epub_path>\n"
                  << "  zipstream single <epub_path> <inner_path>\n"
                  << "  zipstream stream_html <epub_path>\n"
                  << "  zipstream stats <html|css|image|all> <epub_path>\n";
        return 1;
    }
    command = wide_to_utf8(wargs[1]);
    if (command == "stats") {
        if (wargs.size() < 4) {
            std::cerr << "Error: Missing stats mode (html|css|image|all)\n";
            return 1;
        }
        extra = wide_to_utf8(wargs[2]);
        epub_path = wargs[3];
        path_utf8 = wide_to_utf8(wargs[3]);
    } else {
        epub_path = wargs[2];
        path_utf8 = wide_to_utf8(wargs[2]);
        extra = (wargs.size() >= 4) ? wide_to_utf8(wargs[3]) : "";
    }
#else
    if (argc < 3) {
        std::cerr << "Usage:\n"
                  << "  " << argv[0] << " manifest <epub_path>\n"
                  << "  " << argv[0] << " single <epub_path> <inner_path>\n"
                  << "  " << argv[0] << " stream_html <epub_path>\n"
                  << "  " << argv[0] << " stats <html|css|image|all> <epub_path>\n";
        return 1;
    }
    command = argv[1];
    if (command == "stats") {
        if (argc < 4) {
            std::cerr << "Error: Missing stats mode (html|css|image|all)\n";
            return 1;
        }
        extra = argv[2];
        epub_path = argv[3];
        path_utf8 = argv[3];
    } else {
        epub_path = argv[2];
        path_utf8 = argv[2];
        extra = (argc >= 4) ? argv[3] : "";
    }
#endif

    try {
        ZipStream zs(epub_path);
        if (!zs.is_valid()) {
            std::cerr << "Error: Could not open or parse EPUB: " << path_utf8 << "\n";
            return 2;
        }

        if (command == "manifest") {
            zs.print_manifest();
            return 0;
        } else if (command == "single") {
            if (extra.empty()) {
                std::cerr << "Error: Missing inner_path argument for single mode\n";
                return 1;
            }
            if (!zs.stream_single(extra)) {
                std::cerr << "Error: Could not decompress entry: " << extra << "\n";
                return 3;
            }
            return 0;
        } else if (command == "stream_html") {
            if (!zs.stream_html_frames()) {
                std::cerr << "Error: Failed streaming HTML frames\n";
                return 4;
            }
            return 0;
        } else if (command == "stats") {
            const PeekStats s = zs.peek_stats(extra);
            std::string mode_json;
            append_json_str(mode_json, s.mode);
            std::cout << "{\"mode\": " << mode_json
                      << ", \"count\": " << s.count
                      << ", \"total_bytes\": " << s.total_bytes
                      << ", \"xor_crc\": " << s.xor_crc
                      << ", \"time_ms\": " << s.elapsed_ms << "}\n";
            return 0;
        }

        std::cerr << "Unknown command: " << command << "\n";
        return 1;
    } catch (...) {
        std::cerr << "Error: zipstream aborted while reading " << path_utf8 << "\n";
        return 99;
    }
}
#endif
