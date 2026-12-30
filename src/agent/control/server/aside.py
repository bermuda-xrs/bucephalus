from __future__ import annotations

import asyncio
import contextvars
import threading


async def aside(fn, *args, **kwargs):
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    copied = contextvars.copy_context()

    def work():
        try:
            outcome = (True, fn(*args, **kwargs))
        except BaseException as e:
            outcome = (False, e)

        def settle():
            if future.done():
                return
            ok, value = outcome
            try:
                if ok:
                    future.set_result(value)
                else:
                    future.set_exception(value)
            except asyncio.InvalidStateError:
                pass

        try:
            loop.call_soon_threadsafe(settle)
        except RuntimeError:
            pass

    threading.Thread(target=copied.run, args=(work,), daemon=True).start()
    return await future
