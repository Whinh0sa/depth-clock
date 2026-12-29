import os
import sys
import time
import json
import ctypes
import hashlib
import shutil
import numpy as np
import threading
import random
import urllib.request
import subprocess
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import win32api
import win32gui
import win32con
import win32process
import win32event
import winerror
import pystray
from pystray import MenuItem as item
import base64

from wallpaper_sources import CURATED_WALLPAPERS, get_wallpaper_url
from auto_optimizer import resolve_font_path, auto_optimize_depth_clock
from monitor_manager import (
    ARRANGEMENT_DUPLICATE,
    ARRANGEMENT_PER,
    ARRANGEMENT_SPAN,
    DWPOS_FILL,
    DWPOS_SPAN,
    FALLBACK_PRIMARY_ID,
    PAUSE_ALL,
    PAUSE_PER_DISPLAY,
    DesktopWallpaperManager,
    ensure_monitor_profile,
    get_monitor_profile,
    get_virtual_bounds,
    migrate_config,
    monitor_id_hash,
)

APP_DIR = os.path.join(os.path.expanduser("~"), ".depthclock")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
TEMP_WALLPAPER_PATH = os.path.join(APP_DIR, "depth_wallpaper.png")
RANDOM_WP_PATH = os.path.join(APP_DIR, "random_wallpaper.jpg")
GALLERY_DIR = os.path.join(APP_DIR, "gallery")
GALLERY_DEPTH_DIR = os.path.join(APP_DIR, "gallery_depth")

INTERVAL_SECONDS = {
    "15 Minutes": 15 * 60,
    "30 Minutes": 30 * 60,
    "1 Hour": 60 * 60,
    "3 Hours": 3 * 3600,
    "6 Hours": 6 * 3600,
    "12 Hours": 12 * 3600,
    "Daily": 24 * 3600
}

_rotation_lock = threading.Lock()
_last_rotation_time = time.time()


# Enable DPI Awareness
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except:
        pass

# Global state
paused = False
running = True

# Per-monitor cache state for render loop optimization
# Maps cache_key (monitor device_id or "__span__") -> (path, width, height, PIL.Image)
_wp_cache = {}
_depth_cache = {}

def resize_to_fill(img, target_w, target_h):
    img_w, img_h = img.size
    img_aspect = img_w / img_h
    target_aspect = target_w / target_h
    
    if img_aspect > target_aspect:
        new_h = target_h
        new_w = int(new_h * img_aspect)
        img_resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        start_x = (new_w - target_w) // 2
        return img_resized.crop((start_x, 0, start_x + target_w, target_h))
    else:
        new_w = target_w
        new_h = int(new_w / img_aspect)
        img_resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        start_y = (new_h - target_h) // 2
        return img_resized.crop((0, start_y, target_w, start_y + target_h))

def set_desktop_wallpaper(image_path, monitor_id=None, wallpaper_manager=None):
    if wallpaper_manager is not None:
        return wallpaper_manager.set_wallpaper(monitor_id, image_path)
    with DesktopWallpaperManager() as mgr:
        return mgr.set_wallpaper(monitor_id, image_path)

def set_lockscreen_wallpaper(image_path):
    """
    Sets the lockscreen wallpaper using native Windows UWP WinRT APIs called via PowerShell.
    Works natively on Windows 10/11 without requiring administrative rights.
    """
    abs_path = os.path.abspath(image_path)
    safe_path = abs_path.replace("'", "''")
    ps_script = (
        f'[Windows.System.UserProfile.LockScreen, Windows.System.UserProfile, ContentType=WindowsRuntime] | Out-Null; '
        f'[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null; '
        f'$file = [Windows.Storage.StorageFile]::GetFileFromPathAsync(\'{safe_path}\').GetAwaiter().GetResult(); '
        f'[Windows.System.UserProfile.LockScreen]::SetImageFileAsync($file).GetAwaiter().GetResult();'
    )
    encoded_cmd = base64.b64encode(ps_script.encode('utf-16le')).decode('utf-8')
    try:
        # Run PowerShell silently via EncodedCommand
        subprocess.run(["powershell", "-WindowStyle", "Hidden", "-EncodedCommand", encoded_cmd], capture_output=True)
        print("Lockscreen wallpaper sync complete.")
    except Exception as e:
        print("Failed to sync lockscreen wallpaper:", e)

def _window_covers_rect(win_rect, mon_rect):
    wl, wt, wr, wb = win_rect
    ml, mt, mr, mb = mon_rect
    return wl <= ml and wt <= mt and wr >= mr and wb >= mb

