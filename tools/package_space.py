"""Export a committed Space build context from the outer NexusTrade repository."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
CONTEXT = (
    ".dockerignore",
    "Dockerfile",
    "README.md",
    "main.py",
    "market_time.py",
    "requirements.txt",
    "nexus_next",
)


def package(revision, destination):
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"],
        cwd=ROOT,
        text=True,
    ).strip()
    timestamp = subprocess.check_output(
        ["git", "show", "-s", "--format=%cI", commit], cwd=ROOT, text=True
    ).strip()
    source = subprocess.check_output(
        [
            "git",
            "archive",
            "--format=zip",
            "--mtime=" + timestamp,
            commit + ":backend",
            "--",
            *CONTEXT,
        ],
        cwd=ROOT,
    )
    with destination.open("xb") as archive:
        archive.write(source)
    with ZipFile(destination) as archive:
        files = sum(not record.is_dir() for record in archive.infolist())
    return {"commit": commit, "sha256": sha256(source).hexdigest(), "files": files}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New ZIP archive")
    parser.add_argument(
        "--revision", default="HEAD", help="Implementation commit to export"
    )
    args = parser.parse_args()
    print(json.dumps(package(args.revision, args.output), indent=2))
