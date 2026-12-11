"""Standalone, loopback-only OSS reader for the APK's optional SSH forward."""

from __future__ import annotations

import os
import re
import secrets
from html import escape
from urllib.parse import quote, urlsplit

import uvicorn
from csm.api.oss_preview import OSS_CONTENT_PREFIX, router
from csm.config import settings
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.security import HTTPBasic
from starlette.middleware.trustedhost import TrustedHostMiddleware

_VIEW_PREFIX = "/api/files/oss/view/"
_KEY = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/?")
_CSS = """body{font:16px/1.5 system-ui;margin:0;color:#20211f;background:#fff}
main{max-width:36rem;margin:0 auto;padding:1.25rem}
form{display:flex;gap:.5rem}input,button{font:inherit;padding:.55rem;border:1px solid #777;border-radius:.4rem}
input{min-width:0;flex:1}button{background:#20211f;color:#fff}
.viewer{height:100dvh;display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:.8rem;padding:.8rem 1rem;border-bottom:1px solid #ddd}
header strong{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
header a{flex:none;color:#252525}iframe{border:0;width:100%;flex:1;min-height:0}"""


def _key_from_address(address: str) -> str:
    if address.startswith("s3://"):
        key = address[5:]
    else:
        try:
            supplied = urlsplit(address)
            base = urlsplit(settings.oss_base_url)
        except ValueError as exc:
            raise HTTPException(400, "无效的 OSS 地址") from exc
        base_path = base.path.rstrip("/") + "/"
        if (
            supplied.scheme not in {"http", "https"}
            or (supplied.scheme, supplied.netloc) != (base.scheme, base.netloc)
            or not supplied.path.startswith(base_path)
        ):
            raise HTTPException(400, "请输入 s3:// 路径或公司 OSS 地址")
        key = supplied.path[len(base_path):]
    if not _KEY.fullmatch(key) or any(part in {".", ".."} for part in key.split("/")):
        raise HTTPException(400, "无效的 OSS 路径")
    return key


def _page(body: str) -> HTMLResponse:
    return HTMLResponse(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>OSS</title><style>{_CSS}</style>{body}</html>",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
            "frame-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
        },
    )


def create_app(password: str = "", prefixes: tuple[str, ...] = ()) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    basic = HTTPBasic(auto_error=False)

    @app.middleware("http")
    async def check_access(request: Request, call_next):
        path = request.url.path
        if password and path != "/healthz" and not path.startswith(OSS_CONTENT_PREFIX):
            try:
                credentials = await basic(request)
            except HTTPException:
                credentials = None
            if not credentials or not secrets.compare_digest(
                credentials.password.encode(), password.encode(),
            ):
                return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="OSS Reader"'})

        # Check both endpoints so a signed link for an allowed directory
        # cannot be reused to read other objects in the same bucket.
        key = None
        if path.startswith(_VIEW_PREFIX):
            key = path[len(_VIEW_PREFIX):]
        elif path.startswith(OSS_CONTENT_PREFIX):
            _, _, key = path[len(OSS_CONTENT_PREFIX):].partition("/")
        if key is not None and prefixes and not any(
            key == prefix or key.startswith(prefix + "/") for prefix in prefixes
        ):
            return HTMLResponse("这个 OSS 路径不在已配置的目录范围内。", status_code=403)
        return await call_next(request)

    @app.get("/healthz")
    def health() -> Response:
        return Response(status_code=204, headers={"X-Oss-Reader": "1", "Cache-Control": "no-store"})

    @app.get("/")
    def home() -> HTMLResponse:
        return _page(
            '<main><h1>OSS</h1><form action="/open"><input name="uri" required '
            'type="text" aria-label="OSS 路径" placeholder="粘贴 OSS 路径或链接">'
            '<button type="submit">打开</button></form></main>',
        )

    @app.get("/open")
    def open_file(uri: str) -> HTMLResponse:
        try:
            key = _key_from_address(uri.strip())
        except HTTPException as exc:
            return _page(f'<main><p>{escape(exc.detail)}</p><a href="/">返回</a></main>')
        preview_url = escape(_VIEW_PREFIX + quote(key, safe="/"), quote=True)
        name = escape(key.rstrip("/").rsplit("/", 1)[-1])
        download = (
            f'<a href="{preview_url}?download=true">下载</a>'
            if "." in name and not key.endswith("/") else ""
        )
        return _page(
            '<div class="viewer"><header><a href="/">返回</a>'
            f'<strong>{name}</strong>{download}</header>'
            f'<iframe title="{name}" sandbox="allow-scripts" src="{preview_url}"></iframe></div>',
        )

    app.include_router(router)
    return app


def _factory() -> FastAPI:
    return create_app(
        password=os.getenv("OSS_READER_PASSWORD", ""),
        prefixes=tuple(
            prefix.strip().strip("/") for prefix in os.getenv("OSS_READER_PREFIXES", "").split(",")
            if prefix.strip().strip("/")
        ),
    )


if __name__ == "__main__":
    uvicorn.run(_factory(), host="127.0.0.1", port=settings.oss_reader_port, access_log=False)
