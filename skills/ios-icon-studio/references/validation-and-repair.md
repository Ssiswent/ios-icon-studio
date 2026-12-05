# Quality gates, evidence and targeted repair

Run only checks supported by the current tools and input. Record `passed`, `failed`, `not-run`, or `not-applicable`, with scope and evidence. Do not turn a failed render into endless concept regeneration; diagnose, repair the named region, rerun affected checks and stop at a bounded retry/approval decision.

## Candidate gates

| Gate | Evidence to collect | What a pass does not establish |
| --- | --- | --- |
| Brief and concept | App purpose, audience, constraints, distinct candidate IDs, owner selection state. | Owner acceptance of an unselected concept. |
| Source integrity | Original hash, profile/depth/alpha facts or explicit unknowns, transforms, approvals. | That a flattened source contains hidden layer truth. |
| Layer contract | Ownership/occlusion map, plain composite, isolated layers and boundary controls; uncertainty marked. | Correct native appearance rendering. |
| Appearance | Actual export for every rendition the discovered renderer supports and that the brief requires; compare each with intended geometry/material and expected transformation. | GUI reopen/edit, compilation, simulator, device or cross-version behavior. |
| Conventional square PNG | Independent 1024×1024 full-bleed composition, visual review, source/profile interpretation, no alpha channel or `tRNS`. | A native appearance export or reproduction of system lighting. |
| Compile/registration | Isolated `actool` for stated SDK/platform/minimum target, partial metadata, `assetutil` inventory and validation. | Correct artwork, target-project integration or device behavior. |
| Package | Manifest invariants, every file hash, safe relative paths, expected/actual outputs and omissions. | Owner acceptance or production app integration. |
| Owner decision | Explicit decision for exact candidate bytes and stated scope. | Device acceptance unless the owner performed that check. |

Compare every rendition to the approved source and its intended behavior. Comparing only to the previous version can pass an inherited defect. Dark, Clear and Tinted are transformations; they are not expected to match Default pixels. Do not require every output to differ pixel-for-pixel. A hidden specialization reported by a compiler as opacity zero is toolchain evidence; verify the actual render rather than treating metadata as universal proof.

Inspect at actual-size views appropriate to the target, plus magnified crops of suspicious regions. Use color-managed, alpha-aware comparisons only after verifying profile, sample depth and straight/premultiplied convention. Record the comparison space, transform, metric, threshold if any, max/mean differences, affected-pixel count and spatial distribution. There is no universal numeric tolerance. Repeated exports are a control for suspicious variance, not an acceptance test.

## Symptom → control → action

| Symptom | Controls that separate causes | Targeted action |
| --- | --- | --- |
| Baked mask, bevel, double rim or corner sliver | Inspect source perimeter, source alpha/RGB, isolated foreground, plain composite and native output. | Remove only source-owned perimeter treatment; continue trusted material under the system mask. Keep genuine object contours and native lighting. |
| White/color halo or edge contamination | Compare alpha and RGB independently; inspect source/background colors and the unmixing support region against contrasting backgrounds. | Re-estimate a local matte or use traced geometry where color separation is unstable; decontaminate edge RGB without erasing valid translucent pixels. |
| Hole or dark seam between intended opaque objects | Inspect overlap order, lower-layer continuity and alpha around the upper antialiased edge; compare plain and native composites. | Extend the correct lower material beneath the seam. Do not remove intentional translucent holes or fades. |
| Detached line, fleck or repeated contour | Compare connected components with the object map; overlay source and each layer; inspect the same crop on light/dark backgrounds. | Remove or reconnect only the unsupported component; preserve expected disconnected details and unrelated regions. |
| Foreground material disappears in Dark/Clear/Tinted | Compare per-appearance layer ownership and any specialized background/fill; inspect an absent/flat background control. | Move that material to its semantic foreground owner; render all affected appearances again. |
| Torn wall, flap, folded surface or clipped object | Compare registered source, ownership map, plain composite, isolated pieces and all relevant appearances. | Reconstruct a continuous object with explicit inferred hidden area and occlusion; use a bounded, targeted repair, then compare protected regions. |
| SVG/vector looks smooth or loses material | Compare source texture and shading at full/actual size and against a raster or hybrid candidate. | Keep the geometry that is exact; retain source-derived semantic raster for material detail. |
| Apparent mismatch appears only after profile/depth conversion | Read ICC, bit depth and alpha convention; decode both in a common color-managed representation and distinguish visible premultiplied comparison from exact native samples. | Fix the comparison or conversion assumptions before modifying artwork. Preserve native-depth/profile output where required. |
| Packaged PNG verifier crashes or reports false failures | Test known-good and known-bad inputs; inspect CgBI, ICC parsing, alpha convention, expected fallback PNGs/plist and actual bundle inventory. | Repair the checker and prove the negative control. A validator's failure is not automatically an artifact defect. |

Change only the named defect, preserve accepted regions and concept, and record before/after paths and hashes. If the cause remains ambiguous, show the evidence and request a decision instead of silently redesigning.

## Size and encoding decisions

Compare matched source, rendered output and full deliverable sizes; report bytes and visual/structural impact. Keep CAR and whole-package measurements distinct. A smaller source PNG may produce no compiled-CAR saving; a smaller raster can soften edges; removing a color gamut can remove required appearance data; aggressive quantization can visibly degrade material. Use controlled output pairs, inspect actual registered resources, appearance stacks and package contents. Historical 450/480/512/600 px and percentage savings are measurements from particular builds, not defaults or general thresholds. Do not strip phone/pad or gamut records or mutate an asset catalog by default.

Historical Codex measurements also show why a size proposal needs matched outputs: a low-bit-depth trial visibly degraded material; a smaller native-layer resolution softened edges; a single-gamut experiment lost 16-bit P3 appearances; and lossless source-layer re-encoding saved source bytes without reducing the compiled catalog. One 512 px build action failed actual icon registration even though archive CRC checks alone did not reveal it. These are examples of failure classes, not source sizes or universal settings. Verify the actual target registration and whole-package result.

Historical integration checks also caught checker defects: a CgBI ICC parser crash, omitted expected fallback PNG/partial-plist outputs, and comparison of premultiplied CgBI against straight-alpha samples. Keep a known-good and known-bad control, inspect the actual resource inventory, and fix the verifier when its assumptions are wrong. Do not copy the historical checker.

## Completion and acceptance

Report engineering/import status and owner status separately. A native candidate that passes offline review may still require GUI, app-target, device or owner review. A source-only concept is not a native project. A masked native preview is not a conventional square PNG. Mark a delivery partial whenever a requested output or required check is missing, and state exactly why.
