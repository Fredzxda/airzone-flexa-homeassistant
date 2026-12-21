"""Validate immutable release versions without importing the integration."""
import argparse
import json
import re
from pathlib import Path

VERSION_PATTERN = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-dev(?:\.[1-9][0-9]*)?)?")


def check(version, branch, *, publishing=False):
    match = VERSION_PATTERN.fullmatch(version)
    if not match:
        raise ValueError(f"Invalid version: {version!r}")
    development = match.group(4) is not None
    if branch == "main" and development:
        raise ValueError("main requires a stable version")
    if branch.startswith("dev/") and not development:
        raise ValueError("dev/* requires a development version")
    if publishing and not (branch == "main" or branch.startswith("dev/")):
        raise ValueError("Only main and dev/* may be published")
    return development


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--manifest", type=Path,
                        default=Path("custom_components/airzone_flexa/manifest.json"))
    parser.add_argument("--tag")
    args = parser.parse_args()
    version = json.loads(args.manifest.read_text(encoding="utf-8"))["version"]
    development = check(version, args.branch, publishing=args.tag is not None)
    if args.tag is not None and args.tag != version:
        raise ValueError(f"Tag {args.tag!r} does not match manifest {version!r}")
    print(f"{version}: {'pre-release' if development else 'stable'}")


if __name__ == "__main__":
    main()
