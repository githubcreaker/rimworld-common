#!/usr/bin/env python3
"""Check a mod's XML without the game. See XML.md for the rules.

Both commands require Python 3.14 or later. The shared dispatcher reads the
mod and project paths from release.toml.

From the repository's root:

    python3 -I Tests/run.py xml [PATH ...]
    python3 xmlcheck.py [--mod DIR] [--version-file FILE ...] [PATH ...]

With no PATH it checks every file git lists, committed or not, except those git ignores (every file under the current
folder outside a git repository); with paths, the files and folders given. Every XML file must be well-formed, as must
project files (.csproj, .props, .targets) and XSL. Each folder holding About/About.xml is a mod, and its files are
checked by where they are, as the game reads them: About.xml, Manifest.xml, LoadFolders.xml, Keyed and DefInjected
translations, Defs and Patches. Check Workshop descriptions and the mod's preview and icon files too.

The files a mod's Defs, Patches and translations are in count as the game loads them, for each version the mod
supports: from the folders LoadFolders.xml lists for it, or else the version's own folder, Common and the mod's top.

--mod names the mod the version files belong to (by default the only folder with About/About.xml); --version-file a
.csproj or .props whose <Version> must be that mod's version, with About.xml's <modVersion> and Manifest.xml's
<version>. It prints one problem a line, as path:line: message, and exits 1 if there are any, 2 on a wrong argument.
"""

import argparse
import codecs
import os
import re
import struct
import subprocess
import sys
import xml.parsers.expat
import zlib
from dataclasses import dataclass
from pathlib import Path

PREVIEW = "About/Preview.png"
MOD_ICON = "About/ModIcon.png"
PREVIEW_LIMIT = 1_048_576
DESCRIPTION_MAX = 8_000
TEXTURE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".psd", ".dds"}

XML_SUFFIXES = {
    ".xml",
    ".xsl",
    ".xslt",
    ".csproj",
    ".props",
    ".targets",
    ".resx",
    ".nuspec",
}
ROOTS = {
    ".csproj": "Project",
    ".props": "Project",
    ".targets": "Project",
    ".resx": "root",
    ".nuspec": "package",
}

# The elements the game reads in About.xml, by what each holds.
ABOUT_TEXT = {
    "packageId",
    "name",
    "shortName",
    "author",
    "modIconPath",
    "modVersion",
    "url",
    "description",
    "steamAppId",
}
ABOUT_LISTS = {
    "authors",
    "supportedVersions",
    "loadBefore",
    "loadAfter",
    "incompatibleWith",
    "forceLoadBefore",
    "forceLoadAfter",
}
PACKAGE_LISTS = {
    "loadBefore",
    "loadAfter",
    "incompatibleWith",
    "forceLoadBefore",
    "forceLoadAfter",
}
BY_VERSION = {
    "descriptionsByVersion",
    "modDependenciesByVersion",
    "loadBeforeByVersion",
    "loadAfterByVersion",
    "incompatibleWithByVersion",
}
ABOUT_OBSOLETE = {"targetVersion": "the game ignores it: use <supportedVersions>"}
ABOUT_REQUIRED = ("name", "packageId", "description", "supportedVersions")
DEPENDENCY_ELEMENTS = {
    "packageId",
    "displayName",
    "downloadUrl",
    "steamWorkshopUrl",
    "alternativePackageIds",
}
# Manifest.xml is read by mod managers, such as Mod Manager by Fluffy, not by the game.
MANIFEST_TEXT = {
    "identifier",
    "version",
    "manifestUri",
    "downloadUri",
    "showCrossPromotions",
}
MANIFEST_LISTS = {
    "targetVersions",
    "dependencies",
    "incompatibleWith",
    "loadBefore",
    "loadAfter",
    "suggests",
}

GAME_VERSION = re.compile(r"[0-9]+\.[0-9]+")
VERSION_TAG = re.compile(r"v[0-9]+\.[0-9]+")
# The folders of a mod's files that the game reads as XML: Defs, Patches and translations, in each folder it loads.
CONTENT = ("Defs", "Patches", "Languages")
# The attributes that make the game load a folder LoadFolders.xml lists only with other mods active, or not.
CONDITIONS = ("IfModActive", "IfModActiveAll", "IfModNotActive")
# Defs the game names itself when they have no `defName`, from another field: (that field, the name it makes).
NAMED_BY = {
    "SongDef": ("clipPath", lambda value: re.split(r"[/\\]", value)[-1]),
    "ScatterableDef": ("texturePath", lambda value: "Scatterable_" + value),
}
# An argument's name in a text, as {PAWN}, or its number, as {0}, which the game reads with spaces around it too.
ARGUMENT_NAME = re.compile(r"[A-Za-z0-9]+")
ARGUMENT_NUMBER = re.compile(r"\s*[+-]?[0-9]+\s*")
SUB_SYMBOL = re.compile(r"[A-Za-z0-9_]*")
# The sub-symbols whose choices the game splits at each :, with how many options each takes.
CHOICES = {
    "gender": (2, 3),
    "genderResolved": (2, 3),
    "humanlike": (2,),
    "multiple": (2,),
}
# The names the game knows after an argument's underscore, for every kind of argument together.
SUB_SYMBOLS = frozenset(
    """
    adjective age ageFull age_numCase bestRoyalTitle bestRoyalTitleDef bestRoyalTitleIndef
    chronologicalAge definite factionName factionPawnSingular factionPawnSingularDef
    factionPawnSingularIndef factionPawnsPlural factionPawnsPluralDef factionPawnsPluralIndef
    factionRoyalFavorLabel gender genderNoun genderResolved humanlike indefinite kind kindBase
    kindBaseDef kindBaseIndef kindBasePlural kindBasePluralDef kindBasePluralIndef kindDef kindIndef
    kindPlural kindPluralDef kindPluralIndef label labelCap labelCapDef labelCapIndef labelDef
    labelIndef labelNoParenthesis labelNoParenthesisDef labelNoParenthesisIndef labelNoun
    labelPlural labelPluralDef labelPluralIndef labelShort labelShortDef labelShortIndef
    leaderNameDef leaderObjective leaderPossessive leaderPronoun legalStatus lifeStage
    lifeStageAdjective lifeStageDef lifeStageIndef memberName memberNameDef memberNameIndef
    memberNamePlural multiple name nameDef nameFull nameFullDef nameIndef numCase objective ordinal
    parentage pawnSingular pawnSingularDef pawnSingularIndef pawnsPlural pawnsPluralDef
    pawnsPluralIndef percentage percentageEmptyZero plural pluralDef pluralIndef possessive pronoun
    quality race raceDef raceIndef relationInfo relationInfoInParentheses replace royalFavorLabel
    royalTitleInCurrentFaction royalTitleInCurrentFactionDef royalTitleInCurrentFactionIndef time
    title titleDef titleIndef xenotype
    """.split()  # noqa: SIM905 - a list literal puts each name on its own line
)
# The sub-symbols that pick a plural by number. Only the game's Russian has them, with this many forms.
NUMBER_CASES = {"numCase", "age_numCase"}
NUMBER_CASE_LANGUAGE, NUMBER_CASE_FORMS = "Russian", 3
# An argument of the replace function, as "old"-"new".
REPLACEMENT = re.compile(r'(?P<old>[^"]*)"-"[^"]*"')
# Stands for a nested {...} among a function's arguments, as XML can't hold this character.
NESTED = "\0"

