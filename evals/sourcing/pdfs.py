"""A tiny, dependency-free PDF writer for eval fixtures.

The sourcing agent only cares about three things in a budget PDF: that it is a PDF, its checksum, and the text on
its cover page. So fixtures don't need real 1,000-page budgets: a small PDF with the right text on page 1 is enough.

Output is deterministic: the same pages always give the same bytes (no timestamps or random IDs), so a file seeded
into the workspace and the same file served by the fixture server have the same checksum. A case that wants a
revision changes the text, and with it the checksum.
"""

import functools
import hashlib

PAGE_WIDTH, PAGE_HEIGHT = 612, 792  # US Letter, in points
FONT_SIZE = 12
LINE_HEIGHT = 16
MARGIN = 72


def _escape(line):
    """Escape a line for a PDF string literal: (text) with \\, ( and ) backslash-escaped."""
    try:
        line.encode("cp1252")  # WinAnsiEncoding, which the built-in Helvetica font uses
    except UnicodeEncodeError as e:
        raise ValueError(f"Can't write {line!r} with the built-in PDF font: {e}") from None
    return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _content_stream(lines):
    """Drawing instructions for one page: each line of text, top to bottom."""
    ops = ["BT", f"/F1 {FONT_SIZE} Tf", f"{LINE_HEIGHT} TL", f"{MARGIN} {PAGE_HEIGHT - MARGIN} Td"]
    for line in lines:
        ops.append(f"({_escape(line)}) Tj T*")  # draw the line, then move to the next one
    ops.append("ET")
    return "\n".join(ops).encode("cp1252")


def make_pdf(pages, info=None):
    """Build a PDF from a list of pages, each a list of text lines. Returns the file's bytes.

    info is an optional document-information dictionary, e.g. {"Producer": "...", "CreationDate": "D:20261101"}: the
    metadata a re-save changes, which changes the bytes without changing any page's text."""
    if not pages:
        raise ValueError("A PDF needs at least one page")

    # Objects 1-3 are the catalog, the page tree and the font; each page then adds a page object and its content
    page_ids = [4 + 2 * i for i in range(len(pages))]
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{' '.join(f'{i} 0 R' for i in page_ids)}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    for page_id, lines in zip(page_ids, pages):
        stream = _content_stream(lines)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_WIDTH} {PAGE_HEIGHT}] "
                       f"/Resources << /Font << /F1 3 0 R >> >> /Contents {page_id + 1} 0 R >>".encode())
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    if info:
        entries = " ".join(f"/{key} ({_escape(value)})" for key, value in info.items())
        objects.append(f"<< {entries} >>".encode("cp1252"))

    # Write the objects, remembering each one's byte offset for the cross-reference table at the end
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_offset = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    info_ref = f" /Info {len(objects)} 0 R" if info else ""
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R{info_ref} >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    return bytes(out)


def make_cover_pdf(cover_lines, extra_pages=0):
    """A budget-like PDF: the cover text on page 1, then optional filler pages."""
    filler = [[f"Page {n}"] for n in range(2, extra_pages + 2)]
    return make_pdf([cover_lines, *filler])


# A believable budget: an agent deciding whether a download is the real thing looks at the page count, the size and
# the first few pages, so fakes need all three to look right (a 1-page, 900-byte "budget" gets escalated as a stub).
# The numbers are made up but deterministic.
BUDGET_DEPARTMENTS = [
    "DEPARTMENT OF ADMINISTRATIVE AND FINANCIAL SERVICES", "DEPARTMENT OF AGRICULTURE, CONSERVATION AND FORESTRY",
    "ATTORNEY GENERAL", "DEPARTMENT OF CORRECTIONS", "DEPARTMENT OF DEFENSE, VETERANS AND EMERGENCY MANAGEMENT",
    "DEPARTMENT OF ECONOMIC AND COMMUNITY DEVELOPMENT", "DEPARTMENT OF EDUCATION", "DEPARTMENT OF ENVIRONMENTAL PROTECTION",
    "DEPARTMENT OF HEALTH AND HUMAN SERVICES", "DEPARTMENT OF INLAND FISHERIES AND WILDLIFE", "JUDICIAL DEPARTMENT",
    "DEPARTMENT OF LABOR", "LEGISLATURE", "DEPARTMENT OF MARINE RESOURCES", "DEPARTMENT OF PUBLIC SAFETY",
    "DEPARTMENT OF PROFESSIONAL AND FINANCIAL REGULATION", "SECRETARY OF STATE", "DEPARTMENT OF TRANSPORTATION",
    "TREASURER OF STATE", "UNIVERSITY OF MAINE SYSTEM",
]
BUDGET_FUNDS = ["GENERAL FUND", "HIGHWAY FUND", "FEDERAL EXPENDITURES FUND", "OTHER SPECIAL REVENUE"]
BUDGET_PAGES = 400
LINES_PER_PAGE = 36


