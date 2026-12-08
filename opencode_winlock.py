"""Windows sharing-aware rename and read-only Restart Manager diagnostics."""
import ctypes as c
from ctypes import wintypes as w
from pathlib import Path


def file_change_time(path: Path) -> int:
    """NT ChangeTime (not CreationTime); zero means use full SHA-256."""
    import msvcrt

    class Basic(c.Structure):
        _fields_ = [(name, c.c_longlong) for name in ("created", "access", "write", "change")] + [
            ("attributes", w.DWORD)]
    kernel = c.WinDLL("kernel32.dll", use_last_error=True)
    query = kernel.GetFileInformationByHandleEx
    query.argtypes, query.restype = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD], w.BOOL
    info = Basic()
    with path.open("rb") as stream:
        ok = query(msvcrt.get_osfhandle(stream.fileno()), 0, c.byref(info), c.sizeof(info))
    return info.change if ok else 0


def replace_open_file(stage: Path, path: Path) -> None:
    """Rename a staged file over the old name without first removing that name."""
    name = str(path.absolute()).encode("utf-16-le")

    class Rename(c.Structure):
        _fields_ = [("flags", w.DWORD), ("root", w.HANDLE), ("length", w.DWORD),
                    ("filename", c.c_ubyte * (len(name) + 2))]

    k = c.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
    k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    k.CreateFileW.restype = w.HANDLE
    k.SetFileInformationByHandle.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
    k.SetFileInformationByHandle.restype = w.BOOL
    k.CloseHandle.argtypes, k.CloseHandle.restype = [w.HANDLE], w.BOOL
    # DELETE access, share read/write/delete, OPEN_EXISTING. Open only our staged file.
    handle = k.CreateFileW(str(stage), 0x10000, 7, None, 3, 0, None)
    if handle == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        info = Rename()
        info.flags, info.length = 3, len(name)  # REPLACE_IF_EXISTS | POSIX_SEMANTICS
        info.filename[:len(name)] = name
        if not k.SetFileInformationByHandle(handle, 22, c.byref(info), c.sizeof(info)):  # FileRenameInfoEx
            raise c.WinError(c.get_last_error())
    finally:
        k.CloseHandle(handle)


def file_users(path: Path) -> list[tuple[int, str]]:
    class Process(c.Structure):
        _fields_ = [("pid", w.DWORD), ("started", w.FILETIME)]

    class Info(c.Structure):
        _fields_ = [("process", Process), ("app", w.WCHAR * 256), ("service", w.WCHAR * 64),
                    ("kind", c.c_int), ("status", w.ULONG), ("session", w.DWORD), ("restartable", w.BOOL)]

    # LOAD_LIBRARY_SEARCH_SYSTEM32: never load a DLL from the current project.
    dll = c.WinDLL("Rstrtmgr.dll", winmode=0x800)
    ptr = c.POINTER
    for name, args in [
        ("RmStartSession", [ptr(w.DWORD), w.DWORD, w.LPWSTR]),
        ("RmRegisterResources", [w.DWORD, w.UINT, ptr(w.LPCWSTR), w.UINT, ptr(Process), w.UINT, ptr(w.LPCWSTR)]),
        ("RmGetList", [w.DWORD, ptr(w.UINT), ptr(w.UINT), ptr(Info), ptr(w.DWORD)]),
        ("RmEndSession", [w.DWORD]),
    ]:
        func = getattr(dll, name)
        func.argtypes, func.restype = args, w.DWORD

    def check(code):
        if code:
            raise c.WinError(code)

    session = w.DWORD()
    check(dll.RmStartSession(c.byref(session), 0, c.create_unicode_buffer(33)))
    try:
        check(dll.RmRegisterResources(session, 1, (w.LPCWSTR * 1)(str(path.absolute())), 0, None, 0, None))
        capacity = 0
        for _ in range(5):
            needed, count, reasons = w.UINT(), w.UINT(capacity), w.DWORD()
            items = (Info * capacity)() if capacity else None
            result = dll.RmGetList(session, c.byref(needed), c.byref(count), items, c.byref(reasons))
            if result == 234 and 0 < needed.value <= 4096:  # ERROR_MORE_DATA; live list may grow
                capacity = needed.value
                continue
            check(result)
            return [(item.process.pid, "".join(ch for ch in item.app if ch.isprintable()))
                    for item in (items or ())[:count.value]]
        raise OSError("список процессов меняется")
    finally:
        dll.RmEndSession(session)


def explain_guard_file_error(path: Path, exc: OSError) -> str:
    code = getattr(exc, "winerror", None)
    detail = f"guard не установлен по пути {path}: {exc}"
    if code in (740, 1314):  # ERROR_ELEVATION_REQUIRED, ERROR_PRIVILEGE_NOT_HELD
        return detail + ". Windows сообщает о нехватке привилегий. Проверьте права на этот путь в консоли администратора, затем повторите update от обычного пользователя."
    if code not in (5, 32, 33, 1224):
        return detail
    try:
        users = file_users(path)
    except OSError as diagnostic:
        users = []
        detail += f"; Restart Manager недоступен: {diagnostic}"
    if users:
        detail += "; файл используют: " + ", ".join(f"{name or 'процесс'} (PID {pid})" for pid, name in users)
        return detail + ". Сохраните работу, закройте указанные приложения и повторите toolchainctl update --apply."
    detail += "; процесс, удерживающий файл, не определён"
    if code == 5:
        return detail + ". Проверьте права на файл и каталог; для исправления прав может понадобиться консоль администратора. Затем повторите update от обычного пользователя."
    return detail + ". Закройте использующие файл приложения и повторите toolchainctl update --apply."
