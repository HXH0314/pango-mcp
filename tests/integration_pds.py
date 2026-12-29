# SPDX-License-Identifier: MIT
# Copyright (c) 2026 玄戈星算（西安）科技有限公司
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[3]
SERVER = Path(__file__).resolve().parents[1] / "server.py"
PDS_ROOT = Path("G:/Pango/PDS_2024.2/PDS_2024.2")
RTL = """module counter(
    input logic clk,
    input logic rst_n,
    output logic [7:0] count
);
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) count <= 8'h00;
        else count <= count + 8'h01;
    end
endmodule
"""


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
                "clientInfo": {"name": "pango-integration", "version": "1"},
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
        status = client.tool("pango_job_status", {"jobId": job_id, "tailLines": 20})
        if status["status"] in {"passed", "failed", "timeout", "cancelled"}:
            return status
        time.sleep(1)
    raise TimeoutError(f"Pango job did not finish within {timeout}s: {job_id}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="pango-mcp-live-", dir=ROOT / "temp") as temp:
        workspace = Path(temp).resolve()
        rtl = workspace / "rtl"
        rtl.mkdir()
        (rtl / "counter.sv").write_text(RTL, encoding="utf-8")
        client = Client(workspace)
        try:
            initialized = client.initialize()
            assert initialized["serverInfo"]["name"] == "Xg-Stellar Pango MCP"
            assert initialized["serverInfo"]["author"]["name"] == "玄戈星算（西安）科技有限公司"
            assert initialized["serverInfo"]["license"] == "MIT"
            environment = client.tool("pango_environment", {})
            assert environment["available"] is True, environment
            assert environment["version"] == "2024.2", environment
            created = client.tool(
                "pango_project_create",
                {
                    "projectDir": "pango/counter",
                    "name": "counter",
                    "topModule": "counter",
                    "family": "Logos2",
                    "device": "PG2L100H",
                    "package": "FBG676",
                    "speedgrade": "-5",
                    "language": "systemverilog",
                    "sources": ["rtl/counter.sv"],
                },
            )
            compile_job = client.tool(
                "pango_build",
                {
                    "project": created["projectDir"],
                    "action": "compile",
                    "timeoutSeconds": 180,
                    "waitSeconds": 50,
                },
            )
            compile_result = (
                compile_job
                if compile_job["status"] in {"passed", "failed", "timeout", "cancelled"}
                else wait_job(client, compile_job["jobId"])
            )
            assert compile_result["status"] == "passed", compile_result
            synthesize_job = client.tool(
                "pango_build",
                {
                    "project": created["projectDir"],
                    "action": "synthesize",
                    "timeoutSeconds": 300,
                    "waitSeconds": 50,
                },
            )
            synthesize_result = (
                synthesize_job
                if synthesize_job["status"] in {"passed", "failed", "timeout", "cancelled"}
                else wait_job(client, synthesize_job["jobId"])
            )
            assert synthesize_result["status"] == "passed", synthesize_result
            inspected = client.tool(
                "pango_project_inspect", {"project": created["projectDir"]}
            )
            assert inspected["pdsFile"] == "pango/counter/counter.pds", inspected
            assert any(
                item["path"].endswith("counter_syn.vm")
                for item in synthesize_result.get("artifacts", [])
            ), synthesize_result
            print(
                json.dumps(
                    {
                        "status": "PASS_REAL_PANGO_MCP",
                        "version": environment["version"],
                        "compile": compile_result["status"],
                        "synthesize": synthesize_result["status"],
                        "pdsFile": inspected["pdsFile"],
                        "artifacts": len(synthesize_result.get("artifacts", [])),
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
