# RimWorld common tests

The shared tools provide the deploy target, XML and release checks, Steam Workshop
client and game runner. Each mod owns its build, the files it ships, its test
matrix, the C# harness and fixtures, and the expectations for each scenario.
Fix the shared code here once. A mod can adopt a reviewed revision on its own
release schedule.

## Start from a mod checkout

More or Less Rebuff, Old Wounds and Same Room Lovin' each keep their own
`Tests/run.py` launcher, release settings, game profile and regression tests.
With Git and Python 3.14 or newer, run these commands from the mod root.
They leave RimWorld closed.

```bash
python3 -I Tests/run.py validate
python3 -I Tests/run.py xml
python3 -I -m unittest discover -s Tests/Runner
```

Check `python3 --version` first. If it selects an older interpreter, use
`python3.14` in place of `python3` or put a supported Python first on
`PATH`. Players can use the mods without Python.

Each mod pins a common commit and checksums in `Tests/Release/common.sha256`.
On first use, the launcher gets that commit from `../rimworld-common` if
available, or from [GitHub](https://github.com/githubcreaker/rimworld-common).
It verifies the pin before adding the checkout to the shared
[cache](Tests/Release/RELEASE.md#check). Subsequent runs can use the cache
offline. Each run uses a clean temporary clone, leaving the cache and any
local edits alone. A missing or invalid pin stops the launcher.

To try unpublished changes, clone `rimworld-common` beside the mod checkouts
and use `python3 -I Tests/run.py --dev validate`. The `--dev` flag goes before
the command and selects the adjacent checkout. The shared `release` command
still reads the pin from the selected mod source and verifies the exact
commit and checksums. It can retrieve a different revision from the cache
without switching branches or changing local edits.

## Manage common revisions

Run these commands from `rimworld-common`. They compare pins with its
local `HEAD`. Fetch and review the revision you intend to share first.

```bash
python3 -I Tests/run.py pins status
python3 -I Tests/run.py pins update --all --dry-run
python3 -I Tests/run.py pins update --repo ../rimworld-old-wounds
python3 -I Tests/run.py pins update --all
```

`pins status` compares adjacent mod checkouts with the committed tools
without fetching or writing files. A documentation-only change can wait
until a mod next needs an update. Unchanged tool checksums can also mean
changes to tests. Review those changes separately. The status points out a
change to the [shared workflow](#check-mods-on-github) when the tools are
unchanged. It also reports a missing launcher, a launcher that differs from
the one at the common checkout's `HEAD` and a mod workflow that names a
different commit than the pin.

Push the reviewed common commit before adopting it in a mod. Updates require
a clean shared `Tests/` tree. Use `--repo PATH` for one mod or repeat it for
several. `--all` updates adjacent mod repositories that already have a pin.
Use `--dry-run` to preview the selection. The command checks every selected
pin against local Git history before writing any changes. It preserves
unrelated edits and leaves staging, commits and pushes to you.

An update writes the commit to `Tests/Release/common.sha256` and to each
file in `.github/workflows/` that calls the shared workflow. It also
refreshes the [build files](#build-a-mod) and [offline deployment
target](#deploy-from-a-build) in mods that keep copies. Local edits or a
custom copy block replacement.
Commit these changes together.

Add `--bootstrap` to install the [launcher](Tests/Release/bootstrap.py) or
refresh an official copy, even after updating just the pin. The command
compares the launcher with versions in the pinned revision's first-parent
history. Fetch that history first if your checkout is shallow. Local edits
and custom launchers block a refresh. Without this option, updates leave
the launcher alone.

```bash
python3 -I Tests/run.py pins update --all --bootstrap --dry-run
python3 -I Tests/run.py pins update --all --bootstrap
```

## Check mods on GitHub

Mods share one [GitHub Actions workflow](.github/workflows/mod.yml). Each
mod's own workflow is a short file that calls it at the pinned commit, so a
change here reaches a mod only when you update its pin. Every job stops if
the pin and the workflow's commit differ. All jobs run on Ubuntu.

- `xml` runs with Python 3.14 and the latest stable Python 3 (`3.x`). It
  tests the shared XML checker, checks the mod's XML and game profile and
  runs the mod's tests in `Tests/Runner/`.
- `Build the C# code` reads the versions from [CodeQL.targets](Tests/CodeQL.targets)
  and checks the mod's `Directory.Build.targets`. It then compiles every C#
  project in the mod without RimWorld installed and rehearses deployment
  on temporary copies. A compiler warning in the normal mod build fails
  the job. Warnings in test projects and the separate [analysis
  build](#check-c-code) are informational. The job also compiles a mod's
  property tests when present. It doesn't compare the result with the
  committed DLL. `release qualify` does that, using the installed game.
- `Repository checks` runs the linters, tests the mod's Vale rules with the
  shared wrapper and checks that the XML, MSBuild and TOML files parse.

The build uses [RimRef](https://github.com/krafs/RimRef), a NuGet package
that describes the game's types and methods without including their code,
and a similar package for Harmony. Each project must accept these MSBuild
properties in place of the installed files.

| Property | Value |
| --- | --- |
| `RimWorldManagedDir` | Folder with the game's assemblies |
| `HarmonyAssembly` or `HarmonyDll` | Path of `0Harmony.dll`, if the project uses Harmony |

The same job then checks what each built DLL patches or looks up by name,
which the compiler can't see. RimRef includes the game's private members, so
[patches.py](Tests/Runner/patches.py) can check that:

- each `[HarmonyPatch]` or `TargetMethods` target exists and isn't
  ambiguous;
- the patch method's parameters, such as `__instance`, `__result` and
  `___field`, match the target's names and types;
- members found with `AccessTools` or `typeof(...).GetMethod("...")` exist.

It lists what it can't check, such as other mods' types. It doesn't run
Harmony, so it can't tell whether a transpiler still fits the game's code or
a patch still does its job. To check a mod against the installed game on
macOS, build it and run this from its folder.

```bash
git ls-files -z -- '*.dll' | xargs -0 python3 -I ../rimworld-common/Tests/Runner/patches.py
```

### Build a mod

A mod can build directly from an IDE or `dotnet build` without Python or
a checkout of this repository. To adopt the shared settings, copy these
three files into the mod and commit them. After that, edit the originals
here and use `pins update` to refresh the copies. Both `validate` and
`test-deploy` check them against the selected common revision.

| Shared file | Copy in the mod |
| --- | --- |
| [ModBuild.targets](Tests/ModBuild.targets) | `Tests/ModBuild.targets` |
| [CodeQL.targets](Tests/CodeQL.targets) | `Directory.Build.targets` |
| [TestDefaults.targets](Tests/TestDefaults.targets) | `Tests/Directory.Build.props` |

For a project in `Source/Example/`, import the settings inside `Project`.
Keep the assembly name, namespace, version, output paths, additional
references and any XML copy steps in the project.

```xml
<Import Project="../../Tests/ModBuild.targets" />
```

The shared file sets the compiler options and locates the game DLLs.
Override the Steam defaults with `RimWorldInstallDir` or set
`RimWorldManagedDir` to the folder containing the DLLs. For mods that
compile against Harmony, set `RimWorldUseHarmony` to `true` before the
import. Use `HarmonyAssembly` to override the Workshop path. To keep
symbols outside Release builds, set `RimWorldKeepDebugSymbols` to `true`.

The [harness build](Tests/InGame/README.md#build-a-harness) and
[documentation examples](Tests/Examples.targets) use the same compiler
and game settings through [TestProject.targets](Tests/TestProject.targets).
Their builds need the shared checkout. Each test project keeps its own
dependencies and writes to `bin/`.

To compile C# examples for other mod authors, start with `Tests/Examples/`
from Old Wounds or Same Room Lovin'. Set `ExampleModDll` to the built DLL,
set `ExampleUsings` to the comma-separated namespaces for snippets without
imports and list the Markdown files as `Example` items. Build the mod first,
then run `dotnet build Tests/Examples`. Only the examples treat warnings as
errors by default. Set `Python` to choose a different interpreter.

[examples.py](Tests/Runner/examples.py) takes every C# block from them, and
the project compiles the blocks against the mod's built DLL. A compiler error
gives the line in the Markdown file. The check also covers:

- a method shown only by its signature, such as
  `public static bool WoundCauses.TryGet(...)`;
- names in `GetMethod("...")`, in a block that finds one type with
  `GetTypeInAnyAssembly("...")`. It doesn't check the arguments, so call the
  same methods directly in the project's own code.

CodeQL scans each mod separately. With no game or shared checkout, it
can still restore the reference packages from `Directory.Build.targets`.
The test projects get their fallback framework from `Tests/Directory.Build.props`.

### When RimWorld or Harmony updates

The shared workflow and CodeQL use the versions in
[CodeQL.targets](Tests/CodeQL.targets).

1. Test the mods on the new version of RimWorld or the Harmony mod. Wait
   for the matching version of `Krafs.Rimworld.Ref` or `Lib.Harmony.Ref` on
   NuGet if it isn't there yet.
2. Update the package's `Version` in `Tests/CodeQL.targets`.
3. Update `RIMREF_SHA256` or `HARMONY_SHA256` in the
   [shared workflow](.github/workflows/mod.yml). The command below prints
   the checksum.
4. Push the common commit, [update each mod's pin](#manage-common-revisions)
   and commit the pin with that mod's `Directory.Build.targets`.
5. After pushing a mod's default branch, open its CodeQL run on GitHub. The
   log of `Analyze (csharp)` shouldn't report `Low C# analysis quality`.
   A pull request's scan can't confirm this, because it reuses the default
   branch's results for unchanged files.

The check doesn't compare the packages with the installed game. Old
packages can hide an API change. Release builds use the installed game
and the mod's own dependencies.

This prints the checksum of a RimRef version. For Harmony, use the package
name `lib.harmony.ref`.

```bash
package=krafs.rimworld.ref version=1.7.5041
curl -fsSL "https://api.nuget.org/v3-flatcontainer/$package/$version/$package.$version.nupkg" | shasum -a 256
```

## Check C# code

From a mod checkout with the .NET SDK and RimWorld installed, run these
commands. Add `--dev` before the command to try changes in an adjacent
common checkout. Both commands build the project named in the mod's
`[build]` settings in a temporary snapshot of the working tree. They
disable deployment and leave the shipped DLL alone. Neither command
starts the game or runs during release qualification.

```bash
python3 -I Tests/run.py analyze
python3 -I Tests/run.py test-properties
python3 -I Tests/run.py test-properties --seed 42 --cases 1000
```

Both use the same Steam locations as the game runner. Use `--game` to
name the folder containing `Assembly-CSharp.dll` and `--harmony` to give
the path to `0Harmony.dll` if the mod needs it.

### Review compiler warnings

`analyze` enables nullable reference checks, the SDK's recommended
.NET analyzers and checked integer arithmetic in the diagnostic build.
It lists findings by file and counts warnings by rule. This build
doesn't execute the code, so it can't detect overflow at runtime.
A build error gives a nonzero exit code locally. Warnings don't.

GitHub Actions compares a pull request's merge with its base commit.
For a push, it compares with the branch tip before the entire push.
Both builds use the same runner, reference assemblies and shared tools.
The job summary counts new, existing and resolved warnings and shows
up to 50 new warnings. The step log lists them all. On a new branch,
or if the earlier commit can't be read or built, the report gives the
current total and marks the comparison unavailable. The analysis step
is informational even if a build fails.

To compare local changes with the last commit, run this from the mod
checkout. Replace `HEAD` with any trusted local revision to build that
version instead. Omit `--summary` for console output alone.

```bash
python3 -I Tests/run.py analyze --baseline HEAD --summary warnings.md
```

The comparison matches each occurrence by file, rule, diagnostic message
and source line text when available. Moving a line or changing its
indentation keeps the match. Editing that line or renaming the file can
show a warning as resolved and a new one in its place. Identical warnings
on identical lines in a file are counted together.

### Run and replay property tests

Each property states a rule that must hold across generated inputs.
`test-properties` compiles the mod's sources with the shared test runner
and the mod's `Tests/Properties/*.cs` files. It runs 256 cases per
property with seed 1 by default. Use a seed from 0 to 4294967295 and
a count from 1 to 1000000. A failure stops the run and prints the inputs
and replay arguments. This example replays a case in More or Less Rebuff.

```bash
python3 -I Tests/run.py test-properties --property limit-steps --seed 42 --case 17
```

Case numbers start at 1. Each case gets its own sequence based on the
seed, property name and case number. Keep the same code and generator
calls to replay a failure. Register properties in the mod as follows.

```csharp
namespace RimWorldTests;

internal static class ModProperties
{
    internal static void Register(PropertySuite suite)
    {
        suite.Add("percentage-steps", sample =>
        {
            int start = sample.Int("start", 10, 199);
            int next = MoreOrLessRebuff.MoreOrLessRebuffSettings.StepPercent(start, 1);
            if (next <= start || next > 200 || next % 10 != 0)
                throw new System.Exception($"Unexpected step to {next}");
        });
    }
}
```

Use `Int` for an inclusive range, `Pick` for a choice and `Record` for
derived inputs. All three record values in order. Each test must set up
its own state and throw on failure. Use these tests for code that can
run outside the game. Keep tests that need a loaded world, active
patches or game updates in the in-game harness. GitHub's reference
assemblies provide signatures only, so the shared workflow uses
`test-properties --build-only` and the local run exercises the cases.

## Develop the shared tools

From this directory, development commands such as `game`, `validate` and
`test-runner` use the common checkout you invoke, including local edits.
These examples leave the game closed and Steam subscriptions alone.

```bash
python3 -I Tests/run.py --repo ../rimworld-more-or-less-rebuff validate
python3 -I Tests/run.py --repo ../rimworld-old-wounds workshop status
python3 -I Tests/run.py --repo ../rimworld-same-room-lovin game --plan removal-load
```

For a [Workshop inventory](Tests/Release/RELEASE.md#workshop-inventory),
run the command from this checkout without `--repo`. Sign in to Steam
and close RimWorld for the live list. Use `--offline` to read the local
library's cached subscriptions, which can be stale or cover several accounts.
Save the list outside your checkouts, so a commit can't publish it.

```bash
python3 -I Tests/run.py workshop inventory
python3 -I Tests/run.py workshop inventory --offline > ~/workshop-inventory.tsv
```

Use Python 3.14 or newer and Git. There are no Python packages to install.
Builds need the mod's .NET SDK, game assemblies and any dependencies such as
Harmony. The runner targets the macOS layout of RimWorld 1.7.5031 and later.
Release checks also run the lint commands defined by the mod.

From a **mod root**, use the pinned launcher. The launcher resolves relative
paths such as `--out` and `--work` from the selected mod root. Use `--help`
after a command for its options.

```bash
python3 -I Tests/run.py xml
python3 -I Tests/run.py release check --development --worktree
python3 -I Tests/run.py game --help
```

| Command | What it does |
| --- | --- |
| `fingerprint` | Prints the common commit and checksums for a clean checkout. The [shared workflow](#check-mods-on-github) compares this output with the mod's pin. |
| `pins status`, `pins update` | [Compare and update mod pins](#manage-common-revisions) from this checkout. |
| `validate` | Checks the shared runner command, profile, [expansion configurations](Tests/Release/RELEASE.md#the-settings), shipped files, test mods, recorded versions and release groups. Tries Workshop group edits in memory. |
| `xml [paths...]` | Checks the working tree, including test mods, translations, versions and optional publication metadata. See [XML rules](Tests/Release/XML.md). |
| `vale [paths...]` | Runs the [required prose checks](#check-the-prose) with the mod's Vale settings. Use `--only python` for an informational review. |
| `test-vale` | Tests the mod's rules with the shared fixtures, then runs any additional tests in the mod's `.vale/tests/`. |
| `analyze` | [Review nullable and .NET analyzer warnings](#review-compiler-warnings) in a temporary build. |
| `test-properties` | [Run generated C# cases or replay one](#run-and-replay-property-tests) without starting the game. |
| `workshop inventory [--offline]` | Lists all RimWorld subscriptions, installed versions, UTC update times and SHA-256 hashes as TSV. |
| `workshop status` | Compares installed game and Workshop files with the last successful test record. Reports missing items, changes and duplicate package IDs. |
| `game --plan [scenarios...]` | Shows launch order, prerequisites, DLCs and active mods. Use `--plan-json` for the process count and scenario pairs. |
| `game [scenarios...]` | Builds, stages and launches the game. Eligible pairs share a process by default (`--batch`). Use `--standalone` for a fresh process per scenario or `--limit N` to cap starts, including fallbacks. Use `--config` to select configurations and `--with-mod` to add folders in load order. See [runner inputs and safety](Tests/InGame/README.md). |
| `test-runner [--group NAME \| --all]` | Rehearses packaging and tests with real builds and a stand-in for the game. Allows a draft changelog [between releases](Tests/Release/RELEASE.md#between-releases). Close RimWorld first. Defaults to the first group. |
| `test-deploy` | Tests the shared command's target and the mod's direct build option, if enabled, on temporary copies. Runs both at the same time. |
| `deploy [--mods DIR] [--name NAME]` | Builds Release and mirrors the mod into a single folder under `Mods`. Defaults to the installed game and the mod's package name. |
| `release check` | Checks HEAD in a disposable clone. Use `--commit REV` for another commit or `--worktree` for a snapshot. |
| `release check --development` | [Check work between releases](Tests/Release/RELEASE.md#between-releases) with the same source options. Allows a draft changelog entry and a tag on an earlier commit. |
| `release qualify --out DIR` | Rebuilds and compares the DLL, creates and extracts a deterministic ZIP, then runs the configured groups against the extracted package. The shared runner batches eligible pairs by default. Use `--standalone` for separate processes, or `--only GROUP` and `--config NAME` to run part of the tests again. |
| `release verify --report FILE [--staging DIR]` | Compares a qualified report, annotated tag, source, download and optional upload folder. Repeat `--report` and add `--explained FILE` to accept [several reports](Tests/Release/RELEASE.md#several-reports) whose failures have written causes. Publishing stays manual. |

**Deploy mirrors files.** It removes stale files and folders in the selected
destination, including those whose names changed only in their capitals.
It can copy a Workshop ID back into the mod when the destination has one.
It refuses a destination that holds a Git checkout or links, overlaps the
source or contains files from another mod. Both entry points check that
the Release build writes the expected DLL before copying anything.
Use `test-deploy` for a rehearsal.

**Steam subscriptions are shared across projects.** The [Workshop commands](Tests/Release/RELEASE.md#workshoppy)
`add` and `remove` edit the selected mod's release groups and can change
subscriptions. Their checks cover that mod's input files only. Use
`remove ITEM --keep-subscribed` when another project needs the item.
`subscribe` and `unsubscribe` change subscriptions directly.

## Adopt the framework in one mod

1. Create `Tests/Release/release.toml` from the [sample settings](Tests/Release/RELEASE.md#the-settings).
   Describe the mod's files, build, scenarios, configurations, allowed skips
   and groups. Use the following command in `[tests]` for the shared runner.

   ```toml
   runner = ["{python}", "-I", "{common}/run.py", "game"]
   ```

2. Add a [local profile](Tests/InGame/README.md#profile) at
   `Tests/InGame/runner.toml`. Keep the harnesses, test mods, translations,
   assets, tested versions and any custom hooks in the mod. Put mod-specific
   Python tests in `Tests/Runner/`. The following repositories show how to
   use the shared runner with different kinds of tests.

   | Mod | Local inputs |
   | --- | --- |
   | [More or Less Rebuff](https://github.com/githubcreaker/rimworld-more-or-less-rebuff/tree/master/Tests/InGame) | Add-on order, screenshots and language changes |
   | [Same Room Lovin'](https://github.com/githubcreaker/rimworld-same-room-lovin/tree/main/Tests/InGame) | Scenario-specific Workshop mods and expected log errors |
   | [Old Wounds](https://github.com/githubcreaker/rimworld-old-wounds/tree/main/Tests/InGame) | Save and removal tests, coverage, previews and reporting |

3. Copy the [workflow template](Tests/CI/xml.yml) to
   `.github/workflows/xml.yml`. It calls the [shared workflow](#check-mods-on-github).
   Add jobs of your own beside the `mod` job. The next step replaces the
   zeros with the pinned commit.

4. Review the common commit and push it before pinning it. With the common
   checkout beside your mod, run these commands from the mod root.

   ```bash
   python3 -I ../rimworld-common/Tests/run.py pins update --repo . --bootstrap
   python3 -I Tests/run.py validate
   python3 -I Tests/run.py release check --worktree
   python3 -I -m unittest discover -s Tests/Runner
   python3 -I Tests/run.py test-deploy
   python3 -I Tests/run.py test-runner --all
   ```

5. Review the changes and commit the launcher, pin, settings, profile,
   supporting files, tests and workflow together.

The selected mod commit chooses its release runner. The shared `release`
command can check an unpinned source for development, but a missing pin
prevents publishing. A mismatched pin fails the check. See the
[release reference](Tests/Release/RELEASE.md) for evidence and publishing.

## Deploy from a build

`python3 -I Tests/run.py deploy` builds the mod with deployment disabled
and calls [RimWorld.targets](Tests/Deploy/RimWorld.targets) once. To use
the same target directly from an IDE or `dotnet build`, keep a copy of
that file at `Tests/Deploy/RimWorld.targets` in the mod. This works offline
with just the usual build dependencies. The mod's `validate` and
`test-deploy` commands check the import and compare the copy with the
shared file. Make changes here and distribute them with `pins update`.

For a project under `Source/Example/`, add the following inside `Project`.
Use the package name, mod folder and DLL from `release.toml`. Keep the
expected DLL path independent of the build's output settings.

```xml
<PropertyGroup Condition="'$(DeployToRimWorld)' == 'true'">
  <RimWorldModFolderName Condition="'$(RimWorldModFolderName)' == ''">Example</RimWorldModFolderName>
  <RWSource>../../Example Mod</RWSource>
  <RWDll>1.7/Assemblies/Example.dll</RWDll>
</PropertyGroup>
<Import Project="../../Tests/Deploy/RimWorld.targets" Condition="'$(DeployToRimWorld)' == 'true'" />
```

Use `dotnet build Source/Example -c Release -p:DeployToRimWorld=true` or
set the same property on the IDE's Release build. The target finds
`Mods` from the project's `RimWorldInstallDir`. Set `RimWorldModsDir` to
choose a different location and `RimWorldModFolderName` to rename the
copy. Deployment runs after `Build` by default. If a later target copies
XML into the mod, set `RimWorldDeployAfter` to that target's name.
Ordinary builds and IDE design-time builds leave `Mods` alone.

Both deployment paths reject links in the source mod and the deployed
copy. On macOS and Linux they lock the same `Mods` directory as the game
runner. Wait for a running test or another deploy to finish before trying
again. If an interrupted test left a recovery folder, let the
[game runner restore the installation](Tests/InGame/README.md#files-and-recovery)
before deploying.

## Test the framework

GitHub Actions runs all jobs on Ubuntu. It runs the shared suite and
generates the revision fingerprint with both Python 3.14 and the latest
stable Python 3 release (`3.x`). The tests use temporary repositories,
a simulated Steam client and stand-in processes for timeouts, wrong mods,
exit failures and crash recovery.

On macOS, run `python3 -m unittest discover -s Tests` from this checkout
to check native file locking and process handling. To match both CI jobs,
run the suite with `python3.14` and the latest stable Python 3. With
RimWorld and .NET installed, the suite also builds the shared
[language checks](Tests/InGame/README.md#languages) and tries them on the
game's own classes, without starting the game. It compares the
[XML check's lists of names](Tests/Release/XML.md#translations) with the
installed game too. Without them, it skips those tests.

For local integration coverage on macOS, run `validate`, `test-properties`,
`test-deploy` and `test-runner --all` against each mod. Close RimWorld first. The stand-in
needs the installed game assemblies and Workshop items. It uses the
mod's own profile and runner command in a disposable snapshot. It omits
the pin so the rehearsal can exercise unpublished changes. The changelog
and Git tags follow the same rules as `release check --development`.
Generated logs let the rehearsal check staging, log parsing and restoration.
A real game run exercises the C# assertions inside RimWorld.

Run performance benchmarks only on explicit request. They are separate
from automated testing and never gate a release.

### Check the prose

Install Vale 3.34.0 or later (`brew install vale` on macOS). GitHub Actions
uses Vale 3.34.0. The wrapper passes `--no-skip` so a missing rule or
an invalid setting fails the check. For XML, install `xsltproc` on Linux.
macOS includes it. The rules use Vale's built-in dictionary and need no
`vale sync`.

From a mod checkout, run the following commands.

```bash
python3 -I Tests/run.py vale
python3 -I Tests/run.py vale --only python
python3 -I Tests/run.py test-vale
```

The [wrapper](Tests/Release/prose.py) and [regression tests](.vale/tests)
are shared. Each mod keeps its own `.vale.ini`, styles, vocabulary and
`.vale/prose.xsl` for XML. The style and vocabulary share a name. The
tests check American spelling, straight quotes and the apostrophe in
`lovin'`. They also check that findings point to the original lines and
columns and that translations outside English are left alone.

The default mod command checks Markdown, English XML prose, C# comments
and straight quotes. The mod's `python3 -I .vale/lint.py` calls the same
command. The release checker runs the required checks directly from its
verified tools. A warning with a file location also fails a release check.

In either checkout, omit file names to check tracked files and new files
that Git includes, except the Vale test fixtures. To check specific files,
append paths relative to the folder you run the command from.

In `rimworld-common` itself, `python3 -I .vale/lint.py` runs both checks.

- `--only required` checks Markdown for spelling, repeated words, capitalization
  of project terms and American English. It also checks every UTF-8 text file
  for straight quotes and apostrophes, including code and string literals.
- `--only python` checks comments and docstrings with the Markdown rules.
  These findings are informational. The wrapper uses Python's parser and
  tokenizer to identify the prose and reports locations in the original files.

Use backticks around code names in prose. Add new project terms to the
[vocabulary](.vale/styles/config/vocabularies/RimWorldCommon/accept.txt).
Run `python3 -I -m unittest discover -s .vale/tests` to test the rules and
wrapper. GitHub Actions runs these tests and both checks separately.

### Branch coverage

Run `uv run --python 3.14 scripts/branch_coverage.py` from this checkout. The
script runs the same unit suite with coverage.py and writes a Markdown summary,
`coverage.json` and an interactive `index.html` under `coverage-report/`. Open
the HTML report and select a file to see which paths the tests missed.

GitHub Actions runs this separately on Ubuntu. The job summary shows branch
and line coverage separately. The `branch-coverage` artifact contains the
full report. There is no minimum score, and the job is informational.

The report covers Python in `Tests/`, excluding unit tests and the stand-in
game. It counts subprocesses and maps the CLI tests' temporary tool copies
back to their sources. The release tests use detached copies of the
current tools. For fixtures that can replace the game runner, the tests
verify the pin and compare the tools in `Tests/Release/` with this checkout.
Coverage counts only the matching release modules from those copies.
Older revisions and replacement runners stay out of the report.

Each mod owns its hooks and their tests. Mod-local tests, integration runs
and real game sessions do not contribute to the shared coverage numbers.
