#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CAM 配置离线桩测试。只验证协议/恢复逻辑，不冒充 NX 真机验收。"""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def leaf(value):
    return NS(Value=value, InheritanceStatus=False, ExpressionString="")


def feeds():
    return NS(FeedCutBuilder=NS(**vars(leaf(100)), Unit="PerMinute"),
              FeedApproachBuilder=NS(**vars(leaf(80)), Unit="PerMinute"),
              FeedRetractBuilder=NS(**vars(leaf(90)), Unit="PerMinute"),
              SpindleRpmBuilder=leaf(2000), SurfaceSpeedBuilder=leaf(50),
              SpindleModeBuilder=leaf(0), SpindleRpmToggle=1)


class FakeBuilder:
    def __init__(self, cam, operation):
        self.cam, self.operation = cam, operation
        self.FeedsBuilder = copy.deepcopy(cam.values[operation.Tag])

    def Commit(self):
        self.cam.commits += 1
        if self.operation.Name == self.cam.fail_commit:
            raise RuntimeError("injected Commit failure")
        if self.cam.ignore_commit:
            return
        self.cam.values[self.operation.Tag] = copy.deepcopy(self.FeedsBuilder)

    def Destroy(self):
        self.cam.destroyed += 1


class FakeCAM:
    def __init__(self):
        self.ops = [NS(Name="ROUGH", Tag=101, JournalIdentifier="OP-101"),
                    NS(Name="FINISH", Tag=102, JournalIdentifier="OP-102")]
        self.values = {op.Tag: feeds() for op in self.ops}
        self.commits = self.created = self.destroyed = 0
        self.fail_commit = None
        self.ignore_commit = False

    def GetOperations(self):
        return self.ops

    def CreateFeedsBuilder(self, objects):
        self.created += 1
        return FakeBuilder(self, objects[0])


class CamConfigTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nxagent-cam-config-")
        self.root = Path(self.temp.name)
        self.bridge = load(ROOT / "bridge" / "nx_bridge.py", "config_test_bridge")
        self.cam = FakeCAM()
        self.part = NS(FullPath=str(self.root / "work.prt"), Tag=10,
                       PartUnits="Millimeters", CAMSetup=self.cam)
        self.session = NS(Parts=NS(Work=self.part),
                          GetEnvironmentVariableValue=lambda name: "test-v2606")
        self.session.SetUndoMark = self.mark
        self.session.UndoToMark = self.undo
        self.undo_fails = False
        self.marks = 0
        self.bridge.NXOpen = NS(
            CAM=NS(FeedRateUnit=NS(**{key: key for key in self.bridge.CAM_FEED_UNITS})),
            Session=NS(GetSession=lambda: self.session, MarkVisibility=NS(Visible=1)))
        self.bridge.NX_AVAILABLE = True
        self.bridge.HOME = str(self.root)
        self.bridge.STATE_DIR = str(self.root / "state")

    def tearDown(self):
        self.temp.cleanup()

    def mark(self, *args):
        self.marks += 1
        self.saved = copy.deepcopy(self.cam.values)
        return self.marks

    def undo(self, *args):
        if self.undo_fails:
            raise RuntimeError("injected Undo failure")
        self.cam.values = copy.deepcopy(self.saved)

    def snapshot(self, names=None, fields=None):
        args = {"operations": names or ["ROUGH"]}
        if fields is not None:
            args["fields"] = fields
        return self.bridge.cmd_cam_snapshot(args)["snapshot"]

    def read(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def preview(self, path):
        return self.bridge.cmd_cam_restore({"snapshot": path})

    def apply(self, path, preview=None):
        preview = preview or self.preview(path)
        return self.bridge.cmd_cam_restore(
            {"snapshot": path, "dry_run": False, "expected_state": preview["expected_state"]})

    def test_snapshot_is_read_only_and_preserves_scope_units_inheritance(self):
        self.cam.values[101].FeedCutBuilder.InheritanceStatus = True
        self.cam.values[101].FeedCutBuilder.Unit = "PerRevolution"
        path = self.snapshot(fields=["cut_feed"])
        data = self.read(path)
        parameter = data["operations"][0]["parameters"]["cut_feed"]
        self.assertEqual(parameter, {"value": 100, "inherited": True, "unit": "PerRevolution"})
        self.assertEqual(data["fields"], ["cut_feed"])
        self.assertEqual(self.cam.commits, 0)
        self.assertEqual(self.marks, 0)
        self.assertTrue(Path(path).is_relative_to(self.root / "state" / "cam_snapshots"))
        self.assertEqual(self.cam.created, self.cam.destroyed)

    def test_preview_then_restore_creates_backup_and_checks_readback(self):
        path = self.snapshot()
        self.cam.values[101].FeedCutBuilder.Value = 250
        self.cam.values[101].FeedCutBuilder.Unit = "PerRevolution"
        preview = self.preview(path)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["change_count"], 1)
        self.assertEqual(self.cam.commits, 0)
        result = self.apply(path, preview)
        self.assertTrue(result["restored"] and result["verified"])
        self.assertTrue(result["requires_regeneration"])
        self.assertEqual(self.cam.values[101].FeedCutBuilder.Value, 100)
        self.assertEqual(self.cam.values[101].FeedCutBuilder.Unit, "PerMinute")
        self.assertEqual(self.read(result["backup"])["operations"][0]["parameters"]
                         ["cut_feed"]["value"], 250)
        self.assertEqual(self.cam.created, self.cam.destroyed)
        # No implicit part save, toolpath generation or NC output API exists on the stub.

    def test_spindle_mode_and_inherited_state_roundtrip(self):
        original = self.cam.values[101]
        original.SpindleRpmBuilder.InheritanceStatus = True
        path = self.snapshot(fields=["spindle_rpm"])
        original.SpindleRpmBuilder.Value = 3000
        original.SpindleRpmBuilder.InheritanceStatus = False
        original.SpindleModeBuilder.Value = 2
        original.SpindleRpmToggle = 0
        original.SurfaceSpeedBuilder.Value = 70
        self.apply(path)
        actual = self.cam.values[101]
        self.assertEqual(actual.SpindleRpmBuilder.Value, 2000)
        self.assertTrue(actual.SpindleRpmBuilder.InheritanceStatus)
        self.assertEqual(actual.SpindleModeBuilder.Value, 0)
        self.assertEqual(actual.SpindleRpmToggle, 1)
        self.assertEqual(actual.SurfaceSpeedBuilder.Value, 50)

    def test_same_second_snapshots_do_not_overwrite(self):
        self.assertNotEqual(self.snapshot(), self.snapshot())

    def test_empty_duplicate_unknown_or_ambiguous_selection_is_rejected(self):
        for names in ([], ["ROUGH", "ROUGH"], ["UNKNOWN"]):
            with self.subTest(names=names), self.assertRaises(self.bridge.BridgeError):
                self.bridge.cmd_cam_snapshot({"operations": names})
        for fields in ([], ["unknown"], ["cut_feed", "cut_feed"]):
            with self.subTest(fields=fields), self.assertRaises(self.bridge.BridgeError):
                self.snapshot(fields=fields)
        self.cam.ops.append(NS(Name="ROUGH", Tag=103, JournalIdentifier="OP-103"))
        with self.assertRaises(self.bridge.BridgeError):
            self.snapshot()

    def test_unsupported_formula_is_not_silently_flattened(self):
        self.cam.values[101].FeedCutBuilder.ExpressionString = "p1 * 2"
        with self.assertRaisesRegex(self.bridge.BridgeError, "表达式"):
            self.snapshot()
        self.assertEqual(self.cam.commits, 0)
        self.assertEqual(self.cam.created, self.cam.destroyed)

    def test_missing_runtime_property_fails_without_partial_snapshot(self):
        del self.cam.values[101].FeedRetractBuilder
        with self.assertRaises(self.bridge.BridgeError):
            self.snapshot()
        self.assertFalse((self.root / "state" / "cam_snapshots").exists())

    def test_wrong_part_reopened_part_or_replaced_operation_refused_before_write(self):
        path = self.snapshot()
        for key, value in (("FullPath", str(self.root / "other.prt")), ("Tag", 11),
                           ("PartUnits", "Inches")):
            old = getattr(self.part, key)
            setattr(self.part, key, value)
            with self.subTest(key=key), self.assertRaises(self.bridge.BridgeError):
                self.preview(path)
            setattr(self.part, key, old)
        self.cam.ops[0].JournalIdentifier = "replaced-operation"
        with self.assertRaises(self.bridge.BridgeError):
            self.preview(path)
        self.assertEqual(self.cam.commits, 0)

    def test_bridge_restart_refused(self):
        path = self.snapshot()
        self.bridge.CAM_CONFIG_SESSION = "another-session"
        with self.assertRaisesRegex(self.bridge.BridgeError, "跨会话"):
            self.preview(path)

    def test_missing_token_and_state_changed_after_preview_refused(self):
        path = self.snapshot()
        with self.assertRaises(self.bridge.BridgeError):
            self.bridge.cmd_cam_restore({"snapshot": path, "dry_run": False})
        preview = self.preview(path)
        self.cam.values[101].FeedCutBuilder.Value = 999
        with self.assertRaises(self.bridge.BridgeError):
            self.apply(path, preview)
        self.assertEqual(self.cam.commits, 0)

    def test_snapshot_changed_after_preview_refused(self):
        path = self.snapshot()
        preview = self.preview(path)
        data = self.read(path)
        data["operations"][0]["parameters"]["cut_feed"]["value"] = 999
        Path(path).write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(self.bridge.BridgeError):
            self.apply(path, preview)

    def test_second_commit_failure_reverts_first_and_returns_details(self):
        path = self.snapshot(names=["ROUGH", "FINISH"])
        self.cam.values[101].FeedCutBuilder.Value = 200
        self.cam.values[102].FeedCutBuilder.Value = 300
        self.cam.fail_commit = "FINISH"
        with self.assertRaises(self.bridge.BridgeError) as caught:
            self.apply(path)
        details = caught.exception.details
        self.assertFalse(details["restored"])
        self.assertTrue(details["rolled_back"])
        self.assertFalse(details["requires_manual_recovery"])
        self.assertEqual(details["attempted_operations"], ["ROUGH", "FINISH"])
        self.assertEqual(self.cam.values[101].FeedCutBuilder.Value, 200)
        self.assertEqual(self.cam.values[102].FeedCutBuilder.Value, 300)
        self.assertTrue(Path(details["backup"]).is_file())
        self.assertEqual(self.cam.created, self.cam.destroyed)

    def test_undo_failure_requires_manual_recovery(self):
        path = self.snapshot(names=["ROUGH", "FINISH"])
        self.cam.values[101].FeedCutBuilder.Value = 200
        self.cam.values[102].FeedCutBuilder.Value = 300
        self.cam.fail_commit = "FINISH"
        self.undo_fails = True
        with self.assertRaises(self.bridge.BridgeError) as caught:
            self.apply(path)
        self.assertTrue(caught.exception.details["requires_manual_recovery"])
        self.assertFalse(caught.exception.details["rolled_back"])
        self.assertIn("Undo", caught.exception.details["rollback_error"])

    def test_commit_without_effect_is_failure_not_success(self):
        path = self.snapshot()
        self.cam.values[101].FeedCutBuilder.Value = 200
        self.cam.ignore_commit = True
        with self.assertRaises(self.bridge.BridgeError) as caught:
            self.apply(path)
        self.assertIn("回读不一致", caught.exception.details["error"])
        self.assertTrue(caught.exception.details["rolled_back"])

    def test_malformed_snapshot_and_nan_rejected(self):
        path = self.snapshot()
        baseline = self.read(path)
        for bad in (float("nan"), float("inf"), -1, True):
            data = copy.deepcopy(baseline)
            data["operations"][0]["parameters"]["cut_feed"]["value"] = bad
            with self.subTest(value=bad), self.assertRaises(self.bridge.BridgeError):
                self.bridge.validate_cam_config(data)
        data = copy.deepcopy(baseline)
        data["operations"].append(copy.deepcopy(data["operations"][0]))
        with self.assertRaises(self.bridge.BridgeError):
            self.bridge.validate_cam_config(data)

    def test_offline_cli_and_mcp_diff_do_not_require_nx(self):
        before = self.snapshot()
        self.cam.values[101].FeedCutBuilder.Value = 200
        after = self.snapshot()
        process = subprocess.run([sys.executable, str(ROOT / "tools" / "cam_config.py"),
                                  before, after], capture_output=True, text=True,
                                 encoding="utf-8", timeout=10,
                                 env=dict(os.environ, PYTHONUTF8="1"))
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(json.loads(process.stdout)["change_count"], 1)
        server = load(ROOT / "mcp" / "server.py", "config_test_server")
        text, error = server.handle_tools_call("cam_config_diff", {"before": before, "after": after})
        self.assertFalse(error)
        self.assertEqual(json.loads(text)["change_count"], 1)

    def test_mcp_tools_mapping_defaults_and_error_propagation(self):
        server = load(ROOT / "mcp" / "server.py", "config_test_server")
        names = {tool["name"] for tool in server.TOOLS}
        self.assertTrue({"nx_cam_snapshot", "nx_cam_restore", "cam_config_diff"} <= names)
        calls = []

        def call(cmd, args):
            calls.append((cmd, args))
            return {"ok": False, "error": "injected failure", "details": {"restored": False}}
        server.call_bridge = call
        text, error = server.handle_tools_call("nx_cam_snapshot", {"operations": ["ROUGH"]})
        self.assertTrue(error)
        self.assertEqual(calls[-1][0], "cam_snapshot")
        path = self.snapshot()
        text, error = server.handle_tools_call("nx_cam_restore", {"snapshot": path})
        self.assertTrue(error)
        self.assertTrue(calls[-1][1]["dry_run"])
        self.assertFalse(json.loads(text)["details"]["restored"])

    def test_bridge_error_result_has_structured_recovery_details(self):
        path = self.snapshot()
        self.cam.values[101].FeedCutBuilder.Value = 200
        self.cam.fail_commit = "ROUGH"
        preview = self.preview(path)
        request = self.root / "request.json"
        request.write_text(json.dumps({
            "cmd": "cam_restore", "args": {"snapshot": path, "dry_run": False,
                                          "expected_state": preview["expected_state"]}}),
                           encoding="utf-8")
        self.bridge.QUEUE_OUT = str(self.root / "out")
        Path(self.bridge.QUEUE_OUT).mkdir()
        self.bridge.handle_one(str(request))
        result = self.read(self.root / "out" / "request.json")
        self.assertFalse(result["ok"])
        self.assertTrue(result["details"]["rolled_back"])


if __name__ == "__main__":
    unittest.main()
