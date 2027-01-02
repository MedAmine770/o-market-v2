#!/usr/bin/env python3
"""Fails if an image the stack runs has a known critical or high flaw with a fix.

  docker compose build && scripts/scan_images.py [--unfixed]

A flaw we can't fix yet, for example inside a program someone else compiled, needs an
entry in deploy/scan-exceptions.json. It covers one flaw in one package of one image,
says why that is acceptable, and ends within 30 days. A new flaw in the same package
still fails. So does an entry that has expired, or that nothing needs any more.

Flaws that have no fix don't fail, because there is nothing to install. They are
counted, and --unfixed lists them.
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


Flaw = tuple[str, str, str]  # image name, package, id of the flaw


def problems(found: set[Flaw], exceptions: list[dict], today: date) -> list[str]:
    """`found` holds every critical or high flaw that has a fix."""
    bad, allowed = [], set()
    for e in exceptions:
        key = (e["image"], e["package"], e["flaw"])
        label, until = "exception for {2} in {1} of {0}".format(*key), date.fromisoformat(e["until"])
        if key in allowed:
            bad.append(f"{label}: listed twice")
        allowed.add(key)
        if not e["why"].strip():
            bad.append(f"{label}: gives no reason")
        if until < today:
            bad.append(f"{label}: ended on {until}")
        elif until > today + timedelta(days=MAX_DAYS):
            bad.append(f"{label}: longer than {MAX_DAYS} days")
        if key not in found:
            bad.append(f"{label}: nothing needs it any more")
    return bad + [f"{image}: {package} has {flaw}, and a fix exists"
                  for image, package, flaw in sorted(found - allowed)]


def self_test() -> None:
    today = date(2027, 1, 10)
    flaw = ("a", "x", "F-1")
    entry = {"image": "a", "package": "x", "flaw": "F-1", "until": "2027-02-09", "why": "because"}
    assert problems({flaw}, [entry], today) == []
    assert problems(set(), [], today) == []
    assert problems({flaw}, [], today)
    for other in (("a", "x", "F-2"), ("a", "y", "F-1"), ("b", "x", "F-1")):
        assert len(problems({flaw, other}, [entry], today)) == 1, other
    assert problems({flaw}, [{**entry, "until": "2027-01-09"}], today)
    assert problems({flaw}, [{**entry, "until": "2027-02-10"}], today)
    assert problems({flaw}, [{**entry, "why": " "}], today)
    assert problems({flaw}, [entry, entry], today)
    assert problems(set(), [entry], today)
    assert name_of("prom/p:v1@sha256:ab") == "prom/p" and name_of("h:5/a") == "h:5/a"


def grype(*args: str) -> str:
    return subprocess.run(
        ["docker", "run", "--rm", "-v", "/var/run/docker.sock:/var/run/docker.sock:ro",
         "-v", "omarket-scan-db:/db", "-e", "GRYPE_DB_CACHE_DIR=/db",
         "-e", "GRYPE_DB_AUTO_UPDATE=false", GRYPE, *args],
        check=True, stdout=subprocess.PIPE, text=True).stdout


def scan(image: str) -> tuple[set[Flaw], set[Flaw]]:
    """The critical and high flaws that have a fix, and those that don't."""
    fixable, unfixed = set(), set()
    for m in json.loads(grype(f"docker:{image}", "-q", "-o", "json"))["matches"]:
        flaw = m["vulnerability"]
        if flaw["severity"] in LEVELS:
            group = fixable if flaw["fix"]["state"] == "fixed" else unfixed
            group.add((name_of(image), m["artifact"]["name"], flaw["id"]))
    return fixable, unfixed


def main() -> int:
    self_test()
    images = sorted(set(subprocess.run(
        ["docker", "compose", "config", "--images"], cwd=ROOT, check=True,
        stdout=subprocess.PIPE, text=True).stdout.split()))
    grype("db", "update")
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(scan, images))
    fixable = set().union(*(r[0] for r in results))
    unfixed = set().union(*(r[1] for r in results))
    print(f"{len({flaw for *_, flaw in unfixed})} critical or high flaws have no fix yet")
    if "--unfixed" in sys.argv[1:]:
        print("\n".join(" ".join(row) for row in sorted(unfixed)))
    bad = problems(fixable, json.loads(EXCEPTIONS.read_text()), date.today())
    print("\n".join(bad) or f"{len(images)} images: no fixable critical or high flaw "
                            "without a current exception")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
