"""Fixes for what agents ran into most often in a week of real sessions.

- About 100 finished Karma renders were reported as "Nothing was written": a
  single-process ROP keeps `$F4` in its output path for husk to fill in.
- 34 renders outlived the client's cap on a tool call, and the agents then
  blocked for about 90 minutes in status calls queued behind the render.
- 694 of 694 set_current_network calls went to Houdinis without a UI.
- 31,279 execute_python calls moved files as base64 text.
- 98 of 309 list_node_types calls found nothing, and 86 led to another guess.
"""

from __future__ import annotations

# Built-in
import asyncio
import base64
import json
import os
import sys
from unittest.mock import MagicMock

# Third-party
import pytest

sys.modules.setdefault("hou", MagicMock())
sys.modules.setdefault("hdefereval", MagicMock())
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "houdini", "scripts", "python"))

# Internal
import fxhoudinimcp_server.handlers.graph_handlers as graph_handlers  # noqa: E402
import fxhoudinimcp_server.handlers.help_handlers as help_handlers  # noqa: E402
import fxhoudinimcp_server.handlers.node_handlers as node_handlers  # noqa: E402
import fxhoudinimcp_server.outputs as outputs  # noqa: E402

from fxhoudinimcp.tools import rendering  # noqa: E402
from fxhoudinimcp.tools.code import execute_python  # noqa: E402
from fxhoudinimcp.tools.help import get_workflow_guide  # noqa: E402
from fxhoudinimcp.tools.parameters import set_parameters  # noqa: E402


@pytest.fixture
def rop(monkeypatch, tmp_path):
    """A ROP whose outputimage still holds $F4 after evaluation."""
    monkeypatch.setattr(outputs, "OUTPUT_PARMS", ("outputimage",))
    monkeypatch.setattr(outputs.hou, "frame", lambda: 1.0, raising=False)
    monkeypatch.setattr(
        outputs.hou.text,
        "expandStringAtFrame",
        lambda path, frame: path.replace("$F4", f"{int(frame):04d}"),
        raising=False,
    )
    monkeypatch.setattr(outputs, "node_messages", lambda node: ([], []))
    monkeypatch.setattr(outputs, "upstream_messages", lambda node: [])
    pattern = str(tmp_path / "beauty.$F4.exr")
    parm = MagicMock()
    parm.eval.return_value = parm.evalAtFrame.return_value = pattern
    node = MagicMock()
    node.path.return_value = "/out/Review"
    node.parm.side_effect = {"outputimage": parm}.get
    return node, tmp_path


class TestEveryFrameIsChecked:
    def render(self, node, folder, written):
        before = outputs.reported_outputs(node)
        watch = outputs.FrameWatch(node, [1.0, 2.0, 3.0])
        for frame in written:
            (folder / f"beauty.{frame:04d}.exr").write_bytes(b"x" * 10)
        return outputs.write_verdict(node, before, grace=0, watch=watch)

    def test_a_path_with_an_escaped_frame_is_found(self, rop):
        verdict = self.render(*rop, written=[1, 2, 3])
        assert verdict["success"] is True
        assert [entry["frame"] for entry in verdict["outputs"]] == [1.0, 2.0, 3.0]
        assert all(entry["seconds"] >= 0 for entry in verdict["outputs"])

    def test_a_render_that_stopped_early_is_not_a_success(self, rop):
        verdict = self.render(*rop, written=[1])
        assert verdict["success"] is False
        assert (verdict["files_written"], verdict["files_expected"]) == (1, 3)
        assert [os.path.basename(path) for path in verdict["missing"]] == [
            "beauty.0002.exr",
            "beauty.0003.exr",
        ]

    def test_yesterdays_frames_do_not_count(self, rop):
        node, folder = rop
        (folder / "beauty.0001.exr").write_bytes(b"old")
        verdict = self.render(node, folder, written=[])
        assert verdict["success"] is False and verdict["wrote_files"] is False

    def test_the_verdict_says_which_files_were_there_before(self, rop):
        node, folder = rop
        (folder / "beauty.0001.exr").write_bytes(b"old")
        verdict = self.render(node, folder, written=[1, 2, 3])
        assert [entry["replaced"] for entry in verdict["outputs"]] == [True, False, False]


