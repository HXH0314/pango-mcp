// SPDX-License-Identifier: MIT
// Copyright (c) 2026 玄戈星算（西安）科技有限公司
// Explicit development registration for the Pango MCP. It never edits a
// running profile without the caller naming the JSONC configuration file.
import fs from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import jsonc from "jsonc-parser";

const here = path.dirname(fileURLToPath(import.meta.url));
const serverScript = path.join(here, "server.py");
const MCP_IDS = ["Pango", "xg-pango"];

async function realDirectory(value, label) {
  const resolved = await fs.realpath(path.resolve(value));
  if (!(await fs.stat(resolved)).isDirectory()) throw new Error(`${label} must be a directory`);
  return resolved;
}

async function findOnPath(names) {
  const extensions =
    process.platform === "win32"
      ? (process.env.PATHEXT || ".EXE;.CMD;.BAT;.COM")
          .split(";")
          .map((value) => value.trim())
          .filter(Boolean)
      : [""];
  for (const directory of (process.env.PATH || "").split(path.delimiter).filter(Boolean)) {
    for (const name of names) {
      const candidates = path.extname(name)
        ? [name]
        : extensions.map((extension) => name + (extension.startsWith(".") ? extension : `.${extension}`));
      for (const candidate of candidates) {
        const resolved = path.resolve(directory, candidate);
        try {
          if ((await fs.stat(resolved)).isFile()) return resolved;
        } catch {}
      }
    }
  }
}

async function resolveExecutable(value) {
  if (!value) return;
  if (!value.includes("/") && !value.includes("\\")) {
    return findOnPath([value]);
  }
  const resolved = path.resolve(value);
  try {
    if ((await fs.stat(resolved)).isFile()) return resolved;
  } catch {}
}

async function resolvePython() {
  for (const candidate of [process.env.XG_PANGO_MCP_PYTHON, process.env.PYTHON]) {
    const resolved = await resolveExecutable(candidate);
    if (resolved) return resolved;
  }
  const resolved = await findOnPath(["python.exe", "python3.exe", "python", "python3"]);
  if (resolved) return resolved;
  throw new Error(
    "Pango MCP requires Python 3.11+; set XG_PANGO_MCP_PYTHON or add python/python3 to PATH",
  );
}

async function detectPdsRoot(explicit) {
  const candidates = [
    explicit,
    process.env.XG_PANGO_PDS_ROOT,
    process.env.PDS_HOME,
    "G:/Pango/PDS_2024.2/PDS_2024.2",
    "F:/Pango/PDS_2024.2/PDS_2024.2",
    "D:/Pango/PDS_2024.2/PDS_2024.2",
    "C:/Pango/PDS_2024.2/PDS_2024.2",
  ].filter(Boolean);
  for (const candidate of candidates) {
    const resolved = path.resolve(candidate);
    try {
      if ((await fs.stat(path.join(resolved, "bin/pds_shell.exe"))).isFile()) return resolved;
    } catch {}
  }
  throw new Error("Pango PDS 2024.2 was not found; pass its root directory explicitly");
}

export async function configure(action, configPath, workspace, pdsRoot) {
  if (!["install", "enable", "disable", "remove"].includes(action)) {
    throw new Error("Expected install|enable|disable|remove");
  }
  if (!serverScript.endsWith("server.py")) throw new Error("Invalid server path");
  const workspaceDirectory = await realDirectory(workspace, "workspace");
  let resolvedConfig;
  let before;
  try {
    resolvedConfig = await fs.realpath(path.resolve(configPath));
    before = await fs.readFile(resolvedConfig, "utf8");
  } catch (error) {
    if (action !== "install" || error?.code !== "ENOENT") throw error;
    resolvedConfig = path.resolve(configPath);
    const parent = await fs.stat(path.dirname(resolvedConfig));
    if (!parent.isDirectory()) throw new Error("Configuration parent is not a directory");
    before = "{}\n";
  }
  const errors = [];
  const current = jsonc.parse(before, errors);
  if (errors.length || !current || typeof current !== "object" || Array.isArray(current)) {
    throw new Error("Invalid JSONC configuration");
  }
  const existingIds = MCP_IDS.filter((id) => current.mcp?.[id] !== undefined);
  if (existingIds.length > 1) throw new Error("Both Pango MCP names exist; resolve the conflict first");
  const id = existingIds[0] ?? "Pango";
  const entry = current.mcp?.[id];
  const owned = Array.isArray(entry?.command) && entry.command.some((part) => part === serverScript);
  if (entry && !owned) throw new Error("Existing unrelated Pango MCP entry; refusing replacement");
  let value;
  if (action === "install") {
    if (entry) throw new Error("Pango MCP is already installed");
    const pds = await detectPdsRoot(pdsRoot);
    const python = await resolvePython();
    value = {
      type: "local",
      command: [
        python,
        "-I",
        "-B",
        serverScript,
        "--workspace",
        workspaceDirectory,
        "--pds-root",
        pds,
      ],
      enabled: false,
      timeout: 660000,
    };
  } else if (action === "remove") {
    if (!entry) throw new Error("Pango MCP is not installed");
    value = undefined;
  } else {
    if (!entry) throw new Error("Install Pango MCP before enabling or disabling it");
    value = { ...entry, enabled: action === "enable" };
  }
  const updated = value === undefined
    ? jsonc.applyEdits(before, jsonc.modify(before, ["mcp", id], undefined, {
        formattingOptions: { insertSpaces: true, tabSize: 2 },
      }))
    : jsonc.applyEdits(before, jsonc.modify(before, ["mcp", id], value, {
        formattingOptions: { insertSpaces: true, tabSize: 2 },
      }));
  const after = jsonc.parse(updated, []);
  const comparableBefore = structuredClone(current);
  const comparableAfter = structuredClone(after);
  if (comparableBefore.mcp) delete comparableBefore.mcp[id];
  if (comparableAfter.mcp) delete comparableAfter.mcp[id];
  if (JSON.stringify(comparableBefore) !== JSON.stringify(comparableAfter)) {
    throw new Error("Unexpected unrelated config change");
  }
  await fs.mkdir(path.dirname(resolvedConfig), { recursive: true });
  const onDisk = await fs.readFile(resolvedConfig, "utf8").catch(() => "");
  if (onDisk !== before) throw new Error("Concurrent configuration change");
  await fs.writeFile(resolvedConfig, updated, "utf8");
  return {
    action,
    id,
    enabled: value?.enabled ?? false,
    configPath: resolvedConfig,
    workspace: workspaceDirectory,
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  console.log(JSON.stringify(await configure(
    process.argv[2],
    process.argv[3],
    process.argv[4],
    process.argv[5],
  )));
}
