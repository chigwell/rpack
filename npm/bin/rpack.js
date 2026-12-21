#!/usr/bin/env node
const { spawnSync } = require("node:child_process");
const path = require("node:path");
const args = ["-I", path.join(__dirname, "rpack.py"), ...process.argv.slice(2)];
const result = spawnSync("python3", args, {stdio: "inherit"});
if (result.error) console.error("rpack requires python3 (3.11 or newer) on PATH");
process.exitCode = result.status ?? 1;
