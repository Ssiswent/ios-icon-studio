# iOS Icon Studio

Design and deliver original iOS app icons with an agent Skill and a local, deterministic Runtime. Start with a brief, bring your own source artwork, or ask the agent to review an existing editable icon. Version **0.2.0** supports local CLI workflows.

## Install with your AI agent

Copy the prompt below into a local coding agent (Codex CLI, Claude Code Local or Devin Local CLI) that can access your project and a terminal. The agent can follow the installation guide for you; no manual configuration is required when the host and its permissions support the requested operations.

```text
Install and use iOS Icon Studio for my current project.

Read https://github.com/Ssiswent/ios-icon-studio/blob/v0.2.0/README.md
and https://github.com/Ssiswent/ios-icon-studio/blob/v0.2.0/docs/installation.md
first. Identify my actual coding-agent host, operating system, project root
and available tools. Select exactly one supported installation form,
prefer the project-local standalone Skill unless I request a plugin,
and use the official v0.2.0 release:
https://github.com/Ssiswent/ios-icon-studio/releases/tag/v0.2.0

Download the matching ZIP and SHA256SUMS from that release. Verify the
selected ZIP against its exact SHA-256 entry before extracting; stop if
verification fails. Follow the documented install steps, preserving
hidden directories and existing configuration. Do not overwrite an
existing installation or persist host-wide plugin settings without
confirming with me. Do not install system tools or bypass permissions.
Check that the new Skill or plugin is discoverable; tell me if a fresh
agent session is needed and give me the exact invocation for my host.

Then ask me which app icon I want to create or edit. Follow the Skill's
workflow, check native toolchain availability, and clearly report any
unsupported or partial outputs. Never claim installation or native
rendering succeeded without evidence.
```

If your agent cannot access the internet or run local commands, download the appropriate archive from the [release page](https://github.com/Ssiswent/ios-icon-studio/releases/tag/v0.2.0) and follow the [manual installation guide](docs/installation.md). Native Apple operations require a supported macOS/Xcode toolchain; image generation depends on the host.

## Get started

Choose one [installation method](docs/installation.md) for your local CLI. Each package contains the same Skill and Runtime.

| Host | Project Skill | Plugin |
| --- | --- | --- |
| Codex CLI | Portable Skill ZIP | Portable Plugin ZIP, local marketplace |
| Claude Code Local | Claude Skill ZIP | Claude Plugin ZIP, local folder |
| Devin Local CLI | Portable Skill ZIP | Portable Plugin ZIP, local folder |

Both forms on each listed CLI passed scoped integration checks. Codex CLI Plugin also passed an installed workflow from source artwork through native compilation and delivery verification. Desktop discovery and same-session delivery remain unverified.

Use Python 3.10 or later for the standard-library Runtime. Distribution tests exercise Python 3.11, 3.13 and 3.14. Native rendering and isolated catalog checks require macOS and a supported installed Xcode and Icon Composer toolchain. Runtime operations that publish a whole directory, including editable assembly and layer audit, also require macOS. Check the selected toolchain before requesting native output. Building the Skill and Plugin ZIPs also requires Git and the pinned source commit in the checkout.

## Ask for an icon

Invoke the Skill using your [host's syntax](docs/installation.md) or ask the agent to use iOS Icon Studio. For example:

- “Propose three original icon directions for an app that tracks houseplant watering. Show the concepts separately and let me pick one.”
- “Use `source/original.png` as the approved source. Create an editable .icon and Default and Dark previews if the native toolchain supports them. Keep the original and report any missing outputs.”
- “Inspect `source/original.png` and tell me whether it can be exported as an unmasked, opaque 1024 × 1024 square PNG.”

## What you can get

- **Concepts and source artwork.** Image generation depends on the active host. Supply artwork or request a design proposal when generation is unavailable.
- **Editable native icon and appearance previews.** The Runtime assembles supported semantic layer specifications and invokes verified Apple tools for rendering and isolated catalog checks where available. Flattened artwork can require manual authoring or bounded, review-only inference. Hidden or ambiguous regions may remain unresolved.
- **Conventional square PNG.** A separate export for supported, opaque, full-bleed source art that meets the size, profile, and review requirements.
- **Verified delivery ZIP.** A manifest records actual files, candidate and appearance results, checks, and omissions. Package integrity, import readiness, and owner visual acceptance each have their own evidence.

See [workflow, outputs and troubleshooting](docs/workflow.md) and the [Runtime reference](skills/ios-icon-studio/references/runtime-operations-v1.md).

## Build or update

Use the [offline build and verification instructions](docs/installation.md#build-and-verify-from-source) to reproduce the four archives, and the [installation guide](docs/installation.md#update-and-uninstall) to update or remove your selected form. See the [changelog](CHANGELOG.md), [release notes](docs/release-notes.md), and [license scope](LICENSING.md).