@pytest.fixture
def slow_render(mock_bridge, monkeypatch):
    """A bridge whose render ends when `finish` is set."""
    monkeypatch.setattr(rendering, "_RENDERS", {})
    finish = asyncio.Event()

    async def execute(command, params=None, timeout=None):
        if command == "rendering.start_render":
            await finish.wait()
            return {"success": True, "files_written": 6}
        assert command == "rendering.get_render_state", f"{command} would queue behind the render"
        return {"running": True, "files_written": 2, "files_expected": 6, "gpu": "no reading"}

    mock_bridge.execute.side_effect = execute
    return mock_bridge, finish


class TestRenderLongerThanTheClientWaits:
    async def test_it_returns_running_and_progress_returns_the_verdict(self, mock_ctx, slow_render):
        bridge, finish = slow_render
        first = await rendering.start_render(mock_ctx, "/out/Final", [1, 6], wait_seconds=0)
        assert first["status"] == "running" and first["files_written"] == 2
        again = await rendering.start_render(mock_ctx, "/out/Final", [1, 6], wait_seconds=0)
        assert again["status"] == "running"  # joined, not started twice
        finish.set()
        done = await rendering.get_render_progress(mock_ctx, "/out/Final")
        assert done == {"success": True, "files_written": 6}
        starts = [c for c in bridge.execute.call_args_list if c.args[0] == "rendering.start_render"]
        assert len(starts) == 1

    async def test_connecting_to_another_houdini_keeps_the_render(self, mock_ctx, slow_render):
        bridge, finish = slow_render
        bridge.port = 8100
        await rendering.start_render(mock_ctx, "/out/Final", [1, 6], wait_seconds=0)
        bridge.twin.assert_called_once()  # its own connection, which retarget does not close
        bridge.port = 8101  # connect_houdini: this Houdini has no such render
        assert (await rendering.get_render_progress(mock_ctx, "/out/Final", 0))["running"] is True
        assert [port for port, _ in rendering._RENDERS] == [8100]
        bridge.port = 8100
        finish.set()
        done = await rendering.get_render_progress(mock_ctx, "/out/Final")
        assert done == {"success": True, "files_written": 6}

    async def test_a_client_that_drops_the_call_does_not_lose_the_render(
        self, mock_ctx, slow_render
    ):
        _, finish = slow_render
        call = asyncio.create_task(rendering.start_render(mock_ctx, "/out/Final"))
        await asyncio.sleep(0.01)
        call.cancel()
        await asyncio.sleep(0.01)
        finish.set()
        assert (await rendering.get_render_progress(mock_ctx, "/out/Final"))["success"] is True

    def test_a_call_holds_for_less_than_the_clients_cap(self, monkeypatch):
        monkeypatch.setenv("FXHOUDINIMCP_CLIENT_TIMEOUT", "45")
        assert rendering._hold_seconds(None) == 36
        assert rendering._hold_seconds(600) == 36
        assert rendering._hold_seconds(5) == 5


class TestHelpOfOneParameter:
    @pytest.fixture(autouse=True)
    def corpus(self, monkeypatch):
        page = "= SOP Import =\n\n@parameters\n\n:include _shared#data/:\n"
        shared = (
            "    Translate UV Attribute to ST:\n        #id: translateuvtost\n"
            "        Converts uv into st.\n\n        Leave it off for Karma.\n"
            "    Next Option:\n        Something else.\n"
        )
        pages = {"lop/sopimport": (page, page.lower()), "lop/_shared": (shared, shared.lower())}
        monkeypatch.setattr(help_handlers, "_available_scopes", lambda: ["nodes"])
        cam = "= Camera =\n\n:includeprop win:\n"
        props = "::Screen window X/Y:\n    #hprop: win\n    \n    Center of the window.\n"
        pages["obj/cam"] = (cam, cam.lower())
        scopes = {"nodes": pages, "props": {"mantra": (props, props.lower())}}
        monkeypatch.setattr(help_handlers, "_load_scope", scopes.__getitem__)

    @pytest.mark.parametrize("name", ["Translate UV Attribute to ST", "translateuvtost"])
    def test_it_is_found_on_the_page_that_is_included(self, name):
        reply = help_handlers.get_help_page("nodes/lop/sopimport", section=name)
        assert reply["path"] == "nodes/lop/_shared"
        assert "Leave it off for Karma." in reply["text"]
        assert "Next Option" not in reply["text"]

    @pytest.mark.parametrize("name", ["Screen Window X/Y", "win", "Screen Window"])
    def test_a_camera_takes_its_lens_from_the_property_pages(self, name):
        reply = help_handlers.get_help_page("nodes/obj/cam", section=name)
        assert reply["path"] == "props/mantra" and "Center of the window." in reply["text"]