# The game's languages, by the full names of their folders. A mod can also use the part before the bracket.
GAME_LANGUAGES = (
    "English",
    "Catalan (Català)",
    "ChineseSimplified (简体中文)",
    "ChineseTraditional (繁體中文)",
    "Czech (Čeština)",
    "Danish (Dansk)",
    "Dutch (Nederlands)",
    "Estonian (Eesti)",
    "Finnish (Suomi)",
    "French (Français)",
    "German (Deutsch)",
    "Greek (Ελληνικά)",
    "Hungarian (Magyar)",
    "Italian (Italiano)",
    "Japanese (日本語)",
    "Korean (한국어)",
    "Norwegian (Norsk Bokmål)",
    "Polish (Polski)",
    "Portuguese (Português)",
    "PortugueseBrazilian (Português Brasileiro)",
    "Romanian (Română)",
    "Russian (Русский)",
    "Slovak (Slovenčina)",
    "Spanish (Español(Castellano))",
    "SpanishLatin (Español(Latinoamérica))",
    "Swedish (Svenska)",
    "Turkish (Türkçe)",
    "Ukrainian (Українська)",
    "Vietnamese (tiếng Việt)",
)
SHORT_LANGUAGES = {name.partition(" (")[0] for name in GAME_LANGUAGES}
# What the game reads directly in a language's folder.
LANGUAGE_FILES = ("LanguageInfo.xml", "LangIcon.png", "FriendlyName.txt")
LANGUAGE_FOLDERS = ("Keyed", "DefInjected", "Strings", "WordInfo", "Backstories")
OLD_LANGUAGE_FOLDERS = {"CodeLinked": "Keyed", "DefLinked": "DefInjected"}
GENDER_FILES = ("Male.txt", "Female.txt", "Neuter.txt")
# The text the game takes for an entry nobody has translated yet.
UNTRANSLATED = "TODO"
# The game's own types of Def, which a DefInjected folder names without a namespace.
DEF_TYPES = frozenset(
    """
    AbilityCategoryDef AbilityDef AbilityGroupDef AnimationDef AnomalyPlaystyleDef ApparelLayerDef
    BabyPlayDef BackstoryDef BeardDef BillRepeatModeDef BillStoreModeDef BiomeDef BodyDef
    BodyPartDef BodyPartGroupDef BodyPartTagDef BodyTypeDef BossDef BossgroupDef BuildableDef
    ChemicalDef ClamorDef ColorDef ComplexLayoutDef ComplexThreatDef ConceptDef
    CreepJoinerAggressiveDef CreepJoinerBaseDef CreepJoinerBenefitDef CreepJoinerDownsideDef
    CreepJoinerFormKindDef CreepJoinerRejectionDef CultureDef DamageArmorCategoryDef DamageDef
    DebugTabMenuDef DesignationCategoryDef DesignationDef DesignatorDropdownGroupDef DifficultyDef
    DrawStyleCategoryDef DrawStyleDef DrugPolicyDef DutyDef EffecterDef EntityCategoryDef
    EntityCodexEntryDef ExpansionDef ExpectationDef FactionDef FeatureDef FleckDef FleshTypeDef
    FurDef GameConditionDef GameSetupStepDef GatheringDef GauranlenTreeModeDef GenStepDef
    GeneCategoryDef GeneDef GeneTemplateDef GeneratedLocationDef GlobalWorldDrawLayerDef
    GoodwillSituationDef GraphicStateDef GravshipComponentTypeDef HairDef HeadTypeDef HediffDef
    HediffGiverSetDef HibernatableStateDef HistoryAutoRecorderDef HistoryAutoRecorderGroupDef
    HistoryEventDef IdeoColorDef IdeoFoundationDef IdeoIconDef IdeoPresetCategoryDef IdeoPresetDef
    IdeoStoryPatternDef IdeoSymbolPartDef ImpactSoundTypeDef ImplementOwnerTypeDef
    IncidentCategoryDef IncidentDef IncidentTargetTagDef InfectionPathwayDef InspirationDef
    InstructionDef InteractionDef InventoryStockGroupDef IssueDef JobDef JoyGiverDef JoyKindDef
    KeyBindingCategoryDef KeyBindingDef KnowledgeCategoryDef LandingOutcomeDef LandmarkDef LayoutDef
    LayoutRoomDef LearningDesireDef LetterDef LifeStageDef LogEntryDef MainButtonDef ManeuverDef
    MapGeneratorDef MapMeshFlagDef MaterialDef MechWeightClassDef MechWorkModeDef MeditationFocusDef
    MemeDef MemeGroupDef MentalBreakDef MentalFitDef MentalStateDef MessageTypeDef MonolithLevelDef
    MusicSequenceDef MusicTransitionDef MutantDef NeedDef NegativeFishingOutcomeDef
    OptionCategoryDef OrbitalDebrisDef OrderedTakeGroupDef PathGridDef PawnCapacityDef PawnColumnDef
    PawnGroupKindDef PawnKindDef PawnRelationDef PawnRenderNodeTagDef PawnRenderTreeDef PawnTableDef
    PawnsArrivalModeDef PitGateIncidentDef PlaceDef PlanetLayerDef PlanetLayerSettingsDef PreceptDef
    PrefabDef PrisonerInteractionModeDef PsychicRitualDef PsychicRitualDef_BloodRain
    PsychicRitualDef_Brainwipe PsychicRitualDef_Chronophagy PsychicRitualDef_ImbueDeathRefusal
    PsychicRitualDef_InvocationCircle PsychicRitualDef_NeurosisPulse PsychicRitualDef_Philophagy
    PsychicRitualDef_PleasurePulse PsychicRitualDef_Psychophagy PsychicRitualDef_SkipAbduction
    PsychicRitualDef_SkipAbductionPlayer PsychicRitualDef_SummonAnimals
    PsychicRitualDef_SummonFleshbeasts PsychicRitualDef_SummonFleshbeastsPlayer
    PsychicRitualDef_SummonPitGate PsychicRitualDef_SummonShamblers PsychicRitualDef_VoidProvocation
    PsychicRitualRoleDef PsychicRitualRoleDef_DeathRefusalTarget QuestScriptDef
    RaidAgeRestrictionDef RaidStrategyDef RecipeDef RecordDef RenderSkipFlagDef ResearchProjectDef
    ResearchProjectTagDef ResearchTabDef ReservationLayerDef RitualAttachableOutcomeEffectDef
    RitualBehaviorDef RitualObligationTargetFilterDef RitualOutcomeEffectDef RitualPatternDef
    RitualTargetFilterDef RitualVisualEffectDef RiverDef RoadDef RoadPathingDef RoadWorldLayerDef
    RoofDef RoomPartDef RoomPart_BarricadeDef RoomPart_CrateDef RoomPart_GestationTankDef
    RoomPart_ThingDef RoomRoleDef RoomStatDef RoyalTitleDef RoyalTitlePermitDef RuleDef RulePackDef
    ScatterableDef ScenPartDef ScenarioDef ShaderDef ShaderTypeDef ShipJobDef SitePartDef
    SketchResolverDef SkillDef SlaveInteractionModeDef SongDef SoundDef SpecialThingFilterDef
    StatCategoryDef StatDef StorytellerDef StructureLayoutDef StuffAppearanceDef StuffCategoryDef
    StyleCategoryDef StyleItemCategoryDef StyleItemDef SubcameraDef SurgeryOutcomeEffectDef TaleDef
    TattooDef TerrainAffordanceDef TerrainDef TerrainTemplateDef ThingCategoryDef ThingDef
    ThingSetMakerDef ThingStyleDef ThinkTreeDef ThoughtDef TileMutatorDef TimeAssignmentDef
    TipSetDef ToolCapacityDef TraderKindDef TrainabilityDef TrainableDef TraitDef
    TransferableSorterDef TransportShipDef WeaponCategoryDef WeaponClassDef WeaponClassPairDef
    WeaponTraitDef WeatherDef WorkGiverDef WorkGiverEquivalenceGroupDef WorkTypeDef WorldGenStepDef
    WorldObjectDef XenotypeDef XenotypeIconDef
    """.split()  # noqa: SIM905 - a list literal puts each name on its own line
)
BOMS = (
    (codecs.BOM_UTF32_LE, "UTF-32"),
    (codecs.BOM_UTF32_BE, "UTF-32"),
    (codecs.BOM_UTF16_LE, "UTF-16"),
    (codecs.BOM_UTF16_BE, "UTF-16"),
)


@dataclass(frozen=True)
class Metadata:
    """Reviewed values for the published mod, independent of any test fixtures."""

    name: str
    repository: str
    manifest_uri: str | None = None
    preview_ratio: tuple[int, int] | None = None


class Node:
    """An element, with the line it starts on, its attributes, the text directly in it, and its child elements. The
    root also has the line of the document's <!DOCTYPE>, if it has one."""

    __slots__ = ("attrs", "children", "doctype", "line", "parts", "tag")

    def __init__(self, tag, attrs, line):
        self.tag, self.attrs, self.line, self.parts, self.children = (
            tag,
            attrs,
            line,
            [],
            [],
        )
        self.doctype = None

    @property
    def text(self):
        return self.raw.strip()

    @property
    def raw(self):
        """The text as written, with any spaces and line breaks around it, which the game keeps in some places."""
        return "".join(self.parts)

    def find(self, tag):
        return next((c for c in self.children if c.tag == tag), None)


class Malformed(Exception):
    def __init__(self, line, message):
        super().__init__(message)
        self.line = line


def parse(data, encoding=None):
    """The document's root element; raises Malformed with the line where it isn't well-formed XML. encoding replaces
    the one the document declares."""
    parser = xml.parsers.expat.ParserCreate(encoding)
    stack, top, doctype = [], [], []

    def start(tag, attrs):
        node = Node(tag, attrs, parser.CurrentLineNumber)
        (stack[-1].children if stack else top).append(node)
        stack.append(node)

    def text(data):
        if stack:
            stack[-1].parts.append(data)

    parser.StartElementHandler = start
    parser.EndElementHandler = lambda tag: stack.pop()
    parser.CharacterDataHandler = text
    parser.StartDoctypeDeclHandler = lambda *_: doctype.append(parser.CurrentLineNumber)
    try:
        parser.Parse(data, True)
    except xml.parsers.expat.ExpatError as e:
        raise Malformed(
            e.lineno,
            f"not well-formed XML: {xml.parsers.expat.ErrorString(e.code)}, column {e.offset + 1}",
        ) from None
    # Keep the parentheses so older interpreters can reach the version check.
    except (LookupError, ValueError):  # fmt: skip
        # The parser knows few encodings, and not gb2312 or a misspelled one. The
        # game reads the file as UTF-8 whatever it declares.
        return parse(data.decode("utf-8", errors="replace").encode(), "utf-8")
    top[0].doctype = doctype[0] if doctype else None
    return top[0]


def encoding_of(data):
    """The encoding a file's bytes are in, by its byte-order mark or how its first characters are written, as an XML
    parser tells: UTF-8 unless they say otherwise."""
    for bom, name in BOMS:
        if data.startswith(bom):
            return name
    if data[:4] in (b"<\0?\0", b"\0<\0?"):
        return "UTF-16"
    if data[:4] in (b"<\0\0\0", b"\0\0\0<"):
        return "UTF-32"
    return "UTF-8"


def declared_encoding(data):
    """The encoding the XML declaration names, or None."""
    name = encoding_of(data)
    if name == "UTF-8":
        codec = "utf-8"
    elif any(data.startswith(bom) for bom, _ in BOMS):
        codec = name.lower()  # the byte-order mark says which way round
    else:
        codec = name.lower() + ("-le" if data[:1] == b"<" else "-be")
    found = re.match(
        r"""<\?xml\s[^>]*?\bencoding\s*=\s*["']([^"']+)""",
        data.decode(codec, errors="replace").lstrip("\ufeff"),
    )
    return found.group(1) if found else None


def load_folder(text):
    """The folder a LoadFolders.xml entry names, from the mod's folder ("" for the folder itself), as the game finds it
    on macOS and Linux, and why it can't, if it can't: (folder, None) or (None, why). The game keeps the entry's
    text as it is, but for / or \\ alone, which name the mod's folder."""
    if text in ("/", "\\", ""):
        return "", None
    if text != text.strip():
        return (
            None,
            f"the folder {text!r} has spaces or line breaks around it, which the game keeps in its name",
        )
    if text.startswith(("/", "\\")):
        return None, (
            f"the folder {text!r} starts with {text[0]}, so the game reads it from the disk's root, not the mod's"
        )
    if "\\" in text:
        return (
            None,
            f"the folder {text!r} has a \\, which macOS and Linux read as part of a name: use /",
        )
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if ".." in parts:
        return None, f"the folder {text!r} leads out of the mod"
    return "/".join(parts), None


