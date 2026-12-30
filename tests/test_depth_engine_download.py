import hashlib
import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import MagicMock, patch

import depth_engine


class MockStreamingResponse:
    """Mock urllib response that yields chunks sequentially and supports context manager."""

    def __init__(self, chunks, headers=None, on_read=None, raise_on_read_index=None, read_exc=None):
        self._chunks = list(chunks)
        self._index = 0
        self.headers = headers if headers is not None else {}
        self._on_read = on_read
        self._raise_on_read_index = raise_on_read_index
        self._read_exc = read_exc
        self.read_calls = 0

    def read(self, size=-1):
        call_idx = self.read_calls
        self.read_calls += 1
        if self._on_read is not None:
            self._on_read(call_idx)
        if self._raise_on_read_index is not None and call_idx == self._raise_on_read_index:
            raise self._read_exc
        if self._index >= len(self._chunks):
            return b""
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TestDepthEngineDownload(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.target_path = os.path.join(self.temp_dir.name, "model-small.onnx")
        self.part_path = self.target_path + ".part"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_streaming_download_success_and_atomic_part_rename(self):
        chunks = [b"a" * 65536, b"b" * 32768, b"c" * 1024]
        payload = b"".join(chunks)
        expected_hash = hashlib.sha256(payload).hexdigest()
        progress_events = []

        def on_read(call_idx):
            # After the first chunk is written, .part should exist while target does not yet
            if call_idx == 1:
                self.assertTrue(os.path.exists(self.part_path))
                self.assertFalse(os.path.exists(self.target_path))

        mock_resp = MockStreamingResponse(
            chunks,
            headers={"Content-Length": str(len(payload))},
            on_read=on_read,
        )

        with patch("depth_engine.urllib.request.urlopen", return_value=mock_resp) as mock_urlopen, \
             patch("depth_engine.APP_DIR", self.temp_dir.name):
            result = depth_engine.download_model_file(
                "https://example.com/model.onnx",
                self.target_path,
                "Test Model",
                expected_hash,
                progress_callback=lambda dl, total: progress_events.append((dl, total)),
                timeout=15,
            )

        self.assertTrue(result)
        mock_urlopen.assert_called_once_with("https://example.com/model.onnx", timeout=15)
        self.assertTrue(os.path.exists(self.target_path))
        self.assertFalse(os.path.exists(self.part_path))
        with open(self.target_path, "rb") as f:
            self.assertEqual(f.read(), payload)
        self.assertEqual(
            progress_events,
            [
                (0, len(payload)),
                (65536, len(payload)),
                (65536 + 32768, len(payload)),
                (len(payload), len(payload)),
            ],
        )

    def test_missing_content_length_reports_zero_total(self):
        chunks = [b"hello ", b"world"]
        payload = b"".join(chunks)
        expected_hash = hashlib.sha256(payload).hexdigest()
        progress_events = []

        mock_resp = MockStreamingResponse(chunks, headers={})

        with patch("depth_engine.urllib.request.urlopen", return_value=mock_resp), \
             patch("depth_engine.APP_DIR", self.temp_dir.name):
            result = depth_engine.download_model_file(
                "https://example.com/model.onnx",
                self.target_path,
                "Test Model",
                expected_hash,
                progress_callback=lambda dl, total: progress_events.append((dl, total)),
            )

        self.assertTrue(result)
        self.assertTrue(os.path.exists(self.target_path))
        self.assertFalse(os.path.exists(self.part_path))
        self.assertEqual(
            progress_events,
            [(0, 0), (6, 0), (11, 0)],
        )

    def test_sha256_mismatch_deletes_part_and_returns_false(self):
        chunks = [b"corrupted-bytes-1", b"corrupted-bytes-2"]
        mock_resp = MockStreamingResponse(
            chunks,
            headers={"Content-Length": str(sum(len(c) for c in chunks))},
        )

        with patch("depth_engine.urllib.request.urlopen", return_value=mock_resp), \
             patch("depth_engine.APP_DIR", self.temp_dir.name):
            result = depth_engine.download_model_file(
                "https://example.com/model.onnx",
                self.target_path,
                "Test Model",
                "0" * 64,
            )

        self.assertFalse(result)
        self.assertFalse(os.path.exists(self.part_path))
        self.assertFalse(os.path.exists(self.target_path))

    def test_socket_timeout_on_open_returns_false_and_leaves_no_files(self):
        with patch("depth_engine.urllib.request.urlopen", side_effect=socket.timeout("timed out")), \
             patch("depth_engine.APP_DIR", self.temp_dir.name):
            result = depth_engine.download_model_file(
                "https://example.com/model.onnx",
                self.target_path,
                "Test Model",
                "0" * 64,
                timeout=5,
            )

        self.assertFalse(result)
        self.assertFalse(os.path.exists(self.part_path))
        self.assertFalse(os.path.exists(self.target_path))

    def test_socket_timeout_mid_stream_cleans_up_part_file(self):
        mock_resp = MockStreamingResponse(
            [b"x" * 1024, b"y" * 1024],
            headers={"Content-Length": "2048"},
            raise_on_read_index=1,
            read_exc=socket.timeout("read timed out"),
        )

        with patch("depth_engine.urllib.request.urlopen", return_value=mock_resp), \
             patch("depth_engine.APP_DIR", self.temp_dir.name):
            result = depth_engine.download_model_file(
                "https://example.com/model.onnx",
                self.target_path,
                "Test Model",
                "0" * 64,
                timeout=5,
            )

        self.assertFalse(result)
        self.assertFalse(os.path.exists(self.part_path))
        self.assertFalse(os.path.exists(self.target_path))

    def test_mid_stream_cancellation_aborts_and_deletes_part_file(self):
        cancel_event = threading.Event()
        chunks = [b"chunk1", b"chunk2", b"chunk3"]
        payload = b"".join(chunks)
        expected_hash = hashlib.sha256(payload).hexdigest()
        progress_events = []

        def on_progress(dl, total):
            progress_events.append((dl, total))
            if dl >= len(chunks[0]):
                cancel_event.set()

        mock_resp = MockStreamingResponse(
            chunks,
            headers={"Content-Length": str(len(payload))},
        )

        with patch("depth_engine.urllib.request.urlopen", return_value=mock_resp), \
             patch("depth_engine.APP_DIR", self.temp_dir.name):
            result = depth_engine.download_model_file(
                "https://example.com/model.onnx",
                self.target_path,
                "Test Model",
                expected_hash,
                progress_callback=on_progress,
                cancel_event=cancel_event,
            )

        self.assertFalse(result)
        # Should stop after reading chunk 0 without reading chunk 1 or chunk 2
        self.assertEqual(mock_resp.read_calls, 1)
        self.assertFalse(os.path.exists(self.part_path))
        self.assertFalse(os.path.exists(self.target_path))

    def test_download_model_and_download_u2net_forward_cancel_event_and_timeout(self):
        cancel_event = threading.Event()
        cb = MagicMock()

        with patch("depth_engine.download_model_file", return_value=True) as mock_dl:
            self.assertTrue(depth_engine.download_model(cb, cancel_event=cancel_event, timeout=45))
            mock_dl.assert_called_once_with(
                depth_engine.MODEL_URL,
                depth_engine.MODEL_PATH,
                "MiDaS Depth",
                depth_engine.MODEL_HASH,
                progress_callback=cb,
                cancel_event=cancel_event,
                timeout=45,
            )

        with patch("depth_engine.download_model_file", return_value=True) as mock_dl:
            self.assertTrue(depth_engine.download_u2net("u2net", cb, cancel_event=cancel_event, timeout=60))
            mock_dl.assert_called_once_with(
                depth_engine.U2NET_URL,
                depth_engine.U2NET_PATH,
                "U-2-Net (176MB)",
                depth_engine.U2NET_HASH,
                progress_callback=cb,
                cancel_event=cancel_event,
                timeout=60,
            )


def _install_windows_stubs():
    stubs = {}
    if "win32api" not in sys.modules:
        m = types.ModuleType("win32api")
        m.GetSystemMetrics = lambda idx: 1920 if idx == 0 else 1080
        m.GetLastError = lambda: 0
        stubs["win32api"] = m
    for name in ("win32con", "win32event", "winerror", "winreg"):
        if name not in sys.modules:
            m = types.ModuleType(name)
            if name == "winerror":
                m.ERROR_ALREADY_EXISTS = 183
            if name == "winreg":
                m.HKEY_CURRENT_USER = 0
                m.KEY_READ = 0
                m.KEY_SET_VALUE = 0
                m.REG_SZ = 1
                m.OpenKey = MagicMock(side_effect=OSError("no registry on linux"))
            stubs[name] = m
    for k, v in stubs.items():
        sys.modules[k] = v
    return stubs


class TestGuiDownloadControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _install_windows_stubs()
        import gui as gui_module
        cls.gui_module = gui_module

    def _create_app(self):
        # Prevent automatic background init during __init__ so tests drive it deterministically
        with patch.object(self.gui_module.DepthClockGUI, "start_engine_initialization", return_value=True):
            app = self.gui_module.DepthClockGUI()
        app.update()
        return app

    def _pump(self, app, cycles=5):
        for _ in range(cycles):
            app.update()
            time.sleep(0.01)

    def test_progress_bar_determinate_and_indeterminate_updates(self):
        app = self._create_app()
        try:
            # Controls are hidden when idle
            self.assertFalse(app.download_controls_frame.winfo_ismapped())

            app._show_download_progress()
            self._pump(app)
            self.assertTrue(app.download_controls_frame.winfo_ismapped())
            self.assertTrue(app.cancel_download_btn.winfo_ismapped())
            self.assertFalse(app.retry_download_btn.winfo_ismapped())

            # Determinate update: 29 MB / 58 MB -> 50%
            app.update_download_progress(29 * 1024 * 1024, 58 * 1024 * 1024)
            self._pump(app)
            self.assertIn("50%", app.status_label.cget("text"))
            self.assertIn("29.0 / 58.0 MB", app.status_label.cget("text"))
            self.assertAlmostEqual(app.download_progress_bar.get(), 0.5, places=2)

            # Indeterminate update when Content-Length is missing (0)
            app.update_download_progress(12 * 1024 * 1024, 0)
            self._pump(app)
            self.assertIn("12.0 MB", app.status_label.cget("text"))
            self.assertTrue(app._progress_indeterminate)

            # Hiding controls stops indeterminate mode and hides frame
            app._hide_download_controls()
            self._pump(app)
            self.assertFalse(app._progress_indeterminate)
            self.assertFalse(app.download_controls_frame.winfo_ismapped())
        finally:
            app.destroy()

    def test_initialize_depth_engine_failure_shows_retry_and_skips_engine(self):
        app = self._create_app()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                missing_model = os.path.join(tmpdir, "model-small.onnx")
                with patch.object(self.gui_module, "MODEL_PATH", missing_model), \
                     patch.object(self.gui_module, "download_model", return_value=False) as mock_dl, \
                     patch.object(self.gui_module, "DepthEngine") as mock_engine:
                    app.initialize_depth_engine()
                    self._pump(app)

                mock_dl.assert_called_once()
                mock_engine.assert_not_called()
                self.assertIn("Retry", app.status_label.cget("text"))
                self.assertTrue(app.retry_download_btn.winfo_ismapped())
                self.assertFalse(app.cancel_download_btn.winfo_ismapped())
                self.assertEqual(app.select_wp_btn.cget("state"), "disabled")
        finally:
            app.destroy()

    def test_retry_prevents_duplicate_concurrent_threads(self):
        app = self._create_app()
        try:
            started = threading.Event()
            release = threading.Event()
            call_count = 0

            def blocking_download(cb, cancel_event=None):
                nonlocal call_count
                call_count += 1
                started.set()
                release.wait(timeout=5)
                return False

            with tempfile.TemporaryDirectory() as tmpdir:
                missing_model = os.path.join(tmpdir, "model-small.onnx")
                with patch.object(self.gui_module, "MODEL_PATH", missing_model), \
                     patch.object(self.gui_module, "download_model", side_effect=blocking_download):
                    self.assertTrue(app.start_engine_initialization())
                    self.assertTrue(started.wait(timeout=2))
                    # Second attempt while first is active must be rejected
                    self.assertFalse(app.start_engine_initialization())
                    release.set()
                    time.sleep(0.1)
                    self._pump(app)

            self.assertEqual(call_count, 1)
        finally:
            app.destroy()

    def test_u2net_download_failure_re_enables_controls_and_skips_compute(self):
        app = self._create_app()
        try:
            app.engine = MagicMock()
            app.config_data["cutout_mode"] = "Salient Subject (U-2-Net - 176MB)"
            with tempfile.TemporaryDirectory() as tmpdir:
                fake_img = os.path.join(tmpdir, "wp.png")
                with open(fake_img, "wb") as f:
                    f.write(b"fake")

                with patch.object(self.gui_module, "APP_DIR", tmpdir), \
                     patch("depth_engine.download_u2net", return_value=False) as mock_u2net:
                    app.process_wallpaper(fake_img)
                    # Wait for background thread to finish
                    deadline = time.time() + 3
                    while app._download_in_progress and time.time() < deadline:
                        self._pump(app, cycles=1)
                    self._pump(app)

                mock_u2net.assert_called_once()
                app.engine.compute_subject_mask.assert_not_called()
                self.assertEqual(app.select_wp_btn.cget("state"), "normal")
                self.assertTrue(app.retry_download_btn.winfo_ismapped())
                self.assertEqual(app._retry_action, ("process_wallpaper", fake_img))
        finally:
            app.destroy()


if __name__ == "__main__":
    unittest.main()
