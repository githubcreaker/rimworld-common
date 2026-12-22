# Checking a mod's XML

Run the [pinned launcher](../../README.md#start-from-a-mod-checkout) from
the mod root with Python 3.14 or later. The standalone checker has the same
minimum. No game installation is needed. The command reads the mod folder
and any version and translation settings from `Tests/Release/release.toml`.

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
`.github/workflows/xml.yml`. It runs on Ubuntu with Python 3.14 and the
latest stable Python 3 release (`3.x`). Each job checks out the common commit named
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
| `About/Preview.png` and `About/ModIcon.png` | Check the PNG structure and compressed image data of each file present. The Workshop preview must be smaller than 1 MiB. |
| `About/Manifest.xml` | Known fields, identifier, version, lists and web addresses. |
| `LoadFolders.xml` | Version tables and nonempty lists of valid paths within the mod. |
| `Defs` | Root, named concrete definitions, duplicates by type and forbidden document type declarations. |
| `Patches` | Patch root, operations with a class and no document type declarations. |
| `Languages/*/Keyed` | Unique nonempty keys, English originals, balanced braces, argument names and choice syntax. |
| `Languages/*/DefInjected` | Translation structure, nonempty entries, duplicates and, when configured, local Def types, names and fields. |

Version values must agree across About.xml, Manifest.xml and the supplied
project files. The release check separately verifies the evaluated build
version, reviewed declarations, package contents and keys named in code.

### Workshop images and descriptions

Run `python3 -I Tests/run.py xml` from the mod directory before staging.
The command checks the preview and icon against `mod.files`. Mods without
these files need no placeholder. A preview of 1,048,576 bytes or more
fails. This size limit applies only to the preview. The checker verifies the
PNG signature, header, dimensions, chunk boundaries, checksums and final
chunk. It decompresses the image data in small blocks, checks the expected
byte count for each pass and verifies each row's filter byte. This also
covers interlaced images. Review the appearance by hand.

RimWorld uses `About/ModIcon.png` when `<modIconPath>` is absent. To use
`Textures/UI/Badge.png`, set `<modIconPath>UI/Badge</modIconPath>`.
The key must match the case and omit the extension. For each supported
game version, the mod must ship a matching texture in a folder that
always loads. A conditional replacement cannot satisfy that requirement.
Each matching replacement must also appear in `mod.files` and pass the
same PNG checks. For other texture formats the checker verifies that
the file exists.

The [Steam Workshop description limit](https://partner.steamgames.com/doc/api/ISteamRemoteStorage#k_cchPublishedDocumentDescriptionMax)
is 8,000 bytes. The checker counts the UTF-8 bytes of the decoded XML
text, including surrounding whitespace, for `<description>` and each
version override. To allow for [HTML form submissions](https://html.spec.whatwg.org/multipage/form-control-infrastructure.html#url-encoded-form-data)
during manual updates, it counts each line break as a single CRLF pair
(two bytes). It leaves the original XML unchanged.
RimWorld sends the description when it creates a Workshop item. Update
the description on Steam by hand for an existing item.

## Check translations against a mod

The optional settings below belong to the mod's `Tests/Release/release.toml`.

```toml
[translations]
key_prefix = "MyMod."
code = ["Source", "Tests/InGame/Harness/Translations"]
test_languages = "Tests/InGame/Languages"

[translations.def_fields]
JobDef = ["reportString"]
"MyMod.EventDef" = ["label", "description"]
```

Set `test_languages` to the test mod's language directory outside the
shipped mod. The checker compares its translations with the mod's English
keys and arguments separately from any translations the mod ships. A test
file cannot supply missing English keys or hide errors in a shipped file.
Partial translations are welcome.

Use `def_fields` only when every injection targets a simple field defined
directly in this mod's XML. List every allowed type and field. For each
supported version, the checker looks up the type from the directory and
the Def name and field from the entry, such as `First.label`. Quote type
names containing dots. Omit this table for translations that depend on
inheritance, patches or other mods.

The [release check](RELEASE.md#check) also scans the C# folders in `code`
for quoted keys with the given prefix, including those inside the
`{...}` parts of interpolated strings. It skips comments and literal save
field names passed to `Scribe_*.Look`. Each supported game version needs
English text for every key in a folder that always loads for it. Text in a
folder with `IfModActive` or for another version alone is a problem. For
keys built at run time, keep
the complete names in a list in the test harness and include its directory
in `code`. Compare that list with the English keys in both directions in
the game.

## What still needs the game

The checks target RimWorld 1.7 file conventions. They cannot resolve Def
inheritance, generated Defs, patch targets, the meaning of individual
fields or the grammar of every placeholder. Use a real game
run and review the log for those checks.
