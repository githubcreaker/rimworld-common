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

The [shared workflow](../../README.md#check-mods-on-github) runs this check
on GitHub with Python 3.14 and the latest stable Python 3 release (`3.x`).
To use it in a mod, copy the [workflow template](../CI/xml.yml) to
`.github/workflows/xml.yml`.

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
| `Languages` | Language names the game knows, and folders and files it reads. |
| `Languages/*/Keyed` | Unique nonempty keys, English originals, no `TODO` left, balanced braces, argument names, choice syntax and the functions and sub-symbols the game has. |
| `Languages/*/DefInjected` | Translation structure, nonempty entries, no `TODO` left, duplicates, folders named after a type of Def and, when configured, local Def types, names and fields. |

Version values must agree across About.xml, Manifest.xml and the supplied
project files. The release check separately verifies the evaluated build
version, reviewed declarations, package contents and keys named in code.

### Translations

The game skips many mistakes in a translation without a word in the log.
The checker reports these.

- **Languages.** The game adds a new language for a folder name it doesn't
  know, such as `Deutsch`. Use its English name, `German`, or the full
  one, `German (Deutsch)`, but not both in one mod, because the game skips
  the short one. A language of your own needs a `LanguageInfo.xml`.
- **Folders and files.** The game reads `Keyed`, `DefInjected`, `Strings`,
  `WordInfo` and `Backstories`. A file elsewhere does nothing. Linux also
  needs the right case, including the capital L in `Languages`.
- **`DefInjected` folders.** Each is named after a type of Def. The checker
  knows the game's own types and those used by the Defs in the repository.
  Give another mod's type its namespace, which the checker accepts as it is.
- **Keys and texts.** A `DefInjected` key needs a dot. The game reads
  `stages[0]` and `stages.0` as the same path. It skips texts that are still
  `TODO`, including plain text in a `.slateRef`. The game shows line breaks
  and indents in the XML, so write each text on one line with `\n`.
- **Functions and sub-symbols in `Keyed` texts.** The game shows nothing
  for a name it doesn't know, as in `{PAWN_pronuon}`. `lookup` takes two or three
  arguments, and `replace` takes `"old"-"new"` pairs. The old text must be
  nonempty. Leave the new text empty to delete a match. `_numCase` works
  only in Russian and takes three forms.

The checker doesn't know whether an argument is a pawn, a thing or a
number. It reports a sub-symbol only when no kind of argument has it. It
skips functions and plural forms in a language your mod adds. The lists of
names come from RimWorld 1.7. With the game installed, the tests compare
them with its files.

### Workshop images and descriptions

For a mod with [`[mod.metadata]`](RELEASE.md#the-settings), the XML and
release checks compare the name in `About.xml` with `name`. The `github`
setting gives the owner and repository. The `<url>` field must match
`https://github.com/owner/repository`, and the description needs a separate
`Source: https://github.com/owner/repository` line.

For a mod with a manifest, `<downloadUri>` must point to the repository.
`<manifestUri>` must point to the raw manifest on `manifest_branch`,
with the mod folder encoded for a URL. Set `preview_ratio = [16, 9]` to
require a 16:9 preview at any resolution. These extra checks apply only to
the published mod. Each test fixture keeps its own name and links.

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
gender_arguments = ["LOVER_sex"]

[translations.def_fields]
JobDef = ["reportString"]
"MyMod.EventDef" = ["label", "description"]
```

Every English key the mod ships must start with `key_prefix`. Another key
could replace a text of the game or of another mod.

Use `gender_arguments` for argument names with an underscore, as in
`{LOVER_sex ? he : she}`. Without it, the checker takes `sex` for a
sub-symbol the game doesn't have. The checker compares the full argument
name with English and requires two or three forms for a gender choice.
Most mods can omit this setting.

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

The checker can't tell whether the game applied a translation or which
language it ran in. [TestLanguage.cs](../InGame/README.md#languages) has
checks for the test harness to run in the game. Two mistakes in a text
still need a reader. These are a missing `\n` and a text left in English.
