"""Pure Trakt sync planner: decides what each Trakt account receives.

No I/O here. Every datetime is UTC-aware and `now` is injected.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from divanarr.keys import TitleIndex, episode_key
from divanarr.models import (
    ExternalIds,
    MediaKind,
    Play,
    WatchFact,
    valid_imdb,
    valid_positive_int,
)

if TYPE_CHECKING:  # the store module does I/O; only its types are needed here
    from divanarr.trakt.store import SentEntry, TraktAccount

# Mirrors divanarr.sources.tracearr.ACCOUNT_PREFIX, which cannot be imported
# here without pulling in httpx. A test keeps the two in step.
TRACEARR_PREFIX = "tracearr:"
TRACEARR = "tracearr"
VIEW = "_view"  # comma-joined, sorted families counted for the current view
EXCLUDED = "_excluded"  # a backlog title the user left out: never proposed again


@dataclass(frozen=True)
class Defaults:
    """An account's outcome for a title with no explicit rule, per rule namespace."""

    movie: bool
    show: bool

    def for_kind(self, kind: str) -> bool:
        """`kind` is a rule namespace ("movie"/"show") or a media kind ("episode")."""
        if kind == "movie":
            return self.movie
        if kind in ("show", "episode"):
            return self.show
        raise ValueError(f"unknown kind: {kind!r}")


# The defaults of a new account, and of every account before migration 4.
INITIAL_DEFAULTS = Defaults(movie=True, show=False)


@dataclass
class Candidate:
    kind: MediaKind
    title: str
    show_title: str | None
    tokens: frozenset[str]
    ids: ExternalIds
    season: int | None
    episode: int | None
    watched_at: datetime
    counts: dict[str, int | str]
    ledger_id: int | None