def test_a_built_in_type_without_a_creation_script_still_has_a_card(monkeypatch):
    class OperationFailed(Exception):
        pass

    hou = MagicMock(OperationFailed=OperationFailed)
    hou.findFiles.side_effect = OperationFailed("The file could not be found")
    monkeypatch.setattr(graph_handlers, "hou", hou)
    node_type = MagicMock()
    node_type.definition.return_value = None
    assert graph_handlers._on_created_templates("Sop", node_type) == []


def test_a_lookup_without_a_match_names_close_types():
    types = [
        {"name": "heightfield_erode", "label": "HeightField Erode"},
        {"name": "box", "label": "Box"},
    ]
    assert [t["name"] for t in node_handlers._close_types("heightfield carve", types)] == [
        "heightfield_erode"
    ]


async def test_the_guide_says_when_houdini_has_no_ui(mock_ctx, mock_bridge):
    mock_bridge.health_check.return_value = {"status": "ok", "ui": False}
    assert "set_current_network" in (await get_workflow_guide(mock_ctx, "copy"))["session"]
    mock_bridge.health_check.return_value = {"status": "ok", "ui": True}
    assert "session" not in await get_workflow_guide(mock_ctx, "copy")


async def test_python_does_not_carry_files(mock_ctx, mock_bridge):
    code = "import base64\nresult = base64.b64encode(open('/a.exr', 'rb').read())"
    with pytest.raises(ValueError, match="scp"):
        await execute_python(mock_ctx, code=code, justification="copy a frame")
    mock_bridge.execute.assert_not_called()


async def test_one_call_sets_parameters_on_several_nodes(mock_ctx, mock_bridge):
    mock_bridge.execute.side_effect = lambda _, params: {
        "node_path": params["node_path"],
        "set": [],
        "errors": [],
    }
    reply = await set_parameters(mock_ctx, ["/out/a", "/out/b"], {"picture": "$OS.exr"})
    assert [node["node_path"] for node in reply["nodes"]] == ["/out/a", "/out/b"]


class TestImagesAreShown:
    async def test_the_picture_comes_back_not_its_path(self, mock_ctx, mock_bridge):
        mock_bridge.execute.return_value = {
            "path": "D:/render/box.0001.exr",
            "width": 1920,
            "average_rgb": [0.5, 0.2, 0.0],
            "jpeg_base64": base64.b64encode(b"\xff\xd8picture").decode(),
        }
        picture, facts = await rendering.view_image(mock_ctx, "D:/render/box.0001.exr")
        assert picture.data == b"\xff\xd8picture"
        assert json.loads(facts)["width"] == 1920 and "jpeg_base64" not in facts


class TestParameterHelp:
    def test_an_unknown_label_names_the_similar_ones(self):
        labels = ["UV Attribute", "Packed Primitives", "Path Attribute", "Subset Groups"]
        assert help_handlers._similar_labels("pack input geometry", labels) == ["Packed Primitives"]


async def test_the_guide_does_not_wait_for_a_houdini_that_is_asleep(mock_ctx, mock_bridge):
    mock_bridge.health_check.side_effect = asyncio.TimeoutError
    assert "guide" in await get_workflow_guide(mock_ctx, "copy")


async def test_a_checksum_is_not_a_file_copy(mock_ctx, mock_bridge):
    code = "import binascii\nresult = binascii.crc32(open('/a.exr', 'rb').read())"
    await execute_python(mock_ctx, code=code, justification="no tool gives a checksum")
    for encoder in ("b64encode", "urlsafe_b64encode", "encodebytes"):
        with pytest.raises(ValueError, match="scp"):
            await execute_python(mock_ctx, code=f"base64.{encoder}(data)", justification="copy")
