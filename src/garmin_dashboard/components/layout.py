"""Presentation shared across the dashboard's reports."""

from __future__ import annotations

import plotly.graph_objects as go
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from garmin_analytics.config import Config
from garmin_dashboard.components.charts import style_chart
from garmin_dashboard.components.sync_status import render_sync_banner


def page_header(title: str, cfg: Config) -> None:
    with st.container(
        horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"
    ):
        st.title(title, anchor=False, width="content")
        controls = st.container(horizontal=True, vertical_alignment="center", width="content")
    render_sync_banner(cfg, controls=controls)


def metric_grid(count: int, *, min_width: int = 156) -> list[DeltaGenerator]:
    grid = st.grid(
        columns=3 if count == 6 else count, min_column_width=min_width, gap="small", border=True
    )
    return [grid.cell() for _ in range(count)]


def render_chart(figure: go.Figure, *, key: str | None = None) -> None:
    st.plotly_chart(style_chart(figure), key=key, width="stretch", config={"displaylogo": False})


def empty_state(message: str, suggestion: str) -> None:
    st.info(suggestion, title=message, icon=":material/info:")
