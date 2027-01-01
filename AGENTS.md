# AGENTS.md — SteaMidra (SFF)

This repository is SteaMidra, a PyQt6 + QtWebEngine / CLI Steam library and
manifest-management app (Python). It targets Windows and Linux (including
AppImage/frozen builds). The release pipeline lives in
`.github/workflows/release.yml`.

## Mandatory rule: every change gets a new release

**Every code or user-facing change made by an AI agent must be shipped as a
new versioned release.** Do not leave completed changes unreleased, and do not
fold unrelated work into an existing published version. Unless the user asks
for a specific major/minor bump, increment the patch version (for example
`2.8.9` -> `2.8.10`).

### Release checklist (follow in order)

1. **Inspect the current state**
   - `git status` and `git diff` — understand what is being changed and do not
     overwrite unrelated user work.
   - Read `VERSION` in `sff/core/strings.py`, the top of `CHANGELOG.md`,
     `release-note.md`, and `git tag --sort=-v:refname | head`.
   - Pick the next version and confirm no existing tag/release uses it.

2. **Implement the change**
   - Preserve the GPL license headers and existing code style/comments.
   - Keep platform branches (`sys.platform == "win32"`, Linux/AppImage paths)
     working; do not assume Linux-only paths on Windows or vice versa.
   - Never commit API keys, tokens, decrypted secrets, or user Steam files.
   - Avoid new runtime dependencies unless they are added to the relevant
     requirements file(s) and the CI build workflow.

3. **Check for bugs before releasing (mandatory)**
   - Run at least:
     ```bash
     python3 -m compileall -q sff Main_gui.py Main.py
     git diff --check
     ```
   - Review the full diff for logic errors, undefined names, wrong imports,
     escaping mistakes in embedded JavaScript/Python strings, blocking network
     or disk work on the Qt GUI thread, and thread-safety issues.
   - Check platform-specific code paths (Windows/Linux) and frozen/AppImage
     path handling (`root_folder`, `sff_data_dir`, `saved_lua_dir`).
   - If the environment has the project dependencies installed, run the app's
     tests/smoke checks and any targeted tests you can (e.g. `pytest`/`unittest`
     discovery if present). If dependencies are missing, state that in your
     summary and rely on compilation plus focused code review.
   - Exercise or reason through the exact user flow you changed and adjacent
     flows (for imports: local `.lua`/archive, single import, bulk import,
     store add, DLC add; for UI/CSS: store page markup, hidden tabs, error and
     success states).
   - Verify there are no unintended files or debug artifacts in `git status`.
   - **Do not create the release tag or push if any bug/regression check fails.**

4. **Update release metadata**
   - Bump `VERSION = "X.Y.Z"` in `sff/core/strings.py`.
   - Add a new `## X.Y.Z` section at the top of `CHANGELOG.md` describing the
     user-facing changes (Fixed/Improved/etc.).
   - Rewrite `release-note.md` for the new version. This file is used as the
     GitHub Release body by `.github/workflows/release.yml`, so keep it concise,
     start with `SteaMidra X.Y.Z`, and list the key changes.
   - Make sure the version string, changelog heading, release-note heading, git
     tag, and commit message all agree.

5. **Commit and release**
   - Stage only the intended files and commit, e.g.:
     ```bash
     git add <changed files>
     git commit -m "Release X.Y.Z: <short summary>"
     ```
   - Create an annotated tag matching the release workflow trigger (`v*`):
     ```bash
     git tag -a vX.Y.Z -m "Release X.Y.Z"
     ```
   - Push the branch and tag so CI builds and publishes the release:
     ```bash
     git push origin HEAD
     git push origin vX.Y.Z
     ```
   - The `Build & Release` GitHub Actions workflow is triggered by pushed
     `v*` tags. It builds the Linux AppImage + zip and Windows zip + installer,
     then creates the GitHub Release using `release-note.md` as the body.
   - **Verify the release is actually being built/submitted**:
     ```bash
     gh run list --workflow=release.yml -L 3
     ```
     If no run appears for the new tag (tag-push triggering has occasionally
     not queued the run), start the same build explicitly:
     ```bash
     gh workflow run release.yml --ref vX.Y.Z
     ```
     Then verify both `build-linux` and `build-windows` succeed and the release
     exists with its assets:
     ```bash
     gh release view vX.Y.Z
     ```
   - If push credentials are unavailable in the current environment, do not
     fake a release: commit and tag locally and clearly report the exact
     remaining push commands for the user to run.
   - Never move or overwrite an already-pushed release tag. Use a new patch
     version instead.

## Useful project map

- `Main_gui.py` — Qt GUI entry point; `Main.py` — CLI entry point.
- `sff/core/strings.py` — `VERSION`, URLs, constants.
- `sff/gui/` — Qt GUI and `web_bridge.py`/`bridges/` QWebChannel bridge.
- `sff/gui/bulk_import.py` — local Lua/manifest import queue and depot prep.
- `sff/gui/bridges/download_bridge.py` — add/import/DLC bridge pipelines.
- `sff/lua/` — Lua parsing, providers, endpoints, manifest writer, quotas.
- `sff/manifest/` — manifest downloader and depot history lookup.
- `sff/store_plugin/` — Steam store/library page injection and RPC service.
- `sff/network/` — HTTP/Steam store/CDN helpers.
- `sff/core/storage/` — VDF/ACF/settings storage.
- `.github/workflows/release.yml` — tag-triggered build and GitHub release.

## Quick safety rules

- Treat the Steam install as user data: do not run destructive commands
  against a real Steam directory during verification.
- Prefer bounded network timeouts and cached/local lookups in import and
  store-page paths; never add a multi-second blocking request to a hot polling
  loop.
- Keep lazy loading for the large `sff/lua/fallback_depotkeys.json` database;
  parse it only when a fallback key lookup is actually required.
