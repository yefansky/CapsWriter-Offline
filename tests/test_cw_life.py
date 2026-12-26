# coding: utf-8
"""本地输入管理器启动、重启、关停生命周期的独立回归测试。"""
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import process_lifecycle as lifecycle
from start_manager import (
    CapsWriterManager,
    INSTANCE_FILE,
    ROOT_DIR,
    force_stop_local_capswriter_server,
    stop_previous_manager,
)


class StubManager(CapsWriterManager):
    """不创建 Tk 窗口，只提供生命周期方法依赖的最小状态。"""

    def __init__(self):
        self._engine_generation = 0
        self.children_processes = []
        self._server_process = None
        self._client_process = None
        self.input_enabled = True
        self._shutting_down = False
        self._waiter_cancel = None
        self._lifecycle_pump_after_id = None
        self._log_refresh_after_id = None
        self._tray_icon = None
        self._tray_commands = queue.Queue()
        self._last_log_text = ""
        self._statuses = []
        self._after_callbacks = []
        self._destroyed = False
        self.mic_status = SimpleNamespace(configure=lambda **kwargs: None)
        self.input_toggle_button = SimpleNamespace(configure=lambda **kwargs: None)
        self.status = SimpleNamespace(configure=self._record_status)

    def _record_status(self, **kwargs):
        self._statuses.append(kwargs.get("text"))

    def after(self, delay, callback):
        self._after_callbacks.append((delay, callback))
        return f"after-{len(self._after_callbacks)}"

    def after_cancel(self, ident):
        pass

    def winfo_exists(self):
        return not self._destroyed

    def update_idletasks(self):
        pass

    def destroy(self):
        self._destroyed = True


class FakeProcess:
    def __init__(self, pid=101, running=True):
        self.pid = pid
        self.running = running

    def poll(self):
        return None if self.running else 0

    def kill(self):
        self.running = False


def fake_psutil_process(cmdline, cwd, create_time=100.0):
    process = Mock()
    process.pid = 4242
    process.create_time.return_value = create_time
    process.cmdline.return_value = list(cmdline)
    process.cwd.return_value = str(cwd)
    process.children.return_value = []
    process.is_running.return_value = True
    return process


class RunBatDependencyStampTests(unittest.TestCase):
    def test_dependency_install_is_gated_by_signature_file(self):
        text = (ROOT_DIR / "run.bat").read_text(encoding="utf-8")
        self.assertIn("DEPS_STAMP", text)
        self.assertIn("write_dependency_signature", text)
        self.assertIn("fc /b", text)
        self.assertEqual(text.count("pip install -r requirements-server.txt"), 1)
        install_label = text.index(":install_dependencies")
        install_line = text.index("pip install -r requirements-server.txt")
        self.assertLess(install_label, install_line)
        self.assertIn('if not exist "%DEPS_STAMP%" goto :install_dependencies', text)
        self.assertIn('move /y "%DEPS_NEXT%" "%DEPS_STAMP%"', text)


