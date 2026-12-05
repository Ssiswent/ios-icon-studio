"""Read-only discovery for host and Apple icon tools; never changes xcode-select."""

from __future__ import annotations

import os
import plistlib
import platform
import re
import subprocess
import sys
from pathlib import Path

from .safeio import StudioError, run_bounded


def tool_environment(developer_dir: Path | None = None) -> dict[str, str]:
    tool_paths = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    if developer_dir is not None:
        tool_paths.insert(0, str(developer_dir.resolve() / "usr" / "bin"))
    env = {key: os.environ[key] for key in ("HOME", "TMPDIR") if key in os.environ}
    env["PATH"] = os.pathsep.join(tool_paths)
    if developer_dir is not None:
        env["DEVELOPER_DIR"] = str(developer_dir.resolve())
    return env


def _tool(executable: Path, args: list[str], *, developer_dir: Path | None = None) -> dict:
    executable = executable.resolve()
    allowed_system_tools = {Path("/usr/bin/xcodebuild"), Path("/usr/bin/assetutil"), Path("/usr/bin/xcode-select"), Path("/usr/bin/xcrun"), Path("/usr/bin/codesign")}
    trusted_xcode = developer_dir.resolve().parent.parent if developer_dir is not None else None
    if developer_dir is not None and not executable.is_relative_to(trusted_xcode) and executable not in allowed_system_tools:
        return {"status": "unavailable", "path": None, "version": None, "detail": "executable is outside the trusted selected Xcode and fixed system-tool paths"}
    if not executable.is_file() or not os.access(executable, os.X_OK):
        return {"status": "unavailable", "path": None, "version": None, "detail": "executable not found"}
    env = tool_environment(developer_dir)
    try:
        result = run_bounded([str(executable), *args], cwd=developer_dir or executable.parent, timeout=15, env=env)
    except StudioError as exc:
        return {"status": "unknown", "path": str(executable), "version": None, "detail": f"{exc.code}: {exc}"}
    out = result["stdout"] + result["stderr"]
    return {"status": "available" if result["returncode"] == 0 else "unknown", "path": str(executable), "version": out.strip()[:4000], "exit_code": result["returncode"]}


def _bundle_version(bundle: Path) -> dict:
    info = bundle / "Contents" / "Info.plist"
    try:
        with info.open("rb") as handle:
            data = plistlib.load(handle)
        return {"bundle_identifier": data.get("CFBundleIdentifier"), "short_version": data.get("CFBundleShortVersionString"), "bundle_version": data.get("CFBundleVersion")}
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {"short_version": None, "bundle_version": None}


def _verify_apple_bundle(bundle: Path, expected_identifier: str, developer_dir: Path | None = None) -> dict:
    codesign = Path("/usr/bin/codesign")
    if not codesign.is_file() or not os.access(codesign, os.X_OK):
        raise StudioError("untrusted-toolchain", "Apple code-signature verification utility is unavailable")
    env = tool_environment(developer_dir)
    display = run_bounded([str(codesign), "--display", "--verbose=4", str(bundle)], cwd=bundle.parent, timeout=15, env=env)
    text = display["stdout"] + display["stderr"]
    identifier = next((line.partition("=")[2].strip() for line in text.splitlines() if line.startswith("Identifier=")), None)
    authorities = [line.partition("=")[2].strip() for line in text.splitlines() if line.startswith("Authority=")]
    team = next((line.partition("=")[2].strip() for line in text.splitlines() if line.startswith("TeamIdentifier=")), None)
    if display["returncode"] != 0 or identifier != expected_identifier or not authorities or authorities[0] not in {"Apple Mac OS Application Signing", "Software Signing"} or not authorities[-1].startswith("Apple Root CA") or team != "59GAB85EFG":
        raise StudioError("untrusted-toolchain", "Apple bundle signature identity or trust chain does not match the expected Apple-signed application")
    verification = run_bounded([str(codesign), "--verify", "--deep", "--strict", "--verbose=0", str(bundle)], cwd=bundle.parent, timeout=45, env=env)
    if verification["returncode"] != 0:
        raise StudioError("untrusted-toolchain", "Apple bundle code signature failed deep strict verification", {"stderr": verification["stderr"][:1000]})
    return {"status": "verified", "identifier": identifier, "team_identifier": team, "authorities": authorities, "deep_strict_verification_exit_code": verification["returncode"]}