def version_number(text):
    """A version, as 1.6, as numbers to compare, or None for one that isn't."""
    parts = text.split(".")
    if len(parts) < 2 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def folders_for(version, folders, entries):
    """The folders the game loads a mod's files from when it runs a version, as major.minor (None for none known),
    first the one whose files win: (folder, whether only other mods' being active or not makes it load). folders are
    the mod's top folders; entries LoadFolders.xml's lists, as `load_folder_entries` gives them, empty without it.

    With LoadFolders.xml the game takes the list of the newest version it gives up to the one it runs, even an
    empty one, then <default>; the last folder listed wins. Without one, or with neither, it loads the version's
    folder, or the newest older one there is, then Common, then the mod's own folder."""
    number = version_number(version) if version else None
    running = number + (10**9,) if number else None  # the version's every build
    if entries:
        listed = None
        older = [
            k for k in entries
            if k != "default" and version_number(k) and running and version_number(k) <= running
        ]  # fmt: skip
        if older:
            listed = entries[max(older, key=version_number)]
        elif "default" in entries:
            listed = entries["default"]
        if listed is not None:
            found = []
            for text, conditional in reversed(listed):
                folder, _ = load_folder(text)
                if folder is not None:
                    found.append((folder, conditional))
            return found
    found = []
    if running:
        if version in folders:
            found.append(version)
        else:
            numbered = sorted(
                (version_number(f), f) for f in folders if GAME_VERSION.fullmatch(f)
            )
            below = [f for n, f in numbered if n <= running]
            above = [f for n, f in numbered if n > running]
            if below or above:
                found.append(below[-1] if below else above[0])
    if "Common" in folders:
        found.append("Common")
    found.append("")
    return [(f, False) for f in found]


def load_folder_entries(root):
    """LoadFolders.xml's lists, by version as the game reads the element's name, lower-cased and without its v
    ("default" too): each entry's text as written, and whether only other mods' being active or not loads it."""
    entries = {}
    for child in root.children:
        key = child.tag.lower()
        key = key.removeprefix("v")
        listed = entries.setdefault(key, [])
        for li in child.children:
            if li.tag == "li":
                listed.append((li.raw, any(a in li.attrs for a in CONDITIONS)))
    return entries


def valid_package_id(value):
    """Whether the game takes a package ID: 1 to 60 letters, digits and dots, with a dot, not first or last, and never
    two in a row."""
    return (
        0 < len(value) <= 60
        and all(c.isascii() and (c.isalnum() or c == ".") for c in value)
        and "." in value
        and not value.startswith(".")
        and not value.endswith(".")
        and ".." not in value
    )


def is_url(value, schemes=("https://", "http://")):
    return (
        value.startswith(schemes)
        and " " not in value
        and len(value) > max(len(s) for s in schemes)
    )


