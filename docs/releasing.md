# Releasing

You start a release with a tag and approve it by publishing the draft. Agents may prepare one, but may not push the tag or publish.

## Once per project

Each module needs a `smoke-test.sh` in its folder, next to `Cargo.toml`, `pyproject.toml`, `pom.xml` or `package.json`. It starts the product and checks one real result. It runs with Bash in an empty folder that holds only the installed release files, and gets the path of the repository as `$1`, for example to read samples:

```bash
#!/usr/bin/env bash
./my-program "$1/samples/basic" | grep "Files checked: 2"
```

It runs first without the product, and must fail then. Whatever it leaves running, such as a server, is stopped when it ends.

| Module | What ships | In the smoke test |
|---|---|---|
| rust, a program | `.tar.gz` for Linux x86_64, with the programs, `README.md` and the licence | `./my-program` |
| rust, a library | `.crate`, the source that crates.io takes | the unpacked source |
| python | a wheel, only for pure Python | the commands are on the `PATH`, `python` has the package |
| java | the `.jar` files from `target/` | `java -jar my-app-1.2.3.jar` |
| javascript | the `.tgz` from `npm pack`, after `npm run build` if there is one | the commands are on the `PATH`, `node_modules/` has the package |
| no module (agent-harness) | the source | the unpacked source |

Everything is built and tested on Linux x86_64, where servers run. If a module has several archives, each is unpacked into a folder named after it.

What is not supported is refused, not left out:

- **Rust:** if a workspace has programs, they ship and its libraries don't. For a helper such as `xtask`, set `publish = false` in its `Cargo.toml`. If every program has that setting, all of them ship. A `cdylib` or `staticlib`, and a program with `required-features`, cannot be released yet.
- **Python:** the smoke test has only the packages your wheel asks for, in the locked versions. One from the `dev` extra is missing there, as it is for your users.
- **Java:** every Maven module needs the version of the tag. Only `jar` and `pom` packaging work.
- **JavaScript:** no npm `workspaces`. List each package as a module in `harness.yaml`.

## Cut a release

1. In a normal pull request, set the new version in the project's own file (`Cargo.toml` and `Cargo.lock`, `pyproject.toml`, `pom.xml`, `package.json`, or `.harness/VERSION` for agent-harness) and add a section `## 1.2.3` to `CHANGELOG.md`. All modules share one version.
2. Try it on your machine, Linux or Mac: `python3 .harness/release.py try v1.2.3`
3. Merge the pull request and wait until the gate on `main` is green.
4. Optional dry run on GitHub. It does everything except create the release:
   `gh workflow run release.yml -f tag=v1.2.3`
5. Push the tag:

   ```bash
   git switch main && git pull
   git tag v1.2.3 && git push origin v1.2.3
   ```

6. When the Release run is green, open the draft under **Releases**. Read the notes, compare the files with `SHA256SUMS`, and publish it.

The run refuses a tag that is not `v` and three numbers, is not on `main`, whose gate did not pass, that differs from the project's version, or that has no section in `CHANGELOG.md`. Then nothing is created. If the cause was temporary, run it again on GitHub. Otherwise fix it in a pull request and use the next version.

To check a whole downloaded release: `python3 .harness/release.py verify v1.2.3 FOLDER`. It refuses files that are missing, changed, or not made by `release.yml` from that tag. Your users can run `gh attestation verify FILE --repo OWNER/REPO`.

GitHub signs only in public repositories, or with Enterprise Cloud. In a private one the notes say that nothing is signed, and `verify` refuses. Then only the checksums are left: put the file beside `SHA256SUMS` and run `shasum -a 256 --check --ignore-missing SHA256SUMS`. They show damage, not who made the file.

## Roll back

Never move a tag or replace a file in a published release: people may have it already.

1. Send people back to the last good version: `gh release edit v1.2.2 --latest`
2. Mark the bad one: `gh release edit v1.2.3 --prerelease --notes "Do not use: <reason>. Use v1.2.2."`
3. Revert or fix the cause in a pull request, and release it as v1.2.4.

A draft that you never published can go: `gh release delete v1.2.3 --cleanup-tag`.

## Good to know

- A Linux program needs a glibc at least as new as the one on GitHub's `ubuntu-latest`.
- An npm package installs the newest dependencies its `package.json` allows, not the ones in your lock file.
- `.harness/ruleset-tags.json` of the template stops anybody from moving or deleting a `v*` tag. Import it under Settings, Rules, Rulesets. After that `--cleanup-tag` above no longer works.
- Whoever may push to the repository can push a tag. A tag that is not on `main` would run its own copy of `release.yml`, so protect tags in the repository settings when others have access.
