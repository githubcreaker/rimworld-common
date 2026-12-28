"""Check the methods and fields that a mod's DLL patches or looks up by name against the game's.

It reads the DLLs without running them, so RimRef's signatures do. On macOS it
finds the installed game and Harmony if you don't name them.
"""

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent / "PatchTargets.cs"
STEAM = Path.home() / "Library/Application Support/Steam/steamapps"
GAME = STEAM / "common/RimWorld/RimWorld.app/Contents/MacOS"
HARMONY = STEAM / "workshop/content/294100/2009463077/1.7/Assemblies/0Harmony.dll"
# MetadataLoadContext comes with the SDK, so nothing is downloaded.
PROJECT = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net$(BundledNETCoreAppTargetFrameworkVersion)</TargetFramework>
    <LangVersion>latest</LangVersion>
    <UseAppHost>false</UseAppHost>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
  <ItemGroup>
    <Reference Include="System.Reflection.MetadataLoadContext">
      <HintPath>$(MSBuildToolsPath)/System.Reflection.MetadataLoadContext.dll</HintPath>
    </Reference>
  </ItemGroup>
</Project>
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--game", type=Path, default=GAME, help="folder with Assembly-CSharp.dll"
    )
    parser.add_argument("--harmony", type=Path, default=HARMONY, help="0Harmony.dll")
    parser.add_argument("dlls", type=Path, nargs="+", help="the mod's DLLs")
    args = parser.parse_args(argv)
    files = [args.game / "Assembly-CSharp.dll", args.harmony, *args.dlls]
    if missing := [str(path) for path in files if not path.is_file()]:
        print(f"::error::Not found: {', '.join(missing)}")
        return 2
    with tempfile.TemporaryDirectory(prefix="patch-targets-") as folder:
        root = Path(folder)
        (root / "PatchTargets.csproj").write_text(PROJECT, encoding="utf-8")
        (root / SOURCE.name).write_bytes(SOURCE.read_bytes())
        build = ["dotnet", "build", root, "-o", root / "out", "-nologo"]
        done = subprocess.run(
            [*build, "--disable-build-servers", "-v:quiet"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode:
            print(f"::error::Can't build the check\n{done.stdout}{done.stderr}")
            return 2
        paths = [args.game, args.harmony, *args.dlls]
        return subprocess.run(
            ["dotnet", root / "out/PatchTargets.dll", *(p.resolve() for p in paths)],
            check=False,
        ).returncode


if __name__ == "__main__":
    sys.exit(main())
