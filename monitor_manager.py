import copy
import ctypes
import hashlib
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

try:
    import win32api
except Exception:
    win32api = None

# Windows COM constants for IDesktopWallpaper
CLSID_DESKTOP_WALLPAPER = "{C2CF3110-460E-4FC1-B9D0-8A1C0C9CC4BD}"
IID_IDESKTOP_WALLPAPER = "{B92B56A9-8B55-4E14-9A89-0199BBB6F93B}"

COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
CLSCTX_LOCAL_SERVER = 0x4
CLSCTX_ALL = 0x17

S_OK = 0x00000000
S_FALSE = 0x00000001
RPC_E_CHANGED_MODE = 0x80010106

# DESKTOP_WALLPAPER_POSITION enum (ShObjIdl_core.h)
DWPOS_CENTER = 0
DWPOS_TILE = 1
DWPOS_STRETCH = 2
DWPOS_FIT = 3
DWPOS_FILL = 4
DWPOS_SPAN = 5

# Multi-monitor arrangement modes (parity with Lively WallpaperArrangement)
ARRANGEMENT_PER = "per"
ARRANGEMENT_SPAN = "span"
ARRANGEMENT_DUPLICATE = "duplicate"
VALID_ARRANGEMENTS = (ARRANGEMENT_PER, ARRANGEMENT_SPAN, ARRANGEMENT_DUPLICATE)

ARRANGEMENT_LABELS = {
    ARRANGEMENT_PER: "Per Display",
    ARRANGEMENT_SPAN: "Span",
    ARRANGEMENT_DUPLICATE: "Duplicate",
}
LABEL_TO_ARRANGEMENT = {v: k for k, v in ARRANGEMENT_LABELS.items()}

# Fullscreen pause policies (parity with Lively DisplayPause)
PAUSE_PER_DISPLAY = "perdisplay"
PAUSE_ALL = "all"
VALID_PAUSE_POLICIES = (PAUSE_PER_DISPLAY, PAUSE_ALL)

PAUSE_POLICY_LABELS = {
    PAUSE_PER_DISPLAY: "Per Display",
    PAUSE_ALL: "All Displays",
}
LABEL_TO_PAUSE_POLICY = {v: k for k, v in PAUSE_POLICY_LABELS.items()}

FALLBACK_PRIMARY_ID = "PRIMARY"

# Keys belonging to each per-display profile
MONITOR_PROFILE_KEYS = (
    "wallpaper_path",
    "depth_map_path",
    "threshold",
    "blur_radius",
    "transition_width",
    "font_family",
    "font_size",
    "color",
    "pos_x_ratio",
    "pos_y_ratio",
    "format_24h",
    "show_date",
    "date_format",
    "date_y_offset_ratio",
    "auto_color",
    "cutout_mode",
)

DEFAULT_MONITOR_PROFILE = {
    "wallpaper_path": "",
    "depth_map_path": "",
    "threshold": 128,
    "blur_radius": 2,
    "transition_width": 10,
    "font_family": "Segoe UI",
    "font_size": 120,
    "color": "#FFFFFF",
    "pos_x_ratio": 0.5,
    "pos_y_ratio": 0.3,
    "format_24h": True,
    "show_date": True,
    "date_format": "%a, %b %d",
    "date_y_offset_ratio": -0.074,
    "auto_color": False,
    "cutout_mode": "Gradient Depth (MiDaS)",
}

DEFAULT_GLOBAL_CONFIG = {
    "arrangement": ARRANGEMENT_PER,
    "pause_policy": PAUSE_PER_DISPLAY,
    "sync_lockscreen": False,
    "auto_change_enabled": False,
    "auto_change_interval": "1 Hour",
    "change_mode": "Online Curated",
    "random_wp_source": "Picsum Photos (Random)",
    "monitors": {},
}


@dataclass(frozen=True)
class MonitorInfo:
    device_id: str
    left: int
    top: int
    right: int
    bottom: int
    is_primary: bool = False
    name: str = ""

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def rect(self) -> Tuple[int, int, int, int]:
        return (self.left, self.top, self.right, self.bottom)

    @property
    def display_label(self) -> str:
        base = self.name or self.device_id
        primary_tag = " ★" if self.is_primary else ""
        return f"{base} ({self.width}x{self.height}){primary_tag}"


