#!/usr/bin/env python3
"""Build and verify deterministic, offline iOS Icon Studio distributions."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
import zipfile
from pathlib import Path, PurePosixPath


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
BASELINE_COMMIT = "3d51ee587e1aa6e0907b1fcd5d146f50d100ff01"
BASELINE_TREE = "687004a6150215125b6db7be67deb337d0d4b4fc"
CANONICAL_ROOT = "skills/ios-icon-studio"
ALLOWLIST_PATH = Path("distribution/allowlist-v1.json")
VERSION_PATH = Path("distribution/version.json")
PLUGIN_SCHEMA_PATH = Path("distribution/schemas/agent-plugins-1.0.0-plugin.schema.json")
PLUGIN_SCHEMA_URL = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
PLUGIN_SCHEMA_SHA256 = "0a4aad95ce337878ad38802ebf0daa3fde76abe3f65400c86bcbb1ec0b3ab883"
PLUGIN_NAME = "ios-icon-studio"
MARKETPLACE_NAME = "ios-icon-studio-local"
MARKETPLACE_SOURCE_PATH = "./plugins/ios-icon-studio"
ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
MAX_PACKAGE_BYTES = 8 * 1024 * 1024
MAX_PACKAGE_FILES = 64

SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
SKILL_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", re.DOTALL)
MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")
DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
WINDOWS_RESERVED_RE = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$",
    re.IGNORECASE,
)


class DistributionError(Exception):
    """A fail-closed packaging or verification error."""


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise DistributionError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> object:
    raise DistributionError(f"non-finite JSON constant is not allowed: {value}")


def read_json_bytes(data: bytes, label: str) -> object:
    try:
        return json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_strict_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DistributionError(f"{label} is not valid UTF-8 JSON: {exc}") from exc


def canonical_json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_within(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def validate_relative_path(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise DistributionError("paths must be nonempty strings")
    if value.startswith("/") or value.startswith("//") or DRIVE_PREFIX_RE.match(value):
        raise DistributionError(f"absolute or drive-prefixed path is forbidden: {value!r}")
    if "\\" in value or "\x00" in value:
        raise DistributionError(f"backslash or NUL in path: {value!r}")
    if unicodedata.normalize("NFC", value) != value:
        raise DistributionError(f"path is not Unicode NFC normalized: {value!r}")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise DistributionError(f"empty, dot, or traversal path component: {value!r}")
    for part in parts:
        if any(unicodedata.category(char) == "Cc" for char in part):
            raise DistributionError(f"control character in path: {value!r}")
        if any(char in '<>:"|?*' for char in part):
            raise DistributionError(f"nonportable path character: {value!r}")
        if part.endswith((".", " ")):
            raise DistributionError(f"trailing dot or space in path component: {value!r}")
        if WINDOWS_RESERVED_RE.match(part):
            raise DistributionError(f"reserved Windows path component: {value!r}")
    if PurePosixPath(value).as_posix() != value:
        raise DistributionError(f"path is not normalized POSIX form: {value!r}")
    return value


def validate_path_set(paths: list[str] | tuple[str, ...] | set[str]) -> list[str]:
    normalized = [validate_relative_path(path) for path in paths]
    seen: dict[str, str] = {}
    folded_paths: set[str] = set()
    folded_components: dict[str, str] = {}
    for path in normalized:
        key = unicodedata.normalize("NFC", path).casefold()
        prior = seen.get(key)
        if prior is not None:
            raise DistributionError(f"case-fold or Unicode path collision: {prior!r} and {path!r}")
        seen[key] = path
        folded_paths.add(key)
        parts = PurePosixPath(path).parts
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            folded_prefix = unicodedata.normalize("NFC", prefix).casefold()
            previous_prefix = folded_components.get(folded_prefix)
            if previous_prefix is not None and previous_prefix != prefix:
                raise DistributionError(
                    f"case-fold or Unicode directory collision: {previous_prefix!r} and {prefix!r}"
                )
            folded_components[folded_prefix] = prefix
    for path in normalized:
        parts = PurePosixPath(path).parts
        for index in range(1, len(parts)):
            parent = "/".join(parts[:index])
            if unicodedata.normalize("NFC", parent).casefold() in folded_paths:
                raise DistributionError(f"file and directory path collision: {parent!r} and {path!r}")
    return normalized


def _run_git(repo_root: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise DistributionError(f"could not run Git: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise DistributionError(f"Git command failed ({' '.join(args)}): {detail}")
    return result.stdout


def _git_tree_entries(repo_root: Path, revision: str) -> list[dict[str, object]]:
    raw = _run_git(repo_root, "ls-tree", "-rlz", "--full-tree", revision, "--", CANONICAL_ROOT)
    entries: list[dict[str, object]] = []
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            header, path_bytes = record.split(b"\t", 1)
            mode, kind, object_id, size_text = header.decode("ascii").split()
            path = path_bytes.decode("utf-8")
            size = int(size_text)
        except (ValueError, UnicodeDecodeError) as exc:
            raise DistributionError(f"cannot parse Git tree entry: {record!r}") from exc
        if mode != "100644" or kind != "blob":
            raise DistributionError(f"canonical path is not a regular 100644 blob: {path}")
        entries.append({"path": path, "git_blob": object_id, "size": size})
    return entries


def _git_blob_sha256(repo_root: Path, object_id: str) -> str:
    data = _run_git(repo_root, "cat-file", "blob", object_id)
    return sha256_bytes(data)


def read_allowlist(repo_root: Path) -> dict[str, object]:
    path = repo_root / ALLOWLIST_PATH
    data = _read_regular_file(path, "canonical allowlist")
    value = read_json_bytes(data, "canonical allowlist")
    if not isinstance(value, dict):
        raise DistributionError("canonical allowlist root must be an object")
    expected_keys = {"format", "source_commit", "source_tree", "file_count", "files"}
    if set(value) != expected_keys:
        raise DistributionError("canonical allowlist has unexpected or missing fields")
    if value["format"] != "ios-icon-studio-canonical-allowlist-v1":
        raise DistributionError("unsupported canonical allowlist format")
    if value["source_commit"] != BASELINE_COMMIT or value["source_tree"] != BASELINE_TREE:
        raise DistributionError("canonical allowlist does not identify the pinned canonical baseline")
    files = value["files"]
    if not isinstance(files, list) or value["file_count"] != 38 or len(files) != 38:
        raise DistributionError("canonical allowlist must contain exactly 38 files")
    paths: list[str] = []
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"path", "git_blob", "size", "sha256"}:
            raise DistributionError("allowlist entries must contain path, git_blob, size, and sha256")
        path_value = validate_relative_path(entry["path"])
        if not _is_within(path_value, CANONICAL_ROOT):
            raise DistributionError(f"allowlisted path is outside the canonical Skill: {path_value}")
        if not isinstance(entry["git_blob"], str) or not re.fullmatch(r"[0-9a-f]{40}", entry["git_blob"]):
            raise DistributionError(f"invalid Git blob identity for {path_value}")
        if not isinstance(entry["size"], int) or isinstance(entry["size"], bool) or entry["size"] < 0:
            raise DistributionError(f"invalid byte size for {path_value}")
        if not isinstance(entry["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]):
            raise DistributionError(f"invalid SHA-256 for {path_value}")
        paths.append(path_value)
    validate_path_set(paths)
    if paths != sorted(paths):
        raise DistributionError("canonical allowlist paths must be sorted")
    return value


def _read_regular_file(path: Path, label: str) -> bytes:
    try:
        info = path.lstat()
    except OSError as exc:
        raise DistributionError(f"missing {label}: {path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise DistributionError(f"{label} must be a regular file: {path}")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise DistributionError(f"could not read {label}: {path}: {exc}") from exc


def _walk_regular_tree(root: Path) -> tuple[list[str], list[str]]:
    try:
        root_info = root.lstat()
    except OSError as exc:
        raise DistributionError(f"missing directory: {root}") from exc
    if not stat.S_ISDIR(root_info.st_mode):
        raise DistributionError(f"path must be a real directory, not a symlink: {root}")
    files: list[str] = []
    directories: list[str] = []
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        relative_directory = current_path.relative_to(root).as_posix()
        if relative_directory != ".":
            directories.append(relative_directory)
        for dirname in list(dirnames):
            path = current_path / dirname
            mode = path.lstat().st_mode
            if not stat.S_ISDIR(mode):
                raise DistributionError(f"symlink or non-directory entry is forbidden: {path}")
        for filename in filenames:
            path = current_path / filename
            mode = path.lstat().st_mode
            if not stat.S_ISREG(mode):
                raise DistributionError(f"symlink or special file is forbidden: {path}")
            relative = path.relative_to(root).as_posix()
            validate_relative_path(relative)
            files.append(relative)
    validate_path_set(files)
    return sorted(files), sorted(directories)


def validate_filesystem_inventory(root: Path, expected_paths: list[str] | tuple[str, ...] | set[str]) -> None:
    expected_files = sorted(validate_path_set(list(expected_paths)))
    actual_files, actual_directories = _walk_regular_tree(root)
    expected_directories = sorted(
        {
            parent.as_posix()
            for path in expected_files
            for parent in PurePosixPath(path).parents
            if parent.as_posix() != "."
        }
    )
    if actual_files != expected_files:
        missing = sorted(set(expected_files) - set(actual_files))
        extra = sorted(set(actual_files) - set(expected_files))
        raise DistributionError(f"file inventory mismatch; missing={missing}, unlisted={extra}")
    if actual_directories != expected_directories:
        missing = sorted(set(expected_directories) - set(actual_directories))
        extra = sorted(set(actual_directories) - set(expected_directories))
        raise DistributionError(f"directory inventory mismatch; missing={missing}, unlisted={extra}")


def verify_canonical_source(repo_root: Path, allowlist: dict[str, object]) -> dict[str, bytes]:
    repo_root = repo_root.resolve(strict=True)
    expected = allowlist["files"]
    assert isinstance(expected, list)
    expected_git = [
        {"path": entry["path"], "git_blob": entry["git_blob"], "size": entry["size"]}
        for entry in expected
    ]
    tree = _run_git(repo_root, "rev-parse", "--verify", f"{BASELINE_COMMIT}^{{tree}}").decode().strip()
    if tree != BASELINE_TREE:
        raise DistributionError("approved source commit resolves to a different Git tree")
    if _git_tree_entries(repo_root, BASELINE_COMMIT) != expected_git:
        raise DistributionError("allowlist Git blob identities or byte sizes differ from the approved baseline")
    if _git_tree_entries(repo_root, "HEAD") != expected_git:
        raise DistributionError("current HEAD canonical Skill tree differs from the approved baseline")
    status = _run_git(
        repo_root,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--",
        CANONICAL_ROOT,
    )
    if status:
        raise DistributionError("canonical Skill path has staged, modified, deleted, or untracked files")

    prefix_root = repo_root / CANONICAL_ROOT
    for ancestor in (repo_root / "skills", prefix_root):
        try:
            mode = ancestor.lstat().st_mode
        except OSError as exc:
            raise DistributionError(f"missing canonical source directory: {ancestor}") from exc
        if not stat.S_ISDIR(mode):
            raise DistributionError(f"canonical source directory must not be a symlink: {ancestor}")
    relative_paths = [entry["path"][len(CANONICAL_ROOT) + 1 :] for entry in expected]
    validate_filesystem_inventory(prefix_root, relative_paths)
    result: dict[str, bytes] = {}
    for entry in expected:
        path = entry["path"]
        data = _read_regular_file(repo_root / path, f"canonical file {path}")
        if len(data) != entry["size"] or sha256_bytes(data) != entry["sha256"]:
            raise DistributionError(f"canonical file size or SHA-256 differs from allowlist: {path}")
        git_blob = hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()
        if git_blob != entry["git_blob"]:
            raise DistributionError(f"canonical Git blob identity differs from allowlist: {path}")
        result[path] = data
    return result


def read_version(repo_root: Path) -> str:
    value = read_json_bytes(_read_regular_file(repo_root / VERSION_PATH, "distribution version"), "distribution version")
    if not isinstance(value, dict) or set(value) != {"format", "version"}:
        raise DistributionError("distribution version file has unexpected or missing fields")
    if value["format"] != "ios-icon-studio-distribution-version-v1":
        raise DistributionError("unsupported distribution version format")
    version = value["version"]
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        raise DistributionError("distribution version must be valid semantic version text")
    return version


def parse_skill_metadata(skill_bytes: bytes) -> dict[str, str]:
    try:
        text = skill_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DistributionError("SKILL.md must be UTF-8") from exc
    match = SKILL_FRONTMATTER_RE.match(text)
    if match is None:
        raise DistributionError("SKILL.md must start with YAML front matter")
    values: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if not line.strip():
            continue
        key, separator, value = line.partition(":")
        if not separator or key in values:
            raise DistributionError("SKILL.md front matter must contain simple unique key/value fields")
        values[key.strip()] = value.strip().strip("\"'")
    if not values.get("name") or not values.get("description"):
        raise DistributionError("SKILL.md must define nonempty name and description")
    if values["name"] != PLUGIN_NAME:
        raise DistributionError("canonical Skill name does not match the stable package identity")
    return values


def _skill_relative_paths(source_files: dict[str, bytes]) -> dict[str, bytes]:
    prefix = CANONICAL_ROOT + "/"
    result: dict[str, bytes] = {}
    for source_path, data in source_files.items():
        if not source_path.startswith(prefix):
            raise DistributionError(f"canonical source path has unexpected prefix: {source_path}")
        destination = source_path[len(prefix) :]
        validate_relative_path(destination)
        result[destination] = data
    validate_path_set(list(result))
    return result


def audit_skill_references(skill_files: dict[str, bytes]) -> dict[str, object]:
    local_references: set[str] = set()
    for source_path, data in skill_files.items():
        if not source_path.endswith(".md"):
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DistributionError(f"Markdown reference is not UTF-8: {source_path}") from exc
        for match in MARKDOWN_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1]
            target = target.split(None, 1)[0]
            parsed = urllib.parse.urlsplit(target)
            if parsed.scheme or parsed.netloc:
                continue
            path_part = urllib.parse.unquote(parsed.path)
            if not path_part or path_part.startswith("#"):
                continue
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(source_path), path_part))
            if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
                raise DistributionError(f"unclassified Markdown link escapes the packaged Skill: {source_path}: {target}")
            validate_relative_path(resolved)
            if resolved not in skill_files:
                raise DistributionError(f"required packaged reference is missing: {source_path}: {target}")
            local_references.add(resolved)
    return {
        "required_local_references": sorted(local_references),
        "historical_nonruntime_links": [],
    }


SCHEMA_KEYWORDS = {
    "$schema",
    "$id",
    "title",
    "description",
    "type",
    "properties",
    "required",
    "additionalProperties",
    "const",
    "minLength",
    "maxLength",
    "pattern",
    "items",
}


def validate_json_schema_subset(instance: object, schema: object, instance_path: str = "$") -> None:
    """Validate the complete keyword subset used by the pinned Agent Plugins schema."""
    if not isinstance(schema, dict):
        raise DistributionError(f"pinned JSON Schema is malformed at {instance_path}")
    unsupported = set(schema) - SCHEMA_KEYWORDS
    if unsupported:
        raise DistributionError(f"pinned JSON Schema uses unimplemented keywords: {sorted(unsupported)}")
    expected_type = schema.get("type")
    if expected_type == "object" and not isinstance(instance, dict):
        raise DistributionError(f"{instance_path} must be an object")
    if expected_type == "array" and not isinstance(instance, list):
        raise DistributionError(f"{instance_path} must be an array")
    if expected_type == "string" and not isinstance(instance, str):
        raise DistributionError(f"{instance_path} must be a string")
    if expected_type not in {None, "object", "array", "string"}:
        raise DistributionError(f"unsupported JSON Schema type: {expected_type!r}")
    if "const" in schema and instance != schema["const"]:
        raise DistributionError(f"{instance_path} does not match its schema constant")
    if isinstance(instance, str):
        if len(instance) < schema.get("minLength", 0):
            raise DistributionError(f"{instance_path} is shorter than the schema minimum")
        if len(instance) > schema.get("maxLength", 2**63):
            raise DistributionError(f"{instance_path} is longer than the schema maximum")
        pattern = schema.get("pattern")
        if pattern is not None and re.search(pattern, instance) is None:
            raise DistributionError(f"{instance_path} does not match the schema pattern")
    if isinstance(instance, dict):
        required = schema.get("required", [])
        if not isinstance(required, list) or any(not isinstance(key, str) for key in required):
            raise DistributionError(f"invalid required list in schema at {instance_path}")
        missing = set(required) - set(instance)
        if missing:
            raise DistributionError(f"{instance_path} is missing required fields: {sorted(missing)}")
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            raise DistributionError(f"invalid properties schema at {instance_path}")
        additional = schema.get("additionalProperties", True)
        for key, value in instance.items():
            child_schema = properties.get(key)
            if child_schema is not None:
                validate_json_schema_subset(value, child_schema, f"{instance_path}.{key}")
            elif additional is False:
                raise DistributionError(f"{instance_path} has an unsupported field: {key}")
            elif isinstance(additional, dict):
                validate_json_schema_subset(value, additional, f"{instance_path}.{key}")
    if isinstance(instance, list) and "items" in schema:
        item_schema = schema["items"]
        for index, value in enumerate(instance):
            validate_json_schema_subset(value, item_schema, f"{instance_path}[{index}]")


def read_pinned_plugin_schema(repo_root: Path) -> dict[str, object]:
    data = _read_regular_file(repo_root / PLUGIN_SCHEMA_PATH, "pinned Agent Plugins schema")
    if sha256_bytes(data) != PLUGIN_SCHEMA_SHA256:
        raise DistributionError("pinned Agent Plugins schema SHA-256 does not match its recorded upstream copy")
    schema = read_json_bytes(data, "pinned Agent Plugins schema")
    if not isinstance(schema, dict) or schema.get("$id") != PLUGIN_SCHEMA_URL:
        raise DistributionError("pinned Agent Plugins schema identity is incorrect")
    return schema


def validate_plugin_manifest(manifest: object, schema: dict[str, object], version: str, description: str) -> None:
    validate_json_schema_subset(manifest, schema)
    if not isinstance(manifest, dict):
        raise DistributionError("Plugin manifest root must be an object")
    if manifest.get("name") != PLUGIN_NAME:
        raise DistributionError("Plugin manifest name differs from the stable identity")
    if manifest.get("version") != version or not SEMVER_RE.fullmatch(version):
        raise DistributionError("Plugin manifest version does not match the explicit distribution version")
    if manifest.get("description") != description:
        raise DistributionError("Plugin description must be sourced from canonical Skill metadata")
    if set(manifest) != {"$schema", "name", "version", "description"}:
        raise DistributionError("Plugin manifest contains undocumented or unnecessary fields")


def make_plugin_manifest(version: str, description: str) -> dict[str, str]:
    return {
        "$schema": PLUGIN_SCHEMA_URL,
        "name": PLUGIN_NAME,
        "version": version,
        "description": description,
    }


def make_marketplace(display_name: str) -> dict[str, object]:
    return {
        "name": MARKETPLACE_NAME,
        "interface": {"displayName": display_name},
        "plugins": [
            {
                "name": PLUGIN_NAME,
                "source": {"source": "local", "path": MARKETPLACE_SOURCE_PATH},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                "category": "Productivity",
            }
        ],
    }


def validate_marketplace(
    marketplace: object,
    plugin_root: Path | None = None,
) -> str:
    if not isinstance(marketplace, dict) or set(marketplace) != {"name", "interface", "plugins"}:
        raise DistributionError("marketplace must use the documented name/interface/plugins structure")
    if marketplace["name"] != MARKETPLACE_NAME:
        raise DistributionError("marketplace name is not the stable local identity")
    interface = marketplace["interface"]
    if not isinstance(interface, dict) or set(interface) != {"displayName"}:
        raise DistributionError("marketplace interface must contain only documented displayName metadata")
    if not isinstance(interface["displayName"], str) or not interface["displayName"]:
        raise DistributionError("marketplace displayName must be nonempty")
    plugins = marketplace["plugins"]
    if not isinstance(plugins, list) or len(plugins) != 1 or not isinstance(plugins[0], dict):
        raise DistributionError("marketplace must contain exactly one Plugin entry")
    entry = plugins[0]
    if set(entry) != {"name", "source", "policy", "category"} or entry["name"] != PLUGIN_NAME:
        raise DistributionError("marketplace Plugin entry has unexpected fields or identity")
    source = entry["source"]
    if not isinstance(source, dict) or set(source) != {"source", "path"}:
        raise DistributionError("marketplace source must contain only source and path")
    if source["source"] != "local" or source["path"] != MARKETPLACE_SOURCE_PATH:
        raise DistributionError("marketplace source must use the documented local source path")
    if not isinstance(entry["policy"], dict) or entry["policy"] != {
        "installation": "AVAILABLE",
        "authentication": "ON_INSTALL",
    }:
        raise DistributionError("marketplace policy differs from the documented local example")
    if entry["category"] != "Productivity":
        raise DistributionError("marketplace category differs from the documented category")
    relative = source["path"][2:]
    validate_relative_path(relative)
    if plugin_root is not None and not (plugin_root / relative / "plugin.json").is_file():
        raise DistributionError("marketplace source.path does not resolve to the packaged Plugin manifest")
    return relative


def _distribution_layout(host: str, version: str) -> tuple[tuple[str, str, str], ...]:
    if host == "codex":
        return (
            ("skill-only", "skill-root", f"ios-icon-studio-skill-{version}.zip"),
            ("plugin", "plugin-root", f"ios-icon-studio-plugin-{version}.zip"),
        )
    if host == "claude":
        return (
            ("claude-skill", "skill-root", f"ios-icon-studio-claude-skill-{version}.zip"),
            ("claude-plugin", "plugin-root", f"ios-icon-studio-claude-plugin-{version}.zip"),
        )
    raise DistributionError(f"unknown distribution host: {host}")


def _canonical_data_for_distribution(
    skill_files: dict[str, bytes],
    distribution: str,
) -> tuple[dict[str, bytes], dict[str, object]]:
    if distribution == "skill-only":
        prefix = ".agents/skills/ios-icon-studio/"
    elif distribution == "plugin":
        prefix = "plugins/ios-icon-studio/skills/ios-icon-studio/"
    elif distribution == "claude-skill":
        prefix = ".claude/skills/ios-icon-studio/"
    elif distribution == "claude-plugin":
        prefix = "skills/ios-icon-studio/"
    else:
        raise DistributionError(f"unknown distribution profile: {distribution}")
    payload: dict[str, bytes] = {}
    for relative, data in skill_files.items():
        path = prefix + relative
        validate_relative_path(path)
        payload[path] = data
    audit = audit_skill_references(skill_files)
    return payload, audit


def _build_payloads(
    repo_root: Path,
    allowlist: dict[str, object],
    source_files: dict[str, bytes],
    version: str,
    host: str = "codex",
) -> dict[str, dict[str, bytes]]:
    skill_files = _skill_relative_paths(source_files)
    metadata = parse_skill_metadata(skill_files["SKILL.md"])
    layout = _distribution_layout(host, version)
    legal_files = {
        name: _read_regular_file(repo_root / name, name)
        for name in ("LICENSE", "LICENSING.md", "NOTICE", "THIRD-PARTY.md")
    }
    if host == "claude":
        inventories = {}
        for distribution, _, _ in layout:
            payload, audit = _canonical_data_for_distribution(skill_files, distribution)
            payload.update(legal_files)
            if distribution == "claude-plugin":
                payload[".claude-plugin/plugin.json"] = canonical_json_bytes({
                    "name": PLUGIN_NAME,
                    "version": version,
                    "description": metadata["description"],
                })
            inventories[distribution] = _with_inventory(payload, distribution, version, allowlist, audit)
        return inventories

    display_match = re.search(
        r'(?m)^\s*display_name:\s*["\']([^"\']+)["\']\s*$',
        skill_files["agents/openai.yaml"].decode("utf-8"),
    )
    if display_match is None:
        raise DistributionError("agent UI metadata must provide the documented display name")
    display_name = display_match.group(1)
    schema = read_pinned_plugin_schema(repo_root)
    plugin_manifest = make_plugin_manifest(version, metadata["description"])
    validate_plugin_manifest(plugin_manifest, schema, version, metadata["description"])
    marketplace = make_marketplace(display_name)
    validate_marketplace(marketplace)

    skill_payload, skill_audit = _canonical_data_for_distribution(skill_files, "skill-only")
    plugin_payload, plugin_audit = _canonical_data_for_distribution(skill_files, "plugin")
    plugin_payload["plugins/ios-icon-studio/plugin.json"] = canonical_json_bytes(plugin_manifest)
    plugin_payload[".agents/plugins/marketplace.json"] = canonical_json_bytes(marketplace)
    skill_payload.update(legal_files)
    plugin_payload.update(legal_files)
    if skill_audit != plugin_audit:
        raise DistributionError("Skill-only and Plugin reference audits diverged")
    return {
        "skill-only": _with_inventory(skill_payload, "skill-only", version, allowlist, skill_audit),
        "plugin": _with_inventory(plugin_payload, "plugin", version, allowlist, plugin_audit),
    }


def _with_inventory(
    payload: dict[str, bytes],
    distribution: str,
    version: str,
    allowlist: dict[str, object],
    reference_audit: dict[str, object],
) -> dict[str, bytes]:
    validate_path_set(list(payload))
    inventory = {
        "format": "ios-icon-studio-distribution-inventory-v1",
        "distribution": distribution,
        "version": version,
        "source": {
            "commit": allowlist["source_commit"],
            "tree": allowlist["source_tree"],
            "allowlist": "distribution/allowlist-v1.json",
        },
        "file_count": len(payload),
        "files": [
            {"path": path, "size": len(payload[path]), "sha256": sha256_bytes(payload[path])}
            for path in sorted(payload)
        ],
        "skill_reference_audit": reference_audit,
    }
    result = dict(payload)
    result["distribution-inventory.json"] = canonical_json_bytes(inventory)
    return result


def _write_exclusive(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        path.chmod(0o644)
    except FileExistsError as exc:
        raise DistributionError(f"refusing to overwrite existing output: {path}") from exc
    except OSError as exc:
        raise DistributionError(f"could not write output {path}: {exc}") from exc


def write_package_tree(root: Path, payload: dict[str, bytes]) -> None:
    root.mkdir()
    paths = validate_path_set(list(payload))
    for relative in sorted(paths):
        _write_exclusive(root.joinpath(*PurePosixPath(relative).parts), payload[relative])


def write_archive(archive_path: Path, payload: dict[str, bytes]) -> None:
    paths = validate_path_set(list(payload))
    if len(paths) > MAX_PACKAGE_FILES:
        raise DistributionError("package exceeds the file count limit")
    total_size = sum(len(data) for data in payload.values())
    if total_size > MAX_PACKAGE_BYTES:
        raise DistributionError("package exceeds the expanded byte limit")
    try:
        with zipfile.ZipFile(archive_path, mode="x", compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
            archive.comment = b""
            for relative in sorted(paths):
                info = zipfile.ZipInfo(relative, date_time=ZIP_TIMESTAMP)
                info.create_system = 3
                info.compress_type = zipfile.ZIP_STORED
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                info.internal_attr = 0
                info.flag_bits = 0
                info.extra = b""
                info.comment = b""
                archive.writestr(info, payload[relative])
    except FileExistsError as exc:
        raise DistributionError(f"refusing to overwrite existing archive: {archive_path}") from exc
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        raise DistributionError(f"could not create archive {archive_path}: {exc}") from exc


def verify_archive(archive_path: Path, expected_payload: dict[str, bytes]) -> dict[str, object]:
    expected_names = sorted(validate_path_set(list(expected_payload)))
    if len(expected_names) > MAX_PACKAGE_FILES:
        raise DistributionError("expected archive exceeds the file count limit")
    total_size = sum(len(data) for data in expected_payload.values())
    if total_size > MAX_PACKAGE_BYTES:
        raise DistributionError("expected archive exceeds the expanded byte limit")
    try:
        with zipfile.ZipFile(archive_path, mode="r") as archive:
            if archive.comment:
                raise DistributionError("archive comment is not permitted")
            infos = archive.infolist()
            names = [info.filename for info in infos]
            validate_path_set(names)
            if names != expected_names:
                missing = sorted(set(expected_names) - set(names))
                extra = sorted(set(names) - set(expected_names))
                raise DistributionError(f"archive inventory mismatch; missing={missing}, unlisted={extra}")
            if len(infos) > MAX_PACKAGE_FILES:
                raise DistributionError("archive exceeds the file count limit")
            if sum(info.file_size for info in infos) > MAX_PACKAGE_BYTES:
                raise DistributionError("archive exceeds the expanded byte limit")
            for info in infos:
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
                    raise DistributionError(f"archive member is not a regular file: {info.filename}")
                if info.compress_type != zipfile.ZIP_STORED:
                    raise DistributionError(f"archive member uses an unapproved compression method: {info.filename}")
                if info.date_time != ZIP_TIMESTAMP or mode != (stat.S_IFREG | 0o644):
                    raise DistributionError(f"archive member metadata is not canonical: {info.filename}")
                if (
                    info.create_system != 3
                    or info.create_version != 20
                    or info.extract_version != 20
                    or info.internal_attr != 0
                    or info.flag_bits != 0
                    or info.extra
                    or info.comment
                ):
                    raise DistributionError(f"archive member has forbidden extra metadata: {info.filename}")
                data = archive.read(info)
                if data != expected_payload[info.filename]:
                    raise DistributionError(f"archive member bytes differ from the expected payload: {info.filename}")
            bad = archive.testzip()
            if bad is not None:
                raise DistributionError(f"archive CRC failed for member: {bad}")
    except DistributionError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, KeyError) as exc:
        raise DistributionError(f"archive read-back failed: {exc}") from exc
    archive_bytes = _read_regular_file(archive_path, "distribution archive")
    return {"size": len(archive_bytes), "sha256": sha256_bytes(archive_bytes)}


def _package_root_payload(root: Path) -> dict[str, bytes]:
    files, _ = _walk_regular_tree(root)
    result: dict[str, bytes] = {}
    for relative in files:
        result[relative] = _read_regular_file(root.joinpath(*PurePosixPath(relative).parts), relative)
    return result


def _write_build_report(
    root: Path,
    version: str,
    allowlist: dict[str, object],
    payloads: dict[str, dict[str, bytes]],
    host: str = "codex",
) -> dict[str, object]:
    artifacts: list[dict[str, object]] = []
    for distribution, root_name, archive_name in _distribution_layout(host, version):
        payload = payloads[distribution]
        package_root = root / root_name
        write_package_tree(package_root, payload)
        archive_path = root / "archives" / archive_name
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        write_archive(archive_path, payload)
        archive_info = verify_archive(archive_path, payload)
        artifacts.append(
            {
                "distribution": distribution,
                "staging_root": root_name,
                "archive": f"archives/{archive_name}",
                "archive_size": archive_info["size"],
                "archive_sha256": archive_info["sha256"],
                "inventory_sha256": sha256_bytes(payload["distribution-inventory.json"]),
                "payload_file_count": len(payload),
            }
        )
    report = {
        "format": "ios-icon-studio-distribution-build-report-v1",
        "version": version,
        "source": {"commit": allowlist["source_commit"], "tree": allowlist["source_tree"]},
        "artifacts": artifacts,
    }
    _write_exclusive(root / "build-report.json", canonical_json_bytes(report))
    return report


def _expected_output_roots(root: Path, payloads: dict[str, dict[str, bytes]], version: str, host: str = "codex") -> dict[str, object]:
    expected_top = {"skill-root", "plugin-root", "archives", "build-report.json"}
    actual_top = {path.name for path in root.iterdir()}
    if actual_top != expected_top:
        raise DistributionError(f"build output has unlisted or missing top-level entries: {sorted(actual_top ^ expected_top)}")
    artifacts = []
    for distribution, root_name, archive_name in _distribution_layout(host, version):
        expected = payloads[distribution]
        package_root = root / root_name
        validate_filesystem_inventory(package_root, set(expected))
        actual_payload = _package_root_payload(package_root)
        if actual_payload != expected:
            raise DistributionError(f"{distribution} staging tree differs from its deterministic expected payload")
        archive_path = root / "archives" / archive_name
        archive_info = verify_archive(archive_path, expected)
        inventory_sha = sha256_bytes(expected["distribution-inventory.json"])
        artifact_map = {
            "distribution": distribution,
            "staging_root": root_name,
            "archive": f"archives/{archive_name}",
            "archive_size": archive_info["size"],
            "archive_sha256": archive_info["sha256"],
            "inventory_sha256": inventory_sha,
            "payload_file_count": len(expected),
        }
        artifacts.append(artifact_map)
    archives = root / "archives"
    archive_files, archive_directories = _walk_regular_tree(archives)
    if archive_files != sorted(name for _, _, name in _distribution_layout(host, version)):
        raise DistributionError("archive directory contains unlisted or missing files")
    if archive_directories:
        raise DistributionError("archive directory must not contain subdirectories")
    expected_report = {
        "format": "ios-icon-studio-distribution-build-report-v1",
        "version": version,
        "source": {"commit": BASELINE_COMMIT, "tree": BASELINE_TREE},
        "artifacts": artifacts,
    }
    report = read_json_bytes(_read_regular_file(root / "build-report.json", "build report"), "build report")
    if report != expected_report:
        raise DistributionError("build report does not match the verified package bytes")
    return expected_report


def verify_build(repo_root: Path, build_root: Path, host: str = "codex") -> dict[str, object]:
    repo_root = repo_root.resolve(strict=True)
    allowlist = read_allowlist(repo_root)
    source_files = verify_canonical_source(repo_root, allowlist)
    version = read_version(repo_root)
    payloads = _build_payloads(repo_root, allowlist, source_files, version, host)
    layout = _distribution_layout(host, version)
    build_root = build_root.resolve(strict=True)
    actual_files, actual_directories = _walk_regular_tree(build_root)
    expected_top_files = {"build-report.json"}
    if expected_top_files - set(actual_files):
        raise DistributionError("build output is missing build-report.json")
    report = _expected_output_roots(build_root, payloads, version, host)
    if sorted(actual_files) != sorted(
        ["build-report.json"]
        + [f"{root}/{path}" for distribution, root, _ in layout for path in payloads[distribution]]
        + [f"archives/{name}" for _, _, name in layout]
    ):
        raise DistributionError("build output contains files outside the verified distribution inventory")
    expected_dirs = {
        "skill-root",
        "plugin-root",
        "archives",
    }
    for distribution, root_name, _ in layout:
        expected_dirs.update(
            f"{root_name}/{parent.as_posix()}"
            for path in payloads[distribution]
            for parent in PurePosixPath(path).parents
            if parent.as_posix() != "."
        )
    if set(actual_directories) != expected_dirs:
        raise DistributionError("build output contains unlisted or missing directories")
    return report


def _publish_tree_no_clobber(staging: Path, destination: Path) -> None:
    if os.path.lexists(destination):
        raise DistributionError(f"refusing to overwrite existing build directory: {destination}")
    try:
        destination.mkdir(mode=0o755)
    except FileExistsError as exc:
        raise DistributionError(f"refusing to overwrite concurrently created build directory: {destination}") from exc
    marker = destination / ".BUILD-INCOMPLETE"
    try:
        _write_exclusive(marker, b"Build publication is incomplete.\n")
        for child in sorted(staging.iterdir(), key=lambda path: path.name):
            target = destination / child.name
            if os.path.lexists(target):
                raise DistributionError(f"refusing to overwrite existing build output: {target}")
            if child.is_dir():
                shutil.copytree(child, target, symlinks=False)
            else:
                _write_exclusive(target, _read_regular_file(child, child.name))
        marker.unlink()
    except Exception:
        shutil.rmtree(destination)
        raise


def build_distributions(repo_root: Path, output: Path, host: str = "codex") -> dict[str, object]:
    repo_root = repo_root.resolve(strict=True)
    output = output.absolute()
    if not output.name or os.path.lexists(output):
        raise DistributionError(f"output path must be new and absent: {output}")
    if not output.parent.is_dir():
        raise DistributionError(f"output parent directory must already exist: {output.parent}")
    allowlist = read_allowlist(repo_root)
    source_files = verify_canonical_source(repo_root, allowlist)
    version = read_version(repo_root)
    payloads = _build_payloads(repo_root, allowlist, source_files, version, host)
    temp_parent = output.parent
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.building-", dir=temp_parent))
    published = False
    try:
        _write_build_report(staging, version, allowlist, payloads, host)
        verify_build(repo_root, staging, host)
        _publish_tree_no_clobber(staging, output)
        published = True
        return verify_build(repo_root, output, host)
    except Exception:
        if published and os.path.lexists(output):
            try:
                shutil.rmtree(output)
            except OSError:
                pass
        raise
    finally:
        if os.path.lexists(staging):
            shutil.rmtree(staging)


def _command_build(args: argparse.Namespace) -> int:
    report = build_distributions(Path(args.repo), Path(args.output), args.host)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _command_verify(args: argparse.Namespace) -> int:
    report = verify_build(Path(args.repo), Path(args.build), args.host)
    print(json.dumps({"status": "verified", "build": report}, ensure_ascii=False, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build_parser = commands.add_parser("build", help="build both distributions into a new output directory")
    build_parser.add_argument("--repo", default=str(REPOSITORY_ROOT), help="approved Git checkout")
    build_parser.add_argument("--output", required=True, help="new output directory; existing paths are refused")
    verify_parser = commands.add_parser("verify", help="independently verify staging trees and ZIP archives")
    verify_parser.add_argument("--repo", default=str(REPOSITORY_ROOT), help="approved Git checkout")
    verify_parser.add_argument("--build", required=True, help="existing build output directory")
    for command in (build_parser, verify_parser):
        command.add_argument("--host", choices=("codex", "claude"), default="codex")
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            return _command_build(args)
        if args.command == "verify":
            return _command_verify(args)
        raise DistributionError(f"unsupported command: {args.command}")
    except DistributionError as exc:
        print(f"distribution error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