def png_passes(width, height, depth, color, interlace):
    """Yield the row size and total bytes of each nonempty pass, including filter bytes."""
    bits = depth * {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    # Each Adam7 pass has a starting column and row and a step in each direction.
    adam7 = (
        (0, 0, 8, 8),
        (4, 0, 8, 8),
        (0, 4, 4, 8),
        (2, 0, 4, 4),
        (0, 2, 2, 4),
        (1, 0, 2, 2),
        (0, 1, 1, 2),
    )
    passes = adam7 if interlace else ((0, 0, 1, 1),)
    for x, y, dx, dy in passes:
        columns = len(range(x, width, dx))
        rows = len(range(y, height, dy))
        if columns and rows:
            stride = 1 + (columns * bits + 7) // 8
            yield stride, rows * stride


def png_data_problem(chunks, passes):
    """Check one `zlib` stream across IDAT chunks without allocating a row or image."""
    stream = zlib.decompressobj()
    stride, remaining = next(passes)
    block_size = 64 * 1024
    try:
        for chunk in chunks:
            if stream.eof:
                return "extra PNG IDAT chunk after the compressed stream"
            for start in range(0, len(chunk), block_size):
                block = chunk[start : start + block_size]
                while block and not stream.eof:
                    # Stop at each pass boundary. After the final row, one
                    # more byte is enough to detect excess data.
                    data = stream.decompress(block, min(block_size, remaining or 1))
                    block = stream.unconsumed_tail
                    if not data:
                        continue
                    if not remaining:
                        return "PNG image data is too long for its dimensions"
                    # The pass ends on a row boundary, so the remainder
                    # gives the distance to the next row's filter byte.
                    if max(data[remaining % stride :: stride], default=0) > 4:
                        return "invalid PNG scanline filter"
                    remaining -= len(data)
                    if not remaining:
                        stride, remaining = next(passes, (0, 0))
                if stream.eof:
                    # A final IDAT can contain unused padding after the stream.
                    break
    except zlib.error:
        return "invalid compressed PNG image data"
    if not stream.eof:
        return "incomplete compressed PNG image data"
    if remaining:
        return "PNG image data is too short for its dimensions"
    return None


def png_problem(path, *, preview, ratio=None, report=None):
    """Check the PNG container and its filtered pixel rows."""
    if preview and (size := path.stat().st_size) >= PREVIEW_LIMIT:
        return f"the Workshop preview is {size:,} bytes and must be smaller than 1 MiB ({PREVIEW_LIMIT:,} bytes)"
    data = memoryview(path.read_bytes())
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return "missing PNG signature"
    if len(data) < 33 or data[8:16] != b"\0\0\0\rIHDR":
        return "expected a complete 13-byte PNG IHDR as the first chunk"
    width, height, depth, color, compression, filtering, interlace = struct.unpack_from(
        ">IIBBBBB", data, 16
    )
    if not (0 < width < 2**31 and 0 < height < 2**31):
        return f"invalid PNG dimensions {width} x {height}"
    depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
    if depth not in depths.get(color, ()) or compression or filtering or interlace > 1:
        return "invalid color, bit depth, compression, filter or interlace in PNG IHDR"
    offset = 8
    chunks = []
    idat_end = None
    palette = color != 3
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        if end + 4 > len(data):
            return f"truncated PNG chunk {kind!r}"
        if zlib.crc32(data[offset + 4 : end]) != struct.unpack_from(">I", data, end)[0]:
            return f"bad CRC in PNG chunk {kind!r}"
        if kind == b"IHDR" and offset != 8:
            return "duplicate PNG IHDR"
        if kind == b"PLTE" and color == 3:
            if palette or size % 3 or not 0 < size // 3 <= 2**depth:
                return "invalid or repeated palette in PNG PLTE"
            palette = True
        if kind == b"IDAT":
            if not palette:
                return "indexed PNG has no PLTE palette before its image data"
            if idat_end is not None and offset != idat_end:
                return "PNG IDAT chunks must be consecutive"
            idat_end = end + 4
            if size:
                chunks.append(data[offset + 8 : end])
        if kind == b"IEND":
            if size or end + 4 != len(data):
                return "PNG must end with an empty IEND chunk"
            if not chunks:
                return "PNG has no IDAT image data"
            problem = png_data_problem(
                chunks, png_passes(width, height, depth, color, interlace)
            )
            if problem or not ratio:
                return problem
            x, y = ratio
            actual = f"{width} x {height}, {len(data)} bytes"
            if width * y != height * x:
                return f"expected a {x}:{y} Workshop preview, found {actual}"
            if report:
                report(
                    f"PASSED Preview.png has {x}:{y} dimensions and is smaller than 1 MiB ({actual})"
                )
            return None
        offset = end + 4
    return "PNG is truncated or missing its IEND chunk"


class Checker:
    def __init__(self):
        self.problems = []

    def add(self, path, line, message, also=()):
        """A problem at a line of a file. also names the other files or folders it involves, such as the file that
        gave a key first, so that it is reported when any of them is checked."""
        self.problems.append((str(path), line, message, tuple(str(a) for a in also)))

    def children(self, path, node, known, obsolete=None):
        """Each child known and given once; returns them by tag."""
        found = {}
        for child in node.children:
            if obsolete and child.tag in obsolete:
                self.add(
                    path,
                    child.line,
                    f"<{child.tag}> is obsolete: {obsolete[child.tag]}",
                )
            elif child.tag not in known:
                self.add(
                    path,
                    child.line,
                    f"<{node.tag}> has an element <{child.tag}> it doesn't take",
                )
            elif child.tag in found:
                self.add(path, child.line, f"<{child.tag}> is given more than once")
            else:
                found[child.tag] = child
        return found

    def items(self, path, node, package_ids=False):
        """The text of a list's <li> items, each one there, not empty and not given twice."""
        values, seen = [], set()
        for child in node.children:
            if child.tag != "li":
                self.add(
                    path, child.line, f"<{node.tag}> holds <{child.tag}>, not <li>"
                )
                continue
            value = child.text
            if not value:
                self.add(path, child.line, f"an empty <li> in <{node.tag}>")
                continue
            if package_ids and not valid_package_id(value):
                self.add(
                    path,
                    child.line,
                    f"{value!r} in <{node.tag}> isn't a package ID the game takes",
                )
            elif package_ids and child.raw != value:
                self.add(path, child.line, spaced(value, f"in <{node.tag}>"))
            key = value.lower() if package_ids else value
            if key in seen:
                self.add(path, child.line, f"{value} is given twice in <{node.tag}>")
            seen.add(key)
            values.append(value)
        return values

    # ----- About.xml

    def description(self, path, node):
        # Allow for CRLF in manual Workshop submissions, including line
        # breaks supplied by XML character references.
        size = len(re.sub(r"\r\n?|\n", "\r\n", node.raw).encode("utf-8"))
        if size > DESCRIPTION_MAX:
            self.add(
                path,
                node.line,
                f"<{node.tag}> is {size:,} UTF-8 bytes, over the Workshop description limit of {DESCRIPTION_MAX:,} bytes",
            )

    def images(self, root, about, icon, inside, loads, approved, ratio, report):
        """Check only files in this mod. A texture key never falls back to About/ModIcon.png."""
        prefix = about[: -len("About/About.xml")]
        images = set()
        for relative in (PREVIEW, MOD_ICON):
            if relative in inside:
                images.add(relative)
            elif (approved is not None and relative in approved) or (
                relative == PREVIEW and ratio
            ):
                self.add(
                    prefix + relative,
                    1,
                    "listed in mod.files but missing",
                    also=[about],
                )
        if icon is not None and icon.text:
            key = icon.raw
            # Compare the key to file names without extensions. Never open a path supplied in XML.
            textures = {}
            for name in inside:
                if Path(name).suffix.lower() in TEXTURE_EXTENSIONS:
                    textures.setdefault(name.rpartition(".")[0], []).append(name)
            for version, loaded in loads.items():
                has_base = False
                for folder, conditional in loaded:
                    target = (folder + "/" if folder else "") + "Textures/" + key
                    if matches := textures.get(target):
                        images.update(matches)
                        if not conditional:
                            has_base = True
                if not has_base:
                    self.add(
                        about,
                        icon.line,
                        f"<modIconPath> {key!r} has no matching texture in this mod for {version or 'the default folders'}. "
                        "Use the exact path under Textures without its extension, or omit the field for About/ModIcon.png",
                        also=[prefix + "LoadFolders.xml"],
                    )
        for relative in sorted(images):
            name = prefix + relative
            path = root / name
            related = [about]
            if relative not in (PREVIEW, MOD_ICON):
                related.append(prefix + "LoadFolders.xml")
            if approved is not None and relative not in approved:
                self.add(name, 1, "not listed in mod.files", also=related)
            try:
                if path.is_symlink() or not path.is_file():
                    problem = "the image must be a regular file in this mod"
                elif path.suffix.lower() == ".png":
                    problem = png_problem(
                        path,
                        preview=relative == PREVIEW,
                        ratio=ratio if relative == PREVIEW else None,
                        report=report,
                    )
                else:
                    continue
            except OSError as exc:
                problem = f"cannot read the image: {exc.strerror}"
            if problem:
                self.add(name, 1, problem, also=related)

    def expected_text(self, path, root, tag, expected):
        node = root.find(tag)
        if node is None or node.children or node.raw != expected:
            self.add(
                path,
                node.line if node else root.line,
                f"expected <{tag}> to be {expected!r}",
            )

    def publication(self, prefix, about, parsed, metadata):
        if about in parsed:
            root = parsed[about]
            self.expected_text(about, root, "name", metadata.name)
            self.expected_text(about, root, "url", metadata.repository)
            description = root.find("description")
            source = f"Source: {metadata.repository}"
            if description is not None and source not in description.raw.split("\n"):
                self.add(
                    about,
                    description.line,
                    f"<description> needs its own line reading {source!r}",
                )
        if metadata.manifest_uri:
            path = prefix + "About/Manifest.xml"
            if path not in parsed:
                self.add(
                    path, 1, "expected a readable About/Manifest.xml", also=[about]
                )
                return
            self.expected_text(path, parsed[path], "manifestUri", metadata.manifest_uri)
            self.expected_text(path, parsed[path], "downloadUri", metadata.repository)

    def about(self, path, root, folders):
        """Returns the mod's package ID, version and supported versions, for the checks across files."""
        if root.tag != "ModMetaData":
            self.add(path, root.line, f"the root is <{root.tag}>, not <ModMetaData>")
            return None, None, []
        found = self.children(
            path,
            root,
            ABOUT_TEXT | ABOUT_LISTS | {"modDependencies"} | BY_VERSION,
            ABOUT_OBSOLETE,
        )
        for tag in ABOUT_REQUIRED:
            if tag not in found:
                self.add(path, root.line, f"<{tag}> is missing")
        if "author" not in found and "authors" not in found:
            self.add(path, root.line, "<author> or <authors> is missing")
        elif "author" not in found and not any(
            li.text for li in found["authors"].children
        ):
            self.add(path, found["authors"].line, "<authors> lists no author")
        for tag in ABOUT_TEXT & set(found):
            if found[tag].children:
                self.add(path, found[tag].line, f"<{tag}> holds elements, not text")
            elif not found[tag].text:
                self.add(path, found[tag].line, f"<{tag}> is empty")
        if "description" in found:
            self.description(path, found["description"])
        own = found["packageId"].text if "packageId" in found else ""
        if own and not valid_package_id(own):
            self.add(
                path,
                found["packageId"].line,
                f"the package ID {own!r} isn't one the game takes: letters, digits and dots, as Author.ModName",
            )
        elif own and found["packageId"].raw != own:
            self.add(
                path,
                found["packageId"].line,
                "the package ID has spaces or line breaks around it, which the game keeps, so it isn't one the game"
                " takes",
            )
        if "ludeon" in own.lower():
            self.add(
                path,
                found["packageId"].line,
                "the package ID has the word Ludeon, which the game keeps for its own content",
            )
        if "url" in found and found["url"].text and not is_url(found["url"].text):
            self.add(
                path,
                found["url"].line,
                f"<url> isn't a web address: {found['url'].text!r}",
            )
        if "steamAppId" in found and not found["steamAppId"].text.isdigit():
            self.add(path, found["steamAppId"].line, "<steamAppId> isn't a number")
        lists = {}
        for tag in ABOUT_LISTS & set(found):
            lists[tag] = self.items(path, found[tag], package_ids=tag in PACKAGE_LISTS)
        versions = lists.get("supportedVersions")
        if versions is not None:
            if not versions and not found["supportedVersions"].children:
                self.add(
                    path,
                    found["supportedVersions"].line,
                    "<supportedVersions> lists no version",
                )
            for li in found["supportedVersions"].children:
                if li.text and not GAME_VERSION.fullmatch(li.text):
                    self.add(
                        path,
                        li.line,
                        f"the version {li.text!r} isn't the game's major.minor, as 1.6",
                    )
            mod = str(path)[: -len("About/About.xml")]
            for folder in sorted(folders - set(versions)):
                self.add(
                    path,
                    found["supportedVersions"].line,
                    f"the mod has a folder {folder}, a version <supportedVersions> doesn't list",
                    also=[mod + folder],
                )
        # Each list as the game reads it, by tag: (the values, the line it comes from).
        plain = {
            tag: (lists.get(tag, []), found[tag].line if tag in found else root.line)
            for tag in PACKAGE_LISTS
        }
        plain["modDependencies"] = (
            self.dependencies(path, found["modDependencies"], own)
            if "modDependencies" in found
            else [],
            found["modDependencies"].line if "modDependencies" in found else root.line,
        )
        overrides = {}
        for tag in BY_VERSION & set(found):
            by_version = self.by_version(path, found[tag], own)
            # Marked IsNull, the whole element is null, and the game reads the plain list for every version.
            null = found[tag].attrs.get("IsNull", "").lower() == "true"
            if tag != "descriptionsByVersion" and not null:
                overrides[tag[: -len("ByVersion")]] = by_version
            if tag[: -len("ByVersion")] in PACKAGE_LISTS:
                for entry in by_version.values():
                    if entry and own and own.lower() in (v.lower() for v in entry[0]):
                        self.add(path, entry[1], f"<{tag}> names this mod itself")
        for tag in PACKAGE_LISTS & set(lists):
            for value in lists[tag]:
                if own and value.lower() == own.lower():
                    self.add(path, found[tag].line, f"<{tag}> names this mod itself")
        # The game reads a <...ByVersion> element's entry for the version it runs, even an empty one, in place of
        # the plain list, so the lists must agree for each version, as the game reads them.
        for version in versions or [None]:
            read = dict(plain)
            for tag, by_version in overrides.items():
                if version is not None and by_version.get(version) is not None:
                    read[tag] = by_version[version]
            changed = any(read[tag] is not plain[tag] for tag in read)
            where = f", for {version}" if changed else ""
            incompatible = {v.lower() for v in read["incompatibleWith"][0]}
            for tag in ("modDependencies", "loadAfter", "loadBefore"):
                for value in read[tag][0]:
                    if value.lower() in incompatible:
                        self.add(
                            path,
                            read["incompatibleWith"][1],
                            f"{value} is in <incompatibleWith> and also needed or ordered against{where}",
                        )
            for first, second in (
                ("loadBefore", "loadAfter"),
                ("forceLoadBefore", "forceLoadAfter"),
            ):
                for value in sorted(
                    {v.lower() for v in read[first][0]}
                    & {v.lower() for v in read[second][0]}
                ):
                    self.add(
                        path,
                        read[first][1],
                        f"{value} is in both <{first}> and <{second}>{where}",
                    )
        version = found["modVersion"].text if "modVersion" in found else None
        return own, version, list(versions or [])

    def dependencies(self, path, node, own):
        names = []
        for li in node.children:
            if li.tag != "li":
                self.add(path, li.line, f"<{node.tag}> holds <{li.tag}>, not <li>")
                continue
            parts = self.children(path, li, DEPENDENCY_ELEMENTS)
            package_id = parts["packageId"].text if "packageId" in parts else ""
            if not package_id:
                self.add(path, li.line, "a dependency without a <packageId>")
            elif not valid_package_id(package_id):
                self.add(
                    path,
                    parts["packageId"].line,
                    f"the dependency {package_id!r} isn't a package ID the game takes",
                )
            elif parts["packageId"].raw != package_id:
                self.add(
                    path, parts["packageId"].line, spaced(package_id, "as a dependency")
                )
            elif package_id.lower() in (n.lower() for n in names):
                self.add(path, li.line, f"the dependency {package_id} is given twice")
            elif own and package_id.lower() == own.lower():
                self.add(path, li.line, "the mod depends on itself")
            names.append(package_id)
            if not ("displayName" in parts and parts["displayName"].text):
                self.add(
                    path, li.line, f"the dependency {package_id} has no <displayName>"
                )
            links = [
                parts[t].text
                for t in ("downloadUrl", "steamWorkshopUrl")
                if t in parts and parts[t].text
            ]
            if not links and "ludeon" not in package_id.lower():
                self.add(
                    path,
                    li.line,
                    f"the dependency {package_id} has neither <downloadUrl> nor <steamWorkshopUrl>",
                )
            if (
                "downloadUrl" in parts
                and parts["downloadUrl"].text
                and not is_url(parts["downloadUrl"].text)
            ):
                self.add(
                    path, parts["downloadUrl"].line, "<downloadUrl> isn't a web address"
                )
            if (
                "steamWorkshopUrl" in parts
                and parts["steamWorkshopUrl"].text
                and not is_url(parts["steamWorkshopUrl"].text, ("steam://", "https://"))
            ):
                self.add(
                    path,
                    parts["steamWorkshopUrl"].line,
                    "<steamWorkshopUrl> isn't a steam:// or https:// address",
                )
            if "alternativePackageIds" in parts:
                self.items(path, parts["alternativePackageIds"], package_ids=True)
        return names

    def by_version(self, path, node, own):
        """The lists a <...ByVersion> element gives, by version, as the game reads them, each with the line it starts
        on: the version from the element's name without its v, the first of a version only, and one marked IsNull
        as None, as the game then keeps the plain list."""
        found = {}
        for child in node.children:
            if not VERSION_TAG.fullmatch(child.tag):
                self.add(
                    path,
                    child.line,
                    f"<{node.tag}> holds <{child.tag}>, not a version as <v1.6>",
                )
                continue
            version = child.tag[1:]
            if version in found:
                self.add(
                    path, child.line, f"<{child.tag}> is given twice in <{node.tag}>"
                )
                continue
            if node.tag == "descriptionsByVersion":
                self.description(path, child)
                if not child.text:
                    self.add(path, child.line, f"<{child.tag}> is empty")
                values = None
            elif node.tag == "modDependenciesByVersion":
                values = self.dependencies(path, child, own)
            else:
                values = self.items(path, child, package_ids=True)
            null = child.attrs.get("IsNull", "").lower() == "true"
            found[version] = None if null else (values, child.line)
        return found

    # ----- Manifest.xml

    def manifest(self, path, root):
        if root.tag != "Manifest":
            self.add(path, root.line, f"the root is <{root.tag}>, not <Manifest>")
            return None
        found = self.children(path, root, MANIFEST_TEXT | MANIFEST_LISTS)
        for tag in ("identifier", "version"):
            if tag not in found or not found[tag].text:
                self.add(path, root.line, f"<{tag}> is missing or empty")
        for tag in ("manifestUri", "downloadUri"):
            if tag in found and not is_url(found[tag].text):
                self.add(path, found[tag].line, f"<{tag}> isn't a web address")
        for tag in MANIFEST_LISTS & set(found):
            self.items(path, found[tag])
        return found["version"].text if "version" in found else None

    # ----- LoadFolders.xml, Defs, Patches

    def load_folders(self, path, root, prefix, files):
        """Returns its lists, as `load_folder_entries` gives them."""
        if root.tag != "loadFolders":
            self.add(path, root.line, f"the root is <{root.tag}>, not <loadFolders>")
            return {}
        for child in root.children:
            if not VERSION_TAG.fullmatch(child.tag.lower()) and child.tag != "default":
                self.add(
                    path,
                    child.line,
                    f"<{child.tag}> isn't a version, as <v1.6>, or <default>",
                )
            elif not child.children:
                self.add(
                    path,
                    child.line,
                    f"<{child.tag}> lists no folder, so the game loads none of the mod's files for it",
                )
            for li in child.children:
                if li.tag != "li":
                    self.add(path, li.line, f"<{child.tag}> holds <{li.tag}>, not <li>")
                    continue
                folder, problem = load_folder(li.raw)
                if problem:
                    self.add(path, li.line, problem)
                elif folder and not any(
                    f.startswith(f"{prefix}{folder}/") for f in files
                ):
                    self.add(path, li.line, f"the folder {folder!r} isn't in the mod")
        return load_folder_entries(root)

    def defs(self, path, root):
        """Returns the concrete Defs as `(type, defName, node)` for checks across files."""
        found = []
        if root.tag != "Defs":
            self.add(path, root.line, f"the root is <{root.tag}>, not <Defs>")
            return found
        for node in root.children:
            if node.attrs.get("Abstract", "").lower() == "true":
                continue  # the game makes no Def of it: it is a parent for others
            name = node.find("defName")
            if name is None:
                named = named_by(node)
                if named is None:
                    field = NAMED_BY.get(node.tag, ("",))[0]
                    self.add(
                        path,
                        node.line,
                        f"a <{node.tag}> with no <defName>, and not Abstract"
                        + (
                            f", nor a <{field}> the game names it from" if field else ""
                        ),
                    )
                elif named:
                    found.append((node.tag, named, node))
                continue
            if not name.text:
                self.add(path, name.line, "an empty <defName>")
                continue
            found.append((node.tag, name.text, node))
        return found

    def patches(self, path, root):
        if root.tag != "Patch":
            self.add(path, root.line, f"the root is <{root.tag}>, not <Patch>")
            return
        for node in root.children:
            if node.tag != "Operation":
                self.add(
                    path, node.line, f"<Patch> holds <{node.tag}>, not <Operation>"
                )
            elif not node.attrs.get("Class"):
                self.add(path, node.line, "an <Operation> with no Class")

    # ----- Translations

    def keyed(self, path, root, keys, language=None, gender_arguments=()):
        """keys holds those of the language's files in one folder so far, to find one given twice. Returns the file's
        own, as {key: (text, line)}. language is None for one a mod adds, which can have functions and plurals of its
        own, so that those aren't checked."""
        own = {}
        if root.tag != "LanguageData":
            self.add(path, root.line, f"the root is <{root.tag}>, not <LanguageData>")
            return own
        for node in root.children:
            if node.children:
                self.add(path, node.line, f"{node.tag} holds elements, not text")
            elif not node.text:
                self.add(path, node.line, f"{node.tag} is empty")
            if node.tag in keys:
                self.add(
                    path,
                    node.line,
                    f"{node.tag} is given twice, first in {keys[node.tag][0]}",
                    also=[keys[node.tag][2]],
                )
                continue
            keys[node.tag] = (f"{path}:{node.line}", node.text, path, node.line)
            own[node.tag] = (node.text, node.line)
            if node.text == UNTRANSLATED:
                self.add(
                    path,
                    node.line,
                    f"{node.tag} is still {UNTRANSLATED}: "
                    + (
                        "give it an English text"
                        if language == "English"
                        else "translate it, or remove it so that the game shows the English text"
                    ),
                )
                continue
            if broken_line(node.raw):
                self.add(path, node.line, f"{node.tag} {BROKEN_LINE}")
            problems = grammar_problems(node.text, gender_arguments)
            if language is not None:
                problems += symbol_problems(node.text, language, gender_arguments)
            for problem in problems:
                self.add(path, node.line, f"{node.tag}: {problem}")
        return own

    def language_folders(self, files, local_types, def_fields):
        """Check where the files of a mod's translations are, given as (path, load folder, path in it): each in a
        language the game knows, or the mod adds, and in a folder the game reads. Report a folder's problem once, at
        its first file. Returns the names of the languages the mod adds."""
        folders, added, wrong_case = {}, set(), set()
        for path, where, relative in files:
            top, language, *parts = relative.split("/")
            if top != "Languages":
                base = path[: -len(relative)] + top
                if base not in wrong_case:
                    self.add(
                        path,
                        1,
                        "Linux finds the folder only as Languages: rename it",
                        also=[base],
                    )
                    wrong_case.add(base)
                continue
            if not parts:  # a file beside the languages' folders, where the game reads an archive of one
                if language.lower().endswith(".xml"):
                    self.add(path, 1, "the game never reads a file here: put it in a language's folder")  # fmt: skip
                continue
            base = path[: -len("/".join(parts)) - 1]
            folders.setdefault((where, base.rpartition("/")[0]), {}).setdefault(
                language, (base, [])
            )[1].append((path, parts))
            if parts == ["LanguageInfo.xml"]:
                added.add(language)
        added -= {*GAME_LANGUAGES, *SHORT_LANGUAGES}
        for languages in folders.values():
            for language, (base, inside) in languages.items():
                first = inside[0][0]
                if (
                    language not in GAME_LANGUAGES
                    and language not in SHORT_LANGUAGES | added
                ):
                    right = next(
                        (
                            n
                            for n in GAME_LANGUAGES
                            if short_language(language).lower()
                            == short_language(n).lower()
                        ),
                        None,
                    )
                    self.add(
                        first,
                        1,
                        f"the game has no language named {language}, so it adds one: "
                        + (
                            f"rename the folder to {short_language(right)}"
                            if right
                            else "use the English name, as German, or add a LanguageInfo.xml for a new language"
                        ),
                        also=[base],
                    )
                for full in languages:
                    if full != language and short_language(full) == language:
                        self.add(
                            first,
                            1,
                            f"the game skips the folder {language}, as the mod also has {full}: keep one of them",
                            also=[base, languages[full][0]],
                        )
                seen = set()
                for path, parts in inside:
                    if parts[-1].startswith("."):
                        continue  # such as .DS_Store
                    depth, problem = language_file_problem(parts) or (0, None)
                    if not problem and parts[0] == "DefInjected" and not def_fields:
                        depth, problem = 2, def_type_problem(parts[1], local_types)
                    about = "/".join([base, *parts[:depth]])
                    if problem and about not in seen:
                        seen.add(about)
                        self.add(path, 1, problem, also=[about])
        return added

    def def_injected(self, path, root, keys):
        entries = []
        if root.tag != "LanguageData":
            self.add(path, root.line, f"the root is <{root.tag}>, not <LanguageData>")
            return entries
        for node in root.children:
            key = node.tag
            if node.tag == "rep":  # the older form, which the game still reads
                parts = {c.tag: c for c in node.children}
                if "path" not in parts or "trans" not in parts:
                    self.add(path, node.line, "a <rep> without its <path> and <trans>")
                    continue
                key = parts["path"].text
                self.injected_text(path, key, parts["trans"])
            elif not node.children:
                if not node.text:
                    self.add(path, node.line, f"{node.tag} is empty")
                self.injected_text(path, node.tag, node)
            elif not node.tag.endswith(".slateRef"):  # which can hold any XML
                for li in node.children:
                    if li.tag != "li":
                        self.add(
                            path, li.line, f"{node.tag} holds <{li.tag}>, not <li>"
                        )
                    else:
                        self.injected_text(path, node.tag, li)
            # DefInjectionPackage.ProcessedPath uses the same key for [0] and .0.
            key = key.replace("]", "").replace("[", ".")
            if "." not in key:
                self.add(
                    path,
                    node.line,
                    f"{key} has no dot, so the game skips it: name the Def and its field, as {key}.label",
                )
                continue
            if key in keys:
                self.add(
                    path,
                    node.line,
                    f"{key} is given twice, first in {keys[key][0]}:{keys[key][1]}",
                    also=[keys[key][0]],
                )
            keys.setdefault(key, (path, node.line))
            entries.append((key, node.line))
        return entries

    def injected_text(self, path, key, node):
        if node.text == UNTRANSLATED:
            self.add(
                path,
                node.line,
                f"{key} is still {UNTRANSLATED}: translate it, or remove it so that the game keeps the Def's own text",
            )
        elif broken_line(node.raw):
            self.add(path, node.line, f"{key} {BROKEN_LINE}")

    def across_versions(self, found):
        """Reports the problems found for a mod's versions, once each, naming the versions when a problem's file loads
        in others too."""
        for (path, line, message), (seen, also) in found.problems.items():
            loaded_in = found.loaded_in.get(path, seen)
            if len(seen) < len(loaded_in):
                message += ", for " + ", ".join(
                    sorted(seen, key=lambda v: (version_number(v) or (), v))
                )
            self.add(path, line, message, also=sorted(also))


class Found:
    """Problems found across files for each version a mod supports, as {(path, line, message): (versions, also)},
    and the versions the game loads each file in."""

    def __init__(self):
        self.problems, self.loaded_in = {}, {}

    def note(self, version, path, line, message, also=()):
        seen, related = self.problems.setdefault((path, line, message), (set(), set()))
        seen.add(version)
        related.update(also)

    def loaded(self, version, folders, files):
        """The files the game loads from a mod's folders, by their path in the folder, the first folder's winning,
        in the order the game reads them: files gives each file's (folder, path in it) and (path, ...)."""
        loaded = {}
        for folder in folders:
            for (where, relative), entry in sorted(
                files.items(), key=lambda f: read_order(f[0][1])
            ):
                if where == folder:
                    loaded.setdefault(relative, entry)
        for entry in loaded.values():
            self.loaded_in.setdefault(entry[0], set()).add(version)
        return loaded


def read_order(relative):
    """Where a file comes in the order the game, from 1.7.5031, reads one load folder's Defs or Patches: files in
    fewer folders first, then by each folder's name and the file's in turn, case ignored, then case counting. It reads
    the load folders one after another, the one whose files win first."""
    parts = relative.split("/")
    return len(parts), [(p.upper(), p) for p in parts]


def duplicate_defs(found, version, folders, defs):
    """Each `defName` given twice for one type of Def among the files the game loads from these folders."""
    seen = {}
    for path, entries in found.loaded(version, folders, defs).values():
        for tag, name, node in entries:
            if (tag, name) in seen:
                first = seen[(tag, name)]
                found.note(version, path, node.line,
                     f"the {tag} {name} is defined twice, first in {first[0]}:{first[1]}", [first[0]])  # fmt: skip
            else:
                seen[(tag, name)] = (path, node.line)


def injection_targets(found, version, folders, defs, injections, fields):
    """For mods that declare a closed set of simple local fields, check the type, Def and field together.
    An inherited, patched or external field need not appear in the mod's XML, so this is opt-in."""
    targets = {}
    for path, entries in found.loaded(version, folders, defs).values():
        for tag, name, node in entries:
            targets[(tag, name)] = path, node
    for path, tag, entries in found.loaded(version, folders, injections).values():
        if tag not in fields:
            found.note(
                version, path, 1, f"{tag} isn't a type in translations.def_fields"
            )
            continue
        for key, line in entries:
            name, _, field = key.partition(".")
            if (tag, name) not in targets:
                found.note(
                    version, path, line, f"{key} refers to an unknown local {tag}"
                )
                continue
            source, node = targets[(tag, name)]
            if field not in fields[tag]:
                found.note(
                    version,
                    path,
                    line,
                    f"{key} isn't a translated field of {tag} (expected {', '.join(fields[tag])})",
                    [source],
                )
            elif node.find(field) is None:
                found.note(
                    version, path, line, f"{key} has no <{field}> in {source}", [source]
                )


def translations(found, version, folders, keyed, gender_arguments=()):
    """Each translation's keys and arguments against English's, among the Keyed files the game loads from these
    folders. keyed gives each file's (folder, path in it) and (path, language, {key: (text, line)})."""
    languages, paths = {}, {}
    for path, language, keys in found.loaded(version, folders, keyed).values():
        merged = languages.setdefault(language, {})
        paths.setdefault(language, set()).add(path)
        for key, (text, line) in keys.items():
            merged.setdefault(key, (text, path, line))
    english = languages.get("English", {})
    for language, keys in sorted(languages.items()):
        if language == "English" or not keys:
            continue
        if not english:
            _, path, line = min(keys.values(), key=lambda e: (e[1], e[2]))
            found.note(version, path, line,
                 f"a {language} translation with no English to follow", paths[language])  # fmt: skip
            continue
        for key, (text, path, line) in sorted(keys.items()):
            if key not in english:
                found.note(version, path, line, f"{key} isn't an English key", paths["English"])  # fmt: skip
                continue
            if UNTRANSLATED in (text, english[key][0]):
                continue  # reported already
            wanted = arguments(english[key][0], gender_arguments)
            given = arguments(text, gender_arguments)
            if given - wanted:
                found.note(version, path, line,
                     f"{key} uses arguments English doesn't: {', '.join(sorted(given - wanted))}",
                     [english[key][1]])  # fmt: skip
            if wanted - given:
                found.note(version, path, line,
                     f"{key} leaves out English's arguments: {', '.join(sorted(wanted - given))}",
                     [english[key][1]])  # fmt: skip


def named_by(node):
    """The name the game gives a Def with no `defName`, from another of its fields; "" when it takes it from a parent,
    unknown here, and None when it gives none."""
    if node.tag not in NAMED_BY:
        return None
    field, make = NAMED_BY[node.tag]
    value = node.find(field)
    if value is not None and value.text:
        return make(value.text)
    return "" if node.attrs.get("ParentName") else None


def spaced(value, where):
    return f"{value!r} {where} has spaces or line breaks around it, which the game keeps, so it names no mod"


class Placeholder:
    """A {...} in a text, as the game reads it: a function, as {lookup: ...}, with its name and arguments, or an
    argument, as {PAWN_definite} or {COUNT_multiple ? times : time}, with its name, sub-symbol and options."""

    __slots__ = (
        "function",
        "inside",
        "label",
        "name",
        "options",
        "question",
        "sub",
        "under",
    )

    def __init__(self):
        self.function, self.question, self.under = False, False, False
        self.inside = self.label = self.name = self.options = self.sub = ""

    def is_gender_argument(self, names):
        return self.under and f"{self.label}_{self.sub}" in names


def read_placeholder(text, start, found, problems):
    """Reads the {...} at start as the game's GrammarResolverSimple does, adding it, and those nested in its options
    or arguments, to found. Returns where it ends, after its }, or None if it isn't closed."""
    size = len(text)
    i = start + 1
    # {{...}: the game shows the text up to the } as it is.
    if i < size and text[i] == "{":
        end = text.find("}", i)
        return None if end < 0 else end + 1
    here = Placeholder()
    # A function's name ends at a :, which must come before any {, }, ? or a space after the name.
    j, begun = i, False
    while j < size and text[j] not in "{}?" and not (text[j] == " " and begun):
        if text[j] == ":":
            here.function, here.name, i = True, text[i:j], j + 1
            break
        begun = begun or text[j] != " "
        j += 1
    while i < size and text[i] != "}":
        c = text[i]
        if c == "{":
            if here.function or here.question:
                end = read_placeholder(text, i, found, problems)
                if end is None:
                    return None
                if here.function or here.sub.rstrip(" ") == "replace":
                    here.options += NESTED
                i = end
                continue
            problems.append(
                f"a {{ inside {{{text[start + 1 :].split('}')[0]}}}, where the game reads one only in a choice's"
                " options or a function's arguments"
            )
        elif here.function:
            here.options += c
        elif c == "_" and not here.under:
            here.under = True
        elif c == "?" and not here.question:
            here.question = True
        elif here.question:
            here.options += c
        elif here.under:
            here.sub += c
        else:
            here.label += c
        i += 1
    if i >= size:
        return None
    here.inside = text[start + 1 : i]
    if here.question:
        here.sub = here.sub.rstrip(" ")
    found.append(here)
    return i + 1


def placeholders(text):
    """Each {...} in a text, nested ones too, as the game reads them; and what in the text it can't read."""
    found, problems = [], []
    i = 0
    while i < len(text):
        if text[i] == "}":
            problems.append("a } with no { before it")
            i += 1
        elif text[i] == "{":
            end = read_placeholder(text, i, found, problems)
            if end is None:
                problems.append("a { that isn't closed")
                break
            if text.startswith("{{", i) and text.startswith("}", end):
                end += 1  # {{0}} shows as {0}
            i = end
        else:
            i += 1
    return found, problems


def grammar_problems(text, gender_arguments=()):
    """What in a translated text the game can't read as an argument, as {NAME} or {NAME_definite}, a choice, as
    {COUNT_multiple ? times : time}, or a function, as {lookup: ...}. The game keeps the spaces in an argument's name
    and sub-symbol, but for those before a ?, and in a function's name."""
    found, problems = placeholders(text)
    for here in found:
        shown = f"{{{here.inside}}}"
        if here.function:
            if not here.name.strip():
                problems.append(f"{shown} gives a function no name")
            elif here.name != here.name.strip():
                problems.append(
                    f"{shown}: the game reads the function's name with the space before it"
                )
        elif not here.inside.strip():
            problems.append("an empty {}")
        elif not (
            ARGUMENT_NAME.fullmatch(here.label) or ARGUMENT_NUMBER.fullmatch(here.label)
        ):
            if ARGUMENT_NAME.fullmatch(here.label.strip()):
                problems.append(
                    f"{shown}: the game reads the argument's name with its spaces, as {here.label!r}"
                )
            elif re.fullmatch(r"\s*[A-Za-z][A-Za-z0-9]*\s+:.*", here.inside, re.DOTALL):
                problems.append(
                    f"{shown}: the game reads a function only with the : right after its name"
                )
            else:
                problems.append(f"{shown} isn't an argument, a choice or a function")
        elif here.under and not SUB_SYMBOL.fullmatch(here.sub):
            if SUB_SYMBOL.fullmatch(here.sub.strip()):
                problems.append(
                    f"{shown}: the game reads the sub-symbol with its spaces, as {here.sub!r}"
                )
            else:
                problems.append(f"{shown} isn't an argument, a choice or a function")
        elif here.question:
            choice = "gender" if here.is_gender_argument(gender_arguments) else here.sub
            if choice not in CHOICES:
                continue
            choices = CHOICES[choice]
            count = here.options.count(":") + 1
            if count == 1:
                problems.append(f"{shown} has a ? with no : after it")
            elif count not in choices:
                wanted = " or ".join(str(n) for n in choices)
                problems.append(
                    f"{shown} gives {count} options, where {choice} takes {wanted}"
                )
    return problems


def replacement_problem(shown, values):
    """RimWorld calls String.Replace with the first match. Only the new text may be empty."""
    for value in values:
        if value == NESTED:
            continue  # The pair itself comes from a nested argument.
        match = REPLACEMENT.search(value)
        if not match:
            value = value.replace(NESTED, "{...}")
            return f'{shown}: replace takes "old"-"new" after its first argument, not {value!r}'
        if not match["old"]:
            return f"{shown}: replace needs nonempty text to search for"
    return None


def function_problem(here):
    """Why the game shows nothing for a function in a text, or None."""
    shown = f"{{{here.inside}}}"
    given = [a.strip(" ") for a in here.options.split(";")]
    if here.name == "lookup":
        if len(given) not in (2, 3):
            return f"{shown} gives {len(given)} argument{'s' if len(given) > 1 else ''}, where lookup takes 2 or 3"
        if (
            len(given) == 3
            and NESTED not in given[2]
            and not re.fullmatch(r"\+?[0-9]+", given[2])
        ):
            return (
                f"{shown}: lookup's third argument is a whole number, not {given[2]!r}"
            )
    elif here.name == "replace":
        return replacement_problem(shown, given[1:])
    elif here.name != "Key":  # a key binding, as {Key:Cancel}
        return (
            f"{shown}: the game has no function {here.name}, so it shows nothing there"
        )
    return None


def symbol_problems(text, language, gender_arguments=()):
    """The sub-symbols and functions in a text the game doesn't know or can't use in this language. What isn't
    written as an argument or a function is left to `grammar_problems`. The kind of each argument isn't known here,
    so a sub-symbol is wrong only when no kind has it. `gender_arguments` names those the code gives with an underscore
    in the name, as {LOVER_sex ? he : she}."""
    problems = []
    for here in placeholders(text)[0]:
        shown = f"{{{here.inside}}}"
        if here.function:
            if here.name.strip() and here.name == here.name.strip():
                problems.append(function_problem(here))
            continue
        if (
            not here.sub
            or not SUB_SYMBOL.fullmatch(here.sub)
            or here.is_gender_argument(gender_arguments)
        ):
            continue
        if here.sub not in SUB_SYMBOLS:
            problems.append(
                f"{shown}: the game knows no {here.sub} for any argument, so it shows nothing there"
            )
        elif here.sub == "replace" and here.question:
            values = [a.strip(" ") for a in here.options.split(":")]
            problems.append(replacement_problem(shown, values))
        elif here.sub in NUMBER_CASES:
            count = here.options.count(":") + 1 if here.question else 0
            if short_language(language) != NUMBER_CASE_LANGUAGE:
                problems.append(
                    f"{shown}: the game has {here.sub} only in {NUMBER_CASE_LANGUAGE}, so it shows nothing there"
                )
            elif count != NUMBER_CASE_FORMS:
                problems.append(
                    f"{shown} gives {count} forms, where {here.sub} takes {NUMBER_CASE_FORMS}"
                )
    return [p for p in problems if p]


def broken_line(raw):
    """Whether a text is broken over lines in the XML in a way that shows in the game, which keeps each line's indent
    and whatever is around the text. A break alone is left out, as some texts have one on purpose."""
    around = raw[: len(raw) - len(raw.lstrip())] + raw[len(raw.rstrip()) :]
    return bool(raw.strip()) and ("\n" in around or re.search(r"\n[ \t]", raw))


BROKEN_LINE = (
    "is broken over lines in the XML, and the game shows the line breaks and the spaces around them: write it on"
    " one line, with \\n for a line break"
)


# ----- Language folders


def short_language(name):
    """A language folder's name up to the bracket, as `German` for `German (Deutsch)`."""
    return name.partition("(")[0].strip()


def language_file_problem(parts):
    """Why the game never reads a file in a language's folder, or reads it only on some systems, given its path there
    as parts: (the folder or file the problem is about, as a number of parts, and why), or None if it reads it."""
    top, name = parts[0], parts[-1]
    if len(parts) == 1:
        for known in LANGUAGE_FILES:
            if name.lower() == known.lower():
                return (
                    None if name == known else (1, f"the game reads it only as {known}")
                )
        return 1, (
            f"the game never reads {name} here: texts go in {' or '.join(LANGUAGE_FOLDERS[:2])}"
        )
    if new := OLD_LANGUAGE_FOLDERS.get(top):
        return 1, (
            f"the game's old name for {new}, which it reports as an error, and it skips any {new} beside it:"
            f" rename the folder to {new}"
        )
    if top not in LANGUAGE_FOLDERS:
        for known in LANGUAGE_FOLDERS:
            if top.lower() == known.lower():
                return 1, f"Linux finds the folder only as {known}: rename it"
        return 1, f"the game never reads a folder {top} here"
    if top == "WordInfo":
        inner = "/".join(parts[1:])
        if parts[1].lower() == "gender" and len(parts) == 3:
            for known in GENDER_FILES:
                if name.lower() == known.lower():
                    right = f"Gender/{known}"
                    return None if inner == right else (3, f"Linux finds it only as WordInfo/{right}")  # fmt: skip
        if name.lower().endswith(".txt"):
            if inner == inner.lower():
                return None  # a table for the lookup function, which may be in a folder
            if parts[1] == "Gender":
                return len(parts), (
                    f"the game reads only {', '.join(GENDER_FILES)} in WordInfo/Gender"
                )
            return len(parts), (
                f"the game looks a table up by its name in lower case, so Linux doesn't find it: rename it to"
                f" WordInfo/{inner.lower()}"
            )
        return len(parts), "the game reads only .txt files in WordInfo"
    if top == "Backstories":
        if parts == ["Backstories", "Backstories.xml"]:
            return None
        return len(parts), "the game reads only Backstories.xml in Backstories"
    suffix = ".txt" if top == "Strings" else ".xml"
    if not name.endswith(suffix):
        return len(parts), f"the game reads only {suffix} files in {top}"
    if top != "Keyed" and len(parts) == 2:
        inside = "a folder named for the type of Def" if top == "DefInjected" else "a folder of its own"  # fmt: skip
        return 2, f"the game reads it only in {inside} in {top}"
    return None


def def_type_problem(name, local):
    """Why the game doesn't find the type of Def a DefInjected folder names, or None. It ignores the name's case, and
    leaves off the last letter when it finds none, for a plural. A name with a dot, as a mod's own type has, can't be
    checked here, nor can one of a type in local, those the Defs here use."""
    known = {t.lower(): t for t in DEF_TYPES | local}
    if "." in name or name.lower() in known:
        return None
    if len(name) > 3 and (found := known.get(name[:-1].lower())):
        if name[-1] in "sS":
            return None
        return f"the game reads {name} as {found} only because it leaves off a last letter it can't use: rename the folder to {found}"
    return (
        f"no type of Def is named {name}, so the game skips the folder; another mod's type needs its namespace, as"
        " Namespace.TypeDef"
    )


def arguments(text, gender_arguments=()):
    """The arguments a text uses, by name, without the grammar after an underscore ({PAWN_definite} is PAWN), and
    without functions: a translation may use other grammar and functions, in another order."""
    found, _ = placeholders(text)
    names = set()
    for here in found:
        if here.function:
            continue
        if here.is_gender_argument(gender_arguments):
            names.add(f"{here.label}_{here.sub}")
        elif ARGUMENT_NAME.fullmatch(here.label):
            names.add(here.label)
        elif ARGUMENT_NUMBER.fullmatch(here.label):
            names.add(str(int(here.label)))
    return names


# ----- Files


def listed_files(root):
    """The files git lists, committed or not, but for those it ignores; outside a repository, every file but hidden
    ones and build output."""
    done = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
        capture_output=True,
        check=False,
    )
    if done.returncode == 0:
        names = [os.fsdecode(n) for n in done.stdout.split(b"\0") if n]
        return sorted({n for n in names if (Path(root) / n).is_file()})
    files = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("bin", "obj")]
        files += [
            os.path.relpath(os.path.join(folder, n), root).replace(os.sep, "/")
            for n in names
        ]
    return sorted(files)


