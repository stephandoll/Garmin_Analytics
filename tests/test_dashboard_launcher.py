"""Tests for the Streamlit dashboard launcher."""

from __future__ import annotations

import asyncio

import pytest

from garmin_dashboard import launcher


def test_main_installs_policy_before_delegating(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, object]] = []

    def fake_install_policy() -> None:
        calls.append(("policy", None))

    def fake_cli(**kwargs: object) -> int:
        calls.append(("cli", kwargs))
        return 0

    monkeypatch.setattr(launcher, "_install_windows_asyncio_policy", fake_install_policy)

    assert launcher.main(["run", "app.py", "--server.port", "8501"], cli=fake_cli) == 0
    assert calls == [
        ("policy", None),
        (
            "cli",
            {
                "args": ["run", "app.py", "--server.port", "8501"],
                "prog_name": "streamlit",
            },
        ),
    ]


def test_windows_policy_wraps_proactor_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[object] = []
    loops: list[FakeLoop] = []

    class FakeLoop:
        def __init__(self) -> None:
            self.exception_handler = None

        def set_exception_handler(self, handler) -> None:
            self.exception_handler = handler

    class FakeProactorPolicy:
        def new_event_loop(self) -> FakeLoop:
            loop = FakeLoop()
            loops.append(loop)
            return loop

    monkeypatch.setattr(launcher.sys, "platform", "win32")
    monkeypatch.setattr(
        launcher.asyncio,
        "WindowsProactorEventLoopPolicy",
        FakeProactorPolicy,
        raising=False,
    )
    monkeypatch.setattr(launcher.asyncio, "get_event_loop_policy", lambda: object())
    monkeypatch.setattr(launcher.asyncio, "set_event_loop_policy", created.append)

    launcher._install_windows_asyncio_policy()

    assert len(created) == 1
    assert getattr(created[0], launcher._POLICY_MARKER)
    loop = created[0].new_event_loop()
    assert loops == [loop]
    assert loop.exception_handler is launcher._handle_asyncio_exception


def test_windows_policy_keeps_existing_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    class ExistingPolicy:
        pass

    existing = ExistingPolicy()
    setattr(existing, launcher._POLICY_MARKER, True)

    monkeypatch.setattr(launcher.sys, "platform", "win32")
    monkeypatch.setattr(launcher.asyncio, "WindowsProactorEventLoopPolicy", object, raising=False)
    monkeypatch.setattr(launcher.asyncio, "get_event_loop_policy", lambda: existing)

    def fail_if_called(_policy: object) -> None:
        raise AssertionError("existing launcher policy should not be replaced")

    monkeypatch.setattr(launcher.asyncio, "set_event_loop_policy", fail_if_called)

    launcher._install_windows_asyncio_policy()


def test_asyncio_handler_suppresses_proactor_connection_reset() -> None:
    calls: list[dict[str, object]] = []

    class FakeLoop:
        def default_exception_handler(self, context: dict[str, object]) -> None:
            calls.append(context)

    exc = ConnectionResetError("closed")
    exc.winerror = 10054  # type: ignore[attr-defined]

    launcher._handle_asyncio_exception(
        FakeLoop(),  # type: ignore[arg-type]
        {
            "exception": exc,
            "handle": "<Handle _ProactorBasePipeTransport._call_connection_lost(None)>",
        },
    )

    assert calls == []


def test_asyncio_handler_keeps_unrelated_errors_visible() -> None:
    calls: list[dict[str, object]] = []

    class FakeLoop:
        def default_exception_handler(self, context: dict[str, object]) -> None:
            calls.append(context)

    context = {"exception": RuntimeError("boom")}

    launcher._handle_asyncio_exception(FakeLoop(), context)  # type: ignore[arg-type]

    assert calls == [context]


def test_policy_noops_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher.sys, "platform", "linux")

    def fail_if_called() -> asyncio.AbstractEventLoopPolicy:
        raise AssertionError("event loop policy should not be inspected")

    monkeypatch.setattr(launcher.asyncio, "get_event_loop_policy", fail_if_called)

    launcher._install_windows_asyncio_policy()
