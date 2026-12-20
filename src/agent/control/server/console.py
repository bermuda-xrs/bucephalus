from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel



CONTROL = Path(__file__).parents[1]


class BackgroundIn(BaseModel):
    content_b64: str


def register(app: FastAPI, ctx) -> None:
    @app.get("/system")
    def get_system() -> dict:
        from .. import system

        return system.info(ctx)

    @app.post("/system/backup")
    def post_backup() -> dict:
        from .. import system

        try:
            return system.backup(ctx)
        except system.SyncedFolder as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/system/backups")
    def get_backups() -> dict:
        from .. import system

        return {"backups": system.listing()}

    @app.get("/system/backups/{name}")
    def get_backup(name: str):
        from .. import system

        p = system.find(name)
        if p is None:
            raise HTTPException(404, "no such backup")
        return FileResponse(p, media_type="application/zip", filename=name)

    @app.post("/system/backups/{name}/check")
    def check_backup(name: str) -> dict:
        from .. import system

        p = system.find(name)
        if p is None:
            raise HTTPException(404, "no such backup")
        return {"name": name, **system.check(p)}

    @app.get("/documents")
    def get_documents() -> dict:
        from .. import docs

        root = docs.source_root()
        return {"available": root is not None, "docs": docs.listing(root)}

    @app.get("/documents/{name}")
    def get_document(name: str) -> dict:
        from .. import docs

        p = docs.files(docs.source_root()).get(name)
        if p is None:
            raise HTTPException(404, "no such document")
        return {"name": name, "kind": docs.kind(name), "text": p.read_text(encoding="utf-8", errors="replace")}

    @app.get("/analytics")
    def get_analytics(days: int = 30) -> dict:
        from ..analytics import usage

        if days not in (7, 30, 90):
            raise HTTPException(422, "days must be 7, 30 or 90")
        return usage(ctx.conn, days)

    @app.get("/panels/{name}")
    def get_panel(name: str) -> dict:
        from .. import panels

        fn = {"schedules": panels.schedules, "channels": panels.channels,
              "integrity": panels.integrity, "measurement": panels.measurement,
              "settings": panels.settings, "logs": panels.logs}.get(name)
        if fn is None:
            raise HTTPException(404, "no such panel")
        return fn(ctx)

    @app.get("/theme")
    def get_theme() -> dict:
        from ...tui.theme import banner_text, find_asset, load

        t = load(find_asset(ctx.config.ui.theme, ctx) or "")
        t["banner_path"] = str(find_asset(t["banner_path"], ctx) or "")
        return {"colors": t["colors"], "banner": banner_text(t, glyphs=True)}

    @app.get("/background")
    def get_background():
        from fastapi.responses import Response

        from .. import background

        got = background.current(ctx)
        if not got:
            raise HTTPException(404, "no background image")
        return Response(got[0], media_type=got[1], headers={"Cache-Control": "no-store", "X-Background": got[2]})

    @app.put("/background")
    def put_background(body: BackgroundIn) -> dict:
        from .. import background

        try:
            return background.save(body.content_b64)
        except background.NotBase64 as e:
            raise HTTPException(400, str(e)) from None
        except background.TooLarge as e:
            raise HTTPException(413, str(e)) from None
        except background.NotAnImage as e:
            raise HTTPException(415, str(e)) from None

    @app.delete("/background")
    def delete_background() -> dict:
        from .. import background

        background.clear()
        return {"removed": True}

    @app.get("/health")
    def health() -> dict:
        return {
            "ok": True,
            "backends": sorted(ctx.backends),
        }

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html = (CONTROL / "ui.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    from fastapi.responses import Response

    for name, media in (("ui.js", "text/javascript"), ("md.js", "text/javascript"),
                        ("force-graph.min.js", "text/javascript"), ("ui.css", "text/css")):
        def asset(name=name, media=media) -> Response:
            body = (CONTROL / name).read_text(encoding="utf-8")
            return Response(body, media_type=media, headers={"Cache-Control": "no-store"})
        app.get(f"/{name}", include_in_schema=False)(asset)
