"""MCP tool definitions for Houdini rendering operations.

Provides tools for viewport capture, render node management, render execution,
and render progress monitoring.
"""

from __future__ import annotations

# Built-in
import asyncio
import base64
import contextlib
import json
import os
from pathlib import Path
from typing import Any

# Third-party
from fxhoudinimcp._sdk import Context, Image

# Internal
from fxhoudinimcp.bridge import NO_TIMEOUT
from fxhoudinimcp.houdini_discovery import find_all_hython, find_hython
from fxhoudinimcp.server import _get_bridge, heartbeat, mcp
from fxhoudinimcp.tools.viewport import capture_path


@mcp.tool()
async def render_viewport(
    ctx: Context,
    output_path: str | None = None,
    resolution: list[int] | None = None,
    camera: str | None = None,
    settle_seconds: float = 0,
) -> dict:
    """Capture the current 3D viewport to an image file.

    Args:
        output_path: Image file path; variables ($JOB) are expanded. Default: a
            new PNG in the temp dir.
        resolution: [width, height] in pixels. Default: the viewport's own size.
        camera: Camera node path.
        settle_seconds: Wait this long before capturing, without blocking
            Houdini, so a Karma viewport can converge after a change. Use
            this instead of a shell sleep between calls. Capped at 120.
    """
    bridge = _get_bridge(ctx)
    if settle_seconds > 0:
        await asyncio.sleep(min(settle_seconds, 120))
    params: dict[str, Any] = {"output_path": capture_path(output_path, "viewport")}
    if resolution is not None:
        params["resolution"] = resolution
    if camera is not None:
        params["camera"] = camera
    return await bridge.execute("rendering.render_viewport", params)


@mcp.tool()
async def render_quad_view(
    ctx: Context,
    output_path: str | None = None,
    resolution: list[int] | None = None,
) -> dict:
    """Capture all four viewport panes to separate images.

    Args:
        output_path: Base image path; viewport names are appended, variables
            ($JOB) are expanded.
            Default: a new PNG in the temp dir.
        resolution: [width, height] in pixels. Default: the viewport's own size.
    """
    bridge = _get_bridge(ctx)
    params: dict[str, Any] = {"output_path": capture_path(output_path, "quad")}
    if resolution is not None:
        params["resolution"] = resolution
    return await bridge.execute("rendering.render_quad_view", params)


@mcp.tool()
async def list_render_nodes(ctx: Context) -> dict:
    """List all render (ROP/Driver) nodes in the scene."""
    bridge = _get_bridge(ctx)
    return await bridge.execute("rendering.list_render_nodes", {})


@mcp.tool()
async def get_render_settings(ctx: Context, node_path: str) -> dict:
    """Get render settings from a ROP node.

    Args:
        node_path: ROP node path.
    """
    bridge = _get_bridge(ctx)
    return await bridge.execute("rendering.get_render_settings", {"node_path": node_path})


@mcp.tool()
async def set_render_settings(
    ctx: Context,
    node_path: str,
    settings: dict[str, Any] | None = None,
) -> dict:
    """Set render parameters on a ROP node.

    Args:
        node_path: ROP node path.
        settings: Parameter name-value pairs.
    """
    bridge = _get_bridge(ctx)
    # The default was a mutable {} literal. None is the safe default, but the
    # handler is still sent a dict, so the wire format does not change.
    return await bridge.execute(
        "rendering.set_render_settings",
        {"node_path": node_path, "settings": settings or {}},
    )


@mcp.tool()
async def create_render_node(
    ctx: Context,
    renderer: str,
    name: str | None = None,
    camera: str | None = None,
    output_path: str | None = None,
) -> dict:
    """Create a new render (ROP) node in /out.

    Args:
        renderer: Renderer type ('karma', 'opengl', 'mantra', 'rop_geometry', 'rop_alembic', 'usdrender', 'fetch', 'merge', 'rop_fbx', 'rop_gltf').
        name: Node name.
        camera: Camera node path.
        output_path: Output file path.
    """
    bridge = _get_bridge(ctx)
    params: dict[str, Any] = {"renderer": renderer}
    if name is not None:
        params["name"] = name
    if camera is not None:
        params["camera"] = camera
    if output_path is not None:
        params["output_path"] = output_path
    return await bridge.execute("rendering.create_render_node", params)


