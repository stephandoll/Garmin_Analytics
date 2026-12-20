"""Power calculations that preserve recording cadence and breaks in coverage."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise

from .metrics import power_duration_curve
from .timeutil import parse_instant


@dataclass(frozen=True)
class PowerStream:
    runs: list[list[float]]
    cadence: int

    def peaks(self, durations: Sequence[int]) -> list[float | None]:
        output: list[float | None] = [None] * len(durations)
        for run in self.runs:
            indices = [
                idx
                for idx, seconds in enumerate(durations)
                if 0 < seconds <= len(run) * self.cadence and seconds % self.cadence == 0
            ]
            if not indices:
                continue
            curve = power_duration_curve(
                run, durations_sec=[durations[i] for i in indices], sample_seconds=self.cadence
            )
            for idx, watts in zip(indices, curve.watts, strict=True):
                output[idx] = max(output[idx] or 0.0, watts)
        return output


def read_power_stream(conn: sqlite3.Connection, activity_id: int) -> PowerStream:
    rows = [
        (parse_instant(ts), float(watts))
        for ts, watts in conn.execute(
            "SELECT ts,power FROM v_activity_ts_metric "
            "WHERE activity_id=? AND power IS NOT NULL ORDER BY ts",
            (activity_id,),
        )
    ]
    if not rows:
        return PowerStream([], 1)
    gaps = [(b[0] - a[0]).total_seconds() for a, b in pairwise(rows)]
    counts = Counter(gap for gap in gaps if 0 < gap <= 60 and gap.is_integer())
    # One isolated gap is not evidence of a regular lower sampling rate.
    cadence = 1
    if counts:
        most_common, count = counts.most_common(1)[0]
        if count >= 2 and count > len(gaps) / 2:
            cadence = int(most_common)
    runs = [[rows[0][1]]]
    for gap, (_, watts) in zip(gaps, rows[1:], strict=True):
        if gap != cadence:
            runs.append([])
        runs[-1].append(watts)
    return PowerStream(runs, cadence)
