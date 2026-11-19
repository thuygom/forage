#!/usr/bin/env node
import { accessSync, constants } from "node:fs";
import { readFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { startLinuxBrowser } from "./linux-bridge.js";

// Linux distributions ship Chromium under different names.
function findChromiumOnPath(): string | undefined {
  for (const dir of (process.env.PATH || "").split(":")) {
    for (const name of ["chromium", "chromium-browser", "google-chrome", "google-chrome-stable"]) {
      const candidate = join(dir, name);
      try {
        accessSync(candidate, constants.X_OK);
        return candidate;
      } catch {}
    }
  }
  return undefined;
}

const argv = process.argv.slice(2);
if (argv[0] === "nodejs") argv.shift();
if (argv[0] === "skill") {
  process.stdout.write(
    "Linux server compatibility backend: one invocation owns a temporary headless Chromium. Task Spaces and profiles do not persist between invocations. No desktop UI or personal profile import.\n\n",
  );
  process.stdout.write(
    await readFile(
      join(dirname(fileURLToPath(import.meta.url)), "ego-browser", "SKILL.md"),
      "utf8",
    ),
  );
} else if (argv.length) {
  process.stdout.write(
    "Usage: ego-browser-linux [nodejs] < script.js\n       ego-browser-linux skill\n",
  );
  process.exitCode = argv[0] === "--help" || argv[0] === "-h" ? 0 : 2;
} else {
  const executablePath =
    process.env.EGO_BROWSER_CHROMIUM || findChromiumOnPath();
  if (!executablePath) {
    process.stderr.write(
      "No Chromium found. Set EGO_BROWSER_CHROMIUM or put chromium, chromium-browser or google-chrome on PATH.\n",
    );
    process.exit(2);
  }
  const controller = new AbortController();
  let runtime: Awaited<ReturnType<typeof startLinuxBrowser>>;
  let exitCode: number | undefined;
  const stop = (code: number) => {
    exitCode = code;
    controller.abort();
    if (runtime) void runtime.close().finally(() => process.exit(code));
  };
  process.once("SIGTERM", () => stop(143));
  process.once("SIGINT", () => stop(130));
  const timeout = setTimeout(() => {
    process.stderr.write("ego-browser-linux command exceeded 120 seconds\n");
    stop(124);
  }, 120000);
  try {
    runtime = await startLinuxBrowser({
      executablePath,
      signal: controller.signal,
    });
    globalThis.ego = runtime.ego;
    process.env.EGO_BROWSER_STATE_DIR = join(runtime.profileDir, "sdk-state");
    const { runMain } = await import("./run.js");
    process.exitCode = await runMain({ argv });
  } catch (error) {
    process.stderr.write((error?.stack || String(error)) + "\n");
    process.exitCode = exitCode || 1;
  } finally {
    clearTimeout(timeout);
    if (runtime) {
      const { disposeBrowserRuntime } = await import("./browser-runtime.js");
      disposeBrowserRuntime(runtime.ego);
      await runtime.close();
    }
  }
}
