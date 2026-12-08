"""
Week-by-week application stats for comparing a focus event against other events.

Weeks are ISO weeks (Monday-Sunday) in UTC. Two alignment modes:

* ``calendar``: weeks align by ISO week number, relative to the ISO year of
  each event's start date. Key ``"-1:48"`` means "ISO week 48 of the year
  before the event's year". All applications are counted.
* ``relative``: week 1 is the ISO week containing the event's application
  open date. Key ``"3"`` means "third ISO week since applications opened".
  Only applications inside the application window are counted.

Excluded weeks are dropped from running totals, averages and the summary,
but their raw counts are still reported so they can be toggled back on.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone as dt_timezone
from typing import Iterable, Optional

from django.db.models import Count, Max, Min, Q
from django.db.models.functions import TruncWeek
from django.utils import timezone

from infrastructure.models import Application, Event, ParticipationClass

UTC = dt_timezone.utc

MODE_CALENDAR = 'calendar'
MODE_RELATIVE = 'relative'
MODES = (MODE_CALENDAR, MODE_RELATIVE)

GROUP_BY_NONE = 'none'
GROUP_BY_PARTICIPATION_CLASS = 'participation_class'
GROUP_BY_CHOICES = (GROUP_BY_NONE, GROUP_BY_PARTICIPATION_CLASS)


@dataclass
class EventWindow:
    open_at: Optional[datetime]
    close_at: Optional[datetime]
    open_inferred: bool
    close_inferred: bool


@dataclass
class _EventData:
    event: Event
    role: str  # 'focus' | 'comparison'
    window: EventWindow
    # Monday (date) -> participation_class -> count
    weekly: dict[date, dict[str, int]] = field(default_factory=dict)
    first_submitted: Optional[datetime] = None
    last_submitted: Optional[datetime] = None


def _monday(d: datetime | date) -> date:
    if isinstance(d, datetime):
        d = d.astimezone(UTC).date()
    return d - timedelta(days=d.weekday())


def _iso_label(monday: date) -> str:
    year, week, _ = monday.isocalendar()
    return f"{year}-W{week:02d}"


def _ref_iso_year(event: Event) -> int:
    return event.start_date.astimezone(UTC).isocalendar()[0]


def calendar_key(event: Event, monday: date) -> str:
    year, week, _ = monday.isocalendar()
    return f"{year - _ref_iso_year(event)}:{week}"


def _calendar_key_to_monday(event: Event, key: str) -> Optional[date]:
    offset, week = (int(part) for part in key.split(':'))
    try:
        return date.fromisocalendar(_ref_iso_year(event) + offset, week, 1)
    except ValueError:  # e.g. week 53 in a 52-week year
        return None


def _calendar_sort_key(key: str) -> tuple[int, int]:
    offset, week = (int(part) for part in key.split(':'))
    return offset, week


def resolve_window(event: Event, first_submitted: Optional[datetime]) -> EventWindow:
    open_at = event.applications_open_at or first_submitted
    close_at = event.applications_close_at or event.start_date
    return EventWindow(
        open_at=open_at,
        close_at=close_at,
        open_inferred=event.applications_open_at is None,
        close_inferred=event.applications_close_at is None,
    )


def _mean(values: Iterable[Optional[float]]) -> Optional[float]:
    present = [v for v in values if v is not None]
    if not present:
        return None
    return round(sum(present) / len(present), 2)


def _percent_diff(focus: Optional[float], average: Optional[float]) -> Optional[float]:
    if focus is None or average is None or average == 0:
        return None
    return round((focus - average) / average * 100, 1)


def _load_event_data(
    focus: Event,
    comparisons: list[Event],
    mode: str,
    participation_classes: list[str],
) -> list[_EventData]:
    events = [focus] + comparisons
    all_classes_qs = Application.objects.all_events().filter(event__in=events)
    base_qs = all_classes_qs
    if participation_classes:
        base_qs = base_qs.filter(participation_class__in=participation_classes)

    # Windows belong to the event, not to a class: infer them from every
    # application so week keys line up no matter which classes are filtered.
    bounds = {
        row['event_id']: row
        for row in all_classes_qs.values('event_id').annotate(
            first=Min('submitted_at'), last=Max('submitted_at')
        )
    }

    data: list[_EventData] = []
    for event in events:
        b = bounds.get(event.id, {})
        data.append(_EventData(
            event=event,
            role='focus' if event.id == focus.id else 'comparison',
            window=resolve_window(event, b.get('first')),
            first_submitted=b.get('first'),
            last_submitted=b.get('last'),
        ))

    qs = base_qs
    if mode == MODE_RELATIVE:
        window_filter = Q(pk__in=[])
        for d in data:
            if d.window.open_at is None:
                continue
            window_filter |= Q(
                event=d.event,
                submitted_at__gte=d.window.open_at,
                submitted_at__lte=d.window.close_at,
            )
        qs = qs.filter(window_filter)

    by_event = {d.event.id: d for d in data}
    rows = (
        qs.annotate(week=TruncWeek('submitted_at', tzinfo=UTC))
        .values('event_id', 'week', 'participation_class')
        .annotate(n=Count('id'))
    )
    for row in rows:
        monday = _monday(row['week'])
        bucket = by_event[row['event_id']].weekly.setdefault(monday, {})
        bucket[row['participation_class']] = bucket.get(row['participation_class'], 0) + row['n']
    return data


def _row_keys(data: list[_EventData], mode: str, now: datetime) -> list[str]:
    """Ordered week keys covering every event's activity and window."""
    if mode == MODE_RELATIVE:
        last_week = 0
        for d in data:
            if d.window.open_at is None:
                continue
            open_monday = _monday(d.window.open_at)
            end = min(d.window.close_at, max(now, d.window.open_at))
            weeks = (_monday(end) - open_monday).days // 7 + 1
            last_week = max(last_week, weeks)
        return [str(n) for n in range(1, last_week + 1)]

    keys: set[str] = set()
    for d in data:
        starts = [x for x in (d.window.open_at, d.first_submitted) if x]
        ends = [x for x in (d.window.close_at, d.last_submitted) if x]
        if not starts or not ends:
            continue
        monday = _monday(min(starts))
        last = _monday(min(max(ends), max(now, min(starts))))
        while monday <= last:
            keys.add(calendar_key(d.event, monday))
            monday += timedelta(days=7)
    return sorted(keys, key=_calendar_sort_key)


