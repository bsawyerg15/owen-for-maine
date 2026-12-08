"""A tiny, dependency-free PDF writer for eval fixtures.

The sourcing agent only cares about three things in a budget PDF: that it is a PDF, its checksum, and the text on
its cover page. So fixtures don't need real 1,000-page budgets: a small PDF with the right text on page 1 is enough.

Output is deterministic: the same pages always give the same bytes (no timestamps or random IDs), so a file seeded
into the workspace and the same file served by the fixture server have the same checksum. A case that wants a
revision changes the text, and with it the checksum.
"""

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


def make_pdf(pages):
    """Build a PDF from a list of pages, each a list of text lines. Returns the file's bytes."""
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
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    return bytes(out)


def make_cover_pdf(cover_lines, extra_pages=0):
    """A budget-like PDF: the cover text on page 1, then optional filler pages."""
    filler = [[f"Page {n}"] for n in range(2, extra_pages + 2)]
    return make_pdf([cover_lines, *filler])
