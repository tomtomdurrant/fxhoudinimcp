"""Documentation handlers for FXHoudini-MCP.

Full-text search and page retrieval over the documentation that Houdini
itself ships in $HFS/houdini/help (nodes, VEX, expressions, HOM,
Solaris, TOPs, character, general reference). Because everything is
read from the RUNNING Houdini's install, the docs are always
version-exact and need no network — and on builds that ship without
local help, the tools degrade into a clear error instead of guessing.
"""

from __future__ import annotations

# Built-in
import inspect
import os
import re
import zipfile
from collections import Counter
from difflib import get_close_matches
from typing import Any

# Internal
from fxhoudinimcp_server.dispatcher import register_handler

###### Corpus access

# Scopes are discovered from the install, not listed here. Houdini 22.0 ships 47
# help archives and a hardcoded nine served only 27.6 of 34.3 MB of text. What it
# left out was exactly the workflow documentation this server tells the assistant
# to read before improvising: pyro/, fluid/, vellum/, destruction/, model/,
# assets/, copy/ and the rest. Reading the directory also means a corpus SideFX
# adds in a later release is served without a code change.
#
# One entry per archive, so scope names are the archive stems: "pyro", "vellum".
#
# Not every corpus is zipped. Copernicus, MPM, heightfields and the machine
# learning docs ship as plain directories, so a zip-only loader could not reach
# COPs or MPM documentation at all, at any scope. Both layouts are read here.

# Directories under the help root that are not documentation. Serving them is
# not harmful but it is noise: the licence texts alone are 250 pages that match
# ordinary English words and would outrank real pages for common queries.
_NON_DOC_DIRS = frozenset({"files", "images", "videos", "licenses", "licensing"})

# scope -> {entry_path_without_ext: (original_text, lowercase_text)}
_CACHE: dict[str, dict[str, tuple[str, str]]] = {}


def _help_dir() -> str:
    """Help root of the running Houdini (separate function for tests)."""
    hfs = os.environ.get("HFS")
    if not hfs:
        raise RuntimeError("HFS is not set. Cannot locate Houdini's local help.")
    return os.path.join(hfs, "houdini", "help")


def _available_scopes() -> list[str]:
    """Every documentation corpus the install ships, zipped or loose."""
    root = _help_dir()
    if not os.path.isdir(root):
        return []
    scopes = set()
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if name.endswith(".zip") and os.path.isfile(path):
            scopes.add(name[:-4])
        # Only count a directory if it actually holds pages; several hold images
        # only, and an empty scope in the error message is just noise.
        elif (
            os.path.isdir(path)
            and name not in _NON_DOC_DIRS
            and any(file.endswith(".txt") for _, _, files in os.walk(path) for file in files)
        ):
            scopes.add(name)
    return sorted(scopes)


def _require_help() -> list[str]:
    scopes = _available_scopes()
    if not scopes:
        raise RuntimeError(
            "This Houdini build ships no local help "
            f"({_help_dir()} contains no help archives). Use "
            "get_node_card for live node introspection, or consult "
            "https://www.sidefx.com/docs/houdini/ directly."
        )
    return scopes


def _read_zip(zip_path: str) -> dict[str, tuple[str, str]]:
    pages: dict[str, tuple[str, str]] = {}
    with zipfile.ZipFile(zip_path) as archive:
        for name in archive.namelist():
            if not name.endswith(".txt"):
                continue
            text = archive.read(name).decode("utf-8", "replace")
            pages[name[:-4]] = (text, text.lower())
    return pages


def _read_dir(root: str) -> dict[str, tuple[str, str]]:
    """Same shape as _read_zip, for corpora that ship unzipped."""
    pages: dict[str, tuple[str, str]] = {}
    for dirpath, _, files in os.walk(root):
        for name in files:
            if not name.endswith(".txt"):
                continue
            full = os.path.join(dirpath, name)
            # Keys must match the zip convention: forward slashes, relative to
            # the corpus root, no extension. Otherwise a path from search_help
            # would not round-trip through get_help_page on Windows.
            entry = os.path.relpath(full, root).replace(os.sep, "/")[:-4]
            try:
                with open(full, "rb") as handle:
                    text = handle.read().decode("utf-8", "replace")
            except OSError:
                continue
            pages[entry] = (text, text.lower())
    return pages


def _load_scope(scope: str) -> dict[str, tuple[str, str]]:
    if scope in _CACHE:
        return _CACHE[scope]
    root = _help_dir()
    zip_path = os.path.join(root, f"{scope}.zip")
    dir_path = os.path.join(root, scope)
    if os.path.isfile(zip_path):
        pages = _read_zip(zip_path)
    elif os.path.isdir(dir_path):
        pages = _read_dir(dir_path)
    else:
        pages = {}
    _CACHE[scope] = pages
    return pages


