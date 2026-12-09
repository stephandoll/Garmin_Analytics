"""garmin_analytics — local Garmin Connect analytics library.

Exposes config loading, DB helpers, time/units utilities, and the metric
modules used by the Streamlit dashboard and the MCP server.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("garmin-analytics")
except PackageNotFoundError:  # editable install pre-`pip install -e .`
    __version__ = "0.0.0+local"

__all__ = ["__version__"]
