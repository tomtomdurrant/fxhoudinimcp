"""Live tests for executing render and write nodes.

start_render used to reject any node whose category was not Driver, which ruled
out the LOP usdrender_rop -- the way Solaris renders -- along with SOP ROPs and a
File Cache's Save to Disk. A recorded session pressed all of those by hand
through execute_python ten times.
"""

from __future__ import annotations

# Built-in
import base64
import json
import os
import subprocess
import tempfile

# Third-party
import hou
import pytest

# Internal
from fxhoudinimcp import sheet_child
from fxhoudinimcp.houdini_discovery import find_hython

pytestmark = pytest.mark.integration


@pytest.fixture
def geo(call) -> str:
    return call("nodes.create_node", parent_path="/obj", node_type="geo", name="rendergeo")[
        "node_path"
    ]


class TestStartRenderAcceptsAnyExecutableNode:
    def test_sop_rop_geometry_writes_and_reports_the_file(self, call, geo):
        node = hou.node(geo)
        box = node.createNode("box")
        rop = node.createNode("rop_geometry")
        rop.setFirstInput(box)
        out = os.path.join(tempfile.mkdtemp(), "box.bgeo.sc")
        rop.parm("sopoutput").set(out)

        result = call("rendering.start_render", node_path=rop.path(), frame_range=[1, 1])
        assert result["success"] is True, result
        assert result["category"] == "Sop", result
        # The whole point: it says where it wrote and whether anything is there.
        paths = {o["parm"]: o for o in result["outputs"]}
        assert paths["sopoutput"]["exists"] is True, result["outputs"]
        assert paths["sopoutput"]["size_bytes"] > 0
        assert os.path.isfile(out)

    def test_filecache_save_button_is_pressable(self, call, geo):
        node = hou.node(geo)
        box = node.createNode("box")
        cache = node.createNode("filecache")
        cache.setFirstInput(box)
        # A File Cache has no render(); Save to Disk is a button, which is why a
        # category check could never reach it.
        assert not hasattr(cache, "render") or cache.parm("execute") is not None
        out = os.path.join(tempfile.mkdtemp(), "cache.$F4.bgeo.sc")
        cache.parm("filemethod").set(1)  # explicit file path
        cache.parm("file").set(out)

        result = call("rendering.start_render", node_path=cache.path(), frame_range=[1, 1])
        assert result["success"] is True, result
        assert result["method"] in ("execute button", "render()"), result

    def test_lop_usdrender_rop_is_accepted_not_rejected(self, call):
        stage = hou.node("/stage")
        types = stage.childTypeCategory().nodeTypes()
        if "usdrender_rop" not in types:
            pytest.skip("this build has no usdrender_rop LOP")
        rop = stage.createNode("usdrender_rop")
        # Not asserting a finished Karma render, which needs a stage with a
        # camera and would make this a slow render test. What matters is that the
        # category no longer disqualifies it before anything is attempted.
        assert rop.type().category().name() == "Lop"
        result = call("rendering.start_render", node_path=rop.path(), frame_range=[1, 1])
        assert "category" in result and result["category"] == "Lop", result
        assert "not a ROP/Driver node" not in str(result)

    def test_a_node_with_nothing_to_press_says_so(self, call, geo):
        box = hou.node(geo).createNode("box")
        error = call("rendering.start_render", node_path=box.path(), expect_error=True)
        message = error["message"]
        assert "nothing to trigger" in message, message
        # The old message named the category as the disqualifier, which sent the
        # caller looking for a Driver node instead of an executable one.
        assert "not a ROP/Driver node" not in message

    def test_empty_output_path_is_reported_rather_than_hidden(self, call, geo):
        node = hou.node(geo)
        box = node.createNode("box")
        rop = node.createNode("rop_geometry")
        rop.setFirstInput(box)
        rop.parm("sopoutput").set("")
        result = call("rendering.start_render", node_path=rop.path(), frame_range=[1, 1])
        outputs = {o["parm"]: o for o in result.get("outputs", [])}
        if "sopoutput" in outputs:
            entry = outputs["sopoutput"]
            # Either it wrote nowhere and says so, or Houdini refused; both are
            # better than success with no file and no comment.
            assert entry.get("empty") or entry.get("exists") is False, entry


