"""Tests for the command dispatcher."""

from __future__ import annotations

# Built-in
import os
import sys
import threading
from unittest.mock import MagicMock

# Third-party
import pytest

# Mock Houdini modules before importing dispatcher
sys.modules.setdefault("hou", MagicMock())
sys.modules.setdefault("hdefereval", MagicMock())
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "houdini", "scripts", "python"))

# Force hython fallback (no hdefereval threading)
import fxhoudinimcp_server.dispatcher as _disp  # noqa: E402
from fxhoudinimcp_server.dispatcher import (  # noqa: E402
    _handler_registry,
    dispatch,
    list_commands,
    register_handler,
)

_disp.HAS_HDEFEREVAL = False


class TestHandlerRegistry:
    def setup_method(self):
        """Clear registry before each test."""
        _handler_registry.clear()

    def test_register_and_list(self):
        register_handler("b.cmd", lambda: None)
        register_handler("a.cmd", lambda: None)
        register_handler("c.cmd", lambda: None)
        assert list_commands() == ["a.cmd", "b.cmd", "c.cmd"]

    def test_register_overwrites(self):
        def fn1():
            return "first"

        def fn2():
            return "second"

        register_handler("test.cmd", fn1)
        register_handler("test.cmd", fn2)
        assert _handler_registry["test.cmd"] is fn2

    def test_list_empty(self):
        assert list_commands() == []


class TestDispatch:
    def setup_method(self):
        _handler_registry.clear()

    def test_success(self):
        def handler(name="world"):
            return {"greeting": f"hello {name}"}

        register_handler("test.greet", handler)
        result = dispatch("test.greet", {"name": "claude"})

        assert result["status"] == "success"
        assert result["data"] == {"greeting": "hello claude"}
        assert "timing_ms" in result
        assert isinstance(result["timing_ms"], float)

    def test_unknown_command(self):
        result = dispatch("nonexistent.command", {})
        assert result["status"] == "error"
        assert result["error"]["code"] == "UNKNOWN_COMMAND"
        assert "available_commands" in result["error"]

    def test_handler_exception(self):
        def bad_handler(**_):
            raise ValueError("something went wrong")

        register_handler("test.fail", bad_handler)
        result = dispatch("test.fail", {})

        assert result["status"] == "error"
        assert result["error"]["code"] == "ValueError"
        assert "something went wrong" in result["error"]["message"]
        assert "traceback" in result["error"]

    def test_timing_always_present(self):
        register_handler("test.noop", lambda **_: {})
        result = dispatch("test.noop", {})
        assert "timing_ms" in result
        assert result["timing_ms"] >= 0

    def test_handler_with_no_params(self):
        register_handler("test.simple", lambda **_: {"ok": True})
        result = dispatch("test.simple", {})
        assert result["status"] == "success"
        assert result["data"]["ok"] is True


