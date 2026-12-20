"""Reusable filter widgets for dashboard pages.

Pages call these from inside ``with st.sidebar:`` blocks; each helper
keeps its state under a unique ``key`` so multiple pages can compose
without colliding.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta

import streamlit as st

from garmin_analytics.timeutil import local_today

__all__ = ["TrainingWindow", "date_range_picker", "history_days", "sport_multiselect"]


@dataclass(frozen=True)
class TrainingWindow:
    days: int = 180
    weeks: int = 12


def history_days(*, key: str, minimum: int, default: int) -> int:
    return st.slider(
        "History window (days)", min_value=minimum, max_value=365, value=default, step=7, key=key
    )


def date_range_picker(
    *,
    label: str = "Date range",
    default_days: int = 90,
    key: str = "date_range",
) -> tuple[date, date] | None:
    """Return an inclusive range, or wait for the second date instead of using stale defaults."""
    today = local_today()
    default = (today - timedelta(days=default_days - 1), today)
    value = st.date_input(label, value=default, key=key, format="YYYY-MM-DD")
    if isinstance(value, tuple) and len(value) == 2:
        return value
    st.info("Choose a start and end date to show matching activities.")
    return None


def sport_multiselect(
    available: Sequence[str],
    *,
    label: str = "Sport",
    key: str = "sport_filter",
) -> tuple[str, ...]:
    """Render a multiselect of sport names; empty selection means *all*."""
    if not available:
        st.caption("No activities found in the warehouse yet.")
        return ()
    selected = st.multiselect(label, options=list(available), default=[], key=key)
    return tuple(selected)
