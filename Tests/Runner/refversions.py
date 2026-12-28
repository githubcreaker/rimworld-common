"""Check that a mod gives CodeQL the reference packages the shared workflow builds with.

Run it from the mod's root with RIMREF_VERSION and HARMONY_VERSION set, as in mod.yml.
"""

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

TARGETS = Path("Directory.Build.targets")
PACKAGES = {
    "krafs.rimworld.ref": "RIMREF_VERSION",
    "lib.harmony.ref": "HARMONY_VERSION",
}


def local(element):
    """An element's name without a namespace, which older MSBuild files declare."""
    return element.tag.rpartition("}")[2] if isinstance(element.tag, str) else ""


def references(text):
    """Each package the file references, in lower case as NuGet ignores case, with its version or None."""
    for element in ET.fromstring(text).iter():
        if local(element) == "PackageReference":
            version = element.get("Version") or next(
                (child.text for child in element if local(child) == "Version"), None
            )
            yield (
                (element.get("Include") or "").strip().lower(),
                (version or "").strip() or None,
            )


def problems(text, versions):
    """What differs from the workflow's versions, by package. A package the file leaves out is allowed."""
    return [
        f"{package} is {version or 'missing its version'} here, but {PACKAGES[package]}"
        f" in the shared workflow is {versions[package]}. Set both to the same version."
        for package, version in references(text)
        if package in versions and version != versions[package]
    ]


def main():
    missing = [name for name in PACKAGES.values() if not os.environ.get(name)]
    if missing:
        print(f"::error::Not set: {', '.join(missing)}")
        return 2
    if not TARGETS.is_file():
        print(
            f"::notice::No {TARGETS}, so CodeQL can't see RimWorld's or Harmony's types."
        )
        return 0
    versions = {package: os.environ[name] for package, name in PACKAGES.items()}
    try:
        text = TARGETS.read_bytes()
        found = problems(text, versions)
    except ET.ParseError as error:
        found = [f"This isn't valid XML: {error}"]
    for problem in found:
        print(f"::error file={TARGETS}::{problem}")
    if not found:
        used = {package for package, _ in references(text)}
        for package, version in versions.items():
            state = "matches" if package in used else "isn't referenced"
            print(f"{package} {version}: {state}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
