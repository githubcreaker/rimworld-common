# Game runner

Run the [pinned launcher](../../README.md#start-from-a-mod-checkout) from
a mod root with Git and Python 3.14 or newer. Preview a plan before
launching, especially when testing a save or a removal. For example,
in Old Wounds the load scenario depends on the save made by `main`.

```bash
python3 -I Tests/run.py game --plan --config core load
python3 -I Tests/run.py game --check-mods
python3 -I Tests/run.py game --config core load
```

The third command starts RimWorld. Quit the game first. The runner uses
offscreen rendering by default. Use `--window` to watch or `--headless` to skip
rendering where the scenario permits it. Repeat `--config` or `--with-mod DIR`
for multiple configurations or extra mods. `--without-dlc NAME` constructs a
configuration from installed expansions. `--mod-config FILE` adds a
`Mod_*.xml` settings file. An explicit file for the mod itself overrides
both a scenario fixture and inherited settings on every launch.
Use `--dll FILE` to try a replacement DLL or
`--package DIR --inventory FILE` to check an extracted release.

## Profile

Keep scenario names in execution order in `Tests/Release/release.toml`.
The following `Tests/InGame/runner.toml` goes with the
[release settings example](../Release/RELEASE.md#the-settings). The harness
has package ID `someone.mymodtests` and accepts `-mmtest` and `-mmtestrun`.

```toml
prefix = "MM"
mod_folder = "MMTest_MyMod"
dll_field = "mymod"
settings = "MyModSettings"
exit_grace = 15

[local]
MMTest_Harness = "Harness"

[defaults]
mods = ["brrainz.harmony", "$extras", "$mod", "someone.mymodtests"]

[scenario]
load = { parent = "main", quick = false, need_pass = true }
remove = { parent = "main", mods = ["$extras", "someone.mymodtests"] }
```

- `prefix` determines the log tag, command flags and environment variable
  names. `mod_folder` is the staged folder under `Mods`. `dll_field` is the
  final field on the harness start line. Optional `settings` names the class
  in `Mod_<mod_folder>_<class>.xml`.
- `[local]` maps destination names to folders under the mod's `Tests/InGame`.
  Each has an `About/About.xml` and a package ID listed in `tests.runner_mods`.
  The runner builds top-level C# projects and stages their `bin/<assembly>.dll`
  with About, Defs, Patches and Languages. Other fixture folders are copied
  intact. `[overlays]` adds directories, for example
  `"MMTest_Harness/Languages" = "Languages"`.
- `[workshop]` maps quoted package IDs to quoted Workshop item IDs for mods
  loaded by individual scenarios. Include these package IDs in
  `tests.runner_mods`. Keep common dependencies in `tests.base_mods` and
  compatibility groups in `tests.groups`.
- `[defaults]` supplies scenario fields. A `[scenario]` entry overrides only
  the fields it sets. Arrays replace defaults in full. In `mods`, use
  `$extras` once for the group's items or the explicit extra folders,
  `$mod` for the tested mod and `$workshop` for all scenario items in
  declaration order. Use literal package IDs for everything else. Core and
  DLCs are implicit. A scenario omitting the tested mod belongs in
  `tests.without_mod`.
- `parent` adds an earlier prerequisite and inherits its settings snapshot.
  Saves persist within one configuration. `need_pass = true` gates the child
  on its parent passing. A scenario's `settings` file beside the profile
  overrides inherited settings and requires the top-level `settings` class.
  `needs` lists required DLCs. A missing
  prerequisite can skip a local run and blocks qualification.
- `harness` selects an alternate scenario name for the C# harness.
  `quick` enables `-quicktest` by default. Use `draw = true` for UI checks,
  `language` to select a language, and `args` for additional flags with
  `{mods}` and `{out}` substitutions. Give a language the full name of its
  folder in the game, such as `German (Deutsch)`. A mod the scenario loads
  can also supply a language of its own. Use the exact name of the folder
  that holds its `LanguageInfo.xml`. The runner checks the mod's load
  folders and test overlays. The game falls back to English without a
  warning if it doesn't find the language.
- `check_language = true` at the top of the profile checks the language each
  scenario really ran in. The harness must log it, as
  [described below](#languages). If the harness changes the language at the
  main menu, set the scenario's `switch_language` to the new one. In a
  shared process, only the second scenario can have one.
- Top-level `layout` selects `flat`, `player` or `per-config` log names.
  No two launches may share a log file, as `core` with `dlc-save` and
  `core-dlc` with `save` would. Rename one or use `per-config`.
  `installed_dlcs = true` defaults to installed expansions for local runs.
  This option and `--without-dlc` also make each expansion name available
  as an individual configuration. Select it with `--config` on a separate
  invocation. The release groups still select their own configurations.
- `use_mod_flag` defaults to `false`. Set it to `true` to enable RimWorld's
  `-mod=` argument for `default` and `all` when the selected DLCs match the
  installed expansions. RimWorld adds every installed DLC with this flag and
  may reorder mods. Other launches, including `--without-dlc`, use the
  generated `ModsConfig.xml` alone.
- `ignore_workshop_duplicates = true` allows the specific startup error
  for two copies in the Workshop directory. This exception is off by default.
- The runner checks mod order by default. Same Room Lovin' uses
  `check_mod_order = false` because the game can apply `loadAfter` to
  `-mod=`. The runner still compares all IDs including duplicates and
  records the actual order. Development builds allow compiler warnings.
  Release builds keep the mod's configured warning policy.
- `shared_properties = ["EngineVersion"]` forwards additional MSBuild
  properties from `build.command` when a harness references the mod project.
  Put the list at the top of the profile. Its default is empty. Properties
  using `{rimworld}`, `{managed}` or `{harmony}` are shared automatically.
  Use one `-p:Name=value` argument per property. The runner ensures that
  `RimWorldManagedDir` ends in one `/` so a project can append a DLL name
  directly. The harness owns its output paths and disables deployment.

## Harness and hooks

The default `checks` format uses these messages. The runner generates a
unique run ID and checks the scenario, loaded package IDs, mod order and
absolute DLL path. Use `none` for a launch without the mod.

```text
[MMTEST] start scenario=main run=<id> mods=<comma-separated IDs> mymod=<DLL path>
[MMTEST] RESULT PASS scenario=main checks=3
```

Use `[MMTEST] SKIP <check name>: <reason>` for individual skipped checks.
An explicit `FAIL` or a nonzero `failed=` or `errors=` total invalidates
a passing summary.
The alternate `log_format = "test"` reads the game's active mod list and
counts individual `TEST` lines, as in Same Room Lovin'.

```text
[MMTEST] TEST <check name> PASS: <details>
[MMTEST] TEST <check name> FAIL: <details>
[MMTEST] TEST <check name> SKIP: <reason>
```

Keep the colon even without details. Any other line that starts with
`TEST` fails the launch, because it could be a failure the runner can't
read. This format also accepts `RESULT SKIP scenario=<name> : <reason>`
for a skipped launch. Skipped
launches block release qualification. Each scenario needs one
start line before its single result. The scenario and any run ID must
match in the result itself. The runner ignores fields in the reason
after ` : `. A pass needs
at least one check. A changed package stops the group immediately because
further launches would be testing files outside the inventory.

### Report checks from C#

[TestLog.Start](TestLog.cs) writes the run ID and the loaded assembly
paths. Pass the assembly name without its extension. The DLL field comes
last so paths can contain spaces. Set `includeMods: false` when the
runner reads the game's own list of active mods.

Keep one [counter](TestChecks.cs) per scenario. If the scenario loads a
save, keep the counter alive across that load. Start fresh for the next
scenario in a pair.

- For `checks`, call `TestChecks.Check` and `Skip`, then `Finish`.
  Pass the harness's own error count and, for paired scenarios, a callback
  such as `pass => TestBatch.ResultId("mmtest", pass)`. A plain loader
  can leave both out. The runner still checks the log for errors.
- For `test`, call `TestOutcomes.Record` and `Skip`. Give `Finish` the
  scenario name, whether it completed and the reason. The counter uses
  the verdict of each check, so quoting a failure in a detail is safe.
  `SkipTotals.Separate` reports skips outside the test count.
  `SkipTotals.Included` reports them and includes them in the count.
  By default only individual lines report skips. On a pass the runner
  checks the reported totals against the individual records. A missing
  skip line can hide a required check from release qualification.
- For a scenario with its own totals, use `TestLog.Test` for individual
  checks and log the string from `TestLog.Result` with the extra fields.

### Count game messages

RimWorld keeps the last 1,000 entries and folds consecutive repeats into
one entry, up to 99 occurrences. An older error can disappear as a new
one arrives. Take a [log mark](TestLogMark.cs) before the action on the
main thread so the game includes pending messages from other threads.

- Use `var mark = new TestLogMark()` for all messages.
  `mark.Count(predicate)` counts new occurrences, including repeats of an
  entry already present. `mark.Since()` returns each changed entry once.
  `mark.Last(prefix, text)` finds the last new entry starting with both.
- Use `TestLogMark.ForErrors()` when you only need errors.
  Pass `mark.ErrorCount` to `Finish` or use `mark.Errors()` to capture the
  count and first lines together. Apply scenario exceptions to that
  snapshot with `Where`. Its `Count` includes repeats and its `Lines` give
  one sample per entry. `TestLogMark.FromStart` includes startup errors.
- Keep the mark across a save and reload if they belong to one check.
  For separate intervals, use `mark.ErrorsUntil(next)` and start the
  next interval at the same mark. Start each scenario with a fresh mark.

A mark can only see entries still present when you read the log.
For long scenarios that need every error, keep a live listener. The
runner also checks the complete player log independently.

### Build a harness

[Harness.targets](Harness.targets) imports the [test project settings](../TestProject.targets).
These set the .NET version, write the assembly to `bin/` and reference
`Assembly-CSharp` and `UnityStubs` without copying either DLL.
Keep `AssemblyName`, `RootNamespace`, any `ProjectReference`, Harmony
references and embedded resources in the mod's project. The runner reads
the project references and assembly name before MSBuild runs.

The runner supplies `RimWorldCommonTests` from its own checkout. For direct
builds each mod's `Tests/Directory.Build.props` locates a sibling
`rimworld-common` checkout. It also lets CodeQL restore packages without
that checkout. To build against another copy, pass
`-p:RimWorldCommonTests=/path/to/rimworld-common/Tests`. Use
`-p:RimWorldManagedDir=/path/to/game/dlls` to override the Steam default
on macOS.

The import below links [TestWorldIdeos.cs](TestWorldIdeos.cs),
[TestBatch.cs](TestBatch.cs), [TestLanguage.cs](TestLanguage.cs),
[TestLog.cs](TestLog.cs), [TestLogMark.cs](TestLogMark.cs) and
[TestChecks.cs](TestChecks.cs).
The pin covers the targets and all six sources. A loader that needs
only the language checks can set `HarnessSources` to `TestLanguage.cs`
before the import. For reporting too, set it to
`TestLanguage.cs;TestLog.cs;TestChecks.cs`.

```xml
<PropertyGroup>
  <TestBuildTargets>$(RimWorldCommonTests)/InGame/Harness.targets</TestBuildTargets>
</PropertyGroup>
<Import Project="$(TestBuildTargets)" Condition="Exists('$(TestBuildTargets)')" />
```

### Sharing a game process

Local runs and release qualification use the profile's eligible pairs by
default. Pass `--standalone` to `game` or `release qualify` to start a fresh
process for every scenario.

Use `game --plan-json` to see the scenario count, process count and ordered
plan. The `processes` total includes every entry. Each entry lists any
missing expansions in `missing_dlcs`. The `runnable_processes` count
excludes configurations with missing expansions and gives the number
used for the launch limit before staging. The plain `game --plan` output
keeps one line per scenario. Explicit
`--batch` still works and adds process numbers to `game --batch --plan`.

Use `game --limit N` to cap RimWorld starts across all configurations.
Before staging, the runner rejects a plan whose processes exceed the
limit, not counting configurations whose expansions aren't installed.
During the run it counts each actual launch, including prerequisites,
pairs split by hooks and retries after a failed handover. At the limit,
any remaining scenarios that need a launch get a `NOT RUN` row, as do
scenarios that need one of them to pass, and the command fails.

Declare a pair in the profile only when the harness can switch between
the two scenarios. For example, Old Wounds keeps two independent controls.

```toml
[[batch]]
scenarios = ["main", "load"]
standalone = ["baseline/core", "baseline/all"]
```

The runner checks adjacent scenarios after selecting dependencies. It
never adds a partner. A change of group, configuration, mod list or order,
starting language or settings input requires a new process. With
`--with-mod`, the ordered list of extra mods must match a single release
group for local runs to share processes. Both `--window` and `--headless`
turn sharing off. So do `--mod-config`, `--without-dlc`, replacement DLLs
and changes to the default values of options a hook adds, such as Old
Wounds' `--preview`. Only the first scenario's launch options reach a shared
process, so if a `before` hook changes either scenario's options, the two
run separately too. They also do if their hooks leave different files in
`run.savedata`, so that each scenario finds only its own. Each entry in
`standalone` names a release group and configuration.

[TestBatch.cs](TestBatch.cs) is included by default. Use `Scenario` and
`RunId` for each start, include `ResultId` in the result, and call
`ExitOrContinue` where the harness would normally quit. Only a successful
first scenario can continue. The helper logs `NEXT` with the second ID
before returning to the menu. The callback must check any surviving state
and start a fresh colony or load the specified save. Each phase has its own
start deadline and timeout. The exit grace period applies at each step, as
it would to a separate process after `RESULT`. The game must log `NEXT`
within it after the first `RESULT`, `BATCH END` after the second, and then
exit.

Both scenarios keep their own log, standard output, checks and result row.
The first log includes startup. The second begins at the transition and
includes shutdown. The runner checks each part separately and retains the
complete `Player.log`, `stdout.txt` and `process.json` under
`results/batch-*`. The index links scenario names and IDs to their files,
times, checks, skips, problems and the shared exit status.
The runner records actual starts and their scenarios in
`results/processes.json`. A failed handover leaves the partner's file
links empty in the batch index. Its retry has a separate process entry.

When the first scenario fails, or the process stops before `NEXT`, the
first row records the failure. The second scenario then runs in a process
of its own if the launch limit allows it, as it does after a first scenario
that reports `RESULT SKIP`. If the harness never starts
on the first launch, the runner treats this as a setup failure. It marks
the waiting partner `NOT RUN` and stops with exit code 2. A failure after `NEXT` goes on the
second row, and also on the first if it has problems of its own. If a
first scenario that passes ends the process without `NEXT`, the second row
fails. A profile with a `settings` file also fails the second scenario if
the first changed that file, because a separate process would start from
the file the runner wrote. The harness captures the file's SHA-256 digest
or its absence at handover and logs it with the second run ID in a
`SETTINGS` line. A missing or invalid snapshot fails that check. Writes
by the second scenario cannot change the snapshot.

### New test worlds

World generation can queue an `Ideo` for removal and then give it to a
faction. RimWorld removes it on the first tick without checking again. To
guard a test world, use [TestWorldIdeos.cs](TestWorldIdeos.cs), included
in the [default harness build](#build-a-harness).

Call `RimWorldTests.TestWorldIdeos.CheckRemovalQueue("[MMTEST] ")` only
from the active harness's `GameComponent.StartedNewGame`. It cancels removal
only for entries a faction holds and logs each correction.
Loading a save skips this callback. The runner still checks the full game
log for errors.

### Languages

The [default harness build](#build-a-harness) includes
[TestLanguage.cs](TestLanguage.cs) to test a mod's translations
in the running game. These checks don't need Harmony.

Each check in `RimWorldTests.TestLanguage` returns a list of problems,
which is empty when all is well. A `folder` is a mod's root folder or any
folder in it.

| Method | What it does |
| --- | --- |
| `Active(prefix, runId, expected, languageKey)` | Checks the active language and a key in its own texts. Logs the `LANGUAGE` line for the runner. The optional key defaults to `CancelButton`. |
| `Keys(prefix, list)` | Compares a list of the mod's keys with its English texts in both directions. |
| `Fallback(key)` | Checks that a key with English text alone shows it in another language. Developer mode puts accents on it. |
| `Injected(folder)` | Checks that each `DefInjected` entry in the folder for the current language reached its Def. |
| `WithOnly(folder, prefix, action)` | Runs an action with the `Keyed` texts from one folder alone. Other texts with the prefix show in English meanwhile. For checks over several frames, dispose the result of `Only(folder, prefix)` at the end. |
| `StaleDefs(assembly)` | Finds Defs the mod kept from before a change of language. |

Call `Active` in each scenario after any change of language. Pass the log
tag with a space after it and the run ID, which is `TestBatch.RunId` in a
shared process. For a custom language that doesn't translate the game's
Cancel button, pass a key it does translate as the fourth argument.

```text
[MMTEST] LANGUAGE active=German (Deutsch) run=<id>
```

A scenario fails if the last such line names another language, or if it
passes without one. The runner ignores the game's own warning that its
translation data has errors. With Core alone, the game's translations name
Defs from the expansions. `Injected` reports entries in its folder that
another file overrides, even when both files have the same name. It also
reports entries for a Def that isn't loaded, so run it with the expansions
and mods the translation covers.

A change of language replaces every Def in the same process. The game
doesn't run startup code or `Mod` constructors again, so a mod that kept a
Def goes on using the old one. Change the language at the main menu, wait
for loading to finish and then call `StaleDefs` with the mod's assembly. It
looks in static fields, the `Mod` and its settings, and from there in the
mod's own objects, collections, tuples and delegates. This includes fields
the mod declares on a Def that the game still uses. It names the field
that holds each old Def. It can't find a text the mod copied into a string,
or a change to a Def that the mod made only at startup.

### Hooks

An optional top-level `hooks = "hooks.py"` loads **trusted Python code** from
beside the profile, even when planning. Define only the functions needed.

| Function | When it runs |
| --- | --- |
| `options(parser)` | Adds arguments before parsing. Changing a value from its default runs each scenario in a process of its own. |
| `prepare(run)` | Adjusts configuration and scenario selection before planning launches. |
| `validate(run)` | Adds checks to the `validate` command. |
| `before(run, launch)`, `after(run, launch)` | Run for each scenario, before its process starts and after it exits. For a pair, both `before` calls precede the shared process. If the second scenario needs a process of its own after all, `before` runs again for it, with its original options and freshly written settings. |
| `errors(launch, text, records)` | Receives log text and pairs of character offset and message lines. The first `records.early` entries precede the game's command line. Returns the list of problems in place of the default error check. |
| `finish(run)` | Produces reports after the launch loop. |

See the [Old Wounds hooks](https://github.com/githubcreaker/rimworld-old-wounds/blob/main/Tests/InGame/hooks.py)
for coverage, screenshots, `--preview` and `--perf N`. Run benchmarks only on
explicit request. They never gate a release.
[Same Room Lovin'](https://github.com/githubcreaker/rimworld-same-room-lovin/blob/main/Tests/InGame/hooks.py)
rejects startup errors locally and during qualification. Only later errors
can satisfy its scenario expectations. The default policy warns locally
about startup errors and blocks qualification.

Hooks can iterate over `records[records.early:]` to match only errors
after startup. The full list remains available for stricter checks.

For the stand-in, `FAKE_ERRORS` maps harness names to messages. Optional
`FAKE_ERROR_RULES` entries supply a `message` when all package IDs in
`requires` are active and none in `excludes` are active. This lets scenarios
sharing a harness differ by mod or DLC. For example, a hook can supply
this fixture for a patch that requires Ideology.

```python
FAKE_ERROR_RULES = [
    {
        "requires": ["someone.patch"],
        "excludes": ["ludeon.rimworld.ideology"],
        "message": "Ideology patch failed",
    }
]
```

The dispatcher makes the common Python modules available to hooks. For
standalone type checking in an adopted mod, add the shared `Tests/InGame`
and `Tests/Release` directories to the IDE's import paths. With sibling
checkouts the equivalent command is

```bash
ty check --extra-search-path ../rimworld-common/Tests/InGame \
  --extra-search-path ../rimworld-common/Tests/Release Tests/InGame/hooks.py
```

## Files and recovery

Set `RIMWORLD_DIR` to the folder containing `RimWorld.app`, `WORKSHOP_DIR`
to the folder containing the numbered Workshop items, `HARMONY_DIR` to the
Harmony mod folder, and `LOG_DIR` to the game's logs directory if they differ
from the macOS defaults. Use `--work DIR` or `<prefix>_TEST_DIR` for scratch
space. The default is `$TMPDIR/<work>` or `/tmp/<work>`. When the profile
omits `work`, the folder name is the lowercased package name followed
by `-ingame-tests`. macOS clears files left unused for three days from
`$TMPDIR`, so choose another folder for results you want to keep.
`<prefix>_TEST_TIMEOUT` overrides `timeout` (default 300 seconds) and
`<prefix>_TEST_START_TIMEOUT` limits startup (default 120 seconds).
The top-level `exit_grace` setting gives the game up to 15 seconds by
default to quit after `RESULT`, and the same for each step of a [shared
process](#sharing-a-game-process). Set it to a positive whole number of
seconds in `runner.toml`. A `prepare(run)` hook can set `run.exit_grace`
for a particular mode, such as a benchmark. The overall timeout still
applies. Old Wounds benchmarks collect peak memory even on a forced stop.

Each configuration starts with fresh marked `savedata`. The runner accepts
the original scripts' markers. It keeps logs, screenshots and coverage from
other configurations under `results`. The top-level
[outcomes.tsv](../Release/RELEASE.md#the-test-runner) and `mods.tsv` describe
the current invocation. Check names, time, coverage notes, screenshot paths
and a summary go to the console and qualification's `tests/<group>/run.txt`.
Use `--record-mods` to record tested
versions after a successful run. `<prefix>_TESTED_MODS` selects a different
record for the game command.

### Saves with missing references

If RimWorld reports an unsaved or unresolved reference, the runner keeps
the affected `.rws` file beside the scenario log and prints its path.
For example, `core/player-save.log` gets a `core/player-save.saves/`
folder. A warning alone doesn't fail the test. The runner also reports
missing files and copy failures.

After the game process stops, the runner checks only regular files in
the test run's `savedata/Saves` folder. It uses the name RimWorld logged
when loading a save. For a warning without a filename, it looks for new
or changed saves and checks the missing object IDs when several files
qualify. If the evidence is ambiguous, it keeps all candidate saves.
It can't recover an earlier version overwritten during the same process.
The copies survive configuration changes and move with the scenario log
when the runner archives earlier results.

### Reusing a work folder

When you reuse a work folder, the runner moves the tables, process list
and files it will replace to one unpacked `previous-*` folder beside
`results`. A batch folder moves with the scenario logs it links to, so
the evidence for scenarios a run leaves alone stays beside their logs.
When a retry replaces just one partner's logs, the runner copies the
other partner's log and standard output into the previous folder too.
The originals stay in `results` and both links work in the archived copy.
A batch folder without an index, as from an interrupted run, moves too.
The runner checks every older folder for conflicts before rotating any
of them. It compresses older runs into `history/previous-*.zip` and checks
each archive before removing the loose copies. After an interrupted
removal, the archived marker or table headers can identify a previous
run even when its original tables are gone. The runner removes the
remaining files only if the archive still holds them byte for byte.
If verification fails, the runner stops and names the archive and folder.
The runner never deletes archives, but macOS clears old files from the
default work folder. To keep a run or its archives, choose a work folder
elsewhere with `--work` or `<prefix>_TEST_DIR`. Use a separate one for each
run you want to keep unpacked.

A profile can list screenshot filenames by scenario under `[screenshots]`.
For these profiles, logs and screenshots for other scenarios stay in place.
The summary lists only the selected screenshots.

The shared runner locks the install, Mods, logs and work directories. It
temporarily moves matching installed mods aside, including an installed copy
of the harness, stages copies, uses separate save data, and restores the
originals and both player logs on exit or a handled interruption. Keep other
runners and the normal game closed. The runner checks for a running game before
the build and again before it moves any mods.

Press Ctrl-C once and wait for the command to return. The mod launcher
forwards the first interrupt, `SIGTERM` or `SIGHUP` and waits for cleanup
before removing its temporary checkout. The log of the interrupted
scenario stays in the results. During qualification, the current
group finishes cleanup and the remaining groups do not start. A forced
kill can still leave a session for the next run to recover.

For compatibility with older scripts, the runner also locks the persistent
`.srl-ingame-tests.lock` file used by Same Room Lovin' in Mods, logs and work.
RimWorld skips regular files in Mods. The runner blocks the other two
shell scripts with temporary `.mlrtest-lock` and `.owtest-lock` files in
the install, logs and work directories. On drives without hard links,
the runner creates each guard file exclusively so another runner's
lock stays intact. Kernel locks expire on exit.
After a hard kill, the next shared run can reclaim its own temporary files.
Legacy lock directories and unknown files still require inspection.

If a run crashes, quit any remaining game process and run the shared
runner again. Choose a normal game command. Planning and version checks
skip recovery. The next run verifies and restores the pending session
before continuing with its own build, even with another work folder.
The recovery folder
`.rimworld-common-recovery` lives under the install directory or beside
`Mods` when that directory is on another volume.

A remounted drive can get a different device number. Recovery accepts the
new number if the folders are otherwise the same.

If a run fills the disk, the runner deletes its staged copies, returns the
original mods and then restores the logs. If a log still can't be restored,
free some space and run again.

Recovery keeps the current player logs and remaining staged copies under
`.rimworld-recovered-*` beside the recovery folder. The console prints the
location. Inspect the logs and `session/copies` there for newer work before
removing the archive yourself. A deleted test copy and regular Finder
`.DS_Store` files are safe to ignore. Normal cleanup at the end of a run
creates no archive.

After a crash, recovery preserves edits inside original mod folders already
in `Mods`, whether they never moved or an earlier recovery attempt put them
back. The runner still checks that each folder is the original. Older
recovery records without `install_id` also require the contents to match.

With the game closed and the locks held, the next run also cleans up
abandoned `.rimworld-prepare-*` and `.rimworld-restored-*` folders.
It checks the runner's ownership marker, directory identities, destinations
and contents first. Unmarked folders from older runs, links, unexpected
contents and any parked originals are left in place.
Once a restore has finished, cleanup checks the leftover session files
without reading the mods you may have updated since then.

Recovery stops if an original is missing, a mod folder has been replaced,
or a parked original or log backup has changed. It also stops if the game,
`Mods` or logs directory has changed or another folder occupies a parked
mod's destination. Keep the recovery folder intact.
Resolve the reported conflict before retrying. Use the original runner for
an interrupted legacy shell run. Backups from the earlier shared prototype
without a recovery record still need manual inspection.
