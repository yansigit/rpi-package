import argparse
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import tarfile
import tempfile
import unittest
from unittest import mock
import zipfile

spec = importlib.util.spec_from_file_location("prebuilt_assets", pathlib.Path(__file__).with_name("prebuilt-assets.py"))
assets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(assets)


def read_members(archive):
    """Return {name: bytes} for every regular file in a zip or tar.gz archive."""
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as value:
            return {info.filename: value.read(info.filename) for info in value.infolist() if not info.is_dir()}
    with tarfile.open(archive, "r:gz") as value:
        return {member.name: value.extractfile(member).read() for member in value.getmembers() if member.isfile()}


class PrebuiltAssetsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = pathlib.Path(self.temporary.name)
        self.tag = "rpi-demo-v1.2.3"
        self.args = argparse.Namespace(output=str(self.root), tags=json.dumps([self.tag]),
                                      source_ref="a" * 40, bundle_tag="rpi-packages-aaaaaaaaaaaa",
                                      repository="pi-rust/rpi-package")
        self.sdk = {"version": "0.3.20", "plugin_abi": 4}
        for target in sorted(assets.TARGETS):
            archive = self.root / f"rpi-demo-1.2.3-{target}.zip"
            library = self.root / "rpi_demo.dll"
            library.write_bytes(target.encode())
            assets.archive_library(library, archive)
            distribution = assets.asset(archive, self.args.repository, self.tag)
            distribution["library"] = {"path": library.name, "sha256": assets.digest(library)}
            assets.write_json(self.root / f"rpi-demo.{target}.json", {
                "schema_version": 1, "name": "rpi-demo", "version": "1.2.3",
                "repository": "https://github.com/pi-rust/rpi-package", "tag": self.tag,
                "source_commit": self.args.source_ref, "sdk": self.sdk,
                "target": target, "distribution": distribution,
            })
            bundle = self.root / f"bundle-{target}.zip"
            bridge = self.root / f"bridge-{target}.zip"
            bundle.write_bytes(b"bundle")
            bridge.write_bytes(b"bridge")
            assets.write_json(self.root / f"bundle.{target}.json", {
                "schema_version": 1, "target": target, "source_commit": self.args.source_ref,
                "tag": self.args.bundle_tag, "packages": [],
                "archive": assets.asset(bundle, self.args.repository, self.args.bundle_tag),
                "acp_bridge": assets.asset(bridge, self.args.repository, self.args.bundle_tag),
            })

    def edit_fragment(self, **changes):
        path = next(self.root.glob("rpi-demo.*.json"))
        fragment = json.loads(path.read_text())
        fragment.update(changes)
        assets.write_json(path, fragment)

    def test_complete_manifest_is_uploaded_after_all_archives(self):
        with mock.patch.object(assets, "release_exists", return_value=True), \
                mock.patch.object(assets, "check_tag_source"), \
                mock.patch.object(assets, "command", return_value='{"assets": []}'), \
                mock.patch.object(assets, "upload") as upload:
            assets.publish(self.args)
        self.assertEqual(upload.call_args_list[0].args[0], self.tag)
        self.assertEqual(len(upload.call_args_list[0].args[1]), 5)
        self.assertEqual(upload.call_args_list[1].args[1][0].name, "rpi-extension.json")
        manifest = json.loads(upload.call_args_list[1].args[1][0].read_text())
        self.assertEqual(set(manifest["targets"]), assets.TARGETS)
        self.assertEqual(manifest["version"], "1.2.3")
        self.assertEqual(manifest["sdk"], self.sdk)

    def test_package_only_publish_needs_no_bundle_and_uploads_manifest_last(self):
        self.args.packages_only = True
        for path in self.root.glob("bundle.*.json"):
            path.unlink()
        with mock.patch.object(assets, "release_exists", return_value=True), \
                mock.patch.object(assets, "check_tag_source"), \
                mock.patch.object(assets, "command", return_value='{"assets": []}'), \
                mock.patch.object(assets, "upload") as upload:
            assets.publish(self.args)
        self.assertEqual(len(upload.call_args_list), 2)
        self.assertEqual(len(upload.call_args_list[0].args[1]), 5)
        self.assertEqual(upload.call_args_list[1].args[1][0].name, "rpi-extension.json")

    def test_package_only_publish_still_requires_all_five_platforms(self):
        self.args.packages_only = True
        next(self.root.glob("rpi-demo.*.json")).unlink()
        self.assert_rejected_before_upload()

    def test_package_only_publish_rejects_empty_selection(self):
        self.args.packages_only = True
        self.args.tags = "[]"
        self.assert_rejected_before_upload()

    def test_package_only_publish_preserves_complete_releases(self):
        self.args.packages_only = True
        with mock.patch.object(assets, "release_exists", return_value=True), \
                mock.patch.object(assets, "check_tag_source"), \
                mock.patch.object(assets, "command", return_value='{"assets": [{"name":"rpi-extension.json"}]}'), \
                mock.patch.object(assets, "upload") as upload:
            assets.publish(self.args)
        upload.assert_not_called()

    def assert_rejected_before_upload(self):
        with mock.patch.object(assets, "upload") as upload:
            with self.assertRaises(ValueError):
                assets.publish(self.args)
            upload.assert_not_called()

    def test_missing_platform_never_publishes_a_partial_manifest(self):
        next(self.root.glob("rpi-demo.*.json")).unlink()
        self.assert_rejected_before_upload()

    def test_mixed_source_commits_are_rejected(self):
        self.edit_fragment(source_commit="b" * 40)
        self.assert_rejected_before_upload()

    def test_mixed_sdk_abi_is_rejected(self):
        self.edit_fragment(sdk={"version": "0.3.20", "plugin_abi": 5})
        self.assert_rejected_before_upload()

    def test_changed_archive_checksum_is_rejected(self):
        next(self.root.glob("rpi-demo-*.zip")).write_bytes(b"corrupted")
        self.assert_rejected_before_upload()

    def test_completed_releases_keep_their_original_assets_on_retry(self):
        with mock.patch.object(assets, "release_exists", return_value=True), \
                mock.patch.object(assets, "check_tag_source"), \
                mock.patch.object(assets, "command", return_value='{"assets": [{"name":"rpi-extension.json"},{"name":"rpi-packages.json"}]}'), \
                mock.patch.object(assets, "upload") as upload:
            assets.publish(self.args)
            upload.assert_not_called()

    def test_individual_archives_have_only_the_declared_library_at_root(self):
        library = self.root / "librpi_demo.so"
        library.write_bytes(b"native library")
        archive = self.root / "extension.tar.gz"
        assets.archive_library(library, archive)
        with tarfile.open(archive) as packaged:
            self.assertEqual(packaged.getnames(), [library.name])
            self.assertEqual(packaged.extractfile(library.name).read(), library.read_bytes())
        zip_archive = next(self.root.glob("rpi-demo-*.zip"))
        with zipfile.ZipFile(zip_archive) as packaged:
            self.assertEqual(packaged.namelist(), ["rpi_demo.dll"])

    def test_workflow_builds_every_target_required_by_the_manifest(self):
        workflow = pathlib.Path(__file__).parents[1] / "workflows/release-assets.yml"
        self.assertEqual(set(re.findall(r"target: ([a-z0-9_-]+)", workflow.read_text())), assets.TARGETS)

    def test_sdk_abi_comes_from_the_resolved_sdk_source(self):
        sdk_root = self.root / "sdk"
        (sdk_root / "src").mkdir(parents=True)
        (sdk_root / "src/lib.rs").write_text("pub const RPI_PLUGIN_ABI_VERSION_UNIFIED: u32 = 4;\n")
        package = {"id": "extension"}
        metadata = {
            "packages": [{"id": "sdk", "version": "0.3.20", "manifest_path": str(sdk_root / "Cargo.toml")}],
            "resolve": {"nodes": [{"id": "extension", "deps": [{"name": "rpi_plugin_sdk", "pkg": "sdk"}]}]},
        }
        self.assertEqual(assets.sdk_identity(package, metadata), self.sdk)
        (sdk_root / "src/lib.rs").write_text("// unknown SDK ABI\n")
        with self.assertRaises(ValueError):
            assets.sdk_identity(package, metadata)

    def test_tag_selection_uses_exact_commit_and_handles_annotated_tags(self):
        tag_spec = importlib.util.spec_from_file_location("release_tags", pathlib.Path(__file__).with_name("select-release-tags.py"))
        selector = importlib.util.module_from_spec(tag_spec)
        tag_spec.loader.exec_module(selector)
        metadata = {"workspace_members": ["demo", "old", "tool", "core"], "packages": [
            {"id": "demo", "name": "rpi-demo", "version": "1.2.3", "publish": None, "targets": [{"crate_types": ["cdylib"]}]},
            {"id": "old", "name": "rpi-old", "version": "0.1.0", "publish": None, "targets": [{"crate_types": ["cdylib"]}]},
            {"id": "tool", "name": "installer", "version": "0.0.0", "publish": [], "targets": [{"crate_types": ["bin"]}]},
            {"id": "core", "name": "rpi-shared", "version": "0.1.0", "publish": None, "targets": [{"crate_types": ["lib"]}]},
        ]}
        refs = {"refs/tags/rpi-demo-v1.2.3": "tag-object", "refs/tags/rpi-demo-v1.2.3^{}": self.args.source_ref,
                "refs/tags/rpi-old-v0.1.0": "b" * 40, "refs/tags/installer-v0.0.0": self.args.source_ref,
                "refs/tags/rpi-shared-v0.1.0": self.args.source_ref}
        self.assertEqual(selector.select(metadata, refs, self.args.source_ref), [self.tag])

    def test_published_tag_must_point_to_the_exact_build_commit(self):
        with mock.patch.object(assets, "command", side_effect=[
            json.dumps({"object": {"type": "tag", "sha": "b" * 40}}),
            json.dumps({"object": {"type": "commit", "sha": self.args.source_ref}}),
        ]):
            assets.check_tag_source(self.args.repository, self.tag, self.args.source_ref)
        with mock.patch.object(assets, "command", return_value=json.dumps({"object": {"type": "commit", "sha": "b" * 40}})):
            with self.assertRaises(ValueError):
                assets.check_tag_source(self.args.repository, self.tag, self.args.source_ref)


