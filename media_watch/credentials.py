"""Optional per-user provider configuration, never returned to an MCP client."""
from getpass import getpass
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import NamedTemporaryFile

from .capabilities import KEYS
from .onboarding import SetupError
from .platform_compat import WINDOWS, plain_directory

FILE = "provider-credentials.json"
ALLOWED = {key for names in KEYS.values() for key in names}
MAX_BYTES = 64 * 1024


def _crypt(data, protect):
    import ctypes as C
    from ctypes import wintypes as W

    class Blob(C.Structure):
        _fields_=[("length",W.DWORD),("data",C.POINTER(C.c_ubyte))]

    crypt32=C.WinDLL("crypt32",use_last_error=True)
    local_free=C.WinDLL("kernel32").LocalFree
    local_free.argtypes,local_free.restype=[W.HLOCAL],W.HLOCAL
    fn=crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes=[C.POINTER(Blob),W.LPCWSTR if protect else C.POINTER(W.LPWSTR),C.c_void_p,
                 C.c_void_p,C.c_void_p,W.DWORD,C.POINTER(Blob)]
    fn.restype=W.BOOL
    raw=(C.c_ubyte*len(data)).from_buffer_copy(data)
    src,dest=Blob(len(data),raw),Blob()
    if not fn(C.byref(src),None,None,None,None,1,C.byref(dest)): # UI forbidden
        raise OSError("provider credential encryption unavailable")
    try:
        return C.string_at(dest.data,dest.length)
    finally:
        local_free(C.cast(dest.data,W.HLOCAL))


def _path(layout):
    return layout.root / (FILE+".dpapi" if WINDOWS else FILE)


def load(layout):
    path=_path(layout)
    if not path.exists() and not path.is_symlink():
        return {}
    try:
        if not plain_directory(layout.root):
            raise OSError()
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info,"st_file_attributes",0)&stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError()
        if not WINDOWS and (info.st_mode&0o077 or info.st_uid!=os.getuid()):
            raise OSError()
        with path.open("rb") as f:
            raw=f.read(MAX_BYTES+1)
        if len(raw)>MAX_BYTES:
            raise OSError()
        if WINDOWS:
            raw=_crypt(raw,False)
        values=json.loads(raw)
        if not isinstance(values,dict) or any(k not in ALLOWED or not isinstance(v,str) or not 0<len(v)<=4096
                                               or any(ord(c)<32 for c in v) for k,v in values.items()):
            raise ValueError()
        return values
    except (OSError,ValueError):
        raise SetupError("provider_credential_store_unavailable","check_permissions_or_reenter_keys_as_the_original_user") from None


def inject(layout):
    for key,value in load(layout).items():
        if not os.environ.get(key,"").strip():
            os.environ[key]=value


def configure(layout,provider,action):
    from .platform_compat import open_append_private, flock, LOCK_EX, LOCK_NB
    layout.root.mkdir(parents=True,exist_ok=True,mode=0o700)
    supplied={}
    if action=="set":
        if not sys.stdin.isatty():
            raise SetupError("interactive_terminal_required","open_a_local_terminal_or_set_provider_environment_variables")
        for key in KEYS[provider]:
            value=getpass(key+": ").strip()
            if not value or len(value)>4096 or any(ord(c)<32 for c in value):
                raise SetupError("invalid_credential_input","enter_the_value_in_the_local_terminal")
            supplied[key]=value
    with os.fdopen(open_append_private(layout.root/".credentials.lock"),"ab") as lock:
        try:
            flock(lock,LOCK_EX|LOCK_NB)
        except BlockingIOError:
            raise SetupError("credentials_busy","retry_after_the_other_configuration_operation") from None
        values=load(layout)
        for key in KEYS[provider]:
            values.pop(key,None)
        values.update(supplied)
        payload=json.dumps(values).encode()
        if WINDOWS:
            payload=_crypt(payload,True)
        path=_path(layout)
        temp=None
        try:
            with NamedTemporaryFile(dir=path.parent,delete=False) as f:
                temp=Path(f.name)
                f.write(payload)
            temp.replace(path)
        finally:
            if temp:
                temp.unlink(missing_ok=True)
    return {"status":"ok","provider":provider,"action":action,
            "next_action":"restart_the_mcp_server_then_run_doctor_to_validate"}