class TestCommandTimeout:
    """FXHOUDINIMCP_TIMEOUT_<COMMAND>, then no deadline, then FXHOUDINIMCP_TIMEOUT, then the default."""

    def test_default(self, monkeypatch):
        monkeypatch.delenv("FXHOUDINIMCP_TIMEOUT", raising=False)
        monkeypatch.delenv("FXHOUDINIMCP_TIMEOUT_TOPS_COOK_TOP_NODE", raising=False)
        assert _disp.command_timeout("tops.cook_top_node") == _disp._COMMAND_TIMEOUT

    def test_global_override(self, monkeypatch):
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT", "5")
        assert _disp.command_timeout("nodes.create_node") == 5.0

    def test_per_command_wins_over_global(self, monkeypatch):
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT", "5")
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT_TOPS_COOK_TOP_NODE", "900")
        assert _disp.command_timeout("tops.cook_top_node") == 900.0
        assert _disp.command_timeout("nodes.create_node") == 5.0

    @pytest.mark.parametrize(
        "command",
        [
            "cache.write_cache",
            "rendering.start_render",
            "nodes.press_button",
            "dops.get_simulation_info",
        ],
    )
    def test_global_does_not_put_a_deadline_back(self, monkeypatch, command):
        # `fxhoudinimcp install` writes FXHOUDINIMCP_TIMEOUT=120 into the package.
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT", "120")
        assert _disp.command_timeout(command) is None
        assert _disp.command_timeout("nodes.create_node") == 120.0

    def test_per_command_still_puts_one_back(self, monkeypatch):
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT", "120")
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT_CACHE_WRITE_CACHE", "900")
        assert _disp.command_timeout("cache.write_cache") == 900.0

    @pytest.mark.parametrize("bad", ["soon", "0", "-3", " "])
    def test_garbage_falls_through(self, monkeypatch, bad):
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT_NODES_CREATE_NODE", bad)
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT", "7")
        assert _disp.command_timeout("nodes.create_node") == 7.0

    def test_timeout_message_names_the_variable(self, monkeypatch):
        """A caller who hits the wall must be told which knob to turn."""
        import threading

        monkeypatch.setattr(_disp, "HAS_DEFEREVAL", True, raising=False)
        monkeypatch.setattr(_disp, "HAS_HDEFEREVAL", True)
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT_SLOW_CMD", "0.05")
        release = threading.Event()
        fake = MagicMock()
        fake.executeInMainThreadWithResult = lambda fn: (release.wait(2), fn())[1]
        monkeypatch.setattr(_disp, "hdefereval", fake)
        _handler_registry.clear()
        register_handler("slow.cmd", lambda: {"ok": True})
        try:
            result = dispatch("slow.cmd", {})
        finally:
            release.set()
        assert result["status"] == "error"
        assert result["error"]["code"] == "TIMEOUT"
        assert "FXHOUDINIMCP_TIMEOUT_SLOW_CMD" in result["error"]["message"]

    def test_a_command_is_not_queued_behind_an_open_dialog(self, monkeypatch):
        """Queued behind Houdini's dialog window it would run when the window is
        closed, long after its reply; it is answered at once instead."""
        monkeypatch.setattr(_disp, "HAS_HDEFEREVAL", True)
        monkeypatch.setattr(_disp.dialogs, "_open_since", _disp.dialogs.time.monotonic() - 3)
        monkeypatch.setattr(_disp.dialogs, "_seen_at", _disp.dialogs.time.monotonic())
        fake = MagicMock()
        monkeypatch.setattr(_disp, "hdefereval", fake)
        _handler_registry.clear()
        register_handler("any.cmd", lambda: {"ok": True})
        result = dispatch("any.cmd", {})
        assert result["error"]["code"] == "HOUDINI_DIALOG"
        assert "not queued" in result["error"]["message"]
        fake.executeInMainThreadWithResult.assert_not_called()

    def test_a_timeout_behind_a_dialog_names_it(self, monkeypatch):
        """Not "still working": waiting for a click, and queued until then."""
        import threading

        monkeypatch.setattr(_disp, "HAS_HDEFEREVAL", True)
        monkeypatch.setattr(_disp.dialogs, "_open_since", None)
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT_SLOW_CMD", "0.05")
        release = threading.Event()

        def held(fn):
            # The window opens while the command waits for the main thread.
            _disp.dialogs._open_since = _disp.dialogs._seen_at = _disp.dialogs.time.monotonic()
            release.wait(2)
            return fn()

        fake = MagicMock()
        fake.executeInMainThreadWithResult = held
        monkeypatch.setattr(_disp, "hdefereval", fake)
        _handler_registry.clear()
        register_handler("slow.cmd", lambda: {"ok": True})
        try:
            result = dispatch("slow.cmd", {})
        finally:
            release.set()
        assert result["error"]["code"] == "HOUDINI_DIALOG"
        assert "waits on it" in result["error"]["message"]

    def test_a_base_exception_from_the_main_thread_is_named(self, monkeypatch):
        """A KeyboardInterrupt used to leave the caller a bare KeyError 'result'."""
        monkeypatch.setattr(_disp, "HAS_HDEFEREVAL", True)
        fake = MagicMock()
        fake.executeInMainThreadWithResult.side_effect = KeyboardInterrupt()
        monkeypatch.setattr(_disp, "hdefereval", fake)
        _handler_registry.clear()
        register_handler("any.cmd", lambda: {"ok": True})
        result = dispatch("any.cmd", {})
        assert result["status"] == "error"
        assert result["error"]["code"] == "DISPATCH_ERROR"
        assert "KeyboardInterrupt" in result["error"]["message"]


