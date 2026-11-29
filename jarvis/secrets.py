"""Secret storage in Windows Credential Manager (per-user, DPAPI-protected). No plaintext files."""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2


class _CREDENTIAL(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


_adv = ctypes.WinDLL("advapi32", use_last_error=True)
_adv.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIAL), wintypes.DWORD]
_adv.CredWriteW.restype = wintypes.BOOL
_adv.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           ctypes.POINTER(ctypes.POINTER(_CREDENTIAL))]
_adv.CredReadW.restype = wintypes.BOOL
_adv.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
_adv.CredDeleteW.restype = wintypes.BOOL
_adv.CredFree.argtypes = [ctypes.c_void_p]


def _target(name: str) -> str:
    return f"{os.environ.get('JARVIS_SECRET_NS', 'JARVIS')}/{name}"


def set_secret(name: str, value: str) -> None:
    blob = value.encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = _CREDENTIAL()
    cred.Type = _CRED_TYPE_GENERIC
    cred.TargetName = _target(name)
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = "jarvis"
    if not _adv.CredWriteW(ctypes.byref(cred), 0):
        raise OSError(ctypes.get_last_error(), "CredWriteW failed")


def get_secret(name: str) -> str | None:
    ptr = ctypes.POINTER(_CREDENTIAL)()
    if not _adv.CredReadW(_target(name), _CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
        return None
    try:
        c = ptr.contents
        return ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-16-le")
    finally:
        _adv.CredFree(ptr)


def delete_secret(name: str) -> bool:
    return bool(_adv.CredDeleteW(_target(name), _CRED_TYPE_GENERIC, 0))


def has_secret(name: str) -> bool:
    return get_secret(name) is not None
