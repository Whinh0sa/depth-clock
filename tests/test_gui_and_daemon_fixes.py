import json
import os
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
from PIL import Image, ImageFilter


def _install_mock_modules():
    """Install lightweight mocks for Windows/Tkinter modules so gui.py and wallpaper_daemon.py can be imported on any OS."""
    for mod_name in (
        "win32api",
        "win32gui",
        "win32con",
        "win32process",
        "win32event",
        "winerror",
        "winreg",
        "pystray",
    ):
        if mod_name not in sys.modules:
            sys.modules[mod_name] = MagicMock()

    sys.modules["win32api"].GetSystemMetrics.side_effect = lambda idx: 1920 if idx == 0 else 1080

    # Minimal FakeWidget for customtkinter widgets so we can inspect state, text, commands, and tabs
    class FakeWidget:
        def __init__(self, master=None, **kwargs):
            self.master = master
            self.kwargs = dict(kwargs)
            self.state = kwargs.get("state", "normal")
            self.text = kwargs.get("text", "")
            self.value = 0
            self.selected = False
            self.destroyed = False
            self.command = kwargs.get("command")

        def pack(self, *args, **kwargs):
            pass

        def pack_forget(self, *args, **kwargs):
            pass

        def grid(self, *args, **kwargs):
            pass

        def bind(self, *args, **kwargs):
            pass

        def configure(self, **kwargs):
            self.kwargs.update(kwargs)
            if "state" in kwargs:
                self.state = kwargs["state"]
            if "text" in kwargs:
                self.text = kwargs["text"]
            if "command" in kwargs:
                self.command = kwargs["command"]

        def set(self, val):
            self.value = val

        def get(self):
            if isinstance(self, FakeSwitch):
                return self.selected
            return self.value

        def select(self):
            self.selected = True

        def deselect(self):
            self.selected = False

        def destroy(self):
            self.destroyed = True

        def delete(self, *args, **kwargs):
            pass

        def create_image(self, *args, **kwargs):
            pass

        def create_text(self, *args, **kwargs):
            pass

    class FakeSwitch(FakeWidget):
        pass

    class FakeTabview(FakeWidget):
        def __init__(self, master=None, **kwargs):
            super().__init__(master, **kwargs)
            self._tabs = {}
            self._current = None

        def add(self, name):
            tab = FakeWidget(self)
            self._tabs[name] = tab
            if self._current is None:
                self._current = name
            return tab

        def set(self, name):
            self._current = name

        def get(self):
            return self._current

    class FakeCTk(FakeWidget):
        def title(self, *args, **kwargs):
            pass

        def geometry(self, *args, **kwargs):
            pass

        def resizable(self, *args, **kwargs):
            pass

        def after(self, delay, func):
            func()

    fake_ctk = types.ModuleType("customtkinter")
    fake_ctk.CTk = FakeCTk
    fake_ctk.CTkScrollableFrame = FakeWidget
    fake_ctk.CTkFrame = FakeWidget
    fake_ctk.CTkLabel = FakeWidget
    fake_ctk.CTkButton = FakeWidget
    fake_ctk.CTkComboBox = FakeWidget
    fake_ctk.CTkSlider = FakeWidget
    fake_ctk.CTkSwitch = FakeSwitch
    fake_ctk.CTkTabview = FakeTabview
    fake_ctk.set_appearance_mode = lambda *a, **k: None
    fake_ctk.set_default_color_theme = lambda *a, **k: None
    sys.modules["customtkinter"] = fake_ctk

    fake_tk = types.ModuleType("tkinter")
    fake_tk.Canvas = FakeWidget
    fake_filedialog = types.ModuleType("tkinter.filedialog")
    fake_filedialog.askopenfilename = MagicMock(return_value="")
    fake_filedialog.asksaveasfilename = MagicMock(return_value="")
    fake_tk.filedialog = fake_filedialog
    sys.modules["tkinter"] = fake_tk
    sys.modules["tkinter.filedialog"] = fake_filedialog

    fake_imagetk = types.ModuleType("PIL.ImageTk")
    fake_imagetk.PhotoImage = MagicMock(side_effect=lambda img: MagicMock(img=img))
    sys.modules["PIL.ImageTk"] = fake_imagetk

    if "depth_engine" not in sys.modules:
        fake_de = types.ModuleType("depth_engine")
        fake_de.DepthEngine = MagicMock
        fake_de.download_model = MagicMock()
        fake_de.download_u2net = MagicMock()
        fake_de.APP_DIR = tempfile.mkdtemp(prefix="depthclock_test_")
        fake_de.MODEL_PATH = os.path.join(fake_de.APP_DIR, "midas.onnx")
        sys.modules["depth_engine"] = fake_de


