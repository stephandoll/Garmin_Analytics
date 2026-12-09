"""Reusable filter widgets for dashboard pages.

Pages call these from inside ``with st.sidebar:`` blocks; each helper
keeps its state under a unique ``key`` so multiple pages can compose
without colliding.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta

import streamlit as st

from garmin_analytics.timeutil import local_today

__all__ = ["date_range_picker", "sport_multiselect"]


def date_range_picker(
    *,
    label: str = "Date range",
    default_days: int = 90,
    key: str = "date_range",
) -> tuple[date, date]:
    """Render a date-range picker and return ``(start, end)`` inclusive."""
    today = local_today()
    default = (today - timedelta(days=default_days - 1), today)
    value = st.date_input(label, value=default, key=key, format="YYYY-MM-DD")
    if isinstance(value, tuple) and len(value) == 2:
        start, end = value
    elif isinstance(value, date):
        start = end = value
    else:
        start, end = default
    return start, end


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
