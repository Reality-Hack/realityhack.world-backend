from datetime import datetime, timezone as dt_timezone

from infrastructure import factories, models
from infrastructure.services import application_stats as stats
from infrastructure.tests import EventTestCase

UTC = dt_timezone.utc


def dt(*args):
    return datetime(*args, 12, 0, tzinfo=UTC) if len(args) == 3 else datetime(*args, tzinfo=UTC)


def make_apps(event, when, n=1, participation_class='P'):
    for _ in range(n):
        app = factories.ApplicationFactory(
            event=event, participation_class=participation_class,
            resume=factories.UploadedFileFactory(),
        )
        models.Application.objects.all_events().filter(pk=app.pk).update(submitted_at=when)


def row(result, key):
    return next(r for r in result['rows'] if r['key'] == key)


class WeeklyStatsFixture(EventTestCase):
    """
    Three events with application windows opening on the Wednesday of ISO week 45.

    focus (2026):  W45 -> 2 (+1 the day before open), W46 -> 1, W47 -> 1 (in progress)
    c1    (2025):  W45 -> 1, W46 -> 3, W47 -> 2, plus 1 after close
    c2    (2024):  W45 -> 3, W46 -> 1
    """
    now = dt(2025, 11, 20)  # Thursday of 2025-W47

    def setUp(self):
        super().setUp()
        self.focus = factories.EventFactory(
            name='RH 2026', start_date=dt(2026, 1, 22), end_date=dt(2026, 1, 26),
            applications_open_at=dt(2025, 11, 5, 9, 0), applications_close_at=dt(2026, 1, 10),
        )
        self.c1 = factories.EventFactory(
            name='RH 2025', start_date=dt(2025, 1, 23), end_date=dt(2025, 1, 27),
            applications_open_at=dt(2024, 11, 6, 9, 0), applications_close_at=dt(2025, 1, 11),
        )
        self.c2 = factories.EventFactory(
            name='RH 2024', start_date=dt(2024, 1, 25), end_date=dt(2024, 1, 29),
            applications_open_at=dt(2023, 11, 8, 9, 0), applications_close_at=dt(2024, 1, 12),
        )
        make_apps(self.focus, dt(2025, 11, 4))  # before open
        make_apps(self.focus, dt(2025, 11, 5), 1)
        make_apps(self.focus, dt(2025, 11, 5), 1, participation_class='M')
        make_apps(self.focus, dt(2025, 11, 12))
        make_apps(self.focus, dt(2025, 11, 18))
        make_apps(self.c1, dt(2024, 11, 6))
        make_apps(self.c1, dt(2024, 11, 13), 3)
        make_apps(self.c1, dt(2024, 11, 20), 2)
        make_apps(self.c1, dt(2025, 1, 15))  # after close
        make_apps(self.c2, dt(2023, 11, 8), 3)
        make_apps(self.c2, dt(2023, 11, 15))

    def build(self, **kwargs):
        kwargs.setdefault('now', self.now)
        return stats.build_weekly_stats(self.focus, [self.c1, self.c2], **kwargs)