def version_of(path, data):
    """The <Version> a project file gives, which must be given once."""
    root = parse(data)
    found = [n for n in walk(root) if n.tag == "Version"]
    if len(found) != 1:
        raise Malformed(root.line, f"<Version> is given {len(found)} times, not once")
    return found[0].text


def walk(node):
    yield node
    for child in node.children:
        yield from walk(child)


def from_root(root, given):
    """A path given on the command line, absolute or from root, as a path from root, as git lists files: "." for
    root itself, and "../" first for one outside it."""
    path = Path(given) if Path(given).is_absolute() else Path(root) / given
    return Path(os.path.relpath(path.resolve(), Path(root).resolve())).as_posix()


def selection(root, paths, files):
    """The files and folders paths name, from root, as prefixes of the files' paths ("" for all of them)."""
    selected = []
    for given in paths:
        path = Path(given) if Path(given).is_absolute() else Path(root) / given
        if not path.exists():
            raise ValueError(f"{given} doesn't exist")
        relative = from_root(root, given)
        if relative == ".." or relative.startswith("../"):
            raise ValueError(f"{given} is outside {Path(root).resolve()}")
        prefix = "" if relative == "." else relative
        if prefix and not any(
            (f == prefix or f.startswith(prefix + "/"))
            and Path(f).suffix.lower() in XML_SUFFIXES
            for f in files
        ):
            if prefix in files:
                raise ValueError(
                    f"{given} isn't a file the check reads: XML, a project file or a stylesheet"
                )
            raise ValueError(
                f"{given} holds no file the check reads; git may ignore it"
            )
        selected.append(prefix)
    return selected


