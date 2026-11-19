# ego-lite-linux

A Linux compatibility runtime for the [ego-browser SDK](https://github.com/citrolabs/ego-lite) (CitroLabs, MIT). The open-source SDK expects the proprietary Ego Lite desktop browser to inject `globalThis.ego`. This copy replaces that binding with standard Chrome DevTools Protocol over a local process pipe, so the SDK drives a headless Chromium on a Linux host. It is not the Ego Lite desktop application.

Forage uses it as the `ego_lite` crawler: an explicit, bounded way to capture a page or fill a search form in a temporary browser.

## Provenance

- Upstream: `citrolabs/ego-lite` at `bacaece43900e8ca68eea3b6f1663835ea38df9e` (2026-11-04). `package/ego-browser` and `skills/ego-browser` are upstream code, unchanged apart from the Linux files below. The MIT license is in [LICENSE](LICENSE).
- Added for Linux: `package/ego-browser/src/linux-bridge.ts`, `linux-cli.ts`, `linux-bridge.test.mjs`, the `linux.js` bundle step in `scripts/build.mjs`, `scripts/ego-browser-linux` and [docs/linux-server.md](docs/linux-server.md).
- `docs/native-*.md` and `docs/ego-browser-skill-command.md` are upstream references for the `globalThis.ego` contract.
- Not included: the upstream desktop app, its plugins and CI, and anything specific to a private website integration.

## Build and run

Node 22 or newer and a Chromium are required.

```bash
cd external/ego-lite-linux/package/ego-browser
CI=true npm ci        # CI=true skips the upstream git-hook installer
npm run build         # writes dist/out/linux.js
cd ../..
EGO_BROWSER_CHROMIUM=/usr/bin/chromium ./scripts/ego-browser-linux nodejs <<'JS'
const task = await taskSpace('Read an article');
const page = task.page('p1');
await page.goto('https://example.com');
console.log(await page.snapshot({scope: 'full_page'}));
JS
```

`EGO_BROWSER_CHROMIUM` selects the browser; without it the launcher looks for `chromium`, `chromium-browser` or `google-chrome` on `PATH`. `EGO_BROWSER_NODE` selects the Node binary. `scripts/ego-browser-linux skill` prints the SDK guide.

Details, limits and test commands: [docs/linux-server.md](docs/linux-server.md).
