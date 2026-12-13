"""The person's own leaderboard, worked out from their matches.

Every decided round is a set of head-to-head games: the winner beats each
other contender, a tie or "all bad" is a draw between all of them. The
person's vote counts double a judge's verdict (K 32 against 16). Ratings are
replayed from the matches each time, so a changed vote changes the board.
"""
from __future__ import annotations

from collections.abc import Iterable
from itertools import combinations
from typing import Any

BASE = 1200.0
VOTE_K = 32.0
JUDGE_K = 16.0


def _expected(a: float, b: float) -> float:
    return 1.0 / (1.0 + 10 ** ((b - a) / 400.0))


def outcomes(match: Any) -> list[tuple[str, dict[str, dict[str, Any]], str, float]]:
    """(when, contenders in the round by label, result, k) for each decided
    round of a match: result is a label, 'tie' or 'bad'."""
    contenders = {c['label']: c for c in match.contender_list() if c.get('key')}
    # A blind match nobody has voted on yet keeps the judge's pick sealed, here too.
    sealed = bool(getattr(match, 'blind', False)) and not getattr(match, 'revealed', False)
    out = []
    for rnd in match.round_list():
        present = {label: contenders[label] for label in (rnd.get('replies') or {}) if label in contenders}
        if len(present) < 2:
            continue
        when = str(rnd.get('finished') or rnd.get('started') or match.created or '')
        vote = str(rnd.get('vote') or '')
        if vote and (vote in present or vote in ('tie', 'bad')):
            out.append((when, present, vote, VOTE_K))
        winner = '' if sealed else str((rnd.get('judge') or {}).get('winner') or '')
        if winner and (winner in present or winner == 'tie'):
            out.append((when, present, winner, JUDGE_K))
    return out


def board(matches: Iterable[Any], category: str = '') -> list[dict[str, Any]]:
    """Rows best first: key, name, detail, kind, rating, wins, losses, ties, games, votes, verdicts."""
    events = []
    for match in matches:
        if category and category != 'all' and match.category != category:
            continue
        events.extend(outcomes(match))
    events.sort(key=lambda e: e[0])
    rows: dict[str, dict[str, Any]] = {}

    def row(c: dict[str, Any]) -> dict[str, Any]:
        key = str(c['key'])
        if key not in rows:
            rows[key] = {'key': key, 'name': c.get('name') or key, 'detail': c.get('detail') or '',
                         'kind': c.get('kind') or '', 'rating': BASE, 'wins': 0, 'losses': 0, 'ties': 0,
                         'games': 0, 'votes': 0, 'verdicts': 0, 'last': ''}
        return rows[key]

    for when, present, result, k in events:
        players = list(present.values())
        # One contender may appear twice in a match (same model twice): it plays
        # no game against itself, and a round with nobody else counts nothing.
        pairs = [(a, b) for a, b in combinations(players, 2) if a['key'] != b['key']]
        changes: dict[str, float] = {}
        played: dict[str, str] = {}
        """key -> 'win', 'loss' or 'tie' for this round (once per key)."""
        for a, b in pairs:
            if result in ('tie', 'bad'):
                score = 0.5
            elif result == a['label']:
                score = 1.0
            elif result == b['label']:
                score = 0.0
            else:
                continue  # the winner is a third contender: these two drew no game against each other
            ra, rb = row(a)['rating'], row(b)['rating']
            delta = k * (score - _expected(ra, rb))
            changes[a['key']] = changes.get(a['key'], 0.0) + delta
            changes[b['key']] = changes.get(b['key'], 0.0) - delta
            for c, s in ((a, score), (b, 1.0 - score)):
                outcome = 'tie' if s == 0.5 else ('win' if s == 1.0 else 'loss')
                if played.get(c['key']) != 'win':
                    played[c['key']] = outcome
        for key, delta in changes.items():
            rows[key]['rating'] += delta
        for key, outcome in played.items():
            r = rows[key]
            r['last'] = max(r['last'], when)
            r['votes' if k == VOTE_K else 'verdicts'] += 1
            r['games'] += 1
            r[{'win': 'wins', 'loss': 'losses', 'tie': 'ties'}[outcome]] += 1
    out = sorted(rows.values(), key=lambda r: (-r['rating'], -r['wins'], r['name']))
    for i, r in enumerate(out, 1):
        r['rank'] = i
        r['rating'] = int(round(r['rating']))
    return out
