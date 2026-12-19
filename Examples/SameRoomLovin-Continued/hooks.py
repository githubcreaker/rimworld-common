"""Errors the Same Room Lovin' scenarios deliberately provoke, matched once before RESULT."""

import re

CLEANUP = re.compile(
    r"Exception in (JobDriver fixed tick|CheckCurrentToilEndOrFail) for pawn .+ "
    r"driver=JobDriver_Lovin_(Group_Primary|Group_Secondary|Standard) \(toilIndex=3\)( driver\.job=\(.*\))?"
)
POLYAMORY_ERROR = (
    "[Polyamory Beds (Vanilla Edition)] Patch operation Verse.PatchOperationSequence(count=4, "
    'lastFailedOperation=Verse.PatchOperationAttributeSet(/Defs/ThingDef [defName="SlabDoubleBed"])(Name)) failed'
)


def errors(launch, text, records):
    expected = []
    if launch.name in ("removal-load", "removal-prep-load"):
        expected = [
            r"Could not find class SameRoomLovin\.SRL_WorldComp ",
            r"SaveableFromNode exception: System\.ArgumentException: Can't load abstract class RimWorld\.Planet\.WorldComponent",
        ]
    if launch.name in ("polyamory", "allmods") and "Ideology" not in launch.dlcs:
        expected = [re.escape(POLYAMORY_ERROR) + "$"]
    problems = []
    cleanup = 0
    end = text.find("[SRLTEST] RESULT ")
    for index, (offset, lines) in enumerate(records):
        first = lines[0]
        # SRL rejects startup errors even locally. They cannot satisfy a scenario expectation.
        if index >= getattr(records, "early", 0) and (end == -1 or offset < end):
            if (
                launch.name == "reservations"
                and CLEANUP.fullmatch(first)
                and len(lines) > 1
                and lines[1].startswith("System.NullReferenceException: ")
            ):
                frame = next(
                    (s.strip() for s in lines if s.strip().startswith("at ")), ""
                )
                if re.match(r"at Verse\.AI\.Toil\.Cleanup[ (]", frame):
                    cleanup += 1
                    continue
            pattern = next((pat for pat in expected if re.match(pat, first)), None)
            if pattern:
                expected.remove(pattern)
                continue
        problems.append("Unexpected error: " + next((s for s in lines if s), "(empty)"))
    accepted = re.search(r"\[SRLTEST\] expected error records: (\d+)", text)
    if cleanup != (int(accepted[1]) if accepted else 0):
        problems.append(
            f"Harness and log disagree on cleanup errors ({cleanup} logged)"
        )
    return problems + ["Missing expected error: " + pat for pat in expected]


# Messages the stand-in must emit to exercise both removal checks.
FAKE_ERRORS = {
    name: [
        "Could not find class SameRoomLovin.SRL_WorldComp in save",
        "SaveableFromNode exception: System.ArgumentException: Can't load abstract class RimWorld.Planet.WorldComponent",
    ]
    for name in ("removal-load", "removal-prep-load")
}

# `allmods` shares the reload harness. The patch depends on the actual mod set.
FAKE_ERROR_RULES = [
    {
        "requires": ["Meltup.PolyamoryBeds.Vanilla"],
        "excludes": ["ludeon.rimworld.ideology"],
        "message": POLYAMORY_ERROR,
    }
]
