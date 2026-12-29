# SPDX-License-Identifier: MIT
# Copyright (c) 2026 玄戈星算（西安）科技有限公司
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from integration_pds import Client, wait_job, ROOT


def main() -> int:
    keep = os.environ.get("XG_PANGO_HW_KEEP") == "1"
    if keep:
        temp = tempfile.mkdtemp(prefix="pango-hw-live-", dir=ROOT / "temp")
        context = None
    else:
        context = tempfile.TemporaryDirectory(
            prefix="pango-hw-live-", dir=ROOT / "temp", ignore_cleanup_errors=True
        )
        temp = context.name
    workspace = Path(temp).resolve()
    if keep:
        print(f"workspace kept: {workspace}")
    client = Client(workspace)
    try:
        client.initialize()
        environment = client.tool("pango_environment", {})
        assert environment["hardwareProgrammingSupported"] is True, environment
        assert environment["configurationShell"], environment
        scan_job = client.tool("pango_hw_scan", {"deviceIndex": 0, "waitSeconds": 55})
        scan = (
            scan_job
            if scan_job["status"] in {"passed", "failed", "timeout", "cancelled"}
            else wait_job(client, scan_job["jobId"], timeout=300)
        )
        assert scan["status"] == "passed", scan
        hardware = scan.get("hardware") or {}
        assert any("PG2L" in device for device in hardware.get("devices", [])), scan
        assert hardware.get("deviceId"), scan
        assert hardware.get("statusRegister"), scan
        dbg_job = client.tool(
            "pango_hw_execute",
            {
                "script": "dbg_scan_chain\ndbg_read_device_id -device 0\ndbg_read_status_register -device 0",
                "timeoutSeconds": 240,
                "waitSeconds": 55,
            },
        )
        dbg = (
            dbg_job
            if dbg_job["status"] in {"passed", "failed", "timeout", "cancelled"}
            else wait_job(client, dbg_job["jobId"], timeout=300)
        )
        print(
            json.dumps(
                {
                    "status": "PASS_REAL_PANGO_HW" if dbg["status"] == "passed"
                    else "PARTIAL_PANGO_HW",
                    "scan": scan["status"],
                    "devices": hardware.get("devices"),
                    "deviceId": hardware.get("deviceId"),
                    "statusRegister": hardware.get("statusRegister"),
                    "doneBit": hardware.get("doneBit"),
                    "dbgExecute": dbg["status"],
                    "dbgLogTail": (dbg.get("logTail") or "")[-1200:],
                    "scanJobId": scan["jobId"],
                    "dbgJobId": dbg["jobId"],
                    "workspace": str(workspace),
                },
                ensure_ascii=False,
            )
        )
    finally:
        client.close()
        if context is not None:
            context.cleanup()
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    raise SystemExit(main())