def _amount(*key):
    """A deterministic dollar amount for a key, e.g. ("GENERAL FUND", "LEGISLATURE", 0)."""
    return int(hashlib.sha1("|".join(map(str, key)).encode()).hexdigest()[:8], 16) % 300_000_000


def _cover_value(cover_lines, prefix, default):
    return next((line[len(prefix):] for line in cover_lines if line.startswith(prefix)), default)


@functools.lru_cache(maxsize=32)
def _budget_pdf(cover_lines, info):
    biennium = next((line[:9] for line in cover_lines if line.endswith(" Biennium")), "2026-2027")
    first, second = int(biennium[:4]), int(biennium[5:9])
    years = f"{first - 1}-{str(first)[2:]} {first}-{str(second)[2:]}"
    session = _cover_value(cover_lines, "Through the ", "Legislature").upper()
    updated = _cover_value(cover_lines, "Updated ", "")

    # Summary ("Table of Contents") pages: each department's funds for the two years, ending with the grand totals
    summary = []
    for page_no, dept in enumerate(BUDGET_DEPARTMENTS, start=1):
        summary.append(f"{page_no} {dept}")
        summary += [f"{fund} {_amount(fund, dept, biennium, 0):,} {_amount(fund, dept, biennium, 1):,}" for fund in BUDGET_FUNDS]
    summary.append("GRAND TOTALS - ALL DEPARTMENTS")
    summary += [f"{fund} {sum(_amount(fund, d, biennium, 0) for d in BUDGET_DEPARTMENTS):,} "
                f"{sum(_amount(fund, d, biennium, 1) for d in BUDGET_DEPARTMENTS):,}" for fund in BUDGET_FUNDS]
    header = ["Total Appropriations and Allocations", session, f"Updated {updated}", "Table of Contents",
              f"Page Department/Agency {years}"]
    per_page = LINES_PER_PAGE - len(header) - 1
    chunks = [summary[i:i + per_page] for i in range(0, len(summary), per_page)]
    summary_pages = [header + chunk + [f"Table of Contents - Page {n} of {len(chunks)}"]
                     for n, chunk in enumerate(chunks, start=1)]

    # Detail pages: initiatives with fund totals, like the body of the real document
    detail_pages = []
    for n in range(BUDGET_PAGES - 1 - len(summary_pages)):
        dept = BUDGET_DEPARTMENTS[n * len(BUDGET_DEPARTMENTS) // BUDGET_PAGES]
        lines = [dept.title()]
        while len(lines) < LINES_PER_PAGE - 6:
            fund = BUDGET_FUNDS[len(lines) % len(BUDGET_FUNDS)]
            a, b = _amount(fund, dept, n, len(lines), 0) % 5_000_000, _amount(fund, dept, n, len(lines), 1) % 5_000_000
            lines += [f"Program {n:03d}-{len(lines):02d}", "Initiative: Provides funding for program operations.",
                      f"{fund} {years}", f"All Other ${a:,} ${b:,}", f"{fund} TOTAL ${a:,} ${b:,}"]
        detail_pages.append(lines)
    return make_pdf([list(cover_lines), *summary_pages, *detail_pages], dict(info) if info else None)


def make_budget_pdf(cover_lines, producer=None, created=None):
    """A believable full budget PDF: the given cover, summary pages in the Legislature's format, and detail pages,
    about 400 pages in all. Deterministic: the same arguments always give the same bytes.

    producer and created (e.g. "D:20261101") add the metadata a re-save changes: the same document with different
    bytes, as when the site's software re-saves a file."""
    info = tuple((k, v) for k, v in (("Producer", producer), ("CreationDate", created)) if v)
    return _budget_pdf(tuple(cover_lines), info)
