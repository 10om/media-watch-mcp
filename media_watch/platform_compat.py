"""Cross-process leases and isolated collector lifecycle."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import signal
import stat
import subprocess
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WINDOWS = os.name == "nt"
LOCK_SH, LOCK_EX, LOCK_NB = 1, 2, 4
ZONES = ("America/Los_Angeles", "Asia/Shanghai")

if not WINDOWS:
    import fcntl as _fcntl
else:
    import ctypes as C
    from ctypes import wintypes as W
    import msvcrt

    kernel = C.WinDLL("kernel32", use_last_error=True)

    def _api(dll, name, result, *args):
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = args, result
        return fn

    class _Overlapped(C.Structure):
        _fields_ = [("internal", C.c_size_t), ("internal_high", C.c_size_t),
                    ("offset", W.DWORD), ("offset_high", W.DWORD), ("event", W.HANDLE)]

    class _JobLimits(C.Structure):
        _fields_ = [("process_time", C.c_int64), ("job_time", C.c_int64), ("flags", W.DWORD),
                    ("min_working_set", C.c_size_t), ("max_working_set", C.c_size_t),
                    ("active_process_limit", W.DWORD), ("affinity", C.c_size_t),
                    ("priority_class", W.DWORD), ("scheduling_class", W.DWORD)]

    class _JobExtended(C.Structure):
        _fields_ = [("basic", _JobLimits), ("io", C.c_uint64 * 6),
                    ("process_memory", C.c_size_t), ("job_memory", C.c_size_t),
                    ("peak_process_memory", C.c_size_t), ("peak_job_memory", C.c_size_t)]

    _lock_file = _api(kernel, "LockFileEx", W.BOOL, W.HANDLE, W.DWORD, W.DWORD,
                      W.DWORD, W.DWORD, C.POINTER(_Overlapped))
    _create_job = _api(kernel, "CreateJobObjectW", W.HANDLE, C.c_void_p, W.LPCWSTR)
    _set_job = _api(kernel, "SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
    _assign_job = _api(kernel, "AssignProcessToJobObject", W.BOOL, W.HANDLE, W.HANDLE)
    _close_handle = _api(kernel, "CloseHandle", W.BOOL, W.HANDLE)
    _open_file = _api(kernel, "CreateFileW", W.HANDLE, W.LPCWSTR, W.DWORD, W.DWORD,
                      C.c_void_p, W.DWORD, W.DWORD, W.HANDLE)
    _file_info = _api(kernel, "GetFileInformationByHandleEx", W.BOOL, W.HANDLE,
                      C.c_int, C.c_void_p, W.DWORD)
    _session_id = _api(kernel, "ProcessIdToSessionId", W.BOOL, W.DWORD, C.POINTER(W.DWORD))
    user = C.WinDLL("user32", use_last_error=True)
    _window_station = _api(user, "GetProcessWindowStation", W.HANDLE)
    _user_object_info = _api(user, "GetUserObjectInformationW", W.BOOL, W.HANDLE, C.c_int,
                            C.c_void_p, W.DWORD, C.POINTER(W.DWORD))
    _get_username = _api(C.WinDLL("advapi32", use_last_error=True), "GetUserNameW", W.BOOL,
                         W.LPWSTR, C.POINTER(W.DWORD))

    class _UserObjectFlags(C.Structure):
        _fields_ = [("inherited", W.BOOL), ("reserved", W.BOOL), ("flags", W.DWORD)]


def missing_timezones():
    missing = []
    for name in ZONES:
        try:
            ZoneInfo(name)
        except ZoneInfoNotFoundError:
            missing.append(name)
    return missing


def desktop_available():
    """A desktop candidate, not a promise that a browser starts or login works."""
    if WINDOWS:
        session = W.DWORD()
        if not _session_id(os.getpid(), C.byref(session)) or not session.value:
            return False
        station = _window_station()
        if not station:
            return False
        # A visible window station can host an interactive window without
        # asking for access to whichever desktop currently receives input.
        info = _UserObjectFlags()
        needed = W.DWORD()
        return bool(_user_object_info(station, 1, C.byref(info), C.sizeof(info), C.byref(needed))
                    and info.flags & 1)  # UOI_FLAGS, WSF_VISIBLE
    if os.sys.platform == "darwin":
        try:
            return Path("/dev/console").stat().st_uid == os.getuid()
        except OSError:
            return False
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def flock(file, mode, *, offset=1 << 20):
    fd = file if isinstance(file, int) else file.fileno()
    if not WINDOWS:
        flags = _fcntl.LOCK_EX if mode & LOCK_EX else _fcntl.LOCK_SH
        return _fcntl.flock(fd, flags | (_fcntl.LOCK_NB if mode & LOCK_NB else 0))
    ov = _Overlapped()
    ov.offset, ov.offset_high = offset & 0xffffffff, offset >> 32
    flags = (2 if mode & LOCK_EX else 0) | (1 if mode & LOCK_NB else 0)
    if not _lock_file(msvcrt.get_osfhandle(fd), flags, 0, 1, 0, C.byref(ov)):
        error = C.get_last_error()
        if error == 33 and mode & LOCK_NB:  # ERROR_LOCK_VIOLATION
            raise BlockingIOError(11, "file lease busy")
        raise C.WinError(error)


def plain_directory(path, info=None):
    info = info or path.lstat()
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def owned_private_directory(path, info):
    return plain_directory(path, info) and (
        WINDOWS or (info.st_uid == os.getuid() and not info.st_mode & 0o077))


def open_append_private(path):
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    if not WINDOWS:
        return os.open(path, flags | os.O_NOFOLLOW, 0o600)
    # Reject reparse points on the opened object, with no check/open race.
    handle = _open_file(str(path), 0x80000000 | 0x40000000, 3, None, 4, 0x00200000, None)
    if handle == C.c_void_p(-1).value:
        raise C.WinError(C.get_last_error())
    try:
        attrs = (W.DWORD * 2)()
        if not _file_info(handle, 9, C.byref(attrs), C.sizeof(attrs)):
            raise C.WinError(C.get_last_error())
        if attrs[0] & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY):
            raise OSError("not a regular local file")
        return msvcrt.open_osfhandle(handle, os.O_APPEND | os.O_BINARY)
    except BaseException:
        _close_handle(handle)
        raise


@contextmanager
def export_lease(path):
    path = Path(path)
    if WINDOWS:
        if not plain_directory(path):
            raise OSError("export directory is not local")
        # A stable file outside the export lets NTFS delete the export while leased.
        offset = (1 << 20) + int.from_bytes(hashlib.sha256(os.fsencode(path.name)).digest()[:7], "big")
        with os.fdopen(open_append_private(path.parent / "mc-export-leases.lock"), "ab") as lock:
            flock(lock, LOCK_EX | LOCK_NB, offset=offset)
            yield ()
    else:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            flock(fd, LOCK_EX | LOCK_NB)
            yield (fd,)
        finally:
            os.close(fd)


def collector_environment():
    names = ["HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH",
             "SSL_CERT_FILE", "SSL_CERT_DIR", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY",
             "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"]
    if WINDOWS:
        names += ["SYSTEMROOT", "WINDIR", "COMSPEC", "USERPROFILE", "HOMEDRIVE",
                  "HOMEPATH", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
                  "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "USERNAME", "USERDOMAIN",
                  "PATHEXT", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "OS"]
    env = {key: os.environ[key] for key in names if key in os.environ}
    if WINDOWS:
        if not env.get("PATHEXT"):
            env["PATHEXT"] = ".COM;.EXE;.BAT;.CMD"
        if not env.get("USERNAME"):
            buffer = C.create_unicode_buffer(257)
            size = W.DWORD(len(buffer))
            if _get_username(buffer, C.byref(size)):
                env["USERNAME"] = buffer.value
    return env


def launch_collector(args, *, cwd, env, leases):
    opts = dict(cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if not WINDOWS:
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, start_new_session=True,
                                pass_fds=leases, **opts)
    job = _create_job(None, None)
    if not job:
        raise C.WinError(C.get_last_error())
    proc = None
    try:
        limits = _JobExtended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _set_job(job, 9, C.byref(limits), C.sizeof(limits)):
            raise C.WinError(C.get_last_error())
        # Gate the child before any browser/helper can spawn outside its Job.
        args = [*args[:2], "import sys\nif sys.stdin.buffer.read(1) != b'1': sys.exit(91)\n" + args[2], *args[3:]]
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, **opts)
        if not _assign_job(job, int(proc._handle)):
            raise C.WinError(C.get_last_error())
        proc.stdin.write(b"1")
        proc.stdin.close()
        proc._media_watch_job = job
        return proc
    except BaseException:
        _close_handle(job)
        if proc is not None:
            try:
                proc.kill()
            finally:
                proc.wait()
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                proc.stderr.close()
        raise


def terminate_group(proc):
    if WINDOWS:
        job = proc._media_watch_job
        proc._media_watch_job = None
        if job:
            _close_handle(job)
        proc.wait(timeout=5)
        return
    def kill_remaining():
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin can return EPERM for an already dead (zombie-only)
            # process group while the system reaper catches up.
            listing=subprocess.run(["/bin/ps","-ax","-o","pgid=,stat="],
                                   capture_output=True,text=True,timeout=2,check=True)
            if any(int(group)==proc.pid and not state.startswith("Z") for group,state in
                   (line.split() for line in listing.stdout.splitlines())):
                raise
    if proc.returncode is not None:
        kill_remaining()
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=3)
    except ProcessLookupError:
        proc.wait()
    except subprocess.TimeoutExpired:
        kill_remaining()
        proc.wait()
    finally:
        kill_remaining()
