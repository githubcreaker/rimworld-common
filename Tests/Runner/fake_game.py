#!/usr/bin/env python3
"""Stand-in for the game in a temporary installation. Derive the evidence from the files it was given."""

import hashlib
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path


def fake():
    args = dict(arg[1:].split("=", 1) for arg in sys.argv[1:] if "=" in arg)
    tag = os.environ["FAKE_TAG"]
    scenario = args[tag.lower()]
    run_id = args[tag.lower() + "run"]
    savedata = Path(args["savedatafolder"])
    mods = Path(__file__).parents[2] / "Mods"
    active = [
        li.text or ""
        for li in ET.parse(savedata / "Config/ModsConfig.xml").findall("activeMods/li")
    ]
    folders = {}
    for path in mods.glob("*/About/About.xml"):
        pid = (ET.parse(path).findtext("packageId") or "").lower()
        if pid in folders:
            raise ValueError(f"Duplicate mod {pid}")
        folders[pid] = path.parents[1]
    for pid in active:
        if not pid.startswith("ludeon.") and pid not in folders:
            raise ValueError(f"No staged mod {pid}")
    pid = os.environ["FAKE_PACKAGE"].lower()
    dll = folders[pid] / os.environ["FAKE_DLL"] if pid in active else "none"
    if isinstance(dll, Path) and not dll.is_file():
        raise ValueError(f"Missing {dll}")
    field = os.environ["FAKE_FIELD"]
    alt = os.environ["FAKE_FORMAT"] == "test"
    stamp = "2026-01-01 00:00:00.000"
    info = f"{stamp} INFO [Verse] "
    prefix = f"{info}[{tag}] "
    mode = os.environ.get("FAKE_MODE", "")
    if mode == "wrong-mods":
        active.pop()
    # A hook may delete the preferences, which the game can do without.
    prefs = savedata / "Config/Prefs.xml"
    language = (
        prefs.is_file() and ET.parse(prefs).findtext("langFolderName") or "English"
    )
    # A harness can change the language at the main menu. The run ID starts with the configuration and scenario.
    switched = json.loads(os.environ.get("FAKE_LANGUAGES", "{}"))
    name = run_id.rsplit("-", 2)[0]
    language = switched.get(name) or language
    if mode == "wrong-language":
        language = "English"
    start = f"{prefix}start scenario={scenario} run={run_id}"
    if not alt:
        start += " mods=" + ",".join(active)
    log = Path(os.environ["LOG_DIR"]) / "Player.log"
    with log.open("w", encoding="utf-8") as f:
        print(info + "Command line arguments: " + " ".join(sys.argv[1:]), file=f)
        print(info + "Initializing new game with mods:", file=f)
        for mod in active:
            print("  - " + mod, file=f)
        print(info + "Finished reading mods", file=f)
        if mode in ("wrong-mods", "no-start"):
            f.flush()
            time.sleep(30)
            return
        for save in sorted(savedata.glob("Saves/*")):
            print(prefix + f"found {save.name}: {save.read_text()}", file=f)
        print(start + f" {field}={dll}", file=f)
        print(prefix + f"LANGUAGE active={language} run={run_id}", file=f)
        if mode == "missing-reference":
            saves = savedata / "Saves"
            saves.mkdir(exist_ok=True)
            warning = f"{stamp}  WARN [Verse] "
            if scenario == "save":
                (saves / "Test colony.rws").write_bytes(
                    b"<savegame><otherPawn>Thing_Human4415</otherPawn>\r\n"
                    + f"<mods>{','.join(active)}</mods></savegame>".encode()
                )
                (saves / "Other.rws").write_text(
                    "<otherPawn>Thing_Human44150</otherPawn>"
                )
                print(
                    warning
                    + "Object with load ID Thing_Human4415 is referenced (xml node name: otherPawn) but is not deep-saved. This will cause errors during loading.",
                    file=f,
                )
            else:
                (saves / "Other.rws").write_text("changed during load")
                print(info + "Loading game from file Test colony with mods:", file=f)
                print(
                    warning
                    + "Could not resolve reference to object with loadID Thing_Human4415 of type Verse.Pawn.",
                    file=f,
                )
                print(
                    warning
                    + 'Pawn Paulo has relation "Lover" with null pawn after loading. This means that we forgot to serialize pawns somewhere.',
                    file=f,
                )
        if mode == "hang":
            f.flush()
            time.sleep(30)
            return
        if mode == "checks":
            print(prefix + "PASS loaded the fixture", file=f)
            print(prefix + "SKIP optional: not active", file=f)
            print(prefix + "NOTE coverage: one extra def", file=f)
            print(prefix + "coverage: 9 defs", file=f)
            print(prefix + "FAIL check-the-save: bad save", file=f)
            print(prefix + f"RESULT FAIL scenario={scenario} checks=1", file=f)
            return
        errors = json.loads(os.environ["FAKE_ERRORS"]).get(scenario, [])
        loaded = {pid.lower() for pid in active}
        for rule in json.loads(os.environ.get("FAKE_ERROR_RULES", "[]")):
            required = {pid.lower() for pid in rule.get("requires", [])}
            excluded = {pid.lower() for pid in rule.get("excludes", [])}
            if required <= loaded and not excluded & loaded:
                errors.append(rule["message"])
        for error in errors:
            print(f"{stamp} ERROR [Verse] {error}", file=f)
        print(prefix + ("TEST smoke PASS: ok" if alt else "PASS smoke"), file=f)
        following = args.get(tag.lower() + "next")
        suffix = f" run={run_id}" if following else ""
        if mode == "first-skip" and following:
            print(
                prefix + f"RESULT SKIP scenario={scenario}{suffix} : needs a DLC",
                file=f,
            )
            print(prefix + f"BATCH END run={run_id}", file=f)
            return
        if mode == "first-fail" and following:
            # As TestBatch ends the batch when the first scenario fails.
            print(prefix + "FAIL smoke: broken", file=f)
            print(prefix + f"RESULT FAIL scenario={scenario}{suffix} checks=1", file=f)
            print(prefix + f"BATCH END run={run_id}", file=f)
            # The game may rewrite its own config, which the next process must not inherit.
            (savedata / "Config/ModsConfig.xml").write_text(
                "left by the first scenario"
            )
            return
        print(prefix + f"RESULT PASS scenario={scenario}{suffix} checks=1", file=f)
        if following:
            if mode == "partial":
                sys.exit(3)
            if mode == "stall":
                f.flush()
                time.sleep(30)
                return
            if mode == "slow":
                f.flush()
                time.sleep(1.5)
            if mode == "between":
                print(f"{stamp} ERROR [Verse] transition failed", file=f)
            run_id += ".2"
            print(prefix + f"NEXT scenario={following} run={run_id}", file=f)
            if path := args.get(tag.lower() + "settingsfile"):
                settings = Path(path)
                if mode == "restore-settings":
                    settings.write_bytes(b"first scenario")
                digest = (
                    hashlib.sha256(settings.read_bytes()).hexdigest().upper()
                    if settings.exists()
                    else "absent"
                )
                print(prefix + f"SETTINGS run={run_id} sha256={digest}", file=f)
                if mode == "restore-settings":
                    settings.unlink()
                elif mode == "write-settings":
                    settings.write_bytes(b"second scenario")
            if mode == "transition":
                f.flush()
                time.sleep(30)
                return
            start = f"{prefix}start scenario={following} run={run_id}"
            if not alt:
                start += " mods=" + ",".join(active)
            print(start + f" {field}={dll}", file=f)
            language = switched.get(name + ".2") or language
            print(prefix + f"LANGUAGE active={language} run={run_id}", file=f)
            print(prefix + ("TEST second PASS: ok" if alt else "PASS second"), file=f)
            print(
                prefix + f"RESULT PASS scenario={following} run={run_id} checks=1",
                file=f,
            )
            if mode == "stall-end":
                f.flush()
                time.sleep(30)
                return
            print(prefix + f"BATCH END run={run_id}", file=f)
        if mode == "bad-exit":
            sys.exit(7)
        if mode == "no-exit":
            f.flush()
            time.sleep(30)


if __name__ == "__main__":
    fake()
