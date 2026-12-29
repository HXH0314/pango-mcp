#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 玄戈星算（西安）科技有限公司
"""Stdio MCP server for Pango Design Suite 2024.2 project and board workflows.

Hardware jobs use the official Fabric Configuration terminal (cdt_cfg_shell)
and Fabric Debugger (cdt_dbg) Tcl batch interfaces documented in the PDS 2024.2
user guides and verified on a real PG2L100H board. One-time-programmable
operations (user eFuse, eFuse lock) and JTAG-disable debug modes are excluded.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from typing import Any
import uuid


COMPANY_NAME = "玄戈星算（西安）科技有限公司"
COMPANY_EMAIL = "contact@xgxs-tech.com"
COMPANY_WEBSITE = "https://www.xgxs-tech.com"
PROJECT_NAME = "Xg-Stellar Pango MCP"
LICENSE_ID = "MIT"
SERVER_NAME = PROJECT_NAME
SERVER_VERSION = "0.3.1"
PROTOCOL_VERSION = "2024-11-05"
CONFIG_DIR = ".xg-pango"
CONFIG_FILE = "project.json"
SETUP_FILE = "setup.tcl"
APPLIED_HASH_FILE = "applied-config.sha256"
JOBS_DIR = "jobs"
HARDWARE_LOCK_DIR = "hardware.lock"
HARDWARE_PROCESS_IMAGES = (
    "cdt_js.exe",
    "cdt_dbg.exe",
    "cdt_cfg_shell.exe",
)

PDS_ACTIONS = (
    "compile",
    "synthesize",
    "dev_map",
    "pnr",
    "place",
    "route",
    "route_optimize",
    "report_timing",
    "report_power",
    "gen_netlist",
    "gen_bit_stream",
)
BUILD_ACTIONS = (*PDS_ACTIONS, "all")
LANGUAGES = ("auto", "verilog", "systemverilog", "vhdl")
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
TOP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


class PangoError(RuntimeError):
    pass


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex[:8])
    temporary.write_bytes(data)
    os.replace(temporary, path)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def decode_output(data: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "mbcs"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            pass
    return data.decode("utf-8", "replace")


class HardwareLease:
    """Workspace-scoped cross-process lease for the Pango JTAG cable."""

    def __init__(self, workspace: Workspace, job_id: str, action: str):
        self.workspace = workspace
        self.job_id = job_id
        self.action = action
        self.lock_dir = workspace.root / CONFIG_DIR / HARDWARE_LOCK_DIR
        self.owner_path = self.lock_dir / "owner.json"
        self.token = uuid.uuid4().hex
        self.held = False
        self.owner: dict[str, Any] = {}

    def _read_owner(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self.owner_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    @staticmethod
    def _describe(owner: dict[str, Any]) -> str:
        return (
            f"job={owner.get('jobId', 'unknown')}, action={owner.get('action', 'unknown')}, "
            f"pid={owner.get('pid', 'unknown')}, startedAt={owner.get('startedAt', 'unknown')}"
        )

    def acquire(self) -> dict[str, Any]:
        if self.held:
            return self.owner
        self.lock_dir.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            try:
                self.lock_dir.mkdir()
            except FileExistsError:
                owner = self._read_owner()
                if owner:
                    try:
                        pid = int(owner.get("pid", 0))
                    except (TypeError, ValueError):
                        pid = 0
                    if pid > 0 and _pid_alive(pid):
                        raise PangoError(
                            "Pango hardware is busy; another MCP process owns the JTAG cable "
                            f"({self._describe(owner)}). Wait for that job to finish or cancel it."
                        )
                else:
                    try:
                        age = time.time() - self.lock_dir.stat().st_mtime
                    except OSError:
                        age = 999
                    if age < 10:
                        raise PangoError(
                            "Pango hardware lock is being acquired by another process; retry shortly."
                        )
                stale = self.lock_dir.with_name(
                    f"{HARDWARE_LOCK_DIR}.stale-{uuid.uuid4().hex[:8]}"
                )
                try:
                    self.lock_dir.rename(stale)
                except OSError:
                    continue
                shutil.rmtree(stale, ignore_errors=True)
                continue

            owner = {
                "schemaVersion": 1,
                "jobId": self.job_id,
                "action": self.action,
                "pid": os.getpid(),
                "startedAt": utc_now(),
                "startedAtEpoch": time.time(),
                "token": self.token,
                "workspace": str(self.workspace.root),
            }
            try:
                atomic_write(self.owner_path, json_bytes(owner))
            except Exception:
                shutil.rmtree(self.lock_dir, ignore_errors=True)
                raise
            self.owner = owner
            self.held = True
            return owner
        raise PangoError("Could not acquire the Pango hardware lock; retry after active jobs finish.")

    def release(self) -> bool:
        if not self.held:
            return False
        self.held = False
        owner = self._read_owner()
        if owner and owner.get("token") not in (None, self.token):
            return False
        try:
            self.owner_path.unlink(missing_ok=True)
            shutil.rmtree(self.lock_dir, ignore_errors=False)
            return True
        except OSError:
            return False


def tcl_braced(value: str, name: str) -> str:
    if not isinstance(value, str) or "\x00" in value or "\n" in value or "\r" in value:
        raise PangoError(f"{name} must be a single-line string")
    if "{" in value or "}" in value:
        raise PangoError(f"{name} cannot contain Tcl braces")
    return "{" + value.replace("\\", "/") + "}"


def is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


class Workspace:
    def __init__(self, root: str):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise PangoError("Workspace must be a directory")

    def path(self, value: str, *, must_exist: bool = False) -> Path:
        if not isinstance(value, str) or not value.strip():
            raise PangoError("Path must be a non-empty string")
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = candidate.resolve()
        if not is_relative_to(resolved, self.root):
            raise PangoError("Path must stay inside the configured workspace")
        if must_exist and not resolved.exists():
            raise PangoError(f"Path does not exist: {value}")
        return resolved

    def relative(self, path: Path) -> str:
        resolved = path.resolve()
        if not is_relative_to(resolved, self.root):
            raise PangoError("Path escaped the configured workspace")
        return resolved.relative_to(self.root).as_posix()


class PangoInstallation:
    def __init__(self, workspace: Workspace, explicit_root: str | None):
        self.workspace = workspace
        self.root = self._find_root(explicit_root)
        self.shell = self.root / "bin" / "pds_shell.exe" if self.root else None
        self.cfg_shell = self.root / "bin" / "cdt_cfg_shell.exe" if self.root else None
        self.dbg = self.root / "bin" / "cdt_dbg.exe" if self.root else None
        self.jtag_server = self.root / "bin" / "cdt_js.exe" if self.root else None
        self._version: str | None = None

    @staticmethod
    def _valid_root(path: Path) -> bool:
        return (path / "bin" / "pds_shell.exe").is_file()

    def _find_root(self, explicit_root: str | None) -> Path | None:
        candidates: list[Path] = []
        if explicit_root:
            value = Path(explicit_root).expanduser()
            if not value.is_absolute():
                value = self.workspace.root / value
            candidates.append(value)
        for name in ("XG_PANGO_PDS_ROOT", "PDS_HOME", "PANGO_PDS_HOME"):
            value = os.environ.get(name)
            if value:
                candidates.append(Path(value))
        executable = shutil.which("pds_shell.exe") or shutil.which("pds_shell")
        if executable:
            candidates.append(Path(executable).resolve().parent.parent)
        for drive in ("C", "D", "E", "F", "G", "H"):
            base = Path(f"{drive}:/Pango")
            candidates.extend(sorted(base.glob("PDS_*/PDS_*"), reverse=True))
            candidates.extend(sorted(base.glob("PDS_*"), reverse=True))
        seen: set[str] = set()
        for candidate in candidates:
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            key = str(resolved).lower()
            if key in seen:
                continue
            seen.add(key)
            if self._valid_root(resolved):
                return resolved
        return None

    @property
    def available(self) -> bool:
        return bool(self.root and self.shell and self.shell.is_file())

    def require(self) -> tuple[Path, Path]:
        if not self.available or self.root is None or self.shell is None:
            raise PangoError(
                "Pango Design Suite was not found. Pass --pds-root or set XG_PANGO_PDS_ROOT "
                "to the directory that contains bin/pds_shell.exe."
            )
        return self.root, self.shell

    def version(self) -> str | None:
        if self._version is not None:
            return self._version
        if not self.available or self.shell is None:
            return None
        try:
            completed = subprocess.run(
                [str(self.shell), "-version"],
                cwd=str(self.shell.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=20,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            lines = [line.strip() for line in decode_output(completed.stdout).splitlines() if line.strip()]
            self._version = lines[-1] if lines else "unknown"
        except (OSError, subprocess.SubprocessError):
            self._version = "unavailable"
        return self._version

    def license_detected(self) -> bool:
        if self.root is None:
            return False
        candidates = [
            self.root.parent.parent / "License" / "pds_node.lic",
            self.root / "pds_node.lic",
        ]
        for name in ("XG_PANGO_LICENSE", "PDS_LICENSE_FILE"):
            value = os.environ.get(name)
            if value:
                candidates.append(Path(value))
        for value in os.environ.get("LM_LICENSE_FILE", "").split(os.pathsep):
            if value and not value.lower().startswith("port@"):
                candidates.append(Path(value))
        return any(path.is_file() for path in candidates)

    def environment(self) -> dict[str, Any]:
        root = self.root.resolve() if self.root else None
        hardware_ready = bool(self.cfg_shell and self.cfg_shell.is_file())
        debug_ready = bool(self.dbg and self.dbg.is_file())
        return {
            "mcp": {
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
                "author": COMPANY_NAME,
                "license": LICENSE_ID,
            },
            "available": self.available,
            "pdsRoot": str(root) if root else None,
            "pdsShell": str(self.shell.resolve()) if self.shell else None,
            "version": self.version(),
            "licenseDetected": self.license_detected(),
            "supportedBuildActions": list(BUILD_ACTIONS),
            "hardwareProgrammingSupported": hardware_ready,
            "configurationShell": str(self.cfg_shell.resolve()) if self.cfg_shell else None,
            "fabricDebugger": str(self.dbg.resolve()) if self.dbg else None,
            "jtagServer": str(self.jtag_server.resolve()) if self.jtag_server else None,
            "hardwareLock": {
                "scope": "workspace",
                "crossProcess": True,
                "path": str(self.workspace.root / CONFIG_DIR / HARDWARE_LOCK_DIR),
                "staleRecovery": "dead-pid",
            },
            "supportedHardwareOperations": {
                "jtagScan": hardware_ready,
                "devicePropertyReadback": hardware_ready,
                "sramProgram": hardware_ready,
                "sramVerify": hardware_ready,
                "flashSpi": hardware_ready,
                "flashJtagIndirect": hardware_ready,
                "bitstreamConversion": hardware_ready,
                "debugCoreFla": debug_ready,
                "dvio": debug_ready,
                "jtagToAxi": debug_ready,
            },
            "hardwareExclusions": [
                "cfg_program_user_efuse (one-time programmable)",
                "cfg_efuse_lock (one-time lock)",
                "cfg_debug_operate modes 48/49 (JTAG disable)",
            ],
            "hardwareProgrammingNote": (
                "Hardware jobs run the official cdt_cfg_shell/cdt_dbg Tcl batch interfaces "
                "(Fabric Configuration User Guide V3.1 ch.4.4-4.6, Fabric Debugger User Guide "
                "V2.5 ch.6). Read-only JTAG scan and device readback were verified on a real "
                "PG2L100H board on 2026-12-29. Destructive operations (SRAM/Flash program, "
                "erase, reset) require explicit per-call approval. Flash cold-boot behavior "
                "must be observed by the user; DONE alone does not prove it."
            ),
        }


def validate_design_token(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise PangoError(f"{name} must be a non-empty string of at most 64 characters")
    if any(character in value for character in "\r\n{}\x00"):
        raise PangoError(f"{name} contains unsupported characters")
    return value.strip()


def validate_string_list(value: Any, name: str, *, maximum: int = 512) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > maximum:
        raise PangoError(f"{name} must be a list")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise PangoError(f"{name} entries must be non-empty strings")
        if "\x00" in item or "\n" in item or "\r" in item:
            raise PangoError(f"{name} entries must be single-line strings")
        result.append(item.strip())
    return result


def load_project_config(project_dir: Path) -> dict[str, Any]:
    path = project_dir / CONFIG_DIR / CONFIG_FILE
    if not path.is_file():
        raise PangoError(f"Managed Pango project config is missing: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PangoError("Managed Pango project config is unreadable") from error
    if not isinstance(value, dict) or value.get("schemaVersion") != 1:
        raise PangoError("Managed Pango project config has an unsupported schema")
    return value


def write_project_config(project_dir: Path, config: dict[str, Any]) -> Path:
    path = project_dir / CONFIG_DIR / CONFIG_FILE
    atomic_write(path, json_bytes(config))
    return path


def project_config_digest(config_path: Path) -> str:
    return sha256_bytes(config_path.read_bytes())


def resolve_workspace_items(workspace: Workspace, items: list[str], name: str, *, kind: str) -> list[Path]:
    paths: list[Path] = []
    seen: set[str] = set()
    for item in items:
        path = workspace.path(item, must_exist=True)
        if kind == "file" and not path.is_file():
            raise PangoError(f"{name} entry is not a file: {item}")
        if kind == "directory" and not path.is_dir():
            raise PangoError(f"{name} entry is not a directory: {item}")
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            paths.append(path)
    return paths


def create_project(workspace: Workspace, arguments: dict[str, Any]) -> dict[str, Any]:
    project_dir = workspace.path(arguments.get("projectDir", ""))
    name = arguments.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise PangoError("name must start with a letter or underscore and use letters, digits, '_' or '-'")
    top = arguments.get("topModule")
    if not isinstance(top, str) or not TOP_RE.fullmatch(top):
        raise PangoError("topModule is not a valid HDL module name")
    family = validate_design_token(arguments.get("family"), "family")
    device = validate_design_token(arguments.get("device"), "device")
    package = validate_design_token(arguments.get("package"), "package")
    speedgrade = validate_design_token(arguments.get("speedgrade"), "speedgrade")
    language = arguments.get("language", "auto")
    if language not in LANGUAGES:
        raise PangoError("language must be auto, verilog, systemverilog or vhdl")
    source_inputs = validate_string_list(arguments.get("sources"), "sources")
    if not source_inputs:
        raise PangoError("sources must contain at least one HDL file")
    constraint_inputs = validate_string_list(arguments.get("constraints"), "constraints")
    include_inputs = validate_string_list(arguments.get("includePaths"), "includePaths")
    fic_inputs = validate_string_list(arguments.get("fic"), "fic")
    sources = resolve_workspace_items(workspace, source_inputs, "sources", kind="file")
    constraints = resolve_workspace_items(workspace, constraint_inputs, "constraints", kind="file")
    includes = resolve_workspace_items(workspace, include_inputs, "includePaths", kind="directory")
    fics = resolve_workspace_items(workspace, fic_inputs, "fic", kind="file")
    for path in fics:
        if path.suffix.lower() != ".fic":
            raise PangoError(
                f"fic entry must be a .fic Fabric Debugger config file: {workspace.relative(path)}"
            )
    directives = arguments.get("compilerDirectives", "")
    if not isinstance(directives, str) or len(directives) > 2048:
        raise PangoError("compilerDirectives must be a string of at most 2048 characters")
    tcl_braced(directives, "compilerDirectives")
    config_path = project_dir / CONFIG_DIR / CONFIG_FILE
    pds_path = project_dir / f"{name}.pds"
    if config_path.exists() or pds_path.exists():
        raise PangoError("Project already has a managed config or PDS project; refusing to overwrite")
    project_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "schemaVersion": 1,
        "name": name,
        "part": {
            "family": family,
            "device": device,
            "package": package,
            "speedgrade": speedgrade,
        },
        "topModule": top,
        "language": language,
        "sources": [workspace.relative(path) for path in sources],
        "constraints": [workspace.relative(path) for path in constraints],
        "includePaths": [workspace.relative(path) for path in includes],
        "fic": [workspace.relative(path) for path in fics],
        "compilerDirectives": directives,
        "createdAt": utc_now(),
    }
    config_path = write_project_config(project_dir, config)
    setup = render_setup_tcl(workspace, project_dir, config)
    setup_path = project_dir / CONFIG_DIR / SETUP_FILE
    atomic_write(setup_path, setup.encode("utf-8"))
    return {
        "created": True,
        "projectDir": workspace.relative(project_dir),
        "name": name,
        "topModule": top,
        "part": config["part"],
        "sources": config["sources"],
        "constraints": config["constraints"],
        "fic": config["fic"],
        "config": workspace.relative(config_path),
        "setupScript": workspace.relative(setup_path),
        "next": "Call pango_build with this projectDir and action='compile' or action='all'.",
    }


def render_setup_tcl(workspace: Workspace, project_dir: Path, config: dict[str, Any]) -> str:
    part = config.get("part") or {}
    family = validate_design_token(part.get("family"), "family")
    device = validate_design_token(part.get("device"), "device")
    package = validate_design_token(part.get("package"), "package")
    speedgrade = validate_design_token(part.get("speedgrade"), "speedgrade")
    top = config.get("topModule")
    if not isinstance(top, str) or not TOP_RE.fullmatch(top):
        raise PangoError("Project topModule is invalid")
    sources = resolve_workspace_items(
        workspace, config.get("sources") or [], "sources", kind="file"
    )
    constraints = resolve_workspace_items(
        workspace, config.get("constraints") or [], "constraints", kind="file"
    )
    includes = resolve_workspace_items(
        workspace, config.get("includePaths") or [], "includePaths", kind="directory"
    )
    fics = resolve_workspace_items(
        workspace, config.get("fic") or [], "fic", kind="file"
    )
    for path in fics:
        if path.suffix.lower() != ".fic":
            raise PangoError(
                f"fic entry must be a .fic Fabric Debugger config file: {workspace.relative(path)}"
            )
    language = config.get("language", "auto")
    if language == "auto":
        suffixes = {path.suffix.lower() for path in sources}
        language = (
            "systemverilog"
            if suffixes & {".sv", ".svh"}
            else "vhdl"
            if suffixes & {".vhd", ".vhdl"}
            else "verilog"
        )
    lines = [
        "# Generated by Xg-Stellar Pango MCP. Edit project.json instead of this file.",
        (
            f"set_arch -family {tcl_braced(family, 'family')} "
            f"-device {tcl_braced(device, 'device')} "
            f"-speedgrade {tcl_braced(speedgrade, 'speedgrade')} "
            f"-package {tcl_braced(package, 'package')}"
        ),
    ]
    for path in sources:
        lines.append(f"add_design {tcl_braced(str(path), 'source path')}")
    for path in constraints:
        lines.append(f"add_constraint {tcl_braced(str(path), 'constraint path')}")
    for path in fics:
        lines.append(f"add_fic {tcl_braced(str(path), 'fic path')}")
    compile_line = f"compile -top_module {tcl_braced(top, 'topModule')}"
    if language == "systemverilog":
        compile_line += " -system_verilog"
    elif language == "vhdl":
        compile_line += " -vhdl_standard 2008"
    if includes:
        include_list = " ".join(tcl_braced(str(path), "include path") for path in includes)
        compile_line += f" -include_path [list {include_list}]"
    directives = config.get("compilerDirectives") or ""
    if directives:
        compile_line += f" -compiler_directives {tcl_braced(directives, 'compilerDirectives')}"
    lines.append(compile_line)
    return "\n".join(lines) + "\n"


def inspect_project(workspace: Workspace, arguments: dict[str, Any]) -> dict[str, Any]:
    requested = workspace.path(arguments.get("project", ""), must_exist=True)
    if requested.is_dir():
        project_dir = requested
        config = load_project_config(project_dir)
        name = config.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise PangoError("Managed project name is invalid")
        pds_path = project_dir / f"{name}.pds"
        result = {
            "kind": "managed",
            "projectDir": workspace.relative(project_dir),
            "name": config.get("name"),
            "topModule": config.get("topModule"),
            "part": config.get("part"),
            "language": config.get("language"),
            "sources": config.get("sources") or [],
            "constraints": config.get("constraints") or [],
            "fic": config.get("fic") or [],
            "config": workspace.relative(project_dir / CONFIG_DIR / CONFIG_FILE),
            "pdsFile": workspace.relative(pds_path) if pds_path.is_file() else None,
        }
    elif requested.suffix.lower() == ".pds" and requested.is_file():
        pds_path = requested
        project_dir = pds_path.parent
        text = pds_path.read_text(encoding="utf-8", errors="replace")

        def capture(pattern: str) -> str | None:
            match = re.search(pattern, text, re.S)
            return match.group(1).strip() if match else None

        source_block = capture(
            r"\(_widget wgt_my_design_src\s+(.*?)\s+\(_widget wgt_my_ips_src"
        ) or ""
        constraint_block = capture(
            r"\(_widget wgt_import_logic_con_file\s+(.*?)\s+\(_widget wgt_edit_user_cons"
        ) or ""
        result = {
            "kind": "native",
            "projectDir": workspace.relative(project_dir),
            "name": pds_path.stem,
            "pdsFile": workspace.relative(pds_path),
            "part": {
                "family": capture(r"\(_family\s+([^\)\s]+)"),
                "device": capture(r"\(_device\s+([^\)\s]+)"),
                "speedgrade": capture(r"\(_speedgrade\s+([^\)\s]+)"),
                "package": capture(r"\(_package\s+([^\)\s]+)"),
            },
            "topModule": capture(r"\(_option top_module\s+\(_string \"([^\"]+)\"\)"),
            "sources": re.findall(r'\(_file "([^"]+)"', source_block),
            "constraints": re.findall(r'\(_file "([^"]+)"', constraint_block),
        }
    else:
        raise PangoError("project must be a managed project directory or a .pds file")
    result["artifacts"] = artifact_summary(project_dir)
    return result


def artifact_summary(project_dir: Path, *, maximum: int = 80) -> list[dict[str, Any]]:
    extensions = {".bit", ".sbit", ".bin", ".rpt", ".summary", ".csv", ".vm", ".netlist"}
    artifacts: list[dict[str, Any]] = []
    if not project_dir.is_dir():
        return artifacts
    for path in project_dir.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in extensions:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        artifacts.append(
            {
                "path": path.relative_to(project_dir).as_posix(),
                "bytes": stat.st_size,
                "modifiedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_mtime)),
            }
        )
    artifacts.sort(key=lambda item: item["modifiedAt"], reverse=True)
    return artifacts[:maximum]


def read_tail(path: Path, lines: int = 60, maximum_bytes: int = 128 * 1024) -> str:
    if not path.is_file():
        return ""
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - maximum_bytes))
            text = decode_output(stream.read())
    except OSError:
        return ""
    selected = text.splitlines()[-max(1, min(int(lines), 400)) :]
    return "\n".join(selected)


class Job:
    def __init__(
        self,
        manager: "JobManager",
        job_id: str,
        project_dir: Path,
        pds_path: Path | None,
        action: str,
        steps: list[dict[str, Any]],
        timeout_seconds: int | None,
        applied_hash: tuple[Path, str] | None,
        details: dict[str, Any] | None = None,
    ):
        self.manager = manager
        self.id = job_id
        self.project_dir = project_dir
        self.pds_path = pds_path
        self.action = action
        self.steps = steps
        self.timeout_seconds = timeout_seconds
        self.applied_hash = applied_hash
        self.details = details
        self.status = "queued"
        self.current_step = -1
        self.exit_code: int | None = None
        self.started_at = utc_now()
        self.finished_at: str | None = None
        self.log_path = manager.jobs_dir / f"{job_id}.log"
        self.state_path = manager.jobs_dir / f"{job_id}.json"
        self.process: subprocess.Popen[bytes] | None = None
        self.cancel_event = threading.Event()
        self.finished_event = threading.Event()
        self.hardware_lease: HardwareLease | None = None
        self.hardware_baseline_processes: dict[str, set[int]] = {}
        self.cleanup: dict[str, Any] | None = None

    def snapshot(self, tail_lines: int = 60) -> dict[str, Any]:
        log_tail = read_tail(self.log_path, tail_lines)
        warnings: list[str] = []
        errors: list[str] = []
        for line in log_tail.splitlines():
            if re.match(r"^\s*W:\s+", line):
                warnings.append(line.strip())
            elif re.match(r"^\s*E:\s+", line) or "Failed to execute the script" in line:
                errors.append(line.strip())
        result = {
            "jobId": self.id,
            "status": self.status,
            "action": self.action,
            "projectDir": self.manager.workspace.relative(self.project_dir),
            "pdsFile": self.manager.workspace.relative(self.pds_path) if self.pds_path else None,
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
            "currentStep": self.current_step,
            "exitCode": self.exit_code,
            "steps": self.steps,
            "logPath": self.manager.workspace.relative(self.log_path),
            "warnings": warnings[-20:],
            "errors": errors[-20:],
            "logTail": log_tail,
            "artifacts": artifact_summary(self.project_dir),
        }
        if self.details is not None:
            result["details"] = self.details
        if self.cleanup is not None:
            result["cleanup"] = self.cleanup
        if self.action.startswith("hw_"):
            result["hardware"] = hw_summary(read_tail(self.log_path, 400, 256 * 1024))
            augment_fla_hardware(self.manager.workspace, result)
        return result

    def persist(self) -> None:
        atomic_write(
            self.state_path,
            json_bytes(
                {
                    "jobId": self.id,
                    "status": self.status,
                    "action": self.action,
                    "projectDir": str(self.project_dir),
                    "pdsFile": str(self.pds_path) if self.pds_path else None,
                    "startedAt": self.started_at,
                    "finishedAt": self.finished_at,
                    "currentStep": self.current_step,
                    "exitCode": self.exit_code,
                    "steps": self.steps,
                    "pid": self.process.pid if self.process else None,
                    "details": self.details,
                    "cleanup": self.cleanup,
                }
            ),
        )

    def cancel(self) -> bool:
        self.cancel_event.set()
        process = self.process
        if process and process.poll() is None:
            _terminate_process_tree(process.pid)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
            return True
        return False

    def run(self) -> None:
        self.status = "running"
        self.persist()
        started = time.monotonic()
        try:
            for index, step in enumerate(self.steps):
                if self.cancel_event.is_set():
                    self.status = "cancelled"
                    return
                self.current_step = index
                step["status"] = "running"
                step["startedAt"] = utc_now()
                self.persist()
                offset = self.log_path.stat().st_size if self.log_path.is_file() else 0
                with self.log_path.open("ab") as log:
                    log.write(
                        (
                            f"\n===== {utc_now()} step {index + 1}/{len(self.steps)}: "
                            f"{step['name']} =====\n"
                        ).encode("utf-8")
                    )
                    log.flush()
                    self.process = subprocess.Popen(
                        step["command"],
                        cwd=str(self.project_dir),
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        env={**os.environ, "PYTHONUTF8": "1"},
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    step["pid"] = self.process.pid
                    self.persist()
                    deadline = (
                        started + self.timeout_seconds if self.timeout_seconds else None
                    )
                    while self.process.poll() is None:
                        if self.cancel_event.is_set():
                            self.cancel()
                            step["status"] = "cancelled"
                            step["finishedAt"] = utc_now()
                            self.status = "cancelled"
                            return
                        if deadline is not None and time.monotonic() >= deadline:
                            _terminate_process_tree(self.process.pid)
                            try:
                                self.process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                try:
                                    self.process.kill()
                                except OSError:
                                    pass
                            step["status"] = "timeout"
                            step["finishedAt"] = utc_now()
                            self.exit_code = 124
                            self.status = "timeout"
                            return
                        time.sleep(0.2)
                    if self.cancel_event.is_set():
                        step["status"] = "cancelled"
                        step["finishedAt"] = utc_now()
                        self.status = "cancelled"
                        return
                    self.exit_code = self.process.returncode
                    step["exitCode"] = self.exit_code
                    step["finishedAt"] = utc_now()
                with self.log_path.open("rb") as log:
                    log.seek(offset)
                    segment = decode_output(log.read())
                fatal = bool(
                    re.search(r"(?m)^\s*E:\s+", segment)
                    or "Failed to execute the script" in segment
                    or re.search(r'(?m)^Process ".*" failed', segment)
                )
                if self.exit_code != 0 or fatal:
                    step["status"] = "failed"
                    self.status = "failed"
                    if index + 1 < len(self.steps) and self.steps[index + 1].get("runAlways"):
                        continue
                    return
                step["status"] = "passed"
                if step.get("applyConfigHash") and self.applied_hash:
                    applied_path, digest = self.applied_hash
                    atomic_write(applied_path, (digest + "\n").encode("ascii"))
            if self.status != "failed":
                self.status = "passed"
                self.exit_code = 0
        except FileNotFoundError as error:
            self.status = "failed"
            self.exit_code = 127
            if 0 <= self.current_step < len(self.steps):
                self.steps[self.current_step]["status"] = "failed"
                self.steps[self.current_step]["error"] = str(error)
        except Exception as error:  # Keep server alive and expose a precise failed job.
            self.status = "failed"
            self.exit_code = self.exit_code or 1
            if 0 <= self.current_step < len(self.steps):
                self.steps[self.current_step]["status"] = "failed"
                self.steps[self.current_step]["error"] = str(error)
        finally:
            if self.process and self.process.poll() is None:
                _terminate_process_tree(self.process.pid)
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if self.action.startswith("hw_"):
                try:
                    self.cleanup = cleanup_hardware_job(self)
                except Exception as error:
                    self.cleanup = {
                        "attempted": True,
                        "error": str(error),
                        "leaseReleased": False,
                    }
                if self.hardware_lease is not None:
                    self.cleanup["leaseReleased"] = self.hardware_lease.release()
            self.finished_at = utc_now()
            self.persist()
            self.finished_event.set()


class JobManager:
    def __init__(self, workspace: Workspace):
        self.workspace = workspace
        self.jobs_dir = workspace.root / CONFIG_DIR / JOBS_DIR
        self.jobs: dict[str, Job] = {}
        self.lock = threading.RLock()

    def active_for_project(self, project_dir: Path) -> Job | None:
        key = str(project_dir.resolve()).lower()
        with self.lock:
            for job in self.jobs.values():
                if (
                    job.status in {"queued", "running"}
                    and str(job.project_dir.resolve()).lower() == key
                ):
                    return job
        return None

    def start(self, job: Job) -> None:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        with self.lock:
            self.jobs[job.id] = job
        thread = threading.Thread(target=job.run, name=job.id, daemon=True)
        thread.start()

    def get(self, job_id: str, tail_lines: int = 60) -> dict[str, Any]:
        with self.lock:
            job = self.jobs.get(job_id)
            if job:
                return {**job.snapshot(tail_lines), "_event": job.finished_event}
        path = self.jobs_dir / f"{job_id}.json"
        if not path.is_file():
            raise PangoError(f"Unknown Pango job: {job_id}")
        stored = json.loads(path.read_text(encoding="utf-8"))
        project_dir = Path(stored.get("projectDir", self.workspace.root)).resolve()
        stored["projectDir"] = (
            self.workspace.relative(project_dir)
            if is_relative_to(project_dir, self.workspace.root)
            else str(project_dir)
        )
        if stored.get("pdsFile"):
            pds_file = Path(stored["pdsFile"]).resolve()
            stored["pdsFile"] = (
                self.workspace.relative(pds_file)
                if is_relative_to(pds_file, self.workspace.root)
                else str(pds_file)
            )
        stored["logTail"] = read_tail(self.jobs_dir / f"{job_id}.log", tail_lines)
        stored["artifacts"] = artifact_summary(project_dir)
        if str(stored.get("action", "")).startswith("hw_"):
            stored["hardware"] = hw_summary(
                read_tail(self.jobs_dir / f"{job_id}.log", 400, 256 * 1024)
            )
            augment_fla_hardware(self.workspace, stored)
        stored["_event"] = None
        return stored

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self.lock:
            job = self.jobs.get(job_id)
        if not job:
            raise PangoError("Only jobs started by this MCP process can be cancelled")
        cancelled = job.cancel()
        return {"jobId": job_id, "cancelRequested": True, "processTerminated": cancelled}

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.lock:
            values = list(self.jobs.values())
        if values:
            values.sort(key=lambda item: item.started_at, reverse=True)
            return [job.snapshot(8) for job in values[: max(1, min(limit, 100))]]
        stored: list[dict[str, Any]] = []
        for path in self.jobs_dir.glob("*.json"):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
                stored.append(item)
            except (OSError, ValueError):
                continue
        stored.sort(key=lambda item: item.get("startedAt", ""), reverse=True)
        return stored[: max(1, min(limit, 100))]


def action_steps(action: str) -> list[str]:
    if action not in BUILD_ACTIONS:
        raise PangoError("Unsupported Pango build action")
    return ["gen_bit_stream"] if action == "all" else [action]


def start_build(
    workspace: Workspace,
    installation: PangoInstallation,
    jobs: JobManager,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    pds_root, pds_shell = installation.require()
    action = arguments.get("action")
    if not isinstance(action, str):
        raise PangoError("action is required")
    targets = action_steps(action)
    timeout = arguments.get("timeoutSeconds")
    if timeout is not None and (type(timeout) is not int or not 1 <= timeout <= 86400):
        raise PangoError("timeoutSeconds must be an integer from 1 to 86400")
    wait_seconds = arguments.get("waitSeconds", 0)
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= 55:
        raise PangoError("waitSeconds must be an integer from 0 to 55")
    requested = workspace.path(arguments.get("project", ""), must_exist=True)
    steps: list[dict[str, Any]] = []
    applied_hash: tuple[Path, str] | None = None
    if requested.is_dir():
        project_dir = requested
        config = load_project_config(project_dir)
        config_path = project_dir / CONFIG_DIR / CONFIG_FILE
        name = config.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise PangoError("Managed project name is invalid")
        pds_path = project_dir / f"{name}.pds"
        setup_path = project_dir / CONFIG_DIR / SETUP_FILE
        rendered = render_setup_tcl(workspace, project_dir, config)
        atomic_write(setup_path, rendered.encode("utf-8"))
        digest = project_config_digest(config_path)
        applied = project_dir / CONFIG_DIR / APPLIED_HASH_FILE
        needs_bootstrap = (
            not pds_path.is_file()
            or not applied.is_file()
            or applied.read_text(encoding="ascii", errors="ignore").strip() != digest
        )
        if needs_bootstrap:
            steps.append(
                {
                    "name": "compile",
                    "mode": "bootstrap",
                    "command": [
                        str(pds_shell),
                        "-work_dir",
                        str(project_dir),
                        "-project_name",
                        name,
                        "-file",
                        str(setup_path),
                    ],
                    "status": "queued",
                    "applyConfigHash": True,
                }
            )
            applied_hash = (applied, digest)
            if action != "compile":
                for target in targets:
                    steps.append(
                        {
                            "name": target,
                            "mode": "incremental",
                            "command": [
                                str(pds_shell),
                                "-work_dir",
                                str(project_dir),
                                "-project",
                                str(pds_path),
                                "-run",
                                target,
                            ],
                            "status": "queued",
                        }
                    )
        else:
            for target in targets:
                steps.append(
                    {
                        "name": target,
                        "mode": "incremental",
                        "command": [
                            str(pds_shell),
                            "-work_dir",
                            str(project_dir),
                            "-project",
                            str(pds_path),
                            "-run",
                            target,
                        ],
                        "status": "queued",
                    }
                )
    elif requested.suffix.lower() == ".pds" and requested.is_file():
        project_dir = requested.parent
        pds_path = requested
        for target in targets:
            steps.append(
                {
                    "name": target,
                    "mode": "native",
                    "command": [
                        str(pds_shell),
                        "-work_dir",
                        str(project_dir),
                        "-project",
                        str(pds_path),
                        "-run",
                        target,
                    ],
                    "status": "queued",
                }
            )
    else:
        raise PangoError("project must be a managed project directory or a .pds file")
    active = jobs.active_for_project(project_dir)
    if active:
        raise PangoError(f"Project already has an active Pango job: {active.id}")
    job_id = "pango-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    job = Job(
        jobs,
        job_id,
        project_dir,
        pds_path,
        action,
        steps,
        timeout,
        applied_hash,
    )
    jobs.start(job)
    if wait_seconds:
        job.finished_event.wait(wait_seconds)
    snapshot = job.snapshot()
    snapshot["pdsRoot"] = str(pds_root)
    return snapshot


HW_JOBS_DIR = "hw-jobs"
HW_CONNECT = "cfg_connect -ip 127.0.0.1 -port 65420"
HW_DBG_CONNECT = "dbg_connect -ip 127.0.0.1 -port 65420"
CABLE_FREQUENCIES = (
    "15Mhz", "10Mhz", "7.5Mhz", "6Mhz", "5Mhz", "2Mhz", "1Mhz",
    "500Khz", "300Khz", "100Khz",
)
CFG_ALLOWED = frozenset({
    "cfg_help", "cfg_connect", "cfg_disconnect", "cfg_set_delay_time",
    "cfg_set_tcl_break", "cfg_set_cable_property", "cfg_scan_chain",
    "cfg_assign_file", "cfg_add_device", "cfg_remove_device",
    "cfg_remove_devices", "cfg_remove_all_devices", "cfg_program",
    "cfg_program_key_file", "cfg_readback", "cfg_verify",
    "cfg_read_device_property", "cfg_reset_fpga", "cfg_operate_ctl",
    "cfg_operate_eflash", "cfg_read_register", "cfg_write_register",
    "cfg_flash_scan_device", "cfg_flash_assign_file", "cfg_flash_program",
    "cfg_flash_erase", "cfg_flash_readback", "cfg_flash_verify",
    "cfg_flash_verify_checksum", "cfg_flash_remove_device",
    "cfg_flash_read_register", "cfg_flash_write_register",
    "cfg_jtag_flash_scan_device", "cfg_jtag_flash_assign_file",
    "cfg_jtag_flash_erase", "cfg_jtag_flash_program", "cfg_jtag_flash_verify",
    "cfg_jtag_flash_verify_checksum", "cfg_jtag_flash_readback",
    "cfg_gen_sfc", "cfg_gen_chain_file", "cfg_gen_multi_file",
    "cfg_svf_to_pef", "cfg_one_step_create_svf", "cfg_execute_svf",
    "cfg_create_chain_svf", "cfg_pef_to_svf", "cfg_switch_flatten_svf",
    "cfg_gen_backup_sfc", "cfg_gen_remote_backup_sfc", "cfg_modify_file",
    "cfg_load_dir", "cfg_write_all_tcl_file", "cfg_load_excite",
    "cfg_write_all_report_file", "cfg_write_auto_test",
})
DBG_ALLOWED = frozenset({
    "dbg_help", "dbg_connect", "dbg_disconnect", "dbg_scan_chain",
    "dbg_delay", "dbg_open_project", "dbg_save_project", "dbg_program",
    "dbg_import_fic", "dbg_read_user_code", "dbg_read_device_id",
    "dbg_read_status_register", "dbg_read_instruction_register",
    "dbg_fla_run", "dbg_fla_trig_immd", "dbg_fla_power_init", "dbg_fla_stop",
    "dbg_fla_get_bus", "dbg_fla_add_bus", "dbg_fla_del_channel",
    "dbg_fla_reverse_bus", "dbg_fla_set_bus_radix", "dbg_fla_add_to_bus",
    "dbg_fla_set_capture", "dbg_fla_export_wf_data", "dbg_fla_set_trig_unit",
    "dbg_fla_set_trig_cond", "dbg_fla_set_stor_cond",
    "dbg_dvio_set_output", "dbg_dvio_commit_output", "dbg_dvio_reset_output",
    "dbg_dvio_refresh_input", "dbg_dvio_refresh_output", "dbg_dvio_refresh",
    "dbg_dvio_print", "dbg_adc_read_reg", "dbg_adc_write_reg",
    "dbg_hsst_read_reg", "dbg_hsst_write_reg", "dbg_axi_create_txn",
    "dbg_axi_run_txn", "dbg_axi_del_txn", "dbg_axi_reset", "dbg_axi_get_txn",
    "clean",
})
HW_DESTRUCTIVE = frozenset({
    "cfg_program", "cfg_program_key_file", "cfg_reset_fpga", "cfg_operate_ctl",
    "cfg_operate_eflash", "cfg_write_register", "cfg_flash_program",
    "cfg_flash_erase", "cfg_flash_write_register", "cfg_jtag_flash_program",
    "cfg_jtag_flash_erase", "cfg_execute_svf", "cfg_load_excite",
    "dbg_program", "dbg_import_fic", "dbg_dvio_set_output",
    "dbg_dvio_commit_output", "dbg_dvio_reset_output", "dbg_adc_write_reg",
    "dbg_hsst_write_reg", "dbg_axi_run_txn",
})


def hw_device_index(value: Any, name: str = "deviceIndex", default: int = 0) -> int:
    if value is None:
        return default
    if type(value) is not int or not 0 <= value <= 31:
        raise PangoError(f"{name} must be an integer from 0 to 31")
    return value


def hw_timeout(arguments: dict[str, Any], default: int) -> tuple[int, int]:
    timeout = arguments.get("timeoutSeconds", default)
    if type(timeout) is not int or not 1 <= timeout <= 86400:
        raise PangoError("timeoutSeconds must be an integer from 1 to 86400")
    wait_seconds = arguments.get("waitSeconds", 0)
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= 55:
        raise PangoError("waitSeconds must be an integer from 0 to 55")
    return timeout, wait_seconds


def hw_cable_frequency(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PangoError("cableFrequency must be a string")
    normalized = value.strip().lower()
    for allowed in CABLE_FREQUENCIES:
        if normalized == allowed.lower():
            return allowed
    raise PangoError(
        "cableFrequency must be one of: " + ", ".join(CABLE_FREQUENCIES)
    )


def jtag_server_port_open(port: int = 65420) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def reset_jtag_server(cfg_shell: Path, hw_dir: Path) -> None:
    """Gracefully retire a lingering JtagServer so the job starts a fresh one.

    A server left over from a previous job may still hold the port while it
    shuts down; connecting to it mid-teardown yields an empty JTAG scan.
    """
    if not jtag_server_port_open():
        return
    reset_path = hw_dir / "server-reset.tcl"
    atomic_write(
        reset_path,
        "\n".join([HW_CONNECT, "cfg_disconnect", "cfg_close"]).encode("utf-8"),
    )
    try:
        subprocess.run(
            [str(cfg_shell), "-file", str(reset_path), "-work_dir", str(hw_dir)],
            cwd=str(hw_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=90,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        pass
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if not jtag_server_port_open():
            return
        time.sleep(0.5)
    raise PangoError(
        "JtagServer port 65420 is still occupied by another client; "
        "close other Pango hardware tools and retry"
    )


def ensure_hw_idle(jobs: JobManager) -> None:
    with jobs.lock:
        for job in jobs.jobs.values():
            if job.action.startswith("hw_") and job.status in {"queued", "running"}:
                raise PangoError(
                    f"Another hardware job is active ({job.id}); the JTAG cable is "
                    "exclusive. Wait for it or cancel it first."
                )
    if os.name == "nt":
        for image in ("cdt_dbg.exe", "cdt_cfg.exe"):
            try:
                completed = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if image.lower() in decode_output(completed.stdout).lower():
                raise PangoError(
                    f"{image} (Pango GUI) is running and may hold the JTAG cable. "
                    "Close the Fabric Debugger/Configuration GUI before hardware jobs."
                )


def validate_hw_script(text: Any) -> tuple[str, list[str]]:
    if not isinstance(text, str) or not text.strip():
        raise PangoError("script must be a non-empty string")
    if len(text) > 8000:
        raise PangoError("script must be at most 8000 characters")
    lines: list[str] = []
    backend: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if len(lines) >= 200:
            raise PangoError("script must contain at most 200 commands")
        if any(character in line for character in "$[];\\\x00"):
            raise PangoError(
                "script lines must not contain $, [, ], ; or backslash; "
                "brace-quoted paths are allowed"
            )
        if line.count("{") != line.count("}"):
            raise PangoError("script line has unbalanced Tcl braces")
        command = line.split()[0]
        if command in CFG_ALLOWED:
            line_backend = "cfg"
        elif command in DBG_ALLOWED:
            line_backend = "dbg"
        else:
            raise PangoError(
                f"Command not in the official whitelist: {command}. "
                "Excluded: cfg_close/dbg_close (auto-appended), source, "
                "cfg_program_user_efuse, cfg_efuse_lock, cfg_debug_operate."
            )
        if backend is None:
            backend = line_backend
        elif backend != line_backend:
            raise PangoError(
                "script must use either cfg_* or dbg_* commands, not both; "
                "submit separate jobs"
            )
        lines.append(line)
    if not lines or backend is None:
        raise PangoError("script contains no commands")
    return backend, lines


def _fla_log_reports(text: str) -> list[dict[str, Any]]:
    """Group lines printed between 'Executing : dbg_fla_*' and 'successfully.'."""
    reports: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw in text.splitlines():
        stripped = raw.strip()
        match = re.match(r"^Executing : (dbg_fla_\S+)(.*)$", stripped)
        if match:
            command = match.group(1)
            rest = match.group(2).strip()
            if rest == "successfully." or rest.endswith(" successfully."):
                if current is not None and current["command"] == command:
                    reports.append(current)
                current = None
                continue
            if current is not None:
                reports.append(current)
            fla_match = re.search(r"-fla\s+(\d+)", rest)
            current = {
                "command": command,
                "arguments": rest,
                "fla": int(fla_match.group(1)) if fla_match else None,
                "output": [],
            }
            continue
        if current is not None and stripped:
            current["output"].append(stripped)
    if current is not None:
        reports.append(current)
    return reports


def _parse_fla_buses(reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Parse the JSON bus listing printed by dbg_fla_get_bus."""
    buses: list[dict[str, Any]] = []
    for report in reports:
        if report.get("command") != "dbg_fla_get_bus":
            continue
        text = "\n".join(report.get("output", []))
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            continue
        entries = payload if isinstance(payload, list) else [payload]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            nets = entry.get("nets")
            if not isinstance(name, str) or not isinstance(nets, list):
                continue
            parsed_nets = [
                {"idx": net.get("idx"), "name": net.get("name")}
                for net in nets
                if isinstance(net, dict) and isinstance(net.get("name"), str)
            ]
            buses.append({"fla": report.get("fla"), "name": name, "nets": parsed_nets})
    return buses


