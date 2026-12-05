"""Read Windows integrity levels without changing process or file permissions."""

import ctypes
import os
from ctypes import wintypes


MEDIUM_INTEGRITY = 0x2000


if os.name == "nt":
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _security = ctypes.WinDLL("advapi32", use_last_error=True)

    def _bind(library, name, result, *arguments):
        function = getattr(library, name)
        function.restype = result
        function.argtypes = arguments
        return function

    _handle = wintypes.HANDLE
    _dword = wintypes.DWORD
    _pointer = ctypes.c_void_p
    _ptr = ctypes.POINTER
    _current_process = _bind(_kernel, "GetCurrentProcess", _handle)
    _close_handle = _bind(_kernel, "CloseHandle", wintypes.BOOL, _handle)
    _free = _bind(_kernel, "LocalFree", _pointer, _pointer)
    _open_token = _bind(_security, "OpenProcessToken", wintypes.BOOL, _handle, _dword, _ptr(_handle))
    _get_token_info = _bind(
        _security, "GetTokenInformation", wintypes.BOOL, _handle, ctypes.c_int, _pointer, _dword, _ptr(_dword),
    )
    _sid_count = _bind(_security, "GetSidSubAuthorityCount", _ptr(ctypes.c_ubyte), _pointer)
    _sid_value = _bind(_security, "GetSidSubAuthority", _ptr(_dword), _pointer, _dword)
    _file_security = _bind(
        _security, "GetNamedSecurityInfoW", _dword, wintypes.LPCWSTR, _dword, _dword,
        _pointer, _pointer, _pointer, _ptr(_pointer), _ptr(_pointer),
    )
    _get_ace = _bind(_security, "GetAce", wintypes.BOOL, _pointer, _dword, _ptr(_pointer))


def _sid_level(sid):
    return _sid_value(sid, _sid_count(sid)[0] - 1)[0]


def current_integrity_level():
    if os.name != "nt":
        return None
    token = wintypes.HANDLE()
    if not _open_token(_current_process(), 0x8, ctypes.byref(token)):
        return None
    try:
        size = wintypes.DWORD()
        # TokenIntegrityLevel returns a TOKEN_MANDATORY_LABEL beginning with a SID pointer.
        _get_token_info(token, 25, None, 0, ctypes.byref(size))
        if not size.value:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if not _get_token_info(token, 25, buffer, size, ctypes.byref(size)):
            return None
        return _sid_level(ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0])
    finally:
        _close_handle(token)


def file_integrity_level(path):
    if os.name != "nt":
        return None
    acl, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
    # SE_FILE_OBJECT, LABEL_SECURITY_INFORMATION. No access-control changes.
    if _file_security(os.fspath(path), 1, 0x10, None, None, None, ctypes.byref(acl), ctypes.byref(descriptor)):
        return None
    try:
        if acl:
            ace_count = ctypes.c_ushort.from_address(acl.value + 4).value
            for index in range(ace_count):
                ace = ctypes.c_void_p()
                if _get_ace(acl, index, ctypes.byref(ace)) and ctypes.c_ubyte.from_address(ace.value).value == 0x11:
                    return _sid_level(ace.value + 8)
        return MEDIUM_INTEGRITY
    finally:
        _free(descriptor)


def yatori_integrity_error(entry_path):
    current = current_integrity_level()
    if current is not None and current < MEDIUM_INTEGRITY:
        return "启动器正以低完整性运行，请从资源管理器启动普通用户权限下的启动器。"
    executable = file_integrity_level(entry_path)
    if executable is not None and executable < MEDIUM_INTEGRITY:
        return "Yatori 核心文件带有低完整性标记，请将已校验的核心安装到工作区外的普通目录。"
    return None
