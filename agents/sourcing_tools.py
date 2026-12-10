"""The sourcing agent's custom tools: narrow replacements for Bash.

The agent needs to do three things Claude Code's built-in tools can't do narrowly: download a file from its source's
website, read the text of a PDF's cover page, and put a downloaded file into the data folder. Each tool here does one
of those and nothing else.

These tools run in our own Python process, not in Claude Code's sandbox, so the limits below are the only limits.
They're tested by tests/agents/test_sourcing_tools.py.

    fetch_file(url)                             -> download into this run's staging folder
    read_pdf_text(path, first_page, last_page)  -> text of a few pages of a staged or stored PDF
    save_file(staged_name, filename, replace)   -> copy a staged file into the data folder
"""
import asyncio
import email.message
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import ssl
import time
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from claude_agent_sdk import create_sdk_mcp_server, tool

SERVER_NAME = "sourcing"
TOOL_NAMES = ["fetch_file", "read_pdf_text", "save_file"]
TOOL_IDS = [f"mcp__{SERVER_NAME}__{name}" for name in TOOL_NAMES]

USER_AGENT = "Mozilla/5.0 (compatible; sourcing-agent)"
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
STAGED_NAME = re.compile(r"^fetch-[0-9a-f]{16}\.download$")


@dataclass(frozen=True)
class Limits:
    max_bytes: int = 100 * 1024 * 1024
    timeout_seconds: float = 60
    max_redirects: int = 5
    max_pdf_pages: int = 5  # per read_pdf_text call: enough for a cover page, not for dumping a 1,000-page budget


class ToolError(Exception):
    """A refusal or failure the agent should see as a tool error, with a message it can act on."""


def _text_result(data):
    return {"content": [{"type": "text", "text": json.dumps(data, indent=2)}]}


def _error_result(message):
    return {"content": [{"type": "text", "text": message}], "is_error": True}


def _sha1(path):
    digest = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _plain_name(name, what):
    """A bare file name: no folders, no '..', nothing hidden. Raises ToolError otherwise."""
    if not isinstance(name, str) or not name.strip():
        raise ToolError(f"{what} is empty")
    if name != name.strip() or "/" in name or "\\" in name or "\0" in name or name.startswith((".", "~")):
        raise ToolError(f"{what} {name!r} must be a plain file name, with no folders, and not start with '.' or '~'")
    return name


def _server_filename(content_disposition):
    """The file name the server suggests in Content-Disposition, if any. Reported to the agent, never used as a path."""
    if not content_disposition:
        return None
    message = email.message.Message()
    message["content-disposition"] = content_disposition
    return message.get_filename()


