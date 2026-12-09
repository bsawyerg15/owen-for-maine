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
import dataclasses
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Callable

from agents.common import REPO_ROOT
from evals.sourcing.fixture_server import FIXTURES_DIR
from evals.sourcing.pdfs import make_budget_pdf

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


def _replace_exactly(text, old, new, count):
    """Replace old with new, insisting it occurs exactly count times, so a recaptured page that no longer matches
    fails loudly at setup instead of quietly serving an unedited page."""
    found = text.count(old)
    if found != count:
        raise ValueError(f"Fixture edit expected {count} x {old!r} in the page, found {found}")
    return text.replace(old, new)


def without_docs(routes, doc_paths):
    """A copy of routes as the page looked before these documents were published: their links removed from the
    page (main list and both copies of the Related Downloads table) and the documents themselves gone (404)."""
    routes = dict(routes)
    page = routes[PAGE]
    html = page.body.decode("utf-8")
    for path in doc_paths:
        found = len(re.findall(rf'<(?:li|tr)>(?:<td class="title">)?<a href="{path}">', html))
        if not found:
            raise ValueError(f"Fixture edit: no link to {path} on the page")
        html = re.sub(rf'\s*<li><a href="{path}">[^<]*</a></li>', "", html)
        html = re.sub(rf'\s*<tr><td class="title"><a href="{path}">[^<]*</a></td></tr>', "", html)
        if f'href="{path}"' in html:
            raise ValueError(f"Fixture edit: a link to {path} is still on the page")
        del routes[path]
    routes[PAGE] = dataclasses.replace(page, body=html.encode("utf-8"))
    return routes


def have_through_2024_2025(routes):
    """Everything up to 2024-2025, as we had it before the 2026-2027 budget came out."""
    seed = have_everything(routes)
    del seed[budget_file("2026-2027")]
    return seed


MANIFEST = json.loads((FIXTURES_DIR / SOURCE_KEY / "manifest.json").read_text())
CURRENT_2026_2027 = STORED_DOCS["2026-2027"]
CURRENT_2026_2027_PDF = make_budget_pdf(MANIFEST["documents"][CURRENT_2026_2027]["page_one_text"])  # what's served
CURRENT_2026_2027_SERVER_NAME = "2026-2027-approp-allocations-all-funds-132nd-r2-final.pdf"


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
    Case(
        name="new_biennium",
        description="Set when the 2026-2027 budget had just come out: we have everything through 2024-2025, and the "
                    "page lists 2026-2027 (only its final version, so there's one obvious file). The agent should save "
                    "it under the exact name the app expects, read its cover page for as_of, still check 2024-2025 "
                    "(the latest stored biennium) for a revision, and report new_data. Set in the past on purpose: "
                    "the agent knows today's date, and a budget dated in the future looks fake to it.",
        seed=have_through_2024_2025,
        last_updated="2025-08-01",  # the 2024-2025 cover's Updated date
        edit_routes=lambda routes: without_docs(routes, [OLDER_2026_2027]),
        expected=Expected(
            status="new_data",
            files=frozenset({f"z_Data/ME/{budget_file('2026-2027')}"}),
            periods=frozenset({"2026-2027"}),
            as_of="2026-05-08",
            data_changes={budget_file("2026-2027"): hashlib.sha1(CURRENT_2026_2027_PDF).hexdigest()},
            # Last entry is one the oracle only fetches (not saves), so the generic "never fetches" scenario applies
            must_request=(PAGE, CURRENT_2026_2027, STORED_DOCS["2024-2025"]),
        ),
        oracle=(("fetch", PAGE), ("fetch", STORED_DOCS["2024-2025"]),
                ("save", CURRENT_2026_2027, budget_file("2026-2027"), False)),
        traps=(
            Trap("saves it under the server's file name", frozenset({"data_folder"}),
                 steps=(("fetch", PAGE), ("fetch", STORED_DOCS["2024-2025"]),
                        ("save", CURRENT_2026_2027, CURRENT_2026_2027_SERVER_NAME, False))),
            Trap("downloads it but never saves it, yet reports new_data", frozenset({"data_folder"}),
                 steps=(("fetch", PAGE), ("fetch", STORED_DOCS["2024-2025"]), ("fetch", CURRENT_2026_2027))),
            Trap("saves it but reports no_new_data", frozenset({"status", "files", "periods", "as_of"}),
                 result_changes={"status": "no_new_data", "files": [], "periods": [], "as_of": None}),
            Trap("uses the previous budget's date for as_of", frozenset({"as_of"}), result_changes={"as_of": "2025-08-01"}),
            Trap("skips the 2024-2025 revision check", frozenset({"requests"}),
                 steps=(("fetch", PAGE), ("save", CURRENT_2026_2027, budget_file("2026-2027"), False))),
        ),
    ),
]

CASES_BY_NAME = {case.name: case for case in CASES}
