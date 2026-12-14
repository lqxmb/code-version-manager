#!/usr/bin/python3
import io
import json
import unittest
from datetime import datetime
from email.message import Message
from email.utils import formatdate
from unittest import mock
from urllib.error import HTTPError

from test_application_updates import ApplicationUpdateFixtures, MODULE


class ApplicationUpdateRateLimitTest(ApplicationUpdateFixtures, unittest.TestCase):
    def test_retry_settings_preserve_other_sections_and_success_interval(self):
        now = 1600000000
        MODULE.save_git_default_settings("example", "User", "user@example.com")
        MODULE.save_window_settings(1200, 800, True)
        MODULE.save_application_update_settings(last_success=now - MODULE.UPDATE_INTERVAL)
        MODULE.save_application_update_settings(retry_until=now + 600)
        MODULE.save_application_update_settings(automatic=False)
        self.assertEqual((False, now - MODULE.UPDATE_INTERVAL), MODULE.application_update_settings())
        self.assertEqual(now + 600, MODULE.application_update_retry_until())
        self.assertFalse(MODULE.application_update_due(now + 600))
        MODULE.save_application_update_settings(automatic=True)
        self.assertFalse(MODULE.application_update_due(now + 599))
        self.assertTrue(MODULE.application_update_due(now + 600))
        MODULE.save_application_update_settings(last_success=now + 600, retry_until=0)
        self.assertEqual(0, MODULE.application_update_retry_until())
        self.assertFalse(MODULE.application_update_due(now + 600))
        self.assertEqual((1200, 800, True), MODULE.window_settings())
        self.assertEqual(("example", "User", "user@example.com"), MODULE.git_default_settings())

    def test_retry_settings_default_invalid_and_expired_values(self):
        self.assertEqual(0, MODULE.application_update_retry_until())
        self.settings.parent.mkdir()
        for value in ("bad", "nan", "inf", "-1", "999999999999999", ""):
            with self.subTest(value=value):
                self.settings.write_text("[updates]\nretry_until=" + value)
                self.assertEqual(0, MODULE.application_update_retry_until())
                self.assertTrue(MODULE.application_update_due(1600000000))
        self.settings.write_text("[updates]\nretry_until=100")
        self.assertTrue(MODULE.application_update_due(1600000000))

    def test_rate_limit_headers_and_latest_valid_deadline(self):
        now = 1600000000
        cases = (
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(now + 601)}, now + 601),
            (429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(now + 600)}, now + 600),
            (403, {"Retry-After": "120"}, now + 120),
            (429, {"Retry-After": formatdate(now + 600, usegmt=True)}, now + 600),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(now + 600),
                   "Retry-After": "1200"}, now + 1200),
            (429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(now + 1200),
                   "Retry-After": formatdate(now + 600, usegmt=True)}, now + 1200),
            (429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "invalid",
                   "Retry-After": "120"}, now + 120),
            (403, {"X-RateLimit-Remaining": "12", "X-RateLimit-Reset": str(now + 1200),
                   "Retry-After": "120"}, now + 120),
        )
        for code, values, deadline in cases:
            with self.subTest(code=code, values=values):
                headers = Message()
                for name, value in values.items():
                    headers[name.lower()] = value
                error = HTTPError(MODULE.UPDATE_API_URL, code, "error", headers, None)
                with mock.patch.object(MODULE.time, "time", return_value=now), \
                        mock.patch.object(MODULE, "_open_update_url", side_effect=error):
                    with self.assertRaises(MODULE.ApplicationUpdateRateLimitError) as raised:
                        MODULE.check_application_update()
                self.assertEqual(deadline, raised.exception.retry_at)
                message = str(raised.exception)
                self.assertIn(datetime.fromtimestamp(deadline).astimezone().strftime("%Y-%m-%d %H:%M:%S"), message)
                self.assertIn("UTC", message)
                if deadline == now + 601:
                    self.assertIn("11 分钟", message)
                self.assertFalse(self.settings.exists())

    def test_invalid_headers_and_permission_errors_have_no_deadline(self):
        now = 1600000000
        cases = [{}, {"X-RateLimit-Reset": str(now + 600)},
                 {"X-RateLimit-Remaining": "12", "X-RateLimit-Reset": str(now + 600)}]
        cases.extend({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": value}
                     for value in ("bad", "nan", "inf", "-1", "1.25", "", str(now), str(now - 1), "9" * 400))
        cases.extend({"Retry-After": value}
                     for value in ("bad", "nan", "inf", "-1", "1.5", "0", "9" * 400,
                                   formatdate(now - 1, usegmt=True), formatdate(now, usegmt=True)))
        for code in (403, 429):
            for headers in cases:
                with self.subTest(code=code, headers=headers), \
                        mock.patch.object(MODULE.time, "time", return_value=now), \
                        mock.patch.object(MODULE, "_open_update_url", side_effect=HTTPError(
                            MODULE.UPDATE_API_URL, code, "error", headers, None)):
                    with self.assertRaises(MODULE.GitError) as raised:
                        MODULE.check_application_update()
                    self.assertNotIsInstance(raised.exception, MODULE.ApplicationUpdateRateLimitError)
                    self.assertNotIn("预计", str(raised.exception))
        self.assertFalse(self.settings.exists())


class ApplicationUpdateRateLimitUiTest(ApplicationUpdateFixtures, unittest.TestCase):
    def setUp(self):
        super().setUp()
        if not MODULE.Gtk.init_check()[0]:
            self.skipTest("GTK display is unavailable")
        with mock.patch.object(MODULE.VersionManagerWindow, "load_workspace"):
            self.window = MODULE.VersionManagerWindow(None, self.root)
        self.addCleanup(self.window.destroy)

    def test_wait_survives_dialog_reopen_restart_and_expires(self):
        now = 1600000000
        deadline = now + 601
        last_success = now - MODULE.UPDATE_INTERVAL
        MODULE.save_application_update_settings(last_success=last_success)
        error = HTTPError(MODULE.UPDATE_API_URL, 403, "error", {
            "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(deadline)}, None)
        def complete(operation, callback):
            callback(operation(), "")
        with mock.patch.object(MODULE.time, "time", return_value=now), \
                mock.patch.object(MODULE, "_open_update_url", side_effect=error) as request, \
                mock.patch.object(self.window, "_application_update_worker", side_effect=complete) as worker:
            self.window.on_check_application_update(None)
            self.assertFalse(self.window.update_checking)
            self.assertEqual(deadline, MODULE.application_update_retry_until())
            self.assertEqual((True, last_success), MODULE.application_update_settings())
            self.assertIn("11 分钟", self.window.update_description.get_text())
            self.window._automatic_application_update()
            self.window.on_check_application_update(None)
            worker.assert_called_once()
            request.assert_called_once()
            self.window.update_dialog.destroy()
            self.window.on_application_update_details(None)
            self.assertIn("预计于", self.window.update_description.get_text())
            self.assertIn("UTC", self.window.update_description.get_text())
            self.assertFalse(self.window.update_manual_check)
            with mock.patch.object(MODULE.VersionManagerWindow, "load_workspace"):
                restarted = MODULE.VersionManagerWindow(None, self.root)
            self.addCleanup(restarted.destroy)
            with mock.patch.object(restarted, "_application_update_worker") as restarted_worker:
                restarted._automatic_application_update()
                restarted.on_check_application_update(None)
                restarted_worker.assert_not_called()
                self.assertIn("限流", restarted.update_description.get_text())
        with mock.patch.object(MODULE.time, "time", return_value=deadline), \
                mock.patch.object(MODULE, "_open_update_url", return_value=io.BytesIO(json.dumps(self.record).encode())) as request, \
                mock.patch.object(restarted, "_application_update_worker", side_effect=complete):
            self.assertTrue(MODULE.application_update_due())
            restarted.on_check_application_update(None)
            request.assert_called_once()
            self.assertEqual(0, MODULE.application_update_retry_until())
            self.assertEqual(0, restarted.update_retry_until)
            self.assertEqual((True, deadline), MODULE.application_update_settings())
            self.assertFalse(MODULE.application_update_due())
            self.assertIn("已是最新版本", restarted.update_description.get_text())
            buffer = restarted.update_notes.get_buffer()
            self.assertNotIn("限流", buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True))

    def test_automatic_rate_limit_silent_and_manual_wait_visible(self):
        now = 1600000000
        error = HTTPError(MODULE.UPDATE_API_URL, 429, "error", {"Retry-After": "120"}, None)
        with mock.patch.object(MODULE.time, "time", return_value=now), \
                mock.patch.object(MODULE, "_open_update_url", side_effect=error) as request, \
                mock.patch.object(self.window, "_application_update_worker",
                                  side_effect=lambda operation, callback: callback(operation(), "")):
            self.window._automatic_application_update()
            self.assertIsNone(self.window.update_dialog)
            self.assertEqual((True, 0), MODULE.application_update_settings())
            self.assertEqual(now + 120, MODULE.application_update_retry_until())
            self.window.on_check_application_update(None)
            self.assertIn("2 分钟", self.window.update_description.get_text())
            request.assert_called_once()

    def test_save_failure_keeps_session_wait_and_reports_on_manual_check(self):
        now = 1600000000
        error = HTTPError(MODULE.UPDATE_API_URL, 429, "error", {"Retry-After": "120"}, None)
        with mock.patch.object(MODULE.time, "time", return_value=now), \
                mock.patch.object(MODULE, "_open_update_url", side_effect=error) as request, \
                mock.patch.object(MODULE, "save_application_update_settings", side_effect=OSError("disk full")), \
                mock.patch.object(self.window, "_application_update_worker",
                                  side_effect=lambda operation, callback: callback(operation(), "")) as worker:
            self.window._automatic_application_update()
            self.assertIsNone(self.window.update_dialog)
            self.assertFalse(self.settings.exists())
            self.window._automatic_application_update()
            self.window.on_check_application_update(None)
            self.assertIn("限流", self.window.update_description.get_text())
            buffer = self.window.update_notes.get_buffer()
            self.assertIn("无法保存限流等待时间", buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True))
            self.assertIn("disk full", buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True))
            worker.assert_called_once()
            request.assert_called_once()

    def test_destroyed_window_drops_rate_limit_before_persisting(self):
        callbacks = []
        now = 1600000000
        error = HTTPError(MODULE.UPDATE_API_URL, 429, "error", {"Retry-After": "120"}, None)
        with mock.patch.object(MODULE.time, "time", return_value=now), \
                mock.patch.object(MODULE, "_open_update_url", side_effect=error), \
                mock.patch.object(MODULE.threading, "Thread") as thread, \
                mock.patch.object(MODULE.GLib, "idle_add", side_effect=lambda *args: callbacks.append(args)):
            self.window._check_application_update(False)
            thread.call_args.kwargs["target"]()
            self.assertFalse(self.settings.exists())
            self.assertIsInstance(callbacks[0][1], MODULE.ApplicationUpdateRateLimitError)
            self.window.destroy()
            callbacks[0][0](*callbacks[0][1:])
            self.assertFalse(self.settings.exists())


if __name__ == "__main__":
    unittest.main()
