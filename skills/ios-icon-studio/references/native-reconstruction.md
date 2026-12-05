# Native semantic reconstruction

Use this workflow only when a native editable `.icon` is requested and the current environment provides compatible tools. A flattened image placed as one layer is not a semantic reconstruction. Separate meaningful objects/materials where the artwork and requested appearance behavior justify it; do not impose a minimum layer count.

## 1. Preserve and characterize the source

- Keep the approved original immutable. Work on a staged copy in a new output location.
- Record byte hash, dimensions, orientation, sample depth, color profile/ICC, alpha channel, transparency chunks and the source's straight/premultiplied convention when known. Unknown profile stays unknown unless an explicit interpretation is agreed and recorded.
- Register source and any target canvas before measuring or extracting. Record crop, scale, translation, rotation, color transform and resampling. Compare stable interior landmarks and use overlays before trusting a difference image.
- Do not infer unsupported color/depth facts from an 8-bit display conversion. Keep visible-color comparisons separate from hidden RGB/alpha preservation checks.

## 2. Map meaning, ownership and occlusion before extraction

Create an object/material map and draw order. For each proposed layer, record its visible source region, semantic owner, material response, alpha behavior, occluders, intended appearances, and confidence. Identify:

- Which surface owns every highlight, fold, shadow, rim and translucent region.
- Which material must remain when an appearance changes or a background raster is replaced by a native fill.
- Where a foreground object crosses the canvas boundary and what the actual object contour is, separately from a system mask or perimeter treatment.
- Which hidden continuations are inferred, interpolated or synthesized. Hidden source pixels are not recoverable truth.

When the design permits, author each complete object independently so its silhouette, holes and intended hidden continuation survive changes in placement. If interleaved objects require multiple depth slots, partition the complete object with explicit, exclusive ownership. Derive slot coverage from that same object so recombining the slots preserves its authored footprint and applies each fractional edge once. Document intended shared material separately.

Use vector paths for simple geometry that can be reproduced accurately. Use semantic raster for texture, nuanced shading, folds and soft contact shadows. A hybrid may preserve both. Approximate vectors can simplify the concept or lose material fidelity; compare against the approved source at the intended size before accepting them.

## 3. Extract with explicit alpha and edge reasoning

Work in a declared common color space. For a foreground `F`, background `B` and composite `C`, the idealized relation is `C = alpha * F + (1 - alpha) * B`. It becomes unstable when `F` and `B` are similar; in that region use trusted geometry, continuity and visual evidence rather than division by a small color difference. Distinguish straight from premultiplied alpha before estimating or comparing samples.

Apply silhouette coverage once. If the input already carries antialiased silhouette alpha, avoid multiplying it by a second antialiased mask along the same boundary. Preserve genuine holes as negative space. On disagreement, inspect geometry and sampling at the registered scale, and check topology and coverage separately. A sampling approximation can change boundary pixels while a false bridge, lost hole, ownership overlap, or broken underlap is a structural failure. Retain unresolved discrepancies in the audit.

Projection mattes, edge-color unmixing, distance fields and contour extension can assist where their assumptions hold. Record their source colors, support regions, transforms and confidence. Similar foreground/background colors can force a hard-mask fallback. Edge extension can introduce false bridges or false contour flanges. Bound each inference to the region and method the evidence supports. Record the supplied, inferred and unresolved regions with their uncertainty. Leave unsupported regions unfilled or mark the layer incomplete. Preserve available outputs as a partial delivery when an uncertainty, capability or validation gate blocks the requested result.

Continue a partly occluded material behind its occluder far enough to cover independent resampling and expected placement variation. At a seam between intended opaque objects, maintain continuous, sufficiently opaque lower material beneath the upper antialiased edge to prevent an unintended gap or double attenuation. This is not a rule to make every layer opaque: intended translucency, fades, holes and material-specific overlapping alpha remain valid when their composite matches the design across target appearances.

Inspect isolated layers against light, dark and checker backgrounds as appropriate. Compare both RGB and coverage. Check components by expected object, not by a universal “one component” rule; detached details may be intentional, while one stray pixel island may become a visible line.

## 4. Pre-render layer contract

Before opening a renderer, compose the layers plainly and verify:

- Registration, scale and crop match the approved reference; object silhouettes and meaningful markings remain intact.
- Every region has a documented semantic/material owner, including background-owned versus foreground-owned content that must survive appearance changes.
- Background treatment reaches the intended canvas boundary without a baked system mask, corner radius or system bevel. Preserve true object contours, including intentional boundary contact.
- Opaque-object seams have the required lower coverage. Intended transparency, material fade and holes are documented rather than “fixed” indiscriminately.
- No unintended white fringe, duplicate perimeter, source-background contamination, detached fragment, clipped fold, false bridge, or unexplained RGB/alpha change remains.
- Inferred hidden continuations and uncertain geometry are marked for visual review.
- Move and remove each independent object in a disposable copy. Check that all its depth slots move or disappear together, its hole stays open where intended, and remaining objects expose continuous material without baked fragments or duplicate edges.

A plain composite, isolated foreground, and absent/flat-background control often expose ownership errors before rendering. A recurring failure is foreground material stored in a default background layer: changing that background to an appearance-specific fill can hide the foreground material. Fix ownership at the source layers before rendering, then verify the result in each supported appearance.

## 5. Assemble an editable native project

Use the selected toolchain's actual `.icon` schema and examples. Keep semantic layers named, ordered and registered; use appearance specializations only when intended. Record project inputs, tool versions, source hashes, transforms, material ownership, alpha method, inferred underlaps, changed files and expected behavior. Do not copy historical dimensions, scale factors, coordinates, layer counts or private artwork as universal settings.

Discover the selected Xcode developer directory at runtime (`xcode-select -p`) and inspect the bundled Icon Composer renderer's path, version and `--help` before use. On the S0/F1 baseline, the renderer was `ictool` inside Xcode's Icon Composer application bundle. It is different from the standalone app's `icontool` and from Xcode's `Developer/usr/bin/ictool`. F1 observed these six renditions on Xcode 27.2: `Default`, `Dark`, `ClearLight`, `ClearDark`, `TintedLight`, `TintedDark`; this is installation-specific evidence, not a future compatibility guarantee. Clear/Tinted are appearance treatments, not a seventh `Mono` output. Do not assume the same names or options on a different installation.

For the known F1 CLI, a native preview invocation had this shape (not an S1 execution):

```sh
developer_dir="$(xcode-select -p)"
ictool="${developer_dir%/Developer}/Applications/Icon Composer.app/Contents/Executables/ictool"
"$ictool" --version
"$ictool" --help
"$ictool" "$project" --export-image --output-file "$out/$rendition-1024.png" \
  --platform iOS --rendition "$rendition" --width 1024 --height 1024 \
  --scale 1 --design-generation 27
```

Check that the discovered executable exists before using it. If it or a requested rendition is unavailable, report the exact capability gap. A PNG concept is not a rendered appearance. Treat the internal Apple CLI as version-sensitive; do not patch or reverse engineer it.

## 6. Keep evidence scopes distinct

Separate editable project inspection, CLI native render, GUI reopen/edit, isolated asset-catalog compilation, simulator, real-device behavior, and owner acceptance. Record toolchain, SDK, target platform/device and minimum OS for each check. Compile an isolated fixture/catalog for a compile gate; do not edit the user's target project or sign/install an app unless that separate action is requested and authorized. A valid CAR or metadata record does not prove intended appearance behavior or owner acceptance.
