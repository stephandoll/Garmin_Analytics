"""Find activities similar to a given one for trend / comparison analysis.

The hard part of "compare similar rides over time" is deciding what
counts as *similar*. Two cycling activities labeled "Cycling" can be a
2-hour gravel ride and a 30-minute indoor recovery spin — meaningless
to graph on the same axis.

The default rule is **same sport family** (per ``sport_taxonomy``)
plus all of:

* distance within ±10%
* elevation gain within ±25% (or both <50 m → "flat" bucket)
* moving time within ±15%

The result is **ranked** by a weighted distance score so the closest
matches come first, even if the bands are wide. Callers can loosen the
bands via ``Tolerance``; if no matches survive, an opt-in fallback
matches on bare ``sport`` instead of family.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Final

from .sport_taxonomy import family_for

__all__ = [
    "DEFAULT_TOLERANCE",
    "SimilarActivity",
    "Tolerance",
    "find_similar_activities",
    "score_match",
]


@dataclass(frozen=True, slots=True)
class Tolerance:
    distance_pct: float = 0.10
    elevation_pct: float = 0.25
    duration_pct: float = 0.15
    flat_elevation_m: float = 50.0
    weights: dict[str, float] = field(
        default_factory=lambda: {
            "distance": 0.45,
            "duration": 0.30,
            "elevation": 0.25,
        }
    )


DEFAULT_TOLERANCE: Final[Tolerance] = Tolerance()


@dataclass(frozen=True, slots=True)
class SimilarActivity:
    id: int
    sport: str
    sub_sport: str | None
    start_ts: str
    distance_m: float
    elevation_gain_m: float
    moving_time_s: float
    family: str
    score: float


def score_match(
    target: dict,
    candidate: dict,
    *,
    tolerance: Tolerance,
) -> float:
    """Lower-is-better weighted distance score (0 = identical).

    Returns ``+inf`` when any band is exceeded so the caller can drop
    the match.
    """
    bands = _band_diffs(target, candidate, tolerance)
    if bands is None:
        return float("inf")
    weights = tolerance.weights
    return (
        weights.get("distance", 0.45) * bands["distance"]
        + weights.get("duration", 0.30) * bands["duration"]
        + weights.get("elevation", 0.25) * bands["elevation"]
    )


def find_similar_activities(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    tolerance: Tolerance = DEFAULT_TOLERANCE,
    max_results: int = 20,
    match_on_family: bool = True,
) -> list[SimilarActivity]:
    """Return up to ``max_results`` similar activities, ranked best-first.

    Args:
        match_on_family: when True (default) candidates must share the
            target activity's sport family (per ``sport_taxonomy``).
            Set False to compare across families (rare; e.g. trail
            running vs road running by distance only).
    """
    _ensure_views(conn)
    target = _load_activity(conn, activity_id)
    if target is None:
        return []
    target_family = family_for(target["sport"], target.get("sub_sport"))

    candidates = _load_candidates(
        conn,
        exclude_id=activity_id,
        family=target_family if match_on_family else None,
    )

    ranked: list[tuple[float, SimilarActivity]] = []
    for c in candidates:
        score = score_match(target, c, tolerance=tolerance)
        if score == float("inf"):
            continue
        ranked.append(
            (
                score,
                SimilarActivity(
                    id=int(c["activity_id"]),
                    sport=c.get("sport") or "",
                    sub_sport=c.get("sub_sport"),
                    start_ts=str(c.get("start_ts") or ""),
                    distance_m=float(c.get("distance") or 0.0),
                    elevation_gain_m=float(c.get("elevation_gain") or 0.0),
                    moving_time_s=float(c.get("moving_time") or 0.0),
                    family=family_for(c.get("sport"), c.get("sub_sport")),
                    score=score,
                ),
            )
        )

    ranked.sort(key=lambda pair: pair[0])
    return [s for _, s in ranked[:max_results]]


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _band_diffs(
    target: dict,
    candidate: dict,
    tolerance: Tolerance,
) -> dict[str, float] | None:
    t_dist = float(target.get("distance") or 0.0)
    t_elev = float(target.get("elevation_gain") or 0.0)
    t_time = float(target.get("moving_time") or 0.0)
    c_dist = float(candidate.get("distance") or 0.0)
    c_elev = float(candidate.get("elevation_gain") or 0.0)
    c_time = float(candidate.get("moving_time") or 0.0)

    if t_dist <= 0 or t_time <= 0:
        return None

    dist_delta = abs(c_dist - t_dist) / t_dist
    time_delta = abs(c_time - t_time) / t_time
    if dist_delta > tolerance.distance_pct:
        return None
    if time_delta > tolerance.duration_pct:
        return None

    if t_elev < tolerance.flat_elevation_m and c_elev < tolerance.flat_elevation_m:
        # Both flat: don't penalize elevation.
        elev_delta = 0.0
    else:
        denom = max(t_elev, 1.0)
        elev_delta = abs(c_elev - t_elev) / denom
        if elev_delta > tolerance.elevation_pct:
            return None

    return {"distance": dist_delta, "duration": time_delta, "elevation": elev_delta}


_ACTIVITY_COLUMNS: Final[tuple[str, ...]] = (
    "activity_id",
    "sport",
    "sub_sport",
    "start_ts",
    "distance",
    "elevation_gain",
    "moving_time",
    "duration",
)


def _load_activity(conn: sqlite3.Connection, activity_id: int) -> dict | None:
    cols = _select_available_columns(conn)
    if not cols:
        return None
    quoted = ", ".join(f'"{c}"' for c in cols)
    row = conn.execute(
        f"SELECT {quoted} FROM v_activity WHERE activity_id = ?", (activity_id,)
    ).fetchone()
    if row is None:
        return None
    return _row_to_dict(row, cols)


def _load_candidates(
    conn: sqlite3.Connection,
    *,
    exclude_id: int,
    family: str | None,
) -> list[dict]:
    cols = _select_available_columns(conn)
    if not cols:
        return []
    quoted = ", ".join(f'"{c}"' for c in cols)
    rows = conn.execute(
        f"SELECT {quoted} FROM v_activity WHERE activity_id != ?", (exclude_id,)
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        d = _row_to_dict(r, cols)
        if family is not None and family_for(d.get("sport"), d.get("sub_sport")) != family:
            continue
        out.append(d)
    return out


def _select_available_columns(conn: sqlite3.Connection) -> list[str]:
    info = list(conn.execute("PRAGMA table_info(v_activity)"))
    if not info:
        return []
    available = {row[1].lower() for row in info}
    return [c for c in _ACTIVITY_COLUMNS if c in available]


def _row_to_dict(row, cols) -> dict:
    out: dict = {}
    for i, c in enumerate(cols):
        out[c] = row[i]
    if not out.get("moving_time"):
        out["moving_time"] = out.get("duration")
    return out


def _ensure_views(conn: sqlite3.Connection) -> None:
    try:
        from .db_compat_views import ensure_compat_views

        ensure_compat_views(conn)
    except Exception:
        pass
