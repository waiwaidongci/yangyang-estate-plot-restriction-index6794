import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import impact, semantics, workflow
from service.errors import ServiceError

SQUARE = [[1, 1], [30, 1], [30, 30], [1, 30]]
TRIANGLE = [[0, 0], [20, 0], [10, 20]]


class MileageGeometryTests(unittest.TestCase):
    def covered_metres(self, ring, route):
        lengths = impact.route_lengths(route)
        intervals = impact.polygon_arc_intervals(
            ring, list(range(1, len(route))), route, lengths)
        return sum(right - left for left, right in intervals)

    def test_horizontal_crossing_measures_interior_only(self):
        self.assertAlmostEqual(self.covered_metres(SQUARE, [[0, 10], [40, 10]]), 29.0)

    def test_fully_contained_route_counts_its_whole_length(self):
        route = [[5, 5], [25, 25]]
        self.assertAlmostEqual(self.covered_metres(SQUARE, route), math.dist(*route))

    def test_route_along_boundary_edge_is_fully_covered(self):
        self.assertAlmostEqual(self.covered_metres(SQUARE, [[1, 1], [30, 1]]), 29.0)

    def test_grazing_endpoint_touch_has_zero_covered_length(self):
        self.assertEqual(self.covered_metres(SQUARE, [[0, 1], [1, 1]]), 0.0)

    def test_route_outside_the_polygon_has_no_coverage(self):
        self.assertEqual(self.covered_metres(SQUARE, [[100, 100], [120, 120]]), 0.0)

    def test_extra_collinear_vertices_keep_mileage_identical(self):
        plain = [[0, 10], [40, 10]]
        split = [[0, 10], [10, 10], [20, 10], [30, 10], [40, 10]]
        self.assertEqual(impact.round_mm(self.covered_metres(SQUARE, plain)),
                         impact.round_mm(self.covered_metres(SQUARE, split)))
        self.assertEqual(impact.round_mm(impact.route_lengths(plain)[-1]),
                         impact.round_mm(impact.route_lengths(split)[-1]))

    def test_overlapping_polygons_are_unioned_not_summed(self):
        inner = [[10, 1], [20, 1], [20, 30], [10, 30]]
        route = [[0, 10], [40, 10]]
        lengths = impact.route_lengths(route)
        sets = [impact.polygon_arc_intervals(SQUARE, [1], route, lengths),
                impact.polygon_arc_intervals(inner, [1], route, lengths)]
        total = impact.round_mm(lengths[-1])
        # Naive sum would count 39 m; the shared stretch is counted once.
        self.assertEqual(impact.union_millimetres(sets, total), 29000)

    def test_triangle_geometry_matches_brute_force_sampling(self):
        a, b = (-5, 25), (25, -5)
        samples = 40000
        sampled = 0
        for index in range(samples + 1):
            t = index / samples
            point = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
            if semantics.contains(TRIANGLE, point) >= 0:
                sampled += 1
        expected = sampled / samples * math.dist(a, b)
        self.assertAlmostEqual(self.covered_metres(TRIANGLE, [list(a), list(b)]),
                               expected, delta=0.05)

    def test_patrol_tiers_follow_obstructed_millimetre_brackets(self):
        self.assertEqual(impact.patrol_tier(0), 'no_patrol')
        self.assertEqual(impact.patrol_tier(1), 'tier_1')
        self.assertEqual(impact.patrol_tier(50_000), 'tier_1')
        self.assertEqual(impact.patrol_tier(50_001), 'tier_2')
        self.assertEqual(impact.patrol_tier(200_000), 'tier_2')
        self.assertEqual(impact.patrol_tier(200_001), 'tier_3')


class ClosureImpactWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'impact.sqlite3',
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        packet = json.loads(Path('fixtures/cedar-plot-survey.json').read_text())
        self.app.dispatch('stage-plot-survey', packet)
        self.app.dispatch('publish-plot-map', {'packet': packet['packet'], 'expected_version': 0})

    def collect(self, batch='shift-1', routes=None):
        routes = routes or [
            {'ref': 'clear', 'plot': 'cedar-9', 'route': [[5, 10], [20, 10]]},
            {'ref': 'cross', 'plot': 'cedar-9', 'route': [[0, 10], [25, 10]]},
        ]
        return self.app.dispatch('collect-closure-impact', {'batch': batch, 'routes': routes})

    def test_mileage_totals_are_readable_and_exactly_additive(self):
        self.collect()
        route = self.app.dispatch('read-closure-impact-route',
                                  {'batch': 'shift-1', 'ref': 'cross'})[0]
        self.assertEqual(route['total_mm'], 25000)
        self.assertEqual(route['obstructed_mm'], 24000)
        self.assertEqual(route['passable_mm'], 1000)
        self.assertEqual(route['obstructed_mm'] + route['passable_mm'], route['total_mm'])
        self.assertEqual(route['total_metres'], 25.0)

    def test_batch_retry_is_idempotent_and_keeps_the_same_mileage(self):
        first, replayed_first = self.collect()
        second, replayed_second = self.collect()
        self.assertFalse(replayed_first)
        self.assertFalse(replayed_second)
        self.assertEqual(first, second)
        keyed_first, key_replay_one = self.collect()
        keyed_second, key_replay_two = self.collect()
        self.assertEqual(keyed_first, keyed_second)
        self.assertEqual((key_replay_one, key_replay_two), (False, False))

    def test_retry_with_an_idempotency_key_replays_without_a_new_record(self):
        payload = {'batch': 'keyed', 'routes': [
            {'ref': 'cross', 'plot': 'cedar-9', 'route': [[0, 10], [25, 10]]}]}
        first, replayed = self.app.dispatch('collect-closure-impact', payload, 'run-key')
        again, replayed_again = self.app.dispatch('collect-closure-impact', payload, 'run-key')
        self.assertFalse(replayed)
        self.assertTrue(replayed_again)
        self.assertEqual(first, again)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                'SELECT COUNT(*) FROM closure_impact_batch').fetchone()[0], 1)

    def test_batch_identifier_bound_to_other_routes_conflicts(self):
        self.collect()
        with self.assertRaises(ServiceError) as caught:
            self.collect(routes=[{'plot': 'cedar-9', 'route': [[0, 0], [1, 1]]}])
        self.assertEqual(caught.exception.code, 'impact_batch_reused')

    def test_grazing_route_is_a_conflict_with_zero_obstructed_mileage(self):
        packet = {'packet': 'sealed', 'source': 'closed area', 'entries': [
            {'id': 'zone', 'plot': 'edge-plot', 'polygon': SQUARE, 'mode': 'closed', 'order': 'o'}]}
        self.app.dispatch('stage-plot-survey', packet)
        self.app.dispatch('publish-plot-map', {'packet': 'sealed', 'expected_version': 1})
        self.app.dispatch('collect-closure-impact', {'batch': 'edge-case', 'routes': [
            {'ref': 'graze', 'plot': 'edge-plot', 'route': [[0, 1], [1, 1]]}]})
        route = self.app.dispatch('read-closure-impact-route',
                                  {'batch': 'edge-case', 'ref': 'graze'})[0]
        self.assertEqual(route['disposition'], 'reroute_required')
        self.assertEqual(route['obstructed_mm'], 0)
        self.assertEqual(route['patrol_tier'], 'no_patrol')

    def test_overlapping_closures_count_shared_road_once_but_keep_attributions(self):
        packet = {'packet': 'overlap', 'source': 'two zones', 'entries': [
            {'id': 'big', 'plot': 'dual', 'polygon': SQUARE, 'mode': 'closed', 'order': 'o1'},
            {'id': 'small', 'plot': 'dual',
             'polygon': [[10, 1], [20, 1], [20, 30], [10, 30]], 'mode': 'closed', 'order': 'o2'}]}
        self.app.dispatch('stage-plot-survey', packet)
        self.app.dispatch('publish-plot-map', {'packet': 'overlap', 'expected_version': 1})
        self.app.dispatch('collect-closure-impact', {'batch': 'dual-run', 'routes': [
            {'ref': 'road', 'plot': 'dual', 'route': [[0, 10], [40, 10]]}]})
        route = self.app.dispatch('read-closure-impact-route',
                                  {'batch': 'dual-run', 'ref': 'road'})[0]
        self.assertEqual(route['obstructed_mm'], 29000)
        self.assertEqual(route['passable_mm'], 11000)
        self.assertEqual(route['obstructed_mm'] + route['passable_mm'], route['total_mm'])
        self.assertEqual({item['record']: item['length_mm'] for item in route['attributions']},
                         {'big': 29000, 'small': 10000})

    def test_statistics_go_stale_after_incident_then_publication_change(self):
        self.collect()
        self.assertFalse(self.app.dispatch('read-closure-impact', {'batch': 'shift-1'})[0]['stale'])
        record = 'prepared-area'
        self.app.dispatch('flag-evidence', {'incident': 'hold', 'record': record,
                                            'cause': 'review', 'expected_incident_sequence': 0})
        after_incident = self.app.dispatch('read-closure-impact', {'batch': 'shift-1'})[0]
        self.assertTrue(after_incident['stale'])
        self.assertEqual(after_incident['stale_reasons'], ['incident_changed'])
        # Stored figures stay frozen even though the live evidence changed.
        frozen = self.app.dispatch('read-closure-impact-route',
                                   {'batch': 'shift-1', 'ref': 'cross'})[0]
        self.assertEqual(frozen['obstructed_mm'], 24000)

        correction = {'packet': 'corrected', 'source': 'amendment', 'entries': [
            {'id': 'sealed', 'plot': 'cedar-9',
             'polygon': [[1, 1], [25, 1], [25, 25], [1, 25]], 'mode': 'closed',
             'order': 'order 9', 'corrects': 'prepared-area'}]}
        self.app.dispatch('stage-plot-survey', correction)
        self.app.dispatch('publish-plot-map', {'packet': 'corrected', 'expected_version': 1})
        after_release = self.app.dispatch('read-closure-impact', {'batch': 'shift-1'})[0]
        self.assertIn('publication_changed', after_release['stale_reasons'])

    def test_hard_withdrawal_maps_to_hold_disposition(self):
        packet = {'packet': 'hold-pkg', 'source': 'zone', 'entries': [
            {'id': 'zone', 'plot': 'held-plot', 'polygon': SQUARE, 'mode': 'closed', 'order': 'o'}]}
        self.app.dispatch('stage-plot-survey', packet)
        self.app.dispatch('publish-plot-map', {'packet': 'hold-pkg', 'expected_version': 1})
        self.app.dispatch('flag-evidence', {
            'incident': 'hold', 'record': 'zone',
            'cause': 'under review', 'expected_incident_sequence': 0})
        self.app.dispatch('collect-closure-impact', {'batch': 'held-run', 'routes': [
            {'ref': 'road', 'plot': 'held-plot', 'route': [[0, 10], [40, 10]]}]})
        route = self.app.dispatch('read-closure-impact-route',
                                  {'batch': 'held-run', 'ref': 'road'})[0]
        self.assertEqual(route['disposition'], 'hold_evidence')
        self.assertEqual(route['attribution_count'], 0)

    def test_read_back_paginates_and_lists_batches(self):
        self.collect()
        page = self.app.dispatch('read-closure-impact',
                                 {'batch': 'shift-1', 'limit': 1})[0]
        self.assertEqual(len(page['routes']), 1)
        self.assertIsNotNone(page['next_after'])
        tail = self.app.dispatch('read-closure-impact',
                                 {'batch': 'shift-1', 'limit': 1, 'after': page['next_after']})[0]
        self.assertEqual([route['ref'] for route in page['routes'] + tail['routes']],
                         ['clear', 'cross'])
        batches = self.app.dispatch('list-closure-impact-batches', {})[0]
        self.assertEqual([item['batch'] for item in batches['batches']], ['shift-1'])

    def test_unknown_batch_and_route_return_structured_missing_errors(self):
        with self.assertRaises(ServiceError) as missing_batch:
            self.app.dispatch('read-closure-impact', {'batch': 'never'})
        self.assertEqual(missing_batch.exception.code, 'impact_batch_unknown')
        self.collect()
        with self.assertRaises(ServiceError) as missing_route:
            self.app.dispatch('read-closure-impact-route',
                              {'batch': 'shift-1', 'ref': 'absent'})
        self.assertEqual(missing_route.exception.code, 'impact_route_unknown')

    def test_collecting_before_publication_is_rejected(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        fresh = Application(Path(directory.name) / 'fresh.sqlite3',
                            workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        with self.assertRaises(ServiceError) as caught:
            fresh.dispatch('collect-closure-impact', {'batch': 'early', 'routes': [
                {'plot': 'cedar-9', 'route': [[0, 0], [1, 1]]}]})
        self.assertEqual(caught.exception.code, 'unpublished')

    def test_batch_size_is_bounded(self):
        routes = [{'plot': 'cedar-9', 'route': [[0, 0], [1, 1]]}] * (impact.MAX_ROUTES + 1)
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('collect-closure-impact', {'batch': 'too-large', 'routes': routes})
        self.assertEqual(caught.exception.status, 422)

    def test_duplicate_route_refs_within_a_batch_are_rejected(self):
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('collect-closure-impact', {'batch': 'dup', 'routes': [
                {'ref': 'same', 'plot': 'cedar-9', 'route': [[0, 0], [1, 1]]},
                {'ref': 'same', 'plot': 'cedar-9', 'route': [[2, 2], [3, 3]]}]})
        self.assertEqual(caught.exception.status, 422)


if __name__ == '__main__':
    unittest.main()