class RelativeModeTests(WeeklyStatsFixture):
    def test_weekly_counts_running_totals_and_average(self):
        result = self.build(mode='relative')
        self.assertEqual([r['key'] for r in result['rows']], [str(n) for n in range(1, 11)])

        r1 = row(result, '1')
        self.assertEqual(r1['label'], 'Wk 1')
        self.assertEqual([s['count'] for s in r1['series']], [2, 1, 3])
        self.assertEqual(r1['series'][0]['iso_week'], '2025-W45')
        self.assertEqual(r1['series'][1]['iso_week'], '2024-W45')
        self.assertEqual(r1['average'], {'count': 2.0, 'cumulative': 2.0, 'groups': []})
        self.assertEqual(r1['diff_percent'], 0.0)

        r2 = row(result, '2')
        self.assertEqual([s['cumulative'] for s in r2['series']], [3, 4, 4])
        self.assertEqual(r2['diff_percent'], -25.0)

        r3 = row(result, '3')
        self.assertTrue(r3['partial'])
        self.assertEqual([s['cumulative'] for s in r3['series']], [4, 6, 4])

        r4 = row(result, '4')
        self.assertIsNone(r4['series'][0]['count'])  # future week for the focus event
        self.assertEqual(r4['series'][1]['cumulative'], 6)

    def test_applications_outside_window_are_excluded(self):
        result = self.build(mode='relative')
        self.assertEqual(row(result, '10')['series'][1]['cumulative'], 6)

    def test_summary_includes_in_progress_week(self):
        summary = self.build(mode='relative')['summary']
        self.assertEqual(summary, {
            'week_key': '3', 'week_label': 'Wk 3', 'partial': True,
            'focus_cumulative': 4, 'average_cumulative': 5.0, 'diff_percent': -20.0,
        })

    def test_summary_skips_excluded_current_week(self):
        summary = self.build(mode='relative', exclude_weeks=['3'])['summary']
        self.assertEqual(summary['week_key'], '2')
        self.assertFalse(summary['partial'])
        self.assertEqual(summary['diff_percent'], -25.0)

    def test_excluded_weeks_drop_out_of_totals_and_average(self):
        result = self.build(mode='relative', exclude_weeks=['2'])
        r2 = row(result, '2')
        self.assertTrue(r2['excluded'])
        self.assertEqual([s['count'] for s in r2['series']], [1, 3, 1])  # raw counts kept
        self.assertEqual([s['cumulative'] for s in r2['series']], [None, None, None])
        self.assertIsNone(r2['average'])

        r3 = row(result, '3')
        self.assertEqual([s['cumulative'] for s in r3['series']], [3, 3, 3])
        self.assertEqual(r3['diff_percent'], 0.0)
        self.assertEqual(result['summary']['week_key'], '3')
        self.assertEqual(result['summary']['diff_percent'], 0.0)

    def test_group_by_participation_class(self):
        result = self.build(mode='relative', group_by='participation_class')
        self.assertEqual([g['key'] for g in result['groups']], ['P', 'M'])
        focus_groups = row(result, '1')['series'][0]['groups']
        self.assertEqual(focus_groups, [
            {'key': 'P', 'count': 1, 'cumulative': 1},
            {'key': 'M', 'count': 1, 'cumulative': 1},
        ])
        avg_groups = row(result, '1')['average']['groups']
        self.assertEqual(avg_groups[0], {'key': 'P', 'count': 2.0, 'cumulative': 2.0})

    def test_csv_omits_future_weeks(self):
        lines = stats.weekly_stats_to_csv(self.build(mode='relative')).splitlines()
        self.assertIn('2025-W47,RH 2026,All,1', lines)  # in-progress week is kept
        self.assertFalse(any(line.startswith('2025-W48,RH 2026') for line in lines))
        self.assertIn('2024-W48,RH 2025,All,0', lines)

    def test_participation_class_filter(self):
        result = self.build(mode='relative', participation_classes=['M'])
        self.assertEqual(row(result, '1')['series'][0]['count'], 1)
        self.assertEqual(row(result, '1')['series'][1]['count'], 0)


class CalendarModeTests(WeeklyStatsFixture):
    def test_aligns_by_iso_week_relative_to_event_year(self):
        result = self.build(mode='calendar')
        keys = [r['key'] for r in result['rows']]
        self.assertEqual(keys[0], '-1:45')
        self.assertEqual(keys[-1], '0:3')  # c1's after-close application in 2025-W03
        self.assertIn('-1:52', keys)
        self.assertIn('0:1', keys)

        first = row(result, '-1:45')
        self.assertEqual(first['label'], '2025-W45')
        # Calendar mode counts the focus application submitted before open.
        self.assertEqual([s['count'] for s in first['series']], [3, 1, 3])
        self.assertEqual(
            [s['iso_week'] for s in first['series']], ['2025-W45', '2024-W45', '2023-W45']
        )
        self.assertEqual(row(result, '0:3')['series'][1]['cumulative'], 7)
        self.assertIsNone(row(result, '0:1')['series'][0]['count'])

    def test_week_53_missing_in_comparison_year(self):
        # 2020 has an ISO week 53, 2021 does not.
        focus = factories.EventFactory(
            start_date=dt(2021, 1, 21), end_date=dt(2021, 1, 25),
            applications_open_at=dt(2020, 12, 28), applications_close_at=dt(2021, 1, 10),
        )
        other = factories.EventFactory(
            start_date=dt(2022, 1, 20), end_date=dt(2022, 1, 24),
            applications_open_at=dt(2021, 12, 27), applications_close_at=dt(2022, 1, 9),
        )
        make_apps(focus, dt(2020, 12, 29), 2)
        make_apps(other, dt(2021, 12, 28))
        result = stats.build_weekly_stats(focus, [other], mode='calendar', now=dt(2022, 6, 1))

        self.assertEqual([r['key'] for r in result['rows']], ['-1:52', '-1:53', '0:1'])
        w53 = row(result, '-1:53')
        self.assertEqual(w53['label'], '2020-W53')
        self.assertEqual(w53['series'][0]['count'], 2)
        self.assertIsNone(w53['series'][1]['iso_week'])
        self.assertIsNone(w53['series'][1]['count'])
        self.assertIsNone(w53['average']['count'])


