# Delivery contract v1

This is the versioned manifest and handoff contract. S1 supplies the JSON Schema, examples and canonical metadata checks. The S2-A runtime additionally inspects actual PNG facts and native bundle references, writes ZIPs, and independently reads them back; it does not infer artistic quality or owner acceptance. See the [manifest schema](manifest-v1.schema.json), [complete example](manifest-complete.example.json), and [partial example](manifest-partial.example.json). These examples contain synthetic metadata and no delivered artifacts.

Runtime evidence is candidate-scoped and versioned as documented in [candidate runtime evidence v1](candidate-runtime-evidence-v1.md). Runtime records bind each candidate's full paths and hashes; copied test records do not attest to new Apple execution. Operation scopes use a candidate-owned validation-record when requested, or the inline representation for a valid authorized subset that omits that role. Non-operation scopes do not need placeholder runtime records. A new package cannot invoke historical compatibility to omit required evidence.

## Preserve the requested scope

Every request records `requested_candidate_count` and exactly that many stable candidate slots. A failed or unattempted slot remains in `candidates`, with its `attempt_status`, reason and requested artifact/appearance scope. Do not reduce the count because generation or reconstruction failed.

`role_scope.basis=mode-default` applies the defaults below. An explicitly authorized narrower request uses `authorized-subset` and a nonempty `authorization_reference`. Candidate `requested_roles` records the exact scope used. A full production request retains all five default roles; unavailable tools make it partial, never a smaller complete request.

| Mode | Default candidate roles | Required candidate checks |
| --- | --- | --- |
| `concept` | `concept-art` | `brief`, `concept`, `visual` |
| `production` | `source-original`, `editable-icon`, `native-preview`, `conventional-square-png`, `validation-record` | `brief`, `source`, `layer`, `appearance`, `conventional-png`, `compile`, `visual` |
| `repair` | `source-original`, `repair-output`, `validation-record` | `brief`, `source`, `repair`, `visual`; also output-specific checks below |
| `optimize` | `source-original`, `optimized-output`, `validation-record` | `brief`, `source`, `optimization`, `visual`; also output-specific checks below |
| `render-only` | `native-preview` | `brief`, `source`, `appearance`, `visual` |

Output-specific checks apply when the corresponding role is requested: native previews require `appearance`; editable `.icon` or app-icon-set output requires `layer` and `compile`; a conventional square PNG requires `conventional-png`. A deliberately authorized source-only production subset requires `brief` and `source`, and is labeled `source-art-only`. A repair/optimization request for a different explicit output set still requires `repair`/`optimization` and source/visual checks. The matrix is evaluated separately for each candidate.

## Requested, supported and successful are distinct

`capabilities.requested`, `.supported`, `.unavailable` and `.unknown` are disjoint classifications whose union is the requested set. `supported` means a capability was discovered in the current host/toolchain; it does not mean an operation succeeded. Tool identities and versions belong in `toolchain`. Actual files and successful renditions are recorded in `files` and candidate results. Do not infer an output from a supported capability.

Each candidate keeps `appearance_request` independent of renderer discovery:

- `explicit` preserves each requested appearance identifier exactly. Identifiers are open strings; a name outside a particular renderer's supported set is reported as `unsupported`, never discarded or invented as a new Apple capability.
- `all-supported` preserves that user intent. If the renderer is available, record its discovered set as the resolved request. If support cannot be discovered, keep the scope `unresolved`, include the reason, and report the requested preview role as missing. Do not replace an unresolved scope with an empty successful request.
- For a resolved request, `appearance_results` contains exactly one result for each requested name: `rendered`, `unsupported`, `unavailable`, `failed`, or `not-attempted`. A rendered result names one actual `native-preview` file. Every other result has a reason and no output path. The preview artifact can therefore be `partial` with successful files and explicit omissions.

Appearance names are runtime facts, not a fixed enum. The six Xcode 27.2 F1 observations are version-specific. Do not require unique pixel hashes: distinct appearances may legitimately share bytes, and a same-hash result is not by itself an error.

## Candidate, artifact and check invariants

1. Each candidate has a unique `candidate_id`, unique `slot_index`, and exactly one slot for each integer from 1 through `requested_candidate_count`. `failed` and `unattempted` slots require an explanation.
2. A requested role has exactly one artifact record. Artifact status is `complete`, `partial` or `missing`: `complete` has paths and no omissions; `partial` has paths and at least one omission; `missing` has no paths and at least one reason. Paths must point to listed files of the matching candidate and role. Every candidate file belongs to exactly one requested artifact role; no orphan role files are allowed.
3. `native-preview` file appearances exactly match the `rendered` appearance results. The artifact's paths contain all and only successful requested previews. Non-rendered requested appearances remain explicit omissions. A five-of-six result is partial even if the renderer supports the sixth.
4. Checks have explicit `scope`, one authoritative current result per gate, globally unique check IDs, and evidence entries with an explicit package or candidate owner. Candidate evidence may reference its own files or an explicitly shared package-level file. Package checks list any candidate IDs whose files they inspect. No duplicate gate can mask a failed required result; historical/superseded checks are kept outside the authoritative check list. Required gates need a passing check with valid evidence. A failed or not-run required check prevents candidate completion.
5. Candidate engineering status is evaluated independently of aggregate package status and owner choice. It uses exactly one of `proposed-concept`, `source-art-only`, `native-candidate-needs-review`, `targeted-repair`, `blocked/tool-unavailable`, `partial`, `scoped-delivery-complete`, or `engineering-validated-import-ready`. A completed concept remains `proposed-concept`; a completed repair remains `targeted-repair`; an authorized source-only scope is `source-art-only`. A completed scope without a declared importable app-icon artifact, including render-only previews and non-importable preview roles, is `scoped-delivery-complete`. `engineering-validated-import-ready` requires a completed requested `.icon`, app-icon-set or conventional square PNG artifact with its applicable checks; the claim is limited to those listed artifacts. Previews alone never establish import readiness. The checker derives the expected state from mode, requested roles, actual artifact records, required checks and capability outcomes.
6. Source selection and final owner acceptance are separate records. A selected source requires a safe source path/hash pair matching the candidate source plus a dated decision reference. Final acceptance requires a date, reference and exact accepted output path/hash pairs matching files owned by that candidate. Acceptance applies only to the listed paths; one accepted file does not accept the candidate or package's other files. Selection alone is not acceptance; technical completion, compilation and package integrity are not acceptance. These decision checks apply even when the aggregate package is partial.
7. Aggregate `delivery_status=complete` requires every requested candidate slot, role, resolved appearance and required check to be complete, plus required global package files and a passing package check. Otherwise the delivery is `partial`. Complete means complete for the recorded authorized scope; it never implies owner acceptance.

