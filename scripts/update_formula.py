#!/usr/bin/env python3
"""Verify Glade releases and maintain the Homebrew formula's generated fields."""

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

DOWNLOADS = "https://downloads.glade.sh"
REPO = "glade-sh/glade"
API = f"https://api.github.com/repos/{REPO}"
SIGNER = f"{REPO}/.github/workflows/release.yml"
PROVENANCE = "https://slsa.dev/provenance/v1"
SBOM = "https://cyclonedx.org/bom"
FLOOR = "v0.3.18"
TARGETS = tuple((os_name, arch) for os_name in ("darwin", "linux")
                for arch in ("amd64", "arm64"))
ROOT = Path(__file__).resolve().parent.parent
FORMULA = ROOT / "Formula/glade-cli.rb"
REHEARSAL = ROOT / "rehearsal/glade-cli.rb"
VERSION = r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
SHA256 = r"[0-9a-f]{64}"
METADATA_LIMIT = 8 * 1024 * 1024
BEGIN = "  # BEGIN GLADE RELEASE"
END = "  # END GLADE RELEASE"


class UpdateError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise UpdateError(message)


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value)


def version_key(version):
    match = matches("v" + VERSION, version)
    require(match, f"invalid stable version: {version!r}")
    return tuple(map(int, match.groups()))


def object_data(value, label):
    require(isinstance(value, dict), f"expected an object for {label}")
    return value


def list_data(value, label):
    require(isinstance(value, list), f"expected a list for {label}")
    return value


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON key: {key}")
        result[key] = value
    return result


def decode_json(data):
    return object_data(json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys), "JSON response")


def check_identity(data, schema, label):
    require(type(data.get("schemaVersion")) is int and data["schemaVersion"] == schema,
            f"unsupported {label} schemaVersion")
    require(data.get("channel") == "stable", f"{label} channel must be stable")


def archive_name(version, target):
    return f"glade_{version}_{target[0]}_{target[1]}.tar.gz"


def version_url(version, name):
    return f"{DOWNLOADS}/{version}/{name}"


@dataclass(frozen=True)
class Release:
    version: str
    # Digests are in TARGETS order. URLs are derived from the release identity.
    digests: tuple[str, ...]


def release_from_manifest(contents, version):
    manifest = decode_json(contents)
    check_identity(manifest, 2, "manifest")
    require(manifest.get("version") == version, f"expected manifest for {version}")
    digests = {}
    for entry in list_data(manifest.get("assets"), "manifest assets"):
        asset = object_data(entry, "manifest asset")
        target = asset.get("os"), asset.get("arch")
        if target not in TARGETS:
            continue
        require(target not in digests, f"duplicate archive for {target}")
        url = version_url(version, archive_name(version, target))
        require(asset.get("url") == url, f"manifest archive URL must be {url}")
        require(matches(SHA256, asset.get("sha256")), f"invalid archive SHA-256 for {target}")
        digests[target] = asset["sha256"]
    require(digests.keys() == set(TARGETS), "manifest must have all four Homebrew archives")
    return Release(version, tuple(digests[target] for target in TARGETS))


class ReleaseRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Mirror objects and APIs must stay at their exact URLs. GitHub release
        # downloads may redirect to GitHub's release asset service.
        target = urlsplit(newurl)
        require(urlsplit(req.full_url).netloc in ("github.com", "release-assets.githubusercontent.com")
                and target.scheme == "https"
                and target.netloc == "release-assets.githubusercontent.com",
                f"unexpected download redirect for {urlsplit(req.full_url).path}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url):
    headers = {"User-Agent": "glade-homebrew-updater", "Cache-Control": "no-cache"}
    if url.startswith(API + "/"):
        headers.update({"Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28"})
        if token := os.environ.get("GH_TOKEN"):
            headers["Authorization"] = f"Bearer {token}"
    return build_opener(ReleaseRedirects()).open(Request(url, headers=headers), timeout=60)


def fetch(url):
    with open_url(url) as response:
        data = response.read(METADATA_LIMIT + 1)
    require(len(data) <= METADATA_LIMIT, f"metadata exceeds size limit: {url}")
    return data


def pinned_release(version):
    version_key(version)
    contents = fetch(version_url(version, "release-manifest.json"))
    return release_from_manifest(contents, version), contents


def stable_release():
    index = decode_json(fetch(f"{DOWNLOADS}/index.json"))
    check_identity(index, 1, "index")
    version = index.get("latest")
    version_key(version)
    manifests = {}
    for entry in list_data(index.get("versions"), "index versions"):
        row = object_data(entry, "index version")
        row_version = row.get("version")
        version_key(row_version)
        require(row_version not in manifests, f"duplicate index version: {row_version}")
        url = version_url(row_version, "release-manifest.json")
        require(row.get("manifest") == url, f"index manifest URL must be {url}")
        manifests[row_version] = url
    require(version in manifests and version == max(manifests, key=version_key),
            "index latest must identify its highest stable version")
    latest = fetch(f"{DOWNLOADS}/latest/release-manifest.json")
    release, contents = pinned_release(version)
    require(latest == contents, "stable pointers disagree with the versioned manifest")
    return release, contents


def github_release_url(version, name):
    return f"https://github.com/{REPO}/releases/download/{version}/{name}"


def github_assets(version):
    release = decode_json(fetch(f"{API}/releases/tags/{version}"))
    require(release.get("tag_name") == version and release.get("immutable") is True
            and release.get("draft") is False and release.get("prerelease") is False,
            f"GitHub release {version} must be immutable, published, and stable")
    assets = {}
    for entry in list_data(release.get("assets"), "GitHub release assets"):
        asset = object_data(entry, "GitHub release asset")
        name = asset.get("name")
        require(isinstance(name, str) and name not in assets,
                f"invalid or duplicate GitHub release asset name: {name!r}")
        assets[name] = asset
    return assets


def asset_integrity(assets, version, name):
    asset = assets.get(name, {})
    digest, size = asset.get("digest"), asset.get("size")
    url = github_release_url(version, name)
    require(asset.get("state") == "uploaded" and asset.get("browser_download_url") == url
            and matches("sha256:" + SHA256, digest)
            and type(size) is int and size > 0, f"missing or invalid GitHub release asset: {name}")
    return digest.removeprefix("sha256:"), size


def tag_commit(version):
    ref = f"refs/tags/{version}"
    tag = decode_json(fetch(f"{API}/git/ref/tags/{version}"))
    require(tag.get("ref") == ref, f"GitHub returned the wrong tag for {version}")
    target = object_data(tag.get("object"), "GitHub tag target")
    if target.get("type") == "tag":
        sha = target.get("sha")
        require(matches(r"[0-9a-f]{40}", sha), f"invalid GitHub tag object for {version}")
        tag = decode_json(fetch(f"{API}/git/tags/{sha}"))
        require(tag.get("tag") == version and tag.get("sha") == sha,
                f"GitHub returned the wrong annotated tag for {version}")
        target = object_data(tag.get("object"), "GitHub annotated tag target")
    commit = target.get("sha")
    require(target.get("type") == "commit" and matches(r"[0-9a-f]{40}", commit),
            f"GitHub tag {version} must point to a commit")
    return commit


def check_bytes(data, digest, size, label):
    require(len(data) == size and hashlib.sha256(data).hexdigest() == digest,
            f"GitHub asset bytes disagree for {label}")


def check_sums(data, wanted):
    entries = {}
    for line in data.decode("utf-8").splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        name = fields[1].removeprefix("*").removeprefix("./")
        if name in wanted:
            require(name not in entries and line == f"{wanted[name]}  ./{name}",
                    f"invalid, mismatched, or duplicate SHA256SUMS.txt entry for {name}")
            entries[name] = wanted[name]
    require(entries == wanted, "SHA256SUMS.txt is missing a Homebrew archive")


def download_archive(url, path, digest, size):
    hasher = hashlib.sha256()
    remaining = size
    with open_url(url) as response, path.open("xb") as output:
        while chunk := response.read(1024 * 1024):
            remaining -= len(chunk)
            require(remaining >= 0, f"archive is larger than its GitHub asset: {path.name}")
            hasher.update(chunk)
            output.write(chunk)
    require(remaining == 0 and hasher.hexdigest() == digest,
            f"downloaded archive checksum or size mismatch: {path.name}")


def sbom_bundles(digest):
    query = urlencode({"predicate_type": SBOM, "per_page": 100})
    response = decode_json(fetch(f"{API}/attestations/sha256:{digest}?{query}"))
    entries = list_data(response.get("attestations"), "CycloneDX attestations")
    require(entries, f"no published CycloneDX attestations for {digest}")
    for entry in entries:
        yield object_data(object_data(entry, "attestation").get("bundle"), "attestation bundle")


def attest(path, bundle, version, source, predicate):
    subprocess.run(
        ["gh", "attestation", "verify", str(path), "--bundle", str(bundle), "--repo", REPO,
         "--signer-workflow", SIGNER, "--source-ref", f"refs/tags/{version}",
         "--source-digest", source, "--deny-self-hosted-runners", "--predicate-type", predicate],
        env={**os.environ, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1"},
        check=True, timeout=120,
    )


def verify_release(release, manifest):
    version = release.version
    assets = github_assets(version)
    check_bytes(manifest, *asset_integrity(assets, version, "release-manifest.json"),
                "release-manifest.json")
    names = [archive_name(version, target) for target in TARGETS]
    wanted = dict(zip(names, release.digests))
    sizes = {}
    bundle_integrity = {}
    for name, digest in wanted.items():
        github_digest, sizes[name] = asset_integrity(assets, version, name)
        require(github_digest == digest, f"GitHub release digest mismatch: {name}")
        bundle_integrity[name] = asset_integrity(assets, version, name + ".sigstore.json")
    sums = fetch(version_url(version, "SHA256SUMS.txt"))
    check_bytes(sums, *asset_integrity(assets, version, "SHA256SUMS.txt"), "SHA256SUMS.txt")
    check_sums(sums, wanted)
    source = tag_commit(version)
    with tempfile.TemporaryDirectory(prefix="glade-homebrew-") as directory:
        for name, digest in wanted.items():
            archive = Path(directory) / name
            url = version_url(version, name)
            download_archive(url, archive, digest, sizes[name])
            bundle = archive.with_suffix(".sigstore.json")
            evidence = fetch(github_release_url(version, name + ".sigstore.json"))
            check_bytes(evidence, *bundle_integrity[name], name + ".sigstore.json")
            bundle.write_bytes(evidence)
            attest(archive, bundle, version, source, PROVENANCE)
            bundle.write_text("".join(json.dumps(item) + "\n" for item in sbom_bundles(digest)),
                              encoding="utf-8")
            attest(archive, bundle, version, source, SBOM)
            archive.unlink()
            bundle.unlink()


PLATFORM_BLOCKS = {"on_macos": "darwin", "on_linux": "linux",
                   "on_intel": "amd64", "on_arm": "arm64"}
REVISION = re.compile(r"  revision(?:[ \t]+[0-9]+|[ \t]*\([ \t]*[0-9]+[ \t]*\))"
                      r"(?:[ \t]*#[^\r\n]*)?[ \t]*")


@dataclass
class Formula:
    lines: list[str]
    release: Release
    version_line: int
    archive_lines: dict[tuple[str, str], int]

    def render(self, release):
        lines = self.lines.copy()
        self.replace_value(lines, self.version_line, release.version[1:])
        for target, digest in zip(TARGETS, release.digests):
            line = self.archive_lines[target]
            self.replace_value(lines, line, version_url(release.version,
                                                       archive_name(release.version, target)))
            self.replace_value(lines, line + 1, digest)
        if release.version != self.release.version:
            # Homebrew revisions apply only to the previous upstream version.
            lines = [line for line in lines if not REVISION.fullmatch(line.rstrip("\r\n"))]
        return "".join(lines).encode("utf-8")

    @staticmethod
    def replace_value(lines, index, value):
        before, _, rest = lines[index].partition('"')
        _, quote, after = rest.partition('"')
        lines[index] = before + '"' + value + quote + after


def parse_formula(contents):
    lines = contents.decode("utf-8").splitlines(keepends=True)
    bodies = [line.rstrip("\r\n") for line in lines]
    require(bodies.count(BEGIN) == bodies.count(END) == 1,
            "formula must have exactly one pair of release markers")
    start, end = bodies.index(BEGIN), bodies.index(END)
    require(start < end, "formula release markers are out of order")
    require(end - start > 2 and bodies[start + 1] == "  stable do" and bodies[end - 1] == "  end",
            "formula release fields must be in a stable block")
    outside = bodies[:start] + bodies[end + 1:]
    require(not any(re.match(r"  (?:url|sha256|version)\b", line) for line in outside),
            "formula release directives must be inside the release markers")
    revisions = [line for line in outside if re.match(r"  revision\b", line)]
    require(len(revisions) <= 1 and all(REVISION.fullmatch(line) for line in revisions),
            "formula revision must be a single top-level integer directive")
    version_line = None
    version = None
    blocks = []
    archives = {}
    digests = {}
    index = start + 2
    while index < end - 1:
        line = bodies[index]
        prefix = "  " * (2 + len(blocks))
        require(not line.strip() or line.startswith(prefix) or
                (blocks and line == prefix[2:] + "end"),
                f"invalid formula indentation on line {index + 1}")
        statement = line.removeprefix(prefix)
        block = re.fullmatch(r"(on_[a-z]+) do", statement)
        version_match = re.fullmatch(f'version "({VERSION})"', statement)
        url = re.fullmatch(r'url "([^"]+)"', statement)
        if not line.strip() or line.lstrip().startswith("#"):
            pass
        elif block and block[1] in PLATFORM_BLOCKS and len(blocks) < 2:
            blocks.append(PLATFORM_BLOCKS[block[1]])
        elif blocks and line == prefix[2:] + "end":
            blocks.pop()
        elif version_match and not blocks and version_line is None:
            version_line, version = index, "v" + version_match[1]
        elif url and len(blocks) == 2:
            target = tuple(sorted(blocks, key=lambda value: value in ("amd64", "arm64")))
            require(target in TARGETS and target not in archives,
                    "formula must have exactly one block per supported platform")
            checksum = re.fullmatch(f'{prefix}sha256 "({SHA256})"', bodies[index + 1])
            require(checksum, f"formula URL for {target} needs an adjacent SHA-256")
            archives[target] = index
            digests[target] = checksum[1]
            index += 1
        else:
            raise UpdateError(f"unexpected generated formula line {index + 1}: {line}")
        index += 1
    require(not blocks and version_line is not None and archives.keys() == set(TARGETS),
            "formula release block needs a version and all four platforms")
    for target, archive_line in archives.items():
        name = archive_name(version, target)
        require(bodies[archive_line] == f'        url "{version_url(version, name)}"',
                f"formula archive URL must match its version and platform: {name}")
    release = Release(version, tuple(digests[target] for target in TARGETS))
    return Formula(lines, release, version_line, archives)


def check_transition(base, candidate):
    require(version_key(candidate.version) >= max(version_key(FLOOR), version_key(base.version)),
            f"release {candidate.version} would downgrade the formula or fall below {FLOOR}")
    if base.version == candidate.version:
        require(base == candidate, f"checksums diverge for the same version: {base.version}")


def atomic_replace(path, contents, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    staged = Path(temp.name)
    try:
        with temp:
            temp.write(contents)
            os.fchmod(temp.fileno(), stat.S_IMODE(mode))
            temp.flush()
            os.fsync(temp.fileno())
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def update():
    template = FORMULA if FORMULA.exists() else REHEARSAL
    original = template.read_bytes()
    base = parse_formula(original)
    if template == REHEARSAL:
        require(base.release.version == FLOOR, f"rehearsal must be for {FLOOR}")
    release, contents = stable_release()
    check_transition(base.release, release)
    if base.release == release:
        print(f"Formula release fields already match {release.version}")
        return
    verify_release(release, contents)
    require(template.read_bytes() == original and (template == FORMULA or not FORMULA.exists()),
            "formula changed during verification")
    atomic_replace(FORMULA, base.render(release), template.stat().st_mode)
    print(f"Updated Formula/glade-cli.rb to {release.version}")


def check(base_path, *, verify_assets=True):
    base = parse_formula(base_path.read_bytes())
    candidate_bytes = FORMULA.read_bytes()
    candidate = parse_formula(candidate_bytes)
    check_transition(base.release, candidate.release)
    require(candidate.release.version != FLOOR, f"{FLOOR} is for rehearsal only")
    if candidate.release.version == base.release.version:
        release, contents = pinned_release(candidate.release.version)
    else:
        release, contents = stable_release()
        require(candidate_bytes == base.render(release),
                "formula update must match the generated stable fields and reset any revision")
    require(candidate.release == release, "formula fields disagree with the release manifest")
    if verify_assets:
        verify_release(release, contents)
        print(f"Verified Formula/glade-cli.rb for {release.version}")
    else:
        print(f"Formula/glade-cli.rb still matches {release.version}")


def verify_rehearsal():
    formula = parse_formula(REHEARSAL.read_bytes())
    require(formula.release.version == FLOOR, f"rehearsal must be for {FLOOR}")
    release, contents = pinned_release(FLOOR)
    require(formula.release == release, "rehearsal fields disagree with the release manifest")
    verify_release(release, contents)
    print(f"Verified rehearsal/glade-cli.rb for {FLOOR}")


def require_fresh_formula():
    """Re-read the stable channel immediately before the workflow pushes."""
    formula = parse_formula(FORMULA.read_bytes())
    release, _ = stable_release()
    require(formula.release == release, "stable release changed during the update; retry")
    print(f"Stable release is still {release.version}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="verify Formula/glade-cli.rb against a base formula")
    modes.add_argument("--check-current", action="store_true",
                       help="compare an already verified formula against current release metadata")
    modes.add_argument("--verify-rehearsal", action="store_true", help=f"verify the pinned {FLOOR} rehearsal")
    parser.add_argument("--base", type=Path, help="formula file from main or the rehearsal")
    args = parser.parse_args()
    if (args.check or args.check_current) != (args.base is not None):
        parser.error("--base is required with --check or --check-current")
    try:
        if args.check or args.check_current:
            check(args.base, verify_assets=args.check)
        elif args.verify_rehearsal:
            verify_rehearsal()
        else:
            update()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Glade formula verification stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