def monitor_id_hash(monitor_id: str) -> str:
    """Return a short deterministic filesystem-safe hash for a monitor device ID."""
    return hashlib.sha256((monitor_id or FALLBACK_PRIMARY_ID).encode("utf-8")).hexdigest()[:12]


def get_virtual_bounds(monitors: List[MonitorInfo]) -> Tuple[int, int, int, int]:
    """Return (min_left, min_top, total_width, total_height) covering all monitors."""
    if not monitors:
        return (0, 0, 1920, 1080)
    min_left = min(m.left for m in monitors)
    min_top = min(m.top for m in monitors)
    max_right = max(m.right for m in monitors)
    max_bottom = max(m.bottom for m in monitors)
    return (min_left, min_top, max(1, max_right - min_left), max(1, max_bottom - min_top))


def _build_com_types():
    """Lazily construct ctypes Structure definitions so mocked ctypes imports remain safe."""
    if not isinstance(getattr(ctypes, "Structure", None), type):
        raise RuntimeError("ctypes.Structure is not available")

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_string(cls, guid_str: str):
            u = uuid.UUID(guid_str)
            data4 = (ctypes.c_ubyte * 8)(*u.bytes[8:])
            return cls(u.time_low, u.time_mid, u.time_hi_version, data4)

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    return GUID, RECT


def _get_winfunctype():
    return getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


