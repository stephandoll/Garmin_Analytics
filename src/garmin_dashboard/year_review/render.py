"""Write the year-in-review page as one self-contained HTML file."""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

__all__ = ["render_page", "write_page"]

_ASSETS: Final = Path(__file__).parent / "assets"
_SCRIPTS: Final = ("base", "opening", "calendar", "cycling", "on_foot", "page")
_SLOT: Final = re.compile(r"\{\{(\w+)\}\}")


def render_page(page_data: Mapping[str, Any]) -> str:
    """Inline the styles, script, font and data, so the page never needs a network."""
    font = base64.b64encode((_ASSETS / "fonts" / "georama-latin.woff2").read_bytes())
    slots = {
        "year": str(page_data["year"]),
        "style": _fill(_asset("style.css"), {"font": font.decode("ascii")}),
        "script": "\n".join(_asset(f"js/{name}.js") for name in _SCRIPTS),
        "data": _json_for_html(page_data),
    }
    return _fill(_asset("page.html"), slots)


def write_page(html: str, target: Path) -> None:
    """Replace ``target`` in one step.

    The page maps its owner's home, so the file is readable only by them.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, scratch = tempfile.mkstemp(dir=target.parent, prefix=".year-in-review-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(html)
        os.replace(scratch, target)
    except BaseException:
        Path(scratch).unlink(missing_ok=True)
        raise


def _asset(name: str) -> str:
    return (_ASSETS / name).read_text(encoding="utf-8")


def _fill(template: str, slots: Mapping[str, str]) -> str:
    # One pass, so activity names that look like a slot are left alone.
    return _SLOT.sub(lambda match: slots[match[1]], template)


def _json_for_html(value: Mapping[str, Any]) -> str:
    """Escape ``<`` so no activity name can close the surrounding script tag."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c")
