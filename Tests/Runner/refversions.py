"""Read the shared build versions and check each package a mod uses for CodeQL."""

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

SHARED = Path(__file__).resolve().parents[1] / "CodeQL.targets"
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


def shared_versions():
    """Only literal NuGet versions from the pinned checkout may enter the workflow."""
    versions = {}
    for package, version in references(SHARED.read_bytes()):
        if package not in PACKAGES or package in versions:
            raise ValueError(f"Unexpected or duplicate package: {package}")
        if not version or not re.fullmatch(
            r"[0-9]+(?:\.[0-9]+){2}(?:-[a-zA-Z0-9.-]+)?", version
        ):
            raise ValueError(f"Invalid version for {package}")
        versions[package] = version
    for package in PACKAGES:
        if package not in versions:
            raise ValueError(f"Missing package: {package}")
    return versions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--github-env", type=Path, help="append the shared versions to GITHUB_ENV"
    )
    args = parser.parse_args()
    try:
        versions = shared_versions()
    except (OSError, ET.ParseError, ValueError) as error:
        print(f"::error::{SHARED.name}: {error}")
        return 2
    if TARGETS.is_file():
        try:
            text = TARGETS.read_bytes()
            found = problems(text, versions)
        except ET.ParseError as error:
            found = [f"This isn't valid XML: {error}"]
        for problem in found:
            print(f"::error file={TARGETS}::{problem}")
        if found:
            return 1
        used = {package for package, _ in references(text)}
        for package, version in versions.items():
            state = "matches" if package in used else "isn't referenced"
            print(f"{package} {version}: {state}")
    else:
        print(
            f"::notice::No {TARGETS}, so CodeQL can't see RimWorld's or Harmony's types."
        )
    if args.github_env:
        with args.github_env.open("a", encoding="utf-8") as output:
            for package, version in versions.items():
                print(f"{PACKAGES[package]}={version}", file=output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
