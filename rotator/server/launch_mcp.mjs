#!/usr/bin/env node
/**
 * Cross-platform (Windows, macOS, Linux) MCP launcher for LotR Theme Rotator.
 *
 * Resolves a real Python 3.9+ interpreter across OSes (avoiding the Windows
 * Microsoft Store `python3` App Execution Alias stub), runs the server with
 * UTF-8 stdio, disables `.pyc` creation inside the plugin directory, and uses
 * a working directory outside `${PLUGIN_ROOT}` so atomic self-updates succeed
 * on Windows without directory-lock errors.
 */

import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

const SERVER_FILENAME = "rotator_mcp.py";
const PLUGIN_LABEL = "lotr-theme-rotator";
const MIN_PY_MAJOR = 3;
const MIN_PY_MINOR = 9;
const PROBE_CODE = [
  "import sys",
  `assert sys.version_info >= (${MIN_PY_MAJOR}, ${MIN_PY_MINOR})`,
  "print(sys.executable)",
].join("; ");

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const serverScript = path.join(__dirname, SERVER_FILENAME);
const pluginRoot = path.resolve(__dirname, "..");

function isWindowsStoreAliasStub(exePath) {
  const lower = String(exePath || "").trim().toLowerCase().replace(/\//g, "\\");
  if (!lower.includes("\\windowsapps\\")) return false;
  if (lower.includes("pythonsoftwarefoundation.python.")) return false;
  return /\\microsoft\\windowsapps\\python3?(?:\.exe)?$/.test(lower);
}

function isFile(filePath) {
  try {
    return fs.statSync(filePath).isFile();
  } catch {
    return false;
  }
}

function isPathInside(candidate, parentDir) {
  const rel = path.relative(path.resolve(parentDir), path.resolve(candidate));
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

function extractArgValue(argv, flag) {
  for (let i = 0; i < argv.length; i += 1) {
    const tok = argv[i];
    if (tok === flag && i + 1 < argv.length) {
      return argv[i + 1];
    }
    if (tok.startsWith(`${flag}=`)) {
      return tok.slice(flag.length + 1);
    }
  }
  return "";
}

function resolveSafeCwd(argv) {
  const rawDataDir = extractArgValue(argv, "--data-dir");
  if (rawDataDir && !rawDataDir.includes("${")) {
    const resolved = path.resolve(rawDataDir);
    if (!isPathInside(resolved, pluginRoot)) {
      try {
        fs.mkdirSync(resolved, { recursive: true });
        return resolved;
      } catch {
        // Fall back to temp dir if data dir cannot be created yet.
      }
    }
  }
  return os.tmpdir();
}

function scanPythonSubdirs(parentDir, relExe) {
  const found = [];
  try {
    const entries = fs.readdirSync(parentDir, { withFileTypes: true });
    const names = entries
      .filter((e) => (e.isDirectory() || e.isSymbolicLink()) && /^python3\d*/i.test(e.name))
      .map((e) => e.name)
      .sort((a, b) => b.localeCompare(a, undefined, { numeric: true }));
    for (const name of names) {
      const candidate = path.join(parentDir, name, relExe);
      if (isFile(candidate)) found.push(candidate);
    }
  } catch {
    // Ignore missing/unreadable directories.
  }
  return found;
}

function buildCandidates() {
  const candidates = [];
  const envPy = (process.env.LOTR_PYTHON || process.env.PYTHON || "").trim();
  if (envPy) {
    candidates.push({ command: envPy, prefixArgs: [] });
  }

  if (process.platform === "win32") {
    candidates.push({ command: "py", prefixArgs: ["-3"] });
    candidates.push({ command: "python", prefixArgs: [] });
    candidates.push({ command: "python3", prefixArgs: [] });

    const localAppData = process.env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local");
    const programFiles = process.env.ProgramFiles || "C:\\Program Files";
    const systemDrive = process.env.SystemDrive || "C:";

    const winPaths = [
      ...scanPythonSubdirs(path.join(localAppData, "Programs", "Python"), "python.exe"),
      ...scanPythonSubdirs(`${systemDrive}\\`, "python.exe"),
      ...scanPythonSubdirs(programFiles, "python.exe"),
    ];
    for (const p of winPaths) {
      candidates.push({ command: p, prefixArgs: [] });
    }
  } else {
    candidates.push({ command: "python3", prefixArgs: [] });
    candidates.push({ command: "python", prefixArgs: [] });
    for (const p of [
      "/opt/homebrew/bin/python3",
      "/usr/local/bin/python3",
      "/usr/bin/python3",
      path.join(os.homedir(), ".local", "bin", "python3"),
    ]) {
      if (isFile(p)) candidates.push({ command: p, prefixArgs: [] });
    }
  }

  return candidates;
}

function probeCandidate(candidate, cwd) {
  if (!candidate.command) return null;
  if (process.platform === "win32" && isWindowsStoreAliasStub(candidate.command)) {
    return null;
  }
  if (
    (candidate.command.includes("/") || candidate.command.includes("\\"))
    && !isFile(candidate.command)
  ) {
    return null;
  }
  try {
    const res = spawnSync(
      candidate.command,
      [...candidate.prefixArgs, "-c", PROBE_CODE],
      {
        cwd,
        encoding: "utf8",
        timeout: 4000,
        windowsHide: true,
        stdio: ["ignore", "pipe", "ignore"],
      },
    );
    if (res.error || res.status !== 0) return null;
    const resolvedExe = String(res.stdout || "").trim().split(/\r?\n/)[0]?.trim() || "";
    if (process.platform === "win32" && isWindowsStoreAliasStub(resolvedExe)) {
      return null;
    }
    if (resolvedExe && isFile(resolvedExe)) {
      return { command: resolvedExe, prefixArgs: [] };
    }
    return candidate;
  } catch {
    return null;
  }
}

function findPython(cwd) {
  for (const cand of buildCandidates()) {
    const ok = probeCandidate(cand, cwd);
    if (ok) return ok;
  }
  return null;
}

const passthroughArgs = process.argv.slice(2);
const safeCwd = resolveSafeCwd(passthroughArgs);
const python = findPython(safeCwd);

if (!python) {
  process.stderr.write(
    `[${PLUGIN_LABEL}] Could not locate Python ${MIN_PY_MAJOR}.${MIN_PY_MINOR}+. `
      + "Install Python 3 or set LOTR_PYTHON to your python executable path.\n",
  );
  process.exit(1);
}

const child = spawn(
  python.command,
  [...python.prefixArgs, "-B", serverScript, ...passthroughArgs],
  {
    cwd: safeCwd,
    env: {
      ...process.env,
      PYTHONDONTWRITEBYTECODE: "1",
      PYTHONUNBUFFERED: "1",
      PYTHONUTF8: "1",
    },
    stdio: "inherit",
    windowsHide: true,
  },
);

const forwardSignal = (sig) => {
  if (!child.killed) {
    try {
      child.kill(sig);
    } catch {
      // Ignore already-exited child.
    }
  }
};

process.on("SIGINT", () => forwardSignal("SIGINT"));
process.on("SIGTERM", () => forwardSignal("SIGTERM"));

child.on("error", (err) => {
  process.stderr.write(`[${PLUGIN_LABEL}] Failed to start MCP server: ${err.message}\n`);
  process.exit(1);
});

child.on("exit", (code, signal) => {
  if (signal) {
    process.exit(1);
  }
  process.exit(code ?? 0);
});
