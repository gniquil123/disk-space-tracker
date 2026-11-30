import ctypes
import os
import shutil
import stat
import struct
from pathlib import Path


INT64_MAX = (1 << 63) - 1


if os.name == "nt":
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class FileStandardInfo(ctypes.Structure):
        _fields_ = [("AllocationSize", ctypes.c_longlong), ("EndOfFile", ctypes.c_longlong),
                    ("NumberOfLinks", wintypes.DWORD), ("DeletePending", ctypes.c_ubyte),
                    ("Directory", ctypes.c_ubyte)]

    class FileIdInfo(ctypes.Structure):
        _fields_ = [("VolumeSerialNumber", ctypes.c_ulonglong),
                    ("FileId", ctypes.c_ubyte * 16)]

    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                    ctypes.c_void_p, wintypes.DWORD]
    kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetDriveTypeW.restype = wintypes.UINT
    kernel32.GetLogicalDrives.restype = wintypes.DWORD
    kernel32.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
                                             ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetCompressedFileSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetCompressedFileSizeW.restype = wintypes.DWORD

    class StreamInfo(ctypes.Structure):
        _fields_ = [("StreamSize", ctypes.c_longlong), ("StreamName", wintypes.WCHAR * 296)]

    kernel32.FindFirstStreamW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.FindFirstStreamW.restype = wintypes.HANDLE
    kernel32.FindNextStreamW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.FindNextStreamW.restype = wintypes.BOOL
    kernel32.FindClose.argtypes = [wintypes.HANDLE]


def native_path(path):
    value = os.path.abspath(os.fspath(path))
    if os.name == "nt" and not value.startswith("\\\\?\\"):
        return "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
    return value


