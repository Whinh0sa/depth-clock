import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from PIL import Image


def _install_platform_mocks():
    """Stub Windows and GUI modules so gui.py and wallpaper_daemon.py import cleanly on Linux."""
    for mod in (
        "win32api",
        "win32gui",
        "win32con",
        "win32process",
        "win32event",
        "winerror",
        "winreg",
        "pystray",
    ):
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

    sys.modules["win32api"].GetSystemMetrics.side_effect = lambda idx: 1920 if idx == 0 else 1080

    if "customtkinter" not in sys.modules:
        fake_ctk = MagicMock()

        class FakeCTk:
            def __init__(self):
                pass

        fake_ctk.CTk = FakeCTk
        sys.modules["customtkinter"] = fake_ctk

    if "tkinter" not in sys.modules:
        fake_tk = MagicMock()
        fake_tk.TclError = RuntimeError
        sys.modules["tkinter"] = fake_tk
        sys.modules["tkinter.filedialog"] = MagicMock()

    if "PIL.ImageTk" not in sys.modules:
        sys.modules["PIL.ImageTk"] = MagicMock()


_install_platform_mocks()

import depth_engine  # noqa: E402
import gui  # noqa: E402
import wallpaper_daemon  # noqa: E402


class ThreadCheckedWidget:
    """Fake widget that fails immediately if mutated from a non-main thread."""

    def __init__(self, initial_text="", initial_state="normal"):
        self.text = initial_text
        self.state = initial_state
        self.packed = False
        self.value = 0

    def _assert_main_thread(self, op):
        if threading.current_thread() is not threading.main_thread():
            raise AssertionError(
                f"Off-thread widget mutation ({op}) from {threading.current_thread().name}"
            )

    def configure(self, **kwargs):
        self._assert_main_thread("configure")
        if "text" in kwargs:
            self.text = kwargs["text"]
        if "state" in kwargs:
            self.state = kwargs["state"]

    def pack(self, *args, **kwargs):
        self._assert_main_thread("pack")
        self.packed = True

    def pack_forget(self):
        self._assert_main_thread("pack_forget")
        self.packed = False

    def set(self, val):
        self._assert_main_thread("set")
        self.value = val

    def get(self):
        return self.value


