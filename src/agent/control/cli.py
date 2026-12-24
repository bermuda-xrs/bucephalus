from __future__ import annotations


def cmd_serve(ctx, args, console) -> int:
    import uvicorn

    from .guard import resolve_token
    from .server import GRACEFUL_SHUTDOWN_S, console_url, create_app
    from .system import hold_console_lock

    lock = hold_console_lock(ctx)
    try:
        console.print(f"control plane: {console_url(args.port, resolve_token(ctx.config.root), args.host)}")
        uvicorn.run(create_app(ctx), host=args.host, port=args.port, log_level="warning",
                    timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S)
    finally:
        if lock:
            lock.release()
    return 0


def cmd_restore(ctx, args, console) -> int:
    from . import system
    from ..runlock import RunLockBusy

    try:
        r = system.restore(ctx, args.backup)
    except system.Unsound as e:
        console.print(f"not restored: the backup fails its check: {e}", style="red")
        return 1
    except RunLockBusy:
        console.print("not restored: the console is running; stop it first", style="red")
        return 2
    except OSError as e:
        console.print(f"not restored: {e}. Stop anything else using the state folder and try again; "
                      "what was already moved is in the newest replaced-* folder there.", style="red")
        return 1
    console.print(f"restored {r['restored']}: {r['tasks']} tasks, {r['events']} records. "
                  f"What it replaced is in {r['replaced']}")
    return 0


def register(sub) -> None:
    rs = sub.add_parser("restore", help="put a backup in place of the current record; the console must be stopped")
    rs.add_argument("backup", help="a backup zip made on the System page")
    rs.set_defaults(fn=cmd_restore)

    sv = sub.add_parser("serve", help="run the control plane")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8901)
    sv.set_defaults(fn=cmd_serve)