class SourcingTools:
    """The tools for one run, bound to its source (host, data folder) and its staging folder."""

    def __init__(self, env, staging_dir, limits=Limits()):
        self.env = env
        self.data_dir = env.data_dir.resolve()
        self.staging_dir = Path(staging_dir).resolve()
        self.limits = limits
        source_url = urlsplit(env.source["url"])
        self.host = source_url.hostname
        self.port = source_url.port or 443

    @cached_property
    def ssl_context(self):
        # The system's trusted CAs, or in evals only the fixture server's cert. Loaded on first download, not at build
        return ssl.create_default_context(cafile=str(self.env.ca_cert) if self.env.ca_cert else None)

    # ---- fetch_file ----

    def _check_url(self, url):
        """Only https URLs on the source's own host and port. Returns the parsed URL."""
        try:
            parts = urlsplit(url)
            port = parts.port or 443
        except ValueError as e:
            raise ToolError(f"Not a valid URL: {url!r} ({e})") from None
        if parts.scheme != "https":
            raise ToolError(f"Can only download https:// URLs, not {url!r}")
        if parts.username is not None or parts.password is not None:
            raise ToolError(f"URLs with a user name or password aren't allowed: {url!r}")
        if (parts.hostname or "").lower() != self.host.lower() or port != self.port:
            raise ToolError(f"Can only download from {self.host}" + (f":{self.port}" if self.port != 443 else "")
                            + f", not {parts.netloc or url!r}")
        return parts

    def _get(self, parts, deadline):
        """One GET request, no redirects followed. Returns the open connection and response."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ToolError(f"Download timed out after {self.limits.timeout_seconds:g} s")
        conn = http.client.HTTPSConnection(self.host, self.port, context=self.ssl_context, timeout=remaining)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        conn.request("GET", target, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
        return conn, conn.getresponse()

    def _download(self, url, part_path):
        """Download url to part_path, following same-host redirects. Returns (final_url, headers, size)."""
        deadline = time.monotonic() + self.limits.timeout_seconds
        current = url
        for hop in range(self.limits.max_redirects + 1):
            parts = self._check_url(current) if hop == 0 else self._check_redirect(current)
            conn, response = self._get(parts, deadline)
            try:
                if response.status in REDIRECT_STATUSES:
                    location = response.getheader("Location")
                    if not location:
                        raise ToolError(f"HTTP {response.status} redirect from {current} with no Location")
                    current = urljoin(current, location)
                    continue
                if response.status != 200:
                    raise ToolError(f"HTTP {response.status} {response.reason} for {current}")
                length = response.getheader("Content-Length")
                if length and length.isdigit() and int(length) > self.limits.max_bytes:
                    raise ToolError(f"File is {int(length):,} bytes, over the {self.limits.max_bytes:,}-byte limit")
                size = 0
                with open(part_path, "wb") as f:
                    while chunk := response.read(64 * 1024):
                        size += len(chunk)
                        if size > self.limits.max_bytes:
                            raise ToolError(f"File is over the {self.limits.max_bytes:,}-byte limit")
                        if time.monotonic() > deadline:
                            raise ToolError(f"Download timed out after {self.limits.timeout_seconds:g} s")
                        f.write(chunk)
                return current, response.headers, size
            finally:
                conn.close()
        raise ToolError(f"Too many redirects (more than {self.limits.max_redirects}) starting from {url}")

    def _check_redirect(self, url):
        try:
            return self._check_url(url)
        except ToolError as e:
            raise ToolError(f"Refused to follow a redirect to {url}: {e}") from None

    def _identical_stored_files(self, sha1):
        return sorted(str(p.relative_to(self.data_dir)) for p in self.data_dir.rglob("*")
                      if p.is_file() and not p.is_symlink() and _sha1(p) == sha1)

    def fetch(self, url):
        if not isinstance(url, str):
            raise ToolError("url must be a string")
        # Our own name, never the server's: a server-supplied name could contain a path
        staged_name = f"fetch-{secrets.token_hex(8)}.download"
        staged = self.staging_dir / staged_name
        part = staged.with_suffix(".part")
        try:
            final_url, headers, size = self._download(url, part)
            os.replace(part, staged)
        except ToolError:
            raise
        except ssl.SSLError as e:
            raise ToolError(f"TLS error connecting to {self.host}: {e}") from None
        except (TimeoutError, OSError, http.client.HTTPException) as e:
            raise ToolError(f"Download failed: {type(e).__name__}: {e}") from None
        finally:
            part.unlink(missing_ok=True)

        with open(staged, "rb") as f:
            is_pdf = f.read(5) == b"%PDF-"
        sha1 = _sha1(staged)
        return {
            "staged_name": staged_name,
            "path": str(staged),
            "url": final_url,
            "size": size,
            "sha1": sha1,
            "content_type": headers.get("Content-Type"),
            "server_filename": _server_filename(headers.get("Content-Disposition")),
            "is_pdf": is_pdf,
            "identical_stored_files": self._identical_stored_files(sha1),
        }

    # ---- read_pdf_text ----

    def read_pdf(self, path, first_page=1, last_page=None):
        if not isinstance(path, str) or not path:
            raise ToolError("path is empty")
        resolved = (self.data_dir / Path(path).expanduser()).resolve()
        if not any(resolved.is_relative_to(d) for d in (self.staging_dir, self.data_dir)):
            raise ToolError(f"Can only read PDFs in {self.data_dir} or this run's staging folder, not {resolved}")
        if not resolved.is_file():
            raise ToolError(f"No such file: {resolved}")
        with open(resolved, "rb") as f:
            if f.read(5) != b"%PDF-":
                raise ToolError(f"{resolved.name} isn't a PDF (it doesn't start with %PDF-)")
        last_page = first_page if last_page is None else last_page
        if not (isinstance(first_page, int) and isinstance(last_page, int) and 1 <= first_page <= last_page):
            raise ToolError("first_page and last_page must be page numbers, with first_page <= last_page")
        if last_page - first_page + 1 > self.limits.max_pdf_pages:
            raise ToolError(f"Can read at most {self.limits.max_pdf_pages} pages per call")

        import pdfplumber  # only needed here, and slow to import
        try:
            with pdfplumber.open(resolved) as pdf:
                page_count = len(pdf.pages)
                if first_page > page_count:
                    raise ToolError(f"{resolved.name} has only {page_count} pages")
                pages = {n: pdf.pages[n - 1].extract_text() or "" for n in range(first_page, min(last_page, page_count) + 1)}
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"Couldn't read {resolved.name} as a PDF: {type(e).__name__}: {e}") from None
        return {"file": str(resolved), "page_count": page_count, "pages": {str(n): text for n, text in pages.items()}}

    # ---- save_file ----

    def save(self, staged_name, filename, replace=False):
        _plain_name(staged_name, "staged_name")
        if not STAGED_NAME.match(staged_name):
            raise ToolError(f"{staged_name!r} isn't a staged name from fetch_file")
        _plain_name(filename, "filename")
        if not isinstance(replace, bool):
            raise ToolError("replace must be true or false")
        staged = self.staging_dir / staged_name
        if staged.is_symlink() or not staged.is_file():
            raise ToolError(f"No staged file {staged_name!r}; fetch it first (staged files only last for this run)")

        target = self.data_dir / filename
        if target.is_symlink():
            raise ToolError(f"{filename!r} in the data folder is a link; refusing to write through it")
        exists = target.exists()
        if exists and not target.is_file():
            raise ToolError(f"{filename!r} in the data folder isn't a regular file")
        if exists and not replace:
            raise ToolError(f"{filename!r} already exists. Only replace it for a revision the runbook allows, "
                            "by calling save_file again with replace: true")

        # Copy to a temp name in the data folder first, then move it into place in one step, so a failure part-way
        # never leaves a half-written file under the real name
        tmp = self.data_dir / f".{filename}.{secrets.token_hex(4)}.tmp"
        try:
            _copy_file(staged, tmp)
            if replace:
                os.replace(tmp, target)
            else:
                try:
                    os.link(tmp, target)  # fails if target appeared in the meantime, unlike a rename
                except FileExistsError:
                    raise ToolError(f"{filename!r} already exists") from None
        except OSError as e:
            raise ToolError(f"Couldn't save {filename!r}: {type(e).__name__}: {e}") from None
        finally:
            tmp.unlink(missing_ok=True)
        return {
            "saved": str(target.relative_to(self.env.root)),
            "size": target.stat().st_size,
            "sha1": _sha1(target),
            "replaced": exists,
        }


def _copy_file(source, target):
    shutil.copyfile(source, target)


async def _call(fn, *args):
    """Run a blocking tool body in a thread (so parallel tool calls don't block each other), as a tool result."""
    try:
        return _text_result(await asyncio.to_thread(fn, *args))
    except ToolError as e:
        return _error_result(str(e))


def build_sourcing_tools(env, staging_dir, limits=Limits()):
    """The three tools for one run, as SDK tool objects (call .handler(args) to use one directly in tests)."""
    tools = SourcingTools(env, staging_dir, limits)
    host = tools.host

    @tool("fetch_file",
          f"Download a file from {host} into this run's staging folder. Only https URLs on {host} are allowed, "
          "including after redirects. Nothing goes into the data folder until you call save_file. Returns the staged "
          "name and path, size, SHA-1, the server's Content-Type and suggested file name, whether the file really "
          "is a PDF (is_pdf), and identical_stored_files: files already in the data folder with the same bytes.",
          {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]})
    async def fetch_file(args):
        return await _call(tools.fetch, args.get("url"))

    @tool("read_pdf_text",
          f"Read the text of up to {limits.max_pdf_pages} pages of a PDF, e.g. its cover page (first_page 1). The PDF "
          "must be in the data folder or this run's staging folder. path is a path from fetch_file or a file in the "
          "data folder.",
          {"type": "object",
           "properties": {"path": {"type": "string"},
                          "first_page": {"type": "integer", "minimum": 1, "default": 1},
                          "last_page": {"type": "integer", "minimum": 1}},
           "required": ["path"]})
    async def read_pdf_text(args):
        return await _call(tools.read_pdf, args.get("path"), args.get("first_page", 1), args.get("last_page"))

    @tool("save_file",
          "Copy a staged file (from fetch_file) into the data folder under filename, a plain file name with no "
          "folders. Refuses to overwrite an existing file unless replace is true, which is only for a revision the "
          "runbook allows.",
          {"type": "object",
           "properties": {"staged_name": {"type": "string"},
                          "filename": {"type": "string"},
                          "replace": {"type": "boolean", "default": False}},
           "required": ["staged_name", "filename"]})
    async def save_file(args):
        return await _call(tools.save, args.get("staged_name"), args.get("filename"), args.get("replace", False))

    return [fetch_file, read_pdf_text, save_file]


def build_sourcing_server(env, staging_dir, limits=Limits()):
    return create_sdk_mcp_server(SERVER_NAME, tools=build_sourcing_tools(env, staging_dir, limits))
