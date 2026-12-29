// SPDX-License-Identifier: MIT
// Copyright (c) 2026 玄戈星算（西安）科技有限公司
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { configure } from "../configure.mjs";

const temporary = await fs.mkdtemp(path.join(os.tmpdir(), "pango-configure-test-"));
const workspace = path.join(temporary, "workspace");
const pdsRoot = path.join(temporary, "PDS");
await fs.mkdir(workspace);
await fs.mkdir(path.join(pdsRoot, "bin"), { recursive: true });
await fs.writeFile(path.join(pdsRoot, "bin", "pds_shell.exe"), "", "utf8");
const configPath = path.join(temporary, "stellar.jsonc");
await fs.writeFile(configPath, '{\n  "mcp": {},\n  "model": "keep-me"\n}\n', "utf8");
try {
  const installed = await configure(
    "install",
    configPath,
    workspace,
    pdsRoot,
  );
  assert.equal(installed.id, "Pango");
  assert.equal(installed.enabled, false);
  let config = JSON.parse(await fs.readFile(configPath, "utf8"));
  assert.equal(config.model, "keep-me");
  assert.equal(config.mcp.Pango.enabled, false);
  assert(config.mcp.Pango.command.includes("--pds-root"));
  const enabled = await configure("enable", configPath, workspace);
  assert.equal(enabled.enabled, true);
  config = JSON.parse(await fs.readFile(configPath, "utf8"));
  assert.equal(config.mcp.Pango.enabled, true);
  await configure("disable", configPath, workspace);
  config = JSON.parse(await fs.readFile(configPath, "utf8"));
  assert.equal(config.mcp.Pango.enabled, false);
  await configure("remove", configPath, workspace);
  config = JSON.parse(await fs.readFile(configPath, "utf8"));
  assert.equal(config.mcp.Pango, undefined);
  assert.equal(config.model, "keep-me");
  console.log(JSON.stringify({ status: "PASS_CONFIGURE", id: installed.id }));
} finally {
  await fs.rm(temporary, { recursive: true, force: true });
}
