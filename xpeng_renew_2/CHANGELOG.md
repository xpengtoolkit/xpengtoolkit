# Changelog

Notable changes in each release of the XPENG credential renewal app. The version
numbers match the app version in `config.yaml` and the image tags published to
GHCR.

## 0.1.28 (2026-12-30)

- Home Assistant now shows this changelog on the app page and with app updates.
  The file was missing before, which is why no changelog appeared. No functional
  change.

## 0.1.27 (2026-12-30)

- Install from the published multi-arch GHCR image instead of building the
  Dockerfile on the Home Assistant host; a Home Assistant backup no longer
  carries the ~870 MiB image (issue #63).

## 0.1.26 (2026-12-26)

- Stop cleanly on SIGTERM/SIGINT (the Supervisor no longer kills the app with
  SIGKILL after its stop timeout; exit code 137 is gone).
- Replace the deprecated `config:rw` map entry with `homeassistant_config` at
  `/config`; paths are unchanged (issue #59).

## 0.1.25 (2026-12-23)

- Find the credentials binary sensor when its entity id was renamed (issue #57).

## 0.1.24 (2026-12-10)

- Keep the account password and solver token out of the browser child's process
  list and arguments; the browser child no longer inherits SUPERVISOR_TOKEN.
- New `allow_wake` option (default `true`), passed to the integration when the
  app creates the config entry (issue #39).
- Build pinned: base image by digest, `cryptography` fixed version, npm
  dependencies from the lockfile.

## 0.1.23 (2026-11-01)

- The last-run log is `<pair_dir>-last-run.log`, so the second slot no longer
  overwrites the first slot's log (issue #11).

## 0.1.22 (2026-10-31)

- A credential pair with a readable VIN is never imported into an unrelated
  single config entry; it creates its own entry instead (issue #18).
- A second app slot (`xpeng_renew_2`) for a second car on its own account: host
  port 8091, `pair_dir` `/config/xpeng-secrets-2`, the same worker image.

## 0.1.21 (2026-10-26)

- Multi-car support: a pair is imported into the entry whose title ends with its
  VIN suffix; the new `entry_id` option names one explicitly.
- The renewal and solver images are published to GHCR (amd64/arm64).
- The repository gained `docker-compose.yml` / `.env.example` for standalone
  Docker.

## 0.1.20 (2026-10-26)

- New `notify_on_success` option (default `true`): silence the success
  notification, which runs every ~100 minutes, while failures keep notifying
  (issue #12).

## 0.1.19 (2026-10-17)

- Version bump alongside integration 0.6.12 (on-demand credential minting); no
  app changes.

## 0.1.18 (2026-10-13)

- A `solver_url` that points at the solver's sidebar ingress panel
  (`http://<host>:8123/app/<slug>`) is corrected to the solver's own port
  (`http://<slug-with-hyphens>:8080`) instead of failing with HTTP 405.
- `/healthz` reports the correction as `configured.solver_url_note`.

## 0.1.17 (2026-10-13)

- A disabled config entry no longer counts as an installed entry, so the
  fresh-install bootstrap runs and `/healthz` does not report a silent install.

## 0.1.16 (2026-10-12)

- New `command_mode` option (`read_only`, `safe`, `charging`, `full`): the
  command permissions the integration starts with when the app creates the
  config entry. Matches the presets added in integration 0.4.20.

## 0.1.15 (2026-10-12)

- Fix creating the first config entry on integration 0.4.16: the app no longer
  sends `auth_method` to the `import_tokens` step, which refused it.

## 0.1.14 (2026-10-11)

- The app is its own clock: `renew_interval` (default 6000 s), a check for
  credentials that have already gone (default every 300 s), and `/healthz`
  reports the next renewal and why. No external automation is needed.

## 0.1.13 (2026-10-11)

- The first run now finishes the whole install: with no config entry, the app
  creates one by driving the integration's config flow after the renewal.

## 0.1.12 (2026-10-11)

- The import form defaults its token paths to the app's `pair_dir`, so a fresh
  install accepts the form instead of typing two container paths.

## 0.1.11 (2026-10-10)

- Default `solver_url` that resolves for a store install
  (`http://571f4c18-xpeng-slider-solver:8080`); first-run documentation.

## 0.1.10 (2026-10-10)

- Ask the Supervisor Core proxy for the response of `xpeng.import_credentials`
  (`?return_response`), which the service requires.

## 0.1.9 (2026-10-10)

- Request the Home Assistant API grant needed to import the fresh pair and send
  failure notifications.

## 0.1.8 (2026-10-10)

- Run the Guardian browser step headless inside the app.

## 0.1.7 (2026-10-10)

- Do not truncate the Guardian failure in the onboarding tool's own output.

## 0.1.6 (2026-10-10)

- Stop truncating the Guardian failure before it names the cause; report which
  browser and paths the launch used.

## 0.1.5 (2026-10-10)

- Keep the complete output of the last renewal run in
  `xpeng-renew-last-run.log` beside the pair.

## 0.1.4 (2026-10-10)

- Find Chromium on Linux (including `PLAYWRIGHT_BROWSERS_PATH`), not only in the
  macOS cache.

## 0.1.3 (2026-10-10)

- Launch Chromium the way a container needs (no sandbox, small `/dev/shm`).

## 0.1.2 (2026-10-10)

- Bundle `playwright-core` so the Guardian step can run.

## 0.1.1 (2026-10-10)

- Fix the certificate directory lookup in the vendored app: the login code
  reads the integration's certificates from `/config`.

## 0.1.0 (2026-10-10)

- First release: renews XPENG credentials unattended (login, slider captcha via
  the solver app, Guardian token) and imports the fresh pair into the
  integration.