def is_fullscreen_app_active(monitors=None):
    """
    Detect which monitor device IDs are covered by a fullscreen foreground window.
    Returns a set of monitor device IDs (empty set if no fullscreen app is active).
    """
    hwnd = win32gui.GetForegroundWindow()
    if not hwnd:
        return set()

    class_name = win32gui.GetClassName(hwnd)
    if class_name in ["WorkerW", "Progman", "Shell_TrayWnd", "DV2ControlHost"]:
        return set()

    try:
        win_rect = win32gui.GetWindowRect(hwnd)
    except Exception:
        return set()

    covered_ids = set()

    # Query foreground monitor via MonitorFromWindow + GetMonitorInfo
    fg_mon_rect = None
    fg_mon_device = None
    try:
        monitor_nearest = getattr(win32con, "MONITOR_DEFAULTTONEAREST", 2)
        hmon = win32api.MonitorFromWindow(hwnd, monitor_nearest)
        if hmon:
            mon_info = win32api.GetMonitorInfo(hmon)
            if isinstance(mon_info, dict):
                raw_rect = mon_info.get("Monitor")
                if raw_rect and len(raw_rect) == 4:
                    fg_mon_rect = tuple(int(v) for v in raw_rect)
                if mon_info.get("Device"):
                    fg_mon_device = str(mon_info["Device"])
    except Exception:
        pass

    if monitors:
        for mon in monitors:
            if _window_covers_rect(win_rect, mon.rect):
                covered_ids.add(mon.device_id)
            elif fg_mon_rect is not None and _window_covers_rect(win_rect, fg_mon_rect):
                if mon.rect == fg_mon_rect or (fg_mon_device and mon.device_id == fg_mon_device):
                    covered_ids.add(mon.device_id)
        return covered_ids

    # Fallback when caller does not pass monitor list
    if fg_mon_rect is not None and _window_covers_rect(win_rect, fg_mon_rect):
        covered_ids.add(fg_mon_device or FALLBACK_PRIMARY_ID)
    return covered_ids

def _get_cached_wallpaper(cache_key, wallpaper_path, target_w, target_h):
    cached = _wp_cache.get(cache_key)
    if cached is not None and cached[0] == wallpaper_path and cached[1] == target_w and cached[2] == target_h:
        return cached[3]
    wp_raw = Image.open(wallpaper_path).convert("RGBA")
    wp_img = resize_to_fill(wp_raw, target_w, target_h)
    _wp_cache[cache_key] = (wallpaper_path, target_w, target_h, wp_img)
    return wp_img

def _get_cached_depth(cache_key, depth_map_path, target_w, target_h):
    cached = _depth_cache.get(cache_key)
    if cached is not None and cached[0] == depth_map_path and cached[1] == target_w and cached[2] == target_h:
        return cached[3]
    depth_raw = Image.open(depth_map_path).convert("L")
    depth_img = resize_to_fill(depth_raw, target_w, target_h)
    _depth_cache[cache_key] = (depth_map_path, target_w, target_h, depth_img)
    return depth_img

