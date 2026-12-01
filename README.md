# Glade Homebrew tap

This is the official Homebrew tap for the [Glade CLI](https://glade.sh).
The first formula will follow the first stable Glade release with support for
Homebrew-managed installations. Until that formula is merged, use the
[Glade installer](https://glade.sh/guide/installation).

## Install Glade

Once the formula is published, tap the repository and install `glade-cli`.
Homebrew 6 or newer requires the formula trust step.

```sh
brew tap glade-sh/tap
brew trust --formula glade-sh/tap/glade-cli
brew install glade-sh/tap/glade-cli
glade version
```

The formula installs the same stable executable, LWC toolchain, and VS Code
extension bundle as the shell installer. It provides the `glade` command,
which conflicts with the GNOME `glade` formula.

The package targets Apple Silicon and Intel on macOS 15 or newer, and arm64 and
x86_64 on Linux. The Linux test baseline is Ubuntu 24.04 with glibc. Homebrew
lists Intel macOS as [Tier 3](https://docs.brew.sh/Support-Tiers). Its Node
dependency may build from source.

## Upgrade or uninstall

```sh
brew update && brew upgrade glade-cli
```

`brew update` refreshes the formula catalog and `brew upgrade glade-cli`
installs the new version. `glade update` prints the Homebrew upgrade command.
Run `glade editor install vscode --force` to update an installed editor
extension from the new bundle.

If you previously installed Glade with the shell installer, check which
executable your shell finds:

```sh
type -a glade
"$(brew --prefix glade-cli)/bin/glade" version
```

Put Homebrew's bin directory ahead of `~/.local/bin` in your PATH if the old
copy comes first. Check again in a new terminal before retiring the old copy.

```sh
brew uninstall glade-cli
```

Glade keeps project data, plugins, and configuration in their existing locations.

## Maintainer workflow

The bot reads the stable downloads index and verifies each supported archive
against the immutable GitHub release and its attestations. It proposes only
the formula release fields. Homebrew checks the archive against the pinned
SHA-256 on install.

- Install a GitHub App on this repository only. Give it write access to
  Contents and Pull requests. Set repository variable `TAP_APP_ID` and
  Actions secret `TAP_APP_PRIVATE_KEY`.
- Require an up-to-date pull request, one maintainer approval, and the
  `Formula provenance` and `Package tests` checks on `main`.
- To run the update immediately after the stable channel advances, dispatch
  `update-formula.yml` on `main`. GitHub pauses public repository schedules
  after 60 days of inactivity. Re-enable the workflow and dispatch once if
  that happens.
- For a manual update, use a clean branch from current `main`, authenticate
  the GitHub CLI, and run `python3 scripts/update_formula.py`. Review the
  diff, commit the formula, and open a pull request. The same required
  checks apply.

The v0.3.18 formula under `rehearsal/` supplies the initial upgrade baseline.
When launching, publish only after a stable release recognizes Homebrew
ownership and the candidate passes the native upgrade matrix. After merge,
dispatch `package.yml` on `main` to verify a clean install from the public tap.
Rerun the updater to confirm it reports no change.

Keep a failing formula PR unmerged. For a packaging defect in a merged formula,
increment its Homebrew `revision` and verify the upgrade. For an upstream
archive defect, publish a newer Glade release. Keep the original archive
bytes and checksums intact.
