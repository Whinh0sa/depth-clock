import os
import json
import queue
import threading
import time
import random
import urllib.request
import numpy as np
import tkinter as tk
from tkinter import filedialog
from PIL import Image, ImageTk, ImageFilter, ImageDraw, ImageFont
import customtkinter as ctk
import win32api
import win32con
import win32event
import winerror
import ctypes
import winreg
import sys
import zipfile
import shutil
import hashlib

# Enable DPI Awareness to fix resolution and positioning issues on scaled displays
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2) # PROCESS_PER_MONITOR_DPI_AWARE
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

from depth_engine import DepthEngine, download_model, APP_DIR, MODEL_PATH

CONFIG_PATH = os.path.join(APP_DIR, "config.json")
RANDOM_WP_PATH = os.path.join(APP_DIR, "random_wallpaper.jpg")
GALLERY_DIR = os.path.join(APP_DIR, "gallery")
GALLERY_DEPTH_DIR = os.path.join(APP_DIR, "gallery_depth")

PREMIUM_COLORS = [
    "#FFFFFF", # White
    "#F5F5F7", # Silver/Grey
    "#00F2FE", # Electric Blue
    "#FF5E62", # Coral Pink
    "#FAD961", # Sunrise Gold
    "#B3FF66", # Neon Lime
    "#EC008C", # Magenta
    "#FF9933"  # Vibrant Orange
]

from wallpaper_sources import CURATED_WALLPAPERS, WALLPAPER_SOURCE_OPTIONS, get_wallpaper_url
from auto_optimizer import get_available_fonts, auto_optimize_depth_clock



