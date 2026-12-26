"""How promising a company is, from facts already on file.

The order used to favour teams of 10 to 60 and YC's hiring flag. Checked
against 3,440 first emails to YC companies, that order ranked the ones who
answered below the ones who did not (AUC 0.44, where 0.5 is a coin flip). The
terms here gave 0.68 on the same emails, 0.69 before mid-November and 0.67
after. Fifteen replies stand behind that, so the weights are kept small and
round:

  team size   13 replies in 2,087 to teams of 1 to 5, 2 in 1,353 above that
  batch       13 in 2,247 for 2024 and later, 2 in 1,193 before
  interns     a judgement, not a measurement: 13 of the 18 people who gave a
              reason said they had no opening or it was too early

YC's hiring flag is left out: 4 in 1,377 with it, 11 in 2,063 without.
"""

from __future__ import annotations

import re

from .intern_source import OPEN, PAST, SEASON

INTERN_POINTS = {SEASON: 2.0, OPEN: 1.5, PAST: 0.7}
RECENT_BATCH = 2024
_YEAR = re.compile(r"\b(20\d\d)\b")


def size_points(team: int | None) -> float:
    if not team:
        return 0.0
    if team <= 5:
        return 0.8
    return 0.0 if team <= 50 else -0.8


def batch_points(batch: str | None) -> float:
    match = _YEAR.search(batch or "")
    return 0.4 if match and int(match[1]) >= RECENT_BATCH else 0.0


def score(team: int | None, batch: str | None, intern_state: str | None) -> float:
    return round(size_points(team) + batch_points(batch)
                 + INTERN_POINTS.get(intern_state or "", 0.0), 2)
