# Checking a mod's XML

Run the [pinned launcher](../../README.md#start-from-a-mod-checkout) from the mod root with Python 3.11
or later. No game installation is needed. The command reads the mod folder
and the optional C# version file from `Tests/Release/release.toml`.

```bash
python3 -I Tests/run.py xml
python3 -I Tests/run.py xml "Old Wounds/About"
```

A path filters the diagnostics. The checker still reads related files so
it can flag duplicate definitions or inconsistent versions. Exit status 0
means success, 1 means problems were found and 2 means the arguments or
inputs were invalid. Each diagnostic includes a path and a line number.
The [release check](RELEASE.md#check) also runs these checks.

Use the [workflow template](../CI/xml.yml) in the mod's
`.github/workflows/xml.yml`. It checks out the exact common commit named
by `Tests/Release/common.sha256`, verifies the checksums, tests the shared
checker and runs it in the mod checkout. It also validates the game profile
and runs the mod's own tests in `Tests/Runner/`. Preserve any extra steps
in an existing workflow.

For a repository without release settings, use the standalone checker in
an adjacent common checkout.

```bash
python3 -I ../rimworld-common/Tests/Release/xmlcheck.py
```

## What it checks

The checker reads tracked and untracked files that Git lists. Outside Git
it walks the current folder and skips hidden folders, `bin` and `obj`.
Every folder containing `About/About.xml` counts as a mod, including test
fixtures. XML, XSL, project and resource files must parse. The checker
also verifies UTF-8 encoding and project and stylesheet roots.

For each supported version, the checker resolves `LoadFolders.xml` or the
version, Common and top-level folders. It considers file overrides when
looking for duplicates. Conditional folders are compared with the
always-loaded files individually, because two conditional folders might
never load together.

| File or directory | Checks |
| --- | --- |
| `About/About.xml` | Metadata root and field names, required fields, package IDs, supported versions, dependencies, load order and conflicting declarations including version overrides. |
| `About/Manifest.xml` | Known fields, identifier, version, lists and web addresses. |
| `LoadFolders.xml` | Version tables and nonempty lists of valid paths within the mod. |
| `Defs` | Root, named concrete definitions, duplicates by type and forbidden document type declarations. |
| `Patches` | Patch root, operations with a class and no document type declarations. |
| `Languages/*/Keyed` | Unique nonempty keys, English originals, balanced braces, argument names and choice syntax. |
| `Languages/*/DefInjected` | Translation structure, nonempty entries and duplicates. |

Version values must agree across About.xml, Manifest.xml and the supplied
project files. The release check separately verifies the evaluated build
version, reviewed declarations, package contents and keys named in code.

## What still needs the game

The checks target RimWorld 1.7 file conventions. They cannot resolve Def
inheritance, generated Defs, patch targets, the meaning of individual
fields or whether a translation names an existing Def. Use a real game
run and review the log for those checks.