class RuntimeAssetTests(unittest.TestCase):
    """Sidecar files declared under `[package.metadata.rpi] assets`."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = pathlib.Path(self.temporary.name)
        self.package_dir = self.root / "rpi-cursor"
        (self.package_dir / "runtime").mkdir(parents=True)
        self.library = self.root / "librpi_cursor.so"
        self.library.write_bytes(b"native library")
        self.worker = b"export const ready = true;\n"
        (self.package_dir / "runtime/main.mjs").write_bytes(self.worker)

    def package(self, declared, name="rpi-cursor"):
        metadata = {} if declared is None else {"rpi": {"assets": declared}}
        return {"name": name, "manifest_path": str(self.package_dir / "Cargo.toml"), "metadata": metadata}

    def load(self, declared):
        return assets.load_declared_assets(self.package(declared), self.library.name)

    def test_legacy_archive_without_declared_assets_is_unchanged(self):
        zip_path = self.root / "legacy.zip"
        tar_path = self.root / "legacy.tar.gz"
        assets.archive_library(self.library, zip_path)
        assets.archive_library(self.library, tar_path)
        with zipfile.ZipFile(zip_path) as packaged:
            self.assertEqual(packaged.namelist(), [self.library.name])
        with tarfile.open(tar_path) as packaged:
            self.assertEqual(packaged.getnames(), [self.library.name])

    def test_packages_without_declared_assets_load_no_sidecars(self):
        self.assertIsNone(self.load(None))
        self.assertIsNone(self.load([]))

    def test_declared_assets_are_archived_beside_the_library_with_an_index(self):
        declared = self.load(["runtime/main.mjs"])
        expected_index = {
            "schema_version": 1,
            "assets": [{"path": "runtime/main.mjs", "size": len(self.worker), "sha256": hashlib.sha256(self.worker).hexdigest()}],
        }
        for name in ("pkg.zip", "pkg.tar.gz"):
            with self.subTest(archive=name):
                destination = self.root / name
                assets.archive_library(self.library, destination, declared)
                assets.verify_archive(destination, self.library, declared)
                members = read_members(destination)
                self.assertEqual(set(members), {self.library.name, "runtime/main.mjs", "runtime-assets.json"})
                self.assertEqual(members["runtime/main.mjs"], self.worker)
                self.assertEqual(json.loads(members["runtime-assets.json"]), expected_index)

    def test_archives_with_declared_assets_are_byte_for_byte_reproducible(self):
        declared = self.load(["runtime/main.mjs"])
        for suffix in (".zip", ".tar.gz"):
            with self.subTest(archive=suffix):
                first = self.root / f"first{suffix}"
                second = self.root / f"second{suffix}"
                assets.archive_library(self.library, first, declared)
                assets.archive_library(self.library, second, declared)
                self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_unsafe_or_inconsistent_declarations_are_rejected_before_archiving(self):
        cases = [
            "/etc/passwd",
            "../outside.mjs",
            "runtime\\main.mjs",
            "C:main.mjs",
            ".env",
            "./runtime/main.mjs",
            "runtime/",
            "runtime/node_modules/dep.mjs",
            "Runtime/node_modules/dep.mjs",
            "native/helper.so",
            "native/helper.DLL",
            "runtime-assets.json",
            "x" * 513,
            ["runtime/main.mjs", "Runtime/Main.mjs"],
            ["runtime", "runtime/main.mjs"],
        ]
        for declared in cases:
            with self.subTest(declared=declared):
                with self.assertRaises(ValueError):
                    self.load(declared if isinstance(declared, list) else [declared])

    def test_windows_device_names_and_trailing_dots_are_rejected_by_the_path_rule(self):
        for path in ["runtime/CON.mjs", "runtime/nul", "runtime/com1.txt", "runtime/main.mjs.", "runtime//main.mjs"]:
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "invalid asset path"):
                    assets.validate_asset_path(path)
        for path in ["runtime/CONSOLE.mjs", "runtime/com10.mjs", "runtime/main.mjs"]:
            with self.subTest(path=path):
                assets.validate_asset_path(path)

    def test_missing_linked_and_oversized_sidecars_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            self.load(["runtime/absent.mjs"])
        os.symlink(self.package_dir / "runtime/main.mjs", self.package_dir / "runtime/link.mjs")
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            self.load(["runtime/link.mjs"])
        os.symlink(self.package_dir / "runtime", self.package_dir / "linked")
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.load(["linked/main.mjs"])
        with mock.patch.object(assets, "MAX_ASSET_BYTES", 4):
            with self.assertRaisesRegex(ValueError, "too large"):
                self.load(["runtime/main.mjs"])

    def test_too_many_sidecars_are_rejected(self):
        for index in range(127):
            (self.package_dir / f"runtime/f{index}.mjs").write_bytes(b"x")
        with self.assertRaisesRegex(ValueError, "declares 127 assets"):
            self.load([f"runtime/f{index}.mjs" for index in range(127)])

    def test_assets_must_be_a_list_of_relative_paths(self):
        for declared in ("runtime/main.mjs", [1], {"path": "runtime/main.mjs"}):
            with self.subTest(declared=declared):
                with self.assertRaises(ValueError):
                    self.load(declared)

    def test_expanded_archive_size_is_bounded(self):
        declared = self.load(["runtime/main.mjs"])
        with mock.patch.object(assets, "MAX_ARCHIVE_BYTES", 40):
            with self.assertRaisesRegex(ValueError, "exceeds size limit"):
                assets.archive_library(self.library, self.root / "big.zip", declared)

    def test_read_back_verification_rejects_a_mismatched_declaration(self):
        declared = self.load(["runtime/main.mjs"])
        destination = self.root / "pkg.zip"
        assets.archive_library(self.library, destination, declared)
        tampered = [dict(declared[0], sha256="0" * 64)]
        with self.assertRaises(ValueError):
            assets.verify_archive(destination, self.library, tampered)

    def test_limits_mirror_the_host_installer(self):
        self.assertEqual(assets.MAX_ENTRIES, 128)
        self.assertEqual(assets.MAX_ASSET_BYTES, 128 * 1024 * 1024)
        self.assertEqual(assets.MAX_ARCHIVE_BYTES, 256 * 1024 * 1024)
        self.assertEqual(assets.MAX_ASSET_PATH, 512)
        self.assertEqual(assets.RUNTIME_ASSETS_FILE, "runtime-assets.json")


if __name__ == "__main__":
    unittest.main()
