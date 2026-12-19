# RimWorld common tests

One checkout supplies the deploy target, XML and release checks, Steam Workshop
client and game runner. Each mod owns its build, the files it ships, its test
matrix, the C# harness and fixtures, and the expectations for each scenario.
Fix the shared code here once. A mod can adopt a reviewed revision on its own
release schedule.

## Start from a mod checkout

With Git and Python 3.11 or newer, run these commands from a mod that has
the shared launcher. Both leave RimWorld closed.

```bash
python3 Tests/run.py validate
python3 Tests/run.py xml
```

Each mod pins a common commit and checksums in `Tests/Release/common.sha256`.
On first use, the launcher gets that commit from `../rimworld-common` if
available, or from [GitHub](https://github.com/githubcreaker/rimworld-common).
It verifies the pin before adding the checkout to the shared
[cache](Tests/Release/RELEASE.md#check). Subsequent runs can use the cache
offline. Each run uses a clean temporary clone, leaving the cache and any
local edits alone. A missing or invalid pin stops the launcher.

To try unpublished changes, clone `rimworld-common` beside the mod checkouts
and use `python3 Tests/run.py --dev validate`. The `--dev` flag goes before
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
changes to examples, tests or workflows. Review those changes separately.

Push the reviewed common commit before adopting it in a mod. Updates require
a clean shared `Tests/` tree. Use `--repo PATH` for one mod or repeat it for
several. `--all` updates adjacent mod repositories that already have a pin.
Use `--dry-run` to preview the selection. The command checks every selected
pin against local Git history before writing any changes. It preserves
unrelated edits and leaves staging, commits and pushes to you.

Add `--bootstrap` to install the [launcher](Tests/Release/bootstrap.py) or
refresh an unchanged copy from the previously pinned revision. Custom
launchers are left alone and block the requested refresh. Without this
option, updates only change `Tests/Release/common.sha256`.

## Try it with the existing mods

From this directory, development commands such as `game`, `validate` and
`test-runner` use the common checkout you invoke, including local edits.
These examples leave the game closed and Steam subscriptions alone.

```bash
python3 -I Tests/run.py --repo ../rimworld-more-or-less-rebuff validate
python3 -I Tests/run.py --repo ../rimworld-old-wounds workshop status
python3 -I Tests/run.py --repo ../rimworld-same-room-lovin game --plan removal-load
```

Use Python 3.11 or newer and Git. There are no Python packages to install.
Builds need the mod's .NET SDK, game assemblies and any dependencies such as
Harmony. The runner targets the macOS layout of RimWorld 1.7.5031 and later.
Release checks also run the lint commands defined by the mod.

From a **mod root**, omit `--repo`. Relative arguments, including `--out` and
`--work`, are resolved from the selected mod root. Use `--help` after a command
for its options.

```bash
python3 -I ../rimworld-common/Tests/run.py xml
python3 -I ../rimworld-common/Tests/run.py release check --worktree
python3 -I ../rimworld-common/Tests/run.py game --help
```

| Command | What it does |
| --- | --- |
| `fingerprint` | Prints the common commit and checksums for a clean checkout. The mod's XML workflow compares this output with its pin. |
| `pins status`, `pins update` | [Compare and update mod pins](#manage-common-revisions) from this checkout. |
| `validate` | Cross-checks the runner profile, shipped files, test mods, recorded versions and release groups. Tries Workshop group edits in memory. |
| `xml [paths...]` | Checks the working tree, including test mods, translations and version consistency. See [XML rules](Tests/Release/XML.md). |
| `workshop status` | Compares installed game and Workshop files with the last successful test record. Reports missing items, changes and duplicate package IDs. |
| `game --plan [scenarios...]` | Shows launch order, prerequisites, DLCs and active mods. |
| `game [scenarios...]` | Builds, stages and launches the game. Use `--config` to select configurations and `--with-mod` to add folders in load order. See [runner inputs and safety](Tests/InGame/README.md). |
| `test-runner [--group NAME \| --all]` | Exercises packaging and the runner with real builds and a stand-in for the game. Defaults to the first group. |
| `test-deploy` | Runs the shared MSBuild deployment tests on temporary copies. |
| `deploy [--mods DIR] [--name NAME]` | Builds Release and mirrors the mod into a single folder under `Mods`. Defaults to the installed game and the mod's package name. |
| `release check` | Checks HEAD in a disposable clone. Use `--commit REV` for another commit or `--worktree` for a snapshot. |
| `release qualify --out DIR` | Rebuilds and compares the DLL, creates and extracts a deterministic ZIP, then runs the configured groups against the extracted package. |
| `release verify --report FILE [--staging DIR]` | Compares a qualified report, annotated tag, source, download and optional upload folder. Publishing stays manual. |

**Deploy mirrors files.** It removes stale files in the selected destination.
It can copy a Workshop ID back into the mod when the destination has one.
Use `test-deploy` for a rehearsal. The shared command imports
[RimWorld.targets](Tests/Deploy/RimWorld.targets) for its own MSBuild invocation.
Existing IDE builds and deploy targets keep their current behavior.

**Steam subscriptions are shared across projects.** The [Workshop commands](Tests/Release/RELEASE.md#workshoppy)
`add` and `remove` edit the selected mod's release groups and can change
subscriptions. Their checks cover that mod's input files only. Use
`remove ITEM --keep-subscribed` when another project needs the item.
`subscribe` and `unsubscribe` change subscriptions directly.

## Adopt the framework in one mod

1. Keep `Tests/Release/release.toml`. It already defines the package, build,
   scenarios, configurations, allowed skips and groups. Keep the harnesses,
   test mods, translations, assets, tested versions and project-specific
   lint or image tools in the mod.

2. Put the files listed below in that mod's `Tests/InGame/`. Until a profile
   exists there, the shared commands can try the matching example by package
   name. Once the release runner uses `{common}`, the local profile is required.

   | Mod | Files from its example |
   | --- | --- |
   | [More or Less Rebuff](Examples/MoreOrLessRebuff/) | `runner.toml` |
   | [Old Wounds](Examples/OldWounds/) | `runner.toml`, `hooks.py`, `report.sh` |
   | [Same Room Lovin'](Examples/SameRoomLovin-Continued/) | `runner.toml`, `hooks.py`, `diagnostics.xml` |

3. Switch release callers and the `runner` line in `[tests]` together.
   Update scripts, CI and instructions to use
   `python3 -I Tests/run.py release` with the launcher installed in step 4
   for `check`, `qualify` and `verify`. The vendored `release.py` scripts expand only
   `{python}` and would pass a literal `{common}/run.py` to Python.

   ```toml
   runner = ["{python}", "-I", "{common}/run.py", "game"]
   ```

   Update repository tests in the same change. Old Wounds checks the last
   runner argument as a file. It now names the `game` subcommand. Use
   `validate` to check the dispatcher, profile, skip rules and in-memory
   Workshop edits. Port remaining checks that read `run.sh` before removal.

4. Review the shared commit and record its ID and checksums in the mod.
   Run these commands from the mod root. XML CI can adopt this step
   independently of switching the game runner. If the mod already uses the
   launcher, workflow and intended pin, start with `validate`.

   ```bash
   python3 -I ../rimworld-common/Tests/run.py pins update --repo . --bootstrap
   mkdir -p .github/workflows
   cp ../rimworld-common/Tests/CI/xml.yml .github/workflows/xml.yml
   python3 -I Tests/run.py validate
   python3 -I Tests/run.py release check --worktree
   python3 -I Tests/run.py test-deploy
   python3 -I Tests/run.py test-runner --all
   ```

5. Compare a real game run with the mod's existing runner. Update its
   documentation, repository tests, scripts and CI callers before retiring
   vendored tools. Keep mod-specific assertions. Commit `Tests/run.py`, the
   profile, supporting files, runner setting and checksum file together when ready.

The checkout used for `release qualify` runs the **selected commit's** runner.
An unchanged mod still invokes its original shell script. `test-runner`
rehearses the switch in a temporary snapshot. When invoked directly from the
common checkout, `release` allows a missing pin with a warning and blocks
release eligibility. A mismatch fails the release check. To update,
review the common revision, regenerate the pin
and inspect the diff. The [XML workflow](Tests/CI/xml.yml) reads that commit,
checks out the shared repository beside the mod, compares the entire pin,
then runs the shared XML tests and checker. Push the common commit before
using it in a mod's CI.

See the [release reference](Tests/Release/RELEASE.md) for the full settings,
evidence format and publishing steps. A new mod can start with its
[sample configuration](Tests/Release/RELEASE.md#the-settings) and the
[minimal runner profile](Tests/InGame/README.md#profile).

## Test the framework

From this checkout run `python3 -m unittest discover -s Tests`. These tests use
temporary repositories, a simulated Steam client and stand-in processes
for timeouts, wrong mods, exit failures and crash recovery. Run
`validate`, `test-deploy` and `test-runner --all` against each mod for integration
coverage. The last command needs the installed game assemblies and Workshop
items. It checks the runner's staging, log parsing and restoration with generated
logs. Only a real game run exercises the C# assertions inside RimWorld.

### Check the prose

These checks cover `rimworld-common` itself. Each mod maintains its own Vale
configuration, vocabulary and checks for Markdown, XML and C# comments.
The shared release checker runs the lint commands defined in each mod's
`release.toml`.

Install Vale (`brew install vale` on macOS). GitHub Actions uses Vale 3.32.0.
The rules live in [`.vale/styles`](.vale/styles) and use Vale's built-in
dictionary. No packages or language grammars need to be downloaded.

Run `python3 -I .vale/lint.py` from the repository root. With no file names,
it checks tracked files and new files that Git includes, except the Vale test
fixtures. To check specific files, append their paths to the command.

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

Run `uv run --python 3.12 scripts/branch_coverage.py` from this checkout. The
script runs the same unit suite with coverage.py and writes a Markdown summary,
`coverage.json` and an interactive `index.html` under `coverage-report/`. Open
the HTML report and select a file to see which paths the tests missed.

GitHub Actions runs this separately on Ubuntu. The job summary shows branch
and line coverage separately. The `branch-coverage` artifact contains the
full report. There is no minimum score, and the job is informational.

The report covers Python in `Tests/` and the example hooks, excluding the
unit tests and stand-in game. It counts subprocesses and maps the CLI tests'
temporary tool copies back to their sources. The launcher's detached clones
are excluded because they can run older revisions. Separate mod integration
runs and real game sessions do not contribute to these numbers.
