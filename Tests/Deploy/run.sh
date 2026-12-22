#!/usr/bin/env bash
# Tests the shared RimWorldCommonDeploy target, which mirrors the mod into a folder in RimWorld's Mods folder and deletes
# anything else in that folder. It checks that a deploy copies exactly the mod's files and leaves the rest of Mods alone,
# and that it stops, having changed nothing, when the folder isn't the mod's own, holds a Git checkout, is a link or
# holds one, or reaches the mod folder through a link in a parent folder, or when the build writes the DLL elsewhere.
# Each case runs only the deploy target, on a copy of the project file and the mod folder, into a throwaway Mods folder.
# So it touches neither this repository nor the game, needs only the .NET 10 SDK, and takes under a minute. It prints
# PASSED or FAILED for each case, with the build's output for a failure, and exits 1 if any failed.
#   python3 ../rimworld-common/Tests/run.py test-deploy
set -euo pipefail

ROOT=$PWD
folder=$1 package=$2 project=$3 dll=$4 targets=$5
# The projects keep their file in Source/<name>. Compute paths for deeper trees as well.
up=$(python3 -c 'import os,sys; print(os.path.relpath(".", os.path.dirname(sys.argv[1])))' "$project")
assemblies=$(dirname "$dll")
other_case="$(dirname "$assemblies")/assemblies"
project_dir=$(dirname "$project")
# The mod folder can be in another, as mods/MyMod.
mod_name=$(basename "$folder")
parent=$(dirname "$folder")
WORK=$(mktemp -d "${TMPDIR:-/tmp}/rimworld-deploy-tests.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

command -v dotnet >/dev/null || { echo "dotnet wasn't found; install the .NET 10 SDK." >&2; exit 2; }

# A fresh area for a case: copies of the project file and the mod folder, laid out as here, and a Mods folder that
# holds another mod, a folder of other files and a loose file. Sets area, mods and copy, the default deploy folder.
setup() {
  local dir file
  area="$WORK/$1"
  mods="$area/Mods"
  copy="$mods/$package"
  mkdir -p "$area/repo/$project_dir" "$mods/Other/About"
  cp "$ROOT/$project" "$area/repo/$project"
  # MSBuild searches the project's ancestors for each file independently.
  dir=$project_dir
  while :; do
    for file in Directory.Build.props Directory.Build.targets; do
      if [ -f "$ROOT/$dir/$file" ]; then
        cp "$ROOT/$dir/$file" "$area/repo/$dir/$file"
      fi
    done
    [ "$dir" != . ] || break
    dir=$(dirname "$dir")
  done
  mkdir -p "$area/repo/$folder"
  cp -R "$ROOT/$folder/." "$area/repo/$folder/"
  # The deploy leaves .DS_Store out, so the mod folder always has one here, as a clean clone has none.
  echo finder >"$area/repo/$folder/.DS_Store"
  rm -f "$area/repo/$folder/About/PublishedFileId.txt"
  printf '<ModMetaData>\n  <packageId>someone.othermod</packageId>\n</ModMetaData>\n' >"$mods/Other/About/About.xml"
  echo other >"$mods/Other/notes.txt"
  echo loose >"$mods/loose.txt"
  mkdir -p "$mods/Loose"
  echo mine >"$mods/Loose/file.txt"
  echo outside >"$area/outside.txt"
}

# Runs the deploy target alone, so nothing is compiled, with the given arguments, its output in $WORK/<case>.log. The
# install folder doesn't exist, so that a case without RWModsDir can't reach the real Mods folder.
deploy() {
  dotnet msbuild "$area/repo/$project" "-p:CustomAfterMicrosoftCommonTargets=$targets" \
    "-p:RWSource=$area/repo/$folder" "-p:RWDll=$dll" "-p:RWFolderName=$package" -nologo -nodeReuse:false -verbosity:minimal -t:RimWorldCommonDeploy \
    -p:Configuration=Release -p:DeployToRimWorld=false -p:RWInstallDir="$area/no-rimworld/" "$@" \
    >>"$area.log" 2>&1
}

# Every path in the area and each file's checksum, but for the copied project's own folder (where MSBuild may write)
# and the path given, relative to the area, such as ./Mods/$package.
snapshot() {
  local except=${1:-./repo/Source}
  (
    cd "$area"
    find . \( -path ./repo/Source -o -path "$except" \) -prune -o -print | LC_ALL=C sort
    find . \( -path ./repo/Source -o -path "$except" \) -prune -o -type f -exec shasum {} + | LC_ALL=C sort
  )
}

# Whether the folder given holds exactly the mod's files, with the same contents, and no .DS_Store.
is_mirror() {
  diff -r -x .DS_Store "$area/repo/$folder" "$1" >/dev/null && [ -z "$(find "$1" -name .DS_Store)" ]
}

problems=()
cases=0
failed=0

finish() {
  cases=$((cases + 1))
  if [ ${#problems[@]} -eq 0 ]; then
    echo "PASSED $1"
  else
    failed=$((failed + 1))
    local reasons
    reasons=$(printf '%s; ' "${problems[@]}")
    echo "FAILED $1: ${reasons%; }"
    sed 's/^/    /' "$area.log"
  fi
  problems=()
}

# A deploy that should stop with an error containing the text given, having changed nothing anywhere in the area. Give
# its paths relative to the copied project's folder, as $area changes only once the case has started: $up/.. is the
# area, $up/../Mods its Mods folder, $up the copied repository and $up/$folder the copied mod folder.
refused() {
  refused_after : "$@"
}

# As refused, but runs the command given first, once the case's area is set up, to prepare it.
refused_after() {
  local prepare=$1 name=$2 expected=$3
  shift 3
  setup "$name"
  "$prepare" || problems+=("the case couldn't be prepared")
  local before
  before=$(snapshot)
  if deploy "$@"; then
    problems+=("the deploy went ahead")
  fi
  grep -qF -- "$expected" "$area.log" || problems+=("its error doesn't say \"$expected\"")
  [ "$(snapshot)" = "$before" ] || problems+=("files changed")
  finish "$name"
}

# The default folder: a new copy of exactly the mod's files, and nothing else in the area changed.
setup new-copy
before=$(snapshot "./Mods/$package")
deploy -p:RWModsDir="$mods" || problems+=("the deploy failed")
is_mirror "$copy" || problems+=("the copy isn't exactly the mod's files")
[ "$(snapshot "./Mods/$package")" = "$before" ] || problems+=("files outside the copy changed")
finish new-copy

# The default Mods folder, with no RWModsDir: found from the install folder, as RimWorld.app/Mods on macOS, where
# RimWorld 1.7.5031 and later look for local mods, and as Mods elsewhere. On macOS a Mods folder beside RimWorld.app,
# which the game no longer reads, is left alone.
setup default-mods-folder
install="$area/install"
if [ "$(uname)" = Darwin ]; then
  default_mods="$install/RimWorld.app/Mods"
  mkdir -p "$install/Mods"
else
  default_mods="$install/Mods"
fi
mkdir -p "$default_mods"
before=$(snapshot "./${default_mods#"$area"/}/$package")
dotnet msbuild "$area/repo/$project" "-p:CustomAfterMicrosoftCommonTargets=$targets" \
    "-p:RWSource=$area/repo/$folder" "-p:RWDll=$dll" "-p:RWFolderName=$package" -nologo -nodeReuse:false -verbosity:minimal -t:RimWorldCommonDeploy \
  -p:Configuration=Release -p:DeployToRimWorld=false -p:RWInstallDir="$install/" >>"$area.log" 2>&1 ||
  problems+=("the deploy failed")
is_mirror "$default_mods/$package" || problems+=("no copy of exactly the mod's files in ${default_mods#"$area"/}")
[ "$(snapshot "./${default_mods#"$area"/}/$package")" = "$before" ] || problems+=("files outside the copy changed")
finish default-mods-folder

# Another folder name, with spaces and parentheses, and a Mods folder given relative to the project's folder. A second
# deploy deletes what was added to the copy and restores what was changed.
setup update-copy
copy="$mods/$mod_name (Copy)"
deploy "-p:RWModsDir=$up/../Mods" "-p:RWFolderName=$mod_name (Copy)" ||
  problems+=("the first deploy failed")
if [ -d "$copy" ]; then
  echo stale >"$copy/stale.txt"
  echo stale >"$copy/About/Old.xml"
  echo finder >"$copy/.DS_Store"
  echo '<!-- changed -->' >>"$copy/About/About.xml"
  before=$(snapshot "./Mods/$mod_name (Copy)")
  deploy "-p:RWModsDir=$up/../Mods" "-p:RWFolderName=$mod_name (Copy)" ||
    problems+=("the second deploy failed")
  is_mirror "$copy" || problems+=("the copy isn't exactly the mod's files")
  [ "$(snapshot "./Mods/$mod_name (Copy)")" = "$before" ] || problems+=("files outside the copy changed")
else
  problems+=("no copy was made")
fi
finish update-copy

# A folder and a file whose names change only in their capitals, and a folder taken away. macOS keeps the old name of
# what is copied over, and the check of the copy compares capitals.
setup renamed-in-case
mkdir -p "$area/repo/$folder/Extra/Inner" "$area/repo/$folder/Gone/Inner"
echo inner >"$area/repo/$folder/Extra/Inner/Kept.txt"
echo file >"$area/repo/$folder/Extra/File.txt"
echo gone >"$area/repo/$folder/Gone/Inner/old.txt"
deploy -p:RWModsDir="$mods" || problems+=("the first deploy failed")
is_mirror "$copy" || problems+=("the first copy isn't exactly the mod's files")
mv "$area/repo/$folder/Extra" "$area/repo/$folder/renaming"
mv "$area/repo/$folder/renaming" "$area/repo/$folder/extra"
mv "$area/repo/$folder/extra/File.txt" "$area/repo/$folder/extra/renaming"
mv "$area/repo/$folder/extra/renaming" "$area/repo/$folder/extra/file.txt"
rm -r "$area/repo/$folder/Gone"
deploy -p:RWModsDir="$mods" || problems+=("the second deploy failed")
is_mirror "$copy" || problems+=("the copy isn't exactly the mod's files")
# Then a file alone.
mv "$area/repo/$folder/extra/file.txt" "$area/repo/$folder/extra/renaming"
mv "$area/repo/$folder/extra/renaming" "$area/repo/$folder/extra/FILE.txt"
deploy -p:RWModsDir="$mods" || problems+=("the third deploy failed")
is_mirror "$copy" || problems+=("the copy isn't exactly the mod's files after a file's name changed")
finish renamed-in-case

# An existing folder that is empty but for .DS_Store is taken, and its .DS_Store deleted.
setup empty-folder
mkdir -p "$copy"
echo finder >"$copy/.DS_Store"
deploy -p:RWModsDir="$mods" || problems+=("the deploy failed")
is_mirror "$copy" || problems+=("the copy isn't exactly the mod's files")
finish empty-folder

# The Workshop ID RimWorld writes into the copy after an upload is copied back into the mod folder.
setup workshop-id
deploy -p:RWModsDir="$mods" || problems+=("the first deploy failed")
mkdir -p "$copy/About"
echo 1234567890 >"$copy/About/PublishedFileId.txt"
deploy -p:RWModsDir="$mods" || problems+=("the second deploy failed")
[ "$(cat "$area/repo/$folder/About/PublishedFileId.txt" 2>/dev/null)" = 1234567890 ] ||
  problems+=("the ID wasn't copied back")
grep -qF "Copied About/PublishedFileId.txt back" "$area.log" || problems+=("no warning said so")
is_mirror "$copy" || problems+=("the copy isn't exactly the mod's files")
finish workshop-id

# A deploy copies every file, even one whose size and time are the same as the mod folder's, as a DLL of other bytes
# can be.
setup same-size-and-time
deploy -p:RWModsDir="$mods" || problems+=("the first deploy failed")
if [ -f "$copy/$dll" ]; then
  head -c "$(wc -c <"$area/repo/$folder/$dll")" /dev/zero >"$copy/$dll"
  touch -r "$area/repo/$folder/$dll" "$copy/$dll"
  deploy -p:RWModsDir="$mods" || problems+=("the second deploy failed")
  is_mirror "$copy" || problems+=("the copy's DLL wasn't replaced")
else
  problems+=("no copy was made")
fi
finish same-size-and-time

# A Mods folder reached through a link, as when the game's folder is a link to another drive: the copy goes through it.
setup mods-through-link
ln -s Mods "$area/ModsLink"
deploy -p:RWModsDir="$area/ModsLink" || problems+=("the deploy failed")
is_mirror "$copy" || problems+=("the copy isn't exactly the mod's files")
finish mods-through-link

# The other way round: a Mods folder through a link up from a link, Up, which links to Down/.., with Down a link to
# Mods/Loose, so Up is Mods. Read as text, Down/.. would be the folder that holds the repository, so a copy named after
# the repository would seem to overlap it.
setup mods-up-from-link
ln -s Mods/Loose "$area/Down"
ln -s Down/.. "$area/Up"
copy="$mods/repo"
deploy -p:RWModsDir="$area/Up" -p:RWFolderName=repo || problems+=("the deploy failed")
is_mirror "$copy" || problems+=("the copy isn't exactly the mod's files")
finish mods-up-from-link

# An output folder given on the command line (dotnet build -o sets OutputPath) sends the new DLL elsewhere, and the
# deploy would copy the mod folder's, which may be older. Naming the mod folder's own Assemblies folder, exactly, still
# deploys.
elsewhere="not to the mod folder's"
refused output-path-elsewhere "$elsewhere" "-p:RWModsDir=$up/../Mods" "-p:OutputPath=$up/../Elsewhere/"
refused out-dir-elsewhere "$elsewhere" "-p:RWModsDir=$up/../Mods" "-p:OutDir=$up/../Elsewhere/"
# Another assembly name writes a DLL of that name beside the mod's, and the deploy would copy both. An output folder
# whose name differs only in case is another folder on a case-sensitive drive.
refused assembly-name "$elsewhere" "-p:RWModsDir=$up/../Mods" -p:AssemblyName=Alternate
refused output-path-other-case "$elsewhere" "-p:RWModsDir=$up/../Mods" "-p:OutputPath=$up/$folder/$other_case/"
setup output-path-mod-folder
deploy -p:RWModsDir="$mods" "-p:OutputPath=$up/$folder/$assemblies/" || problems+=("the deploy failed")
is_mirror "$copy" || problems+=("the copy isn't exactly the mod's files")
finish output-path-mod-folder

# Folder names that would put the copy somewhere other than its own folder directly in Mods.
not_a_name="isn't a single folder name"
refused name-empty "$not_a_name" "-p:RWModsDir=$up/../Mods" -p:RWFolderName=
refused name-dot "$not_a_name" "-p:RWModsDir=$up/../Mods" -p:RWFolderName=.
refused name-dot-dot "$not_a_name" "-p:RWModsDir=$up/../Mods" -p:RWFolderName=..
refused name-up "$not_a_name" "-p:RWModsDir=$up/../Mods" -p:RWFolderName=../Outside
refused name-subfolder "$not_a_name" "-p:RWModsDir=$up/../Mods" -p:RWFolderName=Other/Sub
refused name-absolute "$not_a_name" "-p:RWModsDir=$up/../Mods" "-p:RWFolderName=$WORK/Outside"
refused name-trailing-dot "$not_a_name" "-p:RWModsDir=$up/../Mods" -p:RWFolderName=Copy.

# Folders that aren't the mod's own: another mod's, one of other files, and folders overlapping the mod folder.
not_ours="isn't a copy of this mod"
refused other-mod "$not_ours" "-p:RWModsDir=$up/../Mods" -p:RWFolderName=Other
refused other-files "$not_ours" "-p:RWModsDir=$up/../Mods" -p:RWFolderName=Loose
overlaps="overlaps the mod folder"
refused mod-folder-itself "$overlaps" "-p:RWModsDir=$up/$parent" "-p:RWFolderName=$mod_name"
refused inside-mod-folder "$overlaps" "-p:RWModsDir=$up/$folder" -p:RWFolderName=Copy
refused around-mod-folder "$overlaps" "-p:RWModsDir=$up/.." -p:RWFolderName=repo

# Links, through which the copy and the mirror would reach files elsewhere: in a copy that an earlier deploy made, to
# another mod's folder, to a file of it and to nothing; and the copy's folder itself a link to the mod folder, to another
# mod and to nothing, or a file. Each prepares the area that refused_after just set up, so it may use its paths.
# shellcheck disable=SC2329
first_deploy() { deploy -p:RWModsDir="$mods" || problems+=("the first deploy failed"); }
# shellcheck disable=SC2329
link_folder_inside() { first_deploy && ln -s ../Other "$copy/LinkedFiles"; }
# shellcheck disable=SC2329
link_file_inside() { first_deploy && ln -s ../../Other/notes.txt "$copy/About/notes.txt"; }
# shellcheck disable=SC2329
link_nowhere_inside() { first_deploy && ln -s ../Nowhere "$copy/About/Gone"; }
# shellcheck disable=SC2329
copy_links_to_mod_folder() { ln -s "../repo/$folder" "$copy"; }
# shellcheck disable=SC2329
copy_links_to_other() { ln -s Other "$copy"; }
# shellcheck disable=SC2329
copy_links_nowhere() { ln -s Nowhere "$copy"; }
# shellcheck disable=SC2329
copy_is_file() { echo file >"$copy"; }
# A clone of this mod in Mods, and a linked worktree or submodule, whose `.git` is a file.
# shellcheck disable=SC2329
git_clone_there() { first_deploy && mkdir "$copy/.git" && echo mine >"$copy/.git/HEAD" && echo mine >"$copy/notes.txt"; }
# shellcheck disable=SC2329
git_file_inside() { first_deploy && mkdir "$copy/Source" && echo "gitdir: elsewhere" >"$copy/Source/.git"; }
checkout="holds a Git checkout"
refused_after git_clone_there git-clone "$checkout" "-p:RWModsDir=$up/../Mods"
refused_after git_file_inside git-file-inside "$checkout" "-p:RWModsDir=$up/../Mods"
links="holds links"
refused_after link_folder_inside link-to-folder-inside "$links" "-p:RWModsDir=$up/../Mods"
refused_after link_file_inside link-to-file-inside "$links" "-p:RWModsDir=$up/../Mods"
refused_after link_nowhere_inside link-to-nothing-inside "$links" "-p:RWModsDir=$up/../Mods"
not_a_folder="is a link or a file, not a folder"
refused_after copy_links_to_mod_folder copy-links-to-mod-folder "$not_a_folder" "-p:RWModsDir=$up/../Mods"
refused_after copy_links_to_other copy-links-to-other-mod "$not_a_folder" "-p:RWModsDir=$up/../Mods"
refused_after copy_links_nowhere copy-links-to-nothing "$not_a_folder" "-p:RWModsDir=$up/../Mods"
refused_after copy_is_file copy-is-a-file "$not_a_folder" "-p:RWModsDir=$up/../Mods"

# Paths that reach the mod folder through a link in a parent folder, which only following the links shows: a Mods
# folder that links to the repository, with the mod folder's name; one that links into the mod folder; one that links
# to the folder holding the repository, with the repository's name; and one that links there through another link.
# shellcheck disable=SC2329
link_to_repository() { ln -s repo "$area/RepoLink"; }
# shellcheck disable=SC2329
link_into_mod_folder() { ln -s "repo/$folder" "$area/ModLink"; }
# shellcheck disable=SC2329
link_around_repository() { ln -s . "$area/AreaLink"; }
# shellcheck disable=SC2329
link_through_link() { ln -s repo "$area/RepoLink" && ln -s "$area/RepoLink" "$area/Chain"; }
# One that links up from a link: Via/.. is the parent of Via's target, repo/Source, so the repository.
# shellcheck disable=SC2329
link_up_from_link() { ln -s repo/Source "$area/Via" && ln -s Via/.. "$area/Up"; }
refused_after link_to_repository parent-links-to-repository "$overlaps" "-p:RWModsDir=$up/../RepoLink/$parent" \
  "-p:RWFolderName=$mod_name"
refused_after link_into_mod_folder parent-links-into-mod-folder "$overlaps" "-p:RWModsDir=$up/../ModLink" \
  -p:RWFolderName=Copy
refused_after link_around_repository parent-links-around-mod-folder "$overlaps" "-p:RWModsDir=$up/../AreaLink" \
  -p:RWFolderName=repo
refused_after link_through_link parent-links-through-link "$overlaps" "-p:RWModsDir=$up/../Chain/$parent" \
  "-p:RWFolderName=$mod_name"
refused_after link_up_from_link parent-links-up-from-link "$overlaps" "-p:RWModsDir=$up/../Up/$parent" \
  "-p:RWFolderName=$mod_name"

echo
if [ "$failed" -eq 0 ]; then
  echo "All $cases cases passed."
else
  echo "$failed of $cases cases FAILED."
  exit 1
fi