def _title_of(text: str) -> str:
    # A node page opens with #type/#context/#internal/#icon/#since lines, so
    # its "= Pyro Solver =" is the seventh line: the first five came back "".
    for line in text.splitlines()[:20]:
        stripped = line.strip()
        if stripped.startswith("=") and stripped.endswith("=") and not stripped.startswith("=="):
            return stripped.strip("= ").strip()
    return ""


_PAGE_CAP = 20_000


def _sections_of(text: str) -> list[dict]:
    """Each "== Section ==" (level 1) and "~~ Subsection ~~" (level 2) with its offset.

    On a node page these are the parameter tabs and their folders: Wind and
    Buoyancy of the Pyro Solver are level 2, inside "== Shape ==".
    """
    sections = []
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        for mark, level in (("==", 1), ("~~", 2)):
            if stripped.startswith(mark) and not stripped.startswith(mark + mark[0]):
                # "== Sourcing == (sourcing)" carries an anchor after the heading.
                title = stripped[2:].split(mark)[0].strip()
                if title:
                    sections.append({"title": title, "level": level, "offset": offset})
        offset += len(line)
    return sections


_INCLUDE = re.compile(r"^\s*:include\s+([^#\s]+)#", re.MULTILINE)


def _with_included_pages(scope: str, entry: str) -> list[str]:
    """The page and the pages it takes parameters from (`:include _shared#block/:`).

    A node page is often mostly includes: SOP Import's own page has 6, and its
    UV, normals and material options are all in lop/_sopimport_shared.
    """
    pages = _load_scope(scope)
    folder = entry.rpartition("/")[0]
    names = [entry]
    for target in _INCLUDE.findall(pages[entry][0]):
        name = (
            target.lstrip("/").removeprefix(f"{scope}/") if "/" in target else f"{folder}/{target}"
        )
        if name in pages and name not in names:
            names.append(name)
    return names


def _parameters_of(text: str) -> list[tuple[str, list[str], str]]:
    """Every parameter a page documents: its label, its internal names, its help.

    A parameter is a "Label:" line, its "#id: name" and the lines indented
    below them.
    """
    lines = text.splitlines()
    found = []
    for index, line in enumerate(lines):
        label = line.strip().removeprefix("::")
        if len(label) < 2 or not label.endswith(":") or label[0] in "#:*":
            continue
        indent = len(line) - len(line.lstrip())
        end = index + 1
        while end < len(lines) and (
            not lines[end].strip() or len(lines[end]) - len(lines[end].lstrip()) > indent
        ):
            end += 1
        block = lines[index:end]
        ids = [
            row.split(":", 1)[1].strip()
            for row in block[1:4]
            if row.strip().startswith(("#id:", "#hprop:"))
        ]
        found.append((label[:-1].strip(), ids, inspect.cleandoc("\n".join(block))))
    return found


def _similar_labels(wanted: str, labels: list[str]) -> list[str]:
    """Labels that share a word with *wanted* ("pack" and "packed"), or are spelled like it.

    A rare word counts for more: half of SOP Import's labels say "input".
    """

    def stems(label: str) -> set[str]:
        return {word[:4] for word in re.findall(r"\w{4,}", label.lower())}

    uses = Counter(stem for label in labels for stem in stems(label))
    score = {
        label: sum(1 / uses[stem] for stem in stems(label) & stems(wanted)) for label in labels
    }
    ranked = sorted((label for label in score if score[label]), key=lambda x: -score[x])
    return list(dict.fromkeys([*ranked, *get_close_matches(wanted, labels, n=3)]))[:8]