@dataclass
class Plan:
    send: list[Candidate] = field(default_factory=list)
    count_updates: list[tuple[int, dict[str, int | str]]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    # Pre-baseline titles with no ledger entry: recorded as baseline rows, never POSTed.
    hold: list[Candidate] = field(default_factory=list)


@dataclass(frozen=True)
class _Obs:
    """One fact or one watched play, attributed to a source account and family."""

    account: str
    family: str
    kind: MediaKind
    ids: ExternalIds
    title: str
    year: int | None
    show_title: str | None
    season: int | None
    episode: int | None
    date: datetime | None
    count: int
    is_play: bool


def _namespace(kind: MediaKind) -> Literal["movie", "show"]:
    return "movie" if kind == "movie" else "show"


def display_name(
    kind: MediaKind,
    title: str,
    show_title: str | None,
    season: int | None,
    episode: int | None,
) -> str:
    if kind == "movie":
        return title
    name = show_title or title
    if season is None or episode is None:
        return name
    return f"{name} S{season:02d}E{episode:02d}"


def _observations(
    facts: list[WatchFact], plays: list[Play], account_sources: dict[str, str]
) -> list[_Obs]:
    out: list[_Obs] = []
    for f in facts:
        family = account_sources.get(f.account_id)
        if family is None:
            continue
        out.append(
            _Obs(
                account=f.account_id,
                family=family,
                kind=f.kind,
                ids=f.ids,
                title=f.title,
                year=f.year,
                show_title=f.show_title,
                season=f.season,
                episode=f.episode,
                date=f.watched_at,
                count=max(f.play_count, 1),  # a fact exists only for a watched title
                is_play=False,
            )
        )
    for p in plays:
        acct = TRACEARR_PREFIX + p.tracearr_user_id
        family = account_sources.get(acct)
        if not p.watched or family is None:
            continue
        out.append(
            _Obs(
                account=acct,
                family=family,
                kind=p.kind,
                ids=p.ids,
                title=p.title,
                year=p.year,
                show_title=p.show_title,
                season=p.season,
                episode=p.episode,
                date=p.stopped_at,
                count=1,
                is_play=True,
            )
        )
    return out


def _family_counts(group: list[_Obs]) -> dict[str, int]:
    """Per family: max over its accounts of max(fact play_count, watched plays)."""
    fact_max: dict[str, int] = defaultdict(int)
    play_count: dict[str, int] = defaultdict(int)
    family_of: dict[str, str] = {}
    for o in group:
        family_of[o.account] = o.family
        if o.is_play:
            play_count[o.account] += 1
        else:
            fact_max[o.account] = max(fact_max[o.account], o.count)
    counts: dict[str, int] = {}
    for acct, family in family_of.items():
        n = max(fact_max.get(acct, 0), play_count.get(acct, 0))
        counts[family] = max(counts.get(family, 0), n)
    return counts


def _family_dates(group: list[_Obs], family: str) -> list[datetime]:
    """Dates for a family, newest first. Tracearr prefers play stopped_at."""
    if family == TRACEARR:
        stopped = [o.date for o in group if o.is_play and o.date is not None]
        if stopped:
            return sorted(stopped, reverse=True)
    return sorted(
        (o.date for o in group if o.family == family and not o.is_play and o.date is not None),
        reverse=True,
    )


def _merged_ids(group: list[_Obs]) -> ExternalIds:
    ordered = sorted(group, key=lambda o: (o.is_play, o.account))
    tmdb = next((o.ids.tmdb for o in ordered if valid_positive_int(o.ids.tmdb)), None)
    imdb = next((o.ids.imdb for o in ordered if valid_imdb(o.ids.imdb)), None)
    tvdb = next((o.ids.tvdb for o in ordered if valid_positive_int(o.ids.tvdb)), None)
    return ExternalIds(tmdb=tmdb, imdb=imdb, tvdb=tvdb)


def send_allowed(
    kind: MediaKind,
    tokens: frozenset[str],
    rules: dict[tuple[str, str], bool],
    defaults: Defaults,
) -> bool:
    """The explicit rule on the title, else the account default for its namespace."""
    rule_kind = _namespace(kind)
    found = [rules[(rule_kind, t)] for t in sorted(tokens) if (rule_kind, t) in rules]
    if not found:
        return defaults.for_kind(rule_kind)
    return all(found)  # on conflict, block wins


def _first_send_date(
    group: list[_Obs], counts: dict[str, int]
) -> tuple[datetime | None, str]:
    """Oldest date of the title, with Tracearr stopped_at taking precedence.

    Returns the date (None when the title has no date at all) and its family.
    """
    stopped = [o.date for o in group if o.is_play and o.date is not None]
    if stopped:
        return min(stopped), TRACEARR
    dated = [o for o in group if not o.is_play and o.date is not None]
    if dated:
        oldest = min(dated, key=lambda o: (o.date, o.family))
        return oldest.date, oldest.family
    return None, min(counts, key=lambda f: (-counts[f], f))


_LedgerKey = tuple[str, str, int | None, int | None]


def _ledger_index(entries: list[SentEntry]) -> dict[_LedgerKey, list[SentEntry]]:
    """Ledger entries by (kind, token, season, episode); movies carry no S/E."""
    index: dict[_LedgerKey, list[SentEntry]] = defaultdict(list)
    for e in entries:
        season, episode = (None, None) if e.kind == "movie" else (e.season, e.episode)
        for t in e.tokens:
            index[(e.kind, t, season, episode)].append(e)
    return index


def _matches(
    index: dict[_LedgerKey, list[SentEntry]],
    kind: MediaKind,
    tokens: frozenset[str],
    season: int | None,
    episode: int | None,
) -> list[SentEntry]:
    """Every ledger entry sharing a token with the title (and its S/E), once each."""
    if kind == "movie":
        season, episode = None, None
    found: dict[int, SentEntry] = {}
    for t in tokens:
        for e in index.get((kind, t, season, episode), ()):
            found.setdefault(id(e), e)
    matches = list(found.values())
    for e in matches:
        if e.id is None:
            raise RuntimeError("ledger entries always carry an id")
    return matches


def _match(
    index: dict[_LedgerKey, list[SentEntry]],
    kind: MediaKind,
    tokens: frozenset[str],
    season: int | None,
    episode: int | None,
) -> SentEntry | None:
    """The most recently sent ledger entry for the title, if any."""
    matches = _matches(index, kind, tokens, season, episode)
    return max(matches, key=lambda e: (e.sent_at, e.id or 0)) if matches else None


def _counted(counts: dict[str, int]) -> str:
    """The view of a first send, hold or backlog item: every counted family."""
    return _join({f for f, n in counts.items() if n > 0})


def _view(counts: dict[str, int | str]) -> set[str]:
    raw = counts.get(VIEW)
    return {f for f in raw.split(",") if f} if isinstance(raw, str) else set()


def _join(families: set[str]) -> str:
    return ",".join(sorted(families))


def _grown(old: dict[str, int | str], counts: dict[str, int]) -> dict[str, int]:
    """Positive per-family deltas; metadata keys (`_...`) are ignored."""
    deltas = {f: n - int(old.get(f, 0)) for f, n in counts.items()}
    return {f: d for f, d in deltas.items() if d > 0}


def _merged_counts(old: dict[str, int | str], counts: dict[str, int]) -> dict[str, int | str]:
    """Ledger counts never go down: per family, the max of old and current."""
    merged: dict[str, int | str] = dict(old)
    for f, n in counts.items():
        merged[f] = max(int(old.get(f, 0)), n)
    return merged


def _grown_family(group: list[_Obs], grown: list[str]) -> str:
    """The family that grew for real, among `grown`.

    Tracearr first (it records the actual play). Otherwise the family whose
    newest date is the oldest: a mirror copy is dated later than the real watch.
    """

    def rank(f: str) -> tuple:
        dates = _family_dates(group, f)
        newest = dates[0].timestamp() if dates else float("inf")
        return (not (f == TRACEARR and dates), newest, f)

    return min(grown, key=rank)


@dataclass
class _Grouping:
    """Observations grouped the way the planner decides on them: one group per movie or episode."""

    indexes: dict[str, TitleIndex]
    groups: dict[tuple[str, str], list[_Obs]] = field(default_factory=lambda: defaultdict(list))
    group_title: dict[tuple[str, str], str] = field(default_factory=dict)
    # Every token any episode of a show carries: a show rule applies to the whole show.
    show_tokens: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    # Titles no id resolves: skipped as "no_ids", never sent.
    no_ids: dict[tuple, str] = field(default_factory=dict)

    def key(
        self, kind: MediaKind, ids: ExternalIds, season: int | None, episode: int | None
    ) -> tuple[str, str] | None:
        """The group a watch falls in, or None when the planner never plans it."""
        ns = _namespace(kind)
        tid = self.indexes[ns].title_id(ids, ns)
        if tid is None:
            return None
        if kind == "movie":
            return (kind, tid)
        if season is None or episode is None:
            return None
        return (kind, episode_key(tid, season, episode))

    def tokens(self, gkey: tuple[str, str]) -> frozenset[str]:
        ns = _namespace(self.groups[gkey][0].kind)
        return frozenset(t for o in self.groups[gkey] for t in o.ids.tokens(ns))

    def rule_tokens(self, gkey: tuple[str, str]) -> frozenset[str]:
        """The tokens a rule is looked up on: an episode answers to its whole show."""
        if gkey[0] == "episode":
            return frozenset(self.show_tokens[self.group_title[gkey]])
        return self.tokens(gkey)


def _group(observations: list[_Obs]) -> _Grouping:
    grouping = _Grouping(indexes={"movie": TitleIndex(), "show": TitleIndex()})
    for o in observations:
        grouping.indexes[_namespace(o.kind)].add(o.ids, _namespace(o.kind))
    for index in grouping.indexes.values():
        index.freeze()
    for o in observations:
        ns = _namespace(o.kind)
        tid = grouping.indexes[ns].title_id(o.ids, ns)
        if tid is None:
            if o.kind == "movie":
                key: tuple = (o.kind, o.title, o.year)
            else:
                key = (o.kind, o.show_title or o.title, o.season, o.episode)
            grouping.no_ids[key] = display_name(
                o.kind, o.title, o.show_title, o.season, o.episode
            )
            continue
        if o.kind == "movie":
            grouping.groups[(o.kind, tid)].append(o)
            grouping.group_title[(o.kind, tid)] = tid
        else:
            grouping.show_tokens[tid].update(o.ids.tokens(ns))
            if o.season is not None and o.episode is not None:
                gkey = (o.kind, episode_key(tid, o.season, o.episode))
                grouping.groups[gkey].append(o)
                grouping.group_title[gkey] = tid
    return grouping


@dataclass(frozen=True)
class _Followed:
    """An account's ledger and the (group, date) pairs its auto plan sends now."""

    ledger: dict[_LedgerKey, list[SentEntry]]
    sends: frozenset[tuple[tuple[str, str], datetime]]


class SendTargets:
    """Which accounts each watch goes to, by the planner's own grouping.

    For the UI. Without `follow`, only a first send is known: a title held at the
    baseline never shows as sent. `follow` adds the account's ledger and auto plan,
    so a rewatch the planner sends (or has sent) shows too.
    """

    def __init__(
        self, facts: list[WatchFact], plays: list[Play], account_sources: dict[str, str]
    ) -> None:
        self._data = (facts, plays, account_sources)
        self._grouping = _group(_observations(facts, plays, account_sources))
        self._followed: dict[int, _Followed] = {}

    def follow(
        self,
        account: TraktAccount,
        rules: dict[tuple[str, str], bool],
        sent: list[SentEntry],
        mirror_window: timedelta,
        now: datetime,
    ) -> None:
        """Plan the account as the next auto sync would, once, for `receives`."""
        plan = plan_account(account, *self._data, rules, sent, mirror_window, now, "auto")
        sends = frozenset(
            (gkey, c.watched_at)
            for c in plan.send
            if (gkey := self._grouping.key(c.kind, c.ids, c.season, c.episode)) is not None
        )
        self._followed[account.id] = _Followed(_ledger_index(sent), sends)

    def receives(
        self,
        account: TraktAccount,
        rules: dict[tuple[str, str], bool],
        kind: MediaKind,
        ids: ExternalIds,
        season: int | None,
        episode: int | None,
        when: datetime | None = None,
    ) -> bool:
        """Whether the watch reaches the account.

        False when the planner never plans it (no resolvable id, an episode without its
        number), or when the rule, else the account default, blocks it. Otherwise true
        when the title's first send is dated on or after the baseline. For a followed
        account it is also true when the watch, dated `when`, is a send of the account's
        current auto plan or a send its ledger records (a rewatch of a held title);
        a backlog exclusion, recorded but never sent, does not count.
        """
        if not account.enabled:
            return False
        gkey = self._grouping.key(kind, ids, season, episode)
        if gkey is None:
            return False
        if not send_allowed(kind, self._grouping.rule_tokens(gkey), rules, account.defaults):
            return False
        group = self._grouping.groups[gkey]
        first, _family = _first_send_date(group, _family_counts(group))
        if first is not None and first >= account.baseline_at:
            return True
        followed = self._followed.get(account.id)
        if followed is None or when is None:
            return False
        if (gkey, when) in followed.sends:
            return True
        entries = _matches(followed.ledger, kind, self._grouping.tokens(gkey), season, episode)
        # A backlog exclusion is recorded but was never sent.
        return any(
            e.origin != "baseline" and EXCLUDED not in e.counts and e.watched_at == when
            for e in entries
        )


def plan_account(
    account: TraktAccount,
    facts: list[WatchFact],
    plays: list[Play],
    account_sources: dict[str, str],
    rules: dict[tuple[str, str], bool],
    sent: list[SentEntry],
    mirror_window: timedelta,
    now: datetime,
    mode: Literal["auto", "backlog"],
) -> Plan:
    grouping = _group(_observations(facts, plays, account_sources))
    groups, no_ids = grouping.groups, grouping.no_ids

    ledger = _ledger_index(sent)
    plan = Plan()
    for (kind, _key), group in sorted(groups.items()):
        ns = _namespace(kind)
        head = min(group, key=lambda o: (o.is_play, o.account))
        title = head.title
        show_title = next((o.show_title for o in group if o.show_title), None)
        season, episode = head.season, head.episode
        name = display_name(head.kind, title, show_title, season, episode)
        tokens = grouping.tokens((kind, _key))
        counts = _family_counts(group)

        def candidate(
            when: datetime, cand_counts: dict[str, int | str], ledger_id: int | None
        ) -> Candidate:
            return Candidate(
                kind=head.kind,
                title=title,
                show_title=show_title if head.kind == "episode" else None,
                tokens=tokens,
                ids=_merged_ids(group),
                season=season,
                episode=episode,
                watched_at=when,
                counts=dict(cand_counts),
                ledger_id=ledger_id,
            )

        allowed = send_allowed(head.kind, grouping.rule_tokens((kind, _key)), rules,
                               account.defaults)
        # A blocked title needs its ledger entry only for the silent count update.
        entry = (
            _match(ledger, head.kind, tokens, season, episode)
            if allowed or mode == "auto"
            else None
        )
        if not allowed:
            plan.skipped.append((name, "rule"))
            if entry is not None and mode == "auto":
                # Absorbed silently, so it is never sent later as a rewatch.
                grown = _grown(entry.counts, counts)
                if grown:
                    absorbed = _merged_counts(entry.counts, counts)
                    absorbed[VIEW] = _join(set(grown))
                    plan.count_updates.append((entry.id, absorbed))
            continue

        if mode == "backlog":
            if entry is None:
                when, _family = _first_send_date(group, counts)
                if when is None or when < account.baseline_at:
                    plan.send.append(candidate(when or now, {**counts, VIEW: _counted(counts)}, None))
                continue
            # Every baseline row of the title, even one a newer row supersedes,
            # with its own stored counts so no pending rewatch is absorbed.
            for row in sorted(
                _matches(ledger, head.kind, tokens, season, episode), key=lambda e: e.id or 0
            ):
                if row.origin != "baseline" or EXCLUDED in row.counts:
                    continue
                when, _family = _first_send_date(group, counts)
                when = row.watched_at if when is None else min(when, row.watched_at)
                plan.send.append(candidate(when, dict(row.counts), row.id))
            continue

        if entry is None:
            when, _family = _first_send_date(group, counts)
            first = candidate(when or now, {**counts, VIEW: _counted(counts)}, None)
            if when is None or when < account.baseline_at:
                plan.skipped.append((name, "before_baseline"))
                plan.hold.append(first)
            else:
                plan.send.append(first)
            continue

        old = entry.counts
        grown = _grown(old, counts)
        if not grown:
            continue
        new_counts = _merged_counts(old, counts)

        view = _view(old)
        if all(f not in view for f in grown) and now - entry.sent_at <= mirror_window:
            # A mirror of the view already counted: record it, send nothing.
            new_counts[VIEW] = _join(view | set(grown))
            plan.count_updates.append((entry.id, new_counts))
            continue

        new_counts[VIEW] = _join(set(grown))
        plan.count_updates.append((entry.id, new_counts))
        # A rewatch carries no backlog exclusion: that flag stays on its own row.
        send_counts = {k: v for k, v in new_counts.items() if k != EXCLUDED}
        # Never send a date before the baseline or already covered by the entry.
        floor = max(account.baseline_at, entry.watched_at)
        family_dates = {f: _family_dates(group, f) for f in grown}
        if not any(family_dates.values()):
            plan.send.append(candidate(now, send_counts, entry.id))
            continue
        past_floor = [f for f in grown if any(d > floor for d in family_dates[f])]
        if not past_floor:
            continue  # history the ledger had not counted yet, absorbed
        primary = _grown_family(group, past_floor)
        eligible = sorted({d for d in family_dates[primary] if d > floor}, reverse=True)
        for when in eligible[: grown[primary]]:
            plan.send.append(candidate(when, send_counts, entry.id))

    plan.skipped.extend((n, "no_ids") for _, n in sorted(no_ids.items(), key=lambda kv: kv[1]))
    plan.send.sort(key=lambda c: (c.watched_at, c.title))
    return plan


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def ids_json(ids: ExternalIds) -> dict[str, int | str]:
    out: dict[str, int | str] = {}
    tmdb = valid_positive_int(ids.tmdb)
    if tmdb is not None:
        out["tmdb"] = tmdb
    imdb = valid_imdb(ids.imdb)
    if imdb is not None:
        out["imdb"] = imdb
    tvdb = valid_positive_int(ids.tvdb)
    if tvdb is not None:
        out["tvdb"] = tvdb
    return out


def payload(cands: list[Candidate]) -> dict:
    """Build the POST /sync/history body. Episodes always use the show form."""
    movies: list[dict] = []
    shows: dict[tuple, dict[int, list[dict]]] = {}
    show_ids: dict[tuple, dict] = {}
    for c in cands:
        ids = ids_json(c.ids)
        if not ids:
            continue
        if c.kind == "movie":
            movies.append({"ids": ids, "watched_at": _iso(c.watched_at)})
            continue
        if c.season is None or c.episode is None:
            continue
        key = tuple(sorted(ids.items()))
        show_ids.setdefault(key, ids)
        seasons = shows.setdefault(key, {})
        seasons.setdefault(c.season, []).append(
            {"number": c.episode, "watched_at": _iso(c.watched_at)}
        )
    body: dict = {}
    if movies:
        body["movies"] = movies
    if shows:
        body["shows"] = [
            {
                "ids": show_ids[key],
                "seasons": [
                    {"number": number, "episodes": episodes}
                    for number, episodes in seasons.items()
                ],
            }
            for key, seasons in shows.items()
        ]
    return body
