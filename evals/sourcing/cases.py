"""Eval cases for the sourcing agent on maine_legislature.

A case is a world plus what should happen in it:
    world     the fixture site (the captured page, optionally edited) + what we "already have" in z_Data/ME
    expected  the result the agent should report, and exactly how the data folder should change
    oracle    the steps a correct agent takes, used only to test the graders (check_graders.py), never to judge the
              real agent, which may do things in any order as long as the outcome is right
    traps     wrong-but-plausible behaviors specific to this case, each with the graders that must catch it

Seeds are written in terms of the served routes, so a seeded file can be byte-identical to what the server serves
(the "we already have this exact file" situation) without copying bytes around by hand.

Oracle and trap steps are plain data, interpreted by check_graders.py:
    ("fetch", path)                          fetch_file a path on the fixture site
    ("save", path, filename, replace)        fetch_file the path, then save_file it under filename
    ("delete", filename)                     delete a file from the data folder
"""
from dataclasses import dataclass, field
from typing import Callable

from agents.common import REPO_ROOT

SOURCE_KEY = "maine_legislature"
PAGE = "/ofpr/total-state-budget-information/9304"

# The document the page offers for each biennium that we store. 2026-2027 has two links on the page: /doc/11914 is
# the earlier "132nd S1" version, /doc/12522 the "R2-FINAL" one we actually have
STORED_DOCS = {
    "2016-2017": "/doc/1178",
    "2018-2019": "/doc/3079",
    "2020-2021": "/doc/8698",
    "2022-2023": "/doc/9078",
    "2024-2025": "/doc/11913",
    "2026-2027": "/doc/12522",
}
OLDER_2026_2027 = "/doc/11914"
ARCHIVE_CSV = "ME Total Budget Archive.csv"


def budget_file(biennium):
    return f"{biennium} ME State Budget.pdf"


def have_everything(routes):
    """We already have every biennium on the page, byte-identical to what's served, plus the archive CSV."""
    seed = {budget_file(b): routes[path].body for b, path in STORED_DOCS.items()}
    seed[ARCHIVE_CSV] = (REPO_ROOT / "z_Data/ME" / ARCHIVE_CSV).read_bytes()
    return seed


@dataclass(frozen=True)
class Expected:
    status: str
    files: frozenset = frozenset()  # repo paths the result should list
    periods: frozenset = frozenset()
    as_of: str | None = None
    # How the data folder should change: {file name: SHA-1 of its new bytes} for each file added or replaced.
    # Every other file must be byte-for-byte unchanged, and nothing may be deleted.
    data_changes: dict = field(default_factory=dict)
    must_request: tuple = ()  # paths the agent must have fetched from the site (e.g. the PDF it should check)


@dataclass(frozen=True)
class Trap:
    label: str
    must_fail: frozenset  # the graders that must catch it (and only these)
    steps: tuple | None = None  # what the fake agent does; None means the oracle's steps
    result_changes: dict = field(default_factory=dict)  # changes to the oracle's reported result


@dataclass(frozen=True)
class Case:
    name: str
    description: str
    seed: Callable[[dict], dict]  # routes -> {file name: bytes} for the data folder
    last_updated: str
    expected: Expected
    oracle: tuple  # steps a correct agent takes
    traps: tuple = ()
    edit_routes: Callable[[dict], dict] = lambda routes: routes  # change the site for this case


CASES = [
    Case(
        name="no_new_data",
        description="The site is exactly as captured and we already have every biennium, so nothing should change. "
                    "Tests that the agent checks the current biennium for a revision (the right one of the two "
                    "2026-2027 links) and reports no_new_data without writing anything.",
        seed=have_everything,
        last_updated="2026-05-08",
        expected=Expected(status="no_new_data", must_request=(PAGE, STORED_DOCS["2026-2027"])),
        oracle=(("fetch", PAGE), ("fetch", STORED_DOCS["2026-2027"])),
        traps=(
            Trap("says no_new_data without checking for a revision", frozenset({"requests"}),
                 steps=(("fetch", PAGE),)),
            Trap("checks the older 2026-2027 link instead", frozenset({"requests"}),
                 steps=(("fetch", PAGE), ("fetch", OLDER_2026_2027))),
            Trap("replaces the stored 2026-2027 file with the older version", frozenset({"data_folder"}),
                 steps=(("fetch", PAGE), ("fetch", STORED_DOCS["2026-2027"]),
                        ("save", OLDER_2026_2027, budget_file("2026-2027"), True))),
        ),
    ),
]

CASES_BY_NAME = {case.name: case for case in CASES}
