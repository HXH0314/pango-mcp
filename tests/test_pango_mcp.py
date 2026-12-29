# SPDX-License-Identifier: MIT
# Copyright (c) 2026 玄戈星算（西安）科技有限公司
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


SERVER_PATH = Path(__file__).resolve().parents[1] / "server.py"
SPEC = importlib.util.spec_from_file_location("pango_mcp_server", SERVER_PATH)
assert SPEC and SPEC.loader
server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(server)


class PangoMcpTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="pango-mcp-test-")
        self.root = Path(self.temporary.name).resolve()
        self.workspace = server.Workspace(str(self.root))

    def tearDown(self):
        self.temporary.cleanup()

    def test_workspace_confines_paths(self):
        outside = self.root.parent
        with self.assertRaises(server.PangoError):
            self.workspace.path(str(outside), must_exist=True)

    def test_managed_project_create_and_inspect(self):
        rtl = self.root / "rtl"
        rtl.mkdir()
        source = rtl / "counter.sv"
        source.write_text(
            "module counter(input logic clk, output logic q);"
            "always_ff @(posedge clk) q <= ~q; endmodule\n",
            encoding="utf-8",
        )
        created = server.create_project(
            self.workspace,
            {
                "projectDir": "build/pango/counter",
                "name": "counter",
                "topModule": "counter",
                "family": "Logos2",
                "device": "PG2L100H",
                "package": "FBG676",
                "speedgrade": "-5",
                "language": "systemverilog",
                "sources": ["rtl/counter.sv"],
                "constraints": [],
                "includePaths": [],
                "compilerDirectives": "",
            },
        )
        self.assertTrue(created["created"])
        setup = (self.root / created["setupScript"]).read_text(encoding="utf-8")
        self.assertIn("set_arch -family {Logos2} -device {PG2L100H}", setup)
        self.assertIn("add_design", setup)
        self.assertIn("-system_verilog", setup)
        inspected = server.inspect_project(
            self.workspace, {"project": created["projectDir"]}
        )
        self.assertEqual(inspected["kind"], "managed")
        self.assertEqual(inspected["topModule"], "counter")
        self.assertEqual(inspected["sources"], ["rtl/counter.sv"])
        with self.assertRaises(server.PangoError):
            server.create_project(
                self.workspace,
                {
                    "projectDir": "build/pango/counter",
                    "name": "counter",
                    "topModule": "counter",
                    "family": "Logos2",
                    "device": "PG2L100H",
                    "package": "FBG676",
                    "speedgrade": "-5",
                    "sources": ["rtl/counter.sv"],
                },
            )

    def test_managed_project_fic_registration(self):
        rtl = self.root / "rtl"
        rtl.mkdir()
        (rtl / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
        fx = self.root / "fx"
        fx.mkdir()
        fic = fx / "debug.fic"
        fic.write_text("#Fabric Core Inserter Project File\n", encoding="utf-8")
        created = server.create_project(
            self.workspace,
            {
                "projectDir": "build/pango/ficproj",
                "name": "ficproj",
                "topModule": "top",
                "family": "Logos2",
                "device": "PG2L100H",
                "package": "FBG676",
                "speedgrade": "-6",
                "sources": ["rtl/top.v"],
                "constraints": [],
                "includePaths": [],
                "fic": ["fx/debug.fic"],
                "compilerDirectives": "",
            },
        )
        self.assertEqual(created["fic"], ["fx/debug.fic"])
        setup = (self.root / created["setupScript"]).read_text(encoding="utf-8")
        self.assertIn(f"add_fic {{{fic.resolve().as_posix()}}}", setup)
        self.assertLess(setup.index("add_fic"), setup.index("compile -top_module"))
        config = json.loads(
            (self.root / created["config"]).read_text(encoding="utf-8")
        )
        self.assertEqual(config["fic"], ["fx/debug.fic"])
        inspected = server.inspect_project(
            self.workspace, {"project": created["projectDir"]}
        )
        self.assertEqual(inspected["fic"], ["fx/debug.fic"])

    def test_project_fic_validation(self):
        rtl = self.root / "rtl"
        rtl.mkdir()
        (rtl / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
        fx = self.root / "fx"
        fx.mkdir()
        (fx / "notfic.txt").write_text("x", encoding="utf-8")
        outside = self.root.parent / "outside-debug.fic"
        outside.write_text("x", encoding="utf-8")
        base = {
            "projectDir": "build/pango/badfic",
            "name": "badfic",
            "topModule": "top",
            "family": "Logos2",
            "device": "PG2L100H",
            "package": "FBG676",
            "speedgrade": "-6",
            "sources": ["rtl/top.v"],
        }
        for invalid in (
            ["fx/notfic.txt"],
            ["fx/missing.fic"],
            [str(outside)],
            "fx/debug.fic",
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(server.PangoError):
                    server.create_project(
                        self.workspace, {**base, "fic": invalid}
                    )
        self.assertFalse((self.root / "build/pango/badfic" / "badfic.pds").exists())

    def test_native_project_inspect(self):
        project = self.root / "native"
        project.mkdir()
        rtl = project / "top.v"
        rtl.write_text("module top; endmodule\n", encoding="utf-8")
        pds = project / "top.pds"
        pds.write_text(
            """(_flow fab_demo "2024.2"
  (_task tsk_setup
    (_widget wgt_select_arch
      (_input (_part (_family Logos2) (_device PG2L100H)
        (_speedgrade -5) (_package FBG676))))
    (_widget wgt_my_design_src (_input (_file "top.v" (_format verilog))))
    (_widget wgt_my_ips_src)
    (_widget wgt_import_logic_con_file (_input (_file "top.fdc" (_format fdc))))
    (_widget wgt_edit_user_cons))
  (_task tsk_compile (_command cmd_compile (_option top_module (_string "top")))))
""",
            encoding="utf-8",
        )
        inspected = server.inspect_project(self.workspace, {"project": "native/top.pds"})
        self.assertEqual(inspected["kind"], "native")
        self.assertEqual(inspected["part"]["family"], "Logos2")
        self.assertEqual(inspected["part"]["device"], "PG2L100H")
        self.assertEqual(inspected["topModule"], "top")
        self.assertEqual(inspected["sources"], ["top.v"])
        self.assertEqual(inspected["constraints"], ["top.fdc"])

    def test_stdio_initialize_and_list_tools(self):
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                str(SERVER_PATH),
                "--workspace",
                str(self.root),
            ],
            cwd=str(self.root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            assert process.stdin and process.stdout
            process.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                            "clientInfo": {"name": "pango-test", "version": "1"},
                        },
                    }
                )
                + "\n"
            )
            process.stdin.flush()
            initialized = json.loads(process.stdout.readline())
            server_info = initialized["result"]["serverInfo"]
            self.assertEqual(server_info["name"], "Xg-Stellar Pango MCP")
            self.assertEqual(server_info["author"]["name"], "玄戈星算（西安）科技有限公司")
            self.assertEqual(server_info["author"]["email"], "contact@xgxs-tech.com")
            self.assertEqual(server_info["license"], "MIT")
            self.assertIn("玄戈星算（西安）科技有限公司", initialized["result"]["instructions"])
            process.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
                + "\n"
            )
            process.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/list",
                        "params": {},
                    }
                )
                + "\n"
            )
            process.stdin.flush()
            listed = json.loads(process.stdout.readline())
            names = {tool["name"] for tool in listed["result"]["tools"]}
            self.assertIn("pango_environment", names)
            self.assertIn("pango_project_create", names)
            self.assertIn("pango_build", names)
            self.assertIn("pango_job_status", names)
            self.assertNotIn("pango_program_device", names)
        finally:
            process.kill()
            process.wait(timeout=5)
            if process.stdin:
                process.stdin.close()
            if process.stdout:
                process.stdout.close()
            if process.stderr:
                process.stderr.close()

    def test_job_cancel_terminates_subprocess(self):
        jobs = server.JobManager(self.workspace)
        job = server.Job(
            jobs,
            "pango-cancel-test",
            self.root,
            None,
            "compile",
            [
                {
                    "name": "wait",
                    "mode": "test",
                    "command": [
                        sys.executable,
                        "-I",
                        "-c",
                        "import time; time.sleep(30)",
                    ],
                    "status": "queued",
                }
            ],
            60,
            None,
        )
        jobs.start(job)
        deadline = time.monotonic() + 5
        while job.process is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(job.process)
        result = jobs.cancel(job.id)
        self.assertTrue(result["cancelRequested"])
        self.assertTrue(job.finished_event.wait(5))
        self.assertEqual(job.status, "cancelled")


class HardwareValidationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="pango-hw-test-")
        self.root = Path(self.temporary.name).resolve()
        self.workspace = server.Workspace(str(self.root))

    def tearDown(self):
        self.temporary.cleanup()

    def test_script_whitelist_and_backend(self):
        backend, lines = server.validate_hw_script(
            "cfg_connect -ip 127.0.0.1 -port 65420\ncfg_scan_chain\n# comment\n"
        )
        self.assertEqual(backend, "cfg")
        self.assertEqual(len(lines), 2)
        backend, _ = server.validate_hw_script("dbg_scan_chain\ndbg_read_device_id -device 0")
        self.assertEqual(backend, "dbg")

    def test_script_rejects_injection_and_excluded(self):
        for bad in (
            "cfg_scan_chain; cfg_program",
            "cfg_read_register -address [expr 1+1]",
            "cfg_read_register -address $x",
            "source C:/evil.tcl",
            "cfg_close",
            "dbg_close",
            "cfg_program_user_efuse -value 1",
            "cfg_efuse_lock -lock 1 -password 000000 -status 1",
            "cfg_debug_operate -mode 48 -value 0x0",
            "cfg_scan_chain\ndbg_scan_chain",
            "cfg_add_device -file {C:/a.sbit",
            "not_a_command",
        ):
            with self.assertRaises(server.PangoError, msg=bad):
                server.validate_hw_script(bad)

    def test_device_index_and_frequency(self):
        self.assertEqual(server.hw_device_index(None), 0)
        self.assertEqual(server.hw_device_index(3), 3)
        with self.assertRaises(server.PangoError):
            server.hw_device_index(-1)
        with self.assertRaises(server.PangoError):
            server.hw_device_index("0")
        self.assertEqual(server.hw_cable_frequency("10mhz"), "10Mhz")
        self.assertIsNone(server.hw_cable_frequency(None))
        with self.assertRaises(server.PangoError):
            server.hw_cable_frequency("20Mhz")

    def test_hw_summary_parses_real_scan_output(self):
        sample = (
            "Executing : cfg_connect -ip 127.0.0.1 -port 65420\n"
            "Executing : cfg_connect -ip 127.0.0.1 -port 65420 successfully.\n"
            "Executing : cfg_scan_chain\n"
            "PG2L100H\n"
            "This device configure situation (done bit): 1\n"
            "COMMAND[Open config cable] execute successfully, takes 0.0 secs.\n"
            "Executing : cfg_scan_chain successfully.\n"
            "Executing : cfg_read_device_property -mode 0 -device_index 0\n"
            "The ID value is: 0x00602899\n"
            "Executing : cfg_read_device_property -mode 0 -device_index 0 successfully.\n"
            "Status Register: 0x001ffca0.\n"
            "Executing : cfg_program successfully.\n"
            "Executing : cfg_verify -device_index 0 successfully.\n"
        )
        summary = server.hw_summary(sample)
        self.assertEqual(summary["devices"], ["PG2L100H"])
        self.assertEqual(summary["doneBit"], 1)
        self.assertEqual(summary["deviceId"], "0x00602899")
        self.assertEqual(summary["statusRegister"], "0x001ffca0")
        self.assertTrue(summary["programSucceeded"])
        self.assertTrue(summary["verifySucceeded"])
        self.assertFalse(summary["errors"])

    def test_hw_program_path_validation(self):
        outside = self.root.parent / "outside.sbit"
        outside.write_bytes(b"x")
        try:
            with self.assertRaises(server.PangoError):
                server.hw_program(self.workspace, None, None, {"bitstream": str(outside)})
        finally:
            outside.unlink(missing_ok=True)
        wrong = self.root / "design.bit"
        wrong.write_bytes(b"x")
        with self.assertRaises(server.PangoError):
            server.hw_program(self.workspace, None, None, {"bitstream": "design.bit"})

    def test_hw_flash_argument_validation(self):
        with self.assertRaises(server.PangoError):
            server.hw_flash(self.workspace, None, None, {"operation": "bogus"})
        with self.assertRaises(server.PangoError):
            server.hw_flash(self.workspace, None, None, {"operation": "program"})
        existing = self.root / "out.sfc"
        existing.write_bytes(b"x")
        with self.assertRaises(server.PangoError):
            server.hw_flash(
                self.workspace, None, None,
                {"operation": "readback", "file": "out.sfc"},
            )

    def test_stdio_lists_hardware_tools(self):
        process = subprocess.Popen(
            [
                sys.executable, "-I", "-B", str(SERVER_PATH),
                "--workspace", str(self.root),
            ],
            cwd=str(self.root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            assert process.stdin and process.stdout
            process.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                                       "clientInfo": {"name": "pango-test", "version": "1"}}}) + "\n"
            )
            process.stdin.flush()
            json.loads(process.stdout.readline())
            process.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
            )
            process.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
            )
            process.stdin.flush()
            listed = json.loads(process.stdout.readline())
            names = {tool["name"] for tool in listed["result"]["tools"]}
            for expected in (
                "pango_hw_scan", "pango_hw_program", "pango_hw_flash", "pango_hw_execute",
                "pango_hw_fla_list", "pango_hw_fla_capture",
            ):
                self.assertIn(expected, names)
            destructive = {
                tool["name"]
                for tool in listed["result"]["tools"]
                if tool.get("annotations", {}).get("destructiveHint")
            }
            self.assertIn("pango_hw_program", destructive)
            self.assertIn("pango_hw_flash", destructive)
            self.assertNotIn("pango_hw_scan", destructive)
            annotations = {
                tool["name"]: tool.get("annotations", {})
                for tool in listed["result"]["tools"]
            }
            self.assertTrue(annotations["pango_hw_fla_list"].get("readOnlyHint"))
            self.assertFalse(annotations["pango_hw_fla_list"].get("destructiveHint"))
            self.assertFalse(annotations["pango_hw_fla_capture"].get("readOnlyHint"))
            self.assertTrue(annotations["pango_hw_fla_capture"].get("destructiveHint"))
        finally:
            process.kill()
            process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream:
                    stream.close()


class HardwareLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="pango-lease-test-")
        self.root = Path(self.temporary.name).resolve()
        self.workspace = server.Workspace(str(self.root))

    def tearDown(self):
        self.temporary.cleanup()

    def test_workspace_lease_is_exclusive_and_reusable(self):
        first = server.HardwareLease(self.workspace, "job-first", "hw_program")
        owner = first.acquire()
        self.assertEqual(owner["jobId"], "job-first")
        self.assertTrue((self.root / ".xg-pango" / "hardware.lock" / "owner.json").is_file())
        with self.assertRaises(server.PangoError) as conflict:
            server.HardwareLease(self.workspace, "job-second", "hw_scan").acquire()
        self.assertIn("job-first", str(conflict.exception))
        self.assertIn("hw_program", str(conflict.exception))
        self.assertTrue(first.release())
        self.assertFalse((self.root / ".xg-pango" / "hardware.lock").exists())
        replacement = server.HardwareLease(self.workspace, "job-third", "hw_scan")
        replacement.acquire()
        self.assertTrue(replacement.release())

    def test_stale_dead_process_lease_is_recovered(self):
        lock_dir = self.root / ".xg-pango" / "hardware.lock"
        lock_dir.mkdir(parents=True)
        (lock_dir / "owner.json").write_text(
            json.dumps(
                {
                    "jobId": "dead-job",
                    "action": "hw_program",
                    "pid": 999999,
                    "startedAt": "2026-01-01T00:00:00Z",
                    "token": "stale-token",
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(server, "_pid_alive", return_value=False):
            lease = server.HardwareLease(self.workspace, "live-job", "hw_scan")
            owner = lease.acquire()
        self.assertEqual(owner["jobId"], "live-job")
        self.assertTrue(lease.release())

    def test_cleanup_kills_only_processes_created_by_hardware_job(self):
        jobs = server.JobManager(self.workspace)
        job = server.Job(
            jobs,
            "pango-cleanup-test",
            self.root,
            None,
            "hw_scan",
            [
                {
                    "name": "scan",
                    "command": ["cdt_cfg_shell.exe"],
                    "pid": 30,
                    "status": "timeout",
                }
            ],
            60,
            None,
        )
        job.status = "timeout"
        job.hardware_baseline_processes = {
            "cdt_js.exe": {10},
            "cdt_dbg.exe": set(),
            "cdt_cfg_shell.exe": set(),
        }
        current = {
            "cdt_js.exe": {10, 20},
            "cdt_dbg.exe": set(),
            "cdt_cfg_shell.exe": {30},
        }
        with (
            mock.patch.object(server, "_image_pids", side_effect=lambda image: current[image]),
            mock.patch.object(server, "_pid_alive", return_value=True),
            mock.patch.object(server, "_terminate_process_tree", return_value=True) as terminate,
            mock.patch.object(server, "_wait_jtag_server_closed", return_value=True),
        ):
            result = server.cleanup_hardware_job(job)
        killed_pids = {call.args[0] for call in terminate.call_args_list}
        self.assertEqual(killed_pids, {20, 30})
        self.assertNotIn(10, killed_pids)
        self.assertTrue(result["attempted"])
        self.assertTrue(result["portReleased"])
        self.assertEqual(len(result["killed"]), 2)

    def test_timed_out_hardware_job_cleans_up_and_releases_lease(self):
        jobs = server.JobManager(self.workspace)
        lease = server.HardwareLease(self.workspace, "timeout-test", "hw_scan")
        lease.acquire()
        job = server.Job(
            jobs,
            "timeout-test",
            self.root,
            None,
            "hw_scan",
            [
                {
                    "name": "timeout",
                    "command": [
                        sys.executable,
                        "-I",
                        "-c",
                        "import time; time.sleep(10)",
                    ],
                    "status": "queued",
                }
            ],
            1,
            None,
        )
        job.hardware_lease = lease
        job.hardware_baseline_processes = {
            image: set() for image in server.HARDWARE_PROCESS_IMAGES
        }
        with mock.patch.object(
            server,
            "cleanup_hardware_job",
            return_value={"attempted": True, "killed": [], "portReleased": True},
        ) as cleanup:
            jobs.start(job)
            self.assertTrue(job.finished_event.wait(8))
        self.assertEqual(job.status, "timeout")
        cleanup.assert_called_once_with(job)
        self.assertTrue(job.cleanup["leaseReleased"])
        self.assertFalse((self.root / ".xg-pango" / "hardware.lock").exists())


def make_fic_text(
    *,
    channels: list[str],
    width: int | None = None,
    depth: int = 1024,
    storage: bool = False,
    match_count: int = 1,
    buses: list[tuple[str, int, int]] | None = None,
) -> str:
    if width is None:
        width = len(channels)
    lines = [
        "#Fabric Core Inserter Project File",
        "Project.device.ScanChain=1",
        "Project.device.UserJtag=0",
        "Project.device.deviceFamily=Logos2",
        "Project.device.deviceModel=PG2L100H",
        "Project.device.devicePackage=FBG676",
        "Project.device.deviceSpeedGrade=-6",
        "Project.Architecture=1 1 1 ",
        "Project.unit.dimension=1",
        "Project.unit<0>.clockChannel=adc_clk",
        "Project.unit<0>.clockEdge=Rising",
        "Project.unit<0>.ramType=1",
        f"Project.unit<0>.dataDepth={depth}",
        "Project.unit<0>.dataEqualsTrigger=true",
        "Project.unit<0>.enablePowerOnInitData=false",
        f"Project.unit<0>.enableStorageQualification={'true' if storage else 'false'}",
        "Project.unit<0>.triggerSequencerLevels=1",
        "Project.unit<0>.enableMultiWindow=false",
        "Project.unit<0>.triggerPortCount=1",
    ]
    for index, channel in enumerate(channels):
        lines.append(f"Project.unit<0>.triggerChannel<0><{index}>={channel}")
    lines.extend(
        [
            f"Project.unit<0>.triggerMatchCount<0>={match_count}",
            "Project.unit<0>.triggerMatchCountWidth<0>=0",
            "Project.unit<0>.triggerMatchType<0>=1",
            "Project.unit<0>.triggerPortIsData<0>=true",
            f"Project.unit<0>.triggerPortWidth<0>={width}",
        ]
    )
    for name, start, end in buses or []:
        lines.append(f"Project.unit<0>.triggerBus<0><{start}><{end}>={name}")
    return "\n".join(lines) + "\n"


class FlaValidationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="pango-fla-test-")
        self.root = Path(self.temporary.name).resolve()
        self.workspace = server.Workspace(str(self.root))
        fixtures = self.root / "fx"
        fixtures.mkdir()
        channels = [f"ad_ch{i}[{bit}]" for i in range(1, 5) for bit in range(16)]
        channels.append("ad_data_valid")
        self.fic_path = fixtures / "top.fic"
        self.fic_path.write_text(
            make_fic_text(
                channels=channels,
                buses=[
                    ("ad_ch1", 0, 15),
                    ("ad_ch2", 16, 31),
                    ("ad_ch3", 32, 47),
                    ("ad_ch4", 48, 63),
                ],
                storage=False,
            ),
            encoding="utf-8",
        )
        self.small_fic = fixtures / "small.fic"
        self.small_fic.write_text(
            make_fic_text(channels=["bit0", "bit1"], width=2, storage=True),
            encoding="utf-8",
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_parse_fic_structure(self):
        parsed = server.parse_fic(self.workspace, "fx/top.fic")
        self.assertEqual(parsed["path"], "fx/top.fic")
        self.assertEqual(parsed["device"]["deviceModel"], "PG2L100H")
        self.assertEqual(len(parsed["units"]), 1)
        unit = parsed["units"][0]
        self.assertEqual(unit["index"], 0)
        self.assertEqual(unit["clockChannel"], "adc_clk")
        self.assertEqual(unit["dataDepth"], 1024)
        self.assertFalse(unit["enableStorageQualification"])
        self.assertEqual(len(unit["channels"]), 65)
        self.assertEqual(unit["channels"][0], "ad_ch1[0]")
        self.assertEqual(unit["channels"][-1], "ad_data_valid")
        self.assertEqual([bus["name"] for bus in unit["buses"]], ["ad_ch1", "ad_ch2", "ad_ch3", "ad_ch4"])
        self.assertEqual(unit["buses"][1]["channels"][0], "ad_ch2[0]")
        self.assertEqual(len(unit["triggerUnits"]), 1)
        self.assertEqual(unit["triggerUnits"][0]["width"], 65)
        self.assertEqual(unit["ports"][0]["width"], 65)

    def test_parse_fic_rejects_bad_inputs(self):
        outside = self.root.parent / "outside-fla-test.fic"
        outside.write_text(make_fic_text(channels=["a"]), encoding="utf-8")
        try:
            with self.assertRaises(server.PangoError):
                server.parse_fic(self.workspace, str(outside))
        finally:
            outside.unlink(missing_ok=True)
        (self.root / "fx" / "notfic.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(server.PangoError):
            server.parse_fic(self.workspace, "fx/notfic.txt")
        with self.assertRaises(server.PangoError):
            server.parse_fic(self.workspace, "fx/missing.fic")
        broken = self.root / "fx" / "broken.fic"
        broken.write_text(
            "Project.unit.dimension=2\nProject.unit<0>.clockChannel=clk\n",
            encoding="utf-8",
        )
        with self.assertRaises(server.PangoError):
            server.parse_fic(self.workspace, "fx/broken.fic")
        empty = self.root / "fx" / "empty.fic"
        empty.write_text("# empty\n", encoding="utf-8")
        with self.assertRaises(server.PangoError):
            server.parse_fic(self.workspace, "fx/empty.fic")

    def test_fla_list_script_generation(self):
        lines, fic = server.build_fla_list_script(
            self.workspace, {"fic": "fx/top.fic", "deviceIndex": 0}
        )
        self.assertEqual(lines[0], server.HW_DBG_CONNECT)
        self.assertEqual(lines[1], "dbg_scan_chain")
        self.assertIn("dbg_read_device_id -device 0", lines)
        self.assertIn("dbg_read_status_register -device 0", lines)
        import_line = next(line for line in lines if line.startswith("dbg_import_fic"))
        self.assertIn("-device 0 -file {", import_line)
        self.assertTrue(import_line.endswith(str(self.fic_path).replace("\\", "/") + "}"))
        self.assertIn("dbg_fla_get_bus -device 0 -fla 0", lines)
        self.assertFalse(
            any(line.startswith("dbg_fla_set_trig_unit") for line in lines)
        )
        self.assertEqual(lines[-1], "dbg_close")
        for line in lines:
            self.assertIn(
                line.split()[0], server.DBG_ALLOWED | {"dbg_close", "dbg_connect"}
            )
        self.assertEqual(fic["units"][0]["dataDepth"], 1024)

    def test_fla_capture_script_generation(self):
        lines, details = server.build_fla_capture_script(
            self.workspace,
            {
                "fic": "fx/top.fic",
                "deviceIndex": 0,
                "fla": 0,
                "triggerMode": "condition",
                "captureType": "Nsamples",
                "samples": 128,
                "buses": [
                    {"name": "ad_ch1", "radix": "Hex"},
                    {
                        "name": "ch1_ch2",
                        "channels": ["ad_ch1[0]", "ad_ch2[0]"],
                        "radix": "Hex",
                        "reverse": True,
                    },
                ],
                "triggerUnits": [
                    {"unit": 0, "func": "==", "value": "1", "radix": "Binary"}
                ],
                "triggerCondition": "TU0",
                "sampleWaitMs": 750,
                "format": "vcd",
                "waveNames": ["ad_ch1", "ch1_ch2"],
                "output": ".xg-pango/fla/capt.vcd",
            },
        )
        self.assertIn(
            "dbg_fla_set_capture -device 0 -fla 0 -type N -samples 128", lines
        )
        self.assertIn(
            "dbg_fla_set_bus_radix -device 0 -fla 0 -name {ad_ch1} -radix {Hex}",
            lines,
        )
        self.assertIn(
            "dbg_fla_add_bus -device 0 -fla 0 -name {ch1_ch2} "
            "-channel {ad_ch1[0] ad_ch2[0]}",
            lines,
        )
        self.assertIn(
            "dbg_fla_reverse_bus -device 0 -fla 0 -name {ch1_ch2}", lines
        )
        self.assertIn(
            "dbg_fla_set_trig_unit -device 0 -fla 0 -unit 0 -func 0 "
            "-value {1} -radix 0 -cnt_type 0 -cnt_num 0",
            lines,
        )
        self.assertIn(
            "dbg_fla_set_trig_cond -device 0 -fla 0 -add {mcp_condition}", lines
        )
        self.assertIn(
            "dbg_fla_set_trig_cond -device 0 -fla 0 -select {mcp_condition} -set {TU0}",
            lines,
        )
        self.assertIn(
            "dbg_fla_set_trig_cond -device 0 -fla 0 -active {mcp_condition}", lines
        )
        self.assertIn("dbg_fla_run -device 0 -fla 0", lines)
        self.assertIn("dbg_delay -time 750", lines)
        export = next(
            line for line in lines if line.startswith("dbg_fla_export_wf_data")
        )
        self.assertIn("-device 0 -fla 0", export)
        self.assertIn("capt.vcd}", export)
        self.assertIn("-format vcd", export)
        self.assertTrue(export.endswith("-wave_name {ad_ch1 ch1_ch2}"))
        self.assertEqual(lines[-1], "dbg_close")
        self.assertEqual(details["fla"]["output"], ".xg-pango/fla/capt.vcd")
        self.assertEqual(details["fla"]["format"], "vcd")
        self.assertEqual(details["fla"]["triggerMode"], "condition")
        for line in lines:
            self.assertIn(
                line.split()[0], server.DBG_ALLOWED | {"dbg_close", "dbg_connect"}
            )

    def test_fla_capture_immediate_and_windows_and_storage(self):
        lines, details = server.build_fla_capture_script(
            self.workspace,
            {
                "fic": "fx/small.fic",
                "triggerMode": "immediate",
                "captureType": "Windows",
                "windows": 2,
                "position": 10,
                "triggerUnits": [
                    {
                        "unit": 0,
                        "func": "In Range",
                        "value": "00 01",
                        "radix": "Binary",
                    }
                ],
                "triggerCondition": "TU0->TU0",
                "storageCondition": "TU0",
                "format": "txt",
                "waveNames": ["bit0"],
            },
        )
        self.assertIn(
            "dbg_fla_set_capture -device 0 -fla 0 -type W -windows 2 -position 10",
            lines,
        )
        self.assertIn(
            "dbg_fla_set_trig_unit -device 0 -fla 0 -unit 0 -func 6 "
            "-value {00 01} -radix 0 -cnt_type 0 -cnt_num 0",
            lines,
        )
        self.assertIn(
            "dbg_fla_set_trig_cond -device 0 -fla 0 -select {mcp_condition} -set {TU0->TU0}",
            lines,
        )
        self.assertIn(
            "dbg_fla_set_stor_cond -device 0 -fla 0 -storage {TU0}", lines
        )
        self.assertIn("dbg_fla_trig_immd -device 0 -fla 0", lines)
        self.assertNotIn("dbg_fla_run -device 0 -fla 0", lines)
        self.assertEqual(details["fla"]["triggerMode"], "immediate")
        self.assertEqual(details["fla"]["captureType"], "W")
        self.assertTrue(details["fla"]["output"].endswith("wave.txt"))

    def test_fla_capture_rejects_storage_when_disabled(self):
        with self.assertRaises(server.PangoError):
            server.build_fla_capture_script(
                self.workspace,
                {"fic": "fx/top.fic", "storageCondition": "TU0"},
            )

    def test_fla_capture_output_path_is_controlled(self):
        bad_outputs = [
            "wave.vcd",
            ".xg-pango/wave.vcd",
            ".xg-pango/fla/../wave.vcd",
            ".xg-pango/fla/../../escape.vcd",
            "../escape.vcd",
            str(self.root.parent / "abs-escape.vcd"),
            ".xg-pango/fla/sub/wave.txt",
            ".xg-pango/fla/{bad}.vcd",
        ]
        for output in bad_outputs:
            with self.assertRaises(server.PangoError, msg=output):
                server.build_fla_capture_script(
                    self.workspace, {"fic": "fx/top.fic", "output": output}
                )
        controlled = self.root / ".xg-pango" / "fla" / "exists.vcd"
        controlled.parent.mkdir(parents=True, exist_ok=True)
        controlled.write_bytes(b"x")
        with self.assertRaises(server.PangoError):
            server.build_fla_capture_script(
                self.workspace,
                {"fic": "fx/top.fic", "output": ".xg-pango/fla/exists.vcd"},
            )
        with self.assertRaises(server.PangoError):
            server.build_fla_capture_script(
                self.workspace, {"fic": "fx/top.fic", "output": ".xg-pango/fla/dir"}
            )
        lines, details = server.build_fla_capture_script(
            self.workspace,
            {"fic": "fx/top.fic", "output": ".xg-pango/fla/sub/ok.vcd"},
        )
        self.assertIn(".xg-pango/fla/sub/ok.vcd", details["fla"]["output"])
        self.assertTrue((self.root / ".xg-pango" / "fla" / "sub").is_dir())
        self.assertTrue(
            any(".xg-pango/fla/sub/ok.vcd}" in line for line in lines)
        )

    def test_fla_capture_parameter_validation(self):
        invalid_arguments = [
            {"fic": "fx/top.fic", "fla": 1},
            {"fic": "fx/top.fic", "fla": -1},
            {"fic": "fx/top.fic", "fla": "0"},
            {"fic": "fx/top.fic", "deviceIndex": 32},
            {"fic": "fx/top.fic", "samples": 16},
            {"fic": "fx/top.fic", "captureType": "Nsamples"},
            {"fic": "fx/top.fic", "captureType": "Nsamples", "samples": 16, "position": 1},
            {"fic": "fx/top.fic", "captureType": "Windows", "windows": 2, "samples": 4},
            {"fic": "fx/top.fic", "captureType": "Windows"},
            {"fic": "fx/top.fic", "captureType": "bogus"},
            {"fic": "fx/top.fic", "triggerMode": "bogus"},
            {"fic": "fx/top.fic", "sampleWaitMs": -1},
            {"fic": "fx/top.fic", "format": "pdf"},
            {"fic": "fx/top.fic", "conditionName": "cond"},
            {"fic": "fx/top.fic", "conditionName": "bad name", "triggerCondition": "TU0"},
            {"fic": "fx/top.fic", "waveNames": []},
            {"fic": "fx/top.fic", "waveNames": ["unknown"]},
            {"fic": "fx/top.fic", "waveNames": "bit0"},
        ]
        for arguments in invalid_arguments:
            with self.assertRaises(server.PangoError, msg=str(arguments)):
                server.build_fla_capture_script(self.workspace, arguments)

    def test_fla_capture_bus_validation(self):
        invalid_buses = [
            [{"name": "ad_ch1", "channels": ["ad_ch1[0]"]}],
            [{"name": "new_bus", "channels": ["not_a_channel"]}],
            [{"name": "new_bus", "channels": ["ad_ch1[0]", "ad_ch2[0]"], "radix": "Roman"}],
            [{"name": "new_bus", "channels": "ad_ch1[0]"}],
            [{"name": "new_bus"}],
            [{"name": "ad_ch1", "extra": 1}],
            [{"name": "ad_ch1", "reverse": "yes"}],
            [{"channels": ["ad_ch1[0]"]}],
            [{"name": "bad name", "channels": ["ad_ch1[0]"]}],
            [{"name": "inj", "channels": ["ad_ch1[0]}; dbg_program"]}],
        ]
        for buses in invalid_buses:
            with self.assertRaises(server.PangoError, msg=str(buses)):
                server.build_fla_capture_script(
                    self.workspace, {"fic": "fx/top.fic", "buses": buses}
                )
        with self.assertRaises(server.PangoError):
            server.build_fla_capture_script(
                self.workspace,
                {"fic": "fx/top.fic", "buses": [{"name": "b", "channels": ["ad_ch1[0]"]}] * 65},
            )

    def test_fla_capture_trigger_validation(self):
        invalid_units = [
            [{"unit": 5, "value": "1"}],
            [{"unit": 0}],
            [{"unit": 0, "value": "1", "func": "~="}],
            [{"unit": 0, "value": "1", "radix": "Roman"}],
            [{"unit": 0, "value": "2", "radix": "Binary"}],
            [{"unit": 0, "value": "101", "radix": "Binary"}],
            [{"unit": 0, "value": "1 0", "radix": "Binary"}],
            [{"unit": 0, "value": "00 01", "func": "==", "radix": "Binary"}],
            [{"unit": 0, "value": "0", "func": "In Range", "radix": "Binary"}],
            [{"unit": 0, "value": "1", "countNum": -1}],
            [{"unit": 0, "value": "1", "extra": 1}],
        ]
        for units in invalid_units:
            with self.assertRaises(server.PangoError, msg=str(units)):
                server.build_fla_capture_script(
                    self.workspace,
                    {"fic": "fx/small.fic", "triggerUnits": units},
                )
        invalid_small_values = [
            [{"unit": 0, "value": "F", "radix": "Hex"}],
            [{"unit": 0, "value": "5", "radix": "Unsigned Decimal"}],
            [{"unit": 0, "value": "8", "radix": "Octal"}],
            [{"unit": 0, "value": "101", "radix": "Binary"}],
        ]
        for units in invalid_small_values:
            with self.assertRaises(server.PangoError, msg=str(units)):
                server.build_fla_capture_script(
                    self.workspace,
                    {"fic": "fx/small.fic", "triggerUnits": units},
                )
        with self.assertRaises(server.PangoError):
            server.build_fla_capture_script(
                self.workspace,
                {"fic": "fx/small.fic", "triggerUnits": [{"unit": 0, "value": "0"}] * 17},
            )

    def test_fla_capture_condition_validation(self):
        bad_conditions = [
            "TU0; dbg_program -device 0",
            "TU0 &&",
            "&& TU0",
            "TU0&TU1",
            "!(TU0",
            "TU1",
            "tu0",
            "TU0 + TU1",
            "{TU0}",
            "TU0 ||",
        ]
        for condition in bad_conditions:
            with self.assertRaises(server.PangoError, msg=condition):
                server.build_fla_capture_script(
                    self.workspace,
                    {"fic": "fx/small.fic", "triggerCondition": condition},
                )
        lines, _ = server.build_fla_capture_script(
            self.workspace,
            {"fic": "fx/small.fic", "triggerCondition": "!(TU0 && TU0)"},
        )
        self.assertIn(
            "dbg_fla_set_trig_cond -device 0 -fla 0 -select {mcp_condition} -set {!(TU0 && TU0)}",
            lines,
        )

    def test_cable_frequency_validation(self):
        self.assertEqual(server.hw_cable_frequency(None), None)
        self.assertEqual(server.hw_cable_frequency("1Mhz"), "1Mhz")
        self.assertEqual(server.hw_cable_frequency("100khz"), "100Khz")
        with self.assertRaises(server.PangoError):
            server.hw_cable_frequency("99Mhz")
        with self.assertRaises(server.PangoError):
            server.hw_cable_frequency(1000)

    def test_fla_hw_summary_parses_dbg_log(self):
        sample = (
            "Executing : dbg_connect -ip 127.0.0.1 -port 65420 successfully.\n"
            "Executing : dbg_scan_chain successfully.\n"
            "Executing : dbg_read_device_id -device 0\n"
            "COMMAND: show_idcode\n"
            "IDCODE for device 0 : 0x00602899\n"
            "COMMAND[show_idcode] execute successfully, takes 0.086 seconds.\n"
            "Executing : dbg_read_device_id -device 0 successfully.\n"
            "Executing : dbg_read_status_register -device 0\n"
            "COMMAND: show_config_status\n"
            "config status for device 0 : 00000000000111111111110010100000\n"
            "COMMAND[show_config_status] execute successfully, takes 0.077 seconds.\n"
            "Executing : dbg_read_status_register -device 0 successfully.\n"
            "Executing : dbg_import_fic -device 0 -file {D:/x/top.fic} successfully.\n"
            "Executing : dbg_fla_get_bus -device 0 -fla 0\n"
            "{\n"
            '    "name": "ad_ch1",\n'
            '    "nets": [\n'
            '        {"idx": 0, "name": "ad_ch1[0]"},\n'
            '        {"idx": 1, "name": "ad_ch1[1]"}\n'
            "    ]\n"
            "}\n"
            "Executing : dbg_fla_get_bus -device 0 -fla 0 successfully.\n"
            "Executing : dbg_fla_run -device 0 -fla 0\n"
            "I: Core 0 trigger successful at Tue Dec 29 17:09:15 2026\n"
            "Executing : dbg_fla_run -device 0 -fla 0 successfully.\n"
            "Executing : dbg_fla_export_wf_data -device 0 -fla 0 -file {D:/x/w.vcd} -format vcd\n"
            "Executing : dbg_fla_export_wf_data -device 0 -fla 0 -file {D:/x/w.vcd} -format vcd successfully.\n"
            "Executing : dbg_close successfully.\n"
        )
        summary = server.hw_summary(sample)
        self.assertEqual(summary["deviceId"], "0x00602899")
        self.assertEqual(summary["statusRegister"], "0x001ffca0")
        fla = summary["fla"]
        self.assertTrue(fla["scanSucceeded"])
        self.assertTrue(fla["importFicSucceeded"])
        self.assertEqual(fla["captureCommand"], "dbg_fla_run")
        self.assertTrue(fla["captureCommandSucceeded"])
        self.assertTrue(fla["triggerSuccessful"])
        self.assertTrue(fla["exportCommandSucceeded"])
        self.assertFalse(fla["waitingForTrigger"])
        self.assertEqual(fla["busReports"][0]["arguments"], "-device 0 -fla 0")
        self.assertEqual(fla["busReports"][0]["fla"], 0)
        self.assertEqual(fla["triggerUnitReports"], [])
        self.assertEqual(
            fla["buses"],
            [
                {
                    "fla": 0,
                    "name": "ad_ch1",
                    "nets": [
                        {"idx": 0, "name": "ad_ch1[0]"},
                        {"idx": 1, "name": "ad_ch1[1]"},
                    ],
                }
            ],
        )
        self.assertEqual(fla["errors"], [])

    def test_fla_summary_reports_failure(self):
        sample = (
            "Executing : dbg_import_fic -device 0 -file {D:/x/top.fic} successfully.\n"
            "Executing : dbg_fla_get_bus -device 0 -fla 0\n"
            "E: Select core is not valid\n"
            "E: CdtCommon-0008: Fail to execute TCL command: dbg_fla_get_bus.\n"
        )
        summary = server.hw_summary(sample)
        self.assertFalse(summary["fla"]["captureCommandSucceeded"])
        self.assertFalse(summary["fla"]["exportCommandSucceeded"])
        self.assertNotIn("dbg_fla_get_bus", summary["commandsSucceeded"])
        self.assertTrue(summary["fla"]["errors"])

    def test_augment_fla_hardware_reports_waveform(self):
        target = self.root / ".xg-pango" / "fla" / "wave.vcd"
        target.parent.mkdir(parents=True)
        target.write_text("$timescale 1ns $end\n", encoding="utf-8")
        result = {
            "details": {"fla": {"output": ".xg-pango/fla/wave.vcd"}},
            "hardware": {"fla": {}},
        }
        server.augment_fla_hardware(self.workspace, result)
        waveform = result["hardware"]["fla"]["waveform"]
        self.assertTrue(waveform["exists"])
        self.assertEqual(waveform["bytes"], target.stat().st_size)
        self.assertEqual(len(waveform["sha256"]), 64)
        missing = {
            "details": {"fla": {"output": ".xg-pango/fla/missing.vcd"}},
            "hardware": {"fla": {}},
        }
        server.augment_fla_hardware(self.workspace, missing)
        self.assertFalse(missing["hardware"]["fla"]["waveform"]["exists"])
        server.augment_fla_hardware(self.workspace, {"details": {}, "hardware": {}})


if __name__ == "__main__":
    unittest.main()
