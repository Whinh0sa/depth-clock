import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch
from PIL import Image

# Stub Windows-only and GUI modules so tests run cleanly off Windows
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

sys.modules["win32con"].MONITOR_DEFAULTTONEAREST = 2
sys.modules["win32con"].GWL_STYLE = -16
sys.modules["win32con"].GWL_EXSTYLE = -20
sys.modules["win32con"].WS_POPUP = 0x80000000
sys.modules["win32con"].WS_CHILD = 0x40000000
sys.modules["win32con"].SWP_NOZORDER = 0x0004
sys.modules["win32con"].SWP_SHOWWINDOW = 0x0040
sys.modules["win32con"].SWP_NOACTIVATE = 0x0010
sys.modules["win32con"].WS_EX_TRANSPARENT = 0x00000020
sys.modules["win32con"].WS_EX_LAYERED = 0x00080000
sys.modules["win32con"].HWND_TOPMOST = -1

import monitor_manager
from monitor_manager import (
    ARRANGEMENT_DUPLICATE,
    ARRANGEMENT_PER,
    ARRANGEMENT_SPAN,
    DWPOS_FILL,
    DWPOS_SPAN,
    PAUSE_ALL,
    PAUSE_PER_DISPLAY,
    DesktopWallpaperManager,
    MonitorInfo,
    get_virtual_bounds,
    migrate_config,
    monitor_id_hash,
)
import wallpaper_daemon


class FakeCOMWallpaper:
    """In-memory fake matching IDesktopWallpaperWrapper interface for off-Windows testing."""

    def __init__(self, monitor_specs):
        # monitor_specs: list of (device_id, rect_or_None)
        self.monitor_specs = list(monitor_specs)
        self.positions = []
        self.wallpapers = []
        self.closed = False

    def get_monitor_device_path_count(self):
        return len(self.monitor_specs)

    def get_monitor_device_path_at(self, index):
        return self.monitor_specs[index][0]

    def get_monitor_rect(self, monitor_id):
        for dev_id, rect in self.monitor_specs:
            if dev_id == monitor_id:
                return rect
        return None

    def set_position(self, position):
        self.positions.append(position)

    def set_wallpaper(self, monitor_id, image_path):
        self.wallpapers.append((monitor_id, image_path))

    def close(self):
        self.closed = True


