"""MCP tools for code execution inside Houdini.

Exposes 4 tools for running Python code, HScript commands, evaluating
expressions, and reading Houdini environment variables.
"""

from __future__ import annotations

# Built-in
import ast
from typing import Any

# Third-party
from fxhoudinimcp._sdk import Context

# Internal
from fxhoudinimcp.server import _get_bridge, mcp

###### code.execute_python

_NODE_EDITS = frozenset(
    {
        "createNode",
        "createInputNode",
        "createOutputNode",
        "setInput",
        "setFirstInput",
        "setNextInput",
        "setNamedInput",
        "insertInput",
        "setParms",
        "setParmExpressions",
    }
)


def _scene_edits(code: str) -> set[str]:
    """Direct calls that create or wire nodes or set parameters."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        # Houdini reports the syntax error in its own Python version.
        return set()

    edits = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in _NODE_EDITS:
            edits.add(func.id)
        elif isinstance(func, ast.Attribute) and func.attr in _NODE_EDITS:
            edits.add(func.attr)
        elif (
            isinstance(func, ast.Attribute)
            and func.attr == "set"
            and isinstance(func.value, ast.Call)
            and isinstance(func.value.func, ast.Attribute)
            and func.value.func.attr in {"parm", "parmTuple"}
        ):
            edits.add(f"{func.value.func.attr}(...).set")
    return edits


@mcp.tool()
async def execute_python(
    ctx: Context,
    code: str,
    justification: str,
    return_expression: str | None = None,
    *,
    allow_scene_edits: bool = False,
) -> dict:
    """Execute arbitrary Python code inside Houdini. LAST RESORT only.

    DO NOT use this to:
    - Create nodes or networks → use build_network or create_node
    - Set parameters → use set_parameter or set_parameters
    - Create wrangles or write Python SOPs → use create_wrangle
    - Connect nodes → use connect_nodes or connect_nodes_batch
    - Read geometry → use get_geometry_info, get_points, sample_geometry

    ONLY use this when no dedicated tool exists for the operation — i.e.
    hou.* API calls or Python-level state that no other tool exposes.
    The justification parameter is mandatory: name the dedicated tools
    you considered and why none covers this operation.

    Args:
        code: Python source code to execute.
        justification: Which dedicated tools you considered and why none
            covers this operation.
        return_expression: Python expression to evaluate after execution.
        allow_scene_edits: Set True to override the check for node creation,
            wiring and parameter edits in code and return_expression.
    """
    if not allow_scene_edits:
        edits = _scene_edits(code)
        if return_expression:
            edits.update(_scene_edits(return_expression))
        if edits:
            raise ValueError(
                f"execute_python refused scene edits ({', '.join(sorted(edits))}). "
                "Use build_network, create_node, set_parameters or connect_nodes_batch. "
                "If none covers the edit, set allow_scene_edits=True."
            )
    bridge = _get_bridge(ctx)
    payload: dict[str, Any] = {"code": code}
    if return_expression is not None:
        payload["return_expression"] = return_expression
    result = await bridge.execute("code.execute_python", payload)
    if isinstance(result, dict):
        result["justification"] = justification
    return result


###### code.execute_hscript


@mcp.tool()
async def reload_plugin(ctx: Context) -> dict:
    """Re-import the plugin's Houdini-side code without restarting Houdini.

    For developing this server: after editing its handlers, this picks the
    edit up in the running session. The MCP server's own tool definitions are
    not reloaded; the client has to reconnect for those.
    """
    bridge = _get_bridge(ctx)
    return await bridge.execute("code.reload_plugin", {})


@mcp.tool()
async def execute_hscript(ctx: Context, command: str) -> dict:
    """Execute an HScript command in Houdini.

    Args:
        command: HScript command string to execute.
    """
    bridge = _get_bridge(ctx)
    return await bridge.execute("code.execute_hscript", {"command": command})


###### code.evaluate_expression


@mcp.tool()
async def evaluate_expression(ctx: Context, expression: str, language: str = "hscript") -> dict:
    """Evaluate an expression in Houdini and return its result.

    Args:
        expression: Expression string to evaluate.
        language: Expression language, "hscript" or "python".
    """
    bridge = _get_bridge(ctx)
    return await bridge.execute(
        "code.evaluate_expression",
        {"expression": expression, "language": language},
    )


###### code.get_env_variable


@mcp.tool()
async def get_env_variable(ctx: Context, var_name: str) -> dict:
    """Get a Houdini environment variable value.

    Args:
        var_name: Name of the environment variable.
    """
    bridge = _get_bridge(ctx)
    return await bridge.execute("code.get_env_variable", {"var_name": var_name})


@mcp.tool()
async def get_file_references(ctx: Context, include_missing_only: bool = False) -> dict:
    """Every file path the scene references, with the parameter holding it and whether it exists.

    Args:
        ctx: MCP context.
        include_missing_only: Only report paths that are missing on disk.
    """
    bridge = _get_bridge(ctx)
    return await bridge.execute(
        "code.get_file_references", {"include_missing_only": include_missing_only}
    )


@mcp.tool()
async def set_update_mode(ctx: Context, mode: str | None = None) -> dict:
    """Set Houdini's cook update mode, or read it when called with no mode.

    "manual" before a long build stops every parameter change from re-cooking;
    set "auto" back afterwards.

    Args:
        ctx: MCP context.
        mode: "auto", "on_mouse_up" or "manual". Omit to read.
    """
    bridge = _get_bridge(ctx)
    params: dict = {}
    if mode is not None:
        params["mode"] = mode
    return await bridge.execute("code.set_update_mode", params)
