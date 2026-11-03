#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真实子进程验证队列互斥；不启动 NX，不碰工作区队列。"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "bridge" / "nx_bridge.py"


def load_bridge():
    spec = importlib.util.spec_from_file_location("bridge_lock_test", BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


WORKER = """
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location('worker_bridge', sys.argv[1])
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)
b.NX_AVAILABLE = True
b.refresh_display = lambda: None
def hold(args):
    print('executing', flush=True)
    sys.stdin.readline()
    return {'finished': True}
b.COMMANDS['hold'] = hold
sys.exit(b.main(['--watch', '--max=1']))
"""


class QueueLockTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nxagent-lock-")
        self.root = Path(self.temp.name)
        (self.root / "queue" / "in").mkdir(parents=True)
        (self.root / "queue" / "out").mkdir(parents=True)
        (self.root / "state").mkdir()
        self.env = dict(os.environ, NX_AGENT_HOME=str(self.root),
                        PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        self.workers = []

    def tearDown(self):
        for process in self.workers:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)
        self.temp.cleanup()

    def start_worker(self):
        request = self.root / "queue" / "in" / "one.json"
        request.write_text(json.dumps({"id": "one", "cmd": "hold"}), encoding="utf-8")
        process = subprocess.Popen(
            [sys.executable, "-u", "-c", WORKER, str(BRIDGE)], env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8")
        self.workers.append(process)
        # communicate(timeout) below bounds the actual command; this readiness read
        # uses a separate thread so a broken worker cannot hang the test forever.
        import concurrent.futures
        executor = concurrent.futures.ThreadPoolExecutor(1)
        future = executor.submit(process.stdout.readline)
        try:
            self.assertEqual(future.result(timeout=10).strip(), "executing")
        finally:
            if not future.done():
                process.kill()
            executor.shutdown(wait=True)
        return process

    def test_second_bridge_cannot_touch_queue_or_heartbeat(self):
        first = self.start_worker()
        state = self.root / "state"
        before = {p.name: p.read_bytes() for p in state.iterdir()
                  if p.name != "bridge.lock"}
        second = subprocess.run([sys.executable, str(BRIDGE), "--once"],
                                env=self.env, capture_output=True, text=True,
                                encoding="utf-8", timeout=10)
        self.assertEqual(second.returncode, 3, second.stderr)
        self.assertIn("已有桥接占用", second.stderr)
        self.assertEqual(before, {p.name: p.read_bytes() for p in state.iterdir()
                                  if p.name != "bridge.lock"})
        response = self.root / "queue" / "out" / "one.json"
        self.assertEqual(json.loads(response.read_text(encoding="utf-8"))["state"],
                         "running")
        self.assertTrue((self.root / "queue" / "in" / "one.json").exists())
        first.communicate("\n", timeout=10)
        self.assertEqual(first.returncode, 0)
        self.assertTrue(json.loads(response.read_text(encoding="utf-8"))["ok"])
        self.assertFalse((self.root / "queue" / "in" / "one.json").exists())
        # A leftover file is not a held lock.
        third = subprocess.run([sys.executable, str(BRIDGE), "--once"],
                               env=self.env, capture_output=True, timeout=10)
        self.assertEqual(third.returncode, 0, third.stderr)

    def test_process_death_releases_lock_without_replaying_unknown_task(self):
        first = self.start_worker()
        first.kill()
        first.communicate(timeout=10)
        bridge = load_bridge()
        with bridge.QueueLock(str(self.root / "state")):
            pass
        # Do not replay the interrupted model-changing request.
        result = json.loads((self.root / "queue" / "out" / "one.json")
                            .read_text(encoding="utf-8"))
        self.assertEqual(result["state"], "running")

    def test_independent_queues_do_not_block_each_other(self):
        bridge = load_bridge()
        other = self.root / "other-state"
        other.mkdir()
        with bridge.QueueLock(str(self.root / "state")):
            with bridge.QueueLock(str(other)):
                pass


if __name__ == "__main__":
    unittest.main()
