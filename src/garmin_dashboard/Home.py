"""Shared entry point for both dashboard launchers."""

import streamlit as st

from garmin_dashboard._data import get_config
from garmin_dashboard.components.layout import page_header
from garmin_dashboard.components.navigation import navigation

st.set_page_config(page_title="Garmin Analytics", page_icon=":material/monitoring:", layout="wide")
page = navigation()
page_header(page.title, get_config())
page.run()
