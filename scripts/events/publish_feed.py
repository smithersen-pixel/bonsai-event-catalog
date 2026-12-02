"""Publish the public event feed from a CI runner or the owner's Windows scheduler.

Only the public event repository is checked out. Git's normal fast-forward
constraint prevents concurrently built releases from replacing a newer one.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys
import tempfile

import build_catalog as catalog

REPOSITORY = "https://github.com/smithersen-pixel/bonsai-event-catalog.git"
FEED = "https://raw.githubusercontent.com/smithersen-pixel/bonsai-event-catalog/feed/catalog/current.json"
REGISTRY_FILES = ("sources.json", "curated-events.json", "markets.json")


def publish(work: Path, credential_helper: Path | None, force: bool) -> None:
    checkout = work / "public"
    def git(*args: str, at: Path = checkout, capture: bool = False):
        flags = ["-c", "core.autocrlf=false", "-c", "core.hooksPath=" + str(work / "no-hooks")]
        if credential_helper:
            # GitHub CLI reads its configured credential store. No token is
            # passed on the command line or written to the public checkout.
            helper = credential_helper.resolve().as_posix()
            flags += ["-c", "credential.helper=", "-c", f"credential.helper=!\"{helper}\" auth git-credential"]
        return subprocess.run(["git", *flags, *args], cwd=at, check=True,
                              stdout=subprocess.PIPE if capture else None).stdout

    git("clone", "--quiet", "--single-branch", "--depth=1", "--branch", "feed", REPOSITORY, str(checkout), at=work)
    git("fetch", "--quiet", "--depth=1", "origin", "main")
    registry_commit = git("rev-parse", "FETCH_HEAD", capture=True).decode().strip()
    out = checkout / "catalog"
    previous = catalog.load(out / "current.json")
    status_file = out / "source-health.json"
    age = datetime.now(timezone.utc) - datetime.fromisoformat(previous["publishedAt"].replace("Z", "+00:00"))
    if not force and status_file.exists() and catalog.load(status_file).get("sourceRevision") == registry_commit and 0 <= age.total_seconds() < 22 * 3600:
        print("Current release already covers this registry revision.")
        return
    for name in REGISTRY_FILES:
        (work / name).write_bytes(git("show", "FETCH_HEAD:catalog/" + name, capture=True))
    # Read the previous immutable payload from the platform the app actually
    # uses. A stale CDN edge, invalid digest or unavailable prior feed leaves
    # the published branch untouched. Restore the per-source snapshots from it.
    remote_catalog = catalog.previous_feed(FEED, work / "evidence")
    if remote_catalog["releaseSequence"] != previous["releaseSequence"]:
        raise RuntimeError("Published manifest is not yet consistent with the feed branch; retry later")
    snapshot = {"sources": {s["id"]: {"definition": s, "lastSuccessAt": s.get("lastSuccessAt"),
        "lastSuccessfulFetchAt": s.get("lastSuccessfulFetchAt"),
        "events": [e for e in remote_catalog["events"] if e["sourceId"] == s["id"]]}
        for s in remote_catalog["sources"]}}
    state = work / "state.json"
    state.write_bytes(catalog.encoded(snapshot))
    old = work / "previous.json"
    old.write_bytes(catalog.encoded(remote_catalog))
    report = catalog.run(argparse.Namespace(config=work / "sources.json", curated=work / "curated-events.json",
        markets=work / "markets.json", output=out, state=state, previous=old, previous_feed=None,
        report=str(work / "report.json"), evidence=work / "evidence", fixture_dir=None, accept_count_drop=False,
        sequence=None, version=None, bundled=None))
    status_file.write_bytes(catalog.encoded({"sourceRevision":registry_commit, "updatedAt":report["attemptedAt"],
        "catalogVersion":report["version"], "alerts":report["alerts"], "countryCoverage":report["countryCoverage"]}))
    manifest = report["manifest"]
    new_file = "catalog/" + manifest["catalog"]["path"]
    if hashlib.sha256((checkout / new_file).read_bytes()).hexdigest() != manifest["catalog"]["sha256"]:
        raise RuntimeError("Generated catalog failed integrity verification")
    git("add", "--", "catalog/current.json", new_file, "catalog/source-health.json")
    git("-c", "user.name=Bonsai Event Publisher", "-c", "user.email=smithersen-pixel@users.noreply.github.com",
        "commit", "-m", "Update public event catalogue " + report["version"])
    git("push", "origin", "HEAD:feed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gh", type=Path, help="GitHub CLI credential helper")
    parser.add_argument("--git-bin", type=Path, help="Git executable directory when using a scheduled job")
    parser.add_argument("--gh-config", type=Path, help="Location of the existing GitHub CLI configuration")
    parser.add_argument("--zoneinfo", type=Path, help="Installed IANA time zone database on Windows")
    parser.add_argument("--force", action="store_true", help="Run again even if a recent release exists")
    parser.add_argument("--log", type=Path, help="Append status to this local file")
    args = parser.parse_args()
    if args.git_bin:
        os.environ["PATH"] = str(args.git_bin) + os.pathsep + os.environ.get("PATH", "")
    if args.gh_config:
        os.environ["GH_CONFIG_DIR"] = str(args.gh_config)
    if args.zoneinfo:
        from zoneinfo import reset_tzpath
        reset_tzpath([str(args.zoneinfo)])
    if args.log:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        stream = args.log.open("a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = stream
    print(datetime.now(timezone.utc).isoformat(), "Checking public event sources", flush=True)
    with tempfile.TemporaryDirectory(prefix="bonsai-public-feed-") as temp:
        publish(Path(temp), args.gh, args.force)


if __name__ == "__main__":
    main()