def hw_summary(text: str) -> dict[str, Any]:
    succeeded = re.findall(r"Executing : (\S+)[^\n]*? successfully\.", text)
    errors = [
        line.strip()
        for line in text.splitlines()
        if re.match(r"^\s*E:\s+", line) or "exec unsuccessfully" in line
    ]
    devices: list[str] = []
    done_bit: int | None = None
    scan_section = re.search(
        r"Executing : cfg_scan_chain\n(.*?)COMMAND\[Open config cable\]", text, re.S
    )
    if scan_section:
        for line in scan_section.group(1).splitlines():
            line = line.strip()
            match = re.search(r"done bit\): (\d+)", line)
            if match:
                done_bit = int(match.group(1))
            elif line and not line.startswith(("Executing", "COMMAND", "I:", "E:", "W:")):
                devices.append(line)
    id_match = re.search(r"The ID value is: (0x[0-9A-Fa-f]+)", text)
    if not id_match:
        id_match = re.search(r"IDCODE for device \d+\s*:\s*(0x[0-9A-Fa-f]+)", text)
    status_match = re.search(r"Status Register: (0x[0-9A-Fa-f]+)", text)
    status_register = status_match.group(1) if status_match else None
    if status_register is None:
        binary_status = re.search(
            r"config status for device \d+\s*:\s*([01]{32})", text
        )
        if binary_status:
            status_register = f"0x{int(binary_status.group(1), 2):08x}"
    reports = _fla_log_reports(text)
    succeeded_set = set(succeeded)
    capture_commands = {"dbg_fla_run", "dbg_fla_trig_immd"} & succeeded_set
    export_succeeded = "dbg_fla_export_wf_data" in succeeded_set
    waiting_for_trigger = "Waiting for trigger" in text
    trigger_successful = bool(
        re.search(r"\bCore\s+\d+\s+trigger successful\b", text)
    )
    fla = {
        "scanSucceeded": "dbg_scan_chain" in succeeded_set,
        "importFicSucceeded": "dbg_import_fic" in succeeded_set,
        "captureCommand": sorted(capture_commands)[0] if capture_commands else None,
        "captureCommandSucceeded": bool(capture_commands),
        "triggerSuccessful": trigger_successful,
        "exportCommandSucceeded": export_succeeded,
        "waitingForTrigger": waiting_for_trigger,
        "reports": reports,
        "buses": _parse_fla_buses(reports),
        "busReports": [
            item for item in reports if item["command"] == "dbg_fla_get_bus"
        ],
        "triggerUnitReports": [
            item for item in reports if item["command"] == "dbg_fla_set_trig_unit"
        ],
        "errors": errors[-10:],
    }
    return {
        "commandsSucceeded": succeeded,
        "errors": errors[-20:],
        "devices": devices,
        "doneBit": done_bit,
        "deviceId": id_match.group(1) if id_match else None,
        "statusRegister": status_register,
        "programSucceeded": "cfg_program" in succeeded,
        "verifySucceeded": "cfg_verify" in succeeded,
        "flashProgramSucceeded": bool(
            {"cfg_flash_program", "cfg_jtag_flash_program"} & succeeded_set
        ),
        "flashVerifySucceeded": bool(
            {"cfg_flash_verify", "cfg_jtag_flash_verify"} & succeeded_set
        ),
        "flashEraseSucceeded": bool(
            {"cfg_flash_erase", "cfg_jtag_flash_erase"} & succeeded_set
        ),
        "fla": fla,
    }


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok) and code.value == 259
    finally:
        kernel32.CloseHandle(handle)