def _key_to_monday(d: _EventData, key: str, mode: str) -> Optional[date]:
    if mode == MODE_RELATIVE:
        if d.window.open_at is None:
            return None
        return _monday(d.window.open_at) + timedelta(weeks=int(key) - 1)
    return _calendar_key_to_monday(d.event, key)


def build_weekly_stats(
    focus: Event,
    comparisons: list[Event],
    mode: str = MODE_RELATIVE,
    participation_classes: Optional[list[str]] = None,
    group_by: str = GROUP_BY_NONE,
    exclude_weeks: Optional[Iterable[str]] = None,
    now: Optional[datetime] = None,
) -> dict:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if group_by not in GROUP_BY_CHOICES:
        raise ValueError(f"group_by must be one of {GROUP_BY_CHOICES}")

    now = now or timezone.now()
    participation_classes = participation_classes or []
    excluded = set(exclude_weeks or [])
    comparisons = [e for e in comparisons if e.id != focus.id]

    data = _load_event_data(focus, comparisons, mode, participation_classes)
    keys = _row_keys(data, mode, now)
    current_monday = _monday(now)

    if group_by == GROUP_BY_PARTICIPATION_CLASS:
        present = set(participation_classes)
        for d in data:
            for bucket in d.weekly.values():
                present.update(bucket)
        group_keys = [c for c in ParticipationClass.values if c in present]
    else:
        group_keys = []
    labels = dict(ParticipationClass.choices)

    running = {d.event.id: {'total': 0, **{g: 0 for g in group_keys}} for d in data}
    rows = []
    for key in keys:
        is_excluded = key in excluded
        series = []
        for d in data:
            monday = _key_to_monday(d, key, mode)
            if monday is None or monday > current_monday:
                series.append({
                    'event_id': d.event.id,
                    'iso_week': _iso_label(monday) if monday else None,
                    'count': None, 'cumulative': None, 'partial': False,
                    'groups': [{'key': g, 'count': None, 'cumulative': None} for g in group_keys],
                })
                continue
            bucket = d.weekly.get(monday, {})
            total = sum(bucket.values())
            acc = running[d.event.id]
            if not is_excluded:
                acc['total'] += total
                for g in group_keys:
                    acc[g] += bucket.get(g, 0)
            series.append({
                'event_id': d.event.id,
                'iso_week': _iso_label(monday),
                'count': total,
                'cumulative': None if is_excluded else acc['total'],
                'partial': monday == current_monday,
                'groups': [
                    {
                        'key': g,
                        'count': bucket.get(g, 0),
                        'cumulative': None if is_excluded else acc[g],
                    }
                    for g in group_keys
                ],
            })

        comparison_series = [s for s, d in zip(series, data) if d.role == 'comparison']
        average = None
        if comparison_series and not is_excluded:
            average = {
                'count': _mean(s['count'] for s in comparison_series),
                'cumulative': _mean(s['cumulative'] for s in comparison_series),
                'groups': [
                    {
                        'key': g,
                        'count': _mean(s['groups'][i]['count'] for s in comparison_series),
                        'cumulative': _mean(s['groups'][i]['cumulative'] for s in comparison_series),
                    }
                    for i, g in enumerate(group_keys)
                ],
            }

        focus_series = series[0]
        if mode == MODE_RELATIVE:
            label = f"Wk {key}"
        else:
            label = focus_series['iso_week'] or next(
                (s['iso_week'] for s in series if s['iso_week']), key
            )
        rows.append({
            'key': key,
            'label': label,
            'excluded': is_excluded,
            'partial': focus_series['partial'],
            'series': series,
            'average': average,
            'diff_percent': _percent_diff(
                focus_series['cumulative'], average['cumulative'] if average else None
            ),
        })

    # Summary: latest included week where the focus event has data, including
    # the current in-progress week (flagged via `partial`, since the comparison
    # events' numbers for that week are full weeks).
    summary_row = next(
        (
            r for r in reversed(rows)
            if not r['excluded'] and r['series'][0]['cumulative'] is not None
        ),
        None,
    )
    summary = {
        'week_key': summary_row['key'] if summary_row else None,
        'week_label': summary_row['label'] if summary_row else None,
        'partial': summary_row['partial'] if summary_row else False,
        'focus_cumulative': summary_row['series'][0]['cumulative'] if summary_row else None,
        'average_cumulative': (
            summary_row['average']['cumulative']
            if summary_row and summary_row['average'] else None
        ),
        'diff_percent': summary_row['diff_percent'] if summary_row else None,
    }

    return {
        'mode': mode,
        'group_by': group_by,
        'participation_classes': participation_classes,
        'focus_event_id': focus.id,
        'events': [
            {
                'id': d.event.id,
                'name': d.event.name,
                'role': d.role,
                'start_date': d.event.start_date,
                'applications_open_at': d.window.open_at,
                'applications_close_at': d.window.close_at,
                'open_inferred': d.window.open_inferred,
                'close_inferred': d.window.close_inferred,
            }
            for d in data
        ],
        'groups': [{'key': g, 'label': str(labels[g])} for g in group_keys],
        'rows': rows,
        'summary': summary,
    }


def weekly_stats_to_csv(stats: dict) -> str:
    """
    Raw weekly counts, one row per week x event x participation class.

    Deliberately minimal so spreadsheet users can do their own maths: no running
    totals, averages or diffs, and no "All" rows (summing the classes gives the
    total without double counting). Excluded weeks, future weeks and weeks an
    event doesn't have (ISO week 53) are left out.
    """
    names = {e['id']: e['name'] for e in stats['events']}
    group_labels = {g['key']: g['label'] for g in stats['groups']}

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(['week', 'event', 'participation_class', 'count'])

    for row in stats['rows']:
        if row['excluded']:
            continue
        for s in row['series']:
            if s['count'] is None:
                continue
            prefix = [s['iso_week'], names[s['event_id']]]
            if s['groups']:
                for g in s['groups']:
                    writer.writerow(prefix + [group_labels[g['key']], g['count']])
            else:  # requested without group_by: totals only
                writer.writerow(prefix + ['All', s['count']])
    return out.getvalue()