# How long a render that wrote nothing is watched for the error husk posts late.
_ERROR_POLLS = 10
_ERROR_POLL_SECONDS = 0.5

# Renders in progress, by the port of their Houdini and the node path. The render
# belongs to the server, not to the call that started it, so a client that drops
# the call loses nothing.
_RENDERS: dict[tuple[int, str], asyncio.Task] = {}


def _hold_seconds(wait_seconds: float | None) -> float:
    """How long one call may hold: under the client's own cap on a tool call.

    Codex cuts a call at 300 s. 34 renders were cut that way, and the agents
    then spent about 90 minutes in calls that queued behind the render.
    """
    longest = 0.8 * float(os.environ.get("FXHOUDINIMCP_CLIENT_TIMEOUT", "300"))
    return longest if wait_seconds is None else min(max(wait_seconds, 0), longest)


async def _run_render(bridge: Any, params: dict[str, Any]) -> dict:
    """The whole render: start it, wait for it, and collect the error husk posts late.

    *bridge* is the render's own: connect_houdini cuts the session's.
    """
    try:
        result = await bridge.execute("rendering.start_render", params, timeout=NO_TIMEOUT)
        if isinstance(result, dict) and result.get("success") is False and not result.get("errors"):
            # A usdrender_rop gets husk's exit error (a missing license, a bad
            # scene) some time after render() returns: measured on 22.0.368, an
            # immediate follow-up still saw none. Poll briefly without blocking
            # Houdini, so "reported no errors" is not said about a render that
            # failed on one.
            progress: Any = None
            for _ in range(_ERROR_POLLS):
                await asyncio.sleep(_ERROR_POLL_SECONDS)
                progress = await bridge.execute(
                    "rendering.get_render_progress", {"node_path": params["node_path"]}
                )
                if isinstance(progress, dict) and progress.get("errors"):
                    break
            if isinstance(progress, dict) and progress.get("errors"):
                result["errors"] = progress["errors"]
                result["license_error"] = progress.get("license_error")
                result["message"] = (
                    "Render failed: "
                    + (
                        "no license for the renderer"
                        if progress.get("license_error")
                        else "the ROP reported errors"
                    )
                    + "; nothing was written."
                )
        return result
    finally:
        await bridge.close()


async def _wait_for_render(ctx: Context, bridge: Any, node_path: str, seconds: float) -> dict:
    """The verdict of a render in progress, or how far it is after *seconds*."""
    key = (bridge.port, node_path)
    render = _RENDERS[key]
    async with heartbeat(ctx, "rendering.start_render"):
        # asyncio.wait leaves the render running when this call is cancelled.
        done, _ = await asyncio.wait({render}, timeout=seconds)
    if done:
        _RENDERS.pop(key, None)
        return render.result()
    return {
        "status": "running",
        **await bridge.execute("rendering.get_render_state"),
        "next": (
            f"The render goes on in Houdini. Call get_render_progress('{node_path}'): it "
            "waits for the render and returns the verdict. Do not start it again. The first frame "
            "takes longest: it includes loading the scene and starting the renderer."
        ),
    }