def is_reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def normalize_root(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("请选择磁盘或填写本机文件夹的绝对路径。")
    value = value.strip().strip('"')
    if os.name == "nt" and (value.startswith("\\\\") or value.startswith("//")):
        raise ValueError("仅支持本机磁盘，不支持网络共享或设备路径。")
    if not os.path.isabs(value):
        raise ValueError("请填写绝对路径，例如 C:\\ 或 D:\\资料。")
    root = os.path.normpath(os.path.abspath(value))
    if os.name == "nt":
        volume = volume_root(root)
        if kernel32.GetDriveTypeW(volume) not in (2, 3):
            raise ValueError("仅支持本机固定磁盘和移动磁盘，不支持映射网络盘。")
    info = os.stat(native_path(root), follow_symlinks=False)
    if is_reparse(info):
        raise ValueError("扫描根目录不能是符号链接或目录联接，请选择真实目录。")
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("扫描路径必须是文件夹。")
    return root


def volume_root(path):
    if os.name != "nt":
        return os.path.abspath(path)
    buffer = ctypes.create_unicode_buffer(32768)
    if not kernel32.GetVolumePathNameW(native_path(path), buffer, len(buffer)):
        raise ctypes.WinError(ctypes.get_last_error())
    return buffer.value


def volume_key(path):
    if os.name != "nt":
        return str(os.stat(path).st_dev)
    serial = wintypes.DWORD()
    if not kernel32.GetVolumeInformationW(volume_root(path), None, 0, ctypes.byref(serial),
                                         None, None, None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return f"{serial.value:08x}"


def _stream_allocation(path, info):
    if os.name != "nt":
        blocks = getattr(info, "st_blocks", None)
        if blocks is None:
            return None, "文件系统未提供实际占用。"
        value = blocks * 512
        if 0 <= value <= INT64_MAX:
            return value, ""
        return None, "实际占用数值超出可记录范围。"
    attrs = getattr(info, "st_file_attributes", 0)
    if attrs & (0x800 | 0x200):
        high = wintypes.DWORD()
        ctypes.set_last_error(0)
        low = kernel32.GetCompressedFileSizeW(native_path(path), ctypes.byref(high))
        error = ctypes.get_last_error()
        if low == 0xFFFFFFFF and error:
            return None, f"无法读取压缩/稀疏文件占用：{ctypes.WinError(error)}"
        value = (high.value << 32) | low
        if value > INT64_MAX:
            return None, "实际占用数值超出可记录范围。"
        return value, ""
    handle = kernel32.CreateFileW(native_path(path), 0, 7, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        return None, f"无法读取实际占用：{ctypes.WinError(ctypes.get_last_error())}"
    try:
        result = FileStandardInfo()
        if not kernel32.GetFileInformationByHandleEx(handle, 1, ctypes.byref(result), ctypes.sizeof(result)):
            return None, f"无法读取实际占用：{ctypes.WinError(ctypes.get_last_error())}"
        if 0 <= result.AllocationSize <= INT64_MAX:
            return result.AllocationSize, ""
        return None, "实际占用数值超出可记录范围。"
    finally:
        kernel32.CloseHandle(handle)


def allocated_size(path, info, native=None):
    total, warning = (0, "") if stat.S_ISDIR(info.st_mode) else _stream_allocation(path, info)
    if os.name != "nt" or total is None:
        return total, warning
    native = native or native_path(path)
    stream = StreamInfo()
    handle = kernel32.FindFirstStreamW(native, 0, ctypes.byref(stream), 0)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error in (38, 50):
            return total, warning
        return None, f"无法枚举附加数据流：{ctypes.WinError(error)}"
    count = 0
    try:
        while True:
            if stream.StreamName != "::$DATA":
                stream_path = os.fspath(native) + stream.StreamName
                try:
                    stream_stat = os.stat(stream_path, follow_symlinks=False)
                    occupied, message = _stream_allocation(stream_path, stream_stat)
                except OSError as error:
                    return None, f"无法读取附加数据流：{error}"
                if occupied is None:
                    return None, message
                total += occupied
                count += 1
            if not kernel32.FindNextStreamW(handle, ctypes.byref(stream)):
                error = ctypes.get_last_error()
                if error != 38:
                    return None, f"附加数据流枚举不完整：{ctypes.WinError(error)}"
                break
    finally:
        kernel32.FindClose(handle)
    if total > INT64_MAX:
        return None, "实际占用数值超出可记录范围。"
    return total, f"含 {count} 个附加数据流，已计入实际占用。" if count else ""


def _handle_stream_allocation(handle):
    """一次句柄读取主数据流与全部分支流（含 ADS）的实际占用。"""
    size = 65536
    while True:
        buffer = ctypes.create_string_buffer(size)
        if kernel32.GetFileInformationByHandleEx(handle, 7, buffer, size):
            break
        error = ctypes.get_last_error()
        if error in (38, 50):
            return 0, ""
        if error == 234 and size < (1 << 20):
            size *= 2
            continue
        return None, f"无法读取实际占用：{ctypes.WinError(error)}"
    offset = total = count = 0
    while True:
        next_offset, name_length = struct.unpack_from("<II", buffer, offset)
        _stream_size, allocation = struct.unpack_from("<qq", buffer, offset + 8)
        if allocation < 0:
            return None, "实际占用数值超出可记录范围。"
        total += allocation
        if total > INT64_MAX:
            return None, "实际占用数值超出可记录范围。"
        if name_length:
            name = buffer.raw[offset + 24:offset + 24 + name_length].decode("utf-16-le", "replace")
            if name != "::$DATA":
                count += 1
        if not next_offset:
            break
        offset += next_offset
        if offset <= 0 or offset >= size:
            return None, "附加数据流枚举不完整。"
    return total, f"含 {count} 个附加数据流，已计入实际占用。" if count else ""


def _fallback_file_key(info):
    if getattr(info, "st_nlink", 0) > 1 and getattr(info, "st_ino", 0):
        return f"{getattr(info, 'st_dev', 0)}:{info.st_ino}"
    return None


def file_space(path, info, native=None):
    if os.name != "nt":
        allocated, warning = _stream_allocation(path, info)
        return allocated, warning, _fallback_file_key(info)
    native = native or native_path(path)
    handle = kernel32.CreateFileW(native, 0, 7, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        allocated, warning = allocated_size(path, info, native)
        return allocated, warning, _fallback_file_key(info)
    try:
        standard = FileStandardInfo()
        if not kernel32.GetFileInformationByHandleEx(handle, 1, ctypes.byref(standard),
                                                    ctypes.sizeof(standard)):
            allocated, warning = allocated_size(path, info, native)
            return allocated, warning, _fallback_file_key(info)
        allocated, warning = _handle_stream_allocation(handle)
        key = None
        if standard.NumberOfLinks > 1:
            identity = FileIdInfo()
            if kernel32.GetFileInformationByHandleEx(handle, 18, ctypes.byref(identity),
                                                     ctypes.sizeof(identity)):
                key = f"{identity.VolumeSerialNumber:016x}:{bytes(identity.FileId).hex()}"
            else:
                message = "无法读取文件标识，硬链接占用可能重复计算。"
                warning = f"{warning}；{message}" if warning else message
        return allocated, warning, key
    finally:
        kernel32.CloseHandle(handle)


def disk_usage(path):
    usage = shutil.disk_usage(native_path(path))
    return {"total": usage.total, "free": usage.free, "used": usage.used}


def drives():
    if os.name != "nt":
        return [{"path": "/", "label": "本机文件系统", **disk_usage("/")}]
    mask = kernel32.GetLogicalDrives()
    result = []
    for number in range(26):
        if mask & (1 << number):
            path = f"{chr(65 + number)}:\\"
            if kernel32.GetDriveTypeW(path) in (2, 3):
                try:
                    result.append({"path": path, "label": f"本机磁盘 {path}", **disk_usage(path)})
                except OSError:
                    continue
    return result


def inside(path, directory):
    path, directory = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(directory))
    try:
        return os.path.commonpath([path, directory]) == directory
    except ValueError:
        return False