_install_mock_modules()

import gui  # noqa: E402
import wallpaper_daemon  # noqa: E402


def _make_sample_images(tmp_dir, name="wp"):
    """Create a 100x60 RGB wallpaper (red left, blue right) and L depth map (0 left, 255 right)."""
    wp_path = os.path.join(tmp_dir, f"{name}.png")
    dp_path = os.path.join(tmp_dir, f"{name}_depth.png")

    wp = Image.new("RGB", (100, 60), (20, 120, 220))
    for x in range(50):
        for y in range(60):
            wp.putpixel((x, y), (200, 40, 40))
    wp.save(wp_path)

    dp = Image.new("L", (100, 60), 0)
    for x in range(50, 100):
        for y in range(60):
            dp.putpixel((x, y), 255)
    dp.save(dp_path)
    return wp_path, dp_path


class TestGuiAndDaemonFixes(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="depthclock_unit_")
        self.app_dir = os.path.join(self.tmp_dir, "app")
        self.gallery_dir = os.path.join(self.app_dir, "gallery")
        self.gallery_depth_dir = os.path.join(self.app_dir, "gallery_depth")
        os.makedirs(self.gallery_dir, exist_ok=True)
        os.makedirs(self.gallery_depth_dir, exist_ok=True)
        self.config_path = os.path.join(self.app_dir, "config.json")
        self.random_wp_path = os.path.join(self.app_dir, "random_wallpaper.jpg")

        self.patchers = [
            patch.object(gui, "APP_DIR", self.app_dir),
            patch.object(gui, "CONFIG_PATH", self.config_path),
            patch.object(gui, "GALLERY_DIR", self.gallery_dir),
            patch.object(gui, "GALLERY_DEPTH_DIR", self.gallery_depth_dir),
            patch.object(gui, "RANDOM_WP_PATH", self.random_wp_path),
            patch.object(wallpaper_daemon, "APP_DIR", self.app_dir),
            patch.object(wallpaper_daemon, "CONFIG_PATH", self.config_path),
            patch.object(wallpaper_daemon, "GALLERY_DIR", self.gallery_dir),
            patch.object(wallpaper_daemon, "GALLERY_DEPTH_DIR", self.gallery_depth_dir),
            patch.object(wallpaper_daemon, "RANDOM_WP_PATH", self.random_wp_path),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()

    def _create_app(self):
        with patch.object(gui.threading, "Thread", MagicMock()):
            app = gui.DepthClockGUI()
        app.screen_w = 100
        app.screen_h = 60
        return app

    # --- Requirement 1 & 2: Gallery tabview & live refresh ---

    def test_gallery_tabview_loads_empty_state_and_thumbnails(self):
        app = self._create_app()
        self.assertTrue(hasattr(app, "tabview"))
        self.assertEqual(app.tabview.command, app.on_tab_changed)

        # Switch to Gallery tab and invoke callback with no args (CustomTkinter behavior)
        app.tabview.set("Gallery")
        app.on_tab_changed()

        self.assertEqual(len(app.gallery_buttons), 1)
        self.assertEqual(app.gallery_buttons[0].text, "No wallpapers in history yet.")

        # Add a cached wallpaper to GALLERY_DIR and switch to Gallery again
        wp_path, _ = _make_sample_images(self.gallery_dir, "cached_item")
        os.remove(os.path.join(self.gallery_dir, "cached_item_depth.png"))
        app.on_tab_changed()

        self.assertEqual(len(app.gallery_buttons), 1)
        self.assertNotEqual(app.gallery_buttons[0].text, "No wallpapers in history yet.")

    def test_process_wallpaper_refreshes_gallery_when_gallery_tab_active(self):
        app = self._create_app()
        wp_path, dp_path = _make_sample_images(self.tmp_dir, "new_wp")
        app.wallpaper_path = wp_path
        app.config_data["wallpaper_path"] = wp_path
        app.engine = MagicMock()
        app.engine.compute_depth.return_value = np.array(Image.open(dp_path), dtype=np.uint8)

        app.tabview.set("Gallery")

        # Run worker thread synchronously
        def sync_thread(target, daemon=True):
            t = MagicMock()
            t.start.side_effect = target
            return t

        with patch.object(gui.threading, "Thread", side_effect=sync_thread), \
             patch.object(app, "load_gallery_thumbnails", wraps=app.load_gallery_thumbnails) as spy_load:
            app.process_wallpaper(wp_path, auto_layout=False)
            spy_load.assert_called_once()
            self.assertEqual(len(app.gallery_buttons), 1)

    # --- Requirement 3: Standalone RGBA cutout export ---

    def test_save_standalone_wallpaper_exports_rgba_cutout_matching_mask(self):
        app = self._create_app()
        wp_path, dp_path = _make_sample_images(self.tmp_dir, "cutout")
        out_path = os.path.join(self.tmp_dir, "exported_cutout.png")

        app.wallpaper_path = wp_path
        app.config_data["wallpaper_path"] = wp_path
        app.config_data["depth_map_path"] = dp_path
        app.threshold_slider.set(128)
        app.blur_slider.set(0)
        app.transition_slider.set(10)

        with patch.object(gui.filedialog, "asksaveasfilename", return_value=out_path):
            app.save_standalone_wallpaper()

        self.assertTrue(os.path.exists(out_path))
        saved = Image.open(out_path)
        self.assertEqual(saved.mode, "RGBA")
        self.assertEqual(saved.size, (100, 60))

        # Left side has depth=0 -> alpha must be 0 (transparent background)
        self.assertEqual(saved.getpixel((10, 30))[3], 0)
        # Right side has depth=255 -> alpha must be 255 (opaque foreground subject)
        self.assertEqual(saved.getpixel((80, 30)), (20, 120, 220, 255))

    # --- Requirement 4 & 5: Style preservation & auto_color ---

    def test_startup_gallery_and_cutout_mode_preserve_user_styles(self):
        app = self._create_app()
        wp_path, dp_path = _make_sample_images(self.tmp_dir, "styled")

        custom_styles = {
            "threshold": 177,
            "blur_radius": 6,
            "transition_width": 22,
            "pos_x_ratio": 0.72,
            "pos_y_ratio": 0.41,
            "font_size": 185,
            "color": "#EC008C",
            "auto_color": False,
        }
        app.config_data.update(custom_styles)
        app.wallpaper_path = wp_path
        app.config_data["wallpaper_path"] = wp_path
        app.config_data["depth_map_path"] = dp_path
        app.engine = MagicMock()
        app.engine.compute_depth.return_value = np.array(Image.open(dp_path), dtype=np.uint8)
        app.engine.compute_subject_mask.return_value = np.array(Image.open(dp_path), dtype=np.uint8)

        def sync_thread(target, daemon=True):
            t = MagicMock()
            t.start.side_effect = target
            return t

        # 1. Startup reload via initialize_depth_engine
        with patch.object(gui, "MODEL_PATH", wp_path), \
             patch.object(gui, "DepthEngine", return_value=app.engine), \
             patch.object(gui.threading, "Thread", side_effect=sync_thread):
            app.initialize_depth_engine()

        for k, v in custom_styles.items():
            self.assertEqual(app.config_data[k], v, f"Startup overwrote {k}")

        # 2. Gallery load
        h = gui.get_file_hash(wp_path)
        app.load_from_gallery(h)
        for k, v in custom_styles.items():
            self.assertEqual(app.config_data[k], v, f"Gallery load overwrote {k}")

        # 3. Cutout mode change
        with patch.object(gui.threading, "Thread", side_effect=sync_thread):
            app.on_cutout_mode_changed("Gradient Depth (MiDaS)")
        for k, v in custom_styles.items():
            self.assertEqual(app.config_data[k], v, f"Cutout mode change overwrote {k}")

    def test_auto_color_toggle_and_explicit_auto_fit(self):
        app = self._create_app()
        wp_path, dp_path = _make_sample_images(self.tmp_dir, "autocolor")
        app.wallpaper_path = wp_path
        app.config_data["wallpaper_path"] = wp_path
        app.config_data["depth_map_path"] = dp_path
        app.extracted_colors = ["#123456", "#654321"]

        # New wallpaper load with auto_color=False must preserve user color
        app.config_data["auto_color"] = False
        app.config_data["color"] = "#FF9933"
        app.on_processing_complete(auto_layout=True)
        self.assertEqual(app.config_data["color"], "#FF9933")

        # New wallpaper load with auto_color=True updates color from extracted palette
        app.config_data["auto_color"] = True
        app.on_processing_complete(auto_layout=True)
        self.assertEqual(app.config_data["color"], "#123456")

        # Gallery load (auto_layout=False) with auto_color=True updates color from extracted palette
        app.config_data["color"] = "#FF9933"
        app.on_processing_complete(auto_layout=False)
        self.assertEqual(app.config_data["color"], "#123456")

        # Explicit Auto-Fit click (manual=True) updates color even when auto_color=False
        app.config_data["auto_color"] = False
        app.config_data["color"] = "#FF9933"
        app.apply_auto_layout()
        self.assertIn(app.config_data["color"], ["#FFFFFF", "#111827"])

    def test_daemon_trigger_random_wallpaper_respects_auto_color(self):
        wp_path, dp_path = _make_sample_images(self.tmp_dir, "daemon_wp")
        with open(wp_path, "rb") as f:
            wp_bytes = f.read()

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                return wp_bytes

        fake_engine = MagicMock()
        fake_engine.compute_depth.return_value = np.array(Image.open(dp_path), dtype=np.uint8)

        # Case 1: auto_color=False -> preserves custom color
        initial_cfg = {
            "change_mode": "Online Curated",
            "random_wp_source": "Picsum Photos (Random)",
            "cutout_mode": "Gradient Depth (MiDaS)",
            "auto_color": False,
            "color": "#EC008C",
        }
        with open(self.config_path, "w") as f:
            json.dump(initial_cfg, f)

        with patch.object(wallpaper_daemon.urllib.request, "urlopen", return_value=FakeResponse()), \
             patch.object(sys.modules["depth_engine"], "DepthEngine", return_value=fake_engine), \
             patch.object(wallpaper_daemon, "render_and_apply"):
            wallpaper_daemon.trigger_random_wallpaper()

        with open(self.config_path, "r") as f:
            saved_cfg = json.load(f)
        self.assertEqual(saved_cfg["color"], "#EC008C")

        # Case 2: auto_color=True -> updates color from auto_optimize_depth_clock
        initial_cfg["auto_color"] = True
        with open(self.config_path, "w") as f:
            json.dump(initial_cfg, f)

        with patch.object(wallpaper_daemon.urllib.request, "urlopen", return_value=FakeResponse()), \
             patch.object(sys.modules["depth_engine"], "DepthEngine", return_value=fake_engine), \
             patch.object(wallpaper_daemon, "render_and_apply"):
            wallpaper_daemon.trigger_random_wallpaper()

        with open(self.config_path, "r") as f:
            saved_cfg = json.load(f)
        self.assertIn(saved_cfg["color"], ["#FFFFFF", "#111827"])

    # --- Requirement 6 & 7: Apply button state & apply_to_desktop validation ---

    def test_apply_btn_disabled_without_wallpaper_and_apply_to_desktop_validates(self):
        app = self._create_app()

        # Initially disabled
        self.assertTrue(hasattr(app, "apply_btn"))
        self.assertEqual(app.apply_btn.state, "disabled")

        # Enabling controls with no wallpaper keeps apply_btn disabled
        app.enable_controls(True)
        self.assertEqual(app.apply_btn.state, "disabled")

        # Calling apply_to_desktop without valid wallpaper reports error and does not save or spawn
        with patch("subprocess.Popen") as mock_popen, \
             patch.object(app, "save_config") as mock_save:
            app.apply_to_desktop()
            mock_save.assert_not_called()
            mock_popen.assert_not_called()
            self.assertNotEqual(app.status_label.text, "Applied successfully!")
            self.assertIn("Error", app.status_label.text)

        # Once a valid wallpaper exists on disk, enable_controls enables apply_btn
        wp_path, _ = _make_sample_images(self.tmp_dir, "valid_wp")
        app.wallpaper_path = wp_path
        app.enable_controls(True)
        self.assertEqual(app.apply_btn.state, "normal")

        # Calling apply_to_desktop now succeeds
        with patch("subprocess.Popen") as mock_popen:
            app.apply_to_desktop()
            mock_popen.assert_called_once()
            self.assertEqual(app.status_label.text, "Applied successfully!")


if __name__ == "__main__":
    unittest.main()
