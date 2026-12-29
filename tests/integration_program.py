# SPDX-License-Identifier: MIT
# Copyright (c) 2026 玄戈星算（西安）科技有限公司
"""Board acceptance for pango_hw_program (destructive, approval-gated).

Requires XG_PANGO_PROGRAM_APPROVED=1. Builds a minimal portless PG2L100H
test design in the configured workspace, generates .sbit via pango_build,
downloads to SRAM with verify, and re-scans. SRAM content is volatile: the
board's Flash design returns after a power cycle.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from integration_pds import Client, wait_job

WORKSPACE = Path("G:/project/4ch_ad")
RTL = "module hw_probe_top;\n  wire [7:0] probe;\n  assign probe = 8'hA5;\nendmodule\n"


def main() -> int:
    if os.environ.get("XG_PANGO_PROGRAM_APPROVED") != "1":
        print("REFUSED: set XG_PANGO_PROGRAM_APPROVED=1 to run the destructive download acceptance")
        return 2
    workspace = WORKSPACE.resolve()
    rtl_dir = workspace / "rtl"
    rtl_dir.mkdir(parents=True, exist_ok=True)
    (rtl_dir / "hw_probe_top.v").write_text(RTL, encoding="utf-8")
    client = Client(workspace)
    try:
        client.initialize()
        try:
            created = client.tool(
                "pango_project_create",
                {
                    "projectDir": "hw_probe",
                    "name": "hw_probe",
                    "topModule": "hw_probe_top",
                    "family": "Logos2",
                    "device": "PG2L100H",
                    "package": "FBG676",
                    "speedgrade": "-5",
                    "language": "verilog",
                    "sources": ["rtl/hw_probe_top.v"],
                },
            )
        except RuntimeError:
            created = {"projectDir": "hw_probe"}
        build_job = client.tool(
            "pango_build",
            {"project": created["projectDir"], "action": "all",
             "timeoutSeconds": 900, "waitSeconds": 55},
        )
        build = (
            build_job
            if build_job["status"] in {"passed", "failed", "timeout", "cancelled"}
            else wait_job(client, build_job["jobId"], timeout=900)
        )
        if build["status"] != "passed":
            print(json.dumps({"status": "BUILD_FAILED", "build": build}, ensure_ascii=False))
            return 1
        sbits = [a["path"] for a in build.get("artifacts", []) if a["path"].endswith(".sbit")]
        if not sbits:
            print(json.dumps({"status": "NO_SBIT", "artifacts": build.get("artifacts")}, ensure_ascii=False))
            return 1
        bitstream = f"{created['projectDir']}/{sbits[0]}"
        program_job = client.tool(
            "pango_hw_program",
            {"bitstream": bitstream, "deviceIndex": 0, "verify": True,
             "timeoutSeconds": 600, "waitSeconds": 55},
        )
        program = (
            program_job
            if program_job["status"] in {"passed", "failed", "timeout", "cancelled"}
            else wait_job(client, program_job["jobId"], timeout=600)
        )
        hardware = program.get("hardware") or {}
        scan_job = client.tool("pango_hw_scan", {"waitSeconds": 55})
        scan = (
            scan_job
            if scan_job["status"] in {"passed", "failed", "timeout", "cancelled"}
            else wait_job(client, scan_job["jobId"], timeout=300)
        )
        ok = (
            program["status"] == "passed"
            and hardware.get("programSucceeded")
            and hardware.get("verifySucceeded")
        )
        print(
            json.dumps(
                {
                    "status": "PASS_REAL_PANGO_PROGRAM" if ok else "PROGRAM_FAILED",
                    "bitstream": bitstream,
                    "program": program["status"],
                    "programSucceeded": hardware.get("programSucceeded"),
                    "verifySucceeded": hardware.get("verifySucceeded"),
                    "postStatusRegister": hardware.get("statusRegister"),
                    "rescan": scan["status"],
                    "rescanDoneBit": (scan.get("hardware") or {}).get("doneBit"),
                    "programJobId": program["jobId"],
                    "scanJobId": scan["jobId"],
                    "programLogTail": (program.get("logTail") or "")[-1500:],
                },
                ensure_ascii=False,
            )
        )
        return 0 if ok else 1
    finally:
        client.close()


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    raise SystemExit(main())
