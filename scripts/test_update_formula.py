import copy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import update_formula as updater


BASELINE = "v0.3.18"
NEXT = "v0.3.19"
SOURCE = "1" * 40


def json_bytes(data):
    return json.dumps(data).encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def formula_text(release, revision="", newline="\n"):
    lines = [
        "class GladeCli < Formula",
        '  desc "Glade CLI"',
        updater.BEGIN,
        "  stable do",
        f'    version "{release.version[1:]}"',
    ]
    for os_name, os_block in (("darwin", "on_macos"), ("linux", "on_linux")):
        lines.extend(("", f"    {os_block} do"))
        for arch, arch_block in (("amd64", "on_intel"), ("arm64", "on_arm")):
            target = os_name, arch
            name = f"glade_{release.version}_{os_name}_{arch}.tar.gz"
            digest = release.digests[updater.TARGETS.index(target)]
            lines.extend((f"      {arch_block} do",
                          f'        url "https://downloads.glade.sh/{release.version}/{name}"',
                          f'        sha256 "{digest}"',
                          "      end"))
        lines.append("    end")
    lines.extend(("  end", updater.END, revision, "", "  def install", '    bin.install "glade"',
                  "  end", "end", ""))
    return newline.join(lines).encode("utf-8")


class Publication:
    def __init__(self, version=NEXT):
        self.version = version
        self.archives = {f"glade_{version}_{os_name}_{arch}.tar.gz": f"archive: {os_name}/{arch}".encode()
                         for os_name, arch in updater.TARGETS}
        self.release = updater.Release(version, tuple(map(sha, self.archives.values())))
        self.manifest = {"schemaVersion": 2, "channel": "stable", "version": version, "assets": [
            {"os": os_name, "arch": arch, "sha256": sha(data), "url": self.mirror(name)}
            for (os_name, arch), (name, data) in zip(updater.TARGETS, self.archives.items())
        ]}
        self.index = {"schemaVersion": 1, "channel": "stable", "latest": version, "versions": [
            {"version": version, "manifest": self.mirror("release-manifest.json")}
        ]}
        self.evidence = {}

    def mirror(self, name):
        return f"https://downloads.glade.sh/{self.version}/{name}"

    def published_files(self):
        manifest = json_bytes(self.manifest)
        sums = "".join(f"{sha(payload)}  ./{name}\n" for name, payload in self.archives.items())
        asset_files = {**self.archives, "release-manifest.json": manifest,
                       "SHA256SUMS.txt": sums.encode()}
        mirror_files = {self.mirror(name): data for name, data in asset_files.items()}
        source_ref = f"refs/tags/{self.version}"
        for name, data in self.archives.items():
            bundle_name = name + ".sigstore.json"
            asset_files[bundle_name] = json_bytes({"bundle": f"provenance for {name}"})
            query = urlencode({"predicate_type": updater.SBOM, "per_page": 100})
            mirror_files[f"{updater.API}/attestations/sha256:{sha(data)}?{query}"] = json_bytes(
                {"attestations": [{"bundle": {"bundle": f"SBOM for {name}"}}]})
            mirror_files[self.github_url(bundle_name)] = asset_files[bundle_name]
        github_release = {
            "tag_name": self.version, "immutable": True, "draft": False, "prerelease": False,
            "assets": [{"name": name, "digest": "sha256:" + sha(data), "size": len(data),
                        "state": "uploaded", "browser_download_url": self.github_url(name)}
                       for name, data in asset_files.items()],
        }
        github_release.update(self.evidence)
        tag_object = "2" * 40
        return {
            **mirror_files,
            updater.DOWNLOADS + "/index.json": json_bytes(self.index),
            updater.DOWNLOADS + "/latest/release-manifest.json": manifest,
            updater.API + f"/releases/tags/{self.version}": json_bytes(github_release),
            updater.API + f"/git/ref/tags/{self.version}": json_bytes(
                {"ref": source_ref, "object": {"type": "tag", "sha": tag_object}}),
            updater.API + f"/git/tags/{tag_object}": json_bytes(
                {"tag": self.version, "sha": tag_object, "object": {"type": "commit", "sha": SOURCE}}),
        }

    def github_url(self, name):
        return f"https://github.com/glade-sh/glade/releases/download/{self.version}/{name}"


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.publication = Publication()
        self.files = {}

        def response(url):
            return io.BytesIO(self.files[url])

        self.enterContext(patch.object(updater, "open_url", side_effect=response))

    def publish(self):
        self.files = self.publication.published_files()

    def test_stable_release_ignores_unrelated_targets(self):
        self.publication.manifest["assets"].append({"os": "windows", "arch": "arm64",
                                                    "url": "ignored", "sha256": "ignored"})
        self.publish()
        self.assertEqual(updater.stable_release()[0], self.publication.release)

    def test_rejects_bad_index_identity_and_path(self):
        old = copy.deepcopy(self.publication.index)
        for key, value in (("schemaVersion", True), ("channel", "nightly"),
                           ("latest", "v0.03.19"), ("latest", "v0.3.19-rc1"),
                           ("versions", [{"version": NEXT, "manifest": "https://other.invalid/"}]),
                           ("versions", old["versions"] * 2),
                           ("versions", [])):
            with self.subTest(key=key, value=value):
                self.publication.index = {**old, key: value}
                self.publish()
                with self.assertRaises(updater.UpdateError):
                    updater.stable_release()

    def test_rejects_mismatched_latest_manifest(self):
        self.publish()
        self.files[updater.DOWNLOADS + "/latest/release-manifest.json"] = b"{}"
        with self.assertRaisesRegex(updater.UpdateError, "pointers disagree"):
            updater.stable_release()

    def test_rejects_invalid_manifest(self):
        old = self.publication.manifest
        assets = old["assets"]
        cases = {"schema": ("schemaVersion", 1), "channel": ("channel", "preview"),
                 "version": ("version", BASELINE), "missing": ("assets", assets[:-1]),
                 "duplicate": ("assets", assets + [assets[0]]),
                 "url": ("assets", [{**assets[0], "url": assets[0]["url"] + "?download=1"}, *assets[1:]]),
                 "sha256": ("assets", [{**assets[0], "sha256": "bad"}, *assets[1:]])}
        for label, (key, value) in cases.items():
            with self.subTest(label=label):
                self.publication.manifest = {**old, key: value}
                self.publish()
                with self.assertRaises(updater.UpdateError):
                    updater.stable_release()

    def test_rejects_duplicate_json_keys(self):
        with self.assertRaisesRegex(updater.UpdateError, "duplicate JSON key"):
            updater.decode_json(b'{"channel":"preview", "channel":"stable"}')

    def test_verifies_each_archive_and_both_attestations(self):
        self.publish()

        def run(command, **kwargs):
            archive = Path(command[3])
            bundle = Path(command[5])
            self.assertEqual(command[:3], ["gh", "attestation", "verify"])
            self.assertEqual(archive.read_bytes(), self.publication.archives[archive.name])
            self.assertEqual(command[6:-1], [
                "--repo", "glade-sh/glade", "--signer-workflow",
                "glade-sh/glade/.github/workflows/release.yml", "--source-ref", f"refs/tags/{NEXT}",
                "--source-digest", SOURCE, "--deny-self-hosted-runners", "--predicate-type",
            ])
            self.assertTrue(kwargs["check"])
            evidence = "SBOM" if command[-1] == updater.SBOM else "provenance"
            self.assertEqual(json.loads(bundle.read_bytes()), {"bundle": f"{evidence} for {archive.name}"})

        with patch.object(updater.subprocess, "run", side_effect=run) as cli:
            updater.verify_release(*updater.stable_release())
        self.assertEqual([call.args[0][-1] for call in cli.call_args_list],
                         [updater.PROVENANCE, updater.SBOM] * 4)

    def test_requires_immutable_published_stable_github_release(self):
        for field, value in (("immutable", False), ("draft", True), ("prerelease", True),
                             ("tag_name", BASELINE)):
            with self.subTest(field=field):
                self.publication.evidence = {field: value}
                self.publish()
                with self.assertRaisesRegex(updater.UpdateError, "immutable, published, and stable"):
                    updater.verify_release(*updater.stable_release())

    def test_checks_github_asset_metadata(self):
        for change in ("missing", "digest", "checksums", "manifest"):
            with self.subTest(change=change):
                self.publish()
                url = updater.API + f"/releases/tags/{NEXT}"
                release = json.loads(self.files[url])
                if change == "missing":
                    release["assets"].pop(0)
                elif change == "digest":
                    release["assets"][0]["digest"] = "sha256:" + ("a" * 64)
                elif change == "checksums":
                    self.files[self.publication.mirror("SHA256SUMS.txt")] += b"\n"
                else:
                    self.files[self.publication.mirror("release-manifest.json")] += b"\n"
                    self.files[updater.DOWNLOADS + "/latest/release-manifest.json"] += b"\n"
                self.files[url] = json_bytes(release)
                with self.assertRaises(updater.UpdateError):
                    updater.verify_release(*updater.stable_release())

    def test_checksums_reject_missing_duplicate_and_divergent_entries(self):
        name = next(iter(self.publication.archives))
        digest = sha(self.publication.archives[name])
        row = f"{digest}  ./{name}\n".encode()
        wanted = {name: digest}
        updater.check_sums(row + b"unrelated  ./other\n", wanted)
        for data in (b"", row + row, row.replace(b"./", b""), row.replace(digest.encode(), b"0" * 64)):
            with self.subTest(data=data), self.assertRaises(updater.UpdateError):
                updater.check_sums(data, wanted)

    def test_corrupt_download_blocks_attestation(self):
        self.publish()
        name = next(iter(self.publication.archives))
        url = self.publication.mirror(name)
        self.files[url] = b"x" * len(self.files[url])
        with patch.object(updater, "attest") as attest, self.assertRaisesRegex(
                updater.UpdateError, "downloaded archive checksum"):
            updater.verify_release(*updater.stable_release())
        attest.assert_not_called()


