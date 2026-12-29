import json
import os
import sys
import tempfile
import time
import types
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from PIL import Image


def _install_windows_mocks():
    """Install lightweight mocks for Windows-only modules so gui.py can be imported on Linux."""
    if "win32api" not in sys.modules:
        win32api = types.ModuleType("win32api")
        win32api.GetSystemMetrics = MagicMock(side_effect=lambda idx: 1920 if idx == 0 else 1080)
        win32api.GetLastError = MagicMock(return_value=0)
        sys.modules["win32api"] = win32api
    for mod_name in ("win32con", "win32event", "winerror", "winreg"):
        if mod_name not in sys.modules:
            sys.modules[mod_name] = MagicMock()
    if "depth_engine" not in sys.modules:
        de = types.ModuleType("depth_engine")
        de.DepthEngine = MagicMock()
        de.download_model = MagicMock()
        de.APP_DIR = tempfile.mkdtemp(prefix="depth_clock_test_")
        de.MODEL_PATH = os.path.join(de.APP_DIR, "midas.onnx")
        sys.modules["depth_engine"] = de


_install_windows_mocks()

import gui  # noqa: E402


def _pump_events(app, duration_s=0.18):
    end = time.monotonic() + duration_s
    while time.monotonic() < end:
        app.update_idletasks()
        app.update()
        time.sleep(0.01)


