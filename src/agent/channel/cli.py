from __future__ import annotations

import sys

from .. import keystore


def cmd_channel(ctx, args, console) -> int:
    from .telegram import allowed_senders, build
    from ..security.origin import CHANNEL_DENIED

    cfg = ctx.config.channels.telegram
    if not cfg.enabled:
        console.print("channels.telegram.enabled is false. Nothing started.")
        return 2
    if not allowed_senders(ctx.conn, cfg):
        console.print(
            "No Telegram sender is allowed, which means NOBODY. Add your own Telegram user id to "
            "channels.telegram.allowed_senders before starting the bot; one you revoked in the console is allowed again there."
            )
        return 2
    if not keystore.get(cfg.token_env):
        console.print(
            f"no bot token: set {cfg.token_env}. It must not go in config.yaml.")
        return 2

    bot = build(ctx)
    console.print(
        f"telegram bot polling; {len(allowed_senders(ctx.conn, cfg))} allowed sender(s); "
        f"channel tasks are denied {', '.join(sorted(CHANNEL_DENIED))}")
    try:
        bot.serve_forever(say=console.print)
    except KeyboardInterrupt:
        return 0
    return 0


def cmd_acp(ctx, args, console) -> int:
    try:
        from .acp import serve
    except ImportError:
        print("bucephalus acp needs the editor extra: pip install 'bucephalus[ide]'", file=sys.stderr)
        return 2
    serve(ctx)
    return 0


def register(sub) -> None:
    ch = sub.add_parser("channel", help="run the Telegram bot (long poll)")
    ch.set_defaults(fn=cmd_channel)

    sub.add_parser("acp", help="serve the Agent Client Protocol on stdio, for Zed, JetBrains and other editors").set_defaults(
        fn=cmd_acp)
