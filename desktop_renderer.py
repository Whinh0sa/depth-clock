import os
import time
import json
import tkinter as tk
from PIL import Image, ImageTk, ImageFilter
import win32gui
import win32con
import win32api
import win32process
import ctypes

# Enable DPI Awareness to fix resolution and positioning issues on scaled displays
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2) # PROCESS_PER_MONITOR_DPI_AWARE
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

from monitor_manager import (
    ARRANGEMENT_DUPLICATE,
    ARRANGEMENT_PER,
    ARRANGEMENT_SPAN,
    DesktopWallpaperManager,
    get_monitor_profile,
    get_virtual_bounds,
    migrate_config,
)

APP_DIR = os.path.join(os.path.expanduser("~"), ".depthclock")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")

def resize_to_fill(img, target_w, target_h):
    """
    Resizes and crops an image to fill the target dimensions,
    maintaining the original aspect ratio (mimics Windows' default "Fill" option).
    """
    img_w, img_h = img.size
    img_aspect = img_w / img_h
    target_aspect = target_w / target_h
    
    if img_aspect > target_aspect:
        # Image is wider than target aspect ratio - crop sides
        new_h = target_h
        new_w = int(new_h * img_aspect)
        img_resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        start_x = (new_w - target_w) // 2
        return img_resized.crop((start_x, 0, start_x + target_w, target_h))
    else:
        # Image is taller than target aspect ratio - crop top/bottom
        new_w = target_w
        new_h = int(new_w / img_aspect)
        img_resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        start_y = (new_h - target_h) // 2
        return img_resized.crop((0, start_y, target_w, start_y + target_h))

def get_desktop_worker_w():
    """
    Sends the magic message to Progman to spawn a WorkerW window behind the desktop icons,
    then locates and returns the exact sibling WorkerW HWND handle.
    """
    progman = win32gui.FindWindow("Progman", None)
    # Send message 0x052C to Progman
    win32gui.SendMessageTimeout(progman, 0x052C, 0, 0, win32con.SMTO_NORMAL, 1000)
    
    shell_worker = None
    
    # Enumerate windows to find the WorkerW containing SHELLDLL_DefView
    def enum_windows_callback(hwnd, extra):
        nonlocal shell_worker
        class_name = win32gui.GetClassName(hwnd)
        if class_name == "WorkerW":
            shell_dll = win32gui.FindWindowEx(hwnd, 0, "SHELLDLL_DefView", None)
            if shell_dll:
                shell_worker = hwnd
        return True

    win32gui.EnumWindows(enum_windows_callback, None)
    
    # The wallpaper WorkerW window is the sibling window immediately after shell_worker
    worker_w = None
    if shell_worker:
        worker_w = win32gui.FindWindowEx(0, shell_worker, "WorkerW", None)
        
    # Fallback to Progman if worker_w is not found
    if not worker_w:
        worker_w = progman
        
    return worker_w

