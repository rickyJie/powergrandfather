"""Read OSS files through PGF without sending the browser to the OSS host."""

import hashlib
import hmac
import mimetypes
import re
import secrets
import time
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx
import markdown
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, StreamingResponse

from csm.api.files import _OSS_KEY_RE
from csm.config import settings

OSS_CONTENT_PREFIX = "/api/files/oss/content/"
router = APIRouter(prefix="/api/files/oss", tags=["files"])
_ticket_secret = secrets.token_bytes(32)
_MAX_TEXT_BYTES = 1024 * 1024
_MEDIA_EXTS = {".css", ".js", ".mjs", ".json", ".woff", ".woff2", ".svg"}


def _bucket(key: str) -> str:
    bucket, _, name = key.partition("/")
    if (
        not bucket or not _OSS_KEY_RE.fullmatch(key) or bucket in {".", ".."}
        or any(part in {".", ".."} for part in name.split("/"))
    ):
        raise HTTPException(400, "Invalid OSS path")
    return bucket


def _signature(bucket: str, expiry: str) -> str:
    return hmac.new(_ticket_secret, f"{bucket}:{expiry}".encode(), hashlib.sha256).hexdigest()


def _content_url(ticket: str, key: str) -> str:
    return f"{OSS_CONTENT_PREFIX}{ticket}/{quote(key, safe='/')}"


@router.get("/view/{key:path}")
def oss_view(key: str, download: bool = False) -> RedirectResponse:
    bucket = _bucket(key)
    expiry = str(int(time.time()) + 3600)
    ticket = f"{expiry}.{_signature(bucket, expiry)}"
    url = _content_url(ticket, key)
    if download:
        url += "?download=true"
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})


def _preview_headers(request: Request, ticket: str, bucket: str, scripts: bool) -> dict:
    # A sandboxed document has an opaque origin. The ticket lets its assets
    # load without the PGF cookie, and only grants reads under this bucket.
    source = f"{request.url.scheme}://{request.url.netloc}{OSS_CONTENT_PREFIX}{ticket}/{bucket}/"
    if not re.fullmatch(r"https?://[a-zA-Z0-9.\[\]:-]+/[^;\s]+", source):
        raise HTTPException(400, "Invalid preview origin")
    scripts_policy = f"script-src {source} 'unsafe-inline' https://cdn.plot.ly https://cdn.jsdelivr.net;"
    headers = {
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": (
            ("sandbox allow-scripts; " if scripts else "sandbox; ")
            + f"default-src 'none'; img-src {source} data: blob:; style-src {source} 'unsafe-inline'; "
            + f"font-src {source} data:; media-src {source} blob:; connect-src {source}; "
            + "base-uri 'none'; form-action 'none'; frame-ancestors 'self'; "
            + (scripts_policy if scripts else "")
        ),
    }
    if request.headers.get("origin") == "null":
        headers["Access-Control-Allow-Origin"] = "null"
    return headers


def _directory_links(page: str, ticket: str, bucket: str) -> str:
    # The OSS index uses root-relative anchors for file and parent paths.
    # Keep those in the current preview and under the same ticket's bucket.
    pattern = re.compile(r"""(<a\b[^>]*?\s+href\s*=\s*)(["'])(/[^"'?#]*)(\2)""", re.I)

    def replace(match: re.Match) -> str:
        key = match[3][1:]
        if (
            not (key == bucket or key.startswith(f"{bucket}/")) or not _OSS_KEY_RE.fullmatch(key)
            or any(part in {".", ".."} for part in key.split("/"))
        ):
            return match[0]
        return f"{match[1]}{match[2]}{_content_url(ticket, key)}{match[4]}"

    return pattern.sub(replace, page)


