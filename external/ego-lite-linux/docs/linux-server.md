# Linux runtime

This directory runs the MIT-licensed ego-browser SDK on a Chromium installed on the host. It replaces the documented `globalThis.ego` bindings with Chrome DevTools Protocol over a local process pipe. The upstream desktop browser is proprietary and is not rebuilt here.

```bash
scripts/ego-browser-linux nodejs <<'JS'
const task = await taskSpace('Read a public article');
const page = task.page('p1');
await page.goto('https://docs.python.org/3/whatsnew/3.14.html');
console.log(await page.snapshot({scope:'full_page'}));
console.log(await page.evaluate(() => document.querySelector('[role="main"]').innerText));
JS
```

Use the normal upstream Page API for `fill`, `click`, `press`, `mouse`, `keyboard`, `waitForSelector`, `evaluate`, screenshots and tabs. Avoid declaring a top-level variable named `snapshot`: that is an injected v1 helper. Put a complete multi-step task into one invocation.

## Configuration

| Item | How |
| --- | --- |
| Launcher | `scripts/ego-browser-linux` |
| Node | `node` on `PATH` (22+), or `EGO_BROWSER_NODE` |
| Chromium | `EGO_BROWSER_CHROMIUM`, else `chromium`, `chromium-browser`, `google-chrome` on `PATH` |
| Build | `CI=true npm --prefix package/ego-browser ci && npm --prefix package/ego-browser run build` |
| Test | `npm --prefix package/ego-browser test` (set `EGO_BROWSER_CHROMIUM` to also run the real-browser tests) |

## Behavior and limits

- Each invocation owns a temporary browser profile and its process group. Task Spaces map to isolated Chromium browser contexts. State lasts until that invocation ends. No user browser profile is opened.
- The launcher limits an invocation to 120 seconds and cleans up on completion, error or TERM/INT, including cancellation during startup.
- Chromium runs with `--no-sandbox` when the process is root. Do not treat this process isolation as a security sandbox.
- Full-page, viewport and subtree snapshots are derived from the Accessibility tree and DOM geometry, including same-process and cross-origin iframes. Refs keep backend-node and frame identity. Detached iframe sessions are discarded when Chromium replaces a renderer. Snapshots include control states and Accessibility values; Chromium masks password values. Ambiguous subtree roots fail instead of selecting another frame.
- Not implemented: the proprietary browser's anti-detection patches, desktop Space UI, native user handoff, Chrome profile migration, and persistence across invocations. Login and CAPTCHA bypass are out of scope.

## Verification (2026-11-06)

In the full source repository at `bacaece` the upstream baseline passes 609 tests and the Linux additions bring it to 612. This directory omits the two upstream tests that read the repository layout (CI workflow guards and plugin symlinks); the remaining 600 pass with none skipped on Node 22.23 with Chrome (`npm test`, which includes build and type checking). Real-Chromium tests cover search-form input, article navigation and extraction, same-origin and cross-origin iframe ref actions, viewport filtering, screenshot bytes, isolated storage, stale refs, missing executables and termination during startup. A live capture of Python's 3.14 release notes returned the article body and a rendered screenshot.

## Use from Forage

`core/ego_lite.py` starts this launcher, sends a fixed capture script with the request as JSON data, and returns a `CrawlResult`. Caller strings are never executed. Only `click`, `fill`, `press`, `wait_for` and `wait` actions are accepted, at most 20 per call, and the usual robots and politeness checks apply first. Set `EGO_BROWSER_COMMAND` to use a launcher elsewhere.
