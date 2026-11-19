import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile, mkdtemp, rm, writeFile, chmod } from "node:fs/promises";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

// The real-browser test is skipped unless a Chromium is configured.
const executablePath = process.env.EGO_BROWSER_CHROMIUM || "";

test(
  "Linux native bridge drives the real SDK and releases its owned browser",
  {
    skip: !executablePath || !existsSync(executablePath),
    timeout: 90000,
  },
  async (t) => {
    const moduleUrl = new URL("../dist/src/linux-bridge.js", import.meta.url);
    assert.ok(existsSync(moduleUrl), "Linux native bridge must be built");
    const { startLinuxBrowser } = await import(moduleUrl.href);
    const stateDir = await mkdtemp(join(tmpdir(), "ego-linux-test-"));
    process.env.EGO_BROWSER_STATE_DIR = stateDir;
    const server = createServer((request, response) => {
      response.setHeader("Content-Type", "text/html; charset=utf-8");
      if (request.url.startsWith("/article")) {
        response.end(
          "<title>Local article</title><article><h1>Linux browser news</h1><p>The real browser submitted the search and opened this article.</p></article>",
        );
      } else if (request.url === "/cross-frame") {
        response.end(
          "<title>Cross frame</title><button onclick=\"this.textContent='Cross frame clicked'\">Cross frame action</button><p>Cross origin iframe evidence</p>",
        );
      } else if (request.url === "/frame") {
        response.end(
          "<title>Frame</title><button onclick=\"this.textContent='Frame clicked'\">Frame action</button><p>Iframe article evidence</p>",
        );
      } else {
        response.end(
          '<title>Search fixture</title><form action="/article"><label>Article query<input name="q" value="initial query"></label><button>Search articles</button></form><label><input id="only-news" type="checkbox">Only news</label><button id="apply-filters" disabled>Apply filters</button><button id="more-filters" aria-expanded="false">More filters</button><div id="news-tab" role="tab" aria-selected="false">News tab</div><label>Password<input type="password" value="fixture-secret"></label><iframe title="Article frame" src="/frame"></iframe><iframe title="Cross frame" src="http://localhost:' +
            server.address().port +
            '/cross-frame"></iframe><p style="margin-top:2200px">Below viewport article</p>',
        );
      }
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const baseUrl = `http://127.0.0.1:${server.address().port}`;
    const runtime = await startLinuxBrowser({ executablePath });
    globalThis.ego = runtime.ego;
    const { disposeBrowserRuntime } =
      await import("../dist/src/browser-runtime.js");
    const { taskSpace } = await import("../dist/src/helpers.js");
    t.after(async () => {
      disposeBrowserRuntime(runtime.ego);
      await runtime.close();
      delete globalThis.ego;
      delete process.env.EGO_BROWSER_STATE_DIR;
      await new Promise((resolve) => server.close(resolve));
      await rm(stateDir, { recursive: true, force: true });
    });
    const task = await taskSpace("Linux article search");
    const page = task.page("p1");
    await page.goto(baseUrl);
    const snapshot = await page.snapshot({ scope: "full_page" });
    assert.match(snapshot, /Article query/);
    assert.match(snapshot, /Iframe article evidence/);
    assert.match(snapshot, /Cross origin iframe evidence/);
    assert.match(snapshot, /Below viewport article/);
    const viewport = await page.snapshot();
    assert.doesNotMatch(viewport, /Below viewport article/);
    const controls = await page.snapshot({ scope: "full_page" });
    assert.match(controls, /checkbox "Only news"[^\n]*checked=false/);
    assert.match(controls, /button "Apply filters"[^\n]*disabled=true/);
    assert.match(controls, /button "More filters"[^\n]*expanded=false/);
    assert.match(controls, /tab "News tab"[^\n]*selected=false/);
    assert.match(
      controls,
      /textbox "Article query"[^\n]*value="initial query"/,
    );
    assert.doesNotMatch(controls, /fixture-secret/);
    await page.click("#only-news");
    await page.evaluate(() => {
      document.querySelector("#apply-filters").disabled = false;
      document
        .querySelector("#more-filters")
        .setAttribute("aria-expanded", "true");
      document.querySelector("#news-tab").setAttribute("aria-selected", "true");
    });
    await page.fill('input[name="q"]', "updated query");
    const changedControls = await page.snapshot({ scope: "full_page" });
    assert.match(changedControls, /checkbox "Only news"[^\n]*checked=true/);
    assert.doesNotMatch(
      changedControls,
      /button "Apply filters"[^\n]*disabled=true/,
    );
    assert.match(changedControls, /button "More filters"[^\n]*expanded=true/);
    assert.match(changedControls, /tab "News tab"[^\n]*selected=true/);
    assert.match(
      changedControls,
      /textbox "Article query"[^\n]*value="updated query"/,
    );
    assert.doesNotMatch(changedControls, /fixture-secret/);
    const interactive = await runtime.ego.snapshot({
      scope: "full_page",
      interactiveOnly: true,
    });
    assert.match(
      interactive.content,
      /textbox "Article query"[^\n]*value="updated query"/,
    );
    assert.doesNotMatch(interactive.content, /fixture-secret/);
    const refFor = (name, role = "button") => {
      const line = snapshot
        .split("\n")
        .find(
          (row) =>
            row.includes(role + " " + JSON.stringify(name)) &&
            row.includes("[ref="),
        );
      assert.ok(line, `snapshot must identify ${name}: ${snapshot}`);
      return "@" + line.match(/\[ref=(\d+)/)[1];
    };
    await page.click(refFor("Frame action"));
    assert.match(await page.snapshot({ scope: "full_page" }), /Frame clicked/);
    await page.click(refFor("Cross frame action"));
    assert.match(
      await page.snapshot({ scope: "full_page" }),
      /Cross frame clicked/,
    );
    // A frame keeps its id while Chromium replaces its cross-origin process.
    for (const origin of [
      baseUrl,
      `http://localhost:${server.address().port}`,
    ]) {
      await page.evaluate(
        (url) =>
          new Promise((resolve) => {
            const frame = document.querySelector('iframe[title="Cross frame"]');
            frame.onload = () => resolve(true);
            frame.src = url;
          }),
        origin + "/cross-frame",
      );
      assert.match(
        await page.snapshot({ scope: "full_page" }),
        /Cross frame action/,
      );
    }
    await page.fill(refFor("Article query", "textbox"), "Linux news");
    await page.click(refFor("Search articles"));
    await page.waitForURL(/\/article\?q=Linux/);
    assert.equal(await page.evaluate(() => document.title), "Local article");
    assert.match(
      await page.evaluate(() => document.querySelector("article").innerText),
      /real browser submitted/,
    );
    await assert.rejects(
      page.click(refFor("Search articles")),
      /[Ss]tale|[Uu]nknown ref/,
    );
    const screenshot = await page.screenshot({
      path: join(stateDir, "article.png"),
    });
    assert.deepEqual(
      (await readFile(screenshot)).subarray(0, 8),
      Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
    );
    await page.evaluate(() => {
      localStorage.setItem("test", "private");
    });
    const isolated = await taskSpace("Separate article context");
    await isolated.page("p1").goto(baseUrl);
    assert.equal(
      await isolated.page("p1").evaluate(() => localStorage.getItem("test")),
      null,
    );
    await assert.rejects(
      runtime.ego.handOffTaskSpace(),
      /[Uu]nsupported|headless/,
    );
    await runtime.close();
    assert.equal(existsSync(runtime.profileDir), false);
    assert.throws(() => process.kill(runtime.pid, 0), { code: "ESRCH" });
  },
);

test(
  "CLI termination during browser startup cleans its process group and profile",
  { timeout: 20000 },
  async () => {
    const directory = await mkdtemp(join(tmpdir(), "ego-linux-startup-test-"));
    const browser = join(directory, "slow-browser");
    const marker = join(directory, "started");
    await writeFile(
      browser,
      '#!/usr/bin/env bash\nfor arg in "$@"; do case "$arg" in --user-data-dir=*) profile="${arg#*=}";; esac; done\nprintf "%s\\n%s\\n" "$$" "$profile" > "$EGO_TEST_MARKER"\nexec sleep 60\n',
    );
    await chmod(browser, 0o755);
    const child = spawn(
      process.execPath,
      [new URL("../dist/out/linux.js", import.meta.url).pathname],
      {
        env: {
          ...process.env,
          EGO_BROWSER_CHROMIUM: browser,
          EGO_TEST_MARKER: marker,
        },
        stdio: ["pipe", "ignore", "ignore"],
      },
    );
    const closed = once(child, "close");
    let pid, profile;
    try {
      const deadline = Date.now() + 5000;
      while (!existsSync(marker) && Date.now() < deadline)
        await new Promise((resolve) => setTimeout(resolve, 20));
      assert.ok(existsSync(marker), "browser must begin startup");
      [pid, profile] = (await readFile(marker, "utf8")).trim().split("\n");
      child.kill("SIGTERM");
      await closed;
      assert.equal(
        existsSync(profile),
        false,
        "startup cancellation must remove the profile",
      );
      assert.throws(() => process.kill(Number(pid), 0), { code: "ESRCH" });
    } finally {
      child.kill("SIGKILL");
      if (pid) {
        try {
          process.kill(-Number(pid), "SIGKILL");
        } catch {}
      }
      if (profile) await rm(profile, { recursive: true, force: true });
      await rm(directory, { recursive: true, force: true });
    }
  },
);

test("Linux bridge reports a missing browser without pretending to launch", async () => {
  const moduleUrl = new URL("../dist/src/linux-bridge.js", import.meta.url);
  assert.ok(existsSync(moduleUrl), "Linux native bridge must be built");
  const { startLinuxBrowser } = await import(moduleUrl.href);
  await assert.rejects(
    startLinuxBrowser({ executablePath: "/missing/ego-test-chromium" }),
    /ENOENT|not found/,
  );
});
