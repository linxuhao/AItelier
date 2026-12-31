"""CLI entry point: one bounded ``dev-preview-session/v0`` JSON object on stdout."""
from __future__ import annotations

import argparse
import math
import os
import sys
import uuid
from types import SimpleNamespace

from .config import MAX_TIMEOUT_SEC, PreviewError, load_config
from .envelope import (base_envelope, emit_envelope, sanitize_text)
from .session import (CommandContext, _attach_reconciliation_from_session,
                      _public_slot, cmd_check, cmd_health, cmd_logs, cmd_look,
                      cmd_play, cmd_reload, cmd_start, cmd_stop, watch_main)
from .slots import CancelToken


class CliUsage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # noqa: D401 - argparse hook
        raise CliUsage(message)


def _finite_timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a finite number") from exc
    if not math.isfinite(value) or value > MAX_TIMEOUT_SEC:
        raise argparse.ArgumentTypeError(
            f"timeout must be finite and <= {int(MAX_TIMEOUT_SEC)}")
    return value


def build_parser() -> _Parser:
    parser = _Parser(prog="dev-preview", add_help=False)
    sub = parser.add_subparsers(dest="command", parser_class=_Parser)

    p = sub.add_parser("start", add_help=False)
    p.add_argument("--project", required=True)
    p.add_argument("--attempt", required=True)
    p.add_argument("--worktree", required=True)
    p.add_argument("--untracked", choices=("include-nonignored", "refuse"),
                   default="include-nonignored")
    p.add_argument("--runtime", choices=("windowed", "headless"), default="windowed")
    p.add_argument("--reuse-cache", action="store_true")

    p = sub.add_parser("check", add_help=False)
    p.add_argument("session_id")
    p.add_argument("--web", action="store_true")
    p.add_argument("--timeout", type=_finite_timeout, default=None)

    p = sub.add_parser("reload", add_help=False)
    p.add_argument("session_id")
    p.add_argument("--reuse-cache", action="store_true")

    p = sub.add_parser("look", add_help=False)
    p.add_argument("session_id")
    p.add_argument("--timeout", type=_finite_timeout, default=None)

    p = sub.add_parser("play", add_help=False)
    p.add_argument("session_id")
    p.add_argument("--actions", required=True)
    p.add_argument("--timeout", type=_finite_timeout, default=None)

    p = sub.add_parser("logs", add_help=False)
    p.add_argument("session_id")
    p.add_argument("--stream", choices=("stdout", "stderr", "all"), default="all")
    p.add_argument("--tail", type=int, default=None)

    p = sub.add_parser("stop", add_help=False)
    p.add_argument("session_id")

    p = sub.add_parser("health", add_help=False)
    p.add_argument("--session", default=None)
    return parser


def _minimal_cfg():
    return SimpleNamespace(
        worker_id=os.environ.get("AITELIER_DEV_PREVIEW_WORKER_ID") or None,
        owner=os.environ.get("AITELIER_DEV_PREVIEW_OWNER") or None,
        attempt_id=os.environ.get("AITELIER_DEV_PREVIEW_ATTEMPT") or None,
        project_id=os.environ.get("AITELIER_DEV_PREVIEW_PROJECT") or None,
        log_tail_bytes=4096,
    )