def mod_folders(files):
    """Each mod's folder, "." for the repository's root, with its About.xml: a file About/About.xml, its name's case
    ignored, as the game finds it."""
    found = {}
    for name in files:
        parts = name.split("/")
        if (
            len(parts) >= 2
            and parts[-2] == "About"
            and parts[-1].lower() == "about.xml"
        ):
            folder = "/".join(parts[:-2]) or "."
            if folder not in found or parts[-1] == "About.xml":
                found[folder] = name
    return found


def skipped_by_game(name, prefixes):
    """Whether the game skips a file in a mod's Defs or Patches: one whose name starts with a dot, as macOS `._`
    files do."""
    parts = name.split("/")
    return (
        parts[-1].startswith(".")
        and any(p in ("Defs", "Patches") for p in parts[:-1])
        and any(name.startswith(p) for p in prefixes)
    )


def content_place(relative, folders):
    """Where a mod's file is among the folders the game may load its files from: (folder, path in it), that path
    starting with Defs, Patches or Languages; None for a file in none of them."""
    best = None
    for folder in folders:
        if folder and not relative.startswith(folder + "/"):
            continue
        rest = relative[len(folder) + 1 :] if folder else relative
        if (
            "/" in rest
            and (rest.split("/")[0] in CONTENT or rest.lower().startswith("languages/"))
            and (best is None or len(folder) > len(best[0]))
        ):
            best = (folder, rest)
    return best


