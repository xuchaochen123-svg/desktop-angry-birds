"""Windows desktop icon reader & safe hide/restore helper.

Uses pure stdlib ctypes (no pywin32 required) on Windows 10/11 to:
1. Locate the SysListView32 hosting desktop icons.
2. Read icon labels and exact screen positions (read-only! Real files never move).
3. Temporarily hide real icons while the transparent overlay plays physics,
   and reliably restore them on exit or emergency `--restore`.

On non-Windows platforms (or when reading fails), cleanly returns fallback icons.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import sys
from typing import List, Tuple


@dataclass
class DesktopIconInfo:
    label: str
    x: float  # center X in logical screen coordinates
    y: float  # center Y in logical screen coordinates
    width: float
    height: float
    file_path: str = ""
    kind: str = "file"  # "folder", "file", "pc", "recycle", "app"


def is_windows() -> bool:
    return sys.platform == "win32"


def get_work_area() -> Tuple[int, int, int, int]:
    """Return (left, top, right, bottom) excluding the Windows taskbar."""
    if not is_windows():
        return (0, 0, 1280, 720)
    try:
        from ctypes import wintypes

        rect = wintypes.RECT()
        SPI_GETWORKAREA = 0x0030
        ok = ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
        if ok:
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    return (0, 0, 1920, 1032)


def find_desktop_listview() -> int:
    """Locate the HWND of the Windows desktop icon SysListView32 control."""
    if not is_windows():
        return 0
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        progman = user32.FindWindowW("Progman", None)
        def_view = user32.FindWindowExW(progman, 0, "SHELLDLL_DefView", None) if progman else 0

        if not def_view:
            found_views: List[int] = []
            WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _enum_cb(hwnd: int, _lparam: int) -> bool:
                view = user32.FindWindowExW(hwnd, 0, "SHELLDLL_DefView", None)
                if view:
                    found_views.append(int(view))
                    return False
                return True

            user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
            if found_views:
                def_view = found_views[0]

        if def_view:
            listview = user32.FindWindowExW(def_view, 0, "SysListView32", "FolderView")
            if not listview:
                listview = user32.FindWindowExW(def_view, 0, "SysListView32", None)
            return int(listview)
    except Exception:
        return 0
    return 0


def set_desktop_icons_visible(hwnd: int, visible: bool) -> bool:
    """Show or hide the real desktop icon layer safely."""
    if not is_windows() or not hwnd:
        return False
    try:
        SW_SHOW = 5
        SW_HIDE = 0
        ctypes.windll.user32.ShowWindow(hwnd, SW_SHOW if visible else SW_HIDE)
        return True
    except Exception:
        return False


def _desktop_dirs() -> List[Path]:
    dirs: List[Path] = []
    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        dirs.append(Path(user_profile) / "Desktop")
    else:
        dirs.append(Path.home() / "Desktop")
    public_dir = os.environ.get("PUBLIC", r"C:\Users\Public")
    dirs.append(Path(public_dir) / "Desktop")
    return [d for d in dirs if d.exists() and d.is_dir()]


def _index_desktop_entries() -> dict[str, Path]:
    mapping: dict[str, Path] = {}
    for folder in _desktop_dirs():
        try:
            for entry in folder.iterdir():
                if entry.name.lower() == "desktop.ini":
                    continue
                mapping.setdefault(entry.name.lower(), entry)
                mapping.setdefault(entry.stem.lower(), entry)
        except OSError:
            continue
    return mapping


def _classify_kind(label: str, path: str) -> str:
    lower = label.lower()
    if any(k in lower for k in ("此电脑", "this pc", "我的电脑", "computer")):
        return "pc"
    if any(k in lower for k in ("回收站", "recycle bin", "trash")):
        return "recycle"
    if path:
        p = Path(path)
        if p.is_dir():
            return "folder"
        if p.suffix.lower() in (".lnk", ".exe", ".url"):
            return "app"
        return "file"
    if "." in label and not label.startswith("."):
        return "file"
    return "folder"


def read_real_desktop_icons(
    hwnd: int,
    dpr: float = 1.0,
    screen_offset_x: int = 0,
    screen_offset_y: int = 0,
) -> List[DesktopIconInfo]:
    """Read real icon names and screen coordinates from SysListView32."""
    if not is_windows() or not hwnd:
        return []

    from ctypes import wintypes

    LVM_FIRST = 0x1000
    LVM_GETITEMCOUNT = LVM_FIRST + 4
    LVM_GETITEMRECT = LVM_FIRST + 14
    LVM_GETITEMTEXTW = LVM_FIRST + 115
    LVIR_ICON = 1
    LVIF_TEXT = 0x0001

    PROCESS_VM_OPERATION = 0x0008
    PROCESS_VM_READ = 0x0010
    PROCESS_VM_WRITE = 0x0020
    MEM_COMMIT = 0x1000
    MEM_RESERVE = 0x2000
    MEM_RELEASE = 0x8000
    PAGE_READWRITE = 0x04

    class LVITEMW(ctypes.Structure):
        _fields_ = [
            ("mask", wintypes.UINT),
            ("iItem", ctypes.c_int),
            ("iSubItem", ctypes.c_int),
            ("state", wintypes.UINT),
            ("stateMask", wintypes.UINT),
            ("pszText", ctypes.c_void_p),
            ("cchTextMax", ctypes.c_int),
            ("iImage", ctypes.c_int),
            ("lParam", ctypes.c_size_t),
            ("iIndent", ctypes.c_int),
            ("iGroupId", ctypes.c_int),
            ("cColumns", wintypes.UINT),
            ("puColumns", ctypes.c_void_p),
            ("piColFmt", ctypes.c_void_p),
            ("iGroup", ctypes.c_int),
        ]

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.VirtualAllocEx.restype = ctypes.c_void_p
    kernel32.VirtualAllocEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_size_t,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.VirtualFreeEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
    kernel32.WriteProcessMemory.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.ReadProcessMemory.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]

    item_count = int(user32.SendMessageW(hwnd, LVM_GETITEMCOUNT, 0, 0))
    if item_count <= 0:
        return []

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return []

    handle = kernel32.OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_READ | PROCESS_VM_WRITE, False, pid.value)
    if not handle:
        return []

    text_buf_chars = 260
    text_buf_bytes = text_buf_chars * ctypes.sizeof(ctypes.c_wchar)
    rect_bytes = ctypes.sizeof(wintypes.RECT)
    lvitem_bytes = ctypes.sizeof(LVITEMW)
    alloc_size = lvitem_bytes + text_buf_bytes + rect_bytes
    remote_mem = kernel32.VirtualAllocEx(handle, None, alloc_size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
    if not remote_mem:
        kernel32.CloseHandle(handle)
        return []

    remote_text = remote_mem + lvitem_bytes
    remote_rect = remote_text + text_buf_bytes
    path_index = _index_desktop_entries()
    safe_dpr = max(0.5, float(dpr))
    results: List[DesktopIconInfo] = []

    try:
        written = ctypes.c_size_t(0)
        read = ctypes.c_size_t(0)
        for idx in range(item_count):
            # Query icon bounding rectangle.
            local_rect = wintypes.RECT(left=LVIR_ICON, top=0, right=0, bottom=0)
            kernel32.WriteProcessMemory(handle, remote_rect, ctypes.byref(local_rect), rect_bytes, ctypes.byref(written))
            ok_rect = user32.SendMessageW(hwnd, LVM_GETITEMRECT, idx, remote_rect)
            if not ok_rect:
                continue
            kernel32.ReadProcessMemory(handle, remote_rect, ctypes.byref(local_rect), rect_bytes, ctypes.byref(read))

            top_left = wintypes.POINT(local_rect.left, local_rect.top)
            bottom_right = wintypes.POINT(local_rect.right, local_rect.bottom)
            user32.ClientToScreen(hwnd, ctypes.byref(top_left))
            user32.ClientToScreen(hwnd, ctypes.byref(bottom_right))

            # Query icon text label.
            lvitem = LVITEMW(
                mask=LVIF_TEXT,
                iItem=idx,
                iSubItem=0,
                pszText=remote_text,
                cchTextMax=text_buf_chars,
            )
            kernel32.WriteProcessMemory(handle, remote_mem, ctypes.byref(lvitem), lvitem_bytes, ctypes.byref(written))
            user32.SendMessageW(hwnd, LVM_GETITEMTEXTW, idx, remote_mem)
            text_raw = ctypes.create_unicode_buffer(text_buf_chars)
            kernel32.ReadProcessMemory(handle, remote_text, text_raw, text_buf_bytes, ctypes.byref(read))
            label = text_raw.value.strip()
            if not label:
                continue

            x1 = (top_left.x - screen_offset_x) / safe_dpr
            y1 = (top_left.y - screen_offset_y) / safe_dpr
            x2 = (bottom_right.x - screen_offset_x) / safe_dpr
            y2 = (bottom_right.y - screen_offset_y) / safe_dpr
            icon_w = max(48.0, min(86.0, abs(x2 - x1) + 12.0))
            icon_h = max(62.0, min(94.0, abs(y2 - y1) + 22.0))
            cx = (x1 + x2) * 0.5
            cy = (y1 + y2) * 0.5 + 8.0

            matched = path_index.get(label.lower())
            file_path = str(matched) if matched else ""
            kind = _classify_kind(label, file_path)
            results.append(
                DesktopIconInfo(
                    label=label,
                    x=cx,
                    y=cy,
                    width=icon_w,
                    height=icon_h,
                    file_path=file_path,
                    kind=kind,
                )
            )
    except Exception:
        return []
    finally:
        kernel32.VirtualFreeEx(handle, remote_mem, 0, MEM_RELEASE)
        kernel32.CloseHandle(handle)

    return results


def build_fallback_desktop_icons(work_w: int, work_h: int) -> List[DesktopIconInfo]:
    """Build clean grid of real desktop entries or classic Windows sample icons."""
    start_x = 58.0
    start_y = 62.0
    step_x = 96.0
    step_y = 104.0
    max_rows = max(3, int((work_h - 100.0) // step_y))

    entries: List[Tuple[str, str, str]] = []
    if is_windows():
        entries.append(("此电脑", "", "pc"))
        entries.append(("回收站", "", "recycle"))
        for folder in _desktop_dirs():
            try:
                for p in sorted(folder.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())):
                    if p.name.lower() == "desktop.ini":
                        continue
                    label = p.stem if p.suffix.lower() in (".lnk", ".url") else p.name
                    entries.append((label, str(p), _classify_kind(label, str(p))))
                    if len(entries) >= 20:
                        break
            except OSError:
                continue

    if len(entries) < 4:
        entries = [
            ("此电脑", "", "pc"),
            ("回收站", "", "recycle"),
            ("工作资料", "", "folder"),
            ("项目代码", "", "folder"),
            ("年度总结.docx", "", "file"),
            ("财务报表.xlsx", "", "file"),
            ("产品原型.pptx", "", "file"),
            ("设计素材", "", "folder"),
            ("备份.zip", "", "file"),
            ("风景壁纸.png", "", "file"),
            ("Chrome", "", "app"),
            ("VS Code", "", "app"),
            ("微信", "", "app"),
            ("摸鱼游戏", "", "app"),
        ]

    icons: List[DesktopIconInfo] = []
    for idx, (label, file_path, kind) in enumerate(entries):
        col = idx // max_rows
        row = idx % max_rows
        cx = start_x + col * step_x
        cy = start_y + row * step_y
        if cx > work_w - 300:
            break
        icons.append(
            DesktopIconInfo(
                label=label,
                x=cx,
                y=cy,
                width=74.0,
                height=82.0,
                file_path=file_path,
                kind=kind,
            )
        )
    return icons
