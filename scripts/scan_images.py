#!/usr/bin/env python3
"""Fails if an image the stack runs has a known critical or high flaw with a fix.

  docker compose build && scripts/scan_images.py

A flaw we can't fix yet, for example inside a program someone else compiled, needs an
entry in deploy/scan-exceptions.json that names the image and package and ends within
30 days. An entry that has expired, or that nothing needs any more, fails too.
"""

from __future__ import annotations

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCEPTIONS = ROOT / "deploy" / "scan-exceptions.json"
GRYPE = ("anchore/grype:v0.124.0@sha256:"
         "4a04a5aa499cf7b31034a7a64adc098d642ab35b76535db878503dfacf8e9a77")
MAX_DAYS = 30
LEVELS = {"Critical", "High"}


def name_of(image: str) -> str:
    """Without its tag and digest, so an exception outlives an update."""
    image = image.split("@")[0]
    return image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image


def problems(found: set[tuple[str, str]], exceptions: list[dict], today: date) -> list[str]:
    """`found` holds (image name, package) for every flaw that has a fix."""
    bad, allowed = [], set()
    for e in exceptions:
        key, until = (e["image"], e["package"]), date.fromisoformat(e["until"])
        allowed.add(key)
        if until < today:
            bad.append(f"{key[0]}: the exception for {key[1]} ended on {until}")
        elif until > today + timedelta(days=MAX_DAYS):
            bad.append(f"{key[0]}: the exception for {key[1]} is longer than {MAX_DAYS} days")
        if key not in found:
            bad.append(f"{key[0]}: nothing needs the exception for {key[1]} any more")
    return bad + [f"{image}: {package} has a known flaw and a fix"
                  for image, package in sorted(found - allowed)]


def self_test() -> None:
    today = date(2027, 1, 10)
    entry = {"image": "a", "package": "x", "until": "2027-02-09"}
    assert problems({("a", "x")}, [entry], today) == []
    assert problems(set(), [], today) == []
    assert problems({("a", "x")}, [], today)
    assert problems({("a", "x"), ("a", "y")}, [entry], today)
    assert problems({("a", "x"), ("b", "x")}, [entry], today)
    assert problems({("a", "x")}, [{**entry, "until": "2027-01-09"}], today)
    assert problems({("a", "x")}, [{**entry, "until": "2027-02-10"}], today)
    assert problems(set(), [entry], today)
    assert name_of("prom/p:v1@sha256:ab") == "prom/p" and name_of("h:5/a") == "h:5/a"


def grype(*args: str) -> str:
    return subprocess.run(
        ["docker", "run", "--rm", "-v", "/var/run/docker.sock:/var/run/docker.sock:ro",
         "-v", "omarket-scan-db:/db", "-e", "GRYPE_DB_CACHE_DIR=/db",
         "-e", "GRYPE_DB_AUTO_UPDATE=false", GRYPE, *args],
        check=True, stdout=subprocess.PIPE, text=True).stdout


def scan(image: str) -> set[tuple[str, str]]:
    matches = json.loads(grype(f"docker:{image}", "-q", "-o", "json"))["matches"]
    return {(name_of(image), m["artifact"]["name"]) for m in matches
            if m["vulnerability"]["severity"] in LEVELS
            and m["vulnerability"]["fix"]["state"] == "fixed"}


def main() -> int:
    self_test()
    images = sorted(set(subprocess.run(
        ["docker", "compose", "config", "--images"], cwd=ROOT, check=True,
        stdout=subprocess.PIPE, text=True).stdout.split()))
    grype("db", "update")
    with ThreadPoolExecutor(3) as pool:
        found = set().union(*pool.map(scan, images))
    bad = problems(found, json.loads(EXCEPTIONS.read_text()), date.today())
    print("\n".join(bad) or f"{len(images)} images: no fixable critical or high flaw "
                            "without a current exception")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