def get_file_hash(filepath):
    try:
        with open(filepath, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()
    except:
        return str(int(time.time()))

def get_dominant_colors(image_path, num_colors=5):
    try:
        img = Image.open(image_path).convert("RGB")
        img = img.resize((100, 100))
        colors = img.getcolors(10000)
        if not colors:
            return []
            
        colors_sorted = sorted(colors, key=lambda x: x[0], reverse=True)
        
        hex_colors = []
        for count, rgb in colors_sorted:
            if sum(rgb) < 50:
                continue
                
            hex_val = f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"
            
            is_similar = False
            for existing in hex_colors:
                r2 = int(existing[1:3], 16)
                g2 = int(existing[3:5], 16)
                b2 = int(existing[5:7], 16)
                dist = ((rgb[0] - r2)**2 + (rgb[1] - g2)**2 + (rgb[2] - b2)**2)**0.5
                if dist < 45:
                    is_similar = True
                    break
            if not is_similar:
                hex_colors.append(hex_val)
                if len(hex_colors) >= num_colors:
                    break
        return hex_colors
    except Exception as e:
        print("Error extracting dominant colors:", e)
        return []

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

# Set theme
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

class DepthClockGUI(ctk.CTk):
    def __init__(self):
        super().__init__()
        
        self.title("Windows Depth Clock - Settings")
        self.geometry("1120x720")
        self.resizable(False, False)
        
        # Ensure gallery subfolders exist
        os.makedirs(GALLERY_DIR, exist_ok=True)
        os.makedirs(GALLERY_DEPTH_DIR, exist_ok=True)
        
        # Initialize default values
        self.wallpaper_path = ""
        self.depth_map = None
        self.raw_wp_image = None
        self.raw_depth_image = None
        self.engine = None
        self.renderer_process = None
        self.suggested_buttons = []
        self.gallery_buttons = []
        self.download_cancel_event = threading.Event()
        self._download_lock = threading.Lock()
        self._download_in_progress = False
        self._progress_indeterminate = False
        self._retry_action = None
        self._ui_queue = queue.Queue()
        
        # Fetch screen size
        self.screen_w = win32api.GetSystemMetrics(0)
        self.screen_h = win32api.GetSystemMetrics(1)
        
        # Calculate preview canvas dimensions to exactly match screen aspect ratio
        screen_aspect = self.screen_w / self.screen_h
        self.preview_canvas_w = 620
        self.preview_canvas_h = int(self.preview_canvas_w / screen_aspect)
        
        self.config_data = {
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
            "sync_lockscreen": False,
            "auto_color": False,
            "cutout_mode": "Gradient Depth (MiDaS)",
            "auto_change_enabled": False,
            "auto_change_interval": "1 Hour",
            "change_mode": "Online Curated",
            "random_wp_source": "Picsum Photos (Random)"
        }
        
        self.load_saved_config()
        self.create_widgets()
        self.after(20, self._poll_ui_queue)
        
        # Start engine loading thread
        self.start_engine_initialization()
        
    def load_saved_config(self):
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r") as f:
                    saved = json.load(f)
                    self.config_data.update(saved)
                    self.wallpaper_path = self.config_data["wallpaper_path"]
            except Exception as e:
                print("Failed to load config:", e)

    def save_config(self):
        os.makedirs(APP_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w") as f:
            json.dump(self.config_data, f, indent=4)
            
    def _drain_ui_queue(self):
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        while True:
            try:
                func = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                if self.winfo_exists():
                    func()
            except tk.TclError:
                pass

    def _poll_ui_queue(self):
        self._drain_ui_queue()
        try:
            if self.winfo_exists():
                self.after(20, self._poll_ui_queue)
        except tk.TclError:
            pass

    def _schedule_ui(self, func):
        self._ui_queue.put(func)
        if threading.current_thread() is threading.main_thread():
            try:
                self.after(0, self._drain_ui_queue)
            except tk.TclError:
                pass

    def _stop_indeterminate_progress(self):
        if self._progress_indeterminate:
            try:
                self.download_progress_bar.stop()
            except Exception:
                pass
            self._progress_indeterminate = False

    def _show_download_progress(self):
        def _apply():
            self._stop_indeterminate_progress()
            self.download_progress_bar.configure(mode="determinate")
            self.download_progress_bar.set(0)
            self.retry_download_btn.pack_forget()
            self.download_progress_bar.pack(fill="x", pady=(0, 6))
            self.download_btn_frame.pack(fill="x")
            self.cancel_download_btn.configure(state="normal", text="Cancel")
            self.cancel_download_btn.pack(side="left")
            if not self.download_controls_frame.winfo_ismapped():
                self.download_controls_frame.pack(fill="x", padx=15, pady=(0, 10), after=self.status_label)
        self._schedule_ui(_apply)

    def _show_download_retry(self):
        def _apply():
            self._stop_indeterminate_progress()
            self.download_progress_bar.pack_forget()
            self.cancel_download_btn.pack_forget()
            self.download_btn_frame.pack(fill="x")
            self.retry_download_btn.configure(state="normal")
            self.retry_download_btn.pack(side="left")
            if not self.download_controls_frame.winfo_ismapped():
                self.download_controls_frame.pack(fill="x", padx=15, pady=(0, 10), after=self.status_label)
        self._schedule_ui(_apply)

    def _hide_download_controls(self):
        def _apply():
            self._stop_indeterminate_progress()
            self.download_progress_bar.pack_forget()
            self.cancel_download_btn.pack_forget()
            self.retry_download_btn.pack_forget()
            self.download_btn_frame.pack_forget()
            self.download_controls_frame.pack_forget()
        self._schedule_ui(_apply)

    def start_engine_initialization(self):
        with self._download_lock:
            if self._download_in_progress:
                return False
            self._download_in_progress = True
            self.download_cancel_event.clear()
        self._retry_action = None
        self._hide_download_controls()
        threading.Thread(target=self.initialize_depth_engine, daemon=True).start()
        return True

    def cancel_download(self):
        self.download_cancel_event.set()
        self.set_status("Cancelling download...")
        self._schedule_ui(lambda: self.cancel_download_btn.configure(state="disabled", text="Cancelling..."))

    def retry_download(self):
        action = self._retry_action
        if action is None or action == "init" or self.engine is None:
            self.start_engine_initialization()
        elif isinstance(action, tuple) and action[0] == "process_wallpaper":
            img_path = action[1]
            if img_path and os.path.exists(img_path):
                self._hide_download_controls()
                self.process_wallpaper(img_path)

    def initialize_depth_engine(self):
        saved_wp_to_process = None
        try:
            self.set_status("Checking model status...")
            if not os.path.exists(MODEL_PATH):
                self.download_cancel_event.clear()
                self._show_download_progress()
                self.set_status("Downloading 3D Depth Model (approx 58MB)...")
                success = download_model(
                    self.update_download_progress,
                    cancel_event=self.download_cancel_event,
                )
                if not success:
                    self._retry_action = "init"
                    if self.download_cancel_event.is_set():
                        self.set_status("Model download cancelled. Click Retry to try again.")
                    else:
                        self.set_status("Model download failed. Check your connection and click Retry.")
                    self._show_download_retry()
                    return
                self._hide_download_controls()

            self.set_status("Loading 3D Engine...")
            self.engine = DepthEngine()
            self._retry_action = None
            self._hide_download_controls()
            self.set_status("Engine ready.")
            self.enable_controls(True)

            if self.wallpaper_path and os.path.exists(self.wallpaper_path):
                saved_wp_to_process = self.wallpaper_path
        except Exception as e:
            err_msg = str(e)
            self._retry_action = "init"
            self.set_status(f"Error loading model: {err_msg}")
            self._show_download_retry()
        finally:
            with self._download_lock:
                self._download_in_progress = False

        if saved_wp_to_process:
            self._schedule_ui(lambda p=saved_wp_to_process: self.process_wallpaper(p))
            
    def update_download_progress(self, downloaded_bytes, total_bytes=0):
        def _apply(dl=downloaded_bytes, total=total_bytes):
            downloaded_mb = dl / (1024 * 1024)
            if total and total > 0:
                total_mb = total / (1024 * 1024)
                fraction = max(0.0, min(1.0, dl / total))
                percent = int(fraction * 100)
                self._stop_indeterminate_progress()
                self.download_progress_bar.configure(mode="determinate")
                self.download_progress_bar.set(fraction)
                self.status_label.configure(
                    text=f"Downloading AI weights: {percent}% ({downloaded_mb:.1f} / {total_mb:.1f} MB)"
                )
            else:
                if not self._progress_indeterminate:
                    self.download_progress_bar.configure(mode="indeterminate")
                    self.download_progress_bar.start()
                    self._progress_indeterminate = True
                self.status_label.configure(
                    text=f"Downloading AI weights: {downloaded_mb:.1f} MB"
                )
        self._schedule_ui(_apply)
        
    def set_status(self, text):
        self._schedule_ui(lambda t=text: self.status_label.configure(text=t))
        
    def enable_controls(self, state):
        def _apply(s=state):
            val = "normal" if s else "disabled"
            self.select_wp_btn.configure(state=val)
            self.rand_wp_btn.configure(state=val)
            self.import_pkg_btn.configure(state=val)
            self.export_pkg_btn.configure(state=val)
            self.auto_layout_btn.configure(state=val)
            self.rand_style_btn.configure(state=val)
            self.save_img_btn.configure(state=val)
        self._schedule_ui(_apply)
        
    def is_startup_enabled(self):
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ)
            try:
                winreg.QueryValueEx(key, "DepthClock")
                return True
            except FileNotFoundError:
                return False
            finally:
                winreg.CloseKey(key)
        except:
            return False
            
    def set_startup(self, enabled):
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        script_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "depth_clock.py"))
        
        if sys.executable.endswith("python.exe"):
            pythonw_exe = sys.executable.lower().replace("python.exe", "pythonw.exe")
            cmd_str = f'"{pythonw_exe}" "{script_path}" --daemon'
        else:
            cmd_str = f'"{sys.executable}" --daemon'
            
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE)
            if enabled:
                winreg.SetValueEx(key, "DepthClock", 0, winreg.REG_SZ, cmd_str)
                print("Registered startup boot hook.")
            else:
                try:
                    winreg.DeleteValue(key, "DepthClock")
                    print("Deregistered startup boot hook.")
                except FileNotFoundError:
                    pass
            winreg.CloseKey(key)
        except Exception as e:
            print("Failed to update startup configuration registry:", e)
        
    def create_widgets(self):
        # Left Panel (Controls)
        left_panel = ctk.CTkScrollableFrame(self, width=420)
        left_panel.pack(side="left", fill="y", padx=15, pady=15)
        
        title_label = ctk.CTkLabel(left_panel, text="Depth Clock", font=("Segoe UI", 24, "bold"))
        title_label.pack(anchor="w", padx=15, pady=(15, 5))
        
        self.status_label = ctk.CTkLabel(
            left_panel,
            text="Initializing...",
            font=("Segoe UI", 12, "italic"),
            text_color="gray",
            wraplength=380,
            justify="left",
        )
        self.status_label.pack(anchor="w", padx=15, pady=(0, 10))

        # Download progress and cancel/retry controls (hidden when idle)
        self.download_controls_frame = ctk.CTkFrame(left_panel, fg_color="transparent")
        self.download_progress_bar = ctk.CTkProgressBar(self.download_controls_frame)
        self.download_progress_bar.set(0)
        self.download_btn_frame = ctk.CTkFrame(self.download_controls_frame, fg_color="transparent")
        self.cancel_download_btn = ctk.CTkButton(
            self.download_btn_frame,
            text="Cancel",
            width=110,
            fg_color="#c0392b",
            hover_color="#96281b",
            command=self.cancel_download,
        )
        self.retry_download_btn = ctk.CTkButton(
            self.download_btn_frame,
            text="Retry",
            width=110,
            command=self.retry_download,
        )
        
        # Wallpaper Action Buttons
        wp_btn_frame = ctk.CTkFrame(left_panel, fg_color="transparent")
        wp_btn_frame.pack(fill="x", padx=15, pady=2)
        
        self.select_wp_btn = ctk.CTkButton(wp_btn_frame, text="Choose Wallpaper", width=180, command=self.choose_wallpaper, state="disabled")
        self.select_wp_btn.pack(side="left", padx=(0, 10))
        
        self.rand_wp_btn = ctk.CTkButton(wp_btn_frame, text="Random Wallpaper", width=180, fg_color="transparent", border_width=1, text_color=("gray10", "#DCE4EE"), command=self.fetch_random_wallpaper, state="disabled")
        self.rand_wp_btn.pack(side="right")
        
        # Wallpaper Source Selector
        ctk.CTkLabel(left_panel, text="Wallpaper Source", font=("Segoe UI", 12)).pack(anchor="w", padx=15, pady=(5, 2))
        self.wp_source_dropdown = ctk.CTkComboBox(left_panel, width=380, values=WALLPAPER_SOURCE_OPTIONS, command=self.on_wp_source_changed)
        saved_source = self.config_data.get("random_wp_source", "Picsum Photos (Random)")
        if saved_source not in WALLPAPER_SOURCE_OPTIONS:
            saved_source = "Picsum Photos (Random)"
        self.wp_source_dropdown.set(saved_source)
        self.wp_source_dropdown.pack(fill="x", padx=15, pady=2)
        
        # Tabview for styling properties
        tabview = ctk.CTkTabview(left_panel)
        tabview.pack(fill="both", expand=True, padx=10, pady=5)
        
        depth_tab = tabview.add("Depth")
        clock_tab = tabview.add("Clock Style")
        position_tab = tabview.add("Clock Pos")
        self.gallery_tab = tabview.add("Gallery")
        
        # Configure Tabview callbacks to refresh gallery when opened
        tabview.configure(command=self.on_tab_changed)
        
        # --- DEPTH TAB ---
        ctk.CTkLabel(depth_tab, text="Outline Cutout Mode", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(5, 2))
        self.cutout_mode_dropdown = ctk.CTkComboBox(depth_tab, values=["Gradient Depth (MiDaS)", "Salient Subject (U-2-Netp - 4.7MB)", "Salient Subject (U-2-Net - 176MB)"], command=self.on_cutout_mode_changed)
        saved_mode = self.config_data.get("cutout_mode", "Gradient Depth (MiDaS)")
        if saved_mode == "Salient Subject (U-2-Net)":
            saved_mode = "Salient Subject (U-2-Netp - 4.7MB)"
        self.cutout_mode_dropdown.set(saved_mode)
        self.cutout_mode_dropdown.pack(fill="x", pady=5)
        
        ctk.CTkLabel(depth_tab, text="Foreground Threshold", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(10, 5))
        self.threshold_slider = ctk.CTkSlider(depth_tab, from_=0, to=255, command=self.on_threshold_changed)
        self.threshold_slider.set(self.config_data["threshold"])
        self.threshold_slider.pack(fill="x", pady=5)
        
        self.threshold_val_lbl = ctk.CTkLabel(depth_tab, text=f"Value: {self.config_data['threshold']}", font=("Segoe UI", 12))
        self.threshold_val_lbl.pack(anchor="e")
        
        ctk.CTkLabel(depth_tab, text="Edge Softness (Blur)", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(10, 5))
        self.blur_slider = ctk.CTkSlider(depth_tab, from_=0, to=10, command=self.on_blur_changed)
        self.blur_slider.set(self.config_data["blur_radius"])
        self.blur_slider.pack(fill="x", pady=5)
        
        self.blur_val_lbl = ctk.CTkLabel(depth_tab, text=f"Radius: {self.config_data['blur_radius']}px", font=("Segoe UI", 12))
        self.blur_val_lbl.pack(anchor="e")
        
        ctk.CTkLabel(depth_tab, text="Edge Detail (Smoothstep Width)", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(10, 5))
        self.transition_slider = ctk.CTkSlider(depth_tab, from_=1, to=50, command=self.on_transition_changed)
        self.transition_slider.set(self.config_data.get("transition_width", 10))
        self.transition_slider.pack(fill="x", pady=5)
        
        self.transition_val_lbl = ctk.CTkLabel(depth_tab, text=f"Width: {self.config_data.get('transition_width', 10)}px", font=("Segoe UI", 12))
        self.transition_val_lbl.pack(anchor="e")
        
        # --- CLOCK STYLE TAB ---
        ctk.CTkLabel(clock_tab, text="Font Family", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(5, 5))
        self.available_fonts = get_available_fonts()
        self.font_combobox = ctk.CTkComboBox(clock_tab, values=self.available_fonts, command=self.on_font_changed)
        saved_font = self.config_data.get("font_family", "Segoe UI")
        if saved_font not in self.available_fonts:
            saved_font = self.available_fonts[0]
        self.font_combobox.set(saved_font)
        self.font_combobox.pack(fill="x", pady=5)
        
        ctk.CTkLabel(clock_tab, text="Font Size", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(5, 5))
        self.font_size_slider = ctk.CTkSlider(clock_tab, from_=10, to=500, command=self.on_size_changed)
        self.font_size_slider.set(self.config_data["font_size"])
        self.font_size_slider.pack(fill="x", pady=5)
        
        self.font_size_val_lbl = ctk.CTkLabel(clock_tab, text=f"{self.config_data['font_size']} px", font=("Segoe UI", 12))
        self.font_size_val_lbl.pack(anchor="e")
        
        # Font Color Presets
        ctk.CTkLabel(clock_tab, text="Font Color Presets", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(5, 2))
        color_frame = ctk.CTkFrame(clock_tab, fg_color="transparent")
        color_frame.pack(fill="x", pady=2)
        
        for color_code in PREMIUM_COLORS:
            btn = ctk.CTkButton(
                color_frame, 
                text="", 
                width=24, 
                height=24, 
                fg_color=color_code, 
                hover_color=color_code, 
                corner_radius=12,
                command=lambda c=color_code: self.on_color_selected(c)
            )
            btn.pack(side="left", padx=3)
            
        self.suggested_label = ctk.CTkLabel(clock_tab, text="Suggested Wallpaper Colors", font=("Segoe UI", 13, "bold"))
        self.suggested_label.pack(anchor="w", pady=(5, 2))
        self.suggested_color_frame = ctk.CTkFrame(clock_tab, fg_color="transparent")
        self.suggested_color_frame.pack(fill="x", pady=2)
        
        # --- CLOCK POS TAB ---
        ctk.CTkLabel(position_tab, text="Horizontal Position (X)", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(10, 5))
        self.pos_x_slider = ctk.CTkSlider(position_tab, from_=-1.0, to=2.0, command=self.on_pos_x_changed)
        self.pos_x_slider.set(self.config_data["pos_x_ratio"])
        self.pos_x_slider.pack(fill="x", pady=5)
        
        ctk.CTkLabel(position_tab, text="Vertical Position (Y)", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(10, 5))
        self.pos_y_slider = ctk.CTkSlider(position_tab, from_=-1.0, to=2.0, command=self.on_pos_y_changed)
        self.pos_y_slider.set(self.config_data["pos_y_ratio"])
        self.pos_y_slider.pack(fill="x", pady=5)
        
        ctk.CTkLabel(position_tab, text="Date Vertical Offset (Y)", font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(10, 5))
        self.date_y_offset_slider = ctk.CTkSlider(position_tab, from_=-1.0, to=1.0, command=self.on_date_y_offset_changed)
        self.date_y_offset_slider.set(self.config_data.get("date_y_offset_ratio", -0.074))
        self.date_y_offset_slider.pack(fill="x", pady=5)
        
        # --- GALLERY TAB ---
        ctk.CTkLabel(self.gallery_tab, text="Wallpaper History", font=("Segoe UI", 14, "bold")).pack(anchor="w", pady=(5, 5))
        self.gallery_hint = ctk.CTkLabel(self.gallery_tab, text="Click a thumbnail to load a past design instantly (no wait):", font=("Segoe UI", 11, "italic"), text_color="gray")
        self.gallery_hint.pack(anchor="w", pady=(0, 5))
        
        # Sub-container frame inside the scrollable left panel gallery tab
        self.gallery_grid_frame = ctk.CTkFrame(self.gallery_tab, fg_color="transparent")
        self.gallery_grid_frame.pack(fill="both", expand=True, pady=5)
        
        # Right Panel (Preview & Action Hub)
        right_panel = ctk.CTkFrame(self)
        right_panel.pack(side="right", fill="both", expand=True, padx=15, pady=15)
        
        preview_title = ctk.CTkLabel(right_panel, text="3D Depth Preview", font=("Segoe UI", 16, "bold"))
        preview_title.pack(anchor="w", padx=15, pady=(15, 5))
        
        # Drag to position instruction
        drag_hint = ctk.CTkLabel(right_panel, text="💡 Tip: Click and drag anywhere on the screen below to position the clock!", font=("Segoe UI", 12, "italic"), text_color="#3498db")
        drag_hint.pack(anchor="w", padx=15, pady=(0, 5))
        
        # Interactive Tkinter Canvas
        self.preview_canvas = tk.Canvas(
            right_panel, 
            width=self.preview_canvas_w, 
            height=self.preview_canvas_h, 
            bg="black", 
            bd=0, 
            highlightthickness=0
        )
        self.preview_canvas.pack(padx=15, pady=5)
        
        self.preview_canvas.bind("<Button-1>", self.on_canvas_click)
        self.preview_canvas.bind("<B1-Motion>", self.on_canvas_drag)
        
        # System & Time Options Grid (below canvas)
        sys_options_frame = ctk.CTkFrame(right_panel, fg_color="transparent")
        sys_options_frame.pack(fill="x", padx=15, pady=5)
        
        self.format_switch = ctk.CTkSwitch(sys_options_frame, text="24-Hour Format", command=self.on_format_changed)
        if self.config_data["format_24h"]:
            self.format_switch.select()
        else:
            self.format_switch.deselect()
        self.format_switch.grid(row=0, column=0, sticky="w", padx=10, pady=4)
        
        self.date_switch = ctk.CTkSwitch(sys_options_frame, text="Show Date", command=self.on_date_changed)
        if self.config_data.get("show_date", True):
            self.date_switch.select()
        else:
            self.date_switch.deselect()
        self.date_switch.grid(row=0, column=1, sticky="w", padx=10, pady=4)
        
        self.auto_color_switch = ctk.CTkSwitch(sys_options_frame, text="Auto Color Matching", command=self.on_auto_color_changed)
        if self.config_data.get("auto_color", False):
            self.auto_color_switch.select()
        else:
            self.auto_color_switch.deselect()
        self.auto_color_switch.grid(row=0, column=2, sticky="w", padx=10, pady=4)
        
        self.sync_lockscreen_switch = ctk.CTkSwitch(sys_options_frame, text="Sync to Lockscreen", command=self.on_sync_lockscreen_changed)
        if self.config_data.get("sync_lockscreen", False):
            self.sync_lockscreen_switch.select()
        else:
            self.sync_lockscreen_switch.deselect()
        self.sync_lockscreen_switch.grid(row=1, column=0, sticky="w", padx=10, pady=4)
        
        self.startup_switch = ctk.CTkSwitch(sys_options_frame, text="Run on Windows Startup", command=self.on_startup_changed)
        if self.is_startup_enabled():
            self.startup_switch.select()
        else:
            self.startup_switch.deselect()
        self.startup_switch.grid(row=1, column=1, sticky="w", padx=10, pady=4)
        
        self.auto_change_switch = ctk.CTkSwitch(sys_options_frame, text="Auto-Change Wallpaper", command=self.on_auto_change_toggled)
        if self.config_data.get("auto_change_enabled", False):
            self.auto_change_switch.select()
        else:
            self.auto_change_switch.deselect()
        self.auto_change_switch.grid(row=1, column=2, sticky="w", padx=10, pady=4)

        # Row 2: Interval and Mode
        auto_opts_frame = ctk.CTkFrame(sys_options_frame, fg_color="transparent")
        auto_opts_frame.grid(row=2, column=0, columnspan=3, sticky="we", padx=10, pady=(4, 2))
        
        ctk.CTkLabel(auto_opts_frame, text="Rotate Every:", font=("Segoe UI", 12)).pack(side="left", padx=(0, 6))
        self.interval_dropdown = ctk.CTkComboBox(
            auto_opts_frame,
            width=130,
            values=["15 Minutes", "30 Minutes", "1 Hour", "3 Hours", "6 Hours", "12 Hours", "Daily"],
            command=self.on_interval_changed
        )
        self.interval_dropdown.set(self.config_data.get("auto_change_interval", "1 Hour"))
        self.interval_dropdown.pack(side="left", padx=(0, 16))
        
        ctk.CTkLabel(auto_opts_frame, text="Rotate Source:", font=("Segoe UI", 12)).pack(side="left", padx=(0, 6))
        self.change_mode_dropdown = ctk.CTkComboBox(
            auto_opts_frame,
            width=170,
            values=["Online Curated", "Local Gallery History"],
            command=self.on_change_mode_changed
        )
        self.change_mode_dropdown.set(self.config_data.get("change_mode", "Online Curated"))
        self.change_mode_dropdown.pack(side="left")
        
        # Action Buttons frame placed right below the System Options
        action_btn_frame = ctk.CTkFrame(right_panel, fg_color="transparent")
        action_btn_frame.pack(fill="x", padx=15, pady=10)
        
        self.import_pkg_btn = ctk.CTkButton(action_btn_frame, text="Import", width=90, fg_color="transparent", border_width=1, text_color=("gray10", "#DCE4EE"), command=self.import_depthpkg, state="disabled")
        self.import_pkg_btn.pack(side="left", padx=(0, 6))
        
        self.export_pkg_btn = ctk.CTkButton(action_btn_frame, text="Export", width=90, fg_color="transparent", border_width=1, text_color=("gray10", "#DCE4EE"), command=self.export_depthpkg, state="disabled")
        self.export_pkg_btn.pack(side="left", padx=(0, 6))
        
        self.auto_layout_btn = ctk.CTkButton(action_btn_frame, text="✨ Auto-Fit (AI)", width=105, fg_color="#1f538d", hover_color="#14375e", text_color="white", font=("Segoe UI", 12, "bold"), command=self.apply_auto_layout, state="disabled")
        self.auto_layout_btn.pack(side="left", padx=(0, 6))
        
        self.rand_style_btn = ctk.CTkButton(action_btn_frame, text="Random Style", width=95, fg_color="transparent", border_width=1, text_color=("gray10", "#DCE4EE"), command=self.randomize_styles, state="disabled")
        self.rand_style_btn.pack(side="left", padx=(0, 6))
        
        self.save_img_btn = ctk.CTkButton(action_btn_frame, text="Save Image", width=85, fg_color="transparent", border_width=1, text_color=("gray10", "#DCE4EE"), command=self.save_standalone_wallpaper, state="disabled")
        self.save_img_btn.pack(side="left", padx=(0, 6))
        
        apply_btn = ctk.CTkButton(action_btn_frame, text="Apply Wallpaper", width=140, font=("Segoe UI", 13, "bold"), command=self.apply_to_desktop)
        apply_btn.pack(side="right")
        
        self.info_lbl = ctk.CTkLabel(right_panel, text="Choose a wallpaper to generate the 3D effect preview.", font=("Segoe UI", 12), text_color="gray")
        self.info_lbl.pack(pady=(5, 0))
        
        # Warning alignment tip
        alignment_note = ctk.CTkLabel(right_panel, text="* Actual desktop alignment matches preview exactly via screen aspect ratios.", font=("Segoe UI", 11, "italic"), text_color="gray")
        alignment_note.pack(pady=(0, 5))
        
    def on_tab_changed(self, tab_name=None):
        if tab_name == "Gallery" or (hasattr(self, 'tabview') and self.tabview.get() == "Gallery"):
            self.load_gallery_thumbnails()
            
    def load_gallery_thumbnails(self):
        # Clear previous widgets
        for btn in self.gallery_buttons:
            btn.destroy()
        self.gallery_buttons.clear()
        
        files = [f for f in os.listdir(GALLERY_DIR) if f.endswith(".png")]
        if not files:
            lbl = ctk.CTkLabel(self.gallery_grid_frame, text="No wallpapers in history yet.", font=("Segoe UI", 12, "italic"), text_color="gray")
            lbl.pack(pady=20)
            self.gallery_buttons.append(lbl)
            return
            
        # Display in a nice grid of 3 columns
        col = 0
        row = 0
        for f in files:
            hash_id = f.replace(".png", "")
            img_path = os.path.join(GALLERY_DIR, f)
            
            try:
                # Open image and create thumbnail
                full_img = Image.open(img_path)
                full_img.thumbnail((90, 60))
                thumb_img = ImageTk.PhotoImage(full_img)
                
                btn = ctk.CTkButton(
                    self.gallery_grid_frame,
                    image=thumb_img,
                    text="",
                    width=90,
                    height=60,
                    fg_color="transparent",
                    hover_color="#34495e",
                    command=lambda hid=hash_id: self.load_from_gallery(hid)
                )
                btn.image = thumb_img # keep reference
                btn.grid(row=row, column=col, padx=5, pady=5)
                self.gallery_buttons.append(btn)
                
                col += 1
                if col >= 3:
                    col = 0
                    row += 1
            except Exception as e:
                print(f"Error loading gallery thumbnail {f}: {e}")

    def load_from_gallery(self, hash_id):
        self.set_status("Loading wallpaper from gallery...")
        wp_path = os.path.join(GALLERY_DIR, f"{hash_id}.png")
        depth_path = os.path.join(GALLERY_DEPTH_DIR, f"{hash_id}.png")
        
        if not os.path.exists(wp_path) or not os.path.exists(depth_path):
            self.set_status("Gallery files missing.")
            return
            
        self.wallpaper_path = wp_path
        self.config_data["wallpaper_path"] = wp_path
        self.config_data["depth_map_path"] = depth_path
        self.save_config()
        
        try:
            wp_raw = Image.open(wp_path).convert("RGBA")
            depth_raw = Image.open(depth_path).convert("L")
            
            self.raw_wp_image = resize_to_fill(wp_raw, self.preview_canvas_w, self.preview_canvas_h)
            self.raw_depth_image = resize_to_fill(depth_raw, self.preview_canvas_w, self.preview_canvas_h)
            
            self.extracted_colors = get_dominant_colors(wp_path, num_colors=5)
            self.on_processing_complete()
        except Exception as e:
            self.set_status(f"Failed to load from gallery: {e}")

    def on_canvas_click(self, event):
        self.update_position_from_mouse(event)
        
    def on_canvas_drag(self, event):
        self.update_position_from_mouse(event)
        
    def update_position_from_mouse(self, event):
        if self.raw_wp_image is None:
            return
            
        x = max(0, min(event.x, self.preview_canvas_w))
        y = max(0, min(event.y, self.preview_canvas_h))
        
        rx = float(x / self.preview_canvas_w)
        ry = float(y / self.preview_canvas_h)
        
        self.config_data["pos_x_ratio"] = rx
        self.config_data["pos_y_ratio"] = ry
        
        self.pos_x_slider.set(rx)
        self.pos_y_slider.set(ry)
        
        self.save_config()
        self.update_preview()
        
    def choose_wallpaper(self):
        file_path = filedialog.askopenfilename(
            title="Select Wallpaper",
            filetypes=[("Image Files", "*.jpg *.jpeg *.png *.bmp")]
        )
        if file_path:
            self.wallpaper_path = file_path
            self.config_data["wallpaper_path"] = file_path
            self.save_config()
            self.process_wallpaper(file_path)
            
    def fetch_random_wallpaper(self):
        source_selection = self.wp_source_dropdown.get()
        self.set_status(f"Fetching online wallpaper...")
        self.enable_controls(False)
        self.info_lbl.configure(text=f"Downloading high resolution photo ({source_selection})...")
        
        def run_fetch():
            try:
                url = get_wallpaper_url(source_selection, self.screen_w, self.screen_h)
                
                headers = {'User-Agent': 'Mozilla/5.0'}
                req = urllib.request.Request(url, headers=headers)
                
                with urllib.request.urlopen(req) as response:
                    with open(RANDOM_WP_PATH, 'wb') as out_file:
                        out_file.write(response.read())
                        
                self.wallpaper_path = RANDOM_WP_PATH
                self.config_data["wallpaper_path"] = RANDOM_WP_PATH
                self.save_config()
                
                self.process_wallpaper(RANDOM_WP_PATH)
            except Exception as e:
                err_msg = str(e)
                self._schedule_ui(lambda msg=err_msg: self.info_lbl.configure(text=f"Download Error: {msg}"))
                self.set_status("Failed to fetch wallpaper.")
                self.enable_controls(True)
                
        threading.Thread(run_fetch, daemon=True).start()
        
    def apply_auto_layout(self):
        """
        AI Auto-Fit: analyzes wallpaper & depth map composition and automatically sets:
        - Optimal foreground threshold for clean edges and natural overlap
        - Optimal (X, Y) clock position so the clock peeks behind the subject with subtle 10-25% overlap
        - WCAG contrast-calculated text color (White vs Dark Charcoal)
        - Proportional font size
        """
        if not self.wallpaper_path or not os.path.exists(self.wallpaper_path):
            self.set_status("No wallpaper loaded.")
            return
            
        depth_map_path = self.config_data.get("depth_map_path", "")
        if not depth_map_path or not os.path.exists(depth_map_path):
            self.set_status("Depth map not available yet.")
            return
            
        try:
            self.set_status("AI analyzing composition & overlap...")
            wp_img = Image.open(self.wallpaper_path)
            dp_img = Image.open(depth_map_path)
            
            opt = auto_optimize_depth_clock(wp_img, dp_img, self.screen_w, self.screen_h)
            
            # Apply to config
            self.config_data["threshold"] = opt["threshold"]
            self.config_data["pos_x_ratio"] = opt["pos_x_ratio"]
            self.config_data["pos_y_ratio"] = opt["pos_y_ratio"]
            self.config_data["color"] = opt["color"]
            self.config_data["font_size"] = opt["font_size"]
            self.config_data["blur_radius"] = opt["blur_radius"]
            self.config_data["transition_width"] = opt["transition_width"]
            self.save_config()
            
            # Update GUI controls
            self.threshold_slider.set(opt["threshold"])
            self.threshold_val_lbl.configure(text=f"Value: {opt['threshold']}")
            
            self.pos_x_slider.set(opt["pos_x_ratio"])
            self.pos_y_slider.set(opt["pos_y_ratio"])
            
            self.font_size_slider.set(opt["font_size"])
            self.font_size_val_lbl.configure(text=f"{opt['font_size']} px")
            
            self.blur_slider.set(opt["blur_radius"])
            self.blur_val_lbl.configure(text=f"Radius: {opt['blur_radius']}px")
            
            self.transition_slider.set(opt["transition_width"])
            self.transition_val_lbl.configure(text=f"Width: {opt['transition_width']}px")
            
            self.update_preview()
            self.set_status("✨ Auto-Fit applied! Clock positioned with subtle depth overlap.")
            self.info_lbl.configure(text=f"AI suggested: threshold={opt['threshold']}, overlap pos=({opt['pos_x_ratio']}, {opt['pos_y_ratio']})")
        except Exception as e:
            self.set_status(f"Auto-Fit failed: {e}")

    def randomize_styles(self):
        color_pool = PREMIUM_COLORS
        if hasattr(self, 'extracted_colors') and self.extracted_colors:
            color_pool = PREMIUM_COLORS + self.extracted_colors
            
        color = random.choice(color_pool)
        self.config_data["color"] = color
        
        font_pool = getattr(self, "available_fonts", ["Segoe UI", "Arial", "Impact", "Georgia", "Courier New"])
        font = random.choice(font_pool)
        self.font_combobox.set(font)
        self.config_data["font_family"] = font
        
        size = random.randint(90, 250)
        self.font_size_slider.set(size)
        self.font_size_val_lbl.configure(text=f"{size} px")
        self.config_data["font_size"] = size
        
        pos_x_ratio = random.uniform(0.2, 0.8)
        pos_y_ratio = random.uniform(0.25, 0.75)
        self.pos_x_slider.set(pos_x_ratio)
        self.pos_y_slider.set(pos_y_ratio)
        self.config_data["pos_x_ratio"] = pos_x_ratio
        self.config_data["pos_y_ratio"] = pos_y_ratio
        
        thresh = random.randint(80, 180)
        self.threshold_slider.set(thresh)
        self.threshold_val_lbl.configure(text=f"Value: {thresh}")
        self.config_data["threshold"] = thresh
        
        blur = random.randint(1, 5)
        self.blur_slider.set(blur)
        self.blur_val_lbl.configure(text=f"Radius: {blur}px")
        self.config_data["blur_radius"] = blur
        
        trans = random.randint(5, 25)
        self.transition_slider.set(trans)
        self.transition_val_lbl.configure(text=f"Width: {trans}px")
        self.config_data["transition_width"] = trans
        
        self.save_config()
        self.update_preview()
        
    def process_wallpaper(self, img_path):
        with self._download_lock:
            if self._download_in_progress:
                return
            self._download_in_progress = True
            self.download_cancel_event.clear()

        cutout_mode = self.config_data.get("cutout_mode", "Gradient Depth (MiDaS)")
        self._retry_action = None
        self._hide_download_controls()
        self.set_status(f"Analyzing {cutout_mode}...")
        self._schedule_ui(lambda mode=cutout_mode: self.info_lbl.configure(text=f"Processing AI mask for {mode}..."))
        self.enable_controls(False)
        
        def run_inference():
            try:
                if "Salient Subject" in cutout_mode:
                    model_type = "u2net" if "176MB" in cutout_mode else "u2netp"
                    model_name = "U-2-Net (176MB)" if model_type == "u2net" else "U-2-Netp (4.7MB)"
                    u2net_path = os.path.join(APP_DIR, "u2net.onnx" if model_type == "u2net" else "u2netp.onnx")
                    if not os.path.exists(u2net_path):
                        self._show_download_progress()
                        self.set_status(f"Downloading {model_name}...")
                        from depth_engine import download_u2net
                        success = download_u2net(
                            model_type,
                            self.update_download_progress,
                            cancel_event=self.download_cancel_event,
                        )
                        if not success:
                            self._retry_action = ("process_wallpaper", img_path)
                            if self.download_cancel_event.is_set():
                                self.set_status(f"{model_name} download cancelled.")
                                self._schedule_ui(
                                    lambda mn=model_name: self.info_lbl.configure(
                                        text=f"{mn} download cancelled. Click Retry or switch cutout mode."
                                    )
                                )
                            else:
                                self.set_status(f"Failed to download {model_name}.")
                                self._schedule_ui(
                                    lambda mn=model_name: self.info_lbl.configure(
                                        text=f"Failed to download {mn}. Check your connection and click Retry."
                                    )
                                )
                            self._show_download_retry()
                            self.enable_controls(True)
                            return
                        self._hide_download_controls()
                        
                    self.set_status(f"Running {model_name} subject detection...")
                    mask_data = self.engine.compute_subject_mask(img_path, model_type)
                else:
                    self.set_status("Running MiDaS depth engine...")
                    mask_data = self.engine.compute_depth(img_path)
                    
                full_depth_path = os.path.join(APP_DIR, "wallpaper_depth.png")
                Image.fromarray(mask_data).save(full_depth_path)
                
                self.config_data["depth_map_path"] = full_depth_path
                self.save_config()
                
                # Copy wallpaper and depth to local gallery folder for historical caching
                h = get_file_hash(img_path)
                cached_wp = os.path.join(GALLERY_DIR, f"{h}.png")
                cached_depth = os.path.join(GALLERY_DEPTH_DIR, f"{h}.png")
                if not os.path.exists(cached_wp):
                    shutil.copy(img_path, cached_wp)
                if not os.path.exists(cached_depth):
                    shutil.copy(full_depth_path, cached_depth)
                
                wp_raw = Image.open(img_path).convert("RGBA")
                mask_raw = Image.fromarray(mask_data).convert("L")
                
                self.raw_wp_image = resize_to_fill(wp_raw, self.preview_canvas_w, self.preview_canvas_h)
                self.raw_depth_image = resize_to_fill(mask_raw, self.preview_canvas_w, self.preview_canvas_h)
                
                self.extracted_colors = get_dominant_colors(img_path, num_colors=5)
                
                self._schedule_ui(self.on_processing_complete)
            except Exception as e:
                err_msg = str(e)
                self._hide_download_controls()
                self._schedule_ui(lambda msg=err_msg: self.info_lbl.configure(text=f"Error: {msg}"))
                self.set_status("Failed to generate cutout mask.")
                self.enable_controls(True)
            finally:
                with self._download_lock:
                    self._download_in_progress = False
                
        threading.Thread(target=run_inference, daemon=True).start()
        
    def on_processing_complete(self):
        self.set_status("Ready.")
        self.enable_controls(True)
        self.info_lbl.configure(text="AI applied optimal depth overlap & contrast. Click Apply to save.")
        
        # Automatically run AI Auto-Fit for instant, seamless depth effect
        try:
            self.apply_auto_layout()
        except Exception as e:
            print("Auto layout on complete notice:", e)
            
        self.update_suggested_colors()
        self.update_preview()
        
    def update_suggested_colors(self):
        for btn in self.suggested_buttons:
            btn.destroy()
        self.suggested_buttons.clear()
        
        if not hasattr(self, 'extracted_colors') or not self.extracted_colors:
            self.suggested_label.pack_forget()
            return
            
        self.suggested_label.pack(anchor="w", pady=(5, 2))
        
        for color_code in self.extracted_colors:
            btn = ctk.CTkButton(
                self.suggested_color_frame, 
                text="", 
                width=24, 
                height=24, 
                fg_color=color_code, 
                hover_color=color_code, 
                corner_radius=12,
                command=lambda c=color_code: self.on_color_selected(c)
            )
            btn.pack(side="left", padx=3)
            self.suggested_buttons.append(btn)
            
    def update_preview(self):
        if self.raw_wp_image is None or self.raw_depth_image is None:
            return
            
        threshold = int(self.threshold_slider.get())
        blur_radius = int(self.blur_slider.get())
        
        bg_photo = ImageTk.PhotoImage(self.raw_wp_image)
        self.preview_canvas.delete("all")
        self.preview_canvas.create_image(0, 0, anchor="nw", image=bg_photo)
        self.bg_photo_ref = bg_photo
        
        font_family = self.font_combobox.get()
        scale_factor = self.preview_canvas_w / self.screen_w
        preview_font_size = max(10, int(self.config_data["font_size"] * scale_factor))
        
        preview_x = int(self.preview_canvas_w * self.config_data["pos_x_ratio"])
        preview_y = int(self.preview_canvas_h * self.config_data["pos_y_ratio"])
        
        time_str = time.strftime("%H:%M" if self.config_data["format_24h"] else "%I:%M %p")
        if time_str.startswith("0") and not self.config_data["format_24h"]:
            time_str = time_str[1:]
            
        if self.config_data.get("show_date", True):
            date_str = time.strftime(self.config_data.get("date_format", "%a, %b %d"))
            preview_date_size = max(8, int(preview_font_size * 0.3))
            
            preview_date_offset = int(self.preview_canvas_h * self.config_data.get("date_y_offset_ratio", -0.074))
            date_y = preview_y + preview_date_offset
            
            self.preview_canvas.create_text(
                preview_x, 
                date_y, 
                text=date_str, 
                font=(font_family, -preview_date_size, "bold"),
                fill=self.config_data["color"], 
                anchor="center"
            )
            
        self.preview_canvas.create_text(
            preview_x, 
            preview_y, 
            text=time_str, 
            font=(font_family, -preview_font_size, "bold"),
            fill=self.config_data["color"], 
            anchor="center"
        )
        
        depth_np = np.array(self.raw_depth_image, dtype=np.float32)
        w = max(1, int(self.config_data.get("transition_width", 10)))
        t = (depth_np - (threshold - w)) / (2 * w)
        t = np.clip(t, 0.0, 1.0)
        
        alpha_np = (255 * (3 * t**2 - 2 * t**3)).astype(np.uint8)
        mask = Image.fromarray(alpha_np)
        
        if blur_radius > 0:
            mask = mask.filter(ImageFilter.GaussianBlur(blur_radius))
            
        fg_img = self.raw_wp_image.copy()
        fg_img.putalpha(mask)
        
        fg_photo = ImageTk.PhotoImage(fg_img)
        self.preview_canvas.create_image(0, 0, anchor="nw", image=fg_photo)
        self.fg_photo_ref = fg_photo
        
    def on_threshold_changed(self, value):
        self.config_data["threshold"] = int(value)
        self.threshold_val_lbl.configure(text=f"Value: {int(value)}")
        self.save_config()
        self.update_preview()
        
    def on_blur_changed(self, value):
        self.config_data["blur_radius"] = int(value)
        self.blur_val_lbl.configure(text=f"Radius: {int(value)}px")
        self.save_config()
        self.update_preview()
        
    def on_transition_changed(self, value):
        self.config_data["transition_width"] = int(value)
        self.transition_val_lbl.configure(text=f"Width: {int(value)}px")
        self.save_config()
        self.update_preview()
        
    def on_font_changed(self, value):
        self.config_data["font_family"] = value
        self.save_config()
        self.update_preview()
        
    def on_size_changed(self, value):
        self.config_data["font_size"] = int(value)
        self.font_size_val_lbl.configure(text=f"{int(value)} px")
        self.save_config()
        self.update_preview()
        
    def on_color_selected(self, color):
        self.config_data["color"] = color
        self.save_config()
        self.update_preview()
        
    def on_format_changed(self):
        self.config_data["format_24h"] = self.format_switch.get()
        self.save_config()
        self.update_preview()
        
    def on_date_changed(self):
        self.config_data["show_date"] = self.date_switch.get()
        self.save_config()
        self.update_preview()
        
    def on_sync_lockscreen_changed(self):
        self.config_data["sync_lockscreen"] = self.sync_lockscreen_switch.get()
        self.save_config()
        
    def on_startup_changed(self):
        self.set_startup(self.startup_switch.get())
        
    def on_auto_color_changed(self):
        self.config_data["auto_color"] = self.auto_color_switch.get()
        self.save_config()
        if self.config_data["auto_color"] and hasattr(self, 'extracted_colors') and self.extracted_colors:
            self.config_data["color"] = self.extracted_colors[0]
            self.save_config()
            self.update_preview()
            
    def on_wp_source_changed(self, choice):
        self.config_data["random_wp_source"] = choice
        self.save_config()

    def on_auto_change_toggled(self):
        self.config_data["auto_change_enabled"] = bool(self.auto_change_switch.get())
        self.save_config()

    def on_interval_changed(self, choice):
        self.config_data["auto_change_interval"] = choice
        self.save_config()

    def on_change_mode_changed(self, choice):
        self.config_data["change_mode"] = choice
        self.save_config()
            
    def on_cutout_mode_changed(self, value):
        self.config_data["cutout_mode"] = value
        self.save_config()
        if self.wallpaper_path and os.path.exists(self.wallpaper_path):
            self.process_wallpaper(self.wallpaper_path)
        
    def on_pos_x_changed(self, value):
        self.config_data["pos_x_ratio"] = float(value)
        self.save_config()
        self.update_preview()
        
    def on_pos_y_changed(self, value):
        self.config_data["pos_y_ratio"] = float(value)
        self.save_config()
        self.update_preview()
        
    def on_date_y_offset_changed(self, value):
        self.config_data["date_y_offset_ratio"] = float(value)
        self.save_config()
        self.update_preview()
        
    def export_depthpkg(self):
        if not self.wallpaper_path or not os.path.exists(self.wallpaper_path):
            self.set_status("No wallpaper loaded to export.")
            return
            
        depth_map_path = self.config_data.get("depth_map_path", "")
        if not depth_map_path or not os.path.exists(depth_map_path):
            self.set_status("No depth map generated to export.")
            return
            
        file_path = filedialog.asksaveasfilename(
            title="Export Depth Package",
            defaultextension=".depthpkg",
            filetypes=[("Depth Package", "*.depthpkg")]
        )
        if not file_path:
            return
            
        try:
            self.set_status("Exporting package...")
            with zipfile.ZipFile(file_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                zipf.write(self.wallpaper_path, "wallpaper.png")
                zipf.write(depth_map_path, "depth_map.png")
                
                clean_config = self.config_data.copy()
                clean_config["wallpaper_path"] = "wallpaper.png"
                clean_config["depth_map_path"] = "depth_map.png"
                
                zipf.writestr("config.json", json.dumps(clean_config, indent=4))
            self.set_status("Package exported successfully!")
        except Exception as e:
            self.set_status(f"Export failed: {e}")

    def import_depthpkg(self):
        file_path = filedialog.askopenfilename(
            title="Import Depth Package",
            filetypes=[("Depth Package", "*.depthpkg")]
        )
        if not file_path:
            return
            
        try:
            self.set_status("Importing package...")
            os.makedirs(APP_DIR, exist_ok=True)
            
            target_wallpaper = os.path.join(APP_DIR, "wallpaper.png")
            target_depth_map = os.path.join(APP_DIR, "wallpaper_depth.png")
            
            with zipfile.ZipFile(file_path, 'r') as zipf:
                zipf.extract("wallpaper.png", APP_DIR)
                zipf.extract("depth_map.png", APP_DIR)
                config_content = zipf.read("config.json").decode("utf-8")
                
            extracted_depth = os.path.join(APP_DIR, "depth_map.png")
            if os.path.exists(extracted_depth):
                if os.path.exists(target_depth_map):
                    os.remove(target_depth_map)
                os.rename(extracted_depth, target_depth_map)
                
            imported_config = json.loads(config_content)
            
            imported_config["wallpaper_path"] = target_wallpaper
            imported_config["depth_map_path"] = target_depth_map
            
            self.config_data.update(imported_config)
            self.save_config()
            
            self.wallpaper_path = target_wallpaper
            
            self.raw_wp_image = resize_to_fill(Image.open(target_wallpaper).convert("RGBA"), self.preview_canvas_w, self.preview_canvas_h)
            self.raw_depth_image = resize_to_fill(Image.open(target_depth_map).convert("L"), self.preview_canvas_w, self.preview_canvas_h)
            self.extracted_colors = get_dominant_colors(target_wallpaper, num_colors=5)
            
            self.threshold_slider.set(self.config_data["threshold"])
            self.threshold_val_lbl.configure(text=f"Value: {self.config_data['threshold']}")
            
            self.blur_slider.set(self.config_data["blur_radius"])
            self.blur_val_lbl.configure(text=f"Radius: {self.config_data['blur_radius']}px")
            
            self.transition_slider.set(self.config_data.get("transition_width", 10))
            self.transition_val_lbl.configure(text=f"Width: {self.config_data.get('transition_width', 10)}px")
            
            self.font_combobox.set(self.config_data["font_family"])
            
            self.font_size_slider.set(self.config_data["font_size"])
            self.font_size_val_lbl.configure(text=f"{self.config_data['font_size']} px")
            
            self.cutout_mode_dropdown.set(self.config_data.get("cutout_mode", "Gradient Depth (MiDaS)"))
            
            if self.config_data["format_24h"]:
                self.format_switch.select()
            else:
                self.format_switch.deselect()
                
            if self.config_data.get("show_date", True):
                self.date_switch.select()
            else:
                self.date_switch.deselect()
                
            if self.config_data.get("sync_lockscreen", False):
                self.sync_lockscreen_switch.select()
            else:
                self.sync_lockscreen_switch.deselect()
                
            if self.config_data.get("auto_color", False):
                self.auto_color_switch.select()
            else:
                self.auto_color_switch.deselect()
                
            self.pos_x_slider.set(self.config_data["pos_x_ratio"])
            self.pos_y_slider.set(self.config_data["pos_y_ratio"])
            self.date_y_offset_slider.set(self.config_data.get("date_y_offset_ratio", -0.074))
            
            # Copy imported package items directly to history gallery
            h = get_file_hash(target_wallpaper)
            cached_wp = os.path.join(GALLERY_DIR, f"{h}.png")
            cached_depth = os.path.join(GALLERY_DEPTH_DIR, f"{h}.png")
            if not os.path.exists(cached_wp):
                shutil.copy(target_wallpaper, cached_wp)
            if not os.path.exists(cached_depth):
                shutil.copy(target_depth_map, cached_depth)
            
            self.update_suggested_colors()
            self.update_preview()
            self.set_status("Package imported successfully!")
        except Exception as e:
            self.set_status(f"Import failed: {e}")
            
    def save_standalone_wallpaper(self):
        if not self.wallpaper_path or not os.path.exists(self.wallpaper_path):
            self.set_status("No wallpaper loaded to save.")
            return
            
        file_path = filedialog.asksaveasfilename(
            title="Save Wallpaper Image",
            defaultextension=".png",
            filetypes=[("PNG Image", "*.png"), ("JPEG Image", "*.jpg")]
        )
        if not file_path:
            return
            
        try:
            self.set_status("Rendering and saving wallpaper...")
            
            threshold = int(self.threshold_slider.get())
            blur_radius = int(self.blur_slider.get())
            transition_width = int(self.transition_slider.get())
            depth_map_path = self.config_data.get("depth_map_path", "")
            
            wp_raw = Image.open(self.wallpaper_path).convert("RGBA")
            wp_img = resize_to_fill(wp_raw, self.screen_w, self.screen_h)
            
            # COMPOSITING WITHOUT THE CLOCK AND DATE TEXT LAYERS
            if os.path.exists(depth_map_path):
                depth_raw = Image.open(depth_map_path).convert("L")
                depth_img = resize_to_fill(depth_raw, self.screen_w, self.screen_h)
                
                depth_np = np.array(depth_img, dtype=np.float32)
                t = (depth_np - (threshold - transition_width)) / (2 * transition_width)
                t = np.clip(t, 0.0, 1.0)
                
                alpha_np = (255 * (3 * t**2 - 2 * t**3)).astype(np.uint8)
                mask = Image.fromarray(alpha_np)
                
                if blur_radius > 0:
                    mask = mask.filter(ImageFilter.GaussianBlur(blur_radius))
                    
                final_image = wp_img.copy()
                final_image.paste(wp_img, (0, 0), mask)
            else:
                final_image = wp_img
                
            if file_path.lower().endswith(".jpg") or file_path.lower().endswith(".jpeg"):
                final_image.convert("RGB").save(file_path, "JPEG", quality=95)
            else:
                final_image.convert("RGB").save(file_path, "PNG")
                
            self.set_status("Wallpaper image saved successfully!")
        except Exception as e:
            self.set_status(f"Save failed: {e}")
            
    def apply_to_desktop(self):
        self.save_config()
        self.set_status("Applying settings to desktop wallpaper...")
        
        import subprocess
        
        if self.renderer_process:
            try:
                self.renderer_process.terminate()
            except:
                pass
                
        try:
            # If running as python script
            script_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "depth_clock.py"))
            if sys.executable.lower().endswith("python.exe") or sys.executable.lower().endswith("pythonw.exe"):
                pythonw_exe = sys.executable.lower().replace("python.exe", "pythonw.exe")
                cmd = [pythonw_exe, script_path, "--daemon"]
            else:
                # If running as compiled exe, sys.executable points to depth_clock.exe
                cmd = [sys.executable, "--daemon"]
                
            self.renderer_process = subprocess.Popen(cmd, cwd=os.path.dirname(os.path.abspath(__file__)))
            self.set_status("Applied successfully!")
        except Exception as e:
            self.set_status(f"Failed to start wallpaper daemon: {e}")

# Global mutex handle to prevent garbage collection
gui_mutex = None

if __name__ == "__main__":
    gui_mutex = win32event.CreateMutex(None, False, "DepthClockGUIMutex")
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        print("GUI is already running. Exiting.")
        sys.exit(0)

    app = DepthClockGUI()
    app.mainloop()