class ProcessIdentityTests(unittest.TestCase):
    def test_manager_matches_absolute_script_even_outside_root_cwd(self):
        root = Path(tempfile.mkdtemp(prefix="cw-life-root-"))
        try:
            process = fake_psutil_process(
                ["""C:\\Python\\pythonw.exe""", str(root / "start_manager.py"), "--restart"],
                Path(r"C:\Windows\System32"),
            )
            self.assertTrue(lifecycle.process_matches_role(process, root, "manager"))
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)

    def test_relative_server_requires_current_root_cwd_and_create_time(self):
        root = Path(tempfile.mkdtemp(prefix="cw-life-root-"))
        try:
            matching = fake_psutil_process(
                [sys.executable, "start_server.py", "--managed"], root, create_time=55.0,
            )
            self.assertTrue(
                lifecycle.process_matches_role(matching, root, "server", 55.0),
            )
            self.assertFalse(
                lifecycle.process_matches_role(matching, root, "server", 99.0),
            )
            other_cwd = fake_psutil_process(
                [sys.executable, "start_server.py", "--managed"], Path(r"C:\other-app"),
            )
            self.assertFalse(lifecycle.process_matches_role(other_cwd, root, "server"))
            other_root = root / "other"
            other_root.mkdir()
            other_app = fake_psutil_process(
                [sys.executable, str(other_root / "start_server.py")], root,
            )
            self.assertFalse(lifecycle.process_matches_role(other_app, root, "server"))
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)

    def test_stop_previous_manager_refuses_reused_unrelated_pid(self):
        with tempfile.TemporaryDirectory() as directory:
            instance = Path(directory) / "manager-instance.json"
            instance.write_text(
                json.dumps({"pid": 4242, "create_time": 100.0}), encoding="utf-8",
            )
            unrelated = fake_psutil_process(["python", "other_tool.py"], Path(r"C:\other"))
            with (
                patch("start_manager.INSTANCE_FILE", instance),
                patch("psutil.Process", return_value=unrelated),
                patch("core.process_lifecycle.terminate_verified_process_tree") as terminate,
                patch("core.process_lifecycle.wait_for_process_exit") as wait,
            ):
                stop_previous_manager()
            terminate.assert_not_called()
            wait.assert_not_called()
            self.assertTrue(instance.exists())

    def test_stop_previous_manager_terminates_verified_manager_and_cleans_record(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            instance = root / "manager-instance.json"
            instance.write_text(
                json.dumps({"pid": 4242, "create_time": 100.0}), encoding="utf-8",
            )
            verified = fake_psutil_process(
                [sys.executable, str(ROOT_DIR / "start_manager.py")], root,
            )
            with (
                patch("start_manager.INSTANCE_FILE", instance),
                patch("psutil.Process", return_value=verified),
                patch("core.process_lifecycle.wait_for_process_exit", return_value=True),
            ):
                stop_previous_manager()
            verified.kill.assert_called_once()
            self.assertFalse(instance.exists())

    def test_force_stop_refuses_foreign_listener(self):
        listener = Mock()
        listener.pid = 43210
        listener.status = "LISTEN"
        listener.laddr.port = 6016
        foreign = fake_psutil_process(["python", "other_server.py"], Path(r"C:\other-app"))
        with (
            patch("psutil.net_connections", return_value=[listener]),
            patch("psutil.Process", return_value=foreign),
            patch("core.process_lifecycle.terminate_verified_process_tree") as terminate,
        ):
            stopped, message = force_stop_local_capswriter_server()
        self.assertFalse(stopped)
        self.assertIn("已拒绝结束", message)
        terminate.assert_not_called()

    def test_force_stop_terminates_verified_server_without_sleep(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            listener = Mock()
            listener.pid = 43210
            listener.status = "LISTEN"
            listener.laddr.port = 6016
            verified = fake_psutil_process(
                [sys.executable, str(root / "start_server.py"), "--managed"], root,
            )
            with (
                patch("start_manager.ROOT_DIR", root),
                patch("psutil.net_connections", return_value=[listener]),
                patch("psutil.Process", return_value=verified),
                patch("core.process_lifecycle.wait_for_process_exit", return_value=True) as wait,
                patch("start_manager.time.sleep") as sleep,
            ):
                stopped, _ = force_stop_local_capswriter_server()
        self.assertTrue(stopped)
        verified.kill.assert_called_once()
        wait.assert_called_once()
        sleep.assert_not_called()


class LifecycleTests(unittest.TestCase):
    def test_restart_updates_status_immediately_and_returns_without_blocking(self):
        manager = StubManager()
        old_process = FakeProcess(pid=401)
        manager._server_process = old_process
        manager.children_processes = [old_process]
        worker_entered = threading.Event()
        release_worker = threading.Event()
        launched = threading.Event()
        stopped = []

        def fake_force_stop(wait_ms=3000):
            worker_entered.set()
            release_worker.wait(2)
            return True, "没有遗留服务端"

        def fake_stop_tree(process):
            stopped.append((process, tuple(manager._statuses)))

        def fake_launch(self, generation, cancel):
            launched.set()

        with (
            patch("start_manager.stop_managed_process_tree", side_effect=fake_stop_tree),
            patch("start_manager.force_stop_local_capswriter_server", side_effect=fake_force_stop),
            patch.object(CapsWriterManager, "_launch_engine_locked", fake_launch),
        ):
            started_at = time.monotonic()
            manager.restart_engine()
            elapsed = time.monotonic() - started_at
            self.assertLess(elapsed, 0.5)
            self.assertIn("正在重启识别引擎…", manager._statuses)
            self.assertTrue(stopped)
            self.assertIs(stopped[0][0], old_process)
            self.assertIn("正在重启识别引擎…", stopped[0][1])
            self.assertTrue(worker_entered.wait(1))
            self.assertFalse(launched.is_set())
            release_worker.set()
            self.assertTrue(launched.wait(1))
            with manager._lifecycle_op_lock:
                pass
        self.assertEqual(manager.children_processes, [])
        self.assertIsNone(manager._server_process)

    def test_stale_events_are_ignored_and_duplicate_ready_starts_one_client(self):
        manager = StubManager()
        manager._ensure_lifecycle_state()
        manager._engine_generation = 3
        manager._waiter_cancel = threading.Event()
        client = FakeProcess(pid=501)
        with (
            patch("core.process_lifecycle.spawn_managed_process", return_value=client) as spawn,
            patch("start_manager.stop_managed_process_tree") as stop_tree,
        ):
            manager._handle_lifecycle_event(2, "engine_failed", None)
            self.assertEqual(manager._statuses, [])
            manager._handle_lifecycle_event(2, "server_ready", None)
            self.assertIsNone(manager._client_process)

            manager._lifecycle_events.put((3, "server_ready", None))
            manager._lifecycle_events.put((3, "server_ready", None))
            manager._drain_lifecycle_events()
        self.assertEqual(spawn.call_count, 1)
        self.assertIs(manager._client_process, client)
        self.assertEqual(manager._statuses[-1], "引擎已就绪")
        stop_tree.assert_not_called()

    def test_cancel_wakes_ready_waiter_without_posting_stale_event(self):
        manager = StubManager()
        manager._ensure_lifecycle_state()
        manager._engine_generation = 1
        cancel = threading.Event()
        manager._waiter_cancel = cancel
        server = FakeProcess(pid=601)
        attempted = threading.Event()

        def failing_connect(*args, **kwargs):
            attempted.set()
            raise OSError("not ready")

        worker = threading.Thread(
            target=manager._start_client_when_server_ready,
            args=(1, server, cancel),
            daemon=True,
        )
        with patch("socket.create_connection", side_effect=failing_connect):
            worker.start()
            self.assertTrue(attempted.wait(1))
            cancel.set()
            worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertTrue(manager._lifecycle_events.empty())

    def test_stop_engine_deduplicates_processes_and_cancels_waiter(self):
        manager = StubManager()
        manager._ensure_lifecycle_state()
        server = FakeProcess(pid=701)
        client = FakeProcess(pid=702)
        manager._server_process = server
        manager._client_process = client
        manager.children_processes = [server, client, server]
        cancel = threading.Event()
        manager._waiter_cancel = cancel
        with patch("start_manager.stop_managed_process_tree") as stop_tree:
            manager.stop_engine()
        self.assertEqual([call.args[0] for call in stop_tree.call_args_list], [server, client])
        self.assertTrue(cancel.is_set())
        self.assertEqual(manager.children_processes, [])
        self.assertIsNone(manager._server_process)
        self.assertIsNone(manager._client_process)

    def test_launch_refuses_foreign_listener_and_reuses_only_verified_server(self):
        manager = StubManager()
        manager._ensure_lifecycle_state()
        manager._engine_generation = 5
        cancel = threading.Event()
        manager._waiter_cancel = cancel
        with (
            patch(
                "core.process_lifecycle.inspect_listening_service",
                return_value=("foreign", None, "6016 已拒绝结束"),
            ),
            patch("core.process_lifecycle.spawn_managed_process") as spawn,
        ):
            manager._launch_engine_locked(5, cancel)
        spawn.assert_not_called()
        self.assertEqual(manager._lifecycle_events.get_nowait(), (5, "engine_blocked", "6016 已拒绝结束"))

        verified = Mock()
        with (
            patch(
                "core.process_lifecycle.inspect_listening_service",
                return_value=("ours", verified, "ours"),
            ),
            patch("core.process_lifecycle.spawn_managed_process") as spawn,
        ):
            manager._launch_engine_locked(5, cancel)
        spawn.assert_not_called()
        self.assertEqual(manager._lifecycle_events.get_nowait(), (5, "server_ready", "reused"))

    def test_stale_worker_generation_does_not_spawn_or_post(self):
        manager = StubManager()
        manager._ensure_lifecycle_state()
        manager._engine_generation = 8
        current = threading.Event()
        manager._waiter_cancel = current
        stale = threading.Event()
        with (
            patch("core.process_lifecycle.inspect_listening_service") as inspect,
            patch("core.process_lifecycle.spawn_managed_process") as spawn,
        ):
            manager._launch_engine_locked(7, stale)
        inspect.assert_not_called()
        spawn.assert_not_called()
        self.assertTrue(manager._lifecycle_events.empty())

    def test_shutdown_feedback_and_does_not_remove_other_instance_record(self):
        with tempfile.TemporaryDirectory() as directory:
            instance = Path(directory) / "manager-instance.json"
            instance.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
            manager = StubManager()
            old_process = FakeProcess(pid=801)
            manager._server_process = old_process
            manager.children_processes = [old_process]
            observed = []

            def fake_stop_tree(process):
                observed.append((process, tuple(manager._statuses)))

            with (
                patch("start_manager.INSTANCE_FILE", instance),
                patch("start_manager.stop_managed_process_tree", side_effect=fake_stop_tree),
                patch.object(CapsWriterManager, "_stop_listening_capswriter_server", lambda self: None),
            ):
                manager.shutdown()
            self.assertTrue(observed)
            self.assertIn("正在退出并停止输入…", observed[0][1])
            self.assertTrue(manager._destroyed)
            self.assertTrue(instance.exists())

            instance.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
            manager2 = StubManager()
            with (
                patch("start_manager.INSTANCE_FILE", instance),
                patch.object(CapsWriterManager, "_stop_listening_capswriter_server", lambda self: None),
            ):
                manager2.shutdown()
            self.assertFalse(instance.exists())


class WindowsJobTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows Job Object only")
    def test_job_termination_cleans_child_and_grandchild_without_killing_bystander(self):
        import shutil
        directory = Path(tempfile.mkdtemp(prefix="cw-life-job-"))
        pid_file = directory / "grandchild.pid"
        child_script = directory / "tree.py"
        child_script.write_text(
            "import pathlib, subprocess, sys, time\n"
            "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "pathlib.Path(sys.argv[1]).write_text(str(grand.pid), encoding='utf-8')\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        bystander = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        process = None
        try:
            process = lifecycle.spawn_managed_process(
                [sys.executable, str(child_script), str(pid_file)], directory,
            )
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                threading.Event().wait(0.02)
            self.assertTrue(pid_file.exists())
            grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
            self.assertFalse(lifecycle.wait_for_process_exit(process.pid, timeout_ms=100))

            lifecycle.stop_managed_process_tree(process)
            self.assertTrue(lifecycle.wait_for_process_exit(process.pid, timeout_ms=4000))
            self.assertTrue(
                lifecycle.wait_for_process_exit(grandchild_pid, timeout_ms=4000),
            )
            self.assertIsNone(bystander.poll())
        finally:
            if process is not None:
                lifecycle.stop_managed_process_tree(process)
            if bystander.poll() is None:
                bystander.kill()
                bystander.wait(timeout=3)
            shutil.rmtree(directory, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