def check(
    root=".",
    paths=None,
    mod=None,
    version_files=(),
    *,
    translations_config=None,
    approved_files=None,
    metadata=None,
    report=None,
):
    """Every problem in the repository at root, as (path, line, message). paths limits the problems to those in
    these files and folders, while every file is still read, so that a mod's files are checked together."""
    root = Path(root)
    files = listed_files(root)
    selected = selection(root, paths, files) if paths else [""]
    abouts = mod_folders(files)
    mods = sorted(abouts)
    prefixes = ["" if m == "." else m + "/" for m in mods]
    if mod is not None:
        mod = from_root(root, mod)
        if mod not in abouts:
            raise ValueError(f"{mod} has no About/About.xml")
    overlay = {}
    if translations_config and translations_config.test_languages:
        base = translations_config.test_languages + "/"
        overlay = {
            name: "Languages/" + name[len(base) :]
            for name in files
            if name.startswith(base) and name.lower().endswith(".xml")
        }
        if not overlay:
            raise ValueError(
                f"translations.test_languages names {base} with no XML files"
            )
        prefixes.append(base)
    checker = Checker()
    parsed = {}
    for name in files:
        suffix = Path(name).suffix.lower()
        if suffix not in XML_SUFFIXES or skipped_by_game(name, prefixes):
            continue
        data = (root / name).read_bytes()
        encoding = (
            encoding_of(data) if any(name.startswith(p) for p in prefixes) else "UTF-8"
        )
        if encoding != "UTF-8":
            checker.add(
                name, 1, f"the file is in {encoding}, not UTF-8 as the game reads it"
            )
        try:
            parsed[name] = parse(data)
        except Malformed as e:
            checker.add(name, e.line, str(e))
            continue
        declared = declared_encoding(data)
        if (
            encoding == "UTF-8"
            and declared
            and declared.lower() not in ("utf-8", "utf8")
        ):
            checker.add(
                name,
                1,
                f"the encoding is {declared}, not UTF-8 as the game reads it",
            )
        expected = ROOTS.get(suffix)
        tag = parsed[name].tag
        if expected and tag != expected:
            checker.add(
                name, parsed[name].line, f"the root is <{tag}>, not <{expected}>"
            )
        if suffix in (".xsl", ".xslt") and tag.split(":")[-1] not in (
            "stylesheet",
            "transform",
        ):
            checker.add(
                name, parsed[name].line, f"the root is <{tag}>, not an XSL stylesheet"
            )

    # The types the Defs here use, those of a mod's own among them.
    local_types = {
        child.tag
        for node in parsed.values()
        if node.tag == "Defs"
        for child in node.children
    }
    versions_by_mod = {}
    version_paths = {}  # the files each mod's versions come from
    for folder in mods:
        prefix = "" if folder == "." else folder + "/"
        inside = [f[len(prefix) :] for f in files if f.startswith(prefix)]
        top = {f.split("/")[0] for f in inside if "/" in f}
        # The game finds LoadFolders.xml with its name's case ignored, as it does About.xml.
        load_folders_file = next(
            (f for f in sorted(inside, key=lambda f: f != "LoadFolders.xml") if f.lower() == "loadfolders.xml"),
            None,
        )  # fmt: skip
        entries = {}
        if load_folders_file and prefix + load_folders_file in parsed:
            name = prefix + load_folders_file
            entries = checker.load_folders(name, parsed[name], prefix, files)
        versions = {}
        version_paths[folder] = []
        supported = []
        if abouts[folder] in parsed:
            name = abouts[folder]
            # The version folders must be supported versions, unless LoadFolders.xml picks the folders, which may be
            # any.
            version_folders = (
                set()
                if load_folders_file
                else {f for f in top if GAME_VERSION.fullmatch(f)}
            )
            _, version, supported = checker.about(name, parsed[name], version_folders)
            versions["About/About.xml <modVersion>"] = version
            version_paths[folder].append(name)
        if prefix + "About/Manifest.xml" in parsed:
            name = prefix + "About/Manifest.xml"
            versions["About/Manifest.xml <version>"] = checker.manifest(
                name, parsed[name]
            )
            version_paths[folder].append(name)
        # Every folder some version may load the files of, so that each file is checked by where it is in one.
        candidates = {"", "Common"} | {f for f in top if GAME_VERSION.fullmatch(f)}
        for listed in entries.values():
            candidates |= {
                f for f, _ in map(load_folder, (t for t, _ in listed)) if f is not None
            }
        defs, keyed, keyed_folders, injected, injections = {}, {}, {}, {}, {}
        content = {
            prefix + relative: content_place(relative, candidates)
            for relative in inside
        }
        if folder == mod:
            # The harness is a separate mod, loaded after this one. Check its translations against
            # this mod, without overriding a shipped translation or supplying any missing English.
            content.update({name: (None, rest) for name, rest in overlay.items()})
        settings = translations_config if folder == mod else None
        added = checker.language_folders(
            [
                (name, *place)
                for name, place in content.items()
                if place is not None and place[1].lower().startswith("languages/")
            ],
            local_types,
            settings is not None and settings.def_fields,
        )
        for name, place in content.items():
            node = parsed.get(name)
            if node is None or place is None:
                continue
            where, rest = place
            parts = rest.split("/")
            if parts[0] in ("Defs", "Patches") and rest.endswith(".xml"):
                if node.doctype is not None:
                    checker.add(
                        name,
                        node.doctype,
                        "the file has a <!DOCTYPE>, which the game refuses in Defs and Patches, so it skips the file",
                    )
                if parts[0] == "Defs":
                    defs[(where, rest)] = (name, checker.defs(name, node))
                else:
                    checker.patches(name, node)
            elif parts[0] == "Languages" and len(parts) >= 4 and parts[2] == "Keyed":
                own = checker.keyed(
                    name,
                    node,
                    keyed_folders.setdefault((where, parts[1]), {}),
                    None if parts[1] in added else parts[1],
                    settings.gender_arguments if settings else (),
                )
                if settings and where is not None and parts[1] == "English":
                    for key, (_, line) in own.items():
                        if not key.startswith(settings.key_prefix):
                            checker.add(
                                name,
                                line,
                                f"{key} doesn't start with {settings.key_prefix}, the prefix in"
                                " translations.key_prefix, so it could replace a text of the game or another mod",
                            )
                if where is not None:
                    keyed[(where, rest)] = (name, parts[1], own)
                elif parts[1] != "English":
                    keyed[(where, name)] = (name, "test " + parts[1], own)
            elif (
                parts[0] == "Languages"
                and len(parts) >= 5
                and parts[2] == "DefInjected"
            ):
                targets = checker.def_injected(
                    name, node, injected.setdefault((where, parts[1], parts[3]), {})
                )
                injections[(where, rest if where is not None else name)] = (
                    name,
                    parts[3],
                    targets,
                )
        # The checks across files, among those the game loads for each supported version.
        loads = {v: folders_for(v, top, entries) for v in supported or [None]}
        about = abouts[folder]
        reviewed = metadata if folder == mod else None
        if reviewed:
            checker.publication(prefix, about, parsed, reviewed)
        if about in parsed:
            checker.images(
                root,
                about,
                parsed[about].find("modIconPath"),
                inside,
                loads,
                approved_files if folder == mod else None,
                reviewed.preview_ratio if reviewed else None,
                report,
            )
        found = Found()
        for version, loaded in loads.items():
            # A folder that only other mods' being active, or not, loads is checked with the folders always loaded,
            # not with another such folder, which may never load with it.
            for extra in [None] + [f for f, conditional in loaded if conditional]:
                chosen_folders = [
                    f for f, conditional in loaded if not conditional or f == extra
                ]
                duplicate_defs(found, version, chosen_folders, defs)
            # None is the test overlay, which loads in every version.
            folders = [f for f, _ in loaded] + [None]
            translations(
                found,
                version,
                folders,
                keyed,
                settings.gender_arguments if settings else (),
            )
            if folder == mod and translations_config and translations_config.def_fields:
                injection_targets(
                    found,
                    version,
                    folders,
                    defs,
                    injections,
                    translations_config.def_fields,
                )
        checker.across_versions(found)
        versions_by_mod[folder] = versions

    if version_files:
        if mod is None:
            if len(mods) != 1:
                raise ValueError(
                    f"give --mod: there are {len(mods)} folders with About/About.xml, {', '.join(mods)}"
                )
            mod = mods[0]
        versions = versions_by_mod[mod]
        for given in version_files:
            # From root, as the selection is, so that naming the file finds a problem with its version.
            name = from_root(root, given)
            try:
                data = (root / given).read_bytes()
            except OSError as e:
                raise ValueError(f"{given} can't be read: {e.strerror}") from None
            version_paths[mod].append(name)
            try:
                versions[f"{name} <Version>"] = version_of(name, data)
            except Malformed as e:
                checker.add(name, e.line, str(e))
    for folder, versions in versions_by_mod.items():
        given = {where: v for where, v in versions.items() if v is not None}
        where = abouts[folder]
        if len(set(given.values())) > 1:
            listed = "; ".join(
                f"{w}: {v if v is not None else 'none'}" for w, v in versions.items()
            )
            checker.add(
                where, 1, f"the version differs: {listed}", also=version_paths[folder]
            )
        elif given and len(given) < len(versions):
            missing = ", ".join(w for w, v in versions.items() if v is None)
            value = next(iter(given.values()))
            checker.add(
                where,
                1,
                f"the version, {value}, isn't given in {missing}",
                also=version_paths[folder],
            )

    def chosen(path, related):
        """Whether a problem at path, also involving the related files and folders, is in the selection."""
        return any(
            not w
            or path == w
            or path.startswith(w + "/")
            or any(
                r == w or r.startswith(w + "/") or w.startswith(r + "/")
                for r in related
            )
            for w in selected
        )

    problems = {p[:3] for p in checker.problems if chosen(p[0], p[3])}
    return sorted(problems, key=lambda p: (p[0], p[1], p[2]))


def main(argv=None, *, translations_config=None, approved_files=None, metadata=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="files and folders to check (default: all)",
    )
    parser.add_argument("--mod", help="the mod folder the version files belong to")
    parser.add_argument(
        "--version-file",
        action="append",
        default=[],
        metavar="FILE",
        help="a .csproj or .props whose <Version> is the mod's",
    )
    args = parser.parse_args(argv)
    try:
        problems = check(
            ".",
            args.paths,
            args.mod,
            args.version_file,
            translations_config=translations_config,
            approved_files=approved_files,
            metadata=metadata,
            report=print if not args.paths else None,
        )
    except ValueError as e:
        print(f"xmlcheck: {e}", file=sys.stderr)
        return 2
    for path, line, message in problems:
        print(f"{path}:{line}: {message}")
    print(f"xmlcheck: {len(problems)} problem(s)", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    # This checker also runs as a single file outside the shared checkout.
    if sys.version_info < (3, 14):  # noqa: UP036 - report an unsupported interpreter
        print(
            f"XML checks require Python 3.14 or later. Running {sys.version.split()[0]}.",
            file=sys.stderr,
        )
        sys.exit(2)
    sys.exit(main())