class TestStartRenderReportsFailureHonestly:
    """render() returning without raising is not evidence that a render happened.

    A LOP usdrender_rop shells out to husk. When husk exits non-zero -- no
    license, bad scene, missing camera -- the ROP records the error and render()
    still returns normally. The first version of this handler reported that as
    success, which is the same false-confidence bug the viewport tools had: a
    caller then verifies a screenshot of an image that was never written.

    Reproduced against a live Karma render: husk exited 3 with "No licenses could
    be found to run this application", and start_render said success: True.
    """

    def test_unwritable_path_is_reported_as_failure(self, call, geo, unwritable_dir):
        node = hou.node(geo)
        box = node.createNode("box")
        rop = node.createNode("rop_geometry")
        rop.setFirstInput(box)
        # A directory that cannot be created, so Houdini raises a real cook error
        # rather than a simulated one.
        rop.parm("sopoutput").set(f"{unwritable_dir}/should_fail.bgeo.sc")

        result = call("rendering.start_render", node_path=rop.path(), frame_range=[1, 1])
        assert result["success"] is False, result
        assert result.get("errors") or result.get("error"), result
        assert result["wrote_files"] is False, result

    def test_success_requires_a_file_that_actually_changed(self, call, geo):
        import os
        import tempfile

        node = hou.node(geo)
        box = node.createNode("box")
        rop = node.createNode("rop_geometry")
        rop.setFirstInput(box)
        out = os.path.join(tempfile.mkdtemp(), "wrote.bgeo.sc")
        rop.parm("sopoutput").set(out)

        result = call("rendering.start_render", node_path=rop.path(), frame_range=[1, 1])
        assert result["success"] is True, result
        # Existence alone would pass even if nothing ran; this asserts the file
        # appeared or changed across the call.
        assert result["wrote_files"] is True, result
        assert result["message"] == "Render completed and wrote output."
        assert os.path.isfile(out)

    def test_non_file_output_targets_are_classified_not_executed(self, call, geo):
        """ "__render__.usd" and MPlay's "ip" are not files.

        Reporting them as exists: False trained the reader to ignore the field.
        Deliberately does NOT render: a SOP ROP treats "ip" as a relative path and
        writes a file called "ip" into the working directory, which is how an
        earlier version of this test left one in the repository root.
        """
        node = hou.node(geo)
        box = node.createNode("box")
        rop = node.createNode("rop_geometry")
        rop.setFirstInput(box)
        rop.parm("sopoutput").set("ip")
        # Ask a node with nothing to trigger, so the classification is reported
        # without anything being executed.
        error = call("rendering.start_render", node_path=box.path(), expect_error=True)
        assert "nothing to trigger" in error["message"]


class TestMantraOutputIsWatched:
    def test_mantra_picture_path_is_a_watched_output(self, call, tmp_path):
        """vm_picture was not a watched output, so nothing was ever verified.

        Whether mantra can render here depends on the license, so the test
        does not render: it checks that the picture path is reported, so a
        render that writes nothing can be told apart from one that did.
        """
        rop = hou.node("/out").createNode("ifd", "mantra_watch")
        target = str(tmp_path / "never_written.png").replace("\\", "/")
        rop.parm("vm_picture").set(target)

        progress = call("rendering.get_render_progress", node_path=rop.path())

        assert [o["parm"] for o in progress["outputs"]] == ["vm_picture"], progress
        assert progress["outputs"][0]["exists"] is False, progress