def _render_profile_image(profile, target_w, target_h, cache_key):
    wallpaper_path = profile.get("wallpaper_path", "")
    depth_map_path = profile.get("depth_map_path", "")
    threshold = profile.get("threshold", 128)
    blur_radius = profile.get("blur_radius", 2)
    transition_width = profile.get("transition_width", 10)

    font_family = profile.get("font_family", "Segoe UI")
    font_size = profile.get("font_size", 120)
    color = profile.get("color", "#FFFFFF")
    format_24h = profile.get("format_24h", True)
    show_date = profile.get("show_date", True)

    wp_img = _get_cached_wallpaper(cache_key, wallpaper_path, target_w, target_h)

    bg_with_clock = wp_img.copy()
    draw = ImageDraw.Draw(bg_with_clock)

    pos_x = int(target_w * profile.get("pos_x_ratio", 0.5))
    pos_y = int(target_h * profile.get("pos_y_ratio", 0.3))

    try:
        resolved_path = resolve_font_path(font_family)
        if resolved_path and os.path.exists(resolved_path):
            font = ImageFont.truetype(resolved_path, font_size)
        else:
            font = ImageFont.load_default()
    except Exception:
        font = ImageFont.load_default()

    if show_date:
        date_str = time.strftime(profile.get("date_format", "%a, %b %d"))
        date_font_size = max(12, int(font_size * 0.3))
        try:
            resolved_path = resolve_font_path(font_family)
            if resolved_path and os.path.exists(resolved_path):
                date_font = ImageFont.truetype(resolved_path, date_font_size)
            else:
                date_font = ImageFont.load_default()
        except Exception:
            date_font = ImageFont.load_default()

        date_y_offset = int(target_h * profile.get("date_y_offset_ratio", -0.074))
        draw.text((pos_x, pos_y + date_y_offset), date_str, font=date_font, fill=color, anchor="mm")

    time_format = "%H:%M" if format_24h else "%I:%M %p"
    time_str = time.strftime(time_format)
    if time_str.startswith("0") and not format_24h:
        time_str = time_str[1:]

    draw.text((pos_x, pos_y), time_str, font=font, fill=color, anchor="mm")

    if depth_map_path and os.path.exists(depth_map_path):
        depth_img = _get_cached_depth(cache_key, depth_map_path, target_w, target_h)
        depth_np = np.array(depth_img, dtype=np.float32)
        w = max(1, transition_width)
        t = (depth_np - (threshold - w)) / (2 * w)
        t = np.clip(t, 0.0, 1.0)

        alpha_np = (255 * (3 * t**2 - 2 * t**3)).astype(np.uint8)
        mask = Image.fromarray(alpha_np)

        if blur_radius > 0:
            mask = mask.filter(ImageFilter.GaussianBlur(blur_radius))

        final_image = bg_with_clock.copy()
        final_image.paste(wp_img, (0, 0), mask)
    else:
        final_image = bg_with_clock

    return final_image.convert("RGB")

def _monitor_output_path(monitor_id):
    return os.path.join(APP_DIR, f"depth_wallpaper_{monitor_id_hash(monitor_id)}.png")

def render_and_apply(paused_monitor_ids=None, wallpaper_manager=None):
    if not os.path.exists(CONFIG_PATH):
        return False

    try:
        with open(CONFIG_PATH, "r") as f:
            raw_config = json.load(f)
    except Exception as e:
        print(f"Error loading config: {e}")
        return False

    owns_manager = wallpaper_manager is None
    mgr = wallpaper_manager if wallpaper_manager is not None else DesktopWallpaperManager()

    try:
        monitors = mgr.get_monitors()
        if not monitors:
            return False

        primary_mon = mgr.get_primary_monitor(monitors)
        is_legacy = not isinstance(raw_config.get("monitors"), dict) or len(raw_config.get("monitors", {})) == 0
        config = migrate_config(raw_config, primary_monitor_id=primary_mon.device_id)

        if is_legacy:
            try:
                os.makedirs(APP_DIR, exist_ok=True)
                with open(CONFIG_PATH, "w") as f:
                    json.dump(config, f, indent=4)
            except Exception as exc:
                print(f"Failed to persist migrated config: {exc}")

        paused_set = set(paused_monitor_ids or ())
        arrangement = config.get("arrangement", ARRANGEMENT_PER)
        pause_policy = config.get("pause_policy", PAUSE_PER_DISPLAY)
        sync_lockscreen = config.get("sync_lockscreen", False)

        os.makedirs(APP_DIR, exist_ok=True)
        applied_any = False
        lockscreen_source_path = None

        if arrangement == ARRANGEMENT_SPAN:
            all_active_ids = {m.device_id for m in monitors}
            if paused_set and (pause_policy == PAUSE_ALL or paused_set >= all_active_ids):
                return False

            profile = get_monitor_profile(config, primary_mon.device_id)
            wp_path = profile.get("wallpaper_path", "")
            if not wp_path or not os.path.exists(wp_path):
                return False

            _, _, virtual_w, virtual_h = get_virtual_bounds(monitors)
            final_img = _render_profile_image(profile, virtual_w, virtual_h, "__span__")
            out_path = os.path.join(APP_DIR, "depth_wallpaper_span.png")
            final_img.save(out_path, "PNG")

            mgr.set_position(DWPOS_SPAN)
            mgr.set_wallpaper(None, out_path)
            lockscreen_source_path = out_path
            applied_any = True

        elif arrangement == ARRANGEMENT_DUPLICATE:
            profile = get_monitor_profile(config, primary_mon.device_id)
            wp_path = profile.get("wallpaper_path", "")
            if not wp_path or not os.path.exists(wp_path):
                return False

            mgr.set_position(DWPOS_FILL)
            target_monitors = [primary_mon] if mgr.using_fallback else monitors
            for mon in target_monitors:
                if mon.device_id in paused_set:
                    continue
                final_img = _render_profile_image(profile, mon.width, mon.height, mon.device_id)
                out_path = _monitor_output_path(mon.device_id)
                final_img.save(out_path, "PNG")
                mgr.set_wallpaper(mon.device_id, out_path)
                if mon.is_primary or lockscreen_source_path is None:
                    lockscreen_source_path = out_path
                applied_any = True

        else:
            # ARRANGEMENT_PER: independent profile per active monitor
            mgr.set_position(DWPOS_FILL)
            target_monitors = [primary_mon] if mgr.using_fallback else monitors
            for mon in target_monitors:
                if mon.device_id in paused_set:
                    continue
                profile = get_monitor_profile(config, mon.device_id)
                wp_path = profile.get("wallpaper_path", "")
                if not wp_path or not os.path.exists(wp_path):
                    continue
                final_img = _render_profile_image(profile, mon.width, mon.height, mon.device_id)
                out_path = _monitor_output_path(mon.device_id)
                final_img.save(out_path, "PNG")
                mgr.set_wallpaper(mon.device_id, out_path)
                if mon.is_primary or lockscreen_source_path is None:
                    lockscreen_source_path = out_path
                applied_any = True

        # Sync with Lockscreen if requested (single global lockscreen image)
        if sync_lockscreen and lockscreen_source_path:
            threading.Thread(target=set_lockscreen_wallpaper, args=(lockscreen_source_path,), daemon=True).start()

        return applied_any
    finally:
        if owns_manager:
            mgr.close()

