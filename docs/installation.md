# Install iOS Icon Studio 0.2.0

Use a verified 0.2.0 archive or build one from source. The [GitHub Release page](https://github.com/Ssiswent/ios-icon-studio/releases/tag/v0.2.0) provides the official release archives and SHA256SUMS. In the directory containing the release ZIPs and `SHA256SUMS`, run `shasum -a 256 -c SHA256SUMS` before extracting. If you downloaded only one ZIP, verify its exact filename and SHA-256 entry in SHA256SUMS rather than expecting the full four-file check to succeed. Keep the license and notices with any redistributed copies. Extract it into a new directory and retain the hidden folders. Use one installation form in a project or session to avoid selecting a duplicate Skill. Begin a fresh local CLI session after installing or replacing it. The commands below describe the supported local CLI entrypoints.

## Standalone Skill

From the project root, copy the indicated directory **from the archive** to the same relative path in your project. Check that the destination is absent before copying.

| Host | Folder in archive and project | Explicit invocation |
| --- | --- | --- |
| Codex CLI | `.agents/skills/ios-icon-studio/` from `ios-icon-studio-skill-0.2.0.zip` | `$ios-icon-studio` |
| Claude Code Local | `.claude/skills/ios-icon-studio/` from `ios-icon-studio-claude-skill-0.2.0.zip` | `/ios-icon-studio` |
| Devin Local CLI | `.agents/skills/ios-icon-studio/` from `ios-icon-studio-skill-0.2.0.zip` | `/ios-icon-studio` |

See the host guides for discovery and permissions. [Codex Skills](https://learn.chatgpt.com/docs/build-skills), [Claude Code Skills](https://code.claude.com/docs/en/skills), [Devin CLI Skills](https://docs.devin.ai/cli/extensibility/skills/overview.md).

## Plugin

### Codex CLI

Extract `ios-icon-studio-plugin-0.2.0.zip`. Keep `.agents/plugins/marketplace.json` and `plugins/ios-icon-studio/` together under the extracted root. Use the absolute path to that root.

```sh
codex plugin marketplace add /path/to/extracted-portable-plugin
codex plugin add ios-icon-studio@ios-icon-studio-local
codex plugin list --marketplace ios-icon-studio-local
```

Start a new session and choose the bundled Skill or ask Codex to use iOS Icon Studio from the installed Plugin. The marketplace and Plugin commands persist entries in the active Codex configuration. [Codex plugin packaging](https://learn.chatgpt.com/docs/build-plugins).

### Claude Code Local

Extract `ios-icon-studio-claude-plugin-0.2.0.zip`. Launch from your project with the extracted directory containing `.claude-plugin/plugin.json`.

```sh
claude --plugin-dir /path/to/extracted-claude-plugin
```

Invoke `/ios-icon-studio:ios-icon-studio`. This loads the local folder for that launch. [Claude Code plugin creation and local loading](https://code.claude.com/docs/en/plugins/create).

### Devin Local CLI

Extract `ios-icon-studio-plugin-0.2.0.zip`. Use the inner Plugin folder containing the portable root `plugin.json`.

```sh
devin plugins install --local /path/to/extracted-portable-plugin/plugins/ios-icon-studio
devin plugins list
```

Start a fresh local session and invoke `/ios-icon-studio:ios-icon-studio`. The `--local` flag scopes installation to the current machine. [Devin CLI Plugins](https://docs.devin.ai/cli/extensibility/plugins/overview.md).

## Update and uninstall

- **Project Skill:** remove only the copied `ios-icon-studio/` folder to uninstall. For an update, move the previous folder outside all Skill search paths and copy the complete replacement folder from the new verified archive. Start a fresh session.
- **Codex Plugin:** run `codex plugin remove ios-icon-studio@ios-icon-studio-local`, then `codex plugin marketplace remove ios-icon-studio-local` if that marketplace was added solely for this Plugin. To update, install from the newly extracted archive using the Codex steps above.
- **Claude Plugin:** close the session and launch without `--plugin-dir` to unload it. For an update, use the replacement extracted directory with `--plugin-dir`.
- **Devin Plugin:** run `devin plugins remove --local ios-icon-studio` and check `devin plugins list` to verify functional removal. To update, then install from the new inner folder. Retain the extracted folder while registered. Local caches may remain after removal.

## Build and verify from source

Run from the repository root with Git and Python 3.10+. Fetch the pinned source commit if you have a shallow checkout. Keep the canonical Skill directory clean and free of generated files, including bytecode. Each output directory must be new and its parent must exist. These commands build two independent copies, verify both, and compare their bytes.

```sh
output="$(mktemp -d)"
for host in codex claude; do
  python3 scripts/build_distributions.py build --host "$host" --output "$output/$host-a" &&
  python3 scripts/build_distributions.py build --host "$host" --output "$output/$host-b" &&
  python3 scripts/build_distributions.py verify --host "$host" --build "$output/$host-a" &&
  python3 scripts/build_distributions.py verify --host "$host" --build "$output/$host-b" &&
  diff -rq "$output/$host-a" "$output/$host-b" || exit 1
done
shasum -a 256 "$output/codex-a/archives/"*.zip "$output/claude-a/archives/"*.zip
```

The builder validates pinned Git and SHA-256 identities and emits a build report. Each ZIP contains `distribution-inventory.json` with the exact member paths, sizes and SHA-256 values. Match the archive hash against the trusted build record before extraction. Keep build outputs outside the canonical Skill. [Pinned source inventory](../distribution/allowlist-v1.json).
