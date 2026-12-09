"""Smoke tests: package imports succeed and version metadata is populated.

These run during CI and after `bootstrap.ps1` to catch packaging
regressions before the data layer is exercised.
"""

import garmin_analytics


def test_version_string_present() -> None:
    assert isinstance(garmin_analytics.__version__, str)
    assert garmin_analytics.__version__


def test_subpackages_importable() -> None:
    import garmin_dashboard  # noqa: F401
    import garmin_mcp  # noqa: F401
