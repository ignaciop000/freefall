"""Who could change a program file on Windows: the counterpart of the POSIX
owner and mode check in providers/chatgpt.py.

Reads the file's owner and access list (ACL) with ctypes. Anything unreadable
or unknown counts as untrusted (fail closed). Adapted from the live bar by
aalbaydhani (public #2767).
"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

SYSTEM = "S-1-5-18"
OWNER_RIGHTS = "S-1-3-4"  # whoever owns the file; the owner is checked first
ADMINISTRATORS = "S-1-5-32-544"
TRUSTED_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"

# Any of these lets the holder alter or replace the file or folder: write data /
# add file, append / add folder, write extended attributes, delete child, write
# attributes, delete, change permissions, take ownership, generic all / write.
WRITE_RIGHTS = 0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000

_ALLOW_TYPES = {0x0, 0x9}  # allowed, allowed with a condition
_DENY_TYPES = {0x1, 0x6, 0xA, 0xC}
_INHERIT_ONLY = 0x08
_DRIVE_FIXED = 3

if sys.platform == "win32":
    from ctypes import wintypes

    _PTR = ctypes.c_void_p
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.LocalFree.argtypes = [_PTR]
    _k32.LocalFree.restype = _PTR
    _k32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    _k32.GetDriveTypeW.restype = wintypes.UINT
    _adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        _PTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _adv.ConvertSidToStringSidW.argtypes = [_PTR, ctypes.POINTER(_PTR)]
    _adv.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD] + [ctypes.POINTER(_PTR)] * 5
    _adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _adv.GetAce.argtypes = [_PTR, wintypes.DWORD, ctypes.POINTER(_PTR)]

    class _ACL(ctypes.Structure):
        _fields_ = [
            ("AclRevision", ctypes.c_ubyte),
            ("Sbz1", ctypes.c_ubyte),
            ("AclSize", wintypes.WORD),
            ("AceCount", wintypes.WORD),
            ("Sbz2", wintypes.WORD),
        ]

    class _ACE(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", wintypes.WORD),
            ("Mask", wintypes.DWORD),
            ("SidStart", wintypes.DWORD),
        ]

    def _sid_text(sid) -> str:
        out = _PTR()
        if not _adv.ConvertSidToStringSidW(sid, ctypes.byref(out)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.wstring_at(out.value)
        finally:
            _k32.LocalFree(out)

    def current_user_sid() -> str:
        token = wintypes.HANDLE()
        if not _adv.OpenProcessToken(_k32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            size = wintypes.DWORD()
            _adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser
            buf = ctypes.create_string_buffer(size.value)
            if not _adv.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            return _sid_text(_PTR.from_buffer(buf))  # TOKEN_USER starts with the SID pointer
        finally:
            _k32.CloseHandle(token)

    def _on_local_disk(path: Path) -> bool:
        """A share's access list is written in the other computer's accounts."""
        drive = os.path.splitdrive(os.path.realpath(path))[0]
        return len(drive) == 2 and _k32.GetDriveTypeW(drive + "\\") == _DRIVE_FIXED

    def trust_problem(path: str | Path) -> str | None:
        """Why someone other than this user, Windows or an administrator could
        change `path`, or None when nobody else can."""
        if not _on_local_disk(Path(path)):
            return "it is not on a disk of this computer"
        owner, dacl, descriptor = _PTR(), _PTR(), _PTR()
        rc = _adv.GetNamedSecurityInfoW(  # SE_FILE_OBJECT, OWNER | DACL
            str(path), 1, 0x1 | 0x4, ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(descriptor)
        )
        if rc:
            return f"its permissions cannot be read (error {rc})"
        try:
            trusted = {current_user_sid(), SYSTEM, ADMINISTRATORS, TRUSTED_INSTALLER}
            if not owner.value:
                return "it has no owner"
            if (who := _sid_text(owner)) not in trusted:
                return f"it is owned by {who}"
            if not dacl.value:
                return "it has no access list, so everyone can change it"
            for i in range(_ACL.from_address(dacl.value).AceCount):
                entry = _PTR()
                if not _adv.GetAce(dacl, i, ctypes.byref(entry)):
                    return "its access list cannot be read"
                ace = _ACE.from_address(entry.value)
                if ace.AceType in _DENY_TYPES or ace.AceFlags & _INHERIT_ONLY:
                    continue
                if ace.AceType not in _ALLOW_TYPES:
                    return f"its access list has an entry of unknown type {ace.AceType}"
                who = _sid_text(_PTR(entry.value + _ACE.SidStart.offset))
                if ace.Mask & WRITE_RIGHTS and who not in trusted | {OWNER_RIGHTS}:
                    return f"{who} can change it"
            return None
        except OSError as exc:
            return f"its permissions cannot be checked ({exc})"
        finally:
            _k32.LocalFree(descriptor)
