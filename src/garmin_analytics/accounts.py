"""Bind a single Garmin identity to a warehouse without reading credentials."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from .config import ConfigError
from .db import warehouse_owner


def tokenstore_path(user_id: int | None = None) -> Path:
    root = Path.home() / ".garminconnect"
    if user_id is not None:
        return root / str(user_id)
    stores = [p.parent for p in root.glob("*/garmin_tokens.json") if p.is_file()]
    if (root / "garmin_tokens.json").is_file():
        stores.append(root)
    if len(stores) > 1:
        raise ConfigError("Multiple Garmin accounts found. Set [user].user_id before continuing.")
    return stores[0] if stores else root


def selected_account(db_path: Path, user_id: int | None) -> int | None:
    store = tokenstore_path(user_id)
    selected = int(store.name) if store.name.isdecimal() else user_id
    if db_path.is_file():
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            owner = warehouse_owner(conn, selected)
        if selected is None and owner is not None and (store / "garmin_tokens.json").is_file():
            raise ConfigError("Account cannot be verified. Sign in to an account-specific store.")
        return owner
    return selected