class DesktopRenderer:
    def __init__(self, run_in_worker_w=True, wallpaper_manager=None):
        self.run_in_worker_w = run_in_worker_w
        self._owns_manager = wallpaper_manager is None
        self.wallpaper_manager = wallpaper_manager if wallpaper_manager is not None else DesktopWallpaperManager()

        self.monitors = self.wallpaper_manager.get_monitors()
        self.primary_monitor = self.wallpaper_manager.get_primary_monitor(self.monitors)
        self.virtual_left, self.virtual_top, self.virtual_width, self.virtual_height = get_virtual_bounds(self.monitors)

        # Retain primary dimensions for backward compatibility
        self.screen_width = self.primary_monitor.width
        self.screen_height = self.primary_monitor.height

        self.root = tk.Tk()
        self.root.title("Depth Clock Desktop Window")

        # Make borderless and span the entire virtual desktop
        self.root.overrideredirect(True)
        self.root.configure(bg="black")
        self.root.geometry(
            f"{self.virtual_width}x{self.virtual_height}{self.virtual_left:+d}{self.virtual_top:+d}"
        )

        # Create one canvas region per active monitor placed at its RECT relative to virtual origin
        self.monitor_surfaces = {}
        self._build_monitor_surfaces()

        # Optional spanned canvas used when arrangement == "span"
        self.span_surface = None

        # Set up Win32 window properties
        self.root.update() # Force window creation to get valid HWND
        self.hwnd = self.root.winfo_id()

        if self.run_in_worker_w:
            parent_hwnd = get_desktop_worker_w()
            win32gui.SetParent(self.hwnd, parent_hwnd)

            # Apply WS_CHILD style and remove WS_POPUP so it behaves correctly as a desktop child
            style = win32gui.GetWindowLong(self.hwnd, win32con.GWL_STYLE)
            style = (style & ~win32con.WS_POPUP) | win32con.WS_CHILD
            win32gui.SetWindowLong(self.hwnd, win32con.GWL_STYLE, style)

            # Position at (0, 0) inside WorkerW covering the full virtual desktop
            win32gui.SetWindowPos(
                self.hwnd, 0, 0, 0, self.virtual_width, self.virtual_height,
                win32con.SWP_NOZORDER | win32con.SWP_SHOWWINDOW
            )
        else:
            # Standard click-through transparent overlay on top
            style = win32gui.GetWindowLong(self.hwnd, win32con.GWL_EXSTYLE)
            style |= win32con.WS_EX_TRANSPARENT | win32con.WS_EX_LAYERED
            win32gui.SetWindowLong(self.hwnd, win32con.GWL_EXSTYLE, style)
            # Make it top-most covering the virtual desktop
            win32gui.SetWindowPos(
                self.hwnd,
                win32con.HWND_TOPMOST,
                self.virtual_left,
                self.virtual_top,
                self.virtual_width,
                self.virtual_height,
                win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW
            )

        self.load_config_and_render()
        self.update_clock()

    def _build_monitor_surfaces(self):
        for mon in self.monitors:
            rel_x = mon.left - self.virtual_left
            rel_y = mon.top - self.virtual_top
            canvas = tk.Canvas(
                self.root,
                width=mon.width,
                height=mon.height,
                bd=0,
                highlightthickness=0,
                bg="black"
            )
            canvas.place(x=rel_x, y=rel_y, width=mon.width, height=mon.height)
            self.monitor_surfaces[mon.device_id] = {
                "monitor": mon,
                "canvas": canvas,
                "rel_x": rel_x,
                "rel_y": rel_y,
                "bg_photo": None,
                "fg_photo": None,
                "bg_item": None,
                "fg_item": None,
                "clock_item": None,
                "time_format": "%H:%M",
                "format_24h": True,
            }

    def _ensure_span_surface(self):
        if self.span_surface is None:
            canvas = tk.Canvas(
                self.root,
                width=self.virtual_width,
                height=self.virtual_height,
                bd=0,
                highlightthickness=0,
                bg="black"
            )
            self.span_surface = {
                "canvas": canvas,
                "bg_photo": None,
                "fg_photo": None,
                "bg_item": None,
                "fg_item": None,
                "clock_item": None,
                "time_format": "%H:%M",
                "format_24h": True,
            }
        self.span_surface["canvas"].place(x=0, y=0, width=self.virtual_width, height=self.virtual_height)
        return self.span_surface

    def _render_surface(self, surface, profile, target_w, target_h):
        wallpaper_path = profile.get("wallpaper_path", "")
        depth_map_path = profile.get("depth_map_path", "")
        threshold = profile.get("threshold", 128)
        blur_radius = profile.get("blur_radius", 2)

        clock_font = profile.get("font_family", "Outfit")
        clock_size = profile.get("font_size", 90)
        clock_color = profile.get("color", "#ffffff")
        if "pos_x_ratio" in profile:
            clock_x = int(target_w * profile.get("pos_x_ratio", 0.5))
        else:
            clock_x = int(profile.get("pos_x", target_w / 2))
        if "pos_y_ratio" in profile:
            clock_y = int(target_h * profile.get("pos_y_ratio", 0.3))
        else:
            clock_y = int(profile.get("pos_y", target_h / 3))

        format_24h = profile.get("format_24h", True)
        surface["format_24h"] = format_24h
        surface["time_format"] = "%H:%M" if format_24h else "%I:%M %p"

        if not wallpaper_path or not os.path.exists(wallpaper_path):
            return

        canvas = surface["canvas"]
        wp_raw = Image.open(wallpaper_path).convert("RGBA")
        wp_img = resize_to_fill(wp_raw, target_w, target_h)
        surface["bg_photo"] = ImageTk.PhotoImage(wp_img)

        if surface["bg_item"]:
            canvas.itemconfig(surface["bg_item"], image=surface["bg_photo"])
        else:
            surface["bg_item"] = canvas.create_image(0, 0, anchor="nw", image=surface["bg_photo"])

        font_tuple = (clock_font, -clock_size, "bold")
        if surface["clock_item"]:
            canvas.coords(surface["clock_item"], clock_x, clock_y)
            canvas.itemconfig(surface["clock_item"], font=font_tuple, fill=clock_color)
        else:
            surface["clock_item"] = canvas.create_text(
                clock_x,
                clock_y,
                text="",
                font=font_tuple,
                fill=clock_color,
                anchor="center"
            )

        if depth_map_path and os.path.exists(depth_map_path):
            depth_raw = Image.open(depth_map_path).convert("L")
            depth_img = resize_to_fill(depth_raw, target_w, target_h)

            mask = depth_img.point(lambda p: 255 if p >= threshold else 0)
            if blur_radius > 0:
                mask = mask.filter(ImageFilter.GaussianBlur(blur_radius))

            fg_img = wp_img.copy()
            fg_img.putalpha(mask)
            surface["fg_photo"] = ImageTk.PhotoImage(fg_img)

            if surface["fg_item"]:
                canvas.itemconfig(surface["fg_item"], image=surface["fg_photo"])
            else:
                surface["fg_item"] = canvas.create_image(0, 0, anchor="nw", image=surface["fg_photo"])

            canvas.tag_raise(surface["fg_item"])

    def load_config_and_render(self):
        if not os.path.exists(CONFIG_PATH):
            return

        try:
            with open(CONFIG_PATH, "r") as f:
                raw_config = json.load(f)
        except Exception as e:
            print(f"Error loading config: {e}")
            return

        config = migrate_config(raw_config, primary_monitor_id=self.primary_monitor.device_id)
        arrangement = config.get("arrangement", ARRANGEMENT_PER)

        if arrangement == ARRANGEMENT_SPAN:
            for surface in self.monitor_surfaces.values():
                surface["canvas"].place_forget()
            span_surface = self._ensure_span_surface()
            primary_profile = get_monitor_profile(config, self.primary_monitor.device_id)
            self._render_surface(span_surface, primary_profile, self.virtual_width, self.virtual_height)
            return

        if self.span_surface is not None:
            self.span_surface["canvas"].place_forget()

        primary_profile = get_monitor_profile(config, self.primary_monitor.device_id)
        for mon_id, surface in self.monitor_surfaces.items():
            mon = surface["monitor"]
            surface["canvas"].place(
                x=surface["rel_x"],
                y=surface["rel_y"],
                width=mon.width,
                height=mon.height
            )
            if arrangement == ARRANGEMENT_DUPLICATE:
                profile = primary_profile
            else:
                profile = get_monitor_profile(config, mon_id)
            self._render_surface(surface, profile, mon.width, mon.height)

    def update_clock(self):
        surfaces = list(self.monitor_surfaces.values())
        if self.span_surface is not None:
            surfaces.append(self.span_surface)

        for surface in surfaces:
            if surface.get("clock_item"):
                current_time = time.strftime(surface.get("time_format", "%H:%M"))
                if current_time.startswith("0") and not surface.get("format_24h", True):
                    current_time = current_time[1:]
                surface["canvas"].itemconfig(surface["clock_item"], text=current_time)

        # Re-check config changes periodically (every 2 seconds)
        if hasattr(self, '_last_config_check') and time.time() - self._last_config_check > 2.0:
            self.load_config_and_render()
            self._last_config_check = time.time()
        elif not hasattr(self, '_last_config_check'):
            self._last_config_check = time.time()

        # Update every second
        self.root.after(1000, self.update_clock)

    def close(self):
        if self._owns_manager and self.wallpaper_manager is not None:
            self.wallpaper_manager.close()

    def start(self):
        try:
            self.root.mainloop()
        finally:
            self.close()

if __name__ == "__main__":
    renderer = DesktopRenderer()
    renderer.start()