@mcp.tool()
async def start_render(
    ctx: Context,
    node_path: str,
    frame_range: list[float] | None = None,
    background: bool = False,
    overrides: dict[str, Any] | None = None,
    wait_seconds: float | None = None,
) -> dict:
    """Execute any node that renders or writes files.

    Not just /out ROPs: a LOP usdrender_rop (which is how Solaris renders), a
    SOP ROP Geometry, or a File Cache's Save to Disk all work, because what
    matters is whether the node can be executed rather than its category.

    Renders in the open Houdini, unsaved edits included. Returns the verdict
    when the render is done. A render longer than a few minutes returns
    status "running" first and goes on: get_render_progress then waits for
    it. Other Houdini calls are refused meanwhile.

    The verdict checks every frame on disk: `outputs` lists each file with its
    size and the `seconds` it took (the first includes the renderer's
    start-up) and whether it `replaced` an older one, `missing` the frames that were not written, `elapsed_seconds`
    the total. No need to look for the files or
    time the render another way.

    Args:
        node_path: Any node with a render() or an 'execute' button.
        frame_range: [start, end] or [start, end, increment].
        background: Render in a separate hython on the saved hip (it saves
            the hip) and return at once. Only for keeping Houdini free while
            it renders; the user sees no progress in Houdini.
        overrides: {parm_name: value} for this render only, e.g. a draft
            {"resolutionx": 640, "resolutiony": 360} or another camera; a
            parm tuple takes a list. Put back afterwards, expressions and
            keyframes included, even if the render fails
            (`overrides_applied`, `overrides_restored`). Not with background.
            A Karma LOP's "Wait for Render to Complete" is switched on for
            the call when it is off (`foreground_forced`).
        wait_seconds: Return "running" after this long. Use a small number to
            watch the render: get_render_progress reports the frames done, the
            machine's memory, and the graphics card's temperature, load and
            memory.
    """
    bridge = _get_bridge(ctx)
    params: dict[str, Any] = {"node_path": node_path, "background": background}
    if frame_range is not None:
        params["frame_range"] = frame_range
    if overrides:
        params["overrides"] = overrides
    if background:
        return await bridge.execute("rendering.start_render", params)
    key = (bridge.port, node_path)
    running = _RENDERS.get(key)
    if running is not None and not running.done():
        progress = await _wait_for_render(ctx, bridge, node_path, 0)
        return {**progress, "message": f"{node_path} was already rendering; not started again."}
    _RENDERS[key] = asyncio.create_task(_run_render(bridge.twin(), params))
    return await _wait_for_render(ctx, bridge, node_path, _hold_seconds(wait_seconds))


@mcp.tool()
async def render_node_network(
    ctx: Context,
    node_path: str,
    output_path: str | None = None,
) -> dict:
    """Capture a screenshot of a node's network editor view.

    Args:
        node_path: Node path to focus on.
        output_path: Image file path; variables ($JOB) are expanded. Default: a
            new PNG in the temp dir.
    """
    bridge = _get_bridge(ctx)
    return await bridge.execute(
        "rendering.render_node_network",
        {"node_path": node_path, "output_path": capture_path(output_path, "network")},
    )


@mcp.tool()
async def get_render_progress(
    ctx: Context, node_path: str, wait_seconds: float | None = None
) -> dict:
    """Wait for a render started with start_render, and return its verdict.

    Holds until the render is done or a few minutes have passed, so one call
    replaces a loop of status checks. Still running: the frames written so
    far with their times, the machine's memory, and the graphics card's
    temperature, load and memory (`gpu`). Done: what start_render returns.

    For a background render: the process state, the tail of its log and the
    files. `done` is true when there is nothing left to wait for.

    Args:
        node_path: The node given to start_render.
        wait_seconds: Return after this long at most; 0 answers at once.
    """
    bridge = _get_bridge(ctx)
    seconds = _hold_seconds(wait_seconds)
    if (bridge.port, node_path) in _RENDERS:
        return await _wait_for_render(ctx, bridge, node_path, seconds)
    # A render this server did not start (it was restarted, or another client
    # started it) holds the main thread, where the full report would queue.
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        state = await bridge.execute("rendering.get_render_state")
        if not state["running"]:
            report = await bridge.execute("rendering.get_render_progress", {"node_path": node_path})
            if report.get("done", True):
                return report
            state = {**report, "gpu": state["gpu"]}
        if asyncio.get_running_loop().time() >= deadline:
            return {"status": "running", **state}
        await asyncio.sleep(2)


