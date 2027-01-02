# Releasing a RimWorld mod

Run the [shared launcher](../../README.md#start-from-a-mod-checkout) from
the mod root with Git and Python 3.14 or newer. It reads
`Tests/Release/release.toml` in the selected checkout. Keep release
output in a new or empty directory outside the repository.

```bash
python3 -I Tests/run.py release check
python3 -I Tests/run.py release qualify --out ~/Releases/MyMod-1.0.0
python3 -I Tests/run.py release verify --report ~/Releases/MyMod-1.0.0/release-report.json
```

For a mod without the launcher, use `../rimworld-common/Tests/run.py` in
those commands. The mod's launcher requires a working-tree pin to start.
It verifies and caches that revision before handing off to the release
tools. They select the pin for the source being checked, which may differ
from the working tree. To work offline, keep any older revisions you need
in the shared cache or in the adjacent common checkout's Git history.

Exit status 0 means success, 1 means a failed check or ineligible candidate,
and 2 means the command could not run, for example when a pinned commit
cannot be fetched or verification is given a snapshot. A stopped command
removes its temporary clones and exits with 130 after Ctrl-C, 143 after
`SIGTERM` or 129 after `SIGHUP`, as when its terminal closes. Under `nohup`
it keeps running. These commands leave tagging, pushing and uploading to
the maintainer.

## check

The default source is a clone of HEAD. Select another revision with
`--commit REV`. Use `--worktree` to take a snapshot of files Git tracks or
would add, excluding nested repositories. By default a snapshot fails if
the version already has a tag. Use [development mode](#between-releases)
to check fixes while keeping the published version.

A Git hook can run the check, including in a linked worktree. The tools
ignore `GIT_DIR`, `GIT_INDEX_FILE` and Git's other location variables and
find the repository from the current folder.

The first line of `Tests/Release/common.sha256` is `# commit <full SHA>`.
The remaining lines are SHA-256 checksums relative to the shared `Tests`
directory. The launcher reads this file from the mod's HEAD, selected
`--commit` or `--worktree` for both `check` and `qualify`. For `verify` it
reads the pin from the mod commit named in the report, or from the tagged
commit when it weighs [several reports](#several-reports). A missing pin
produces a warning and blocks eligibility. The [adoption instructions](../../README.md#adopt-the-framework-in-one-mod)
explain how to review and update a pin.

The launcher can use the current common checkout directly for checks and
verification when it matches the pin and its `Tests/` tree is clean.
Qualification runs from a verified temporary clone even in that case,
so editing the development checkout cannot change later launches.
For a different or dirty checkout the launcher looks for a detached copy
in `~/Library/Caches/rimworld-common/<commit>` on macOS or
`$XDG_CACHE_HOME/rimworld-common/<commit>` elsewhere (default
`~/.cache/rimworld-common/<commit>`). Set `RIMWORLD_COMMON_CACHE` to choose
another parent directory. The first use takes the commit from the local
common repository if available, then tries that repository's `origin` if
the commit is missing. Subsequent runs can reuse the checkout offline.

The launcher verifies the exact revision, clean `Tests/` tree and complete
pin. When it uses the cache, it runs the tools and nested game commands
from a fresh, verified local clone. This keeps Python bytecode from earlier
runs out of the process and new bytecode out of the cache.
If the revision is unavailable or the checks fail, the command stops.
It leaves a damaged cache entry in place
for inspection. Move that entry aside to let the next run recreate it.
The `fingerprint` command always checks the current development checkout.

The following checks run before a build.

- [XML validation](XML.md) covers test mods, shipped content and project files.
- Metadata must match the configured package ID, optional manifest identifier,
  and reviewed declarations. The tool evaluates version overrides and flags
  conditional declarations it cannot verify. Versions use three numbers and
  must agree with the evaluated Release project. Each supported game version
  needs a DLL in a folder that always loads for that version.
- The changelog needs a nonempty `## X.Y.Z` section for the current version
  first, followed by earlier versions in descending order. An existing tag
  must be annotated and point to the selected commit.
- The mod folder must match `mod.files` exactly, with regular non-executable
  files. Checkout bytes must agree with Git. The check rejects ambiguous
  names and names Windows can't create, such as `aux.xml` or `a?.xml`. It
  checks copies, including licenses, against their originals.
  An update requires the correct `About/PublishedFileId.txt`. This file
  stays out of the download.
- The [Workshop checks](XML.md#workshop-images-and-descriptions) validate
  the preview and icons, resolve the icon key for each supported game
  version and count UTF-8 bytes in descriptions with CRLF line endings
  before packaging.
- The tool looks for English text for translation keys named in code. Each
  supported game version needs the text in a folder that always loads for
  it. The tool also runs each configured lint command. See [translation settings](XML.md#check-translations-against-a-mod)
  for test language files, keys built at run time and local Def fields.

### Between releases

Keep the last published version in the mod and its project while fixes
accumulate. Commit and push changes as usual. Add player-facing notes
under one `## Unreleased` heading above the numbered history. Leave the
heading out until you have something to put there.

```bash
python3 -I Tests/run.py release check --development --worktree
```

Omit `--worktree` to check HEAD, or use `--commit REV` to select a commit.
The selected source must use tools that support this option. The flag
changes two checks.

- A nonempty `## Unreleased` section may come first. The newest numbered
  section still matches the mod version. Before the first release, you
  can keep the planned version's notes or use just the draft if the
  version has no tag.
- An existing version tag must be annotated and point to the selected
  commit or one of its ancestors. A working tree uses HEAD for this
  comparison. Fetch tags and history when checking a shallow clone.

The same checks for metadata, files, XML, pinned tools and prose still
run. The launcher's separate `--dev` option selects local tools.

`test-runner` automatically uses these changelog and tag rules for the
default group, `--group NAME` and `--all`. It reads the working tree,
including uncommitted notes, and checks tag history in the original
mod checkout. You can rehearse every group before choosing the next
version. The stand-in only tests a disposable snapshot, which can
never qualify for publication.

When ready to publish, choose the version, rename the draft to
`## X.Y.Z` and update the version everywhere the mod records it. Rebuild
any shipped DLL and run `python3 -I Tests/run.py release check --worktree`
without `--development`. Follow the [release steps](#releasing-by-hand)
from there. Only `check` accepts `--development`. The `release qualify`
and `release verify` commands always use the release rules.

## qualify

Qualification repeats the checks, then removes the current DLL in its
checkout, rebuilds it and compares it byte for byte with the committed DLL.
A difference can indicate a different SDK, game or dependency version.
See `build.txt` for the compiler output.

The tool builds `<package>-<version>.zip` with sorted, uncompressed entries
and fixed dates. It writes a checksum and `inventory.txt`, checks the archive
for unexpected files and unsafe paths, then extracts it to `extracted/<package>`.

Each configured group runs against that extraction. Results go under
`tests/<group>`, with the command output in `run.txt`. Use `--workshop DIR`
or `WORKSHOP_DIR` to select the directory of Workshop items. `RIMWORLD_DIR`
and `HARMONY_DIR` override the default game and Harmony locations.

The shared runner uses the group's [scenario pairs](../InGame/README.md#sharing-a-game-process)
when the profile declares them. Each scenario still has its own outcome.
Use `release qualify --standalone --out DIR` to start every scenario in a
fresh game process. Custom runners keep their original command.

For each group using the shared runner, `process_mode` records the requested
mode (`batch` or `standalone`). The `processes` count and `shared` list
come from actual launches in `tests/<group>/results/processes.json`. Each
shared entry gives the configuration and both scenarios in order. A group
can use batch mode and still have an empty list. Verification compares the
report with the archived launches and scenario rows. Every passing scenario
needs a recorded start, even if another scenario in its group failed.

The report `release-report.json` records the source, `common_commit`, tools, versions,
hashes, inventory, test evidence, eligibility and reasons for rejection.
It contains local paths and should stay private. A working-tree snapshot,
`--no-game`, omitted groups or configurations or a missing pin prevents
eligibility. Repeat `--only GROUP` to run individual groups and add
`--config NAME` to run only that configuration of them. Without `--only`,
`--config` runs it in every group that has it. Such a partial report can
still complete [several reports](#several-reports). A runner exit of 2 stops
the remaining groups. Changes to the tools or checked dependencies during
qualification can invalidate the candidate. Changes detected during
staging or a packaged run block qualification, including dependencies
chosen by individual scenarios. Finder's `.DS_Store` files don't count.
A difference from an older tested version is still a warning.

Once the checks start, a run that stops early also writes the report. An
error in one group goes on that group's record and the next group still
runs. Any other error ends the run with status 2. After an error, Ctrl-C or
another stop signal, the report names the reason and the candidate is
ineligible.

## verify

After qualification, create the annotated tag locally. Verification checks
eligibility, the tag's target, the shared commit and hashes against the tagged
commit's pin, the inventory against that commit, the ZIP and checksum,
and the extracted files. The reported version must match `modVersion` in
the tagged commit's `About/About.xml`. The report must include the exact
manual checklist from that commit's settings, in order, including the
reminder to load the download by hand when there are no in-game tests.
Verification checks the instructions. You still perform those checks by hand.

Keep the `tests/<group>/results` directories
beside the report. Verification checks every configured group, its exit
status and its recorded launches and skips against the archived outcomes.
It rejects inconsistent eligibility fields and compressed ZIP entries.
Keep the uncompressed archive that qualification wrote. Verification never
launches the game.

Add `--staging DIR` to check the actual upload folder. It must match the
inventory plus the committed Workshop ID for an update. A first upload
must have no Workshop ID.

### Several reports

A failure by chance in the game doesn't need another full run. Run the
failed group or configuration again and verify the reports together.

```bash
python3 -I Tests/run.py release qualify --only GROUP --config NAME \
    --out ~/Releases/MyMod-1.0.0-again
python3 -I Tests/run.py release verify \
    --report ~/Releases/MyMod-1.0.0/release-report.json \
    --report ~/Releases/MyMod-1.0.0-again/release-report.json \
    --explained causes.toml
```

Every group, configuration and scenario in the tagged commit's settings must
have passed in at least one report. Every failed result in any of them needs
a written cause. The output lists each failure with its cause, even when
verification passes. Give every report you have of the download, because
verification can't know of a failure in one you leave out.

The `--explained` file is TOML with one table for each failure.

```toml
[[failure]]
commit = "0123456789abcdef0123456789abcdef01234567"
group = "baseline"
config = "all"
scenario = "main"
cause = "The test animal was born wounded and died too early."
covers = ["load", "remove"]
```

- `commit` is the full commit of the report. `group`, `config` and `scenario`
  name the result.
- `covers` is optional. It lists scenarios of the same configuration that
  failed only because this one did. The runner must have recorded that they
  [build on it](#the-test-runner), directly or through each other. Any other
  failure needs a table of its own.
- `created` is needed only when several reports of one commit have the
  same failure. Copy it from the report, so that each has its own cause.

These must be the same in all the reports.

- The ZIP and the inventory. The package name at the tag must match the
  ZIP name and its top folder. The mod's files at each report's commit and
  at the tag must match the inventory.
- The game version, Steam build, Harmony and their DLLs.
- The files of each group's Workshop mods, including those that scenarios load.
- The shared runner's files in `InGame/`. The other tools may differ.

Each report's commit must be the tagged one or an ancestor, and its tools
must match the pin there. The build project's folder must be the same at the
tag as in at least one report, because only qualification rebuilds the DLL.
Each report also goes through the checks above, so keep its whole output
folder, with `run.txt`.

A cause excuses a result marked `FAILED` and the runner exit of 1 that comes
with it. Nothing excuses the following.

- Snapshots, `--no-game` and runs that stopped early
- Any other runner exit, or an exit of 1 without a failed result
- Results marked `SKIPPED` or `NOT RUN`, and unexpected skipped checks
- Wrong mods, early engine errors, and mods or tools that changed during a run

The tag must exist, and its commit's pin must have tools that accept several
reports. Tag after the last qualification or qualify the tagged commit,
because `qualify` refuses any other commit of a tagged version. When none of
the reports is of the tagged commit, also run `release check --commit TAG`.
Passing `--explained` with one report applies these rules to it.

## The settings

Only `[mod]` is required for a data-only mod. Add the sections needed for
the project. The shared game runner requires `[build]`, `[tests]` and a
[runner profile](../InGame/README.md#profile). This example illustrates two
supported game versions and two test groups.

```toml
[mod]
folder = "My Mod"
package = "MyMod"
package_id = "someone.MyMod"
manifest_identifier = "MyMod"
workshop_id = "1234567890"
files = [
    "1.6/Assemblies/MyMod.dll",
    "1.7/Assemblies/MyMod.dll",
    "About/About.xml",
    "About/Manifest.xml",
    "About/Preview.png",
    "LICENSE.txt",
]

[mod.copies]
"LICENSE.txt" = "LICENSE"

[mod.metadata]
name = "My Mod"
github = "someone/my-mod"
manifest_branch = "main"
preview_ratio = [16, 9]

[mod.declarations]
supportedVersions = ["1.6", "1.7"]
modDependencies = ["brrainz.harmony"]
loadAfter = ["brrainz.harmony"]

[mod.declarations."1.6"]
loadAfter = ["brrainz.harmony", "some.mod"]

[release]
changelog = "CHANGELOG.md"
tag = "v{version}"
manual_checks = ["About/Preview.png reads well in the mod list."]
lint = [
    ["rumdl", "check", "."],
    ["{python}", "-I", "{common}/run.py", "vale", "--only", "required"],
]

[build]
project = "Source/MyMod/MyMod.csproj"
dll = "1.7/Assemblies/MyMod.dll"
command = ["dotnet", "build", "Source/MyMod", "-c", "Release",
           "-p:GameDir={rimworld}"]

[translations]
key_prefix = "MyMod."
code = ["Source"]

[tests]
standard_configs = true
runner = ["{python}", "-I", "{common}/run.py", "game"]
scenarios = ["main", "load", "remove"]
without_mod = ["remove"]
runner_mods = ["someone.mymodtests"]
base_mods = [
    { workshop_id="2009463077", package_id="brrainz.harmony", name="Harmony" },
]
tested_mods = "Tests/InGame/tested-mods.tsv"

[tests.configs]
core = []
all = ["Royalty", "Ideology", "Biotech", "Anomaly", "Odyssey"]

[tests.skips]
"the Biotech checks" = { expansion = "Biotech" }
"the Character Editor checks" = { mods = ["void.charactereditor"] }

[[tests.groups]]
name = "baseline"
configs = ["core", "all"]

[[tests.groups]]
name = "character-editor"
configs = ["core"]
mods = [
    { workshop_id="1874644848", package_id="void.charactereditor", name="CE" },
]
```

- Use relative paths within the checkout. `files` and `dll` are relative
  to `mod.folder`. Use letters, digits, dots, underscores and hyphens for
  package folder, configuration, scenario and group names. Start with a
  letter or digit.
- Omit `workshop_id` before the first upload. Afterward, record the ID the
  game wrote.
- `changelog` defaults to `CHANGELOG.md` and `tag` to `v{version}`. `tag`
  must include `{version}` and expand to a valid tag.
- `declarations` records the effective supported versions, dependencies,
  incompatibilities and load order. Use version subtables for differences.
  Express dependency alternatives as `"first.id or second.id"`.
- The optional `[mod.metadata]` table gives the exact display name and
  GitHub repository for the [publication checks](XML.md#workshop-images-and-descriptions).
  Set `manifest_branch` only for a mod with a manifest. Add `preview_ratio`
  to require a particular width to height ratio for the Workshop preview.
- With `tests.standard_configs = true`, `core` must list no expansions and
  `all` must list Royalty, Ideology, Biotech, Anomaly and Odyssey in that
  order. Extra configurations are welcome. Omit the setting for custom
  lists. The shared tools check these rules when reading the settings,
  including during validation and release checks.
- `lint` runs from the mod root. A nonzero exit or a diagnostic containing
  a file location fails the check. `manual_checks` appears in the report.
- For each image you ship (`About/ModIcon.png` or `About/Preview.png`),
  include its path in both `mod.files` and a step in `release.manual_checks`.
  If `mod.copies` names original artwork, `validate` compares the image
  with it byte for byte. Keep the choice of artwork in the mod's own tests.
- Command arguments can use `{python}`. The runner and lint commands can use `{common}`
  for this checkout's absolute `Tests` path. The build accepts `{rimworld}`,
  `{managed}` and `{harmony}`. Only the DLL named by `build.dll` is rebuilt.
- Each release group runs all scenarios once per listed configuration.
  The runner loads the group's Workshop items in the given order. A
  `base_mods` entry is required whenever the mod itself is active.
  `without_mod` names the scenarios where the tested mod must be absent.
  `runner_mods` allows additional package IDs for fixtures and scenario
  items. The [runner profile](../InGame/README.md) selects the actual set.
- A named skip is expected only when its expansion is absent or none of
  its listed mods loaded. Unexpected skips fail qualification. Each ID in
  `mods` must belong to the mod, a group, `base_mods`, `runner_mods`, a
  declared dependency or an expansion in `tests.configs`. The check and
  `validate` report any other ID, because a misspelled one would excuse the
  skip in every launch. If only local runs load a mod, list its ID in
  `runner_mods`.
- `tested_mods` defaults to `Tests/InGame/tested-mods.tsv`. Once the file
  exists, `validate` expects `ludeon.rimworld` from `steam 294100` first,
  then a record for each Workshop item in the base list, release groups
  and runner profile. Package IDs match regardless of case. The Workshop
  ID must match too. Records from optional runs can stay in the file.

## The test runner

The selected commit chooses its runner. Both `validate` and `test-runner`
require the exact shared command in [the settings](#the-settings) and the
mod's own `Tests/InGame/runner.toml`. Release qualification also supports
custom runners that follow the same interface. The working directory is the mod clone
and the environment supplies the game, Harmony and Workshop paths.

```text
<runner> --package DIR --inventory FILE --work DIR
         [--config NAME ...] [--with-mod DIR ...]
```

Check the extracted package against the inventory, whose lines hold
`<sha256> <size> <path>`. Check the staged copy before each launch and
after the last one. Confirm the DLL path in every launch. Keep saves and
results in the work directory and restore the installation and player logs.

Write UTF-8 `results/outcomes.tsv` with this tab-separated header.

```text
config	scenario	outcome	checks	early_errors	mods	skipped	problems
```

A passing launch has outcome `PASSED`, at least one check, no early
engine errors, the actual comma-separated package IDs in load order,
any skipped check names separated by semicolons and an empty problems
field. Keep each launch on one line. A failed launch has outcome `FAILED`
and says why under problems. When the scenario it starts from had failed,
end them with `it builds on <scenario>, which failed`, or with
`needs <scenario> to pass` if it never started. A configuration that cannot
run uses scenario `*` and outcome `NOT RUN`. Return 0 for success, 1 for
failures and 2 for setup errors.

Keep the shared runner's `results/mods.tsv` with the archived results.
It lists the game and mods using the tested-version columns below and a
final `status` column. Custom runners may omit this file. A status starting
with `changed during the run` blocks qualification and verification.

## workshop.py

Use `inventory` to list all subscriptions and `status` to check the items
used by one mod's tests. Both commands leave subscriptions, settings and
tested versions alone.

### Workshop inventory

Run either command in `rimworld-common` or through a mod's pinned launcher.
No project settings are needed. Save the list outside your checkouts, so
a commit can't publish it.

```bash
python3 -I Tests/run.py workshop inventory
python3 -I Tests/run.py workshop inventory --offline > ~/workshop-inventory.tsv
```

For the live list, sign in to Steam and close RimWorld. The command asks
Steam for the current account's RimWorld subscriptions, including locally
disabled items and items awaiting download. Steam may briefly show the
game as running. The command doesn't request any downloads.

`--offline` skips the client. It lists items with a positive `subscribedby`
entry in the library's `appworkshop_294100.acf`. This snapshot may be out of
date or include other accounts. A leftover folder alone never counts as
a subscription. Set `WORKSHOP_DIR` to the library's `workshop/content/294100`
folder to select another library.

The output is a tab-separated table sorted by numeric `workshop_id`.
Items with the same `package_id` keep separate rows. Unknown fields stay
blank.

- `name`, `package_id` and `version` come from `About/About.xml`. When
  `modVersion` is missing, the command tries `About/Manifest.xml`'s
  `version`. Many authors leave both blank.
- `steam_version` is the installed Steam manifest ID. `updated_utc` is
  when the author published that version, according to Steam's local
  record. A pending update leaves both fields at the installed version.
- `sha256` covers the installed files using the same rules as
  `workshop sum`. It excludes `.DS_Store` and `About/PublishedFileId.txt`.
- `status` reports installation, missing files, invalid metadata and pending
  updates. If hashing fails, the command leaves the hash blank, reports
  the error on standard error and continues with the next item.

The command returns 0 on success, 1 for a hash failure and 2 if it
can't read the subscription list.

### Compatibility groups and subscriptions

Start with the read-only `status` command. The other commands below can
change Steam subscriptions. They need Steam running and RimWorld closed.

```bash
python3 -I Tests/run.py workshop status
python3 -I Tests/run.py workshop add ITEM --group NAME --config core
python3 -I Tests/run.py workshop remove ITEM --group NAME --keep-subscribed
python3 -I Tests/run.py workshop subscribe ITEM
python3 -I Tests/run.py workshop unsubscribe ITEM
```

- `status` compares the game, base mods, groups and scenario items with
  the last tested versions. It flags duplicate package IDs. Use `--mod DIR`
  and `--base DIR` for specific copies, adding `--groups` to include the
  configured items too.
- `add` subscribes, waits for the download, verifies package IDs and adds
  missing dependencies before the requested mod. It checks dependency
  alternatives and DLC availability and rejects ambiguous or cyclic
  dependencies. Supply each `--config` for a new group. For dependencies
  supplied by the runner, the planner checks the proposed group in every
  scenario, including removal launches. It runs the profile's trusted
  planning hooks with the full set of extra mods. If any launch lacks a
  dependency, the planner looks for an ordinary Workshop alternative
  before blocking the edit. A dependency's Workshop link identifies its
  primary package only. Other alternatives must be installed or listed in
  another group. If another mod ends up meeting a dependency, `add`
  unsubscribes from the item it no longer needs, unless you were subscribed
  before. A custom runner without a profile guarantees group extras
  in every launch. It guarantees the tested mod and its base mods only
  during launches with the tested mod.
- `remove` edits the specified group or all groups. It checks remaining
  dependencies and can drop the last reference from the tested list and
  unsubscribe the item. Use `--keep-subscribed` for an item another project
  needs. Removing the last item in a group removes that group. Add a
  baseline group first if the edit would leave no groups. The client
  only knows about this mod's settings.
- `subscribe` and `unsubscribe` only change subscriptions. The latter
  refuses items still used by the selected project's tests.
  Use `--timeout SECONDS` to override the defaults of 600 seconds for
  subscribing and 60 seconds for unsubscribing. Set `STEAM_API_LIB` to
  select a Steam library file when the game's copy cannot be used.

For automatic group edits use one `[[tests.groups]]` table per group and
one item per line between `mods = [` and `]`. An empty `mods = []` or a last
item with no comma after it also works. `add` refuses any other layout before
it asks Steam for anything. The client checks the proposed text before
replacement, keeps each line's own line ending and refuses concurrent edits.
It spaces requests and backs off on Steam result 84. On failure or
interruption it attempts to restore changed subscriptions and files and
reports unresolved changes. After a crash, check both Git status and Steam.
Run one client at a time.

### The list of the versions tested

The TSV columns are `package_id`, `source`, `version`, `updated` (UTC),
`steam_version` and `sha256`. The first row after the header describes
the game. The rest are sorted by package ID and source. The game comparison
uses the Steam build ID and `Assembly-CSharp.dll` hash. Mod comparisons
use file hashes, excluding Finder metadata and the Workshop ID file.
Local folders are listed but have no Steam version to record.

The shared runner writes `results/mods.tsv` with an extra `status` column.
Use `game --record-mods` to update the baseline following a passing run.
Only loaded Steam items with unambiguous, unchanged sources are recorded.
When an item's package ID has changed, its new row replaces the old one.
Other projects and untested groups keep their records. For a custom runner,
`workshop list --out FILE`, `differ FILE`, `sum DIR`, `game` and
`record --results DIR` expose the same operations under the `workshop` command.

## Releasing by hand

1. Update versions, changelog, build output and reviewed inputs. Check the
   working tree, then commit the mod changes locally.
2. Qualify the commit with the game closed and review the manual checks. If
   a result failed by chance, find out why and
   [run its group again](#several-reports).
3. Tag that commit with an annotated tag and verify the report or reports.
4. Stage the extracted package under `RimWorld.app/Mods`. For an update,
   include the committed Workshop ID. Verify again with `--staging`.
5. Upload through RimWorld's mod list. Publish the tag, ZIP and checksum.
   If the manifest points at a branch, advance that branch after the
   download is available.
6. After a first publication, save the new Workshop ID in the mod and
   its release settings.