def _error_envelope(ctx_or_cfg, command: str, operation_id: str,
                    exc: PreviewError, *, session=None,
                    requested_session=None, slot=None) -> dict:
    if session is None and exc.blocked_by == "not_authorized":
        requested_session = None
    env = base_envelope(ctx_or_cfg, command, operation_id, session=session,
                        requested_session=requested_session,
                        status=exc.status, ok=False)
    env["refusal"] = exc.refusal()
    if slot:
        env["slot"] = slot
    if exc.extra:
        env["result"].update(exc.extra)
    return env


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    argv = [sanitize_text(a) or "" for a in raw_argv]
    if argv and argv[0] == "_watch":
        return watch_main(argv[1:])
    hint = (sanitize_text(argv[0], 64) if argv and not argv[0].startswith("-")
            else "unknown") or "unknown"
    op_id = "preview-op-" + uuid.uuid4().hex[:16]
    try:
        args = build_parser().parse_args(argv)
        if not getattr(args, "command", None):
            raise CliUsage("a command is required")
    except CliUsage as exc:
        err = PreviewError("invalid_argument",
                           "invalid command line or unsupported caller argument",
                           blocked_by="not_authorized", status="refused", exit_code=2)
        requested = (sanitize_text(argv[1], 64) if len(argv) > 1 and
                     not argv[1].startswith("-") else None)
        env = _error_envelope(_minimal_cfg(), hint, op_id, err,
                              requested_session=requested)
        emit_envelope(env)
        print("dev-preview diagnostic: " + sanitize_text(str(exc), 300),
              file=sys.stderr)
        return 2
    try:
        cfg = load_config(allow_invalid_preview=(args.command == "stop"))
    except PreviewError as exc:
        env = _error_envelope(_minimal_cfg(), args.command, op_id, exc)
        emit_envelope(env)
        return exc.exit_code
    except Exception as exc:
        print("dev-preview diagnostic: " + sanitize_text(
            f"{type(exc).__name__}: {exc}", 400), file=sys.stderr)
        err = PreviewError("config_invalid", "preview configuration is invalid",
                           blocked_by="not_authorized", status="refused")
        env = _error_envelope(_minimal_cfg(), args.command, op_id, err)
        emit_envelope(env)
        return 1
    ctx = CommandContext(cfg, args.command)
    if getattr(args, "session_id", None):
        ctx.requested_session = args.session_id
    if args.command == "health" and getattr(args, "session", None):
        ctx.requested_session = args.session
    if args.command in ("look", "play") or (
            args.command == "check" and getattr(args, "web", False)):
        ctx.cancel = CancelToken()
        ctx.cancel.install()
    handlers = {
        "start": cmd_start, "check": cmd_check, "reload": cmd_reload,
        "look": cmd_look, "play": cmd_play, "logs": cmd_logs,
        "stop": cmd_stop, "health": cmd_health,
    }
    try:
        env = handlers[args.command](ctx, args)
        code = 0 if env.get("ok") else 1
    except PreviewError as exc:
        env = _error_envelope(cfg, args.command, ctx.operation_id, exc,
                              session=ctx.session,
                              requested_session=ctx.requested_session,
                              slot=ctx.slot)
        code = exc.exit_code
    except KeyboardInterrupt as ki:
        exc = PreviewError("cancelled", "cancelled/not rendered",
                           blocked_by="cancelled", status="refused",
                           error="preview request cancelled", exit_code=130)
        orig_extra = getattr(ki, "extra", None)
        if isinstance(orig_extra, dict):
            exc.extra.update(orig_extra)
        persisted = exc.extra.get("state_persisted") is not False
        _attach_reconciliation_from_session(exc, ctx.session,
                                            persisted=persisted)
        if (getattr(ki, "needs_reconciliation", False) or
                exc.extra.get("state_persisted") is False or
                exc.extra.get("residuals_persisted") is False):
            exc.needs_reconciliation = True
            if exc.extra.get("state_persisted") is False:
                exc.blocked_by = "owner_lost_requires_reconciliation"
        env = _error_envelope(cfg, args.command, ctx.operation_id, exc,
                              session=ctx.session,
                              requested_session=ctx.requested_session,
                              slot=ctx.slot)
        code = 130
    except Exception as exc:  # keep stdout one bounded JSON object
        print("dev-preview diagnostic: " + sanitize_text(
            f"{type(exc).__name__}: {exc}", 400), file=sys.stderr)
        err = PreviewError("internal_error",
                           f"internal preview error: {type(exc).__name__}",
                           status="failed", blocked_by="not_authorized")
        env = _error_envelope(cfg, args.command, ctx.operation_id, err,
                              session=ctx.session,
                              requested_session=ctx.requested_session,
                              slot=ctx.slot)
        code = 1
    emit_envelope(env)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