class WindowInferenceTests(EventTestCase):
    def test_infers_open_from_first_application_and_close_from_event_start(self):
        event = factories.EventFactory(start_date=dt(2025, 1, 23), end_date=dt(2025, 1, 27))
        make_apps(event, dt(2024, 11, 13, 15, 30))
        result = stats.build_weekly_stats(event, [], mode='relative', now=dt(2025, 6, 1))
        meta = result['events'][0]
        self.assertTrue(meta['open_inferred'])
        self.assertTrue(meta['close_inferred'])
        self.assertEqual(meta['applications_open_at'], dt(2024, 11, 13, 15, 30))
        self.assertEqual(meta['applications_close_at'], dt(2025, 1, 23))
        self.assertEqual(row(result, '1')['series'][0]['count'], 1)
        self.assertIsNone(row(result, '1')['average'])

    def test_inferred_window_ignores_participation_class_filter(self):
        event = factories.EventFactory(start_date=dt(2025, 1, 23), end_date=dt(2025, 1, 27))
        make_apps(event, dt(2024, 11, 6), participation_class='M')
        make_apps(event, dt(2024, 11, 13), participation_class='P')
        result = stats.build_weekly_stats(
            event, [], mode='relative', participation_classes=['P'], now=dt(2025, 6, 1),
        )
        self.assertEqual(result['events'][0]['applications_open_at'], dt(2024, 11, 6))
        self.assertEqual(row(result, '1')['series'][0]['count'], 0)
        self.assertEqual(row(result, '2')['series'][0]['count'], 1)


class WeeklyStatsApiTests(WeeklyStatsFixture):
    url = '/application-stats/weekly/'

    def test_returns_stats(self):
        response = self.client.get(self.url, {
            'event': str(self.focus.id),
            'compare': f'{self.c1.id},{self.c2.id}',
            'mode': 'relative',
        })
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual([e['role'] for e in body['events']], ['focus', 'comparison', 'comparison'])
        self.assertEqual(body['rows'][0]['average']['cumulative'], 2.0)

    def test_csv_export(self):
        response = self.client.get(self.url, {
            'event': str(self.focus.id), 'compare': str(self.c1.id), 'mode': 'relative',
            'group_by': 'participation_class', 'exclude_weeks': '2', 'export': 'csv',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/csv')
        lines = response.content.decode().splitlines()
        self.assertEqual(lines[0], 'week,event,participation_class,count')
        self.assertIn('2025-W45,RH 2026,Participant,1', lines)
        self.assertIn('2025-W45,RH 2026,Mentor,1', lines)
        self.assertIn('2024-W45,RH 2025,Participant,1', lines)
        # Week 2 is excluded; "All" and average rows are omitted.
        self.assertFalse(any(line.startswith(('2025-W46,', '2024-W46,')) for line in lines))
        self.assertNotIn('All', response.content.decode())
        self.assertNotIn('average', response.content.decode().lower())

    def test_csv_export_without_breakdown(self):
        response = self.client.get(self.url, {
            'event': str(self.focus.id), 'mode': 'relative', 'export': 'csv',
        })
        self.assertIn('2025-W45,RH 2026,All,2', response.content.decode().splitlines())

    def test_validation_errors(self):
        self.assertEqual(self.client.get(self.url).status_code, 400)
        bad = self.client.get(self.url, {'event': str(self.focus.id), 'mode': 'nope'})
        self.assertEqual(bad.status_code, 400)
        self.assertIn('mode', bad.json())
        missing = self.client.get(self.url, {
            'event': str(self.focus.id), 'compare': '00000000-0000-0000-0000-000000000000',
        })
        self.assertEqual(missing.status_code, 400)
        self.assertIn('compare', missing.json())