class RequestTests(unittest.TestCase):
    def test_workflow_token_goes_only_to_public_glade_api(self):
        urls = (f"{updater.API}/releases/tags/{BASELINE}",
                updater.version_url(BASELINE, "release-manifest.json"),
                updater.github_release_url(BASELINE, "SHA256SUMS.txt"))
        with patch.dict(os.environ, {"GH_TOKEN": "test-token"}), patch.object(updater, "build_opener") as opener:
            for url in urls:
                updater.open_url(url)
        requests = [call.args[0] for call in opener.return_value.open.call_args_list]
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer test-token")
        self.assertTrue(all(not request.has_header("Authorization") for request in requests[1:]))


class FormulaTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.formula = root / "Formula/glade-cli.rb"
        self.rehearsal = root / "rehearsal/glade-cli.rb"
        self.rehearsal.parent.mkdir()
        self.baseline = Publication(BASELINE).release
        self.next = Publication(NEXT).release
        self.rehearsal.write_bytes(formula_text(self.baseline))
        self.enterContext(patch.multiple(updater, FORMULA=self.formula, REHEARSAL=self.rehearsal))
        self.stable = self.enterContext(patch.object(updater, "stable_release",
                                                   return_value=(self.next, b"next")))
        self.pinned = self.enterContext(patch.object(updater, "pinned_release",
                                                   return_value=(self.baseline, b"baseline")))
        self.verify = self.enterContext(patch.object(updater, "verify_release"))

    def test_prelaunch_same_version_is_no_op(self):
        self.stable.return_value = self.baseline, b"baseline"
        updater.update()
        self.assertFalse(self.formula.parent.exists())
        self.verify.assert_not_called()

    def test_first_newer_release_uses_rehearsal_and_updates_atomically(self):
        self.rehearsal.chmod(0o640)
        original = self.rehearsal.read_bytes()
        with patch.object(updater, "atomic_replace", wraps=updater.atomic_replace) as replace:
            updater.update()
        self.verify.assert_called_once_with(self.next, b"next")
        replace.assert_called_once()
        self.assertEqual(updater.parse_formula(self.formula.read_bytes()).release, self.next)
        self.assertEqual(self.rehearsal.read_bytes(), original)
        self.assertEqual(self.formula.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.formula.parent.iterdir()), [self.formula])

    def test_unchanged_fields_preserve_revision_and_contents(self):
        original = formula_text(self.next, "  revision 2 # packaging fix", newline="\r\n")
        self.formula.parent.mkdir()
        self.formula.write_bytes(original)
        with patch.object(updater, "atomic_replace") as replace:
            updater.update()
        replace.assert_not_called()
        self.assertEqual(self.formula.read_bytes(), original)

    def test_bump_resets_revision_and_keeps_other_formula_content(self):
        original = formula_text(self.baseline, "  revision(2) # packaging fix", newline="\r\n")
        self.formula.parent.mkdir()
        self.formula.write_bytes(original)
        updater.update()
        expected = formula_text(self.next, newline="\r\n").replace(
            b"# END GLADE RELEASE\r\n\r\n", b"# END GLADE RELEASE\r\n", 1)
        self.assertEqual(self.formula.read_bytes(), expected)

    def test_rejects_downgrade_and_same_version_checksum_drift(self):
        for release in (Publication("v0.3.17").release, updater.Release(BASELINE, ("a" * 64,) * 4)):
            with self.subTest(release=release):
                self.stable.return_value = release, b"manifest"
                with self.assertRaises(updater.UpdateError):
                    updater.update()
                self.assertFalse(self.formula.exists())
        self.verify.assert_not_called()

    def test_rejects_malformed_release_block(self):
        original = self.rehearsal.read_bytes()
        cases = (original.replace(b"  # BEGIN GLADE RELEASE", b" # BEGIN GLADE RELEASE"),
                 original + b"\n  # END GLADE RELEASE\n",
                 original.replace(b"      sha256", b"\n      sha256", 1),
                 original.replace(b"_darwin_amd64", b"_linux_amd64", 1),
                 original.replace(b"    on_intel do", b"    on_arm do", 1),
                 original.replace(b"  def install", b'  url("https://other.invalid")\n  def install'),
                 original.replace(b"  def install", b"  revision 1\n  revision 2\n  def install"))
        for contents in cases:
            with self.subTest(contents=contents), self.assertRaises(updater.UpdateError):
                updater.parse_formula(contents)

    def test_attestation_failure_leaves_formula_untouched(self):
        self.formula.parent.mkdir()
        original = self.rehearsal.read_bytes()
        self.formula.write_bytes(original)
        self.verify.side_effect = subprocess.CalledProcessError(1, ["gh"])
        with self.assertRaises(subprocess.CalledProcessError):
            updater.update()
        self.assertEqual(self.formula.read_bytes(), original)

    def test_check_requires_exact_generated_bump(self):
        self.formula.parent.mkdir()
        base = updater.parse_formula(self.rehearsal.read_bytes())
        self.formula.write_bytes(base.render(self.next))
        updater.check(self.rehearsal)
        self.verify.assert_called_once_with(self.next, b"next")
        self.formula.write_bytes(base.render(self.next).replace(b'bin.install "glade"', b'bin.install "other"'))
        with self.assertRaisesRegex(updater.UpdateError, "must match"):
            updater.check(self.rehearsal)

    def test_check_current_rejects_release_that_changed_during_package_tests(self):
        self.formula.parent.mkdir()
        base = updater.parse_formula(self.rehearsal.read_bytes())
        self.formula.write_bytes(base.render(self.next))
        updater.check(self.rehearsal, verify_assets=False)
        self.stable.return_value = Publication("v0.3.20").release, b"new stable"
        with self.assertRaisesRegex(updater.UpdateError, "must match"):
            updater.check(self.rehearsal, verify_assets=False)
        self.verify.assert_not_called()

    def test_check_allows_same_release_revision(self):
        self.formula.parent.mkdir()
        base_path = self.rehearsal.with_name("base.rb")
        base_path.write_bytes(formula_text(self.next))
        self.formula.write_bytes(formula_text(self.next, revision="  revision 1"))
        self.pinned.return_value = self.next, b"next"
        updater.check(base_path)
        self.pinned.assert_called_once_with(NEXT)
        self.verify.assert_called_once_with(self.next, b"next")
        self.stable.assert_not_called()

    def test_check_rejects_rehearsal_as_the_public_formula(self):
        self.formula.parent.mkdir()
        self.formula.write_bytes(self.rehearsal.read_bytes())
        with self.assertRaisesRegex(updater.UpdateError, "rehearsal only"):
            updater.check(self.rehearsal)

    def test_verify_rehearsal_uses_pinned_release(self):
        updater.verify_rehearsal()
        self.pinned.assert_called_once_with(BASELINE)
        self.verify.assert_called_once_with(self.baseline, b"baseline")
        self.stable.assert_not_called()

    def test_freshness_rejects_stable_movement(self):
        self.formula.parent.mkdir()
        self.formula.write_bytes(formula_text(self.next))
        updater.require_fresh_formula()
        self.stable.return_value = Publication("v0.3.20").release, b"newer"
        with self.assertRaisesRegex(updater.UpdateError, "stable release changed"):
            updater.require_fresh_formula()


if __name__ == "__main__":
    unittest.main()
