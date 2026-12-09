"""Streamlit launcher with Windows asyncio noise suppression."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence
from typing import Any

_POLICY_MARKER = "_garmin_dashboard_handles_proactor_reset"


def _is_proactor_connection_reset(context: dict[str, Any]) -> bool:
    exc = context.get("exception")
    if not isinstance(exc, ConnectionResetError):
        return False
    if getattr(exc, "winerror", None) != 10054:
        return False

    callback = repr(context.get("handle", ""))
    message = str(context.get("message", ""))
    return "_ProactorBasePipeTransport._call_connection_lost" in callback or (
        "_ProactorBasePipeTransport._call_connection_lost" in message
    )


def _handle_asyncio_exception(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    if _is_proactor_connection_reset(context):
        return

    loop.default_exception_handler(context)


def _install_windows_asyncio_policy() -> None:
    """Suppress benign Proactor disconnect tracebacks without changing loop type."""
    if sys.platform != "win32":
        return

    policy_cls = getattr(asyncio, "WindowsProactorEventLoopPolicy", None)
    if policy_cls is None:
        return

    if getattr(asyncio.get_event_loop_policy(), _POLICY_MARKER, False):
        return

    class GarminDashboardWindowsProactorPolicy(policy_cls):  # type: ignore[misc, valid-type]
        def new_event_loop(self) -> asyncio.AbstractEventLoop:
            loop = super().new_event_loop()
            loop.set_exception_handler(_handle_asyncio_exception)
            return loop

    policy = GarminDashboardWindowsProactorPolicy()
    setattr(policy, _POLICY_MARKER, True)
    asyncio.set_event_loop_policy(policy)


def main(argv: Sequence[str] | None = None, *, cli: Any | None = None) -> Any:
    """Run Streamlit after installing Windows asyncio exception handling."""
    _install_windows_asyncio_policy()

    args = list(sys.argv[1:] if argv is None else argv)
    if cli is None:
        from streamlit.web import cli as streamlit_cli

        cli = streamlit_cli.main

    return cli(args=args, prog_name="streamlit")


if __name__ == "__main__":
    main()