class IDesktopWallpaperWrapper:
    """
    Pure ctypes COM wrapper for Windows IDesktopWallpaper.

    Vtable layout (ShObjIdl_core.h):
      0: QueryInterface
      1: AddRef
      2: Release
      3: SetWallpaper(LPCWSTR monitorID, LPCWSTR wallpaper)
      4: GetWallpaper(LPCWSTR monitorID, LPWSTR *wallpaper)
      5: GetMonitorDevicePathAt(UINT monitorIndex, LPWSTR *monitorID)
      6: GetMonitorDevicePathCount(UINT *count)
      7: GetMonitorRECT(LPCWSTR monitorID, RECT *displayRect)
      8: SetBackgroundColor(COLORREF color)
      9: GetBackgroundColor(COLORREF *color)
     10: SetPosition(DESKTOP_WALLPAPER_POSITION position)
     11: GetPosition(DESKTOP_WALLPAPER_POSITION *position)
    """

    def __init__(self, ole32=None):
        self._ole32 = ole32
        self._com_initialized = False
        self._ptr = ctypes.c_void_p(0)
        self._vtable = None
        self._closed = False
        self._GUID, self._RECT = _build_com_types()
        self._init_com()

    def _init_com(self):
        if self._ole32 is None:
            windll = getattr(ctypes, "windll", None)
            if windll is None:
                raise OSError("Windows COM (ctypes.windll) is unavailable on this platform")
            self._ole32 = windll.ole32

        hr = self._ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
        hr_u32 = hr & 0xFFFFFFFF
        if hr_u32 in (S_OK, S_FALSE):
            self._com_initialized = True
        elif hr_u32 == RPC_E_CHANGED_MODE:
            self._com_initialized = False
        else:
            raise OSError(f"CoInitializeEx failed with HRESULT 0x{hr_u32:08X}")

        clsid = self._GUID.from_string(CLSID_DESKTOP_WALLPAPER)
        iid = self._GUID.from_string(IID_IDESKTOP_WALLPAPER)
        ppv = ctypes.c_void_p()

        hr_create = self._ole32.CoCreateInstance(
            ctypes.byref(clsid),
            None,
            CLSCTX_ALL,
            ctypes.byref(iid),
            ctypes.byref(ppv),
        )
        hr_create_u32 = hr_create & 0xFFFFFFFF
        if hr_create_u32 != S_OK or not ppv.value:
            self.close()
            raise OSError(f"CoCreateInstance(IDesktopWallpaper) failed with HRESULT 0x{hr_create_u32:08X}")

        self._ptr = ppv
        vtable_ptr = ctypes.cast(self._ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        self._vtable = vtable_ptr

    def _get_vtable_fn(self, index: int, restype, *argtypes):
        if not self._ptr or not self._ptr.value or self._vtable is None:
            raise RuntimeError("IDesktopWallpaper COM object is closed")
        winfn = _get_winfunctype()
        prototype = winfn(restype, ctypes.c_void_p, *argtypes)
        return prototype(self._vtable[index])

    def _check_hr(self, hr: int, method_name: str):
        hr_u32 = hr & 0xFFFFFFFF
        if hr_u32 >= 0x80000000:
            raise OSError(f"IDesktopWallpaper::{method_name} failed with HRESULT 0x{hr_u32:08X}")
        return hr_u32

    def get_monitor_device_path_count(self) -> int:
        fn = self._get_vtable_fn(6, ctypes.c_long, ctypes.POINTER(ctypes.c_uint))
        count = ctypes.c_uint(0)
        hr = fn(self._ptr, ctypes.byref(count))
        self._check_hr(hr, "GetMonitorDevicePathCount")
        return int(count.value)

    def get_monitor_device_path_at(self, index: int) -> str:
        fn = self._get_vtable_fn(5, ctypes.c_long, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))
        raw_ptr = ctypes.c_void_p()
        hr = fn(self._ptr, ctypes.c_uint(index), ctypes.byref(raw_ptr))
        self._check_hr(hr, "GetMonitorDevicePathAt")
        if not raw_ptr.value:
            return ""
        try:
            return ctypes.wstring_at(raw_ptr.value)
        finally:
            self._ole32.CoTaskMemFree(raw_ptr)

    def get_monitor_rect(self, monitor_id: str) -> Optional[Tuple[int, int, int, int]]:
        fn = self._get_vtable_fn(7, ctypes.c_long, ctypes.c_wchar_p, ctypes.POINTER(self._RECT))
        rect = self._RECT()
        hr = fn(self._ptr, monitor_id, ctypes.byref(rect))
        hr_u32 = hr & 0xFFFFFFFF
        if hr_u32 != S_OK:
            return None
        if rect.right <= rect.left or rect.bottom <= rect.top:
            return None
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    def set_wallpaper(self, monitor_id: Optional[str], image_path: str) -> None:
        fn = self._get_vtable_fn(3, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_wchar_p)
        hr = fn(self._ptr, monitor_id, image_path)
        self._check_hr(hr, "SetWallpaper")

    def set_position(self, position: int) -> None:
        fn = self._get_vtable_fn(10, ctypes.c_long, ctypes.c_int)
        hr = fn(self._ptr, ctypes.c_int(position))
        self._check_hr(hr, "SetPosition")

    def get_position(self) -> int:
        fn = self._get_vtable_fn(11, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
        pos = ctypes.c_int(0)
        hr = fn(self._ptr, ctypes.byref(pos))
        self._check_hr(hr, "GetPosition")
        return int(pos.value)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._ptr and getattr(self._ptr, "value", None) and self._vtable is not None:
                release_fn = _get_winfunctype()(ctypes.c_ulong, ctypes.c_void_p)(self._vtable[2])
                release_fn(self._ptr)
        except Exception:
            pass
        finally:
            self._ptr = ctypes.c_void_p(0)
            self._vtable = None
            if self._com_initialized and self._ole32 is not None:
                try:
                    self._ole32.CoUninitialize()
                except Exception:
                    pass
                self._com_initialized = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class DesktopWallpaperManager:
    """
    High-level monitor & wallpaper manager using IDesktopWallpaper COM bindings
    with automatic fallback to SystemParametersInfoW when COM initialization fails.
    """

    def __init__(self, com_factory=None):
        self._com = None
        self.using_fallback = False
        factory = com_factory or IDesktopWallpaperWrapper
        try:
            self._com = factory()
        except Exception as exc:
            print(f"IDesktopWallpaper unavailable, falling back to SystemParametersInfoW: {exc}")
            self._com = None
            self.using_fallback = True

    @property
    def is_com_available(self) -> bool:
        return self._com is not None and not self.using_fallback

    def get_monitors(self) -> List[MonitorInfo]:
        """Enumerate all currently active monitors with their device IDs and desktop RECTs."""
        if self.is_com_available:
            try:
                count = self._com.get_monitor_device_path_count()
                monitors: List[MonitorInfo] = []
                display_idx = 1
                for i in range(count):
                    device_id = self._com.get_monitor_device_path_at(i)
                    if not device_id:
                        continue
                    rect = self._com.get_monitor_rect(device_id)
                    if rect is None:
                        # Disconnected or inactive monitor path
                        continue
                    left, top, right, bottom = rect
                    is_primary = (left == 0 and top == 0)
                    monitors.append(
                        MonitorInfo(
                            device_id=device_id,
                            left=left,
                            top=top,
                            right=right,
                            bottom=bottom,
                            is_primary=is_primary,
                            name=f"Display {display_idx}",
                        )
                    )
                    display_idx += 1

                if monitors:
                    if not any(m.is_primary for m in monitors):
                        first = monitors[0]
                        monitors[0] = MonitorInfo(
                            device_id=first.device_id,
                            left=first.left,
                            top=first.top,
                            right=first.right,
                            bottom=first.bottom,
                            is_primary=True,
                            name=first.name,
                        )
                    return monitors
            except Exception as exc:
                print(f"IDesktopWallpaper monitor enumeration failed, using fallback: {exc}")

        return self._get_fallback_monitors()

    def _get_fallback_monitors(self) -> List[MonitorInfo]:
        """Fallback monitor enumeration using win32api.EnumDisplayMonitors or GetSystemMetrics."""
        monitors: List[MonitorInfo] = []
        if win32api is not None:
            try:
                enum_list = win32api.EnumDisplayMonitors(None, None)
                if isinstance(enum_list, (list, tuple)) and len(enum_list) > 0:
                    for idx, entry in enumerate(enum_list, start=1):
                        hmon = entry[0]
                        rect = entry[2]
                        left, top, right, bottom = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
                        if right <= left or bottom <= top:
                            continue
                        dev_id = f"DISPLAY_{idx}"
                        is_primary = (left == 0 and top == 0)
                        try:
                            info = win32api.GetMonitorInfo(hmon)
                            if isinstance(info, dict):
                                if info.get("Device"):
                                    dev_id = str(info["Device"])
                                if info.get("Flags", 0) & 1:
                                    is_primary = True
                        except Exception:
                            pass
                        monitors.append(
                            MonitorInfo(
                                device_id=dev_id,
                                left=left,
                                top=top,
                                right=right,
                                bottom=bottom,
                                is_primary=is_primary,
                                name=f"Display {idx}",
                            )
                        )
            except Exception:
                pass

        if monitors:
            if not any(m.is_primary for m in monitors):
                first = monitors[0]
                monitors[0] = MonitorInfo(
                    device_id=first.device_id,
                    left=first.left,
                    top=first.top,
                    right=first.right,
                    bottom=first.bottom,
                    is_primary=True,
                    name=first.name,
                )
            return monitors

        # Final fallback: primary GetSystemMetrics
        w, h = 1920, 1080
        if win32api is not None:
            try:
                sw = int(win32api.GetSystemMetrics(0))
                sh = int(win32api.GetSystemMetrics(1))
                if sw > 0 and sh > 0:
                    w, h = sw, sh
            except Exception:
                pass
        return [
            MonitorInfo(
                device_id=FALLBACK_PRIMARY_ID,
                left=0,
                top=0,
                right=w,
                bottom=h,
                is_primary=True,
                name="Display 1",
            )
        ]

    def get_primary_monitor(self, monitors: Optional[List[MonitorInfo]] = None) -> MonitorInfo:
        mon_list = monitors if monitors is not None else self.get_monitors()
        for m in mon_list:
            if m.is_primary:
                return m
        return mon_list[0]

    def set_position(self, position: int) -> bool:
        if self.is_com_available:
            try:
                self._com.set_position(position)
                return True
            except Exception as exc:
                print(f"IDesktopWallpaper.SetPosition failed: {exc}")
        return False

    def set_wallpaper(self, monitor_id: Optional[str], image_path: str) -> bool:
        if self.is_com_available:
            try:
                self._com.set_wallpaper(monitor_id, image_path)
                return True
            except Exception as exc:
                print(f"IDesktopWallpaper.SetWallpaper failed, falling back to SystemParametersInfoW: {exc}")
        return self._fallback_set_wallpaper(image_path)

    def _fallback_set_wallpaper(self, image_path: str) -> bool:
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            try:
                windll.user32.SystemParametersInfoW(20, 0, image_path, 3)
                return True
            except Exception as exc:
                print(f"SystemParametersInfoW fallback failed: {exc}")
        return False

    def close(self) -> None:
        if self._com is not None:
            try:
                self._com.close()
            except Exception:
                pass
            self._com = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


def _default_profile_copy() -> dict:
    return copy.deepcopy(DEFAULT_MONITOR_PROFILE)


def migrate_config(raw_config: Optional[dict], primary_monitor_id: Optional[str] = None) -> dict:
    """
    Normalize and migrate a config dictionary to the multi-monitor schema:
      {
        "arrangement": "per" | "span" | "duplicate",
        "pause_policy": "perdisplay" | "all",
        "sync_lockscreen": bool,
        "auto_change_enabled": bool,
        "auto_change_interval": str,
        "change_mode": str,
        "random_wp_source": str,
        "monitors": {
           "<monitor_device_id>": { ...per-display keys... }
        }
      }

    Legacy flat config.json files are migrated automatically by mapping existing
    top-level display keys into `monitors[primary_monitor_id]`.
    Unplugged monitor profiles already stored in `monitors` are preserved untouched.
    """
    raw = raw_config if isinstance(raw_config, dict) else {}
    target_primary = primary_monitor_id or FALLBACK_PRIMARY_ID

    migrated = copy.deepcopy(DEFAULT_GLOBAL_CONFIG)

    # Preserve global settings
    arrangement = raw.get("arrangement", ARRANGEMENT_PER)
    migrated["arrangement"] = arrangement if arrangement in VALID_ARRANGEMENTS else ARRANGEMENT_PER

    pause_policy = raw.get("pause_policy", PAUSE_PER_DISPLAY)
    migrated["pause_policy"] = pause_policy if pause_policy in VALID_PAUSE_POLICIES else PAUSE_PER_DISPLAY

    for global_key in (
        "sync_lockscreen",
        "auto_change_enabled",
        "auto_change_interval",
        "change_mode",
        "random_wp_source",
    ):
        if global_key in raw:
            migrated[global_key] = raw[global_key]

    existing_monitors = raw.get("monitors")
    if isinstance(existing_monitors, dict) and len(existing_monitors) > 0:
        for mon_id, prof in existing_monitors.items():
            if not isinstance(prof, dict):
                continue
            normalized = _default_profile_copy()
            for k in MONITOR_PROFILE_KEYS:
                if k in prof:
                    normalized[k] = prof[k]
            migrated["monitors"][mon_id] = normalized

        # If a real primary monitor ID is now known and only FALLBACK_PRIMARY_ID exists,
        # seed the real primary monitor from FALLBACK_PRIMARY_ID while keeping saved entries.
        if (
            target_primary != FALLBACK_PRIMARY_ID
            and target_primary not in migrated["monitors"]
            and FALLBACK_PRIMARY_ID in migrated["monitors"]
        ):
            migrated["monitors"][target_primary] = copy.deepcopy(migrated["monitors"][FALLBACK_PRIMARY_ID])
    else:
        # Legacy flat config migration -> map top-level keys into primary monitor profile
        legacy_profile = _default_profile_copy()
        has_legacy_keys = False
        for k in MONITOR_PROFILE_KEYS:
            if k in raw:
                legacy_profile[k] = raw[k]
                has_legacy_keys = True
        if has_legacy_keys or primary_monitor_id is not None:
            migrated["monitors"][target_primary] = legacy_profile

    return migrated


def get_monitor_profile(
    config: dict,
    monitor_id: str,
    fallback_monitor_id: Optional[str] = None,
) -> dict:
    """Return a normalized copy of the profile for monitor_id (without mutating config)."""
    monitors = config.get("monitors", {})
    raw_prof = monitors.get(monitor_id)
    if raw_prof is None and fallback_monitor_id:
        raw_prof = monitors.get(fallback_monitor_id)
    profile = _default_profile_copy()
    if isinstance(raw_prof, dict):
        for k in MONITOR_PROFILE_KEYS:
            if k in raw_prof:
                profile[k] = raw_prof[k]
    return profile


def ensure_monitor_profile(
    config: dict,
    monitor_id: str,
    seed_from_id: Optional[str] = None,
) -> dict:
    """Ensure monitor_id exists in config['monitors'] and return its mutable dict."""
    if "monitors" not in config or not isinstance(config["monitors"], dict):
        config["monitors"] = {}
    if monitor_id not in config["monitors"] or not isinstance(config["monitors"][monitor_id], dict):
        if seed_from_id and seed_from_id in config["monitors"] and isinstance(config["monitors"][seed_from_id], dict):
            prof = _default_profile_copy()
            for k in MONITOR_PROFILE_KEYS:
                if k in config["monitors"][seed_from_id]:
                    prof[k] = config["monitors"][seed_from_id][k]
            config["monitors"][monitor_id] = prof
        else:
            config["monitors"][monitor_id] = _default_profile_copy()
    else:
        prof = config["monitors"][monitor_id]
        for k, default_val in DEFAULT_MONITOR_PROFILE.items():
            if k not in prof:
                prof[k] = default_val
    return config["monitors"][monitor_id]
