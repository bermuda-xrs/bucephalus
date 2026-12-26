from __future__ import annotations

import json
import re

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from ...kernel.integrity import IntegrityError
from ...models.base import BackendError
from .shared import model_trouble

SURROGATE = re.compile(rb"\\u[dD][89a-fA-F]")
NOT_TEXT = "The request holds text that is not valid Unicode, so nothing was done. Send it again without the broken characters."


def _broken_text(body: bytes) -> bool:
    if not SURROGATE.search(body):
        return False
    try:
        json.dumps(json.loads(body), ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return True
    except (ValueError, RecursionError):
        pass  # not JSON at all: the route answers that
    return False


class CheckedRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()
        if self.body_field is None:
            return handle

        async def checked(request):
            if _broken_text(await request.body()):
                return JSONResponse({"detail": NOT_TEXT}, status_code=400)
            return await handle(request)

        return checked


async def _say_what_is_wrong(request, e: RequestValidationError) -> JSONResponse:
    # the default answer repeats the input, and an input that JSON cannot hold turned it into a crash
    wrong = [f"{'.'.join(str(x) for x in err['loc'][1:]) or err['loc'][0]}: {err['msg']}" for err in e.errors()[:10]]
    return JSONResponse({"detail": "; ".join(wrong).encode("utf-8", "replace").decode("utf-8")[:2000]}, status_code=422)


async def _say_it_is_damaged(request, e: IntegrityError) -> JSONResponse:
    return JSONResponse({"detail": str(e)}, status_code=409)


async def _say_what_the_model_said(request, e: BackendError) -> JSONResponse:
    return JSONResponse({"detail": model_trouble(e)}, status_code=502)


def install(app: FastAPI) -> None:
    app.router.route_class = CheckedRoute
    app.add_exception_handler(RequestValidationError, _say_what_is_wrong)
    app.add_exception_handler(IntegrityError, _say_it_is_damaged)
    app.add_exception_handler(BackendError, _say_what_the_model_said)
