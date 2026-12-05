# Provider and tool contracts v1

**Status:** the shared request/result envelope and deterministic S2-A/B1 operations are implemented by the canonical Skill CLI in `scripts/ios_icon_studio.py`. This document does not promise that a host exposes MCP tools, APIs or image-generation providers. `image.generate.v1` remains host-owned and returns explicit `unavailable` from this script. Breaking changes increment the major contract version; additive optional fields increment the minor version.

## Common request/result envelope

Implemented deterministic operations accept:

```json
{
  "contract_version": "1.0",
  "request_id": "stable-request-id",
  "operation": "image.inspect.v1",
  "inputs": {"source": "workspace-relative/path.png"},
  "outputs": {},
  "capabilities": {"required": [], "available": []},
  "provenance": {"source_hashes": [], "tool_version": "unknown"}
}
```

Return `succeeded`, `partial`, `failed`, or `unavailable`, with contract version, actual outputs, hashes, tool identity/version when exposed, checks performed and scope, limitations, and a machine-readable error code when not successful. Do not report an output path as present until it exists and has been checked. Unsupported format/capability is an explicit result, not a silent conversion.

All paths are relative to a task-owned workspace, normalized as POSIX paths, and confined to that workspace. Implemented writers reject absolute paths, traversal, symlink escapes, input/output name shadowing, collisions and overwrite. File and directory publication use no-clobber operations. Runtime bounds and unsupported cases are listed in [runtime operations v1](runtime-operations-v1.md). Do not log credentials, private source content or raw prompts by default.

## `image.generate.v1` — host/provider boundary

The host agent, not a skill script, checks whether image generation is exposed and calls it using host-supported controls. No direct Codex/Claude/Devin bridge or MCP name is assumed.

**Request:** approved minimal design brief; requested candidate count and canvas; allowed output types; explicit data-consent record for every supplied reference sent; cost authorization/cap only if the chosen provider is costed. The default is not to upload project files, full READMEs, screenshots or private brand assets.

**Capability response:** provider/tool identity and exposed model when available; supported input/output formats, edit or multi-output abilities, dimension limits, and whether cost/quota is exposed. `unknown` is valid. Do not invent a model name or billing state.

**Result:** one record per separate output with stable candidate/revision IDs, original path and SHA-256, media facts (dimensions, bit depth, profile, alpha), minimal brief/reference ID, provider/model if exposed, timestamp if exposed, status and error/retry history. Preserve returned bytes as originals. Generated pixels are source artwork, not an editable `.icon` or native render.

**Unavailable/failure:** stop generation, report capability or error, and offer user-provided art or suitable code-native vector work. Do not silently invoke a paid provider or claim an image was produced. Bound retries; request a decision when output quality or cost exceeds the user's stated limit.

## Deterministic operation contracts