class TestConfigMigrationAndMonitorManager(unittest.TestCase):
    def test_legacy_flat_config_migrates_to_primary_monitor(self):
        legacy = {
            "wallpaper_path": "/tmp/mountain.png",
            "depth_map_path": "/tmp/mountain_depth.png",
            "threshold": 150,
            "blur_radius": 4,
            "font_family": "Georgia",
            "font_size": 180,
            "color": "#00F2FE",
            "pos_x_ratio": 0.42,
            "pos_y_ratio": 0.28,
            "sync_lockscreen": True,
            "auto_change_enabled": True,
            "auto_change_interval": "3 Hours",
        }
        migrated = migrate_config(legacy, primary_monitor_id="\\\\?\\DISPLAY#MON1")

        self.assertEqual(migrated["arrangement"], ARRANGEMENT_PER)
        self.assertEqual(migrated["pause_policy"], PAUSE_PER_DISPLAY)
        self.assertTrue(migrated["sync_lockscreen"])
        self.assertTrue(migrated["auto_change_enabled"])
        self.assertEqual(migrated["auto_change_interval"], "3 Hours")
        self.assertIn("\\\\?\\DISPLAY#MON1", migrated["monitors"])

        prof = migrated["monitors"]["\\\\?\\DISPLAY#MON1"]
        self.assertEqual(prof["wallpaper_path"], "/tmp/mountain.png")
        self.assertEqual(prof["depth_map_path"], "/tmp/mountain_depth.png")
        self.assertEqual(prof["threshold"], 150)
        self.assertEqual(prof["font_family"], "Georgia")
        self.assertEqual(prof["font_size"], 180)
        self.assertEqual(prof["color"], "#00F2FE")
        self.assertAlmostEqual(prof["pos_x_ratio"], 0.42)

    def test_unplugged_monitor_profiles_are_preserved(self):
        saved = {
            "arrangement": ARRANGEMENT_PER,
            "pause_policy": PAUSE_PER_DISPLAY,
            "monitors": {
                "MON1": {"wallpaper_path": "/tmp/wp1.png", "font_size": 140},
                "MON_UNPLUGGED": {"wallpaper_path": "/tmp/wp_old.png", "font_size": 95},
            },
        }
        migrated = migrate_config(saved, primary_monitor_id="MON1")
        self.assertIn("MON_UNPLUGGED", migrated["monitors"])
        self.assertEqual(migrated["monitors"]["MON_UNPLUGGED"]["wallpaper_path"], "/tmp/wp_old.png")
        self.assertEqual(migrated["monitors"]["MON_UNPLUGGED"]["font_size"], 95)

    def test_com_manager_enumerates_active_monitors_and_skips_disconnected(self):
        fake_com = FakeCOMWallpaper([
            ("\\\\?\\DISPLAY#MON1", (0, 0, 1920, 1080)),
            ("\\\\?\\DISPLAY#DISCONNECTED", None),
            ("\\\\?\\DISPLAY#MON2", (1920, 0, 3000, 1920)),
        ])
        with DesktopWallpaperManager(com_factory=lambda: fake_com) as mgr:
            self.assertTrue(mgr.is_com_available)
            monitors = mgr.get_monitors()
            self.assertEqual(len(monitors), 2)
            self.assertEqual(monitors[0].device_id, "\\\\?\\DISPLAY#MON1")
            self.assertTrue(monitors[0].is_primary)
            self.assertEqual((monitors[0].width, monitors[0].height), (1920, 1080))
            self.assertEqual(monitors[1].device_id, "\\\\?\\DISPLAY#MON2")
            self.assertFalse(monitors[1].is_primary)
            self.assertEqual((monitors[1].width, monitors[1].height), (1080, 1920))

            bounds = get_virtual_bounds(monitors)
            self.assertEqual(bounds, (0, 0, 3000, 1920))

        self.assertTrue(fake_com.closed)

    def test_fallback_to_system_parameters_info_when_com_fails(self):
        def failing_factory():
            raise OSError("COM unavailable")

        mgr = DesktopWallpaperManager(com_factory=failing_factory)
        self.assertTrue(mgr.using_fallback)
        self.assertFalse(mgr.is_com_available)

        mock_windll = MagicMock()
        with patch.object(monitor_manager.ctypes, "windll", mock_windll, create=True):
            ok = mgr.set_wallpaper("MON1", "/tmp/test.png")
            self.assertTrue(ok)
            mock_windll.user32.SystemParametersInfoW.assert_called_once_with(20, 0, "/tmp/test.png", 3)
            self.assertFalse(mgr.set_position(DWPOS_SPAN))