class TestBusySession:
    def setup_method(self):
        _handler_registry.clear()

    @pytest.fixture
    def gui(self, monkeypatch):
        monkeypatch.setattr(_disp, "HAS_HDEFEREVAL", True)
        fake = MagicMock()
        fake.executeInMainThreadWithResult.side_effect = lambda fn: fn()
        monkeypatch.setattr(_disp, "hdefereval", fake)
        return fake

    def test_a_command_is_not_queued_behind_a_render(self, gui, monkeypatch):
        monkeypatch.delenv("FXHOUDINIMCP_BUSY_GRACE", raising=False)
        clock = MagicMock(wraps=_disp.time)
        monkeypatch.setattr(_disp, "time", clock)
        clock.monotonic.return_value = 100

        def render():
            clock.monotonic.return_value = 106
            return dispatch("nodes.get_node_info", {})

        register_handler("rendering.start_render", render)
        register_handler("nodes.get_node_info", lambda: {})
        result = dispatch("rendering.start_render", {})["data"]
        assert result["status"] == "error"
        assert result["error"]["code"] == "SESSION_BUSY"
        message = result["error"]["message"]
        assert "rendering.start_render" in message and "6" in message
        assert "not queued" in message and "start_houdini" not in message
        gui.executeInMainThreadWithResult.assert_called_once()
        assert _disp.busy_for() is None

    def test_health_reports_the_command_until_it_fails(self, gui, monkeypatch):
        monkeypatch.setitem(sys.modules, "hwebserver", MagicMock())
        from fxhoudinimcp_server.hwebserver_app import health

        seen = []

        def write():
            seen.append(health(None))
            raise ValueError("write failed")

        register_handler("cache.write_cache", write)
        assert dispatch("cache.write_cache", {})["error"]["code"] == "ValueError"
        assert seen[0]["busy"]["command"] == "cache.write_cache"
        assert seen[0]["busy"]["seconds"] >= 0
        assert "busy" not in health(None)

    def test_a_short_command_can_still_queue(self, gui, monkeypatch):
        monkeypatch.setenv("FXHOUDINIMCP_BUSY_GRACE", "10")
        monkeypatch.setattr(_disp, "busy_for", lambda: ("cache.write_cache", 7.5))
        register_handler("any.cmd", lambda: {"ok": True})
        assert dispatch("any.cmd", {})["data"] == {"ok": True}
        gui.executeInMainThreadWithResult.assert_called_once()

    def test_cancelling_a_top_cook_still_queues(self, gui, monkeypatch):
        monkeypatch.setattr(_disp, "busy_for", lambda: ("tops.cook_top_node", 60))
        register_handler("tops.cancel_top_cook", lambda: {"cancelled": True})
        assert dispatch("tops.cancel_top_cook", {})["data"] == {"cancelled": True}

    def test_a_queued_command_that_times_out_says_it_will_still_run(self, monkeypatch):
        monkeypatch.setattr(_disp, "HAS_HDEFEREVAL", True)
        never = MagicMock()
        never.executeInMainThreadWithResult.side_effect = lambda fn: threading.Event().wait(0.5)
        monkeypatch.setattr(_disp, "hdefereval", never)
        monkeypatch.setenv("FXHOUDINIMCP_TIMEOUT", "0.05")
        monkeypatch.setattr(_disp, "busy_for", lambda: ("graph.cook_frame_range", 1.0))
        register_handler("nodes.create_node", lambda: {})
        result = dispatch("nodes.create_node", {})
        assert result["error"]["code"] == "TIMEOUT"
        message = result["error"]["message"]
        assert "without starting" in message and "graph.cook_frame_range" in message
        assert "Do not resend" in message

    def test_hython_refuses_too(self, monkeypatch):
        """It used to wait behind the render, time out, and then run after all."""
        monkeypatch.setattr(_disp, "busy_for", lambda: ("rendering.start_render", 60))
        create = MagicMock()
        register_handler("nodes.create_node", create)
        assert dispatch("nodes.create_node", {})["error"]["code"] == "SESSION_BUSY"
        create.assert_not_called()

    def test_help_works_during_a_render(self, gui, monkeypatch, tmp_path):
        from fxhoudinimcp_server.handlers import help_handlers

        monkeypatch.setenv("HFS", str(tmp_path))
        page = tmp_path / "houdini" / "help" / "nodes" / "sop" / "box.txt"
        page.parent.mkdir(parents=True)
        page.write_text("= Box =\nCreates a box.", encoding="utf-8")
        monkeypatch.setattr(help_handlers, "_CACHE", {})
        register_handler("help.search_help", help_handlers.search_help)
        register_handler("help.get_help_page", help_handlers.get_help_page)
        running = ("rendering.start_render", _disp.time.monotonic() - 60)
        monkeypatch.setattr(_disp, "_running", running)
        group = MagicMock()
        monkeypatch.setattr(sys.modules["hou"].undos, "group", group)

        hits = dispatch("help.search_help", {"query": "box"})["data"]
        path = hits["results"][0]["path"]
        assert path == "nodes/sop/box"
        assert dispatch("help.get_help_page", {"path": path})["data"]["title"] == "Box"
        assert _disp.busy_for()[0] == "rendering.start_render"
        gui.executeInMainThreadWithResult.assert_not_called()
        group.assert_not_called()

    def test_missing_help_is_reported_even_with_a_dialog_open(self, gui, monkeypatch, tmp_path):
        from fxhoudinimcp_server.handlers.help_handlers import search_help

        monkeypatch.setenv("HFS", str(tmp_path))
        monkeypatch.setattr(_disp.dialogs, "open_for", lambda: 3)
        register_handler("help.search_help", search_help)
        result = dispatch("help.search_help", {"query": "box"})
        assert result["status"] == "error"
        assert "no local help" in result["error"]["message"]
        gui.executeInMainThreadWithResult.assert_not_called()