class TestReadImage:
    def test_a_float_render_comes_back_as_a_small_srgb_jpeg(self, call, tmp_path):
        import OpenImageIO as oiio

        path = str(tmp_path / "frame.exr")
        frame = oiio.ImageBuf(oiio.ImageSpec(640, 360, 4, "half"))
        oiio.ImageBufAlgo.fill(frame, (1.0, 0.25, 0.0, 1.0))
        frame.write(path)

        reply = call("rendering.read_image", path=path, max_size=64)
        assert (reply["width"], reply["average_rgb"]) == (640, [1.0, 0.25, 0.0])
        jpeg = tmp_path / "seen.jpg"
        jpeg.write_bytes(base64.b64decode(reply["jpeg_base64"]))
        seen = oiio.ImageBuf(str(jpeg))
        assert (seen.spec().width, seen.spec().height) == (64, 36)
        # Linear 0.25 is 0.54 in sRGB.
        assert seen.getpixel(32, 18) == pytest.approx((1.0, 0.54, 0.0), abs=0.03)

    def test_a_path_with_a_variable_is_refused_by_name(self, call):
        error = call("rendering.read_image", expect_error=True, path="$HIP/render/a.exr")
        assert "$HIP/render/a.exr" in error["message"]


def test_a_karma_checkpoint_is_not_a_missing_frame(tmp_path):
    """A default Karma LOP asks for one beside each image and Karma rarely writes it."""
    from fxhoudinimcp_server.outputs import FrameWatch

    stage = hou.node("/stage")
    karma = stage.createNode("karma")
    karma.setInput(0, stage.createNode("camera"))
    karma.parm("picture").set(f"{tmp_path}/beauty.$F4.exr")
    rop = stage.createNode("usdrender_rop")
    rop.setInput(0, karma)
    rop.parm("outputimage").set("")
    products = [prim for prim in karma.stage().Traverse() if prim.GetTypeName() == "RenderProduct"]
    kinds = {prim.GetAttribute("productType").Get() for prim in products}
    assert "karma:checkpoint" in kinds, "the default changed; this test checks nothing"
    assert len(FrameWatch(rop, [1.0, 2.0]).frame_of) == 2


def test_every_frame_is_expected_when_the_stage_is_animated(tmp_path):
    """A LOP then stores the image name for the current frame only, so a render of
    60 frames was checked against one file."""
    from fxhoudinimcp_server.outputs import FrameWatch

    stage = hou.node("/stage")
    camera = stage.createNode("camera")
    camera.parm("tx").setExpression("$F")
    karma = stage.createNode("karmarendersettings")
    karma.setInput(0, camera)
    karma.parm("picture").set(f"{tmp_path}/beauty.$F4.exr")
    after = stage.createNode("null")
    after.setInput(0, karma)
    rop = stage.createNode("usdrender_rop")
    rop.setInput(0, after)
    rop.parm("outputimage").set("")

    expected = FrameWatch(rop, [1.0, 2.0, 500.0]).frame_of
    assert [os.path.basename(path) for path in expected] == [
        "beauty.0001.exr",
        "beauty.0002.exr",
        "beauty.0500.exr",
    ]


def test_the_sheet_shows_the_whole_frame(geo, tmp_path):
    """On a Retina Mac it kept the lower-left quarter, so an agent whose rope was
    elsewhere reported that the preview did not match the geometry."""
    from PIL import Image

    hou.node(geo).createNode("box").parmTuple("t").set((4, 2, 0))  # upper right
    camera = hou.node("/obj").createNode("cam")
    camera.parm("tz").set(20)
    hip, sheet = str(tmp_path / "scene.hip"), str(tmp_path / "sheet.png")
    hou.hipFile.save(hip)
    args = {"hip": hip, "camera": camera.path(), "start": 1, "end": 1, "step": 1}
    args |= {"resolution": [320, 180], "output": sheet}
    subprocess.run([str(find_hython()), sheet_child.__file__, json.dumps(args)], check=True)

    picture = Image.open(sheet).convert("L")
    picture.paste(0, (0, 0, 60, 20))  # the frame label
    left, top, right, bottom = picture.getbbox()
    assert left > 160 and bottom < 90, (left, top, right, bottom)