class TestDaemonMultiMonitorRendering(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.app_dir = self.tmp_dir.name
        self.config_path = os.path.join(self.app_dir, "config.json")
        self.gallery_dir = os.path.join(self.app_dir, "gallery")
        self.gallery_depth_dir = os.path.join(self.app_dir, "gallery_depth")
        os.makedirs(self.gallery_dir, exist_ok=True)
        os.makedirs(self.gallery_depth_dir, exist_ok=True)

        # Create sample landscape and portrait wallpapers + depth maps
        self.wp1 = os.path.join(self.app_dir, "wp1_landscape.png")
        self.dp1 = os.path.join(self.app_dir, "dp1_landscape.png")
        Image.new("RGB", (640, 360), (20, 60, 120)).save(self.wp1)
        Image.new("L", (640, 360), 50).save(self.dp1)

        self.wp2 = os.path.join(self.app_dir, "wp2_portrait.png")
        self.dp2 = os.path.join(self.app_dir, "dp2_portrait.png")
        Image.new("RGB", (360, 640), (140, 40, 60)).save(self.wp2)
        Image.new("L", (360, 640), 200).save(self.dp2)

        self.patchers = [
            patch.object(wallpaper_daemon, "APP_DIR", self.app_dir),
            patch.object(wallpaper_daemon, "CONFIG_PATH", self.config_path),
            patch.object(wallpaper_daemon, "GALLERY_DIR", self.gallery_dir),
            patch.object(wallpaper_daemon, "GALLERY_DEPTH_DIR", self.gallery_depth_dir),
        ]
        for p in self.patchers:
            p.start()

        wallpaper_daemon._wp_cache.clear()
        wallpaper_daemon._depth_cache.clear()

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        self.tmp_dir.cleanup()

    def _make_dual_manager(self):
        fake_com = FakeCOMWallpaper([
            ("MON_LANDSCAPE", (0, 0, 640, 360)),
            ("MON_PORTRAIT", (640, 0, 1000, 640)),
        ])
        return DesktopWallpaperManager(com_factory=lambda: fake_com), fake_com

    def test_per_display_renders_independent_native_resolutions_and_skips_unplugged(self):
        cfg = {
            "arrangement": ARRANGEMENT_PER,
            "pause_policy": PAUSE_PER_DISPLAY,
            "monitors": {
                "MON_LANDSCAPE": {
                    "wallpaper_path": self.wp1,
                    "depth_map_path": self.dp1,
                    "color": "#FFFFFF",
                },
                "MON_PORTRAIT": {
                    "wallpaper_path": self.wp2,
                    "depth_map_path": self.dp2,
                    "color": "#00F2FE",
                },
                "MON_UNPLUGGED": {
                    "wallpaper_path": self.wp1,
                    "depth_map_path": self.dp1,
                },
            },
        }
        with open(self.config_path, "w") as f:
            json.dump(cfg, f)

        mgr, fake_com = self._make_dual_manager()
        result = wallpaper_daemon.render_and_apply(wallpaper_manager=mgr)
        self.assertTrue(result)

        self.assertEqual(fake_com.positions, [DWPOS_FILL])
        self.assertEqual(len(fake_com.wallpapers), 2)

        applied = dict(fake_com.wallpapers)
        self.assertIn("MON_LANDSCAPE", applied)
        self.assertIn("MON_PORTRAIT", applied)
        self.assertNotIn("MON_UNPLUGGED", applied)

        self.assertTrue(applied["MON_LANDSCAPE"].endswith(f"depth_wallpaper_{monitor_id_hash('MON_LANDSCAPE')}.png"))
        self.assertTrue(applied["MON_PORTRAIT"].endswith(f"depth_wallpaper_{monitor_id_hash('MON_PORTRAIT')}.png"))

        with Image.open(applied["MON_LANDSCAPE"]) as img1:
            self.assertEqual(img1.size, (640, 360))
        with Image.open(applied["MON_PORTRAIT"]) as img2:
            self.assertEqual(img2.size, (360, 640))

        # Verify per-monitor cache populated
        self.assertIn("MON_LANDSCAPE", wallpaper_daemon._wp_cache)
        self.assertIn("MON_PORTRAIT", wallpaper_daemon._wp_cache)

    def test_span_mode_sets_dwpos_span_and_renders_virtual_bounds(self):
        cfg = {
            "arrangement": ARRANGEMENT_SPAN,
            "pause_policy": PAUSE_PER_DISPLAY,
            "monitors": {
                "MON_LANDSCAPE": {
                    "wallpaper_path": self.wp1,
                    "depth_map_path": self.dp1,
                },
            },
        }
        with open(self.config_path, "w") as f:
            json.dump(cfg, f)

        mgr, fake_com = self._make_dual_manager()
        result = wallpaper_daemon.render_and_apply(wallpaper_manager=mgr)
        self.assertTrue(result)

        self.assertEqual(fake_com.positions, [DWPOS_SPAN])
        self.assertEqual(len(fake_com.wallpapers), 1)
        mon_id, out_path = fake_com.wallpapers[0]
        self.assertIsNone(mon_id)
        self.assertTrue(out_path.endswith("depth_wallpaper_span.png"))

        with Image.open(out_path) as span_img:
            self.assertEqual(span_img.size, (1000, 640))

    def test_duplicate_mode_applies_primary_profile_to_all_monitors_at_native_sizes(self):
        cfg = {
            "arrangement": ARRANGEMENT_DUPLICATE,
            "pause_policy": PAUSE_PER_DISPLAY,
            "monitors": {
                "MON_LANDSCAPE": {
                    "wallpaper_path": self.wp1,
                    "depth_map_path": self.dp1,
                },
            },
        }
        with open(self.config_path, "w") as f:
            json.dump(cfg, f)

        mgr, fake_com = self._make_dual_manager()
        result = wallpaper_daemon.render_and_apply(wallpaper_manager=mgr)
        self.assertTrue(result)

        self.assertEqual(fake_com.positions, [DWPOS_FILL])
        applied = dict(fake_com.wallpapers)
        self.assertEqual(set(applied.keys()), {"MON_LANDSCAPE", "MON_PORTRAIT"})
        with Image.open(applied["MON_PORTRAIT"]) as img2:
            self.assertEqual(img2.size, (360, 640))

    def test_per_display_pause_skips_only_fullscreen_monitor(self):
        cfg = {
            "arrangement": ARRANGEMENT_PER,
            "pause_policy": PAUSE_PER_DISPLAY,
            "monitors": {
                "MON_LANDSCAPE": {"wallpaper_path": self.wp1, "depth_map_path": self.dp1},
                "MON_PORTRAIT": {"wallpaper_path": self.wp2, "depth_map_path": self.dp2},
            },
        }
        with open(self.config_path, "w") as f:
            json.dump(cfg, f)

        mgr, fake_com = self._make_dual_manager()
        result = wallpaper_daemon.render_and_apply(
            paused_monitor_ids={"MON_LANDSCAPE"},
            wallpaper_manager=mgr,
        )
        self.assertTrue(result)
        applied = dict(fake_com.wallpapers)
        self.assertNotIn("MON_LANDSCAPE", applied)
        self.assertIn("MON_PORTRAIT", applied)

    def test_fullscreen_detection_identifies_exact_monitor_and_policy(self):
        monitors = [
            MonitorInfo("MON1", 0, 0, 1920, 1080, is_primary=True, name="Display 1"),
            MonitorInfo("MON2", -1080, 0, 0, 1920, is_primary=False, name="Display 2"),
        ]

        # Fullscreen game on Display 2 (negative x coordinate)
        wallpaper_daemon.win32gui.GetForegroundWindow.return_value = 12345
        wallpaper_daemon.win32gui.GetClassName.return_value = "GameWindowClass"
        wallpaper_daemon.win32gui.GetWindowRect.return_value = (-1080, 0, 0, 1920)
        wallpaper_daemon.win32api.MonitorFromWindow.return_value = 999
        wallpaper_daemon.win32api.GetMonitorInfo.return_value = {
            "Monitor": (-1080, 0, 0, 1920),
            "Device": "\\\\.\\DISPLAY2",
        }

        fs_ids = wallpaper_daemon.is_fullscreen_app_active(monitors)
        self.assertEqual(fs_ids, {"MON2"})

        # Per-display policy pauses only MON2
        self.assertEqual(
            wallpaper_daemon.compute_paused_monitors(monitors, fs_ids, PAUSE_PER_DISPLAY),
            {"MON2"},
        )
        # All-displays policy pauses both MON1 and MON2
        self.assertEqual(
            wallpaper_daemon.compute_paused_monitors(monitors, fs_ids, PAUSE_ALL),
            {"MON1", "MON2"},
        )

        # Desktop shell window should never count as fullscreen
        wallpaper_daemon.win32gui.GetClassName.return_value = "WorkerW"
        self.assertEqual(wallpaper_daemon.is_fullscreen_app_active(monitors), set())

    def test_trigger_random_wallpaper_rotates_all_or_target_monitor_from_gallery(self):
        # Populate gallery with two images
        g1_wp = os.path.join(self.gallery_dir, "aaa.png")
        g1_dp = os.path.join(self.gallery_depth_dir, "aaa.png")
        g2_wp = os.path.join(self.gallery_dir, "bbb.png")
        g2_dp = os.path.join(self.gallery_depth_dir, "bbb.png")
        Image.new("RGB", (320, 180), (10, 20, 30)).save(g1_wp)
        Image.new("L", (320, 180), 120).save(g1_dp)
        Image.new("RGB", (180, 320), (80, 90, 100)).save(g2_wp)
        Image.new("L", (180, 320), 180).save(g2_dp)

        cfg = {
            "arrangement": ARRANGEMENT_PER,
            "change_mode": "Local Gallery History",
            "monitors": {
                "MON_LANDSCAPE": {"wallpaper_path": g1_wp, "depth_map_path": g1_dp},
                "MON_PORTRAIT": {"wallpaper_path": g1_wp, "depth_map_path": g1_dp},
            },
        }
        with open(self.config_path, "w") as f:
            json.dump(cfg, f)

        mgr, fake_com = self._make_dual_manager()
        with patch.object(
            wallpaper_daemon,
            "auto_optimize_depth_clock",
            return_value={"threshold": 140, "pos_x_ratio": 0.5, "pos_y_ratio": 0.3, "color": "#FFFFFF", "font_size": 100, "blur_radius": 2, "transition_width": 10},
        ) as mock_opt:
            # Rotate only MON_PORTRAIT
            wallpaper_daemon.trigger_random_wallpaper(target_monitor_id="MON_PORTRAIT", wallpaper_manager=mgr)
            self.assertEqual(mock_opt.call_count, 1)
            _, _, opt_w, opt_h = mock_opt.call_args[0]
            self.assertEqual((opt_w, opt_h), (360, 640))

            with open(self.config_path, "r") as f:
                updated = json.load(f)
            self.assertEqual(updated["monitors"]["MON_LANDSCAPE"]["wallpaper_path"], g1_wp)
            self.assertEqual(updated["monitors"]["MON_PORTRAIT"]["wallpaper_path"], g2_wp)

            # Rotate all monitors
            mock_opt.reset_mock()
            wallpaper_daemon.trigger_random_wallpaper(target_monitor_id=None, wallpaper_manager=mgr)
            self.assertEqual(mock_opt.call_count, 2)
            dims_called = {(c[0][2], c[0][3]) for c in mock_opt.call_args_list}
            self.assertEqual(dims_called, {(640, 360), (360, 640)})

    def test_render_and_apply_auto_migrates_legacy_flat_config_file(self):
        legacy_cfg = {
            "wallpaper_path": self.wp1,
            "depth_map_path": self.dp1,
            "threshold": 115,
            "font_size": 140,
            "color": "#FAD961",
        }
        with open(self.config_path, "w") as f:
            json.dump(legacy_cfg, f)

        mgr, fake_com = self._make_dual_manager()
        ok = wallpaper_daemon.render_and_apply(wallpaper_manager=mgr)
        self.assertTrue(ok)
        self.assertEqual(len(fake_com.wallpapers), 1)
        self.assertEqual(fake_com.wallpapers[0][0], "MON_LANDSCAPE")

        with open(self.config_path, "r") as f:
            persisted = json.load(f)
        self.assertEqual(persisted["arrangement"], ARRANGEMENT_PER)
        self.assertEqual(persisted["pause_policy"], PAUSE_PER_DISPLAY)
        self.assertIn("MON_LANDSCAPE", persisted["monitors"])
        self.assertEqual(persisted["monitors"]["MON_LANDSCAPE"]["color"], "#FAD961")

    def test_daemon_loop_per_display_pause_resume_and_com_cleanup(self):
        cfg = {
            "arrangement": ARRANGEMENT_PER,
            "pause_policy": PAUSE_PER_DISPLAY,
            "monitors": {
                "MON_LANDSCAPE": {"wallpaper_path": self.wp1, "depth_map_path": self.dp1},
                "MON_PORTRAIT": {"wallpaper_path": self.wp2, "depth_map_path": self.dp2},
            },
        }
        with open(self.config_path, "w") as f:
            json.dump(cfg, f)

        mgr, fake_com = self._make_dual_manager()
        # Tick 1: MON_LANDSCAPE is fullscreen -> only MON_PORTRAIT updates
        # Tick 2: fullscreen exited -> both monitors update on resume, then stop loop
        fs_sequence = [{"MON_LANDSCAPE"}, set()]
        tick = {"count": 0}

        def fake_is_fs(monitors):
            idx = min(tick["count"], len(fs_sequence) - 1)
            return fs_sequence[idx]

        def fake_sleep(_sec):
            tick["count"] += 1
            if tick["count"] >= 2:
                wallpaper_daemon.running = False

        wallpaper_daemon.running = True
        wallpaper_daemon.paused = False
        try:
            with patch.object(wallpaper_daemon, "is_fullscreen_app_active", side_effect=fake_is_fs), \
                 patch.object(wallpaper_daemon.time, "sleep", side_effect=fake_sleep), \
                 patch.object(wallpaper_daemon, "DesktopWallpaperManager", return_value=mgr):
                wallpaper_daemon.daemon_loop()
        finally:
            wallpaper_daemon.running = True

        # Tick 1 applied only MON_PORTRAIT; Tick 2 resumed and applied both
        applied_ids = [mid for mid, _ in fake_com.wallpapers]
        self.assertEqual(applied_ids[0], "MON_PORTRAIT")
        self.assertIn("MON_LANDSCAPE", applied_ids[1:])
        # COM manager owned by daemon_loop was closed cleanly on shutdown
        self.assertTrue(fake_com.closed)


class TestGUIAndDesktopRendererMultiMonitor(unittest.TestCase):
    def test_gui_preview_aspect_ratio_and_monitor_switching(self):
        # Stub GUI modules cleanly before importing gui
        fake_ctk = MagicMock()

        class FakeCTkBase:
            def __init__(self):
                pass
            def title(self, *a, **kw): pass
            def geometry(self, *a, **kw): pass
            def resizable(self, *a, **kw): pass
            def protocol(self, *a, **kw): pass
            def after(self, *a, **kw): pass
            def destroy(self): pass

        fake_ctk.CTk = FakeCTkBase
        fake_tk = MagicMock()
        fake_filedialog = MagicMock()
        fake_depth_engine = MagicMock()
        fake_depth_engine.APP_DIR = tempfile.mkdtemp()
        fake_depth_engine.MODEL_PATH = os.path.join(fake_depth_engine.APP_DIR, "model.onnx")

        with patch.dict(
            sys.modules,
            {
                "customtkinter": fake_ctk,
                "tkinter": fake_tk,
                "tkinter.filedialog": fake_filedialog,
                "PIL.ImageTk": MagicMock(),
                "depth_engine": fake_depth_engine,
            },
        ):
            if "gui" in sys.modules:
                del sys.modules["gui"]
            import gui

            # Verify preview dimensions for landscape, portrait, ultrawide, and span
            self.assertEqual(gui.compute_preview_dimensions(1920, 1080), (620, 349))
            self.assertEqual(gui.compute_preview_dimensions(1080, 1920), (197, 350))
            self.assertEqual(gui.compute_preview_dimensions(3440, 1440), (620, 260))
            self.assertEqual(gui.compute_preview_dimensions(3840, 1080), (620, 174))

            # Verify DepthClockGUI monitor switching, arrangement, and pause policy
            fake_com = FakeCOMWallpaper([
                ("MON1", (0, 0, 1920, 1080)),
                ("MON2", (1920, 0, 3000, 1920)),
            ])
            mgr = DesktopWallpaperManager(com_factory=lambda: fake_com)

            with patch.object(gui.threading, "Thread"):
                app = gui.DepthClockGUI(wallpaper_manager=mgr)

            # Initially on primary landscape monitor
            self.assertEqual(app.selected_monitor_id, "MON1")
            self.assertEqual((app.preview_canvas_w, app.preview_canvas_h), (620, 349))

            # Switch to portrait secondary monitor
            app.select_monitor("MON2")
            self.assertEqual(app.selected_monitor_id, "MON2")
            self.assertEqual((app.preview_canvas_w, app.preview_canvas_h), (197, 350))

            # Change threshold on MON2 without affecting MON1
            app.on_threshold_changed(195)
            self.assertEqual(app.config_data["monitors"]["MON2"]["threshold"], 195)
            self.assertEqual(app.config_data["monitors"]["MON1"]["threshold"], 128)

            # Switch arrangement to Span -> preview resizes to combined virtual bounds (3000x1920)
            app.on_arrangement_changed("Span")
            self.assertEqual(app.config_data["arrangement"], ARRANGEMENT_SPAN)
            self.assertEqual((app.preview_canvas_w, app.preview_canvas_h), gui.compute_preview_dimensions(3000, 1920))

            # Switch pause policy to All Displays
            app.on_pause_policy_changed("All Displays")
            self.assertEqual(app.config_data["pause_policy"], PAUSE_ALL)

            app.on_close()

    def test_desktop_renderer_creates_per_monitor_worker_w_canvases(self):
        fake_tk = MagicMock()
        created_canvases = []

        def make_canvas(*args, **kwargs):
            c = MagicMock()
            c._init_kwargs = kwargs
            created_canvases.append(c)
            return c

        fake_tk.Canvas.side_effect = make_canvas

        with patch.dict(sys.modules, {"tkinter": fake_tk, "PIL.ImageTk": MagicMock()}):
            if "desktop_renderer" in sys.modules:
                del sys.modules["desktop_renderer"]
            import desktop_renderer

            # Monitor 2 is to the left of Primary (negative x = -1080)
            fake_com = FakeCOMWallpaper([
                ("MON1", (0, 0, 1920, 1080)),
                ("MON2", (-1080, 0, 0, 1920)),
            ])
            mgr = DesktopWallpaperManager(com_factory=lambda: fake_com)

            with patch.object(desktop_renderer, "CONFIG_PATH", "/nonexistent/config.json"):
                renderer = desktop_renderer.DesktopRenderer(run_in_worker_w=True, wallpaper_manager=mgr)

            # Virtual desktop spans x=-1080..1920 (width 3000) and y=0..1920 (height 1920)
            self.assertEqual((renderer.virtual_left, renderer.virtual_top), (-1080, 0))
            self.assertEqual((renderer.virtual_width, renderer.virtual_height), (3000, 1920))
            self.assertEqual(set(renderer.monitor_surfaces.keys()), {"MON1", "MON2"})

            # MON1 should be placed at x=1080, y=0; MON2 at x=0, y=0 relative to virtual origin
            s1 = renderer.monitor_surfaces["MON1"]
            s2 = renderer.monitor_surfaces["MON2"]
            self.assertEqual((s1["rel_x"], s1["rel_y"]), (1080, 0))
            self.assertEqual((s2["rel_x"], s2["rel_y"]), (0, 0))
            s1["canvas"].place.assert_called_with(x=1080, y=0, width=1920, height=1080)
            s2["canvas"].place.assert_called_with(x=0, y=0, width=1080, height=1920)

            renderer.close()


if __name__ == "__main__":
    unittest.main()
