# Workflow, outputs and troubleshooting

1. Give the agent an app brief, approved artwork or editable `.icon`. State the intended deliverables and appearances. Keep the exact source in a task-owned workspace.
2. Ask for concept options or start production from a selected source. If requesting editable native output, the agent maps semantic objects and checks that they remain independent when moved or removed. It records uncertain and unresolved regions.
3. Review the delivered source, editable icon, native previews and conventional square PNG for their respective uses. A catalog compile can produce `Assets.car` and an Info.plist fragment as validation evidence. The delivery manifest identifies the files suitable for import and reports the requested outputs or checks still outstanding.

| Symptom | What to check |
| --- | --- |
| Skill missing or ambiguous | Check the project-relative folder or Plugin registration, trust prompts, and whether both forms are installed. Open a fresh local CLI session. |
| Host image generation unavailable | Supply source artwork or ask for concept descriptions. The local Runtime reports generation as host-owned. |
| Native tool or rendition unavailable | Check the selected signed Xcode bundle and request `runtime.capabilities.v1`. Rendition support is determined from the actual tool and project. Keep any successful files and their partial status. |
| Unsupported PNG, profile unknown, or square export rejected | Inspect the original and keep it intact. Check the reported encoding, alpha, dimensions, profile and review facts. The Runtime supports a bounded subset of RGB/RGBA PNG and specific square export cases. |
| Directory publication unavailable | Use macOS for operations that require atomic publication of a whole output directory, such as editable assembly, layer audit and region repair. |
| Layer audit or delivery verification fails | Read the scoped error and inspect the relevant role, appearance, provenance, and ownership evidence. Return the available review files with the exact missing or failed gates. |
| Offline build fails | Confirm the pinned commit is available locally, the canonical directory matches its inventory, and the output path is new. |

For script invocation, request JSON, and exact prerequisites per operation, see the [Runtime reference](../skills/ios-icon-studio/references/runtime-operations-v1.md). For candidate status and output roles, see the [delivery contract](../skills/ios-icon-studio/references/delivery-contract-v1.md). App-target integration and device validation are separate from this workflow.
