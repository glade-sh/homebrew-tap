#!/usr/bin/env bash
# Run on an isolated Homebrew runner. Supply only the baseline to rehearse
# the initial formula, or supply a candidate to exercise an actual upgrade.
set -Eeuo pipefail
umask 022

die() {
  printf 'package test: %s\n' "$*" >&2
  exit 1
}

trap 'printf "package test: line %s exited with status %s\n" "$LINENO" "$?" >&2' ERR

[[ $# == 1 || $# == 2 ]] || die "usage: $0 <base Formula> [candidate Formula] | --public"
public=false
candidate=
if [[ $# == 1 && "$1" == --public ]]; then
  public=true
else
  [[ -s "$1" ]] || die "missing base Formula"
  base="$(cd "$(dirname "$1")" && pwd -P)/$(basename "$1")"
  if [[ $# == 2 ]]; then
    [[ -s "$2" ]] || die "missing candidate Formula"
    candidate="$(cd "$(dirname "$2")" && pwd -P)/$(basename "$2")"
  fi
fi
fixtures="$(cd "$(dirname "${BASH_SOURCE[0]}")/fixtures" && pwd -P)"

export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_ANALYTICS=1
# Keep shared test dependencies (including Brew's Python) between uninstall and reinstall.
export HOMEBREW_NO_AUTOREMOVE=1
unset GLADE_HOME GLADE_ROOT GLADE_VSCODE_VSIX GLADE_ALLOW_PROJECT_TOOLCHAIN GLADE_UPDATE_ALLOW_SHELL GLADE_NODE
brew_version="$(brew --version)"
brew_major="$(awk 'NR == 1 {split($2, version, "."); print version[1]}' <<< "$brew_version")"
[[ "$brew_major" =~ ^[0-9]+$ ]] || die "could not determine Homebrew version: $brew_version"
brew_prefix="$(brew --prefix)"
cellar="$(brew --cellar)"
[[ ! -e "$cellar/glade-cli" && ! -e "$cellar/glade" ]] ||
  die "use a runner without glade-cli or glade installed"
[[ ! -e "$brew_prefix/bin/glade" && ! -L "$brew_prefix/bin/glade" ]] ||
  die "use a runner without glade in the Homebrew bin directory"

tmp="$(mktemp -d "${TMPDIR:-/tmp}/glade-homebrew.XXXXXX")"
tmp="$(cd "$tmp" && pwd -P)"
tap="glade-package/test-$(tr '[:upper:]' '[:lower:]' <<< "${tmp##*.}")"
formula="$tap/glade-cli"
standin="$tap/glade"
cli="$brew_prefix/bin/glade"
tapped=false
trusted=false
server_pid=
read_only_share=

stop_server() {
  if [[ -n "$server_pid" ]]; then
    kill "$server_pid" 2>/dev/null || true
    wait "$server_pid" 2>/dev/null || true
    server_pid=
  fi
}

cleanup() {
  stop_server
  if [[ -n "$read_only_share" ]]; then
    chmod -R u+w "$read_only_share" || true
  fi
  if $tapped; then
    if [[ -d "$cellar/glade-cli" ]]; then
      brew uninstall --force "$formula" || true
    fi
    if [[ -d "$cellar/glade" ]]; then
      brew uninstall --force "$standin" || true
    fi
    brew untap "$tap" || true
  fi
  if $trusted; then
    if $public; then
      brew untrust --formula "$formula" || true
    else
      brew untrust --tap "$tap" || true
    fi
  fi
  rm -rf "$tmp"
}
trap cleanup EXIT

glade_env=(env "HOME=$tmp/home" "XDG_CONFIG_HOME=$tmp/config" "XDG_DATA_HOME=$tmp/data"
  "XDG_CACHE_HOME=$tmp/cache" "PATH=$brew_prefix/bin:$PATH")

run_glade() {
  "${glade_env[@]}" "$@"
}

commit_tap() {
  git -C "$1" add Formula
  git -C "$1" -c user.name="Glade package tests" -c user.email="package-tests@example.invalid" \
    -c commit.gpgsign=false commit --quiet -m "$2"
}

keg_path() {
  local prefix
  prefix="$(brew --prefix "$formula")"
  (cd "$prefix" && pwd -P)
}

stable_version() {
  brew info --json=v2 "$formula" | python3 -c '
import json, sys
print(json.load(sys.stdin)["formulae"][0]["versions"]["stable"].removeprefix("v"))
'
}

assert_version() {
  local entrypoint="$1" version="$2"
  run_glade "$entrypoint" version --json > "$tmp/version.json"
  python3 - "$tmp/version.json" "$version" <<'PY'
import json
import platform
import sys

report = json.load(open(sys.argv[1], encoding="utf-8"))
data = report["data"]
assert report["status"] == "passed", report
assert data["version"].removeprefix("v") == sys.argv[2], report
assert data["os"] == platform.system().lower(), report
arch = {"x86_64": "amd64", "arm64": "arm64", "aarch64": "arm64"}
assert data["arch"] == arch[platform.machine()], report
PY
}

assert_root() {
  local expected="$1"
  shift
  if ! run_glade "$@" toolchain status --json > "$tmp/toolchain.json"; then
    cat "$tmp/toolchain.json" >&2
    return 1
  fi
  python3 - "$tmp/toolchain.json" "$expected" <<'PY'
import json
from pathlib import Path
import sys

report = json.loads(Path(sys.argv[1]).read_text())
assert report["ok"] is True, report
assert Path(report["path"]).resolve(strict=True) == Path(sys.argv[2]).resolve(strict=True), report
PY
}

assert_macos_target() {
  if [[ "$(uname -s)" == Darwin ]]; then
    local minos
    minos="$(otool -l "$1" | awk '$1 == "minos" {print $2}')"
    [[ "$minos" == 15.0 ]] || die "expected Mach-O minos 15.0, got: $minos"
  fi
}

smoke_apex() {
  if ! run_glade "$cli" doctor --project "$project" --json > "$tmp/doctor.json"; then
    cat "$tmp/doctor.json" >&2
    return 1
  fi
  run_glade "$cli" test --project "$project" --class PackageSmokeTest --method adds \
    --json --no-progress > "$tmp/test.json"
  python3 - "$tmp/doctor.json" "$tmp/test.json" <<'PY'
import json
from pathlib import Path
import sys

doctor, result = [json.loads(Path(path).read_text()) for path in sys.argv[1:]]
assert doctor["parserOK"] is True, doctor
assert doctor["toolchainOK"] is True, doctor
summary = result["summary"]
assert summary["total"] == summary["passed"] == 1, summary
assert not any(summary.get(key, 0) for key in ("failed", "errors", "unsupported")), summary
test, = result["tests"]
assert (test["className"], test["methodName"]) == ("PackageSmokeTest", "adds"), test
PY
}

smoke_lwc() {
  local ready="$tmp/ready.json" log="$tmp/lwc.log" url
  local server_env=("${glade_env[@]}")
  if $public || [[ -n "$candidate" ]]; then
    # The launcher must use the formula's Node even when PATH contains one.
    mkdir "$tmp/node-shadow"
    printf '#!/bin/sh\nexit 97\n' > "$tmp/node-shadow/node"
    chmod +x "$tmp/node-shadow/node"
    server_env+=("PATH=$tmp/node-shadow:$brew_prefix/bin:$PATH")
  else
    # Exercise the rehearsal launcher's Node fallback without runner-provided Node.
    mkdir "$tmp/empty-bin"
    server_env+=("PATH=$tmp/empty-bin")
  fi
  # Start the binary through the package entrypoint and retain the actual server PID.
  "${server_env[@]}" "$cli" dev lwc --project "$project" --addr 127.0.0.1:0 \
    --ready-file "$ready" > "$log" 2>&1 &
  server_pid=$!
  for ((attempt = 0; attempt < 300; attempt++)); do
    [[ ! -s "$ready" ]] || break
    kill -0 "$server_pid" 2>/dev/null || break
    sleep 0.1
  done
  if [[ ! -s "$ready" ]]; then
    cat "$log" >&2
    die "dev lwc failed to become ready"
  fi
  url="$(python3 - "$ready" <<'PY'
import json
import re
import sys

url = json.load(open(sys.argv[1], encoding="utf-8"))["url"]
assert re.fullmatch(r"http://127\.0\.0\.1:[1-9]\d*", url), url
print(url)
PY
)"
  if ! curl --noproxy '*' -sS --fail-with-body --max-time 90 -H 'X-Glade-Client: 1' \
    "$url/lightning/modules/c/packageBadge/packageBadge.js" > "$tmp/compiled.js"; then
    cat "$tmp/compiled.js" "$log" >&2
    die "dev lwc failed to serve the compiled fixture"
  fi
  grep -q 'registerComponent' "$tmp/compiled.js"
  stop_server
}

smoke_vsix() {
  run_glade "$cli" editor doctor vscode --json > "$tmp/editor.json"
  python3 - "$tmp/editor.json" "$share/editor/vscode-glade.vsix" <<'PY'
import json
from pathlib import Path
import sys
from zipfile import ZipFile

report = json.loads(Path(sys.argv[1]).read_text())["bundledVsix"]
assert report["exists"] is True, report
assert Path(report["path"]).resolve(strict=True) == Path(sys.argv[2]).resolve(strict=True), report
with ZipFile(report["path"]) as vsix:
    assert vsix.testzip() is None
    extension = json.loads(vsix.read("extension/package.json"))
    assert (extension["publisher"], extension["name"]) == ("glade", "vscode-glade")
PY
}

assert_state() {
  diff -r "$tmp/state/plugins" "$tmp/home/.glade/plugins"
  cmp "$tmp/state/glade.yml" "$project/glade.yml"
  cmp "$tmp/state/sfdx-project.json" "$project/sfdx-project.json"
  diff -r "$tmp/state/force-app" "$project/force-app"
}

smoke_update() {
  local entrypoint flag output allow
  local args
  mkdir "$tmp/blocked-commands"
  cat > "$tmp/blocked-commands/curl" <<'SH'
#!/bin/sh
echo "$0" >> "$PACKAGE_UPDATE_COMMANDS"
exit 93
SH
  cp "$tmp/blocked-commands/curl" "$tmp/blocked-commands/brew"
  chmod +x "$tmp/blocked-commands/"*
  for entrypoint in "$cli" "$binary"; do
    for flag in update dry-run; do
      args=(update)
      [[ "$flag" != dry-run ]] || args+=(--dry-run)
      for allow in 0 1; do
        output="$(run_glade env "PATH=$tmp/blocked-commands:$brew_prefix/bin:$PATH" \
          "PACKAGE_UPDATE_COMMANDS=$tmp/update-commands" "GLADE_UPDATE_ALLOW_SHELL=$allow" \
          "$entrypoint" "${args[@]}" 2>&1)" ||
          die "$entrypoint $flag failed: $output"
        printf '%s\n' "$output"
        grep -Fq 'brew upgrade glade-cli' <<< "$output" ||
          die "$entrypoint $flag did not direct the user to brew upgrade"
        [[ ! -e "$tmp/update-commands" ]] || die "$entrypoint $flag invoked the installer or brew"
      done
    done
  done
}

check_conflict() {
  # Install a local, dependency-free glade keg. Core's real glade Formula
  # resolves to the same Cellar and linked-keg paths as this stand-in.
  brew info --json=v2 homebrew/core/glade > /dev/null
  mkdir "$tmp/glade-1.0"
  printf '#!/bin/sh\necho "core glade stand-in"\n' > "$tmp/glade-1.0/glade"
  chmod +x "$tmp/glade-1.0/glade"
  tar -czf "$tmp/glade-1.0.tar.gz" -C "$tmp" glade-1.0
  local sha
  sha="$(shasum -a 256 "$tmp/glade-1.0.tar.gz" | awk '{print $1}')"
  cat > "$tap_dir/Formula/glade.rb" <<RUBY
class Glade < Formula
  desc "Local stand-in for the core Glade executable"
  homepage "https://formulae.brew.sh/formula/glade"
  url "file://$tmp/glade-1.0.tar.gz"
  sha256 "$sha"
  license "MIT"

  def install
    bin.install "glade"
  end
end
RUBY
  commit_tap "$tap_dir" "Add core conflict stand-in"
  brew install "$standin"
  [[ "$("$cli")" == "core glade stand-in" ]] || die "stand-in is not linked"
  if brew install "$formula" > "$tmp/conflict.log" 2>&1; then
    die "glade-cli installed while glade was linked"
  fi
  sed 's/^/  /' "$tmp/conflict.log"
  grep -q 'conflicting formulae are installed' "$tmp/conflict.log"
  grep -Eq 'brew unlink (homebrew/core/)?glade([[:space:]`]|$)' "$tmp/conflict.log"
  [[ "$("$cli")" == "core glade stand-in" ]] || die "the failed installation replaced glade"
  brew uninstall "$standin"
}

check_checksum() {
  python3 - "$candidate" "$tap_dir/Formula/glade-cli.rb" <<'PY'
from pathlib import Path
import re
import sys

candidate, destination = map(Path, sys.argv[1:])
text, count = re.subn(r'(["\'])\b[0-9a-fA-F]{64}\b\1', lambda m: m[1] + ("0" * 64) + m[1], candidate.read_text())
assert count, "expected checksums in the candidate Formula"
destination.write_text(text)
PY
  commit_tap "$tap_dir" "Corrupt candidate checksums"
  if HOMEBREW_CACHE="$tmp/bad-cache" brew install "$formula" > "$tmp/checksum.log" 2>&1; then
    die "Homebrew accepted a deliberately wrong checksum"
  fi
  sed 's/^/  /' "$tmp/checksum.log"
  grep -Eiq 'SHA.?256.*mismatch|checksum.*mismatch|reports different checksum:' "$tmp/checksum.log"
  [[ ! -e "$cli" && ! -L "$cli" ]] || die "checksum failure left Glade linked"
}

init_project() {
  project="$tmp/project"
  cp -R "$fixtures/package-project" "$project"
  run_glade "$cli" init --project "$project" --yes --force
}

audit_formula() {
  # This archive-only tap groups platform URLs in a stable block without a head spec.
  local layout_cop=FormulaAudit/ComponentsRedundancy
  brew style --except-cops "$layout_cop" "$formula"
  brew audit --formula --except-cops "$layout_cop" "$formula"
}

# Hosted Intel images can link framework Python into Brew's prefix. Prepare
# Node's source-build dependency at its opt path without altering those links.
if [[ "${GITHUB_ACTIONS:-}" == true && "$(uname -s)" == Darwin && "$(uname -m)" == x86_64 ]]; then
  # The hosted image's OpenSSL 1.1 executable can block the OpenSSL 3 dependency.
  legacy_openssl="$brew_prefix/bin/openssl"
  if [[ -L "$legacy_openssl" && "$legacy_openssl" -ef "$brew_prefix/opt/openssl@1.1/bin/openssl" ]]; then
    mv "$legacy_openssl" "$tmp/openssl-runner-link"
  fi
  echo "Prepare Brew's Python for the Intel Node source build"
  brew install --skip-link python@3.13
  "$(brew --prefix python@3.13)/bin/python3.13" --version
fi

if $public; then
  tap=glade-sh/tap
  formula="$tap/glade-cli"
  standin="$tap/glade"
  cd "$tmp"
  tap_dir="$(brew --repo "$tap")"
  [[ ! -e "$tap_dir" && ! -L "$tap_dir" ]] || die "public tap must start untapped"
  brew tap "$tap"
  tapped=true
  origin="$(git -C "$tap_dir" config --local --get remote.origin.url)"
  [[ "${origin%.git}" == https://github.com/glade-sh/homebrew-tap ]] ||
    die "unexpected public tap origin: $origin"
  if ((brew_major >= 6)); then
    brew trust --formula "$formula"
    trusted=true
  fi
  brew install "$formula"
  share="$(keg_path)/libexec/share/glade"
  assert_version "$cli" "$(stable_version)"
  assert_root "$share" "$cli"
  init_project
  smoke_apex
  smoke_lwc
  smoke_vsix
  brew test "$formula"
  echo "Public Homebrew install passed"
  exit 0
fi

mkdir -p "$tmp/tap/Formula" "$tmp/home/.glade/plugins/package-smoke" "$tmp/config" "$tmp/data" "$tmp/cache"
cp "$base" "$tmp/tap/Formula/glade-cli.rb"
git -C "$tmp/tap" init --quiet
commit_tap "$tmp/tap" "Previous Glade Formula"
brew tap "$tap" "$tmp/tap"
tapped=true
if ((brew_major >= 6)); then
  brew trust --tap "$tap"
  trusted=true
fi
tap_dir="$(brew --repo "$tap")"

cd "$tmp"
echo "Install the previous Formula"
brew install "$formula"
old_keg="$(keg_path)"
assert_macos_target "$old_keg/libexec/bin/glade"
if [[ "${BOOTSTRAP:-false}" == true ]]; then
  old_version=0.3.18
else
  old_version="$(stable_version)"
fi
assert_version "$cli" "$old_version"
cp -R "$old_keg/libexec/share/glade" "$tmp/stale-shell"
mkdir -p "$tmp/home/.local/bin"
cp "$old_keg/libexec/bin/glade" "$tmp/home/.local/bin/glade"
resolved="$(run_glade env "PATH=$tmp/home/.local/bin:$brew_prefix/bin:$PATH" sh -c 'command -v glade')"
[[ "$resolved" == "$tmp/home/.local/bin/glade" ]] || die "shell did not prefer the old standalone executable"
resolved="$(run_glade sh -c 'command -v glade')"
[[ "$resolved" == "$cli" ]] || die "shell did not prefer the Homebrew executable after reordering PATH"

init_project
cat > "$tmp/home/.glade/plugins/installed.json" <<'JSON'
{"version":1,"plugins":[{"name":"package-smoke","version":"1.0.0","commands":["package-smoke"]}]}
JSON
printf 'preserve user plugin files\n' > "$tmp/home/.glade/plugins/package-smoke/data"
mkdir "$tmp/state"
cp -R "$project/." "$tmp/state/"
cp -R "$tmp/home/.glade/plugins" "$tmp/state/plugins"
run_glade "$cli" plugins list | grep -F 'package-smoke 1.0.0'

if [[ -z "$candidate" ]]; then
  audit_formula
  brew test "$formula"
  share="$old_keg/libexec/share/glade"
  [[ -r "$share/.install.lock" ]] || die "rehearsal is missing a readable install lock"
  read_only_share="$share"
  chmod -R a-w "$share"
  [[ ! -w "$share" ]] || die "toolchain remained writable"
  assert_root "$share" "$cli"
  smoke_apex
  smoke_lwc
  smoke_vsix
  chmod -R u+w "$share"
  read_only_share=
  brew uninstall "$formula"
  assert_state
  check_conflict
  candidate="$base"
  check_checksum
  echo "Homebrew rehearsal passed"
  exit 0
fi

echo "Audit and upgrade to the candidate"
cp "$candidate" "$tap_dir/Formula/glade-cli.rb"
commit_tap "$tap_dir" "Candidate Glade Formula"
audit_formula
outdated_status=0
brew outdated --json=v2 "$formula" > "$tmp/outdated.json" || outdated_status=$?
[[ "$outdated_status" == 1 ]] || die "expected brew outdated to report an upgrade"
python3 - "$tmp/outdated.json" "$formula" "${old_keg##*/}" <<'PY'
import json
import sys

report = json.load(open(sys.argv[1], encoding="utf-8"))
assert any(row["name"] == sys.argv[2] and sys.argv[3] in row["installed_versions"]
           and row["current_version"] != sys.argv[3] for row in report["formulae"]), report
PY
brew upgrade "$formula"
keg="$(keg_path)"
[[ "$keg" != "$old_keg" ]] || die "upgrade did not switch Homebrew kegs"
brew cleanup --prune=all "$formula"
[[ ! -e "$old_keg" ]] || die "old keg survived brew cleanup"
brew test "$formula"

echo "Smoke-test the upgraded package"
binary="$keg/libexec/bin/glade"
share="$keg/libexec/share/glade"
[[ -x "$cli" && -f "$binary" && -x "$binary" && ! -L "$binary" && -d "$share" ]] ||
  die "missing expected keg layout"
[[ "$(cd "$(dirname "$binary")" && pwd -P)" == "$keg/libexec/bin" &&
   "$(cd "$share" && pwd -P)" == "$share" ]] || die "package files resolve outside their keg layout"
version="$(stable_version)"
assert_version "$cli" "$version"
assert_version "$binary" "$version"
assert_root "$share" "$cli"
assert_macos_target "$binary"

# A complete shell-installed tree in the user share must not win over the keg.
mv "$tmp/stale-shell" "$tmp/data/glade"
assert_root "$share" "$cli"

# User data can live under an old installer home. Only GLADE_ROOT explicitly
# selects another toolchain.
mkdir "$tmp/stale-home"
GLADE_HOME="$tmp/stale-home" assert_root "$share" "$cli"
GLADE_HOME="$tmp/data/glade" assert_root "$share" "$cli"
GLADE_HOME="$tmp/data/glade" assert_root "$share" "$binary"
GLADE_ROOT="$tmp/data/glade" assert_root "$tmp/data/glade" "$cli"

[[ ! -e "$share/.install.lock" ]] || die "unexpected install lock in the packaged toolchain"
read_only_share="$share"
chmod -R a-w "$share"
[[ ! -w "$share" ]] || die "toolchain remained writable"
assert_root "$share" "$cli"
smoke_apex
smoke_lwc
smoke_vsix
smoke_update
[[ -z "$(find "$share" -name .install.lock -print)" ]] || die "Glade wrote an install lock into the keg"
chmod -R u+w "$share"
read_only_share=
run_glade "$cli" config validate --project "$project"
run_glade "$cli" plugins list | grep -F 'package-smoke 1.0.0'
assert_state

echo "Uninstall, test the core conflict, then install the candidate from scratch"
brew uninstall "$formula"
[[ ! -e "$keg" && ! -e "$cli" && ! -L "$cli" ]] || die "uninstall left the package or entrypoint behind"
assert_state
check_conflict
brew install "$formula"
assert_version "$cli" "$version"
assert_root "$(keg_path)/libexec/share/glade" "$cli"
brew test "$formula"
brew uninstall "$formula"
assert_state

echo "Reject a corrupted Formula checksum"
check_checksum
echo "Homebrew package tests passed"
