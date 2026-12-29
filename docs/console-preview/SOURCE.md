# OpenCI shared UI source

## Build and test

Use Node.js 22. Run `node build.mjs` from the extracted directory. The build uses Node built-ins and local assets. It emits the switchable `index.html`, three product-specific `openci-*.html` files and `inline.html` for a narrow thread preview. Open any build directly from disk. Editing generated files will lose changes on the next build.

QA uses an existing local Playwright package and sandboxed Google Chrome at `/usr/bin/google-chrome`. Run `node check.cjs --test` with Playwright available to Node, or provide its absolute package directory.

```sh
PLAYWRIGHT_PATH=/path/to/node_modules/playwright node check.cjs --test
```

Tested with Node 22.23.5, Playwright 1.66.1 and Chrome 157. The checks use file URLs, an offline temporary profile, emulated touch and a clipboard stub. They compare all six pages of Map and List for every product, verify connector endpoints and exercise the preview in a sandboxed 728 × 740 frame. Use `--map` for the map checks alone. Screenshots and a SHA-256 manifest go to `captures/` only. The browser renders `mascots.png` from the actual switcher artwork, rail colors and product names. Rerunning the capture step replaces those files.

## Source map

- `build.mjs` assembles a single classic script and embeds the three original mascot SVGs, local icon sprite, fonts, licenses and content policy. Keep the preview wrapper at 740 px with transparent document roots. Its host scans even embedded data for viewport height units.
- `src/data.js` builds deterministic newest-first fixtures and uses a fixed clock.
- `src/components.js` renders the header, filters, tables and check order. `src/map.js` and `src/map.css` render the repository tree and position connectors. `src/detail.js` renders the evidence, timeline, history, review guidance and dialogs.
- `src/app.js` handles navigation, keyboard controls, copy actions, per-view state, theme switching and focus restoration. `src/style.css` contains the shared layout and product tokens.
- `assets/` contains `owl.svg`, `hummingbird.svg`, `fox.svg`, the two WOFF2 fonts, SVG icon definitions and licenses. See `DESIGN.md` for visual rules and attribution.

## Offline boundary

This is a local simulation. A live integration needs authorized, scoped data and an explicit mapping of product-specific evidence. The templates trust bundled fixtures. Treat external values as untrusted, use safe text rendering and validate identifiers before connecting a data source. Replace generated identifiers, times, diffs and history with returned evidence. Keep the latest drift check distinct from the latest run, including across filtering and pagination. A failed or inconclusive check stays unknown.

Preserve Terraform plan evidence, grouped Pulumi types and CloudFormation change set timestamps. Do not infer CloudFormation property diffs. Keep apply and destroy requests and their separate confirmations on GitHub. The files contain no credentials, write actions or live connectors.