def discover(explicit_developer_dir: str | None = None) -> dict:
    if platform.system() != "Darwin":
        return {
            "os": {"name": platform.system(), "version": platform.release()},
            "python": sys.version.split()[0],
            "swift": {"status": "unavailable", "reason": "macOS is required for Apple native tooling"},
            "apple_tools": {"status": "unavailable"},
            "image_generation": {"status": "unknown", "owner": "host-agent"},
            "png_optimization": {"status": "available", "operation": "image.png-optimize.v1", "native_depths": [8, 16], "color_types": [2, 6], "maximum_side": 2048, "fidelity": "native-sample-exact", "unsafe_unknown_ancillary": "rejected"},
            "reference_composite": {"status": "available", "operations": ["encoded source-over 8/16-bit", "explicit consistent sRGB linear-light"]},
            "layer_audit": {"status": "available", "operations": ["alpha facts", "components and holes", "ownership and occlusion checks", "registered reference comparison", "protected-region coverage", "opaque-union seam transmission"]},
            "layer_extraction": {"status": "available", "methods": ["known-fb-projection", "supplied-alpha", "local-trusted-projection"], "native_depths": [8, 16], "owner_visual_acceptance": "not-evaluated"},
            "region_repair": {"status": "partial", "operation": "image.region-repair.v1", "methods": ["opaque-underlap", "hidden-region-extension", "targeted-color-repair"], "color_fills": ["constant", "affine", "harmonic"], "native_depths": [8, 16], "numeric_spaces": ["encoded", "linear-srgb"], "atomic_publication": "verified on macOS only", "delivery": "review-only-partial"},
            "portable_operations": ["image.inspect.v1", "image.png-optimize.v1", "image.register-compare.v1", "image.reference-composite.v1", "image.layer-audit.v1", "image.layer-extract.v1", "image.region-repair.v1", "image.square-export.v1", "icon.native-assemble.v1", "delivery.package.v1", "delivery.verify-existing.v1"],
        }
    if explicit_developer_dir:
        developer = Path(explicit_developer_dir).expanduser().resolve(strict=True)
    else:
        result = run_bounded(["/usr/bin/xcode-select", "--print-path"], cwd=Path("/"), timeout=10)
        if result["returncode"] != 0:
            raise StudioError("tool-discovery-failed", "xcode-select --print-path failed", {"stderr": result["stderr"][:1000]})
        developer = Path(result["stdout"].strip()).resolve(strict=True)
    bundle = developer.parent.parent
    if developer.name != "Developer" or developer.parent.name != "Contents" or not bundle.name.endswith(".app") or not bundle.is_relative_to(Path("/Applications")):
        raise StudioError("incompatible-toolchain", "Developer directory must belong to an installed Xcode bundle under /Applications")
    identity = _bundle_version(bundle)
    if identity.get("bundle_identifier") != "com.apple.dt.Xcode":
        raise StudioError("incompatible-toolchain", "Selected bundle identity is not com.apple.dt.Xcode")
    signature = _verify_apple_bundle(bundle, "com.apple.dt.Xcode", developer)
    swift_path = developer / "Toolchains" / "XcodeDefault.xctoolchain" / "usr" / "bin" / "swift"
    if not swift_path.is_file() or not (developer / "usr" / "bin" / "actool").is_file():
        raise StudioError("incompatible-toolchain", "Selected Xcode is missing its expected Swift or actool executable")

    env = tool_environment(developer)
    xcodebuild = Path("/usr/bin/xcodebuild")
    xcode = _tool(xcodebuild, ["-version"], developer_dir=developer)
    swift = _tool(swift_path, ["--version"], developer_dir=developer)
    sdk_records = []
    sdk_root = developer / "Platforms"
    if sdk_root.is_dir():
        for settings in sorted(sdk_root.glob("*.platform/Developer/SDKs/*SDKSettings.plist")):
            try:
                with settings.open("rb") as handle:
                    values = plistlib.load(handle)
                sdk_records.append({"name": settings.parent.name, "version": values.get("Version"), "default_deployment_target": values.get("DefaultDeploymentTarget"), "path": str(settings.parent)})
            except (OSError, plistlib.InvalidFileException, ValueError):
                continue
    renderer_bundle = developer.parent / "Applications" / "Icon Composer.app"
    renderer_path = renderer_bundle / "Contents" / "Executables" / "ictool"
    renderer_help = _tool(renderer_path, ["--help"], developer_dir=developer)
    renderer_version = _tool(renderer_path, ["--version"], developer_dir=developer)
    help_text = renderer_help.get("version") or ""
    renderer_verified = renderer_help["status"] == "available" and all(flag in help_text for flag in ("--export-image", "--output-file", "--rendition", "--platform"))

    standalone = Path("/Applications/Icon Composer.app")
    standalone_tool = standalone / "Contents" / "Executables" / "icontool"
    standalone_version = _bundle_version(standalone)
    try:
        standalone_signature = _verify_apple_bundle(standalone, "com.apple.IconComposer")
        standalone_help = _tool(standalone_tool, ["--help"])
        standalone_interface = standalone_help.get("version") or ""
        standalone_verified = standalone_help["status"] == "available" and "--export-preview" in standalone_interface
    except StudioError as exc:
        standalone_signature = {"status": "unavailable", "reason": exc.code}
        standalone_help = {"status": "unavailable"}
        standalone_interface = ""
        standalone_verified = False

    developer_ictool = _tool(developer / "usr" / "bin" / "ictool", ["--version"], developer_dir=developer)
    developer_ictool["classification"] = "actool-style asset command; not the Icon Composer renderer"
    actool = _tool(developer / "usr" / "bin" / "actool", ["--version"], developer_dir=developer)
    assetutil = _tool(Path("/usr/bin/assetutil"), ["--version"], developer_dir=developer)
    xcrun = _tool(Path("/usr/bin/xcrun"), ["--sdk", "iphoneos", "--show-sdk-version"], developer_dir=developer)
    sdk_match = re.search(r"\d+(?:\.\d+)+", xcrun.get("version") or "")
    apple_available = xcode["status"] == "available" and actool["status"] == "available" and assetutil["status"] == "available"
    return {
        "os": {"name": platform.system(), "version": platform.mac_ver()[0], "architecture": platform.machine()},
        "python": sys.version.split()[0],
        "swift": swift,
        "xcode": xcode,
        "selected_developer_directory": str(developer),
        "trust_basis": "Selected Xcode and standalone Icon Composer bundles are under /Applications, match expected Apple bundle identifiers, have Apple-rooted signing chains, and pass deep strict code-signature verification; selected developer tools are invoked by fixed path with a controlled PATH and DEVELOPER_DIR",
        "xcode_signature": signature,
        "sdk_records": sdk_records,
        "iphoneos_sdk_version": sdk_match.group(0) if sdk_match else None,
        "apple_tools": {"status": "available" if apple_available else "partial", "actool": actool, "assetutil": assetutil},
        "native_renderer": {
            "status": "available" if renderer_verified else "unavailable",
            "name": "Xcode-bundled Icon Composer ictool",
            "path": str(renderer_path) if renderer_verified else None,
            "version": renderer_version.get("version"),
            "interface_verified_from_help": renderer_verified,
            "supported_appearances": [],
            "appearance_discovery": "not exposed by help; probe a valid project and record tool response per request",
        },
        "standalone_icon_composer": {
            "status": "available" if standalone_verified else "unavailable",
            "name": "standalone Icon Composer icontool",
            "path": str(standalone_tool) if standalone_verified else None,
            "version": standalone_version,
            "interface": "--export-preview" if standalone_verified else None,
            "signature": standalone_signature,
        },
        "developer_usr_bin_ictool": developer_ictool,
        "image_generation": {"status": "unknown", "owner": "host-agent; script cannot discover host exposure"},
        "portable_operations": ["image.inspect.v1", "image.png-optimize.v1", "image.register-compare.v1", "image.reference-composite.v1", "image.layer-audit.v1", "image.region-repair.v1", "image.square-export.v1", "icon.native-assemble.v1", "delivery.package.v1", "delivery.verify-existing.v1"],
        "native_assembly": {"status": "available", "subset": "S0/F1 documented semantic raster groups and layer specializations"},
        "image_inspection": {"status": "available", "formats": ["noninterlaced standard PNG RGB/RGBA 8-bit and 16-bit"]},
        "image_comparison": {"status": "available", "transforms": ["explicit integer translation/crop"], "visible_color_scope": "tagged sRGB only"},
        "png_optimization": {"status": "available", "operation": "image.png-optimize.v1", "native_depths": [8, 16], "color_types": [2, 6], "maximum_side": 2048, "fidelity": "native-sample-exact", "unsafe_unknown_ancillary": "rejected"},
        "reference_composite": {"status": "available", "operations": ["encoded source-over 8/16-bit", "explicit consistent sRGB linear-light"]},
        "layer_audit": {"status": "available", "operations": ["alpha facts", "components and holes", "ownership and occlusion checks", "registered reference comparison", "protected-region coverage", "opaque-union seam transmission"]},
        "layer_extraction": {"status": "available", "methods": ["known-fb-projection", "supplied-alpha", "local-trusted-projection"], "native_depths": [8, 16], "owner_visual_acceptance": "not-evaluated"},
        "region_repair": {"status": "partial", "operation": "image.region-repair.v1", "methods": ["opaque-underlap", "hidden-region-extension", "targeted-color-repair"], "color_fills": ["constant", "affine", "harmonic"], "native_depths": [8, 16], "numeric_spaces": ["encoded", "linear-srgb"], "atomic_publication": "available on macOS through no-clobber directory rename", "delivery": "review-only-partial"},
        "catalog_compile": {"status": "available" if apple_available else "unavailable", "scope": "isolated actool asset-catalog compilation only"},
    }
