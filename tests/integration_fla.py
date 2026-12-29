# SPDX-License-Identifier: MIT
# Copyright (c) 2026 玄戈星算（西安）科技有限公司
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[3]
SERVER = Path(__file__).resolve().parents[1] / "server.py"
PDS_ROOT = Path("G:/Pango/PDS_2024.2/PDS_2024.2")


class Client:
    def __init__(self, workspace: Path):
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                str(SERVER),
                "--workspace",
                str(workspace),
                "--pds-root",
                str(PDS_ROOT),
            ],
            cwd=str(workspace),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.next_id = 0

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        request_id = self.next_id
        assert self.process.stdin and self.process.stdout
        self.process.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params or {},
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            error = self.process.stderr.read() if self.process.stderr else ""
            raise RuntimeError(f"MCP server exited before response: {error[-4000:]}")
        response = json.loads(line)
        if response.get("id") != request_id or "error" in response:
            raise RuntimeError(f"Invalid MCP response: {response}")
        return response["result"]

    def initialize(self) -> dict:
        result = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pango-fla-integration", "version": "1"},
            },
        )
        assert self.process.stdin
        self.process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        self.process.stdin.flush()
        return result

    def tool(self, name: str, arguments: dict) -> dict:
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise RuntimeError(result["content"][0]["text"])
        return json.loads(result["content"][0]["text"])

    def close(self) -> None:
        self.process.kill()
        self.process.wait(timeout=5)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream:
                stream.close()


def wait_job(client: Client, job_id: str, timeout: int = 180) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = client.tool("pango_job_status", {"jobId": job_id, "tailLines": 30})
        if status["status"] in {"passed", "failed", "timeout", "cancelled"}:
            return status
        time.sleep(1)
    raise TimeoutError(f"Pango job did not finish within {timeout}s: {job_id}")


def finish(client: Client, snapshot: dict, timeout: int) -> dict:
    if snapshot["status"] in {"passed", "failed", "timeout", "cancelled"}:
        return snapshot
    return wait_job(client, snapshot["jobId"], timeout=timeout)


def main() -> int:
    parser = argparse.ArgumentParser(description="Real PG2L100H FLA capture acceptance")
    parser.add_argument("--workspace", default=str(Path.cwd()))
    parser.add_argument("--fic", default="temp/fla-acceptance/fla_counter.fic")
    parser.add_argument(
        "--bitstream",
        default="temp/fla-acceptance/proj/generate_bitstream/top.sbit",
    )
    parser.add_argument("--cable-frequency", default="1Mhz")
    parser.add_argument("--no-program", action="store_true")
    parser.add_argument("--trigger-mode", choices=["condition", "immediate"], default="immediate")
    parser.add_argument("--format", choices=["vcd", "txt", "ascii"], default="vcd")
    parser.add_argument("--output")
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()
    workspace = Path(args.workspace).resolve()

    if not args.no_program and os.environ.get("XG_PANGO_FLA_APPROVED") != "1":
        print(
            "Refusing to program the board without XG_PANGO_FLA_APPROVED=1; "
            "set it or pass --no-program.",
            file=sys.stderr,
        )
        return 2

    client = Client(workspace)
    try:
        client.initialize()
        environment = client.tool("pango_environment", {})
        assert environment["available"] is True, environment

        program_job = None
        if not args.no_program:
            program = client.tool(
                "pango_hw_program",
                {
                    "bitstream": args.bitstream,
                    "verify": True,
                    "timeoutSeconds": 300,
                    "waitSeconds": 55,
                },
            )
            program = finish(client, program, 320)
            assert program["status"] == "passed", program.get("logTail", "")
            hardware = program.get("hardware") or {}
            assert hardware.get("programSucceeded") is True, hardware
            assert hardware.get("verifySucceeded") is True, hardware
            program_job = program["jobId"]

        listing = client.tool(
            "pango_hw_fla_list",
            {
                "fic": args.fic,
                "cableFrequency": args.cable_frequency,
                "timeoutSeconds": 180,
                "waitSeconds": 55,
            },
        )
        listing = finish(client, listing, 200)
        assert listing["status"] == "passed", listing.get("logTail", "")
        hardware = listing.get("hardware") or {}
        fla_list = hardware.get("fla") or {}
        assert fla_list.get("importFicSucceeded") is True, fla_list
        assert fla_list.get("buses"), fla_list
        fic_units = listing["details"]["fla"]["fic"]["units"]
        assert fic_units and fic_units[0]["channels"], fic_units

        capture_arguments: dict = {
            "fic": args.fic,
            "cableFrequency": args.cable_frequency,
            "triggerMode": args.trigger_mode,
            "sampleWaitMs": 1000,
            "format": args.format,
            "timeoutSeconds": 180,
            "waitSeconds": 55,
        }
        if args.trigger_mode == "condition":
            capture_arguments["triggerUnits"] = [
                {"unit": 0, "func": "==", "value": "1", "radix": "Binary"}
            ]
            capture_arguments["triggerCondition"] = "TU0"
        if args.output:
            capture_arguments["output"] = args.output
        capture = client.tool("pango_hw_fla_capture", capture_arguments)
        capture = finish(client, capture, 200)
        assert capture["status"] == "passed", capture.get("logTail", "")
        hardware = capture.get("hardware") or {}
        fla = hardware.get("fla") or {}
        waveform = fla.get("waveform") or {}
        assert fla.get("captureCommandSucceeded") is True, fla
        assert fla.get("triggerSuccessful") is True, fla
        assert fla.get("exportCommandSucceeded") is True, fla
        assert waveform.get("exists") is True, waveform
        assert waveform.get("bytes", 0) > 0, waveform
        output = workspace / waveform["path"]
        data = output.read_bytes()
        assert hashlib.sha256(data).hexdigest() == waveform["sha256"]
        text = data.decode("utf-8", errors="replace")
        if args.format == "vcd":
            assert "$enddefinitions" in text, text[:400]
            value_changes = re.findall(r"^b[01xzXZ]+ ", text, re.M)
            assert len(value_changes) > 1, text[:400]
        samples = len(re.findall(r"^#\d+", text, re.M)) if args.format == "vcd" else None

        print(
            json.dumps(
                {
                    "status": "PASS_REAL_PANGO_FLA",
                    "programJob": program_job,
                    "listJob": listing["jobId"],
                    "captureJob": capture["jobId"],
                    "deviceId": hardware.get("deviceId"),
                    "statusRegister": hardware.get("statusRegister"),
                    "buses": [
                        bus["name"] for bus in fla_list.get("buses", [])
                    ],
                    "channels": len(fic_units[0]["channels"]),
                    "dataDepth": fic_units[0]["dataDepth"],
                    "triggerMode": args.trigger_mode,
                    "captureCommand": fla.get("captureCommand"),
                    "triggerSuccessful": fla.get("triggerSuccessful"),
                    "vcdSamples": samples,
                    "waveform": waveform,
                },
                ensure_ascii=False,
            )
        )
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    raise SystemExit(main())
