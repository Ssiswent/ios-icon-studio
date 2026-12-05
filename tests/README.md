# Local tests

Run each suite in a separate interpreter from the repository root. Fixture module names can overlap between suites. Disabling bytecode output keeps the canonical Skill directory clean for subsequent distribution builds.

```sh
for suite in distribution s2a s2b_b1 s2b_b2 s2b_b3 s2b_b4; do
  python3 -B -m unittest discover -s "tests/$suite" || exit 1
done
python3 -B scripts/validate_s1.py
python3 -B scripts/validate_manifest_schema.py
```

The schema validator and some test cases use an existing development installation of `jsonschema`. One ICC fixture check uses Pillow when it is already installed. Platform-specific checks may skip on hosts without the required local tooling. Fixtures in this tree are synthetic source and metadata. Historical archive and real compiled catalog replay cases use private evidence retained outside the distribution.