class TestUndoGroup:
    """One dispatched command is one undo step."""

    def setup_method(self):
        _handler_registry.clear()

    def test_handler_runs_inside_a_group_named_for_the_command(self, monkeypatch):
        hou = sys.modules["hou"]
        group = MagicMock()
        group.__enter__ = MagicMock(return_value=None)
        group.__exit__ = MagicMock(return_value=False)
        hou.undos.group = MagicMock(return_value=group)
        seen = []
        register_handler("nodes.create_node", lambda: seen.append(group.__enter__.called) or {})
        dispatch("nodes.create_node", {})
        hou.undos.group.assert_called_once_with("MCP nodes.create_node")
        assert seen == [True], "handler ran before the undo group opened"
        assert group.__exit__.called

    @pytest.mark.parametrize("command", ["scene.undo", "scene.redo"])
    def test_undo_itself_is_not_grouped(self, monkeypatch, command):
        hou = sys.modules["hou"]
        hou.undos.group = MagicMock()
        register_handler(command, lambda: {})
        dispatch(command, {})
        hou.undos.group.assert_not_called()

    def test_a_group_that_cannot_open_does_not_block_the_command(self):
        hou = sys.modules["hou"]
        hou.undos.group = MagicMock(side_effect=RuntimeError("no undo here"))
        register_handler("x.cmd", lambda: {"ran": True})
        assert dispatch("x.cmd", {})["data"] == {"ran": True}