@mcp.tool(structured_output=False)
async def view_image(ctx: Context, path: str, max_size: int = 1024) -> list:
    """Look at an image on the machine Houdini runs on: a render, a screenshot, a texture.

    Returns the picture itself, scaled down, with its real size and the
    average and brightest value of each channel (all zero is a black frame).
    Works while a render runs. EXR and HDR are shown as sRGB, without the
    scene's own view transform.

    Args:
        path: Full path as start_render or a capture tool returned it.
        max_size: Longest side of the picture you get, in pixels (up to 2048).
    """
    bridge = _get_bridge(ctx)
    reply = await bridge.execute("rendering.read_image", {"path": path, "max_size": max_size})
    picture = Image(data=base64.b64decode(reply.pop("jpeg_base64")), format="jpeg")
    return [picture, json.dumps(reply)]


def _hython_for(version: str | None):
    """The installed hython of the running Houdini's build, else the default one."""
    for hython in find_all_hython():
        if version and version in str(hython):
            return hython
    return find_hython()


@mcp.tool()
async def render_sheet(
    ctx: Context,
    start: int,
    end: int,
    step: int = 1,
    camera: str | None = None,
    resolution: list[int] | None = None,
    columns: int | None = None,
    output_path: str | None = None,
) -> dict:
    """Render frames start..end with the OpenGL ROP and tile them into one image.

    One image shows motion a single frame cannot: a sim's spread, a camera
    move. Needs no viewport, so it works in a headless session too. A snapshot
    of the scene as it is now (unsaved edits included, the session untouched)
    renders in a separate hython, since a second OpenGL render in one hython
    crashes on Houdini 22; that hython takes a license seat while it runs.
    Frames are labelled. Objects (/obj) only, not a LOP stage.

    Args:
        start: First frame.
        end: Last frame.
        step: Frame step; at most 64 frames in all.
        camera: Camera object path. Default: the scene's only camera.
        resolution: [width, height] of each tile. Default [320, 240].
        columns: Tiles per row. Default: about square.
        output_path: Sheet image path. Default: a new PNG in the temp dir.
    """
    count = len(range(start, end + 1, max(1, step)))
    if step < 1 or count < 1 or count > 64:
        raise ValueError(f"start..end by step gives {count} frames; give 1 to 64 with step >= 1.")
    bridge = _get_bridge(ctx)
    snapshot = await bridge.execute("scene.write_snapshot")
    hython = _hython_for(snapshot.get("houdini_version"))
    if hython is None:
        raise RuntimeError("No hython found to render the sheet. Set HYTHON.")
    args = {
        "hip": snapshot["snapshot"],
        "hip_file": snapshot.get("hip_file"),
        "camera": camera,
        "start": start,
        "end": end,
        "step": step,
        "resolution": resolution or [320, 240],
        "columns": columns,
        "output": capture_path(output_path, "sheet"),
    }
    child = Path(__file__).resolve().parent.parent / "sheet_child.py"
    try:
        process = await asyncio.create_subprocess_exec(
            str(hython),
            str(child),
            json.dumps(args),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(process.communicate(), timeout=600)
        except TimeoutError:
            process.kill()
            raise TimeoutError("The sheet's hython ran past 600 s and was stopped.") from None
    finally:
        with contextlib.suppress(OSError):
            os.remove(snapshot["snapshot"])
    text = out.decode("utf-8", errors="replace")
    marker = next(
        (line for line in reversed(text.splitlines()) if line.startswith("__MCP_RESULT__ ")), None
    )
    if marker is None:
        tail = "\n".join(text.splitlines()[-15:])
        raise RuntimeError(f"The sheet's hython exited with code {process.returncode}:\n{tail}")
    result = json.loads(marker[len("__MCP_RESULT__ ") :])
    if "error" in result:
        raise ValueError(result["error"])
    return {"success": True, "hip_file": snapshot.get("hip_file"), **result}
