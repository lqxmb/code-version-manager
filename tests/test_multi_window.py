#!/usr/bin/python3
import importlib.util
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock


SOURCE = Path(__file__).parents[1] / "src" / "code_version_manager.py"
SPEC = importlib.util.spec_from_file_location("code_version_manager_multi_window", SOURCE)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class MultiWindowTest(unittest.TestCase):
    def setUp(self):
        if not MODULE.Gtk.init_check()[0]:
            self.skipTest("GTK display is unavailable")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        settings = mock.patch.object(MODULE, "settings_file_path", return_value=self.root / "settings.ini")
        settings.start()
        self.addCleanup(settings.stop)
        due = mock.patch.object(MODULE, "application_update_due", return_value=False)
        due.start()
        self.addCleanup(due.stop)
        self.app = MODULE.VersionManagerApplication()
        self.assertEqual(MODULE.APP_ID, self.app.get_application_id())
        # Register a private test application; never activate the user's app.
        self.app.set_application_id(MODULE.APP_ID + ".Test" + uuid.uuid4().hex)
        self.app.register(None)
        self.addCleanup(self.finish_application)
        self.addCleanup(self.destroy_windows)

    def destroy_windows(self):
        for window in list(self.app.main_windows()):
            window.destroy()

    def finish_application(self):
        # run() performs the normal D-Bus and GTK shutdown after direct register().
        with mock.patch.object(self.app, "new_window"):
            self.app.run(["test-multi-window"])

    def repository(self, name):
        path = self.root / name
        path.mkdir()
        MODULE.subprocess.run(["git", "init", str(path)], check=True,
                              stdout=MODULE.subprocess.PIPE, stderr=MODULE.subprocess.PIPE)
        repo = MODULE.GitRepository(path)
        repo.run(["symbolic-ref", "HEAD", "refs/heads/main"])
        repo.run(["config", "user.name", "Test"])
        repo.run(["config", "user.email", "test@example.com"])
        (path / "source.txt").write_text(name)
        repo.run(["add", "."])
        repo.run(["commit", "-m", "initial"])
        return repo

    def test_repeated_activation_and_new_window_action_create_independent_windows(self):
        repo = self.repository("first")
        with mock.patch.object(MODULE, "configured_repository", return_value=repo.path) as configured:
            self.app.activate()
            first = self.app.main_windows()[0]
            self.app.activate()
            self.assertEqual(2, len(self.app.main_windows()))
            first.new_window_button.clicked()
            self.assertEqual(3, len(self.app.main_windows()))
            configured.assert_called_once_with()
        self.assertEqual(repo.path, first.workspace_path)
        self.assertEqual(2, sum(window.workspace_path is None for window in self.app.main_windows()))
        self.assertEqual(["<Primary><Shift>n"], self.app.get_accels_for_action("app.new-window"))
        self.assertIn("first", first.get_title())

    def test_keyboard_shortcut_creates_a_window(self):
        window = self.app.new_window()
        while MODULE.Gtk.events_pending():
            MODULE.Gtk.main_iteration_do(False)
        event = MODULE.Gdk.Event.new(MODULE.Gdk.EventType.KEY_PRESS)
        event.window = window.get_window()
        event.keyval = MODULE.Gdk.KEY_N
        event.state = MODULE.Gdk.ModifierType.CONTROL_MASK | MODULE.Gdk.ModifierType.SHIFT_MASK
        _found, keys = MODULE.Gdk.Keymap.get_for_display(window.get_display()).get_entries_for_keyval(
            MODULE.Gdk.KEY_N,
        )
        event.hardware_keycode = keys[0].keycode
        event.group = keys[0].group
        event.set_device(window.get_display().get_default_seat().get_keyboard())
        self.assertTrue(window.activate_key(event.key))
        self.assertEqual(2, len(self.app.main_windows()))

    def test_secondary_process_activation_creates_a_window_in_primary_application(self):
        self.app.new_window()
        script = """
import sys
import gi
from gi.repository import Gio
application = Gio.Application(application_id=sys.argv[1])
raise SystemExit(application.run(['test-secondary-launch']))
"""
        process = MODULE.subprocess.Popen(
            [MODULE.sys.executable, "-c", script, self.app.get_application_id()],
            stdout=MODULE.subprocess.PIPE, stderr=MODULE.subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                while MODULE.Gtk.events_pending():
                    MODULE.Gtk.main_iteration_do(False)
                if process.poll() is not None and len(self.app.main_windows()) == 2:
                    break
                time.sleep(0.01)
            self.assertEqual(0, process.poll())
            self.assertEqual(2, len(self.app.main_windows()))
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

    def test_blank_window_never_initializes_a_directory(self):
        before = set(self.root.iterdir())
        with mock.patch.object(MODULE, "GitRepository") as repository, \
                mock.patch.object(MODULE, "prepare_workspace_release_files") as prepare:
            window = self.app.new_window()
            window.on_enable_versioning()
            window.on_git_account(None)
            window.on_publish_software(None)
            repository.assert_not_called()
            prepare.assert_not_called()
        self.assertIsNone(window.workspace_path)
        self.assertEqual("empty", window.info_mode)
        self.assertEqual("打开工作空间", window.info_action_button.get_label())
        for widget in (window.git_account_button, window.advanced_button, window.save_button,
                       window.sync_local_button, window.sync_remote_button, window.log_button):
            self.assertFalse(widget.is_sensitive())
        self.assertEqual(before, set(self.root.iterdir()))
        with mock.patch.object(window, "on_open_workspace") as opened:
            window.info_bar.response(MODULE.Gtk.ResponseType.OK)
            opened.assert_called_once_with(None)

    def test_different_workspaces_and_logs_stay_independent(self):
        first_repo, second_repo = self.repository("first"), self.repository("second")
        first, second = self.app.new_window(first_repo.path), self.app.new_window(second_repo.path)
        first._set_operation_status("first operation")
        second._set_operation_status("second operation")
        first.busy = True
        self.assertTrue(first.emit("delete-event", None))
        self.assertFalse(second.emit("delete-event", None))
        self.assertEqual(second_repo.path, second.workspace_path)
        self.assertNotIn("first operation", second._operation_log_text())
        self.assertNotIn("second operation", first._operation_log_text())
        first.busy = False
        first.destroy()
        self.assertEqual([second], self.app.main_windows())
        second.destroy()
        self.assertEqual([], self.app.get_windows())

    def test_duplicate_and_symlink_activate_owner_without_changing_source(self):
        first_repo, second_repo = self.repository("first"), self.repository("second")
        first, second = self.app.new_window(first_repo.path), self.app.new_window(second_repo.path)
        alias = self.root / "alias"
        alias.symlink_to(first_repo.path, target_is_directory=True)
        previous = second.repository
        generation = second.background_generation
        with mock.patch.object(first, "present") as present:
            self.assertTrue(second.load_workspace(alias))
            present.assert_called_once_with()
        self.assertIs(previous, second.repository)
        self.assertEqual(second_repo.path, second.workspace_path)
        self.assertEqual(generation, second.background_generation)

    def test_switch_releases_previous_workspace_and_stale_results_stay_in_their_window(self):
        first_repo, second_repo = self.repository("first"), self.repository("second")
        first, second = self.app.new_window(first_repo.path), self.app.new_window()
        callbacks = []
        with mock.patch.object(MODULE.threading, "Thread") as thread, \
                mock.patch.object(MODULE.GLib, "idle_add", side_effect=lambda *args: callbacks.append(args)):
            first.run_background("test", lambda: "done", "done")
            thread.call_args.kwargs["target"]()
        first._end_background()
        self.assertTrue(first.load_workspace(second_repo.path))
        self.assertTrue(second.load_workspace(first_repo.path))
        with mock.patch.object(first, "_background_complete") as complete:
            callbacks[0][0](*callbacks[0][1:])
            complete.assert_not_called()
        self.assertEqual(first_repo.path, second.workspace_path)

    def test_linked_worktree_is_rejected_without_switching(self):
        repo = self.repository("first")
        linked = self.root / "linked"
        repo.run(["worktree", "add", "-b", "other", str(linked)])
        first, second = self.app.new_window(repo.path), self.app.new_window()
        with mock.patch.object(second, "show_error") as error, mock.patch.object(first, "present") as present:
            self.assertFalse(second.load_workspace(linked))
        self.assertIn("另一个工作树", error.call_args.args[0])
        self.assertTrue(present.called)
        self.assertIsNone(second.workspace_path)
        first.destroy()
        self.assertTrue(second.load_workspace(linked))

    def test_invalid_directory_or_repository_preserves_current_state(self):
        repo = self.repository("first")
        window = self.app.new_window(repo.path)
        previous, generation = window.repository, window.background_generation
        child = repo.path / "nested"
        child.mkdir()
        for path in (self.root / "missing", child):
            with self.subTest(path=path), mock.patch.object(window, "show_error"):
                self.assertFalse(window.load_workspace(path))
                self.assertIs(previous, window.repository)
                self.assertEqual(repo.path, window.workspace_path)
                self.assertEqual(generation, window.background_generation)

    def test_unversioned_directory_is_distinct_from_blank(self):
        path = self.root / "new"
        path.mkdir()
        window = self.app.new_window()
        self.assertTrue(window.load_workspace(path))
        self.assertEqual("unversioned", window.info_mode)
        self.assertTrue(window.git_account_button.is_sensitive())
        self.assertEqual("启用版本管理", window.info_action_button.get_label())
        self.assertEqual([], list(path.iterdir()))

    def test_drop_reports_invalid_load_and_successful_forwarding(self):
        repo = self.repository("first")
        first, second = self.app.new_window(repo.path), self.app.new_window()
        selection = mock.Mock(get_uris=mock.Mock(return_value=[repo.path.as_uri()]))
        with mock.patch.object(MODULE.Gtk, "drag_finish") as finish, mock.patch.object(first, "present"):
            second.on_workspace_drop(None, None, 0, 0, selection, 0, 12)
            finish.assert_called_once_with(None, True, False, 12)
        with mock.patch.object(second, "load_workspace", return_value=False), \
                mock.patch.object(MODULE.Gtk, "drag_finish") as finish:
            second.on_workspace_drop(None, None, 0, 0, selection, 0, 13)
            finish.assert_called_once_with(None, False, False, 13)

    def test_global_settings_preserve_recent_workspaces_and_identity(self):
        first_repo, second_repo = self.repository("first"), self.repository("second")
        first, second = self.app.new_window(first_repo.path), self.app.new_window(second_repo.path)
        MODULE.save_git_default_settings("example", "Test User", "test@example.com")
        first.window_normal_size = (1200, 800)
        first._save_window_settings()
        second.window_normal_size = (1300, 850)
        second._save_window_settings()
        self.assertEqual([second_repo.path, first_repo.path], MODULE.recent_workspaces())
        self.assertEqual(("example", "Test User", "test@example.com"), MODULE.git_default_settings())
        self.assertEqual((1300, 850, False), MODULE.window_settings())

    def test_automatic_update_is_scheduled_once_and_transferred_if_window_closes(self):
        first, second = self.app.new_window(), self.app.new_window()
        self.assertIs(first, self.app.automatic_update_window)
        self.assertIsNone(second.update_timer)
        first.destroy()
        self.assertIs(second, self.app.automatic_update_window)
        self.assertIsNotNone(second.update_timer)
        MODULE.GLib.source_remove(second.update_timer)
        second._automatic_application_update()
        third = self.app.new_window()
        self.assertIsNone(third.update_timer)

    def test_update_checks_and_downloads_are_routed_to_one_owner(self):
        first, second = self.app.new_window(), self.app.new_window()
        with mock.patch.object(first, "_application_update_worker") as worker, \
                mock.patch.object(second, "_application_update_worker") as other_worker:
            first.on_check_application_update(None)
            second.on_check_application_update(None)
            self.assertEqual(1, worker.call_count)
            other_worker.assert_not_called()
        self.assertIs(first, self.app.update_owner)
        first.update_checking = False
        first.update_downloading = True
        with mock.patch.object(first, "on_application_update_details") as details:
            second.on_check_application_update(None)
            details.assert_called_once_with(None)

    def test_closed_update_owner_keeps_mutex_until_worker_completion(self):
        first, second = self.app.new_window(), self.app.new_window()
        self.app.claim_update_window(first)
        callbacks = []
        delivered = mock.Mock()
        with mock.patch.object(MODULE.threading, "Thread") as thread, \
                mock.patch.object(MODULE.GLib, "idle_add", side_effect=lambda *args: callbacks.append(args)):
            first._application_update_worker(lambda: "done", delivered)
            thread.call_args.kwargs["target"]()
        self.assertEqual(1, self.app.update_workers)
        first.update_retry_until = 123456789
        first.update_retry_warning = "failed to persist"
        first.destroy()
        self.assertIsNone(self.app.claim_update_window(second))
        callbacks[0][0](*callbacks[0][1:])
        delivered.assert_not_called()
        self.assertIs(second, self.app.claim_update_window(second))
        self.assertEqual(123456789, second.update_retry_until)
        self.assertEqual("failed to persist", second.update_retry_warning)

    def test_install_and_restart_check_other_windows(self):
        first, second = self.app.new_window(), self.app.new_window()
        second.busy = True
        with self.assertRaisesRegex(MODULE.GitError, "后台操作"):
            first._assert_application_install_idle()
        second.busy = False
        second.remote_checks_running = 1
        with self.assertRaisesRegex(MODULE.GitError, "后台操作"):
            first._assert_application_install_idle()
        second.remote_checks_running = 0
        second.repository = mock.Mock()
        second.repository.merge_state.return_value = MODULE.MergeState(True)
        with self.assertRaisesRegex(MODULE.GitError, "手动合并"):
            first._assert_application_install_idle()
        second.repository = None
        second.software_release_dialog = mock.Mock(busy=True)
        with self.assertRaisesRegex(MODULE.GitError, "软件发布"):
            first._assert_application_install_idle()
        second.software_release_dialog = None

    def test_install_locks_all_windows_and_failure_restores_them(self):
        first, second = self.app.new_window(), self.app.new_window()
        self.app.claim_update_window(first)
        first.on_application_update_details(None)
        dialog = MODULE.Gtk.Dialog(transient_for=second)
        self.addCleanup(dialog.destroy)
        first.downloaded_update = mock.Mock()
        with mock.patch.object(MODULE, "installed_application", return_value=True), \
                mock.patch.object(MODULE.Gtk.MessageDialog, "run", return_value=MODULE.Gtk.ResponseType.OK), \
                mock.patch.object(first, "_application_update_worker") as worker:
            first._install_downloaded_application_update()
        self.assertTrue(self.app.installing)
        self.assertFalse(second.get_sensitive())
        self.assertFalse(dialog.get_sensitive())
        self.assertTrue(second.emit("delete-event", None))
        before = len(self.app.main_windows())
        self.app.activate()
        self.assertEqual(before, len(self.app.main_windows()))
        operation = mock.Mock()
        second.run_background("should not start", operation, "")
        operation.assert_not_called()
        worker.call_args.args[1](None, "authorization cancelled")
        self.assertFalse(self.app.installing)
        self.assertTrue(first.get_sensitive())
        self.assertTrue(second.get_sensitive())
        self.assertTrue(dialog.get_sensitive())
        self.assertTrue(self.app.lookup_action("new-window").get_enabled())

    def test_restart_destroys_all_windows_and_invalidates_callbacks(self):
        first, second = self.app.new_window(), self.app.new_window()
        self.app.claim_update_window(first)
        first.on_application_update_details(None)
        with mock.patch.object(self.app, "quit") as quit_application:
            first._application_update_response(first.update_dialog, MODULE.UPDATE_RESTART_RESPONSE)
        quit_application.assert_called_once_with()
        self.assertTrue(self.app.restart_requested)
        self.assertEqual([], self.app.main_windows())
        self.assertFalse(first.background_alive)
        self.assertFalse(second.background_alive)
        self.assertFalse(second.update_alive)


if __name__ == "__main__":
    unittest.main()