class TestDepthClockGUILayout(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="depth_clock_gui_test_")
        self._orig_app_dir = gui.APP_DIR
        self._orig_config_path = gui.CONFIG_PATH
        self._orig_gallery_dir = gui.GALLERY_DIR
        self._orig_gallery_depth_dir = gui.GALLERY_DEPTH_DIR

        gui.APP_DIR = self.tmpdir
        gui.CONFIG_PATH = os.path.join(self.tmpdir, "config.json")
        gui.GALLERY_DIR = os.path.join(self.tmpdir, "gallery")
        gui.GALLERY_DEPTH_DIR = os.path.join(self.tmpdir, "gallery_depth")

        self.app = None

    def tearDown(self):
        if self.app is not None:
            try:
                self.app.destroy()
            except Exception:
                pass
            self.app = None

        gui.APP_DIR = self._orig_app_dir
        gui.CONFIG_PATH = self._orig_config_path
        gui.GALLERY_DIR = self._orig_gallery_dir
        gui.GALLERY_DEPTH_DIR = self._orig_gallery_depth_dir

    def _create_app(self, screen_w=1920, screen_h=1080):
        sys.modules["win32api"].GetSystemMetrics = MagicMock(
            side_effect=lambda idx: screen_w if idx == 0 else screen_h
        )
        with patch.object(gui.DepthClockGUI, "initialize_depth_engine", lambda self: None):
            app = gui.DepthClockGUI()
        self.app = app
        _pump_events(app, 0.2)
        return app

    def test_resizable_and_minsize(self):
        app = self._create_app(1920, 1080)
        self.assertEqual(app.resizable(), (True, True))
        self.assertEqual(app.wm_minsize(), (960, 640))

    def test_tabview_attribute_and_tab_contents(self):
        app = self._create_app(1920, 1080)
        self.assertTrue(hasattr(app, "tabview"))

        # Verify System tab exists and can be selected
        app.tabview.set("System")
        self.assertEqual(app.tabview.get(), "System")

        # Verify Clock Style tab contains display switches
        clock_tab = app.tabview.tab("Clock Style")
        self.assertEqual(app.format_switch.master, clock_tab)
        self.assertEqual(app.date_switch.master, clock_tab)
        self.assertEqual(app.auto_color_switch.master, clock_tab)

        # Verify System tab contains system, rotation, and package widgets
        system_tab = app.tabview.tab("System")
        self.assertEqual(app.sync_lockscreen_switch.master, system_tab)
        self.assertEqual(app.startup_switch.master, system_tab)
        self.assertEqual(app.auto_change_switch.master, system_tab)
        self.assertEqual(app.interval_dropdown.master, system_tab)
        self.assertEqual(app.change_mode_dropdown.master, system_tab)
        self.assertEqual(app.wp_source_dropdown.master, system_tab)
        self.assertEqual(app.import_pkg_btn.master.master, system_tab)
        self.assertEqual(app.export_pkg_btn.master.master, system_tab)
        self.assertEqual(app.save_img_btn.master.master, system_tab)

        # Verify on_tab_changed triggers gallery refresh via self.tabview
        with patch.object(app, "load_gallery_thumbnails") as mock_load:
            app.tabview.set("Gallery")
            app.on_tab_changed()
            mock_load.assert_called_once()

    def test_right_panel_only_has_three_primary_buttons(self):
        app = self._create_app(1920, 1080)
        btn_children = app.action_btn_frame.winfo_children()
        self.assertEqual(len(btn_children), 3)
        texts = [b.cget("text") for b in btn_children]
        self.assertEqual(texts, ["✨ Auto-Fit (AI)", "Random Style", "Apply Wallpaper"])

    def test_rotation_controls_conditional_state(self):
        app = self._create_app(1920, 1080)

        # Default: auto_change_enabled is False -> all three rotation dropdowns disabled
        self.assertEqual(app.interval_dropdown.cget("state"), "disabled")
        self.assertEqual(app.change_mode_dropdown.cget("state"), "disabled")
        self.assertEqual(app.wp_source_dropdown.cget("state"), "disabled")

        # Turn Auto-Change Wallpaper ON with "Online Curated" -> all enabled
        app.auto_change_switch.select()
        app.on_auto_change_toggled()
        self.assertEqual(app.interval_dropdown.cget("state"), "normal")
        self.assertEqual(app.change_mode_dropdown.cget("state"), "normal")
        self.assertEqual(app.wp_source_dropdown.cget("state"), "normal")

        # Switch Rotate Source to "Local Gallery History" -> online source picker disabled
        app.change_mode_dropdown.set("Local Gallery History")
        app.on_change_mode_changed("Local Gallery History")
        self.assertEqual(app.interval_dropdown.cget("state"), "normal")
        self.assertEqual(app.change_mode_dropdown.cget("state"), "normal")
        self.assertEqual(app.wp_source_dropdown.cget("state"), "disabled")

        # Switch back to "Online Curated" -> online source picker re-enabled
        app.change_mode_dropdown.set("Online Curated")
        app.on_change_mode_changed("Online Curated")
        self.assertEqual(app.wp_source_dropdown.cget("state"), "normal")

        # Turn Auto-Change Wallpaper OFF -> all disabled again
        app.auto_change_switch.deselect()
        app.on_auto_change_toggled()
        self.assertEqual(app.interval_dropdown.cget("state"), "disabled")
        self.assertEqual(app.change_mode_dropdown.cget("state"), "disabled")
        self.assertEqual(app.wp_source_dropdown.cget("state"), "disabled")

    def test_dynamic_preview_scaling_and_no_clipping_across_ratios(self):
        aspect_cases = [
            ("16:9", 1920, 1080),
            ("16:10", 1920, 1200),
            ("4:3", 1600, 1200),
            ("portrait", 1080, 1920),
        ]
        window_sizes = [(960, 640), (1120, 720), (1440, 900)]

        for label, sw, sh in aspect_cases:
            with self.subTest(aspect=label):
                app = self._create_app(sw, sh)
                app.source_wp_image = Image.new("RGBA", (sw // 4, sh // 4), (30, 60, 120, 255))
                app.source_depth_image = Image.new("L", (sw // 4, sh // 4), 100)
                app._rescale_preview_images()
                app.update_preview()

                expected_aspect = sw / sh

                for win_w, win_h in window_sizes:
                    app.geometry(f"{win_w}x{win_h}")
                    _pump_events(app, 0.25)

                    # Preview canvas fits inside preview_container
                    cw = app.preview_container.winfo_width()
                    ch = app.preview_container.winfo_height()
                    self.assertLessEqual(app.preview_canvas_w, cw + 1)
                    self.assertLessEqual(app.preview_canvas_h, ch + 1)

                    # Aspect ratio preserved within rounding tolerance
                    actual_aspect = app.preview_canvas_w / app.preview_canvas_h
                    self.assertAlmostEqual(actual_aspect, expected_aspect, delta=0.02)

                    # Rescaled images match current canvas dimensions
                    self.assertEqual(app.raw_wp_image.size, (app.preview_canvas_w, app.preview_canvas_h))
                    self.assertEqual(app.raw_depth_image.size, (app.preview_canvas_w, app.preview_canvas_h))

                    # Primary buttons stay inside right_panel bounds without clipping
                    rp_x = app.right_panel.winfo_rootx()
                    rp_y = app.right_panel.winfo_rooty()
                    rp_right = rp_x + app.right_panel.winfo_width()
                    rp_bottom = rp_y + app.right_panel.winfo_height()

                    for btn in (app.auto_layout_btn, app.rand_style_btn, app.apply_btn):
                        bx = btn.winfo_rootx()
                        by = btn.winfo_rooty()
                        bw = btn.winfo_width()
                        bh = btn.winfo_height()
                        self.assertGreaterEqual(bx, rp_x)
                        self.assertGreaterEqual(by, rp_y)
                        self.assertLessEqual(bx + bw, rp_right + 1)
                        self.assertLessEqual(by + bh, rp_bottom + 1)

                # Verify clock drag ratio remains accurate after resizing
                evt = types.SimpleNamespace(
                    x=app.preview_canvas_w * 0.25,
                    y=app.preview_canvas_h * 0.75,
                )
                app.update_position_from_mouse(evt)
                self.assertAlmostEqual(app.config_data["pos_x_ratio"], 0.25, places=3)
                self.assertAlmostEqual(app.config_data["pos_y_ratio"], 0.75, places=3)

                app.destroy()
                self.app = None

    def test_import_depthpkg_updates_relocated_controls(self):
        app = self._create_app(1920, 1080)

        pkg_path = os.path.join(self.tmpdir, "sample.depthpkg")
        wp_img = os.path.join(self.tmpdir, "wp.png")
        dp_img = os.path.join(self.tmpdir, "dp.png")
        Image.new("RGB", (320, 180), (40, 80, 140)).save(wp_img)
        Image.new("L", (320, 180), 150).save(dp_img)

        pkg_config = {
            "wallpaper_path": "wallpaper.png",
            "depth_map_path": "depth_map.png",
            "threshold": 140,
            "blur_radius": 3,
            "transition_width": 15,
            "font_family": app.available_fonts[0],
            "font_size": 150,
            "color": "#00F2FE",
            "pos_x_ratio": 0.4,
            "pos_y_ratio": 0.35,
            "format_24h": False,
            "show_date": False,
            "sync_lockscreen": True,
            "auto_color": True,
            "cutout_mode": "Gradient Depth (MiDaS)",
            "auto_change_enabled": True,
            "auto_change_interval": "3 Hours",
            "change_mode": "Local Gallery History",
            "random_wp_source": "Curated Space & Stars",
        }
        with zipfile.ZipFile(pkg_path, "w") as zf:
            zf.write(wp_img, "wallpaper.png")
            zf.write(dp_img, "depth_map.png")
            zf.writestr("config.json", json.dumps(pkg_config))

        with patch.object(gui.filedialog, "askopenfilename", return_value=pkg_path):
            app.import_depthpkg()

        self.assertEqual(app.format_switch.get(), 0)
        self.assertEqual(app.date_switch.get(), 0)
        self.assertEqual(app.sync_lockscreen_switch.get(), 1)
        self.assertEqual(app.auto_color_switch.get(), 1)
        self.assertEqual(app.auto_change_switch.get(), 1)
        self.assertEqual(app.interval_dropdown.get(), "3 Hours")
        self.assertEqual(app.change_mode_dropdown.get(), "Local Gallery History")
        self.assertEqual(app.wp_source_dropdown.get(), "Curated Space & Stars")
        # Local Gallery History keeps online source picker disabled while interval & mode are enabled
        self.assertEqual(app.interval_dropdown.cget("state"), "normal")
        self.assertEqual(app.change_mode_dropdown.cget("state"), "normal")
        self.assertEqual(app.wp_source_dropdown.cget("state"), "disabled")
        # Cached source images populated for subsequent resizing
        self.assertIsNotNone(app.source_wp_image)
        self.assertIsNotNone(app.source_depth_image)


if __name__ == "__main__":
    unittest.main()