def _terminate_process_tree(pid: int, timeout: int = 15) -> bool:
    if not _pid_alive(pid):
        return False
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def _image_pids(image: str) -> set[int]:
    if os.name != "nt":
        return set()
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    found: set[int] = set()
    for line in decode_output(completed.stdout).splitlines():
        if image.lower() not in line.lower():
            continue
        fields = [part.strip().strip('"') for part in line.split('","')]
        if len(fields) >= 2 and fields[1].isdigit():
            found.add(int(fields[1]))
    return found


def snapshot_hardware_processes() -> dict[str, set[int]]:
    return {image: _image_pids(image) for image in HARDWARE_PROCESS_IMAGES}


def _wait_jtag_server_closed(seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if not jtag_server_port_open():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def cleanup_hardware_job(job: "Job") -> dict[str, Any]:
    attempted = job.status != "passed"
    killed: list[dict[str, Any]] = []
    if attempted:
        protected = set()
        for ids in job.hardware_baseline_processes.values():
            protected.update(ids)
        candidates: list[tuple[int, str]] = []
        if job.process is not None and job.process.poll() is None:
            candidates.append((job.process.pid, "job-process"))
        for step in job.steps:
            pid = step.get("pid")
            if isinstance(pid, int) and pid not in protected:
                candidates.append((pid, "step"))
        for image in HARDWARE_PROCESS_IMAGES:
            baseline = job.hardware_baseline_processes.get(image, set())
            for pid in sorted(_image_pids(image) - baseline):
                candidates.append((pid, image))
        seen: set[int] = set()
        for pid, source in candidates:
            if pid in seen or pid in protected or not _pid_alive(pid):
                continue
            seen.add(pid)
            if _terminate_process_tree(pid):
                killed.append({"pid": pid, "source": source})
    port_released = _wait_jtag_server_closed(0.0 if not attempted else 10.0)
    return {
        "attempted": attempted,
        "killed": killed,
        "portReleased": port_released,
    }


def _watch_dbg_job(job: "Job", timeout: int) -> None:
    """Dismiss the official JTAG Chain scan dialog and reap a stuck cdt_dbg.

    cdt_dbg batch mode shows a modal scan-result dialog; the watcher confirms
    it via UI Automation so the documented Tcl flow proceeds. Hardware evidence
    still comes from the tool logs, not from the dialog automation.
    """
    watcher: subprocess.Popen[bytes] | None = None
    script = Path(__file__).resolve().parent / "jtag_dialog_watcher.ps1"
    if os.name == "nt" and script.is_file():
        try:
            watcher = subprocess.Popen(
                [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(script), str(timeout + 60),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            watcher = None

    def supervise() -> None:
        job.finished_event.wait()
        if watcher is not None and watcher.poll() is None:
            try:
                watcher.terminate()
                watcher.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                try:
                    watcher.kill()
                except OSError:
                    pass

    threading.Thread(target=supervise, daemon=True, name=f"watch-{job.id}").start()


def start_hw_job(
    workspace: Workspace,
    installation: PangoInstallation,
    jobs: JobManager,
    action: str,
    script_lines: list[str],
    timeout: int,
    wait_seconds: int,
    *,
    dbg_script: list[str] | None = None,
    details: dict[str, Any] | None = None,
    cable_frequency: str | None = None,
) -> dict[str, Any]:
    installation.require()
    if not installation.cfg_shell or not installation.cfg_shell.is_file():
        raise PangoError("cdt_cfg_shell.exe was not found in the PDS bin directory")
    if dbg_script is not None and (not installation.dbg or not installation.dbg.is_file()):
        raise PangoError("cdt_dbg.exe was not found in the PDS bin directory")
    ensure_hw_idle(jobs)
    job_id = "pango-hw-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    hw_dir = workspace.root / CONFIG_DIR / HW_JOBS_DIR / job_id
    lease = HardwareLease(workspace, job_id, action)
    lease.acquire()
    job_started = False
    try:
        hw_dir.mkdir(parents=True, exist_ok=False)
        reset_jtag_server(installation.cfg_shell, hw_dir)
        baseline_processes = snapshot_hardware_processes()
        steps: list[dict[str, Any]] = []
        if dbg_script is not None:
            warmup_path = hw_dir / "warmup.tcl"
            warmup_lines = [HW_CONNECT]
            if cable_frequency:
                warmup_lines.append(
                    f"cfg_set_cable_property -index 0 -freq {cable_frequency}"
                )
            warmup_lines.extend(["cfg_scan_chain", "cfg_close"])
            atomic_write(
                warmup_path,
                "\n".join(warmup_lines).encode("utf-8"),
            )
            steps.append(
                {
                    "name": "cfg-warmup",
                    "mode": "hardware",
                    "command": [
                        str(installation.cfg_shell),
                        "-file", str(warmup_path),
                        "-work_dir", str(hw_dir),
                    ],
                    "status": "queued",
                }
            )
            script_path = hw_dir / "debug.tcl"
            atomic_write(script_path, ("\n".join(dbg_script) + "\n").encode("utf-8"))
            steps.append(
                {
                    "name": action,
                    "mode": "hardware",
                    "command": [str(installation.dbg), "-file", str(script_path)],
                    "status": "queued",
                }
            )
            cleanup_path = hw_dir / "cleanup.tcl"
            atomic_write(
                cleanup_path,
                "\n".join([HW_CONNECT, "cfg_disconnect", "cfg_close"]).encode("utf-8"),
            )
            steps.append(
                {
                    "name": "cfg-cleanup",
                    "mode": "hardware",
                    "command": [
                        str(installation.cfg_shell),
                        "-file", str(cleanup_path),
                        "-work_dir", str(hw_dir),
                    ],
                    "status": "queued",
                    "runAlways": True,
                }
            )
        else:
            script_path = hw_dir / "script.tcl"
            atomic_write(script_path, ("\n".join(script_lines) + "\n").encode("utf-8"))
            steps.append(
                {
                    "name": action,
                    "mode": "hardware",
                    "command": [
                        str(installation.cfg_shell),
                        "-file", str(script_path),
                        "-work_dir", str(hw_dir),
                    ],
                    "status": "queued",
                }
            )
        job = Job(jobs, job_id, hw_dir, None, action, steps, timeout, None, details)
        job.hardware_lease = lease
        job.hardware_baseline_processes = baseline_processes
        jobs.start(job)
        job_started = True
    except Exception:
        if not job_started:
            lease.release()
        raise
    if dbg_script is not None:
        _watch_dbg_job(job, timeout)
    if wait_seconds:
        job.finished_event.wait(wait_seconds)
    snapshot = job.snapshot()
    snapshot["scriptPath"] = workspace.relative(script_path)
    return snapshot


def hw_scan(
    workspace: Workspace,
    installation: PangoInstallation,
    jobs: JobManager,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    index = hw_device_index(arguments.get("deviceIndex"))
    frequency = hw_cable_frequency(arguments.get("cableFrequency"))
    timeout, wait_seconds = hw_timeout(arguments, 300)
    lines = [HW_CONNECT]
    if frequency:
        lines.append(f"cfg_set_cable_property -index 0 -freq {frequency}")
    lines.extend(
        [
            "cfg_scan_chain",
            f"cfg_read_device_property -mode 0 -device_index {index}",
            f"cfg_read_device_property -mode 2 -device_index {index}",
            f"cfg_read_device_property -mode 3 -device_index {index}",
            "cfg_disconnect",
            "cfg_close",
        ]
    )
    return start_hw_job(
        workspace, installation, jobs, "hw_scan", lines, timeout, wait_seconds
    )


def hw_program(
    workspace: Workspace,
    installation: PangoInstallation,
    jobs: JobManager,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    bitstream = workspace.path(arguments.get("bitstream", ""), must_exist=True)
    if not bitstream.is_file() or bitstream.suffix.lower() != ".sbit":
        raise PangoError("bitstream must be an existing .sbit file inside the workspace")
    index = hw_device_index(arguments.get("deviceIndex"))
    verify = arguments.get("verify", True)
    if type(verify) is not bool:
        raise PangoError("verify must be a boolean")
    frequency = hw_cable_frequency(arguments.get("cableFrequency"))
    timeout, wait_seconds = hw_timeout(arguments, 600)
    lines = [HW_CONNECT]
    if frequency:
        lines.append(f"cfg_set_cable_property -index 0 -freq {frequency}")
    lines.extend(
        [
            f"cfg_add_device -file {tcl_braced(str(bitstream), 'bitstream')}",
            f"cfg_program -device_index {index}",
        ]
    )
    if verify:
        lines.append(f"cfg_verify -device_index {index}")
    lines.extend(
        [
            f"cfg_read_device_property -mode 3 -device_index {index}",
            "cfg_disconnect",
            "cfg_close",
        ]
    )
    return start_hw_job(
        workspace, installation, jobs, "hw_program", lines, timeout, wait_seconds
    )


def hw_flash(
    workspace: Workspace,
    installation: PangoInstallation,
    jobs: JobManager,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    operation = arguments.get("operation")
    if operation not in {"scan", "program", "erase", "verify", "verify_checksum", "readback"}:
        raise PangoError(
            "operation must be scan, program, erase, verify, verify_checksum or readback"
        )
    interface = arguments.get("interface", "jtag")
    if interface not in {"jtag", "spi"}:
        raise PangoError("interface must be jtag or spi")
    frequency = hw_cable_frequency(arguments.get("cableFrequency"))
    index = hw_device_index(arguments.get("deviceIndex"))
    erase_mode = arguments.get("eraseMode", 0)
    if type(erase_mode) is not int or not 0 <= erase_mode <= 4:
        raise PangoError("eraseMode must be an integer from 0 to 4")
    program_mode = arguments.get("programMode", 0)
    if type(program_mode) is not int or not 0 <= program_mode <= 2:
        raise PangoError("programMode must be an integer from 0 to 2")
    timeout, wait_seconds = hw_timeout(arguments, 1800)
    file_value = arguments.get("file")
    lines = [HW_CONNECT]
    if frequency:
        lines.append(f"cfg_set_cable_property -index 0 -freq {frequency}")
    lines.append("cfg_scan_chain")
    suffix = f" -device_index {index}" if interface == "jtag" else ""
    prefix = "cfg_jtag_flash" if interface == "jtag" else "cfg_flash"
    if operation == "scan":
        lines.append(f"{prefix}_scan_device{suffix}")
    elif operation == "program":
        if not isinstance(file_value, str) or not file_value:
            raise PangoError("file is required for flash program (.sfc or .sbit)")
        source = workspace.path(file_value, must_exist=True)
        if not source.is_file() or source.suffix.lower() not in {".sfc", ".sbit"}:
            raise PangoError("file must be an existing .sfc or .sbit inside the workspace")
        if source.suffix.lower() == ".sbit":
            hw_dir = workspace.root / CONFIG_DIR / HW_JOBS_DIR
            hw_dir.mkdir(parents=True, exist_ok=True)
            sfc = hw_dir / f"convert-{uuid.uuid4().hex[:8]}.sfc"
            lines.append(
                f"cfg_gen_sfc -sbit {tcl_braced(str(source), 'file')} "
                f"-sfc {tcl_braced(str(sfc), 'sfc output')}"
            )
            assign = sfc
        else:
            assign = source
        lines.append(f"{prefix}_assign_file -file {tcl_braced(str(assign), 'file')}{suffix}")
        mode_option = f" -flash_program_mode {program_mode}" if interface == "spi" else ""
        lines.append(f"{prefix}_program{suffix}{mode_option}")
        lines.append(f"{prefix}_verify{suffix}")
    elif operation == "erase":
        if interface == "spi":
            lines.append(f"cfg_flash_erase -mode {erase_mode}")
        else:
            lines.append(f"cfg_jtag_flash_erase{suffix}")
    elif operation == "verify":
        lines.append(f"{prefix}_verify{suffix}")
    elif operation == "verify_checksum":
        lines.append(f"{prefix}_verify_checksum{suffix}")
    elif operation == "readback":
        if not isinstance(file_value, str) or not file_value:
            raise PangoError("file is required for flash readback (output path)")
        output = workspace.path(file_value)
        if output.exists():
            raise PangoError("readback output file already exists; refusing to overwrite")
        output.parent.mkdir(parents=True, exist_ok=True)
        lines.append(f"{prefix}_readback -file {tcl_braced(str(output), 'file')}{suffix}")
    lines.extend(["cfg_disconnect", "cfg_close"])
    return start_hw_job(
        workspace, installation, jobs, "hw_flash", lines, timeout, wait_seconds
    )


def hw_execute(
    workspace: Workspace,
    installation: PangoInstallation,
    jobs: JobManager,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    backend, lines = validate_hw_script(arguments.get("script"))
    frequency = hw_cable_frequency(arguments.get("cableFrequency"))
    timeout, wait_seconds = hw_timeout(arguments, 600)
    if backend == "cfg":
        if lines[0] != HW_CONNECT and not lines[0].startswith("cfg_connect"):
            lines.insert(0, HW_CONNECT)
        if frequency and not any(
            line.startswith("cfg_set_cable_property") for line in lines
        ):
            lines.insert(1, f"cfg_set_cable_property -index 0 -freq {frequency}")
        if not any(line.startswith("cfg_disconnect") for line in lines):
            lines.append("cfg_disconnect")
        lines.append("cfg_close")
        return start_hw_job(
            workspace, installation, jobs, "hw_execute", lines, timeout, wait_seconds
        )
    if not lines[0].startswith("dbg_connect"):
        lines.insert(0, HW_DBG_CONNECT)
    lines.append("dbg_close")
    return start_hw_job(
        workspace, installation, jobs, "hw_execute", [], timeout, wait_seconds,
        dbg_script=lines,
        cable_frequency=frequency,
    )


FLA_FORMATS = ("txt", "ascii", "vcd")
FLA_RADIXES = {"Binary": 0, "Octal": 1, "Hex": 2, "Unsigned Decimal": 3}
FLA_BUS_RADIXES = ("Binary", "Octal", "Hex", "Unsigned Decimal", "Signed Decimal")
FLA_FUNCTIONS = {
    "==": 0,
    "<>": 1,
    ">": 2,
    ">=": 3,
    "<": 4,
    "<=": 5,
    "In Range": 6,
    "Out of Range": 7,
}
FLA_COUNTER_TYPES = {
    "Counter Disable": 0,
    "Occurring in exactly": 1,
    "Occurring in at least": 2,
    "Lasting for at least": 3,
}
FLA_EXPORT_SUBDIR = "fla"
FLA_BOOLEAN_CONDITION_RE = re.compile(
    r"^(?:!\()?!?TU[0-9]{1,2}(?: (?:&&|\|\|) !?TU[0-9]{1,2}){0,15}\)?$"
)
FLA_SEQUENCE_CONDITION_RE = re.compile(
    r"^(?:CONT\()?!?TU[0-9]{1,2}(?:->!?TU[0-9]{1,2}){0,15}\)?$"
)


def _fic_int(value: str, key: str) -> int:
    try:
        return int(value.strip(), 10)
    except ValueError as error:
        raise PangoError(f"FIC value for {key} is not an integer") from error


def _fic_bool(value: str, key: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    raise PangoError(f"FIC value for {key} is not a boolean")


def tcl_token(value: str, name: str, *, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise PangoError(
            f"{name} must be a non-empty string of at most {maximum} characters"
        )
    if any(character in value for character in "\r\n\t\x00{}"):
        raise PangoError(f"{name} contains unsupported characters")
    if "\\" in value:
        raise PangoError(f"{name} cannot contain backslashes")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise PangoError(f"{name} contains control characters")
    return "{" + value + "}"


def _fla_name(value: Any, name: str, *, maximum: int = 128) -> str:
    if not isinstance(value, str):
        raise PangoError(f"{name} must be a string")
    stripped = value.strip()
    if not stripped:
        raise PangoError(f"{name} must be a non-empty string")
    if " " in stripped:
        raise PangoError(f"{name} must not contain spaces")
    tcl_token(stripped, name, maximum=maximum)
    return stripped


def parse_fic(workspace: Workspace, fic_input: Any) -> dict[str, Any]:
    """Parse a Fabric Core Inserter project file without touching hardware."""
    if not isinstance(fic_input, str) or not fic_input.strip():
        raise PangoError("fic must be a workspace path to a .fic file")
    path = workspace.path(fic_input, must_exist=True)
    if not path.is_file() or path.suffix.lower() != ".fic":
        raise PangoError("fic must be an existing .fic file inside the workspace")
    try:
        text = path.read_text(encoding="utf-8", errors="replace").replace("\ufeff", "")
    except OSError as error:
        raise PangoError("fic file is unreadable") from error
    device: dict[str, str] = {}
    dimension = 0
    raw_units: dict[int, dict[str, Any]] = {}

    def unit_at(index: int) -> dict[str, Any]:
        unit = raw_units.get(index)
        if unit is None:
            unit = {"fields": {}, "ports": {}, "busInserters": []}
            raw_units[index] = unit
        return unit

    def port_at(unit: dict[str, Any], port_index: int) -> dict[str, Any]:
        port = unit["ports"].get(port_index)
        if port is None:
            port = {"fields": {}, "channels": {}, "busRanges": []}
            unit["ports"][port_index] = port
        return port

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key == "Project.unit.dimension":
            dimension = _fic_int(value, key)
            continue
        if key.startswith("Project.device."):
            device[key[len("Project.device."):]] = value
            continue
        match = re.match(r"^Project\.unit<(\d+)>\.(.+)$", key)
        if not match:
            continue
        unit = unit_at(int(match.group(1)))
        rest = match.group(2)
        port_match = re.match(r"^triggerChannel<(\d+)><(\d+)>$", rest)
        if port_match:
            port_at(unit, int(port_match.group(1)))["channels"][
                int(port_match.group(2))
            ] = value
            continue
        bus_match = re.match(r"^triggerBus<(\d+)><(\d+)><(\d+)>$", rest)
        if bus_match:
            port_at(unit, int(bus_match.group(1)))["busRanges"].append(
                {
                    "start": int(bus_match.group(2)),
                    "end": int(bus_match.group(3)),
                    "name": value,
                }
            )
            continue
        inserter_match = re.match(r"^busInserter<(\d+)><([0-9/]+)>$", rest)
        if inserter_match:
            unit["busInserters"].append(
                {
                    "name": value,
                    "channels": [
                        int(item)
                        for item in inserter_match.group(2).split("/")
                        if item != ""
                    ],
                }
            )
            continue
        port_field = re.match(
            r"^(triggerMatchCount|triggerMatchCountWidth|triggerMatchType|"
            r"triggerPortIsData|triggerPortWidth)<(\d+)>$",
            rest,
        )
        if port_field:
            port_at(unit, int(port_field.group(2)))["fields"][
                port_field.group(1)
            ] = value
            continue
        unit["fields"][rest] = value

    if not raw_units:
        raise PangoError("fic does not define any Pango debug core unit")
    expected = dimension if dimension > 0 else max(raw_units) + 1
    if any(index >= expected for index in raw_units):
        raise PangoError(
            f"fic unit definitions exceed unit dimension {expected}: "
            f"{sorted(raw_units)}"
        )
    if len(raw_units) != expected:
        raise PangoError(
            f"fic unit definitions are incomplete (dimension={expected}, "
            f"defined={len(raw_units)})"
        )

    units: list[dict[str, Any]] = []
    for index in sorted(raw_units):
        raw_unit = raw_units[index]
        fields = raw_unit["fields"]

        def unit_field(name: str, kind: str, default: Any = None) -> Any:
            if name not in fields:
                return default
            if kind == "int":
                return _fic_int(fields[name], name)
            if kind == "bool":
                return _fic_bool(fields[name], name)
            return fields[name]

        port_count = unit_field("triggerPortCount", "int", None)
        if port_count is None:
            port_count = max(raw_unit["ports"]) + 1 if raw_unit["ports"] else 0
        if port_count <= 0:
            raise PangoError(f"fic unit <{index}> has no trigger ports")
        ports_out: list[dict[str, Any]] = []
        all_channels: list[str] = []
        bus_defs: dict[str, list[str]] = {}
        trigger_units: list[dict[str, Any]] = []
        for p in range(port_count):
            raw_port = raw_unit["ports"].get(p)
            if raw_port is None:
                raise PangoError(f"fic unit <{index}> port {p} is missing")
            pfields = raw_port["fields"]

            def port_field(name: str, kind: str, default: Any = None) -> Any:
                if name not in pfields:
                    return default
                if kind == "int":
                    return _fic_int(pfields[name], name)
                if kind == "bool":
                    return _fic_bool(pfields[name], name)
                return pfields[name]

            channels = [name for _, name in sorted(raw_port["channels"].items())]
            if not channels:
                raise PangoError(f"fic unit <{index}> port {p} has no channels")
            width = port_field("triggerPortWidth", "int", None)
            if width is None:
                width = len(channels)
            if width <= 0:
                raise PangoError(f"fic unit <{index}> port {p} width is invalid")
            match_count = port_field("triggerMatchCount", "int", 1)
            if not isinstance(match_count, int) or match_count <= 0:
                match_count = 1
            match_width = port_field("triggerMatchCountWidth", "int", 0) or 0
            match_type = port_field("triggerMatchType", "int", 0) or 0
            is_data = bool(port_field("triggerPortIsData", "bool", False))
            channel_by_index = dict(raw_port["channels"])
            port_buses: list[dict[str, Any]] = []
            seen_bus: set[str] = set()
            for bus in raw_port["busRanges"]:
                resolved = [
                    channel_by_index[i]
                    for i in range(bus["start"], bus["end"] + 1)
                    if i in channel_by_index
                ]
                if not resolved or bus["name"] in seen_bus:
                    continue
                seen_bus.add(bus["name"])
                port_buses.append({"name": bus["name"], "channels": resolved})
                bus_defs.setdefault(bus["name"], resolved)
            for inserter in raw_unit["busInserters"]:
                if inserter["name"] in seen_bus:
                    continue
                resolved = [
                    channel_by_index[i]
                    for i in inserter["channels"]
                    if i in channel_by_index
                ]
                if not resolved:
                    continue
                seen_bus.add(inserter["name"])
                port_buses.append({"name": inserter["name"], "channels": resolved})
                bus_defs.setdefault(inserter["name"], resolved)
            unit_width = width // match_count if width % match_count == 0 else width
            for _ in range(match_count):
                trigger_units.append(
                    {
                        "unit": len(trigger_units),
                        "port": p,
                        "width": unit_width,
                        "matchType": match_type,
                    }
                )
            ports_out.append(
                {
                    "index": p,
                    "width": width,
                    "isDataPort": is_data,
                    "matchCount": match_count,
                    "matchCountWidth": match_width,
                    "matchType": match_type,
                    "channels": channels,
                    "buses": port_buses,
                }
            )
            for channel in channels:
                if channel not in all_channels:
                    all_channels.append(channel)
        units.append(
            {
                "index": index,
                "clockChannel": unit_field("clockChannel", "str"),
                "clockEdge": unit_field("clockEdge", "str"),
                "ramType": unit_field("ramType", "int"),
                "dataDepth": unit_field("dataDepth", "int"),
                "dataEqualsTrigger": unit_field("dataEqualsTrigger", "bool"),
                "enablePowerOnInitData": unit_field(
                    "enablePowerOnInitData", "bool"
                ),
                "enableStorageQualification": unit_field(
                    "enableStorageQualification", "bool"
                ),
                "triggerSequencerLevels": unit_field(
                    "triggerSequencerLevels", "int"
                ),
                "enableMultiWindow": unit_field("enableMultiWindow", "bool"),
                "triggerPortCount": port_count,
                "channels": all_channels,
                "buses": [
                    {"name": name, "channels": channels}
                    for name, channels in bus_defs.items()
                ],
                "triggerUnits": trigger_units,
                "ports": ports_out,
            }
        )
    return {
        "path": workspace.relative(path),
        "sha256": sha256_file(path),
        "device": device,
        "units": units,
    }


def _fla_option(value: Any, table: dict[str, int], name: str) -> tuple[str, int]:
    if isinstance(value, str):
        for key, code in table.items():
            if value.strip().lower() == key.lower():
                return key, code
    if type(value) is int:
        for key, code in table.items():
            if code == value:
                return key, code
    raise PangoError(f"{name} must be one of: " + ", ".join(table))


def _fla_bus_radix(value: Any) -> str:
    if isinstance(value, str):
        for allowed in FLA_BUS_RADIXES:
            if value.strip().lower() == allowed.lower():
                return allowed
    raise PangoError("buses.radix must be one of: " + ", ".join(FLA_BUS_RADIXES))


def _validate_fla_value(
    token: str, radix_code: int, width: int | None, name: str
) -> None:
    if radix_code == 0:
        if not re.fullmatch(r"[01XRFBNxrfbn]+", token):
            raise PangoError(
                f"{name} must use binary digits 0/1 or X/R/F/B/N for radix Binary"
            )
        if width and width > 0 and len(token) > width:
            raise PangoError(
                f"{name} is wider than the trigger unit width ({width})"
            )
        return
    if radix_code == 1:
        if not re.fullmatch(r"[0-7]+", token):
            raise PangoError(f"{name} must use octal digits 0-7 for radix Octal")
        number = int(token, 8)
    elif radix_code == 2:
        if not re.fullmatch(r"[0-9A-Fa-f]+", token):
            raise PangoError(f"{name} must use hexadecimal digits 0-9/A-F for radix Hex")
        number = int(token, 16)
    else:
        if not re.fullmatch(r"[0-9]+", token):
            raise PangoError(
                f"{name} must use decimal digits 0-9 for radix Unsigned Decimal"
            )
        number = int(token)
    if width and width > 0 and number >= (1 << width):
        raise PangoError(f"{name} is out of range for a {width}-bit trigger unit")


def fla_condition(value: Any, name: str, unit_count: int | None = None) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise PangoError(
            f"{name} must be a non-empty string of at most 256 characters"
        )
    expression = value.strip()
    allowed = set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 _!()&|->"
    )
    if any(character not in allowed for character in expression):
        raise PangoError(
            f"{name} may only contain TU/CONT terms, '!', parentheses, "
            "'&&', '||', '->' and spaces"
        )
    if expression.count("(") != expression.count(")"):
        raise PangoError(f"{name} has unbalanced parentheses")
    if not (
        FLA_BOOLEAN_CONDITION_RE.fullmatch(expression)
        or FLA_SEQUENCE_CONDITION_RE.fullmatch(expression)
    ):
        raise PangoError(
            f"{name} is not a supported trigger expression "
            "(for example 'TU0 && TU1' or 'TU0->TU1')"
        )
    if unit_count:
        for reference in re.findall(r"TU(\d{1,2})", expression):
            if int(reference) >= unit_count:
                raise PangoError(
                    f"{name} references TU{reference}, but this core has "
                    f"{unit_count} trigger unit(s)"
                )
    return expression


def _fla_export_root(workspace: Workspace) -> Path:
    return (workspace.root / CONFIG_DIR / FLA_EXPORT_SUBDIR).resolve()


def resolve_fla_export_path(
    workspace: Workspace, value: Any, fmt: str
) -> Path:
    root = _fla_export_root(workspace)
    if value is None:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        return root / f"fla-{stamp}-{uuid.uuid4().hex[:6]}" / f"wave.{fmt}"
    if not isinstance(value, str) or not value.strip():
        raise PangoError("output must be a workspace path under .xg-pango/fla/")
    if any(character in value for character in "\r\n\x00{}"):
        raise PangoError("output contains unsupported characters")
    target = workspace.path(value)
    if not is_relative_to(target, root) or target == root:
        raise PangoError(
            "output must stay under the controlled directory .xg-pango/fla/ "
            "inside the workspace"
        )
    if target.exists():
        raise PangoError("output file already exists; refusing to overwrite")
    if target.suffix.lower() != f".{fmt}":
        raise PangoError(f"output file extension must match format .{fmt}")
    return target


def _assert_dbg_commands(lines: list[str]) -> None:
    for line in lines:
        command = line.split()[0]
        if command not in DBG_ALLOWED and command not in {"dbg_close", "dbg_connect"}:
            raise PangoError(f"Internal FLA script error: command not allowed: {command}")


def build_fla_list_script(
    workspace: Workspace, arguments: dict[str, Any]
) -> tuple[list[str], dict[str, Any]]:
    fic = parse_fic(workspace, arguments.get("fic"))
    index = hw_device_index(arguments.get("deviceIndex"))
    fic_path = workspace.path(arguments.get("fic"), must_exist=True)
    lines = [
        HW_DBG_CONNECT,
        "dbg_scan_chain",
        f"dbg_read_device_id -device {index}",
        f"dbg_read_status_register -device {index}",
        f"dbg_import_fic -device {index} -file {tcl_braced(str(fic_path), 'fic')}",
    ]
    for unit in fic["units"]:
        lines.append(f"dbg_fla_get_bus -device {index} -fla {unit['index']}")
    lines.append("dbg_close")
    _assert_dbg_commands(lines)
    return lines, fic


def build_fla_capture_script(
    workspace: Workspace, arguments: dict[str, Any]
) -> tuple[list[str], dict[str, Any]]:
    fic_input = arguments.get("fic")
    fic = parse_fic(workspace, fic_input)
    fic_path = workspace.path(fic_input, must_exist=True)
    index = hw_device_index(arguments.get("deviceIndex"))
    fla = arguments.get("fla", 0)
    if type(fla) is not int or not 0 <= fla <= 31:
        raise PangoError("fla must be an integer from 0 to 31")
    unit = next((item for item in fic["units"] if item["index"] == fla), None)
    if unit is None:
        raise PangoError(
            f"fla {fla} does not exist in the FIC; defined cores: "
            f"{[item['index'] for item in fic['units']]}"
        )
    unit_channels = set(unit["channels"])
    known_buses: dict[str, list[str]] = {
        bus["name"]: list(bus["channels"]) for bus in unit["buses"]
    }
    known_names = set(unit_channels) | set(known_buses)
    unit_count = len(unit["triggerUnits"])
    trigger_units_meta = {item["unit"]: item for item in unit["triggerUnits"]}

    lines = [
        HW_DBG_CONNECT,
        "dbg_scan_chain",
        f"dbg_import_fic -device {index} -file {tcl_braced(str(fic_path), 'fic')}",
    ]

    capture_type = arguments.get("captureType")
    samples = arguments.get("samples")
    windows = arguments.get("windows")
    position = arguments.get("position")
    capture_mode: str | None = None
    if capture_type is not None:
        if not isinstance(capture_type, str):
            raise PangoError("captureType must be Nsamples or Windows")
        normalized = capture_type.strip().lower()
        if normalized in {"n", "nsample", "nsamples"}:
            capture_mode = "N"
        elif normalized in {"w", "window", "windows"}:
            capture_mode = "W"
        else:
            raise PangoError("captureType must be Nsamples or Windows")
    elif samples is not None or windows is not None or position is not None:
        raise PangoError(
            "captureType is required when samples, windows or position is set"
        )
    if samples is not None and (
        type(samples) is not int or not 1 <= samples <= 1_048_576
    ):
        raise PangoError("samples must be an integer from 1 to 1048576")
    if windows is not None and (
        type(windows) is not int or not 1 <= windows <= 1024
    ):
        raise PangoError("windows must be an integer from 1 to 1024")
    if position is not None and (
        type(position) is not int or not 0 <= position <= 1_048_576
    ):
        raise PangoError("position must be an integer from 0 to 1048576")
    if capture_mode == "N":
        if windows is not None or position is not None:
            raise PangoError("windows and position are only valid for captureType Windows")
        if samples is None:
            raise PangoError("samples is required for captureType Nsamples")
        lines.append(
            f"dbg_fla_set_capture -device {index} -fla {fla} -type N -samples {samples}"
        )
    elif capture_mode == "W":
        if samples is not None:
            raise PangoError("samples is only valid for captureType Nsamples")
        if windows is None:
            raise PangoError("windows is required for captureType Windows")
        line = (
            f"dbg_fla_set_capture -device {index} -fla {fla} -type W -windows {windows}"
        )
        if position is not None:
            line += f" -position {position}"
        lines.append(line)

    buses = arguments.get("buses", [])
    if buses is None:
        buses = []
    if not isinstance(buses, list) or len(buses) > 64:
        raise PangoError("buses must be a list of at most 64 entries")
    for item in buses:
        if not isinstance(item, dict):
            raise PangoError("buses entries must be objects")
        unknown = set(item) - {"name", "channels", "radix", "reverse"}
        if unknown:
            raise PangoError(
                "buses entries support only name, channels, radix and reverse"
            )
        name = _fla_name(item.get("name"), "buses.name")
        channels_value = item.get("channels")
        radix_value = item.get("radix")
        reverse = item.get("reverse", False)
        if type(reverse) is not bool:
            raise PangoError("buses.reverse must be a boolean")
        radix_name = _fla_bus_radix(radix_value) if radix_value is not None else None
        if channels_value is not None:
            if (
                not isinstance(channels_value, list)
                or not channels_value
                or len(channels_value) > 256
            ):
                raise PangoError("buses.channels must be a non-empty list")
            channel_names = []
            for channel in channels_value:
                channel_name = _fla_name(channel, "buses.channels", maximum=256)
                if channel_name not in unit_channels:
                    raise PangoError(
                        f"unknown channel for this FLA core: {channel_name}"
                    )
                channel_names.append(channel_name)
            if name in known_buses:
                raise PangoError(f"bus already exists in the FIC: {name}")
            lines.append(
                f"dbg_fla_add_bus -device {index} -fla {fla} "
                f"-name {tcl_token(name, 'buses.name')} "
                f"-channel {{{' '.join(channel_names)}}}"
            )
            known_buses[name] = channel_names
            known_names.add(name)
        elif name not in known_buses:
            raise PangoError(
                f"unknown bus {name}; provide channels or use a bus from the FIC"
            )
        if radix_name is not None:
            lines.append(
                f"dbg_fla_set_bus_radix -device {index} -fla {fla} "
                f"-name {tcl_token(name, 'buses.name')} "
                f"-radix {tcl_token(radix_name, 'buses.radix')}"
            )
        if reverse:
            lines.append(
                f"dbg_fla_reverse_bus -device {index} -fla {fla} "
                f"-name {tcl_token(name, 'buses.name')}"
            )

    trigger_units = arguments.get("triggerUnits", [])
    if trigger_units is None:
        trigger_units = []
    if not isinstance(trigger_units, list) or len(trigger_units) > 16:
        raise PangoError("triggerUnits must be a list of at most 16 entries")
    seen_units: set[int] = set()
    for item in trigger_units:
        if not isinstance(item, dict):
            raise PangoError("triggerUnits entries must be objects")
        unknown = set(item) - {
            "unit",
            "func",
            "value",
            "radix",
            "countType",
            "countNum",
        }
        if unknown:
            raise PangoError(
                "triggerUnits entries support only unit, func, value, radix, "
                "countType and countNum"
            )
        unit_index = item.get("unit")
        if type(unit_index) is not int or not 0 <= unit_index <= 15:
            raise PangoError("triggerUnits.unit must be an integer from 0 to 15")
        if unit_index not in trigger_units_meta:
            raise PangoError(
                f"trigger unit {unit_index} does not exist; this core defines "
                f"{unit_count} trigger unit(s)"
            )
        if unit_index in seen_units:
            raise PangoError(f"trigger unit {unit_index} is configured twice")
        seen_units.add(unit_index)
        width = trigger_units_meta[unit_index]["width"]
        func_name, func_code = _fla_option(
            item.get("func", "=="), FLA_FUNCTIONS, "triggerUnits.func"
        )
        radix_name, radix_code = _fla_option(
            item.get("radix", "Binary"), FLA_RADIXES, "triggerUnits.radix"
        )
        value = item.get("value")
        if not isinstance(value, str) or not value.strip():
            raise PangoError("triggerUnits.value must be a non-empty string")
        value = value.strip()
        is_range = func_code in (6, 7)
        tokens = value.split()
        if is_range:
            if len(tokens) != 2:
                raise PangoError(
                    "range trigger functions require two space-separated values"
                )
        elif len(tokens) != 1:
            raise PangoError(
                "triggerUnits.value must be a single value unless the function "
                "is In Range or Out of Range"
            )
        for token in tokens:
            _validate_fla_value(
                token, radix_code, width, "triggerUnits.value"
            )
        count_type_name, count_type_code = _fla_option(
            item.get("countType", "Counter Disable"),
            FLA_COUNTER_TYPES,
            "triggerUnits.countType",
        )
        count_num = item.get("countNum", 0)
        if type(count_num) is not int or not 0 <= count_num <= 65535:
            raise PangoError(
                "triggerUnits.countNum must be an integer from 0 to 65535"
            )
        if is_range:
            value_token = "{" + " ".join(tokens) + "}"
        else:
            value_token = tcl_token(tokens[0], "triggerUnits.value")
        lines.append(
            f"dbg_fla_set_trig_unit -device {index} -fla {fla} "
            f"-unit {unit_index} -func {func_code} -value {value_token} "
            f"-radix {radix_code} -cnt_type {count_type_code} "
            f"-cnt_num {count_num}"
        )

    trigger_condition = arguments.get("triggerCondition")
    condition_name = arguments.get("conditionName")
    if trigger_condition is not None:
        expression = fla_condition(
            trigger_condition, "triggerCondition", unit_count
        )
        if condition_name is None:
            condition_name = "mcp_condition"
        if not isinstance(condition_name, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_-]{0,63}", condition_name
        ):
            raise PangoError(
                "conditionName must start with a letter or underscore and use "
                "letters, digits, '_' or '-'"
            )
        lines.append(
            f"dbg_fla_set_trig_cond -device {index} -fla {fla} "
            f"-add {tcl_token(condition_name, 'conditionName')}"
        )
        lines.append(
            f"dbg_fla_set_trig_cond -device {index} -fla {fla} "
            f"-select {tcl_token(condition_name, 'conditionName')} "
            f"-set {{{expression}}}"
        )
        lines.append(
            f"dbg_fla_set_trig_cond -device {index} -fla {fla} "
            f"-active {tcl_token(condition_name, 'conditionName')}"
        )
    elif condition_name is not None:
        raise PangoError("conditionName requires triggerCondition")

    storage_condition = arguments.get("storageCondition")
    if storage_condition is not None:
        expression = fla_condition(
            storage_condition, "storageCondition", unit_count
        )
        if unit["enableStorageQualification"] is False:
            raise PangoError(
                "storageCondition requires enableStorageQualification=true for "
                "this core in the FIC"
            )
        lines.append(
            f"dbg_fla_set_stor_cond -device {index} -fla {fla} "
            f"-storage {{{expression}}}"
        )

    trigger_mode = arguments.get("triggerMode", "condition")
    if trigger_mode not in {"condition", "immediate"}:
        raise PangoError("triggerMode must be condition or immediate")
    if trigger_mode == "immediate":
        lines.append(f"dbg_fla_trig_immd -device {index} -fla {fla}")
    else:
        lines.append(f"dbg_fla_run -device {index} -fla {fla}")
    sample_wait_ms = arguments.get("sampleWaitMs", 500)
    if type(sample_wait_ms) is not int or not 0 <= sample_wait_ms <= 60_000:
        raise PangoError("sampleWaitMs must be an integer from 0 to 60000")
    if sample_wait_ms:
        lines.append(f"dbg_delay -time {sample_wait_ms}")

    format_value = arguments.get("format", "vcd")
    if not isinstance(format_value, str) or format_value.strip().lower() not in FLA_FORMATS:
        raise PangoError("format must be txt, ascii or vcd")
    export_format = format_value.strip().lower()
    output_path = resolve_fla_export_path(
        workspace, arguments.get("output"), export_format
    )
    export_line = (
        f"dbg_fla_export_wf_data -device {index} -fla {fla} "
        f"-file {tcl_braced(str(output_path), 'output')} "
        f"-format {export_format}"
    )
    wave_names_value = arguments.get("waveNames")
    wave_names: list[str] | None = None
    if wave_names_value is not None:
        if not isinstance(wave_names_value, list) or not wave_names_value:
            raise PangoError("waveNames must be a non-empty list of names")
        if len(wave_names_value) > 128:
            raise PangoError("waveNames must contain at most 128 entries")
        wave_names = []
        for name in wave_names_value:
            name = _fla_name(name, "waveNames", maximum=256)
            if name not in known_names:
                raise PangoError(f"unknown wave name for this FLA core: {name}")
            wave_names.append(name)
        export_line += " -wave_name {" + " ".join(wave_names) + "}"
    lines.append(export_line)
    lines.append("dbg_close")
    _assert_dbg_commands(lines)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    details = {
        "fla": {
            "action": "capture",
            "ficPath": fic["path"],
            "ficSha256": fic["sha256"],
            "deviceIndex": index,
            "fla": fla,
            "captureType": capture_mode,
            "samples": samples,
            "windows": windows,
            "position": position,
            "triggerMode": trigger_mode,
            "triggerCondition": (
                trigger_condition
                if isinstance(trigger_condition, str)
                else None
            ),
            "storageCondition": (
                storage_condition
                if isinstance(storage_condition, str)
                else None
            ),
            "triggerUnitCount": len(trigger_units),
            "buses": [item.get("name") for item in buses],
            "format": export_format,
            "output": workspace.relative(output_path),
            "waveNames": wave_names,
        }
    }
    return lines, details


def augment_fla_hardware(workspace: Workspace, result: dict[str, Any]) -> None:
    details = result.get("details")
    hardware = result.get("hardware")
    if not isinstance(details, dict) or not isinstance(hardware, dict):
        return
    fla_details = details.get("fla")
    fla_hardware = hardware.get("fla")
    if not isinstance(fla_details, dict) or not isinstance(fla_hardware, dict):
        return
    output = fla_details.get("output")
    if not isinstance(output, str):
        return
    try:
        path = workspace.path(output)
    except PangoError:
        return
    info: dict[str, Any] = {"path": output, "exists": path.is_file()}
    if path.is_file():
        try:
            stat = path.stat()
            info.update(
                {
                    "bytes": stat.st_size,
                    "sha256": sha256_file(path),
                    "modifiedAt": time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_mtime)
                    ),
                }
            )
        except OSError:
            pass
    fla_hardware["waveform"] = info


def hw_fla_list(
    workspace: Workspace,
    installation: PangoInstallation,
    jobs: JobManager,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    timeout, wait_seconds = hw_timeout(arguments, 300)
    frequency = hw_cable_frequency(arguments.get("cableFrequency"))
    script, fic = build_fla_list_script(workspace, arguments)
    details = {"fla": {"action": "list", "fic": fic}}
    return start_hw_job(
        workspace,
        installation,
        jobs,
        "hw_fla_list",
        [],
        timeout,
        wait_seconds,
        dbg_script=script,
        details=details,
        cable_frequency=frequency,
    )


def hw_fla_capture(
    workspace: Workspace,
    installation: PangoInstallation,
    jobs: JobManager,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    timeout, wait_seconds = hw_timeout(arguments, 900)
    frequency = hw_cable_frequency(arguments.get("cableFrequency"))
    script, details = build_fla_capture_script(workspace, arguments)
    return start_hw_job(
        workspace,
        installation,
        jobs,
        "hw_fla_capture",
        [],
        timeout,
        wait_seconds,
        dbg_script=script,
        details=details,
        cable_frequency=frequency,
    )


TOOLS: list[dict[str, Any]] = [
    {
        "name": "pango_environment",
        "description": (
            "检测本机 Pango Design Suite 2024.2 安装、pds_shell 版本和许可文件是否存在，"
            "并报告硬件后端（cdt_cfg_shell/cdt_dbg）可用性与支持的板卡操作。"
            "只读，不启动综合实现，也不执行硬件下载。"
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "pango_project_create",
        "description": (
            "在当前工作区内创建可重放的紫光 PDS 工程配置和 setup.tcl。"
            "只写 .xg-pango 配置，不覆盖已有工程，不启动构建。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "projectDir": {"type": "string", "description": "相对工作区的新工程目录"},
                "name": {"type": "string", "description": "PDS 工程名"},
                "topModule": {"type": "string"},
                "family": {"type": "string"},
                "device": {"type": "string"},
                "package": {"type": "string"},
                "speedgrade": {"type": "string"},
                "language": {"type": "string", "enum": list(LANGUAGES)},
                "sources": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "工作区内 HDL 文件，按编译顺序排列",
                },
                "constraints": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "工作区内 .fdc/.sdc 等约束文件",
                    "default": [],
                },
                "includePaths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                },
                "fic": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "工作区内 Fabric Debugger 调试核 .fic 配置文件；在 setup.tcl 中以 add_fic 注册，"
                        "dev_map 阶段自动插核"
                    ),
                    "default": [],
                },
                "compilerDirectives": {"type": "string", "default": ""},
            },
            "required": [
                "projectDir",
                "name",
                "topModule",
                "family",
                "device",
                "package",
                "speedgrade",
                "sources",
            ],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "pango_project_inspect",
        "description": (
            "读取由本 MCP 管理的工程目录或已有 PDS .pds 文件，返回器件、顶层、源文件、"
            "约束和已发现产物。只读。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"project": {"type": "string"}},
            "required": ["project"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "pango_build",
        "description": (
            "使用 Pango Design Suite 创建或增量构建工程。action=all 等价于 gen_bit_stream，"
            "由 PDS 自动执行缺失的前置阶段。工具立即返回 jobId，可轮询 pango_job_status。"
            "本工具只生成比特流；硬件下载与 Flash 固化请使用 pango_hw_program / pango_hw_flash。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "管理工程目录或已有 .pds 文件",
                },
                "action": {"type": "string", "enum": list(BUILD_ACTIONS)},
                "timeoutSeconds": {"type": "integer", "minimum": 1, "maximum": 86400},
                "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 55, "default": 0},
            },
            "required": ["project", "action"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "pango_hw_scan",
        "description": (
            "通过官方 cdt_cfg_shell Tcl 批处理扫描 JTAG 链并回读器件 ID/UserCode/状态寄存器。"
            "只读硬件识别，不下载、不擦写。返回 jobId，用 pango_job_status 读取 devices/doneBit/"
            "deviceId/statusRegister 等解析结果。JtagServer 由工具自动启动。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "deviceIndex": {"type": "integer", "minimum": 0, "maximum": 31, "default": 0},
                "cableFrequency": {
                    "type": "string",
                    "description": "可选 JTAG 频率：15Mhz/10Mhz/7.5Mhz/6Mhz/5Mhz/2Mhz/1Mhz/500Khz/300Khz/100Khz",
                },
                "timeoutSeconds": {"type": "integer", "minimum": 1, "maximum": 86400, "default": 300},
                "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 55, "default": 0},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "pango_hw_program",
        "description": (
            "将工作区内 .sbit 位流下载到 FPGA SRAM（cfg_add_device + cfg_program，可选 cfg_verify），"
            "并回读状态寄存器。易失配置，断电后由 Flash 重新启动。破坏性硬件操作，需用户逐次授权；"
            "不会自动执行 Flash 固化。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bitstream": {"type": "string", "description": "工作区内已存在的 .sbit 文件"},
                "deviceIndex": {"type": "integer", "minimum": 0, "maximum": 31, "default": 0},
                "verify": {"type": "boolean", "default": True},
                "cableFrequency": {
                    "type": "string",
                    "description": "可选 JTAG 频率：15Mhz/10Mhz/7.5Mhz/6Mhz/5Mhz/2Mhz/1Mhz/500Khz/300Khz/100Khz",
                },
                "timeoutSeconds": {"type": "integer", "minimum": 1, "maximum": 86400, "default": 600},
                "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 55, "default": 0},
            },
            "required": ["bitstream"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "pango_hw_flash",
        "description": (
            "板载 Flash 操作：scan/program/erase/verify/verify_checksum/readback。interface=jtag 走 "
            "FPGA 间接烧写（cfg_jtag_flash_*），interface=spi 走 SPI 直连（cfg_flash_*）。program 接受 "
            ".sfc 或 .sbit（.sbit 自动 cfg_gen_sfc 转换）并随后校验。擦除/编程为破坏性操作，需用户逐次授权；"
            "冷启动是否成功须由用户实际断电观察，DONE 不能替代。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["scan", "program", "erase", "verify", "verify_checksum", "readback"],
                },
                "interface": {"type": "string", "enum": ["jtag", "spi"], "default": "jtag"},
                "file": {"type": "string", "description": "program 输入 .sfc/.sbit；readback 输出路径（不得已存在）"},
                "deviceIndex": {"type": "integer", "minimum": 0, "maximum": 31, "default": 0},
                "cableFrequency": {
                    "type": "string",
                    "description": "可选 JTAG 频率：15Mhz/10Mhz/7.5Mhz/6Mhz/5Mhz/2Mhz/1Mhz/500Khz/300Khz/100Khz",
                },
                "eraseMode": {"type": "integer", "minimum": 0, "maximum": 4, "default": 0},
                "programMode": {"type": "integer", "minimum": 0, "maximum": 2, "default": 0},
                "timeoutSeconds": {"type": "integer", "minimum": 1, "maximum": 86400, "default": 1800},
                "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 55, "default": 0},
            },
            "required": ["operation"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "pango_hw_execute",
        "description": (
            "执行官方白名单内的 cfg_*（Fabric Configuration）或 dbg_*（Fabric Debugger：FLA≈ILA、"
            "DVIO≈VIO、JTAG-to-AXI、ADC/HSST）Tcl 命令，每行一条，可含花括号路径。同一脚本不得混用 "
            "cfg_*/dbg_*。自动补连接与关闭；dbg 脚本先经 cfg 扫链初始化线缆。禁止 $、[、]、;、反斜杠、"
            "source、close 及 eFuse/锁定/JTAG 禁用命令。含写操作时需用户授权。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "script": {"type": "string", "description": "白名单 Tcl 命令，每行一条，最多 200 行"},
                "cableFrequency": {
                    "type": "string",
                    "description": "可选 JTAG 频率：15Mhz/10Mhz/7.5Mhz/6Mhz/5Mhz/2Mhz/1Mhz/500Khz/300Khz/100Khz；dbg_* 脚本在 cfg 预热扫链时会先设置该频率",
                },
                "timeoutSeconds": {"type": "integer", "minimum": 1, "maximum": 86400, "default": 600},
                "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 55, "default": 0},
            },
            "required": ["script"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "pango_hw_fla_list",
        "description": (
            "只读查询 Fabric Debugger 的 FLA 调试核信息（FLA≈ILA）：解析工作区内 .fic 文件得到"
            "调试核、FLA 通道、可用总线、采样深度和触发单元，并在 cdt_dbg 批处理中只读扫描 JTAG 链、"
            "导入 FIC 后查询每个调试核的实时总线与触发单元。不启动采样、不导出波形、不下载位流、"
            "不改变调试核状态。返回 jobId 与 details.fla.fic；用 pango_job_status 查看真实日志、"
            "hardware.fla.busReports/triggerUnitReports 等解析结果。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fic": {
                    "type": "string",
                    "description": "工作区内已存在的 .fic 文件（Fabric Core Inserter 工程文件）",
                },
                "deviceIndex": {"type": "integer", "minimum": 0, "maximum": 31, "default": 0},
                "cableFrequency": {
                    "type": "string",
                    "description": "可选 JTAG 频率：15Mhz/10Mhz/7.5Mhz/6Mhz/5Mhz/2Mhz/1Mhz/500Khz/300Khz/100Khz；扫链不稳时可用 1Mhz",
                },
                "timeoutSeconds": {"type": "integer", "minimum": 1, "maximum": 86400, "default": 300},
                "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 55, "default": 0},
            },
            "required": ["fic"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "pango_hw_fla_capture",
        "description": (
            "按结构化参数自动完成一次 FLA（≈ILA）硬件调试抓取：连接 JTAG 链、导入 .fic、可选配置"
            "总线/采样深度/触发单元/触发条件/存储条件、启动采样（dbg_fla_run 或立即触发 "
            "dbg_fla_trig_immd）、等待后导出波形到工作区受控目录 .xg-pango/fla/。只生成经过校验的 "
            "dbg_fla_* 脚本，不接受自由 Tcl。会改变调试核状态，不属于纯只读；不写 Flash、"
            "不生成位流、不下载位流（需要时先用 pango_hw_program 下载含调试核的位流）。"
            "返回 jobId，用 pango_job_status 查看真实日志、触发解析结果和 waveform 文件信息。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fic": {
                    "type": "string",
                    "description": "工作区内已存在的 .fic 文件（与位流中的调试核匹配）",
                },
                "deviceIndex": {"type": "integer", "minimum": 0, "maximum": 31, "default": 0},
                "fla": {"type": "integer", "minimum": 0, "maximum": 31, "default": 0,
                        "description": "DebugCore 序号（对应 .fic 中的 unit 序号）"},
                "triggerMode": {
                    "type": "string",
                    "enum": ["condition", "immediate"],
                    "default": "condition",
                    "description": "condition 使用 dbg_fla_run 按触发条件采样；immediate 使用 dbg_fla_trig_immd 立即触发",
                },
                "captureType": {
                    "type": "string",
                    "enum": ["Nsamples", "Windows"],
                    "description": "可选，对应 dbg_fla_set_capture 的存储方式；省略则使用调试核默认配置",
                },
                "samples": {"type": "integer", "minimum": 1, "maximum": 1048576,
                            "description": "captureType=Nsamples 时的采样点数"},
                "windows": {"type": "integer", "minimum": 1, "maximum": 1024,
                            "description": "captureType=Windows 时的窗口数"},
                "position": {"type": "integer", "minimum": 0, "maximum": 1048576,
                             "description": "captureType=Windows 时的触发位置"},
                "buses": {
                    "type": "array",
                    "maxItems": 64,
                    "description": "可选，配置 FLA 总线：带 channels 时新建总线，只带 radix/reverse 时配置已有总线",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "channels": {"type": "array", "items": {"type": "string"}},
                            "radix": {"type": "string", "enum": list(FLA_BUS_RADIXES)},
                            "reverse": {"type": "boolean"},
                        },
                        "required": ["name"],
                        "additionalProperties": False,
                    },
                },
                "triggerUnits": {
                    "type": "array",
                    "maxItems": 16,
                    "description": "可选，设置触发单元的匹配条件（dbg_fla_set_trig_unit）",
                    "items": {
                        "type": "object",
                        "properties": {
                            "unit": {"type": "integer", "minimum": 0, "maximum": 15},
                            "func": {"type": "string", "enum": list(FLA_FUNCTIONS), "default": "=="},
                            "value": {"type": "string",
                                      "description": "按 radix 书写的匹配值；Binary 支持 X/R/F/B/N"},
                            "radix": {"type": "string", "enum": list(FLA_RADIXES), "default": "Binary"},
                            "countType": {"type": "string", "enum": list(FLA_COUNTER_TYPES),
                                          "default": "Counter Disable"},
                            "countNum": {"type": "integer", "minimum": 0, "maximum": 65535, "default": 0},
                        },
                        "required": ["unit", "value"],
                        "additionalProperties": False,
                    },
                },
                "conditionName": {"type": "string",
                                  "description": "可选，triggerCondition 使用的条件名（默认 mcp_condition）"},
                "triggerCondition": {
                    "type": "string",
                    "description": "可选，触发条件表达式（如 TU0 && TU1 或 TU0->TU1）；省略则沿用调试核当前条件",
                },
                "storageCondition": {
                    "type": "string",
                    "description": "可选，存储条件表达式（dbg_fla_set_stor_cond）；要求 FIC 中该核启用存储限定",
                },
                "sampleWaitMs": {"type": "integer", "minimum": 0, "maximum": 60000, "default": 500,
                                 "description": "启动采样后、导出前等待的毫秒数（dbg_delay）"},
                "format": {"type": "string", "enum": list(FLA_FORMATS), "default": "vcd"},
                "waveNames": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选，只导出指定的通道/总线名（必须来自 FIC 或本次配置的总线）",
                },
                "output": {
                    "type": "string",
                    "description": "可选，波形输出路径；必须位于工作区受控目录 .xg-pango/fla/ 内且不得已存在，扩展名须与 format 一致",
                },
                "cableFrequency": {
                    "type": "string",
                    "description": "可选 JTAG 频率：15Mhz/10Mhz/7.5Mhz/6Mhz/5Mhz/2Mhz/1Mhz/500Khz/300Khz/100Khz；扫链不稳时可用 1Mhz",
                },
                "timeoutSeconds": {"type": "integer", "minimum": 1, "maximum": 86400, "default": 900},
                "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 55, "default": 0},
            },
            "required": ["fic"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "pango_job_status",
        "description": (
            "查询 Pango 构建或硬件任务状态、退出码、日志尾部、错误/警告和产物；"
            "硬件任务附 JTAG 扫链/下载/校验的解析结果（hardware 字段）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "jobId": {"type": "string"},
                "tailLines": {"type": "integer", "minimum": 1, "maximum": 400, "default": 60},
            },
            "required": ["jobId"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "pango_job_cancel",
        "description": "取消当前 MCP 进程启动的 Pango 构建或硬件任务并终止其工具子进程。",
        "inputSchema": {
            "type": "object",
            "properties": {"jobId": {"type": "string"}},
            "required": ["jobId"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "pango_job_list",
        "description": "列出当前进程及已持久化记录中的最近 Pango 构建与硬件任务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
]


class PangoMcpServer:
    def __init__(self, workspace: Workspace, pds_root: str | None):
        self.workspace = workspace
        self.installation = PangoInstallation(workspace, pds_root)
        self.jobs = JobManager(workspace)

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(arguments, dict):
            raise PangoError("Tool arguments must be an object")
        if name == "pango_environment":
            if arguments:
                raise PangoError("pango_environment accepts no arguments")
            return self.installation.environment()
        if name == "pango_project_create":
            return create_project(self.workspace, arguments)
        if name == "pango_project_inspect":
            return inspect_project(self.workspace, arguments)
        if name == "pango_build":
            return start_build(self.workspace, self.installation, self.jobs, arguments)
        if name == "pango_hw_scan":
            return hw_scan(self.workspace, self.installation, self.jobs, arguments)
        if name == "pango_hw_program":
            return hw_program(self.workspace, self.installation, self.jobs, arguments)
        if name == "pango_hw_flash":
            return hw_flash(self.workspace, self.installation, self.jobs, arguments)
        if name == "pango_hw_execute":
            return hw_execute(self.workspace, self.installation, self.jobs, arguments)
        if name == "pango_hw_fla_list":
            return hw_fla_list(self.workspace, self.installation, self.jobs, arguments)
        if name == "pango_hw_fla_capture":
            return hw_fla_capture(self.workspace, self.installation, self.jobs, arguments)
        if name == "pango_job_status":
            job_id = arguments.get("jobId")
            tail = arguments.get("tailLines", 60)
            if not isinstance(job_id, str) or not job_id:
                raise PangoError("jobId is required")
            if type(tail) is not int or not 1 <= tail <= 400:
                raise PangoError("tailLines must be an integer from 1 to 400")
            snapshot = self.jobs.get(job_id, tail)
            snapshot.pop("_event", None)
            return snapshot
        if name == "pango_job_cancel":
            job_id = arguments.get("jobId")
            if not isinstance(job_id, str) or not job_id:
                raise PangoError("jobId is required")
            return self.jobs.cancel(job_id)
        if name == "pango_job_list":
            limit = arguments.get("limit", 20)
            if type(limit) is not int or not 1 <= limit <= 100:
                raise PangoError("limit must be an integer from 1 to 100")
            return {"jobs": self.jobs.list(limit)}
        raise PangoError(f"Unknown Pango tool: {name}")


def success_response(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def error_response(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def serve(server: PangoMcpServer) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    except AttributeError:
        pass
    for raw in sys.stdin:
        if not raw.strip():
            continue
        request_id: Any = None
        try:
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError("Request is not an object")
            request_id = request.get("id")
            method = request.get("method")
            if method == "notifications/initialized":
                continue
            if method == "notifications/cancelled":
                continue
            if method == "initialize":
                requested = (request.get("params") or {}).get("protocolVersion")
                response = success_response(
                    request_id,
                    {
                        "protocolVersion": requested or PROTOCOL_VERSION,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {
                            "name": SERVER_NAME,
                            "version": SERVER_VERSION,
                            "title": PROJECT_NAME,
                            "author": {
                                "name": COMPANY_NAME,
                                "email": COMPANY_EMAIL,
                            },
                            "license": LICENSE_ID,
                            "websiteUrl": COMPANY_WEBSITE,
                        },
                        "instructions": (
                            f"{PROJECT_NAME} by {COMPANY_NAME}, licensed under {LICENSE_ID}. "
                            "Pango tools manage Pango Design Suite 2024.2 projects, batch builds "
                            "and board operations: JTAG scan/device readback (pango_hw_scan), "
                            "SRAM bitstream download (pango_hw_program), Flash operations "
                            "(pango_hw_flash), whitelisted cfg_*/dbg_* Tcl (pango_hw_execute, "
                            "FLA/DVIO/JTAG-to-AXI) and structured FLA debug-core tools "
                            "(pango_hw_fla_list read-only query; pango_hw_fla_capture structured "
                            "capture with waveform export under .xg-pango/fla/). Destructive hardware "
                            "operations require explicit per-call approval; eFuse/lock/JTAG-disable "
                            "are excluded."
                        ),
                    },
                )
            elif method == "ping":
                response = success_response(request_id, {})
            elif method == "tools/list":
                response = success_response(request_id, {"tools": TOOLS})
            elif method == "tools/call":
                params = request.get("params") or {}
                name = params.get("name")
                arguments = params.get("arguments") or {}
                if not isinstance(name, str):
                    raise PangoError("Tool name is required")
                result = server.call_tool(name, arguments)
                text = json.dumps(result, ensure_ascii=False)
                response = success_response(
                    request_id,
                    {"content": [{"type": "text", "text": text}], "isError": False},
                )
            else:
                response = error_response(request_id, -32601, "Method not found")
        except json.JSONDecodeError as error:
            response = error_response(None, -32700, f"Parse error: {error}")
        except PangoError as error:
            if request_id is not None and "method" in locals() and method == "tools/call":
                response = success_response(
                    request_id,
                    {
                        "content": [{"type": "text", "text": json.dumps({"error": str(error)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                )
            else:
                response = error_response(request_id, -32602, str(error))
        except Exception as error:
            traceback.print_exc(file=sys.stderr)
            response = error_response(request_id, -32603, f"Internal error: {error}")
        sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Pango Design Suite stdio MCP server")
    parser.add_argument("--workspace", default=os.getcwd())
    parser.add_argument("--pds-root")
    arguments = parser.parse_args()
    workspace = Workspace(arguments.workspace)
    server = PangoMcpServer(workspace, arguments.pds_root)
    return serve(server)


if __name__ == "__main__":
    raise SystemExit(main())