| Contract ID | Inputs and prerequisites | Output and precision | Required checks and explicit failure |
| --- | --- | --- | --- |
| `image.inspect.v1` | Workspace-relative source file; allowed format and bounded byte/pixel size. | Dimensions, orientation, bit depth, channel/alpha and `tRNS` facts, ICC/profile identifiers and hashes, CgBI flag, file hash; preserve unknown values. | Independently recognize format/header and decode only supported types. `unsupported-format`, `malformed-input`, `limit-exceeded`, or `profile-unknown`; never imply an 8-bit view proves 16-bit samples. |
| `image.register-compare.v1` | Exact original and candidate, stated crop/transform, profile and alpha interpretation, comparison purpose. | Registration parameters; color-managed visible/premultiplied metrics and, separately, native-depth sample/channel metrics where supported. | Record transform, common color space, pixel counts/locations and metric scope. Reject incompatible/unknown interpretation instead of silently coercing; similarity does not prove semantic correctness. |
| `image.reference-composite.v1` | Hash-pinned versioned layer set, equal-depth RGB/RGBA 8/16-bit PNGs, straight alpha, integer offsets, declared encoded or consistently tagged sRGB linear-light space. | New native-depth RGBA PNG and versioned operation report, with input hashes, metadata policy, algorithm, rounding and resource evidence. | Encoded source-over uses exact rational accumulation and one final half-up quantization. Linear sRGB uses explicit sRGB tags. Unknown space returns unavailable without output. No Icon Composer emulation, ICC conversion, scaling, or matte inference. |
| `image.layer-audit.v1` | Hash-pinned versioned object map, registered source, matching layer set, binary masks and declared authority/alpha/occlusion constraints. | Versioned report, diagnostic masks, optional reference composite, per-layer alpha/components/holes, explicit support and occlusion checks, seam transmission, protected-region coverage and source comparison. | Unknown space is partial and skips reference comparison and seam modeling. A succeeded audit means diagnostics ran, not that declarations are correct, a native gate passed, or the owner accepted the icon. No automatic segmentation, inference, recovery, repair or extraction. See [B1 schemas and supported subset](layer-audit-v1.md). |
| `image.layer-extract.v1` | Hash-pinned B1 object map, one object ID, identity registration, 8-bit trimap, explicit numeric space and method-specific exact colors, alpha data, or local trusted model parameters. Source must be opaque, same-size standard sRGB RGB/RGBA 8/16-bit PNG. | Native-depth straight RGBA PNG, conditional alpha interval, separate alpha/color provenance, applicability, uncertainty and reason maps, plus a versioned report. | Exact known-F/B is conditional on the supplied color model and quantization bins; supplied alpha is copied as data with a separate origin; local colors and alpha are empirical inferred values and always review-only. Unknowns remain transparent zero placeholders, not recovered pixels. No segmentation, ICC conversion, resampling, hidden reconstruction, repair, native rendering, or owner acceptance. See [B2 extraction contract and schemas](layer-extraction-v1.md). |
| `icon.native-assemble.v1` | Approved source, ownership map, toolchain-compatible schema, target and declared appearance specializations. | New editable `.icon` bundle and source-to-layer/transform manifest. | Validate schema and references; no overwrite; retain original; report inferred areas and unsupported schema/tool version. Never flatten the entire image and call it semantic. |
| `icon.native-render.v1` | Editable `.icon`, discovered renderer/version/options, target, requested supported appearances and new output directory. | Authentic native PNG previews plus per-file hashes and image facts. | Check actual discovered `--help`; compare each requested output to expected behavior. Unsupported appearance is `unavailable`; do not invent a render or assume six names on another release. |
| `icon.catalog-compile.v1` | Staged `.icon`, actual SDK/platform/minimum OS/device family, isolated output directory. | CAR and partial metadata, tool invocation/version, asset inventory. | Run isolated compiler and catalog validator; report registration and appearance scope. Does not build, edit, sign or install the target app. |
| `image.square-export.v1` | Approved unmasked source/composition, explicit profile interpretation, requested 1024×1024 square target. | Independent conventional PNG with facts/hash and derivation record. | Verify full-bleed bounds, no baked system mask/surround, no alpha channel and no `tRNS`, profile, visual fidelity. Never certify resize/flatten of unsuitable art. |
| `delivery.package.v1` | Candidate records, present files, required artifact roles, manifest schema v1, quality report and gallery. | New ZIP and manifest with per-file hashes; no overwrite. | Validate candidate counts, safe paths, unique IDs/paths, references, role completeness, checks/status gates, ZIP listing and hashes. Missing requested roles produce partial, never false complete. |
| `delivery.verify-existing.v1` | Workspace-relative ZIP path; optional explicit `validation_scope: "historical-archive"` for recognized immutable legacy S2-A evidence. | Read-only whole-manifest, member, role-content, image-fact and recorded-evidence consistency report plus archive SHA-256. | No extraction; enforce the same member, count and expanded-size limits. Historical scope is read-only, cannot be used by package creation, and applies only to recognized legacy evidence. This verifies packaged bytes and evidence consistency, not the historical execution of Apple tools or owner/visual acceptance. |

Every operation records input/output facts and hashes where applicable. A check cannot claim another operation's guarantee: reference composition is not Icon Composer rendering, audit is not semantic acceptance, render is not compile, compile is not app integration, and a package is not owner/device acceptance. Native rendering, conventional square PNG production and compiled catalog evidence are separate artifact contracts; an `Assets.car` is not an `.appiconset`.

## Provider and data policy

1. User-supplied sources work offline and are not uploaded by default.
2. The host's built-in image tool may be used only when the host exposes it. Ask the host directly; do not call an imagined script endpoint.
3. Code-native vector construction is a separate original-art method, not generated raster output.
4. External APIs are disabled by default. Before sending any data, obtain authorization that names the provider, exact files/brief, purpose, retention/data constraint if known, and a maximum cost. If any is absent, do not submit.
5. Never use secrets, tokens or full private project snapshots as prompts. Record model, cost and quota as `unknown`/`not exposed` when the provider does not provide them.

## Dependency policy

S1 adds no runtime dependencies. For S2, first determine whether the operation can use platform tools or a small standard-library implementation. Any new library needs a separately reviewed purpose, version pin, license/provenance, supported formats, vulnerability/input-limit plan, offline synthetic tests, and owner approval before installation. Do not promote archived helpers merely because they are locally available.
