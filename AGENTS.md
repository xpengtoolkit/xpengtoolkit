# Agent notes

## Publishing identity - read this before pushing anything

Everything that leaves this machine is published as **xpengtoolkit**, never as the
maintainer's personal account. Commits are already configured locally as
`xpengtoolkit <xpengtoolkit@users.noreply.github.com>`; the risk is **authentication**,
because `gh` and the macOS keychain on the maintainer's Mac can belong to the personal
account instead.

Before any `git push`, tag or `gh release`, all of these must say `xpengtoolkit`:

```bash
git log -1 --format='%an <%ae> %cn <%ce>'
gh auth status
printf "protocol=https\nhost=github.com\n\n" | git credential fill | grep '^username='
```

If any of them does not, stop and ask. Never publish with a personal account or token
"just this once" - a release is publicly attributed to its creator. The full rule is
in [`.cursor/rules/publish-identity.mdc`](.cursor/rules/publish-identity.mdc).

## Conventions

- Tests are plain scripts, no pytest: `python3 tests/test_config_flow.py`. Some files
  also carry `unittest` classes, so `python3 -m unittest discover -s tests` runs those.
- Credentials never enter git: `custom_components/xpeng/certs/*.pem`,
  `xpeng_tokens.json` and `xpeng_tenant.json` are ignored. Check
  `git diff --cached --name-only` before committing.
- Releases: bump `custom_components/xpeng/manifest.json`, commit with a `0.6.x:` title,
  tag `0.6.x` — bare, no `v`: the `v`-prefixed tags stop at `v0.6.24`, so the bare
  form has been the convention since 0.6.25 — then
  `gh release create 0.6.x --title "<the commit title>" --notes-file <file>`. The
  companion app is versioned separately in `xpeng_renew/config.yaml`; a push touching
  `xpeng_renew/**` rebuilds its GHCR image automatically (`Renewal image` workflow), and
  both app slots install that published image (`image:` + `version`, no local build) -
  bump the version in the same push so the tag the Supervisor pulls exists.
  The same push adds a `## <version>` entry at the top of `xpeng_renew/CHANGELOG.md`
  (and its identical copy `xpeng_renew_2/CHANGELOG.md`): Home Assistant serves that
  file from `/store/addons/<slug>/changelog` and hides the Changelog link when it is
  missing. The heading is plain (`## 0.1.29`), never `## [0.1.29]` - the frontend
  cuts the file at the literal `# <version>` text. The solver app in
  `xpengtoolkit/slider-solver` follows the same rule with
  `slider_solver/CHANGELOG.md`.

  **Attach the release ZIP to every release.** `hacs.json` sets `zip_release: true`
  and `filename: xpeng.zip`, so the Marketplace and HACS install the integration from
  that asset - and the Marketplace's download count is GitHub's `download_count` of
  it. Build it with `python3 tools/build_release_zip.py --version 0.6.x` (writes
  `dist/xpeng.zip`; fails if the manifest disagrees with the tag), then
  `gh release create 0.6.x --title ... --notes-file <file> dist/xpeng.zip`. A release
  without the asset cannot be installed once its tag's `hacs.json` says
  `zip_release: true`. The zip must keep the integration files at its root
  (the Marketplace extracts it into `custom_components/xpeng/`) and never contains
  `__pycache__`, `*.pyc`, or certificate/token files.

  On this exFAT workspace `git add -A` occasionally misses the file you just wrote
  (git's stat cache cannot see the coarse mtime change). Re-run
  `git add custom_components/xpeng/manifest.json` explicitly and check
  `git show HEAD:custom_components/xpeng/manifest.json | grep version` before
  tagging - a release whose manifest still says the previous version makes HACS
  offer the update forever.
- Translations: `translations/en.json` is the runtime source of truth and
  `strings.json` the reviewed copy; a test keeps them identical. Every other
  `translations/<lang>.json` must carry the same 348 keys - run
  `python3 tools/check_translations.py` after touching any of them, and
  `python3 tests/test_translations.py` (also part of the normal suite). Rules and
  the language list: `docs/TRANSLATIONS.md`.
- Entity names: set a translation key, never `_attr_name` (it wins over the
  translation and freezes the name in English). Entity ids are pinned to the
  English name by `XPengEntity.suggested_object_id` via `entity_names.py`, so a
  translated name must never change an id; do not add a placeholder to an
  English entity name.