@router.get("/content/{ticket}/{key:path}")
async def oss_content(request: Request, ticket: str, key: str, download: bool = False):
    bucket = _bucket(key)
    expiry, _, signature = ticket.partition(".")
    if (
        not re.fullmatch(r"\d{1,12}", expiry) or int(expiry) <= time.time()
        or not re.fullmatch(r"[0-9a-f]{64}", signature)
        or not hmac.compare_digest(_signature(bucket, expiry), signature)
    ):
        raise HTTPException(403, "OSS link expired or invalid. Open it again from the session.")
    if not settings.oss_base_url:
        raise HTTPException(503, "OSS is not configured on this PGF server")

    suffix = PurePosixPath(key).suffix.lower()
    markdown_file = suffix in {".md", ".markdown"}
    text_file = suffix in {".txt", ".log"}
    markdown_preview = markdown_file and not download
    dest = request.headers.get("sec-fetch-dest")
    text_preview = text_file and dest in {"document", "iframe"} and not download
    client = httpx.AsyncClient(trust_env=False, timeout=20, follow_redirects=False)
    headers = {"Accept-Encoding": "identity"}
    if not (markdown_preview or text_preview) and (range_header := request.headers.get("range")):
        headers["Range"] = range_header
    try:
        upstream = await client.send(client.build_request(
            "GET", f"{settings.oss_base_url.rstrip('/')}/{quote(key, safe='/')}",
            # The gateway wraps Markdown and logs in its own preview page by default.
            params={"view": "raw"} if download or markdown_file or text_file else None,
            headers=headers,
        ), stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(502, "PGF could not reach OSS") from exc

    if upstream.status_code not in {200, 206}:
        status = upstream.status_code
        canonical_directory = (
            status in {301, 302, 307, 308} and key.endswith("/")
            and upstream.headers.get("location") == "/" + key.rstrip("/")
        )
        await upstream.aclose()
        await client.aclose()
        if canonical_directory:
            query = "?download=true" if download else ""
            return RedirectResponse(
                _content_url(ticket, key.rstrip("/")) + query,
                status_code=302, headers={"Cache-Control": "no-store"},
            )
        if status in {401, 403, 404, 416}:
            raise HTTPException(403 if status == 401 else status, "OSS file unavailable")
        raise HTTPException(502, "OSS did not return a file")

    media_type = upstream.headers.get("content-type", "").split(";", 1)[0].lower()
    guessed = mimetypes.guess_type(key)[0]
    if media_type in {"", "application/octet-stream"}:
        media_type = guessed or "application/octet-stream"
    html = media_type == "text/html" or suffix in {".html", ".htm"}
    directory = media_type == "text/html" and not suffix and not download
    try:
        response_headers = _preview_headers(request, ticket, bucket, scripts=html and not download)
    except HTTPException:
        await upstream.aclose()
        await client.aclose()
        raise
    if markdown_preview or text_preview or directory:
        try:
            data = bytearray()
            async for block in upstream.aiter_bytes(chunk_size=64 * 1024):
                data.extend(block)
                if len(data) > _MAX_TEXT_BYTES:
                    break
        finally:
            await upstream.aclose()
            await client.aclose()
        too_large = len(data) > _MAX_TEXT_BYTES
        source = data[:_MAX_TEXT_BYTES].decode("utf-8", errors="replace")
        if text_preview:
            if too_large:
                source += "\n\n[Preview limited to the first 1 MiB. Download for the full file.]"
            return PlainTextResponse(source, headers=response_headers)
        if too_large:
            raise HTTPException(413, "This page is too large to preview. Open a file directly.")
        if directory:
            return HTMLResponse(_directory_links(source, ticket, bucket), headers=response_headers)
        renderer = markdown.Markdown(extensions=["tables", "fenced_code"])
        renderer.preprocessors.deregister("html_block")
        renderer.inlinePatterns.deregister("html")
        rendered = renderer.convert(source)
        return HTMLResponse(
            '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<style>body{margin:1rem;font:16px/1.6 system-ui;overflow-wrap:anywhere}'
            'img{max-width:100%}pre{overflow:auto}table{border-collapse:collapse}'
            'td,th{border:1px solid #888;padding:.25em .5em}</style>' + rendered,
            headers=response_headers,
        )

    inline = (
        html or media_type in {"text/plain", "application/pdf"}
        or media_type.startswith(("image/", "audio/", "video/"))
        or (suffix in _MEDIA_EXTS and dest not in {"document", "iframe"})
    )
    if text_file:
        media_type, inline = "text/plain", True
    elif html:
        media_type = "text/html"
    name = quote(PurePosixPath(key).name, safe="")
    disposition = "inline" if inline and not download else "attachment"
    response_headers["Content-Disposition"] = f"{disposition}; filename*=UTF-8''{name}"
    for header in ("content-range", "accept-ranges", "content-encoding"):
        if header in upstream.headers:
            response_headers[header] = upstream.headers[header]

    async def chunks():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(chunks(), upstream.status_code, headers=response_headers, media_type=media_type)
