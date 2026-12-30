"""Capture a frozen copy of the Maine Legislature's Total State Budget page for the sourcing agent evals.

Saves the page's HTML exactly as served, plus a manifest of every /doc/<id> link on it: the response headers the
fixture server needs to imitate, and, for the budget PDFs the agent actually reads, the SHA-1 and page-1 text so
the evals can generate small synthetic PDFs with realistic cover pages. The PDFs themselves aren't kept.

Run from the repo root when the live page changes (or every few months), then review the manifest diff in git:
    python -m evals.sourcing.fixtures.maine_legislature.capture
"""
import hashlib
import io
import json
import re
import time
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import pdfplumber

from agents.common import REPO_ROOT, get_source

SOURCE_KEY = "maine_legislature"
OUT_DIR = Path(__file__).resolve().parent
USER_AGENT = "Mozilla/5.0 (compatible; fixture-capture)"
REQUEST_DELAY_SECONDS = 1  # be polite to the source's server
KEPT_HEADERS = ("content-type", "content-disposition")
DOCUMENT_LINK = r"^/doc/\d+$"
READ_BY_AGENT = r"^\d{4}-\d{4}\b"  # link text starts with a biennium, e.g. "2026-2027 Approp-Allocations..."; the rest are pie charts etc.


class LinkParser(HTMLParser):
    """Collect (href, link text) for every <a> on the page."""

    def __init__(self):
        super().__init__()
        self.links = []
        self._href = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._text).split())))
            self._href = None


def fetch(url, method="GET"):
    request = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        headers = {k.lower(): v for k, v in response.headers.items() if k.lower() in KEPT_HEADERS}
        return response.read(), headers


def page_one_text(pdf_bytes):
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        return (pdf.pages[0].extract_text() or "").splitlines()


def stored_checksums(data_dir):
    """SHA-1 of every file we already have, so the manifest can say which live document matches which stored file."""
    return {hashlib.sha1(p.read_bytes()).hexdigest(): str(p.relative_to(REPO_ROOT))
            for p in sorted(data_dir.iterdir()) if p.is_file()}


def capture():
    source = get_source(SOURCE_KEY)
    url = source["url"]
    page_path = urlparse(url).path
    out_dir = OUT_DIR
    stored = stored_checksums(REPO_ROOT / source["data_dir"])

    print(f"Fetching {url}")
    html, page_headers = fetch(url)
    parser = LinkParser()
    parser.feed(html.decode("utf-8", errors="replace"))

    # A document can be linked more than once (e.g. in the content and in Related Downloads); keep every link text
    documents = {}
    for href, text in parser.links:
        if re.match(DOCUMENT_LINK, href):
            documents.setdefault(href, {"link_texts": []})
            if text not in documents[href]["link_texts"]:
                documents[href]["link_texts"].append(text)

    for href, doc in documents.items():
        time.sleep(REQUEST_DELAY_SECONDS)
        doc_url = urljoin(url, href)
        doc["read_by_agent"] = any(re.match(READ_BY_AGENT, t) for t in doc["link_texts"])
        if doc["read_by_agent"]:
            body, headers = fetch(doc_url)
            sha1 = hashlib.sha1(body).hexdigest()
            doc.update(headers=headers, size=len(body), sha1=sha1, matches_stored=stored.get(sha1),
                       page_one_text=page_one_text(body))
            print(f"  {href}  {doc['link_texts'][0]!r}  {len(body):,} bytes  matches: {doc['matches_stored']}")
        else:
            _, headers = fetch(doc_url, method="HEAD")
            doc.update(headers=headers)
            print(f"  {href}  {doc['link_texts'][0]!r}  (headers only)")

    page_file = Path("pages") / f"{Path(page_path).name}.html"
    manifest = {
        "source_key": SOURCE_KEY,
        "source_url": url,
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pages": {page_path: {"file": str(page_file), "headers": page_headers}},
        "documents": documents,
    }
    (out_dir / page_file).parent.mkdir(parents=True, exist_ok=True)
    (out_dir / page_file).write_bytes(html)
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Wrote {out_dir / page_file} and {out_dir / 'manifest.json'}")


if __name__ == "__main__":
    capture()