def trigger_random_wallpaper(target_monitor_id=None, wallpaper_manager=None):
    global _last_rotation_time
    if not _rotation_lock.acquire(blocking=False):
        print("Wallpaper rotation already in progress, skipping.")
        return
    owns_manager = wallpaper_manager is None
    mgr = wallpaper_manager if wallpaper_manager is not None else DesktopWallpaperManager()
    try:
        _last_rotation_time = time.time()
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r") as f:
                raw_config = json.load(f)
        else:
            raw_config = {}

        monitors = mgr.get_monitors()
        primary_mon = mgr.get_primary_monitor(monitors)
        config = migrate_config(raw_config, primary_monitor_id=primary_mon.device_id)

        arrangement = config.get("arrangement", ARRANGEMENT_PER)
        change_mode = config.get("change_mode", "Online Curated")
        random_wp_source = config.get("random_wp_source", "Picsum Photos (Random)")

        # Determine which (monitor_id, width, height) targets to rotate
        targets = []
        if arrangement == ARRANGEMENT_SPAN:
            _, _, virtual_w, virtual_h = get_virtual_bounds(monitors)
            targets.append((primary_mon.device_id, virtual_w, virtual_h))
        elif arrangement == ARRANGEMENT_DUPLICATE:
            targets.append((primary_mon.device_id, primary_mon.width, primary_mon.height))
        else:
            if target_monitor_id is not None:
                matched = [m for m in monitors if m.device_id == target_monitor_id]
                mon = matched[0] if matched else primary_mon
                targets.append((mon.device_id, mon.width, mon.height))
            else:
                for mon in monitors:
                    targets.append((mon.device_id, mon.width, mon.height))

        # Pre-scan local gallery candidates if gallery mode is selected
        gallery_candidates = []
        if change_mode == "Local Gallery History" and os.path.exists(GALLERY_DIR) and os.path.exists(GALLERY_DEPTH_DIR):
            for f in os.listdir(GALLERY_DIR):
                if f.endswith(".png"):
                    wp_f = os.path.join(GALLERY_DIR, f)
                    dp_f = os.path.join(GALLERY_DEPTH_DIR, f)
                    if os.path.exists(dp_f):
                        gallery_candidates.append((wp_f, dp_f))

        depth_engine_instance = None

        for mon_id, target_w, target_h in targets:
            profile = ensure_monitor_profile(config, mon_id)
            cutout_mode = profile.get("cutout_mode", "Gradient Depth (MiDaS)")
            current_wp = profile.get("wallpaper_path", "")

            if change_mode == "Local Gallery History" and gallery_candidates:
                if len(gallery_candidates) > 1:
                    pool = [c for c in gallery_candidates if c[0] != current_wp]
                    selected = random.choice(pool if pool else gallery_candidates)
                else:
                    selected = gallery_candidates[0]

                print(f"Rotating monitor {mon_id} from gallery: {selected[0]}")
                profile["wallpaper_path"] = selected[0]
                profile["depth_map_path"] = selected[1]
                try:
                    opt = auto_optimize_depth_clock(
                        Image.open(selected[0]),
                        Image.open(selected[1]),
                        target_w,
                        target_h,
                    )
                    profile.update(opt)
                except Exception as opt_err:
                    print("Auto-optimization warning:", opt_err)
                continue

            # Online Curated mode
            print(f"Fetching online wallpaper for {mon_id} ({target_w}x{target_h}) from: {random_wp_source}...")
            url = get_wallpaper_url(random_wp_source, target_w, target_h)
            headers = {'User-Agent': 'Mozilla/5.0'}
            req = urllib.request.Request(url, headers=headers)

            os.makedirs(APP_DIR, exist_ok=True)
            mon_hash = monitor_id_hash(mon_id)
            mon_wp_path = os.path.join(APP_DIR, f"random_wallpaper_{mon_hash}.jpg")
            mon_depth_path = os.path.join(APP_DIR, f"wallpaper_depth_{mon_hash}.png")

            with urllib.request.urlopen(req) as response:
                with open(mon_wp_path, 'wb') as out_file:
                    out_file.write(response.read())

            if depth_engine_instance is None:
                from depth_engine import DepthEngine
                depth_engine_instance = DepthEngine()

            if "Salient Subject" in cutout_mode:
                model_type = "u2net" if "176MB" in cutout_mode else "u2netp"
                u2net_path = os.path.join(APP_DIR, "u2net.onnx" if model_type == "u2net" else "u2netp.onnx")
                if not os.path.exists(u2net_path):
                    from depth_engine import download_u2net
                    download_u2net(model_type)
                depth = depth_engine_instance.compute_subject_mask(mon_wp_path, model_type)
            else:
                depth = depth_engine_instance.compute_depth(mon_wp_path)

            Image.fromarray(depth).save(mon_depth_path)

            # Cache in gallery
            try:
                os.makedirs(GALLERY_DIR, exist_ok=True)
                os.makedirs(GALLERY_DEPTH_DIR, exist_ok=True)
                with open(mon_wp_path, 'rb') as f:
                    h = hashlib.sha256(f.read()).hexdigest()
                cached_wp = os.path.join(GALLERY_DIR, f"{h}.png")
                cached_depth = os.path.join(GALLERY_DEPTH_DIR, f"{h}.png")
                if not os.path.exists(cached_wp):
                    shutil.copy(mon_wp_path, cached_wp)
                if not os.path.exists(cached_depth):
                    shutil.copy(mon_depth_path, cached_depth)
            except Exception as cache_err:
                print("Failed to cache in gallery:", cache_err)

            profile["wallpaper_path"] = mon_wp_path
            profile["depth_map_path"] = mon_depth_path

            # Automatically optimize depth clock layout per monitor at native resolution
            try:
                opt = auto_optimize_depth_clock(
                    Image.open(mon_wp_path),
                    Image.fromarray(depth),
                    target_w,
                    target_h,
                )
                profile.update(opt)
                print(f"Auto-optimized layout for {mon_id}:", opt)
            except Exception as opt_err:
                print("Auto-optimization warning:", opt_err)

        os.makedirs(APP_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w") as f:
            json.dump(config, f, indent=4)

        print("Random wallpaper processed and saved.")
        render_and_apply(wallpaper_manager=mgr)
    except Exception as e:
        print("Error fetching random wallpaper:", e)
    finally:
        if owns_manager:
            mgr.close()
        _rotation_lock.release()

# Tray actions
def on_quit(icon, item):
    global running
    running = False
    icon.stop()
    os._exit(0)

def on_toggle_pause(icon, item):
    global paused
    paused = not paused
    print("Daemon paused:", paused)

def on_launch_settings(icon, item):
    if sys.executable.lower().endswith("python.exe") or sys.executable.lower().endswith("pythonw.exe"):
        script_dir = os.path.dirname(os.path.abspath(__file__))
        cmd = ["python", os.path.join(script_dir, "gui.py")]
        cwd = script_dir
    else:
        cmd = [sys.executable]
        cwd = os.path.dirname(sys.executable)
    subprocess.Popen(cmd, cwd=cwd)

def on_next_wallpaper(icon, item):
    global _last_rotation_time
    _last_rotation_time = time.time()
    threading.Thread(target=trigger_random_wallpaper, daemon=True).start()

def create_tray_icon():
    # Create a simple 64x64 clock icon image on-the-fly
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    
    # Draw clock ring
    draw.ellipse((8, 8, 56, 56), fill="#2c3e50", outline="#00F2FE", width=4)
    # Draw hands
    draw.line((32, 32, 32, 18), fill="#00F2FE", width=4)
    draw.line((32, 32, 44, 32), fill="#00F2FE", width=4)
    
    # Define menu
    menu = (
        item("Configure Settings", on_launch_settings),
        item("Next Wallpaper", on_next_wallpaper),
        item("Pause Updates", on_toggle_pause, checked=lambda item: paused),
        item("Quit", on_quit)
    )
    
    icon = pystray.Icon("depthclock", image, "Depth Clock", menu)
    return icon

def compute_paused_monitors(active_monitors, fullscreen_ids, pause_policy):
    """Return the set of monitor device IDs to pause based on fullscreen coverage and pause_policy."""
    if not fullscreen_ids:
        return set()
    if pause_policy == PAUSE_ALL:
        return {m.device_id for m in active_monitors}
    return set(fullscreen_ids)

def daemon_loop(wallpaper_manager=None):
    global paused, running, _last_rotation_time

    last_minute = -1
    last_config_mtime = 0
    prev_paused_monitors = set()

    owns_manager = wallpaper_manager is None
    mgr = wallpaper_manager if wallpaper_manager is not None else DesktopWallpaperManager()

    try:
        while running:
            active_monitors = mgr.get_monitors()
            active_ids = {m.device_id for m in active_monitors}

            config_modified = False
            config = {}
            if os.path.exists(CONFIG_PATH):
                try:
                    mtime = os.path.getmtime(CONFIG_PATH)
                    if mtime > last_config_mtime:
                        last_config_mtime = mtime
                        config_modified = True
                    with open(CONFIG_PATH, "r") as f:
                        config = json.load(f)
                except Exception:
                    pass

            pause_policy = config.get("pause_policy", PAUSE_PER_DISPLAY)
            fullscreen_ids = is_fullscreen_app_active(active_monitors)
            paused_monitors = compute_paused_monitors(active_monitors, fullscreen_ids, pause_policy)

            # Log transitions into/out of fullscreen pause
            newly_paused = paused_monitors - prev_paused_monitors
            resumed_monitors = prev_paused_monitors - paused_monitors
            if newly_paused:
                print(f"Fullscreen app detected. Pausing monitors: {sorted(newly_paused)}")

            # If all active monitors are paused, wait and re-check
            if active_ids and paused_monitors >= active_ids:
                prev_paused_monitors = paused_monitors
                time.sleep(5.0)
                continue

            if resumed_monitors:
                print(f"Returned to desktop on monitors: {sorted(resumed_monitors)}. Resuming updates...")
                prev_paused_monitors = paused_monitors
                if not paused:
                    try:
                        render_and_apply(paused_monitor_ids=paused_monitors, wallpaper_manager=mgr)
                    except Exception as e:
                        print(f"Error rendering on resume: {e}")

            prev_paused_monitors = paused_monitors

            if paused:
                time.sleep(1.0)
                continue

            current_time_struct = time.localtime()
            current_minute = current_time_struct.tm_min

            # Check auto-change wallpaper interval
            if config.get("auto_change_enabled", False):
                interval_str = config.get("auto_change_interval", "1 Hour")
                interval_sec = INTERVAL_SECONDS.get(interval_str, 3600)
                now = time.time()
                if (now - _last_rotation_time) >= interval_sec:
                    print(f"Auto-change interval reached ({interval_str}). Rotating wallpaper...")
                    _last_rotation_time = now
                    threading.Thread(target=trigger_random_wallpaper, daemon=True).start()

            if current_minute != last_minute or config_modified:
                last_minute = current_minute
                print(f"Updating wallpaper: {time.strftime('%H:%M:%S')}")
                try:
                    render_and_apply(paused_monitor_ids=paused_monitors, wallpaper_manager=mgr)
                except Exception as e:
                    print(f"Error rendering: {e}")

            time.sleep(1.0)
    finally:
        if owns_manager:
            mgr.close()

# Global mutex handle to prevent garbage collection
daemon_mutex = None

def main():
    global daemon_mutex
    daemon_mutex = win32event.CreateMutex(None, False, "DepthClockDaemonMutex")
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        print("Daemon is already running. Exiting.")
        sys.exit(0)

    # Start loop in a background thread
    loop_thread = threading.Thread(target=daemon_loop, daemon=True)
    loop_thread.start()
    
    # Run tray icon on main thread (required by OS window loops)
    icon = create_tray_icon()
    icon.run()

if __name__ == "__main__":
    main()
