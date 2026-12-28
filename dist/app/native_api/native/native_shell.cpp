#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <ole2.h>
#include <oleidl.h>
#include <shellapi.h>
#include <atomic>
#include <mutex>
#include <vector>

// Compilation & Tools Reference (Windows x64):
//   MSVC (Recommended):
//     cl.exe /O2 /LD /utf-8 /EHsc /std:c++17 native_shell.cpp /Fe:..\native_shell.dll ole32.lib shell32.lib user32.lib /link /OPT:REF /OPT:ICF
//   MinGW GCC Fallback:
//     g++ -O3 -shared -static -std=c++17 native_shell.cpp -o ..\native_shell.dll -lole32 -lshell32 -luuid
//
// Callback signature passed to Python ctypes (WINFUNCTYPE -> __stdcall; identical on x64).
typedef void (__stdcall *DropCallback)(const wchar_t* filePath);

class NativeDropTarget : public IDropTarget {
private:
    LONG m_refCount;
    std::atomic<DropCallback> m_callback;
    bool m_canDrop;

public:
    explicit NativeDropTarget(DropCallback cb)
        : m_refCount(1), m_callback(cb), m_canDrop(false) {}
    virtual ~NativeDropTarget() {}

    void Detach() {
        m_callback.store(nullptr, std::memory_order_release);
    }

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IDropTarget) {
            *ppv = static_cast<IDropTarget*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }

    ULONG STDMETHODCALLTYPE AddRef() override {
        return static_cast<ULONG>(InterlockedIncrement(&m_refCount));
    }

    ULONG STDMETHODCALLTYPE Release() override {
        const LONG c = InterlockedDecrement(&m_refCount);
        if (c == 0) {
            delete this;
        }
        return static_cast<ULONG>(c);
    }

    HRESULT STDMETHODCALLTYPE DragEnter(IDataObject* pDataObj, DWORD grfKeyState, POINTL pt, DWORD* pdwEffect) override {
        (void)grfKeyState;
        (void)pt;
        m_canDrop = false;
        if (!pDataObj || !pdwEffect) return E_INVALIDARG;

        if (!m_callback.load(std::memory_order_acquire)) {
            *pdwEffect = DROPEFFECT_NONE;
            return S_OK;
        }

        FORMATETC fmt = { CF_HDROP, nullptr, DVASPECT_CONTENT, -1, TYMED_HGLOBAL };
        if (pDataObj->QueryGetData(&fmt) == S_OK) {
            m_canDrop = true;
            *pdwEffect = DROPEFFECT_COPY;
        } else {
            *pdwEffect = DROPEFFECT_NONE;
        }
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE DragOver(DWORD grfKeyState, POINTL pt, DWORD* pdwEffect) override {
        (void)grfKeyState;
        (void)pt;
        if (!pdwEffect) return E_INVALIDARG;
        const bool active = m_canDrop && (m_callback.load(std::memory_order_acquire) != nullptr);
        *pdwEffect = active ? DROPEFFECT_COPY : DROPEFFECT_NONE;
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE DragLeave() override {
        m_canDrop = false;
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE Drop(IDataObject* pDataObj, DWORD grfKeyState, POINTL pt, DWORD* pdwEffect) override {
        (void)grfKeyState;
        (void)pt;
        m_canDrop = false;
        if (!pdwEffect) return E_INVALIDARG;
        *pdwEffect = DROPEFFECT_NONE;
        if (!pDataObj) return E_INVALIDARG;

        DropCallback cb = m_callback.load(std::memory_order_acquire);
        if (!cb) return S_OK;

        FORMATETC fmt = { CF_HDROP, nullptr, DVASPECT_CONTENT, -1, TYMED_HGLOBAL };
        STGMEDIUM medium{};
        if (FAILED(pDataObj->GetData(&fmt, &medium))) return S_OK;

        bool delivered = false;
        if (medium.tymed == TYMED_HGLOBAL && medium.hGlobal != nullptr) {
            HDROP hDrop = static_cast<HDROP>(medium.hGlobal);
            const UINT fileCount = DragQueryFileW(hDrop, 0xFFFFFFFFu, nullptr, 0);
            for (UINT i = 0; i < fileCount; ++i) {
                cb = m_callback.load(std::memory_order_acquire);
                if (!cb) break;
                const UINT len = DragQueryFileW(hDrop, i, nullptr, 0);
                if (len == 0) continue;
                std::vector<wchar_t> pathBuf(static_cast<size_t>(len) + 1u);
                if (DragQueryFileW(hDrop, i, pathBuf.data(), len + 1u) == 0) continue;
                try {
                    cb(pathBuf.data());
                    delivered = true;
                } catch (...) {
                }
            }
        }
        ReleaseStgMedium(&medium);
        if (delivered) {
            *pdwEffect = DROPEFFECT_COPY;
        }
        return S_OK;
    }
};

static std::mutex g_dropMutex;
static NativeDropTarget* g_activeTarget = nullptr;
static HWND g_registeredHwnd = nullptr;
static DWORD g_oleThreadId = 0;

static bool ensure_ole_on_current_thread() {
    const DWORD tid = GetCurrentThreadId();
    if (g_oleThreadId == tid) return true;
    const HRESULT hr = OleInitialize(nullptr);
    if (FAILED(hr)) return false;
    g_oleThreadId = tid;
    return true;
}

static void release_ole_if_same_thread() {
    if (g_oleThreadId == 0) return;
    if (g_oleThreadId == GetCurrentThreadId()) {
        OleUninitialize();
        g_oleThreadId = 0;
    }
}

static HRESULT register_drop_on_hwnd(HWND hwnd, IDropTarget* target) {
    if (!hwnd || !IsWindow(hwnd) || !target) return E_INVALIDARG;
    HRESULT hr = RegisterDragDrop(hwnd, target);
    if (hr == DRAGDROP_E_ALREADYREGISTERED) {
        RevokeDragDrop(hwnd);
        hr = RegisterDragDrop(hwnd, target);
    }
    return hr;
}

static BOOL CALLBACK EnumRegisterChildDropTarget(HWND hwndChild, LPARAM lParam) {
    if (hwndChild && lParam) {
        register_drop_on_hwnd(hwndChild, reinterpret_cast<IDropTarget*>(lParam));
    }
    return TRUE;
}

static BOOL CALLBACK EnumRevokeChildDropTarget(HWND hwndChild, LPARAM lParam) {
    (void)lParam;
    if (hwndChild && IsWindow(hwndChild)) {
        RevokeDragDrop(hwndChild);
    }
    return TRUE;
}

static void revoke_tree(HWND hwnd) {
    if (!hwnd || !IsWindow(hwnd)) return;
    RevokeDragDrop(hwnd);
    EnumChildWindows(hwnd, EnumRevokeChildDropTarget, 0);
    DragAcceptFiles(hwnd, FALSE);
}

extern "C" {

__declspec(dllexport) bool RegisterNativeDrop(HWND hwnd, DropCallback cb) {
    if (!hwnd || !IsWindow(hwnd) || !cb) return false;

    NativeDropTarget* oldTarget = nullptr;
    HWND oldHwnd = nullptr;
    NativeDropTarget* newTarget = nullptr;

    {
        std::lock_guard<std::mutex> lock(g_dropMutex);
        if (!ensure_ole_on_current_thread()) return false;

        oldTarget = g_activeTarget;
        oldHwnd = g_registeredHwnd;
        if (oldTarget) {
            oldTarget->Detach();
            g_activeTarget = nullptr;
            g_registeredHwnd = nullptr;
        }

        newTarget = new NativeDropTarget(cb);
        g_activeTarget = newTarget;
        g_registeredHwnd = hwnd;
        newTarget->AddRef(); // Local ref while registering outside the lock
    }

    if (oldHwnd && oldHwnd != hwnd) {
        revoke_tree(oldHwnd);
    }
    if (oldTarget) {
        revoke_tree(hwnd);
        oldTarget->Release();
    }

    const HRESULT hr = register_drop_on_hwnd(hwnd, newTarget);
    if (SUCCEEDED(hr)) {
        DragAcceptFiles(hwnd, TRUE);
        EnumChildWindows(hwnd, EnumRegisterChildDropTarget, reinterpret_cast<LPARAM>(newTarget));
        newTarget->Release();
        return true;
    }

    // Registration failed: roll back state so g_activeTarget doesn't linger.
    newTarget->Detach();
    {
        std::lock_guard<std::mutex> lock(g_dropMutex);
        if (g_activeTarget == newTarget) {
            g_activeTarget->Release();
            g_activeTarget = nullptr;
            g_registeredHwnd = nullptr;
        }
    }
    newTarget->Release();
    return false;
}

__declspec(dllexport) bool HookChildWindows(HWND hwnd) {
    if (!hwnd || !IsWindow(hwnd)) return false;

    NativeDropTarget* target = nullptr;
    {
        std::lock_guard<std::mutex> lock(g_dropMutex);
        if (!g_activeTarget) return false;
        target = g_activeTarget;
        target->AddRef();
    }

    EnumChildWindows(hwnd, EnumRegisterChildDropTarget, reinterpret_cast<LPARAM>(target));
    target->Release();
    return true;
}

__declspec(dllexport) bool UnregisterNativeDrop(HWND hwnd) {
    if (!hwnd) return false;

    NativeDropTarget* oldTarget = nullptr;
    HWND oldHwnd = nullptr;
    {
        std::lock_guard<std::mutex> lock(g_dropMutex);
        oldTarget = g_activeTarget;
        oldHwnd = g_registeredHwnd;
        if (oldTarget) {
            oldTarget->Detach();
            g_activeTarget = nullptr;
            g_registeredHwnd = nullptr;
        }
    }

    revoke_tree(hwnd);
    if (oldHwnd && oldHwnd != hwnd) {
        revoke_tree(oldHwnd);
    }

    if (oldTarget) {
        oldTarget->Release();
    }

    {
        std::lock_guard<std::mutex> lock(g_dropMutex);
        if (!g_activeTarget) {
            release_ole_if_same_thread();
        }
    }
    return true;
}

}
