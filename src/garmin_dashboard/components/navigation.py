"""Native dashboard destinations and explicit, session-only drill-downs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypeVar

import streamlit as st

_HANDOFF = "dashboard_handoff"
_CURRENT_PAGE = "dashboard_page"
T = TypeVar("T")


@dataclass(frozen=True)
class _Handoff:
    page: str
    view: str
    description: str
    value: object


@dataclass(frozen=True)
class Destination:
    title: str
    icon: str
    views: tuple[str, ...] = ()

    @property
    def path(self) -> str:
        return f"views/{self.title.lower()}.py"

    @property
    def view_key(self) -> str:
        return f"{self.title.lower()}_view"

    def select_view(self) -> str:
        """Select one report before running any of its filters or loaders."""
        requested = st.query_params.get(self.view_key)
        if requested is not None and requested not in self.views:
            st.warning(f"Unknown {self.title} view. Showing {self.views[0]} instead.")
        view = st.segmented_control(
            f"{self.title} view",
            self.views,
            default=self.views[0],
            required=True,
            key=self.view_key,
            bind="query-params",
            label_visibility="collapsed",
        )
        handoff = st.session_state.get(_HANDOFF)
        if handoff is not None:
            if handoff.view != view:
                del st.session_state[_HANDOFF]
            else:
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.caption(handoff.description, width="content")
                    if st.button("Reset", key="reset_handoff", type="tertiary"):
                        del st.session_state[_HANDOFF]
                        st.rerun()
        return view

    def link(self, label: str, view: str | None = None) -> None:
        st.page_link(
            self.path,
            label=label,
            icon=":material/arrow_forward:",
            query_params={self.view_key: view} if view else None,
        )

    def drill_down(
        self, label: str, view: str, *, value: object, description: str, key: str
    ) -> None:
        selection = _Handoff(self.title, view, description, value)

        def select_here() -> None:
            # The active selector owns its URL parameter; change it before the next render.
            st.session_state[self.view_key] = view
            st.session_state[_HANDOFF] = selection

        same_page = st.session_state[_CURRENT_PAGE] == self.title
        clicked = st.button(
            label,
            key=key,
            icon=":material/arrow_forward:",
            type="tertiary",
            on_click=select_here if same_page else None,
        )
        if clicked and not same_page:
            st.session_state[_HANDOFF] = selection
            st.switch_page(self.path, query_params={self.view_key: view})


OVERVIEW = Destination("Overview", "space_dashboard", ("Today", "Weekly review"))
TRAINING = Destination("Training", "monitoring", ("Load & volume", "Risk", "Zones"))
PERFORMANCE = Destination("Performance", "speed", ("Trends", "Best efforts", "Records"))
RECOVERY = Destination("Recovery", "bedtime", ("Trends", "Daily snapshot", "Sleep"))
ACTIVITIES = Destination("Activities", "directions_run", ("Browse", "Compare"))
ROUTES = Destination("Routes", "route")
PLANNING = Destination("Planning", "event", ("Season", "Event readiness", "Stages & forecast"))
DESTINATIONS = (OVERVIEW, TRAINING, PERFORMANCE, RECOVERY, ACTIVITIES, ROUTES, PLANNING)


def linked_value(expected: type[T]) -> T | None:
    handoff = st.session_state.get(_HANDOFF)
    if handoff is None:
        return None
    if not isinstance(handoff.value, expected):
        raise TypeError(f"Unexpected selection for {handoff.view}")
    return handoff.value


def navigation() -> st.Page:
    page = st.navigation(
        [
            st.Page(
                dest.path,
                title=dest.title,
                icon=f":material/{dest.icon}:",
                default=dest is OVERVIEW,
            )
            for dest in DESTINATIONS
        ],
        expanded=True,
    )
    st.session_state[_CURRENT_PAGE] = page.title
    handoff = st.session_state.get(_HANDOFF)
    if handoff is not None and handoff.page != page.title:
        del st.session_state[_HANDOFF]
    return page
