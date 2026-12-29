# Changelog

Each release has one section, `## 1.2.3`. `release.yml` uses it as the release notes.

## 2.6.0

- **Releases.** A tag such as `v1.2.3` starts `release.yml`: it checks the tag, runs the gate again, builds what ships, installs and starts exactly those files on Linux x86_64 and macOS arm64, and creates a draft release with checksums. You publish it. `docs/releasing.md` explains it.
- Agents may not push version tags or create, change or delete releases.

To update a project, see "Changing or updating the gate" in `README.md`. New files: `.github/workflows/release.yml` and `docs/releasing.md`.

## 2.5.0

- Pull requests must show a passing `./verify`, and explain code that changes without a test.
- Python installs only what a lock file names, checked by hash. Rust tests also run in the release build.
- Every module needs Dependabot, and Dependabot may change only dependencies. Vulnerabilities that do not fail the gate are listed.

## 2.4.0

- The gate fails when a test did not run or a finding is hidden, whatever hid it.
