"""Performance contract for closure-impact batch statistics.

Skipped by default because it builds a 1500-route workload.  Run it explicitly
with RUN_PERF=1, or via ``python -m unittest tests.test_impact_performance``.
The budget mirrors the operational requirement: P95 at or below 350 ms and a
resident peak below 80 MiB for a 1500-route batch.
"""
import os
import random
import resource
import statistics
import tempfile
import time
import unittest
from pathlib import Path

from service.application import Application
from service.domain import workflow

ROUTES = 1500
PLOTS = 30
P95_BUDGET_MS = 350.0
MEMORY_BUDGET_MIB = 80.0
RUNS = 9


@unittest.skipUnless(
    os.environ.get('RUN_PERF') == '1',
    'set RUN_PERF=1 to run the performance contract')
class ClosureImpactPerformanceTests(unittest.TestCase):
    def setUp(self):
        random.seed(5)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'perf.sqlite3',
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        plots = [f'plot-{index}' for index in range(PLOTS)]
        entries = []
        for index, plot in enumerate(plots):
            origin_x, origin_y = random.randint(-40, 40), random.randint(-40, 40)
            entries.append({
                'id': f'zone-{index}', 'plot': plot, 'order': f'order-{index}', 'mode': 'closed',
                'polygon': [[origin_x, origin_y], [origin_x + 30, origin_y],
                            [origin_x + 30, origin_y + 30], [origin_x, origin_y + 30]],
            })
        self.app.dispatch('stage-plot-survey', {
            'packet': 'base', 'source': 'perf', 'entries': entries})
        self.app.dispatch('publish-plot-map', {'packet': 'base', 'expected_version': 0})
        self.routes = []
        for index in range(ROUTES):
            plot = plots[index % PLOTS]
            waypoint_count = random.randint(2, 8)
            route = [[random.randint(-50, 80), random.randint(-50, 80)]
                     for _ in range(waypoint_count)]
            for position in range(1, len(route)):
                while route[position] == route[position - 1]:
                    route[position] = [random.randint(-50, 80), random.randint(-50, 80)]
            self.routes.append({'ref': f'route-{index:04d}', 'plot': plot, 'route': route})

    def test_1500_route_batch_meets_latency_and_memory_budgets(self):
        self.app.dispatch('collect-closure-impact', {'batch': 'warm-up', 'routes': self.routes})
        timings = []
        baseline = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        for run in range(RUNS):
            start = time.perf_counter()
            self.app.dispatch('collect-closure-impact',
                              {'batch': f'run-{run}', 'routes': self.routes})
            timings.append((time.perf_counter() - start) * 1000.0)
        ordered = sorted(timings)
        p95_index = round(0.95 * (len(ordered) - 1))
        p95 = ordered[p95_index]
        peak_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
        print(f'\n1500 routes: median={statistics.median(timings):.1f}ms '
              f'p95={p95:.1f}ms peak_rss={peak_mib:.1f}MiB baseline={baseline / 1024:.1f}MiB')
        self.assertLessEqual(p95, P95_BUDGET_MS)
        self.assertLessEqual(peak_mib, MEMORY_BUDGET_MIB)


if __name__ == '__main__':
    unittest.main()