class FakeResponse:
    def __init__(self, chunks, content_length=None, on_chunk=None):
        self._chunks = list(chunks)
        self._idx = 0
        self._on_chunk = on_chunk
        self.headers = {}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)

    def read(self, size=-1):
        if self._idx >= len(self._chunks):
            return b""
        chunk = self._chunks[self._idx]
        self._idx += 1
        if self._on_chunk:
            self._on_chunk(self._idx, chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _make_headless_gui(app_dir, config_data=None):
    """Instantiate DepthClockGUI without running Tk mainloop or startup thread."""
    app = object.__new__(gui.DepthClockGUI)
    app.wallpaper_path = ""
    app.depth_map = None
    app.raw_wp_image = None
    app.raw_depth_image = None
    app.engine = None
    app.renderer_process = None
    app.suggested_buttons = []
    app.gallery_buttons = []
    app._preview_after_id = None
    app._active_cancel_event = None
    app._engine_init_in_progress = False
    app.screen_w = 1920
    app.screen_h = 1080
    app.preview_canvas_w = 620
    app.preview_canvas_h = 348

    app.config_data = {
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
        "random_wp_source": "Picsum Photos (Random)",
    }
    if config_data:
        app.config_data.update(config_data)
    app.saved_config_data = dict(app.config_data)

    # Thread-checked widgets
    app.status_label = ThreadCheckedWidget("Initializing...")
    app.info_lbl = ThreadCheckedWidget("")
    app.retry_btn = ThreadCheckedWidget("Retry")
    app.cancel_btn = ThreadCheckedWidget("Cancel")
    app.apply_btn = ThreadCheckedWidget("Apply Wallpaper")
    app.select_wp_btn = ThreadCheckedWidget("Choose Wallpaper", "disabled")
    app.rand_wp_btn = ThreadCheckedWidget("Random Wallpaper", "disabled")
    app.import_pkg_btn = ThreadCheckedWidget("Import", "disabled")
    app.export_pkg_btn = ThreadCheckedWidget("Export", "disabled")
    app.auto_layout_btn = ThreadCheckedWidget("Auto-Fit", "disabled")
    app.rand_style_btn = ThreadCheckedWidget("Random Style", "disabled")
    app.save_img_btn = ThreadCheckedWidget("Save Image", "disabled")

    app.threshold_slider = ThreadCheckedWidget()
    app.threshold_slider.value = app.config_data["threshold"]
    app.threshold_val_lbl = ThreadCheckedWidget()
    app.blur_slider = ThreadCheckedWidget()
    app.blur_slider.value = app.config_data["blur_radius"]
    app.blur_val_lbl = ThreadCheckedWidget()
    app.transition_slider = ThreadCheckedWidget()
    app.transition_slider.value = app.config_data["transition_width"]
    app.transition_val_lbl = ThreadCheckedWidget()
    app.font_combobox = ThreadCheckedWidget()
    app.font_combobox.value = app.config_data["font_family"]
    app.font_size_slider = ThreadCheckedWidget()
    app.font_size_slider.value = app.config_data["font_size"]
    app.font_size_val_lbl = ThreadCheckedWidget()
    app.pos_x_slider = ThreadCheckedWidget()
    app.pos_y_slider = ThreadCheckedWidget()
    app.date_y_offset_slider = ThreadCheckedWidget()
    app.wp_source_dropdown = ThreadCheckedWidget()
    app.wp_source_dropdown.value = "Picsum Photos (Random)"
    app.preview_canvas = MagicMock()

    # Deterministic after() / after_cancel() queue
    app._after_lock = threading.Lock()
    app._after_seq = 0
    app._after_queue = {}
    app._cancelled_ids = []

    def fake_after(delay, cb):
        with app._after_lock:
            app._after_seq += 1
            aid = f"after_{app._after_seq}"
            app._after_queue[aid] = (delay, cb)
            return aid

    def fake_after_cancel(aid):
        with app._after_lock:
            app._cancelled_ids.append(aid)
            app._after_queue.pop(aid, None)

    def drain_after(only_delay=None):
        while True:
            with app._after_lock:
                items = [
                    (aid, delay, cb)
                    for aid, (delay, cb) in list(app._after_queue.items())
                    if only_delay is None or delay == only_delay
                ]
                if not items:
                    break
                aid, _, cb = items[0]
                app._after_queue.pop(aid, None)
            cb()

    app.after = fake_after
    app.after_cancel = fake_after_cancel
    app.drain_after = drain_after
    return app


class TestDepthEngineDownloads(unittest.TestCase):
    def test_download_model_file_streams_with_timeout_verifies_hash_and_replaces(self):
        payload = b"hello-onnx-model-bytes" * 10
        expected_hash = hashlib.sha256(payload).hexdigest()
        chunks = [payload[:50], payload[50:120], payload[120:]]
        progress_values = []

        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "model-small.onnx")
            with patch.object(depth_engine, "APP_DIR", tmpdir), patch(
                "depth_engine.urllib.request.urlopen",
                return_value=FakeResponse(chunks, content_length=len(payload)),
            ) as mock_open:
                ok = depth_engine.download_model_file(
                    "https://example.com/model.onnx",
                    target,
                    "TestModel",
                    expected_hash,
                    progress_callback=progress_values.append,
                )

            self.assertTrue(ok)
            mock_open.assert_called_once_with("https://example.com/model.onnx", timeout=30)
            self.assertTrue(os.path.exists(target))
            with open(target, "rb") as f:
                self.assertEqual(f.read(), payload)
            self.assertEqual(progress_values[-1], 100)
            leftover_tmp = [f for f in os.listdir(tmpdir) if f.endswith(".tmp")]
            self.assertEqual(leftover_tmp, [])

    def test_download_model_file_cancels_mid_stream_and_deletes_tmp(self):
        payload = b"a" * 100
        expected_hash = hashlib.sha256(payload).hexdigest()
        cancel_event = threading.Event()

        def on_chunk(idx, _chunk):
            if idx == 1:
                cancel_event.set()

        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "u2netp.onnx")
            with patch.object(depth_engine, "APP_DIR", tmpdir), patch(
                "depth_engine.urllib.request.urlopen",
                return_value=FakeResponse(
                    [b"a" * 40, b"a" * 60],
                    content_length=100,
                    on_chunk=on_chunk,
                ),
            ):
                ok = depth_engine.download_model_file(
                    "https://example.com/u2netp.onnx",
                    target,
                    "U-2-Netp",
                    expected_hash,
                    cancel_event=cancel_event,
                )

            self.assertFalse(ok)
            self.assertFalse(os.path.exists(target))
            self.assertEqual([f for f in os.listdir(tmpdir) if f.endswith(".tmp")], [])

    def test_download_model_file_timeout_and_hash_mismatch_clean_tmp(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "model.onnx")
            with patch.object(depth_engine, "APP_DIR", tmpdir), patch(
                "depth_engine.urllib.request.urlopen",
                side_effect=TimeoutError("timed out"),
            ):
                ok = depth_engine.download_model_file(
                    "https://example.com/model.onnx",
                    target,
                    "TestModel",
                    "deadbeef",
                )
            self.assertFalse(ok)
            self.assertFalse(os.path.exists(target))
            self.assertEqual(os.listdir(tmpdir), [])

            # Hash mismatch case
            with patch.object(depth_engine, "APP_DIR", tmpdir), patch(
                "depth_engine.urllib.request.urlopen",
                return_value=FakeResponse([b"corrupt-data"], content_length=12),
            ):
                ok2 = depth_engine.download_model_file(
                    "https://example.com/model.onnx",
                    target,
                    "TestModel",
                    "0" * 64,
                )
            self.assertFalse(ok2)
            self.assertFalse(os.path.exists(target))
            self.assertEqual(os.listdir(tmpdir), [])

    def test_depth_engine_does_not_start_unmonitored_secondary_downloads(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_midas = os.path.join(tmpdir, "model-small.onnx")
            missing_u2netp = os.path.join(tmpdir, "u2netp.onnx")
            with patch.object(depth_engine, "APP_DIR", tmpdir), patch.object(
                depth_engine, "MODEL_PATH", missing_midas
            ), patch.object(depth_engine, "U2NETP_PATH", missing_u2netp), patch(
                "depth_engine.download_model"
            ) as mock_dl_midas, patch(
                "depth_engine.download_u2net"
            ) as mock_dl_u2net:
                with self.assertRaises(RuntimeError):
                    depth_engine.DepthEngine()
                mock_dl_midas.assert_not_called()

                engine = object.__new__(depth_engine.DepthEngine)
                engine.u2net_session = None
                engine.u2net_loaded_type = None
                with self.assertRaises(RuntimeError):
                    engine.load_u2net("u2netp")
                mock_dl_u2net.assert_not_called()


class TestWallpaperDaemonPersistenceAndTimeouts(unittest.TestCase):
    def test_save_config_atomic_writes_valid_json_without_tmp_leftovers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            data = {"threshold": 140, "font_size": 150}
            with patch.object(wallpaper_daemon, "APP_DIR", tmpdir), patch.object(
                wallpaper_daemon, "CONFIG_PATH", cfg_path
            ):
                wallpaper_daemon.save_config_atomic(data)

            with open(cfg_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            self.assertEqual(loaded, data)
            self.assertEqual([f for f in os.listdir(tmpdir) if f.endswith(".tmp")], [])

    def test_trigger_random_wallpaper_enforces_20s_timeout_and_checks_u2net_return(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            wp_path = os.path.join(tmpdir, "random_wallpaper.jpg")
            midas_path = os.path.join(tmpdir, "model-small.onnx")
            with open(midas_path, "wb") as f:
                f.write(b"fake")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "change_mode": "Online Curated",
                        "random_wp_source": "Picsum Photos (Random)",
                        "cutout_mode": "Salient Subject (U-2-Netp - 4.7MB)",
                    },
                    f,
                )

            fake_engine = MagicMock()
            with patch.object(wallpaper_daemon, "APP_DIR", tmpdir), patch.object(
                wallpaper_daemon, "CONFIG_PATH", cfg_path
            ), patch.object(wallpaper_daemon, "RANDOM_WP_PATH", wp_path), patch.object(
                depth_engine, "MODEL_PATH", midas_path
            ), patch(
                "wallpaper_daemon.urllib.request.urlopen",
                return_value=FakeResponse([b"jpeg-bytes"], content_length=10),
            ) as mock_open, patch(
                "depth_engine.DepthEngine", return_value=fake_engine
            ), patch(
                "depth_engine.download_u2net", return_value=False
            ) as mock_dl_u2net:
                wallpaper_daemon.trigger_random_wallpaper()

            mock_open.assert_called_once()
            _, kwargs = mock_open.call_args
            self.assertEqual(kwargs.get("timeout"), 20)
            mock_dl_u2net.assert_called_once_with("u2netp")
            fake_engine.compute_subject_mask.assert_not_called()


class TestGuiMarshalingRecoveryAndPersistence(unittest.TestCase):
    def test_engine_init_offline_failure_shows_retry_and_recovers_without_offthread_mutations(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_model = os.path.join(tmpdir, "model-small.onnx")
            app = _make_headless_gui(tmpdir)

            # First attempt: download fails (offline/timeout)
            with patch.object(gui, "MODEL_PATH", missing_model), patch(
                "gui.download_model", return_value=False
            ) as mock_dl, patch("gui.DepthEngine") as mock_engine_cls:
                t = threading.Thread(target=app.initialize_depth_engine, name="init-fail")
                t.start()
                t.join(timeout=5)
                self.assertFalse(t.is_alive())
                mock_dl.assert_called_once()
                mock_engine_cls.assert_not_called()

            # Drain UI callbacks on main thread
            app.drain_after()
            self.assertIn("Retry", app.status_label.text)
            self.assertTrue(app.retry_btn.packed)
            self.assertFalse(app.cancel_btn.packed)
            # Non-inference controls enabled, inference controls disabled
            self.assertEqual(app.select_wp_btn.state, "disabled")
            self.assertEqual(app.rand_wp_btn.state, "disabled")
            self.assertEqual(app.import_pkg_btn.state, "normal")
            self.assertEqual(app.export_pkg_btn.state, "normal")
            self.assertEqual(app.auto_layout_btn.state, "normal")
            self.assertEqual(app.rand_style_btn.state, "normal")
            self.assertEqual(app.save_img_btn.state, "normal")

            # Second attempt: connectivity returns, Retry succeeds and emits progress off-thread
            fake_engine = MagicMock()

            def successful_download(progress_cb, cancel_event=None):
                progress_cb(50)
                progress_cb(100)
                return True

            with patch.object(gui, "MODEL_PATH", missing_model), patch(
                "gui.download_model", side_effect=successful_download
            ), patch("gui.DepthEngine", return_value=fake_engine) as mock_engine_cls:
                created_threads = []
                orig_thread = threading.Thread

                def capture_thread(*args, **kwargs):
                    th = orig_thread(*args, **kwargs)
                    created_threads.append(th)
                    return th

                with patch("gui.threading.Thread", side_effect=capture_thread):
                    app.retry_engine_init()
                for th in created_threads:
                    th.join(timeout=5)

            app.drain_after()
            mock_engine_cls.assert_called_once_with(auto_download=False)
            self.assertIs(app.engine, fake_engine)
            self.assertEqual(app.status_label.text, "Engine ready.")
            self.assertFalse(app.retry_btn.packed)
            for btn in (
                app.select_wp_btn,
                app.rand_wp_btn,
                app.import_pkg_btn,
                app.export_pkg_btn,
                app.auto_layout_btn,
                app.rand_style_btn,
                app.save_img_btn,
            ):
                self.assertEqual(btn.state, "normal")

    def test_cancel_random_wallpaper_deletes_tmp_restores_all_buttons_and_keeps_wallpaper(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            prev_wp = os.path.join(tmpdir, "previous.png")
            Image.new("RGB", (64, 64), color="blue").save(prev_wp)
            prev_img = Image.new("RGBA", (620, 348), color="blue")

            app = _make_headless_gui(tmpdir)
            app.engine = MagicMock()
            app.wallpaper_path = prev_wp
            app.config_data["wallpaper_path"] = prev_wp
            app.raw_wp_image = prev_img

            chunk1_seen = threading.Event()
            allow_chunk2 = threading.Event()

            def on_chunk(idx, _chunk):
                if idx == 1:
                    chunk1_seen.set()
                    allow_chunk2.wait(timeout=5)

            created_threads = []
            orig_thread = threading.Thread

            def capture_thread(*args, **kwargs):
                th = orig_thread(*args, **kwargs)
                created_threads.append(th)
                return th

            with patch.object(gui, "APP_DIR", tmpdir), patch.object(
                gui, "RANDOM_WP_PATH", os.path.join(tmpdir, "random_wallpaper.jpg")
            ), patch(
                "gui.urllib.request.urlopen",
                return_value=FakeResponse(
                    [b"part1", b"part2"], content_length=10, on_chunk=on_chunk
                ),
            ) as mock_open, patch("gui.threading.Thread", side_effect=capture_thread):
                app.fetch_random_wallpaper()
                self.assertTrue(app.cancel_btn.packed)
                self.assertTrue(chunk1_seen.wait(timeout=5))
                app.cancel_active_download()
                allow_chunk2.set()
                for th in created_threads:
                    th.join(timeout=5)

            app.drain_after()
            _, kwargs = mock_open.call_args
            self.assertEqual(kwargs.get("timeout"), 20)
            self.assertFalse(app.cancel_btn.packed)
            self.assertEqual(app.wallpaper_path, prev_wp)
            self.assertIs(app.raw_wp_image, prev_img)
            self.assertEqual([f for f in os.listdir(tmpdir) if f.endswith(".tmp")], [])
            for btn in (
                app.select_wp_btn,
                app.rand_wp_btn,
                app.import_pkg_btn,
                app.export_pkg_btn,
                app.auto_layout_btn,
                app.rand_style_btn,
                app.save_img_btn,
            ):
                self.assertEqual(btn.state, "normal")

    def test_cancel_u2net_download_deletes_tmp_restores_buttons_and_keeps_wallpaper(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            prev_wp = os.path.join(tmpdir, "previous.png")
            Image.new("RGB", (64, 64), color="green").save(prev_wp)
            prev_img = Image.new("RGBA", (620, 348), color="green")

            app = _make_headless_gui(
                tmpdir, {"cutout_mode": "Salient Subject (U-2-Netp - 4.7MB)"}
            )
            app.engine = MagicMock()
            app.wallpaper_path = prev_wp
            app.raw_wp_image = prev_img

            chunk1_seen = threading.Event()
            allow_chunk2 = threading.Event()

            def on_chunk(idx, _chunk):
                if idx == 1:
                    chunk1_seen.set()
                    allow_chunk2.wait(timeout=5)

            created_threads = []
            orig_thread = threading.Thread

            def capture_thread(*args, **kwargs):
                th = orig_thread(*args, **kwargs)
                created_threads.append(th)
                return th

            u2netp_path = os.path.join(tmpdir, "u2netp.onnx")
            with patch.object(gui, "APP_DIR", tmpdir), patch.object(
                depth_engine, "APP_DIR", tmpdir
            ), patch.object(depth_engine, "U2NETP_PATH", u2netp_path), patch(
                "depth_engine.urllib.request.urlopen",
                return_value=FakeResponse(
                    [b"chunk1", b"chunk2"], content_length=12, on_chunk=on_chunk
                ),
            ), patch("gui.threading.Thread", side_effect=capture_thread):
                app.process_wallpaper(prev_wp)
                self.assertTrue(chunk1_seen.wait(timeout=5))
                app.drain_after(only_delay=0)
                self.assertTrue(app.cancel_btn.packed)
                app.cancel_active_download()
                allow_chunk2.set()
                for th in created_threads:
                    th.join(timeout=5)

            app.drain_after()
            app.engine.compute_subject_mask.assert_not_called()
            self.assertFalse(os.path.exists(u2netp_path))
            self.assertEqual([f for f in os.listdir(tmpdir) if f.endswith(".tmp")], [])
            self.assertIs(app.raw_wp_image, prev_img)
            for btn in (
                app.select_wp_btn,
                app.rand_wp_btn,
                app.import_pkg_btn,
                app.export_pkg_btn,
                app.auto_layout_btn,
                app.rand_style_btn,
                app.save_img_btn,
            ):
                self.assertEqual(btn.state, "normal")

    def test_exception_messages_captured_by_value_after_except_exits(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wp = os.path.join(tmpdir, "wp.png")
            Image.new("RGB", (32, 32), color="red").save(wp)

            app = _make_headless_gui(tmpdir)
            app.engine = MagicMock()
            app.engine.compute_depth.side_effect = RuntimeError("boom-inference-err")

            created_threads = []
            orig_thread = threading.Thread

            def capture_thread(*args, **kwargs):
                th = orig_thread(*args, **kwargs)
                created_threads.append(th)
                return th

            with patch.object(gui, "APP_DIR", tmpdir), patch(
                "gui.urllib.request.urlopen", side_effect=RuntimeError("boom-fetch-err")
            ), patch("gui.threading.Thread", side_effect=capture_thread):
                app.fetch_random_wallpaper()
                for th in created_threads:
                    th.join(timeout=5)
            app.drain_after()
            self.assertIn("boom-fetch-err", app.info_lbl.text)

            created_threads.clear()
            with patch.object(gui, "APP_DIR", tmpdir), patch(
                "gui.threading.Thread", side_effect=capture_thread
            ):
                app.process_wallpaper(wp)
                for th in created_threads:
                    th.join(timeout=5)
            app.drain_after()
            self.assertIn("boom-inference-err", app.info_lbl.text)

    def test_drag_and_sliders_defer_config_writes_debounce_preview_and_apply_atomically(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            app = _make_headless_gui(tmpdir)
            app.raw_wp_image = Image.new("RGBA", (620, 348), color="black")
            app.raw_depth_image = Image.new("L", (620, 348), color=128)

            # Write initial saved config
            with patch.object(gui, "APP_DIR", tmpdir), patch.object(
                gui, "CONFIG_PATH", cfg_path
            ):
                app.save_config()
                with open(cfg_path, "rb") as f:
                    initial_bytes = f.read()
                self.assertEqual(app.apply_btn.text, "Apply Wallpaper")

                preview_calls = []
                app.update_preview = lambda: preview_calls.append(1)

                # Rapid drag + slider scrubs
                event1 = MagicMock(x=100, y=100)
                event2 = MagicMock(x=250, y=180)
                app.update_position_from_mouse(event1)
                app.update_position_from_mouse(event2)
                app.on_threshold_changed(160)
                app.on_blur_changed(4)
                app.on_transition_changed(18)
                app.on_size_changed(200)

                # Zero config writes occurred during drags/sliders
                with open(cfg_path, "rb") as f:
                    self.assertEqual(f.read(), initial_bytes)
                # Unsaved indicator is shown
                self.assertTrue(app.has_unsaved_changes())
                self.assertEqual(app.apply_btn.text, "Apply Wallpaper *")

                # Debouncing: 5 prior timers canceled, only 1 pending 30ms timer
                self.assertEqual(len(app._cancelled_ids), 5)
                self.assertEqual(len(app._after_queue), 1)
                pending_delay = next(iter(app._after_queue.values()))[0]
                self.assertEqual(pending_delay, 30)
                self.assertEqual(len(preview_calls), 0)

                # Fire debounced preview
                app.drain_after()
                self.assertEqual(len(preview_calls), 1)

                # Apply Wallpaper commits atomically and clears unsaved indicator
                with patch("subprocess.Popen") as mock_popen:
                    app.apply_to_desktop()
                    mock_popen.assert_called_once()

                self.assertFalse(app.has_unsaved_changes())
                self.assertEqual(app.apply_btn.text, "Apply Wallpaper")
                with open(cfg_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(saved["threshold"], 160)
                self.assertEqual(saved["blur_radius"], 4)
                self.assertEqual(saved["transition_width"], 18)
                self.assertEqual(saved["font_size"], 200)
                self.assertEqual([f for f in os.listdir(tmpdir) if f.endswith(".tmp")], [])


if __name__ == "__main__":
    unittest.main()