def _excerpt(text: str, lower: str, token: str, width: int = 220) -> str:
    index = lower.find(token)
    if index < 0:
        index = 0
    start = max(0, index - width // 3)
    snippet = text[start : start + width].replace("\n", " ").strip()
    return ("..." if start else "") + snippet


###### help.search_help


def search_help(
    query: str,
    scope: str = None,
    limit: int = 10,
    **_: Any,
) -> dict:
    """Full-text search over the running Houdini's shipped documentation.

    All query words must appear in a page; pages are ranked by hit
    count with strong boosts for filename and title matches.

    Args:
        query: Search words (e.g. "pyro shaping", "pcfind", "ramp parameter").
        scope: Restrict to one corpus — nodes, vex, expressions, hom,
            solaris, tops, character, ref, shelf. Default: all.
        limit: Max results.
    """
    available = _require_help()
    tokens = [t for t in query.lower().split() if t]
    if not tokens:
        raise ValueError("query must contain at least one word")
    if scope is not None and scope not in available:
        raise ValueError(f"Unknown scope '{scope}'. Available: {available}")
    scopes = [scope] if scope else available

    hits: list[tuple[float, dict]] = []
    for scope_name in scopes:
        if scope_name not in available:
            continue
        for entry, (text, lower) in _load_scope(scope_name).items():
            counts = [lower.count(token) for token in tokens]
            if not all(counts):
                continue
            entry_lower = entry.lower()
            title = _title_of(text)
            title_lower = title.lower()
            score = float(sum(counts))
            score += 50.0 * sum(token in entry_lower for token in tokens)
            score += 20.0 * sum(token in title_lower for token in tokens)
            hits.append(
                (
                    score,
                    {
                        "path": f"{scope_name}/{entry}",
                        "title": title,
                        "score": round(score, 1),
                        "excerpt": _excerpt(text, lower, tokens[0]),
                    },
                )
            )

    hits.sort(key=lambda item: -item[0])
    return {
        "query": query,
        "scopes_searched": scopes,
        "total_matches": len(hits),
        "results": [hit for _, hit in hits[:limit]],
    }


register_handler("help.search_help", search_help)


###### help.get_help_page


def get_help_page(path: str, offset: int = 0, section: str | None = None, **_: Any) -> dict:
    """Fetch one documentation page by path (as returned by search_help).

    A page is served 20,000 characters at a time. nodes/sop/pyrosolver is
    50,925: it stopped in Fields, and Shape, Wind and Buoyancy could not be
    read at all. A longer page now names its `sections` with their
    offsets and `next_offset`; *offset* or *section* reads on from there.

    Args:
        path: "scope/entry", e.g. "nodes/sop/scatter", "vex/functions/noise",
            "expressions/ch". The .txt extension is optional.
        offset: Character offset to start from, e.g. a `next_offset`.
        section: A section title (or the start of one, any case) to start at;
            overrides *offset*. Also a parameter's label or internal name:
            the reply is then that parameter's help alone, from this page or
            one it includes.
    """
    _require_help()
    normalized = path.strip().strip("/")
    if normalized.endswith(".txt"):
        normalized = normalized[:-4]
    scope, _, entry = normalized.partition("/")
    if scope not in _available_scopes():
        raise ValueError(
            f"Unknown scope '{scope}'. Paths look like 'nodes/sop/scatter', "
            f"'vex/functions/noise' or 'pyro/lookdev'. Available scopes: "
            f"{_available_scopes()}"
        )
    pages = _load_scope(scope)
    if entry not in pages:
        lowered = {name.lower(): name for name in pages}
        actual = lowered.get(entry.lower())
        if actual is None:
            close = get_close_matches(entry, sorted(pages), n=5, cutoff=0.4)
            raise ValueError(f"No page '{entry}' in {scope}. Close matches: {close}")
        entry = actual

    text = pages[entry][0]
    sections = _sections_of(text)
    if section is not None:
        wanted = str(section).strip().lower()
        found = [s for s in sections if s["title"].lower() == wanted] or [
            s for s in sections if s["title"].lower().startswith(wanted)
        ]
        if not found:
            places = [(scope, name) for name in _with_included_pages(scope, entry)]
            if ":includeprop" in text:
                # Lens, crop and screen window of a camera: `:includeprop win:`
                places += [
                    ("props", name) for name in ("mantra", "obj") if name in _load_scope("props")
                ]
            parameters = [
                (where, name, *parameter)
                for where, name in places
                for parameter in _parameters_of(_load_scope(where)[name][0])
            ]
            exact = [p for p in parameters if wanted in (p[2].lower(), *(i.lower() for i in p[3]))]
            matches = exact or [p for p in parameters if p[2].lower().startswith(wanted)]
            if matches:
                where, name = matches[0][:2]
                return {
                    "path": f"{where}/{name}",
                    "title": _title_of(text),
                    "parameter": section,
                    "text": "\n\n".join(p[4] for p in matches if p[:2] == (where, name)),
                }
            similar = _similar_labels(wanted, [p[2] for p in parameters])
            raise ValueError(
                f"No section or parameter {section!r} in {scope}/{entry}. "
                + (f"Parameters with a similar label: {similar}. " if similar else "")
                + f"Its sections: {[s['title'] for s in sections]}. get_node_card lists all parameters."
            )
        offset = found[0]["offset"]
    offset = int(offset or 0)
    if offset < 0 or (offset and offset >= len(text)):
        raise ValueError(f"offset {offset} is outside {scope}/{entry} (length {len(text)}).")
    end = offset + _PAGE_CAP
    if end < len(text):
        # Cut at a line end, so the next read starts on a whole line.
        cut = text.rfind("\n", offset, end)
        end = cut + 1 if cut > offset else end
    reply = {
        "path": f"{scope}/{entry}",
        "title": _title_of(text),
        "length": len(text),
        "truncated": end < len(text),
        "text": text[offset:end],
    }
    if offset:
        reply["offset"] = offset
    if end < len(text):
        reply["next_offset"] = end
    if len(text) > _PAGE_CAP:
        reply["sections"] = sections
    return reply


register_handler("help.get_help_page", get_help_page)
