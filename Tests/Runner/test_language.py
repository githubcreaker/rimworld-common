"""TestLanguage.cs finds each mistake it's for, tried with the installed game's classes but without a game launch."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE / sub) for sub in ("Release", "InGame", "Runner")]
import release
from test_xmlcheck import GAME

PROJECT = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net10.0</TargetFramework>
    <RollForward>Major</RollForward>
    <LangVersion>latest</LangVersion>
    <UseAppHost>false</UseAppHost>
    <OutputPath>bin/</OutputPath>
    <AppendTargetFrameworkToOutputPath>false</AppendTargetFrameworkToOutputPath>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
  <ItemGroup>
    <Compile Include="$(Shared)/InGame/TestLanguage.cs;$(Shared)/Runner/TestLanguageProgram.cs" />
    <Reference Include="$(Managed)/Assembly-CSharp.dll;$(Managed)/UnityStubs.dll;$(Managed)/Brutal.Core.Logging.dll" Private="false" />
    <Reference Include="$(Managed)/Microsoft.Extensions.Logging.dll;$(Managed)/Microsoft.Extensions.Logging.Abstractions.dll" Private="false" />
  </ItemGroup>
</Project>
"""

# Two mods, of which the first has a load folder for 1.7. Nothing here comes from the game.
TEXTS = {
    "Mod/Languages/English/Keyed/Mod.xml": "<Mod.One>One</Mod.One><Mod.Two>Two</Mod.Two>"
    "<Mod.Placeholder>TODO</Mod.Placeholder>",
    "Mod/Languages/German/Keyed/Mod.xml": "<Mod.One>Eins</Mod.One><Mod.Two>Zwei</Mod.Two>",
    "Other/Languages/English/Keyed/Other.xml": "<Test.EnglishOnly>Only {0} here</Test.EnglishOnly>"
    "<CancelButton>Cancel</CancelButton>",
    "Other/Languages/German (Deutsch)/Keyed/Other.xml": "<Mod.One>Eins vom anderen</Mod.One>"
    "<CancelButton>Abbrechen</CancelButton>",
    "Mod/1.7/Languages/German/DefInjected/ThingDef/Things.xml": "<Example.label>Beispiel</Example.label>"
    "<rep><path>Example.description</path><trans>Text aus 1.7</trans></rep>",
    "Mod/1.7/Languages/German/DefInjected/ThingDefs/More.xml": "<Second.label>Zweites</Second.label>",
    "Mod/Languages/German/DefInjected/ThingDef/Things.xml": "<Hidden.label>1.7 has this file too</Hidden.label>",
    "Mod/Languages/German/DefInjected/ThingDef/Wrong.xml": "<Gone.label>x</Gone.label>"
    "<Example.labell>x</Example.labell><Example.labelShort>TODO</Example.labelShort><NoDot>x</NoDot>"
    "<rep><path>Example.descriptionHyperlinks[0].label</path><trans>x</trans></rep>",
    "Mod/Languages/German/DefInjected/NoSuchDef/Any.xml": "<Example.label>x</Example.label>",
    "Mod/Languages/German/DefInjected/ThingDef/Shared.xml": "<Conflict.label>First</Conflict.label>"
    "<Conflict.description>First text</Conflict.description>",
    "Other/Languages/German (Deutsch)/DefInjected/ThingDef/Shared.xml": "<Conflict.label>Last</Conflict.label>",
    "Other/Languages/German (Deutsch)/DefInjected/ThingDef/Override.xml": "<Conflict.description>Last text</Conflict.description>",
}


class SharedSource(unittest.TestCase):
    def test_the_pin_covers_it(self):
        self.assertIn("InGame/TestLanguage.cs", release.common_hashes())


@unittest.skipUnless(
    GAME and shutil.which("dotnet"), "needs the installed game and .NET"
)
class LanguageChecks(unittest.TestCase):
    def test_each_check_finds_its_mistakes_and_passes_without_them(self):
        assert GAME
        managed = GAME[1].parent
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for name, text in TEXTS.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"<LanguageData>{text}</LanguageData>")
            broken = root / "Mod/Languages/German/DefInjected/ThingDef/Broken.xml"
            broken.write_text("<LanguageData><a>")
            project = root / "Program/Program.csproj"
            project.parent.mkdir()
            project.write_text(PROJECT)
            env = dict(os.environ, DOTNET_NOLOGO="1", DOTNET_CLI_TELEMETRY_OPTOUT="1")
            for command in (
                # No build server may outlive the test.
                [
                    "build",
                    str(project),
                    "-v:q",
                    "-nodeReuse:false",
                    "-p:UseSharedCompilation=false",
                    f"-p:Shared={HERE}",
                    f"-p:Managed={managed}",
                ],
                # The game's classes must never look for the player's own files.
                [
                    str(project.parent / "bin/Program.dll"),
                    str(managed),
                    str(root),
                    f"-savedatafolder={root / 'saves'}",
                ],
            ):
                done = subprocess.run(
                    ["dotnet", *command],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(done.stdout, "PASSED\n")


if __name__ == "__main__":
    unittest.main()