## Files, provenance and portable paths

Each listed file records a relative POSIX path, role, SHA-256, byte length, candidate owner (or explicit `null` for shared package files), appearance where applicable, facts, and provenance (`source_revision_ids` and a derivation statement). The source records a stable `revision_id`, kind, original path/hash as a pair when known, derivation, and profile interpretation. When a requested `source-original` artifact is complete, its source path/hash must identify that exact listed candidate `source-original` file. Render-only and other scopes that do not bundle the source may retain a safe, unbundled source identity; a missing-source partial remains valid. If source selection is claimed, its exact source path/hash and approval reference are mandatory and validated, including for a partial package.

For a conventional square PNG, record 1024×1024 dimensions, full-bleed visual-review result, encoded absence of alpha and `tRNS`, plus profile status and a nonempty interpretation. The runtime compares these facts with decoded PNG bytes. An already-1024×1024 opaque RGB PNG is copied byte-for-byte, preserving even unknown or embedded ICC profile knowledge; an opaque RGBA PNG at that size drops only alpha and preserves native sample depth and applicable profile metadata. Neither no-resample route assigns a new profile or performs color conversion. An opaque 8-bit sRGB square from 1025 through 2048 pixels can be downsampled using separable linear-light area coverage. Otherwise untagged opaque square inputs in that size range require the explicit, derivative-only assumed-sRGB record described in the candidate evidence reference. Neither resizing route crops, upscales, removes a system mask, transforms arbitrary ICC profiles or downconverts 16-bit input. ICC inspection checks declared size and header signature only; it does not validate tag tables or colorimetric usability. A rounded/masked or unsuitable source does not become compliant through a resize.

The schema and metadata checker reject absolute, traversal, backslash, drive-prefixed, UNC-like, control-character, non-normalized, case-fold-colliding and file/directory-prefix-conflicting paths. They also reject colon/Windows-reserved path components, trailing dots or spaces, and reserve the root `manifest.json` path and every case-insensitive descendant of it. Duplicate artifact ownership and paths that do not match their file roles are invalid. The S2-A runtime additionally rejects filesystem symlinks/special files, mismatched bytes and image facts, invalid `.icon` references, malformed validation records, unsafe ZIP members, and manifest identity drift on read-back. Compile evidence records a canonical assetutil `--info` digest with volatile filesystem `Timestamp` fields omitted, so it remains checkable after `Assets.car` is copied. These checks establish byte and recorded-evidence consistency; they cannot independently prove that a reported Apple command was run.

`example_only` is required. It must be `true` for synthetic metadata fixtures and `false` for a real delivery. Real deliveries require complete source revision/provenance, artifact derivation and check evidence records. If a newly requested renderer, assembly, compiler or conventional export capability is unavailable or unknown, its operation check cannot pass as though executed; leave the candidate incomplete. S1 has no prior-evidence substitute for a fresh operation. A metadata-only fixture is never evidence that a file exists or its claimed bytes were inspected.

## Independent primary outputs

**Native delivery (A):** an editable semantic `.icon` plus authentic previews for each requested appearance actually rendered by the discovered renderer. Native previews may have system masking, transparent corners, Apple material and appearance transformations. They are not conventional catalog PNGs. A compiled `Assets.car`, partial `Info.plist`, and compile report are validation records for isolated asset-catalog compilation; a CAR is not an `.appiconset` and does not establish app-target integration.

**Conventional square PNG (B):** independent 1024×1024 full-bleed art with no baked system mask, transparent surround, alpha channel or `tRNS`. It may derive from approved unmasked art or a separately reviewed composition and need not reproduce native system lighting. Record source revision, derivation, profile interpretation and visual review. Do not use one artifact to satisfy both A and B.

## Future package layout

```text
delivery-v1/
  README.md
  gallery.png
  manifest.json             # excluded from its own file table
  quality-report.md
  icons/<candidate-id>/
    source/original.<ext>
    native/<name>.icon/     # list each contained file
    previews/<appearance>-1024.png
    production/icon-1024.png
    validation.json
```

`delivery.package.v1` performs bounded production-scope checks and never accepts legacy fixture evidence as a substitute for required candidate runtime records. `delivery.verify-existing.v1` validates a supplied ZIP without extracting it and is useful for independent read-back; an explicit `validation_scope: "historical-archive"` is limited to recognized immutable legacy S2-A archive evidence and is read-only. Neither operation manufactures owner visual acceptance or proves the historical execution environment behind a recorded compile report.

Runtime evidence 1.1 adds candidate-scoped audit, extraction, repair and lossless optimization records while retaining the native gates and historical 1.0 validation. See [candidate runtime evidence](candidate-runtime-evidence-v1.md). Repaired inferred material remains review-only; manual repair is explicitly not runtime-attested.
