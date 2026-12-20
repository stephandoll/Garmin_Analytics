"""Keep Garmin's interactive prompts, but distinguish throttling from a bad login."""

from __future__ import annotations

import os

import click
from garmin_health_data.cli import cli
from garmin_health_data.garmin_client import GarminTooManyRequestsError


def main() -> int:
    try:
        return cli.main(args=["auth"], prog_name="garmin", standalone_mode=False) or 0
    except click.Abort:
        click.echo("Login cancelled.", err=True)
        return 1
    except (click.ClickException, GarminTooManyRequestsError) as exc:
        # garmin-health-data 2.11 wraps every failed login in the same ClickException.
        if isinstance(exc, click.ClickException) and not isinstance(
            exc.__cause__ or exc.__context__, GarminTooManyRequestsError
        ):
            exc.show()
            return exc.exit_code
        click.echo(
            "Garmin rate-limited sign-in (HTTP 429). This does not mean your password is wrong.\n"
            "Do not retry now. Follow Retry-After if provided; otherwise wait at least an hour "
            "before trying once more. See docs/auth.md.",
            err=True,
        )
        return os.EX_TEMPFAIL


if __name__ == "__main__":
    raise SystemExit(main())
