from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BUILDER_PATH = REPOSITORY_ROOT / "scripts" / "build_distributions.py"
SPEC = importlib.util.spec_from_file_location("ios_icon_studio_distribution_builder", BUILDER_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("could not load distribution builder")
BUILDER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = BUILDER
SPEC.loader.exec_module(BUILDER)


class DistributionBuilderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.allowlist = BUILDER.read_allowlist(REPOSITORY_ROOT)
        cls.canonical_files = BUILDER.verify_canonical_source(REPOSITORY_ROOT, cls.allowlist)
        cls.version = BUILDER.read_version(REPOSITORY_ROOT)

    def test_pinned_canonical_source_is_exact_and_clean(self) -> None:
        self.assertEqual(len(self.allowlist["files"]), 38)
        self.assertEqual(len(self.canonical_files), 38)
        self.assertEqual(self.version, "0.2.0")

    def test_paths_reject_traversal_portability_and_collisions(self) -> None:
        for value in ("../escape", "/absolute", "C:/drive", "a\\b", "CON.txt", "bad.", "a//b"):
            with self.subTest(value=value), self.assertRaises(BUILDER.DistributionError):
                BUILDER.validate_relative_path(value)
        for values in (
            ("Name.txt", "name.TXT"),
            ("a", "a/b"),
            ("A/one.txt", "a/two.txt"),
        ):
            with self.subTest(values=values), self.assertRaises(BUILDER.DistributionError):
                BUILDER.validate_path_set(values)
        self.assertEqual(BUILDER.validate_relative_path("scripts/ios_icon_studio.py"), "scripts/ios_icon_studio.py")

    def test_filesystem_inventory_rejects_unlisted_and_symlink_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "tree"
            (root / "nested").mkdir(parents=True)
            (root / "nested" / "listed.txt").write_bytes(b"listed")
            BUILDER.validate_filesystem_inventory(root, ["nested/listed.txt"])
            (root / "extra.txt").write_bytes(b"unlisted")
            with self.assertRaises(BUILDER.DistributionError):
                BUILDER.validate_filesystem_inventory(root, ["nested/listed.txt"])
            (root / "extra.txt").unlink()
            external = Path(temporary) / "outside.txt"
            external.write_bytes(b"outside")
            (root / "linked.txt").symlink_to(external)
            with self.assertRaises(BUILDER.DistributionError):
                BUILDER.validate_filesystem_inventory(root, ["nested/listed.txt"])

    def test_former_historical_link_cannot_escape_skill_root(self) -> None:
        with self.assertRaisesRegex(BUILDER.DistributionError, "link escapes the packaged Skill"):
            BUILDER.audit_skill_references({
                "references/s2-plan.md": b"[historical evidence](../../../outside/private.md)",
            })

    def test_dirty_canonical_source_is_rejected(self) -> None:
        original = BUILDER._run_git

        def dirty_status(repo_root: Path, *args: str, **kwargs: object) -> bytes:
            if args and args[0] == "status":
                return b" M skills/ios-icon-studio/SKILL.md\n"
            return original(repo_root, *args, **kwargs)

        with patch.object(BUILDER, "_run_git", side_effect=dirty_status):
            with self.assertRaisesRegex(BUILDER.DistributionError, "canonical Skill path"):
                BUILDER.verify_canonical_source(REPOSITORY_ROOT, self.allowlist)

    def test_plugin_schema_manifest_and_marketplace_resolution(self) -> None:
        payloads = BUILDER._build_payloads(
            REPOSITORY_ROOT,
            self.allowlist,
            self.canonical_files,
            self.version,
        )
        plugin_payload = payloads["plugin"]
        manifest = BUILDER.read_json_bytes(
            plugin_payload["plugins/ios-icon-studio/plugin.json"], "plugin manifest"
        )
        schema = BUILDER.read_pinned_plugin_schema(REPOSITORY_ROOT)
        BUILDER.validate_plugin_manifest(
            manifest,
            schema,
            self.version,
            BUILDER.parse_skill_metadata(self.canonical_files["skills/ios-icon-studio/SKILL.md"])["description"],
        )
        with self.assertRaises(BUILDER.DistributionError):
            BUILDER.validate_plugin_manifest({**manifest, "mcp": "unsupported"}, schema, self.version, manifest["description"])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for relative, data in plugin_payload.items():
                if relative != "distribution-inventory.json":
                    BUILDER._write_exclusive(root.joinpath(*Path(relative).parts), data)
            marketplace = BUILDER.read_json_bytes(
                plugin_payload[".agents/plugins/marketplace.json"], "marketplace"
            )
            resolved = BUILDER.validate_marketplace(marketplace, root)
            self.assertEqual(resolved, "plugins/ios-icon-studio")

    def test_archive_is_deterministic_and_rejects_bad_members(self) -> None:
        payload = {"folder/file.txt": b"fixed bytes", "manifest.json": b"{}\n"}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first.zip"
            second = root / "second.zip"
            BUILDER.write_archive(first, payload)
            BUILDER.write_archive(second, payload)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            BUILDER.verify_archive(first, payload)

            traversal = root / "traversal.zip"
            with zipfile.ZipFile(traversal, "w", compression=zipfile.ZIP_STORED) as archive:
                archive.writestr("../escape.txt", b"outside")
            with self.assertRaises(BUILDER.DistributionError):
                BUILDER.verify_archive(traversal, payload)

            corrupted = root / "corrupted.zip"
            BUILDER.write_archive(corrupted, {"folder/file.txt": b"fixed bytes", "manifest.json": b"{x\n"})
            with self.assertRaises(BUILDER.DistributionError):
                BUILDER.verify_archive(corrupted, payload)

    def test_failed_publication_cleans_only_new_destination(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging = root / "staging"
            (staging / "child").mkdir(parents=True)
            (staging / "child" / "file").write_bytes(b"data")
            destination = root / "new-output"
            with patch.object(shutil, "copytree", side_effect=OSError("injected copy failure")):
                with self.assertRaises(OSError):
                    BUILDER._publish_tree_no_clobber(staging, destination)
            self.assertFalse(destination.exists())

            existing = root / "existing"
            existing.mkdir()
            marker = existing / "keep.txt"
            marker.write_bytes(b"keep")
            with self.assertRaises(BUILDER.DistributionError):
                BUILDER._publish_tree_no_clobber(staging, existing)
            self.assertEqual(marker.read_bytes(), b"keep")

    def assert_archive_legal_files(self, archive: zipfile.ZipFile) -> set[str]:
        names = {"LICENSE", "LICENSING.md", "NOTICE", "THIRD-PARTY.md"}
        inventory = json.loads(archive.read("distribution-inventory.json"))
        records = {item["path"]: item for item in inventory["files"]}
        for name in names:
            data = (REPOSITORY_ROOT / name).read_bytes()
            self.assertEqual(archive.read(name), data)
            self.assertEqual(records[name]["sha256"], BUILDER.sha256_bytes(data))
            self.assertEqual(records[name]["size"], len(data))
        return names

    def test_two_complete_builds_match_and_preserve_no_clobber(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "build-a"
            second = root / "build-b"
            BUILDER.build_distributions(REPOSITORY_ROOT, first)
            BUILDER.build_distributions(REPOSITORY_ROOT, second)
            self.assertEqual(BUILDER.verify_build(REPOSITORY_ROOT, first), BUILDER.verify_build(REPOSITORY_ROOT, second))
            first_files = BUILDER._package_root_payload(first)
            second_files = BUILDER._package_root_payload(second)
            self.assertEqual(first_files, second_files)
            first_archives = {path.name: path.read_bytes() for path in (first / "archives").iterdir()}
            second_archives = {path.name: path.read_bytes() for path in (second / "archives").iterdir()}
            self.assertEqual(first_archives, second_archives)
            for name in first_archives:
                with zipfile.ZipFile(first / "archives" / name) as archive:
                    self.assert_archive_legal_files(archive)
            sentinel = first / "sentinel.txt"
            sentinel.write_bytes(b"preserve")
            with self.assertRaises(BUILDER.DistributionError):
                BUILDER.build_distributions(REPOSITORY_ROOT, first)
            self.assertEqual(sentinel.read_bytes(), b"preserve")

    def test_claude_layout_identity_and_reproducibility(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            first, second = (Path(temporary) / name for name in ("first", "second"))
            report = BUILDER.build_distributions(REPOSITORY_ROOT, first, "claude")
            self.assertEqual(report, BUILDER.build_distributions(REPOSITORY_ROOT, second, "claude"))
            self.assertEqual(report, BUILDER.verify_build(REPOSITORY_ROOT, first, "claude"))
            with self.assertRaises(BUILDER.DistributionError):
                BUILDER.verify_build(REPOSITORY_ROOT, first)
            with self.assertRaises(BUILDER.DistributionError):
                BUILDER.build_distributions(REPOSITORY_ROOT, first, "claude")
            canonical = BUILDER._skill_relative_paths(self.canonical_files)
            for artifact, prefix in zip(report["artifacts"], (
                ".claude/skills/ios-icon-studio/", "skills/ios-icon-studio/",
            )):
                path = artifact["archive"]
                self.assertEqual((first / path).read_bytes(), (second / path).read_bytes())
                with zipfile.ZipFile(first / path) as archive:
                    expected = {prefix + name for name in canonical} | {"distribution-inventory.json"}
                    expected.update(self.assert_archive_legal_files(archive))
                    if artifact["distribution"] == "claude-plugin":
                        expected.add(".claude-plugin/plugin.json")
                        manifest = json.loads(archive.read(".claude-plugin/plugin.json"))
                        self.assertEqual(set(manifest), {"name", "version", "description"})
                        self.assertEqual(manifest["name"], "ios-icon-studio")
                        self.assertEqual(manifest["version"], self.version)
                    self.assertEqual(set(archive.namelist()), expected)
                    for name, data in canonical.items():
                        self.assertEqual(archive.read(prefix + name), data)
            manifest_path = first / "plugin-root/.claude-plugin/plugin.json"
            manifest_path.write_text("{}")
            with self.assertRaises(BUILDER.DistributionError):
                BUILDER.verify_build(REPOSITORY_ROOT, first, "claude")

    def test_packaged_runtime_import_and_safe_unavailable_result(self) -> None:
        skill_files = BUILDER._skill_relative_paths(self.canonical_files)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill_root = root / "skill"
            for relative, data in skill_files.items():
                BUILDER._write_exclusive(skill_root.joinpath(*Path(relative).parts), data)
            entrypoint = skill_root / "scripts" / "ios_icon_studio.py"
            help_result = subprocess.run(
                [sys.executable, str(entrypoint), "--help"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            workspace = root / "workspace"
            workspace.mkdir()
            request = {
                "contract_version": "1.0",
                "request_id": "distribution-smoke",
                "operation": "image.generate.v1",
                "inputs": {},
                "outputs": {},
            }
            request_path = workspace / "request.json"
            request_path.write_text(json.dumps(request), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(entrypoint), "--workspace", str(workspace), "--request", "request.json"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            envelope = json.loads(result.stdout)
            self.assertEqual(envelope["status"], "unavailable")
            self.assertEqual(envelope["outputs"]["operation"], "image.generate.v1")
            self.assertIn("host-agent-owned", envelope["outputs"]["reason"])


if __name__ == "__main__":
    unittest.main()
