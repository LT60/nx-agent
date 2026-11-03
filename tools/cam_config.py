#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线比较 CAM 配置 JSON；不连接 NX、不修改模型、不生成刀路。"""
import argparse
import importlib.util
import json
from pathlib import Path
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before")
    parser.add_argument("after")
    args = parser.parse_args(argv)
    path = Path(__file__).resolve().parents[1] / "bridge" / "nx_bridge.py"
    spec = importlib.util.spec_from_file_location("_cam_config_cli", path)
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    try:
        report = bridge.compare_cam_configs(bridge.load_cam_config(args.before),
                                            bridge.load_cam_config(args.after))
    except (bridge.BridgeError, OSError, ValueError) as exc:
        print("CAM 配置比较失败：%s" % exc, file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
