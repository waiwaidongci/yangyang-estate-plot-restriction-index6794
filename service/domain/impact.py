"""Closure-impact mileage statistics for surveyed cemetery routes.

Mileage is measured along each route as a one-dimensional polyline.  Every
blocking polygon contributes the arc-length intervals it actually covers, and
intervals are merged before a length is summed, so adding collinear vertices
never changes the totals and overlapping closures never count the same stretch
twice.  Persisted lengths use whole millimetres, which keeps the two mileage
totals readable and exactly additive regardless of JSON float rendering.
"""
from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import decisions, journal, semantics, withdrawals

MAX_ROUTES = 1500
MERGE_EPS = 1e-9

# Patrol brackets keyed on obstructed millimetres: (upper bound, tier name).
PATROL_BRACKETS = ((0, 'no_patrol'), (50_000, 'tier_1'), (200_000, 'tier_2'))
PATROL_TOP = 'tier_3'

DISPOSITIONS = {
    semantics.CONFIRMED: 'pass_clear',
    'route_intersects_work_bounds': 'reroute_required',
    'evidence_withheld': 'hold_evidence',
    'survey_review_required': 'survey_review',
    'topology_review_required': 'topology_review',
    'plot_unpublished': 'plot_unpublished',
}


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS closure_impact_batch(
        batch_id TEXT PRIMARY KEY, query_digest TEXT NOT NULL, route_count INTEGER NOT NULL,
        version INTEGER NOT NULL, incident_sequence INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS closure_impact_route(
        batch_id TEXT NOT NULL REFERENCES closure_impact_batch(batch_id),
        ordinal INTEGER NOT NULL, route_ref TEXT NOT NULL, plot TEXT NOT NULL,
        query TEXT NOT NULL, total_mm INTEGER NOT NULL, obstructed_mm INTEGER NOT NULL,
        passable_mm INTEGER NOT NULL, disposition TEXT NOT NULL, patrol_tier TEXT NOT NULL,
        outcome TEXT NOT NULL, attribution_count INTEGER NOT NULL,
        PRIMARY KEY(batch_id,ordinal)
    ) WITHOUT ROWID''')
    db.execute(
        'CREATE UNIQUE INDEX IF NOT EXISTS closure_route_ref '
        'ON closure_impact_route(batch_id,route_ref)')
    db.execute('''CREATE TABLE IF NOT EXISTS closure_impact_attribution(
        batch_id TEXT NOT NULL, ordinal INTEGER NOT NULL, record TEXT NOT NULL,
        source_packet TEXT NOT NULL, first_version INTEGER NOT NULL, mode TEXT NOT NULL,
        plot TEXT NOT NULL, work_order TEXT NOT NULL, length_mm INTEGER NOT NULL,
        PRIMARY KEY(batch_id,ordinal,record),
        FOREIGN KEY(batch_id,ordinal) REFERENCES closure_impact_route(batch_id,ordinal)
    ) WITHOUT ROWID''')


# --------------------------------------------------------------------------- #
# Geometry: clip a polyline against a polygon in arc-length parameter space.
# --------------------------------------------------------------------------- #

def _cross(u, v):
    return u[0] * v[1] - u[1] * v[0]


def _segment_intervals(ring, edges, a, b):
    """Return the covered [0,1] parameter intervals of segment a->b inside ring."""
    direction = (b[0] - a[0], b[1] - a[1])
    cuts = [0.0, 1.0]
    for c, d in edges:
        edge = (d[0] - c[0], d[1] - c[1])
        denominator = _cross(direction, edge)
        if denominator != 0:
            # Textbook intersection: A+t(B-A)=C+u(D-C), t=cross(C-A,D-C)/cross(B-A,D-C).
            t = _cross((c[0] - a[0], c[1] - a[1]), edge) / denominator
            u = _cross((c[0] - a[0], c[1] - a[1]), direction) / denominator
            if 0.0 < t < 1.0 and 0.0 <= u <= 1.0:
                cuts.append(t)
        # A polygon vertex on the route is an interval boundary, including
        # entries/exits where the adjacent edge stays wholly on one side.
        if semantics.on(a, b, c):
            cuts.append(0.0 if c == a else 1.0 if c == b else _project(a, b, c))
        if semantics.on(a, b, d):
            cuts.append(0.0 if d == a else 1.0 if d == b else _project(a, b, d))
        # A boundary edge fully containing the route segment is covered in full.
        if denominator == 0 and semantics.on(c, d, a) and semantics.on(c, d, b):
            return [(0.0, 1.0)]
    cuts = sorted({0.0 if cut <= MERGE_EPS else 1.0 if cut >= 1.0 - MERGE_EPS else cut
                   for cut in cuts if -MERGE_EPS <= cut <= 1.0 + MERGE_EPS})
    intervals = []
    for left, right in zip(cuts, cuts[1:]):
        if right - left <= MERGE_EPS:
            continue
        midpoint = (a[0] + direction[0] * (left + right) / 2,
                    a[1] + direction[1] * (left + right) / 2)
        if semantics.contains(ring, midpoint) >= 0:
            intervals.append((left, right))
    return intervals


def _project(a, b, point):
    dx, dy = b[0] - a[0], b[1] - a[1]
    return ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / (dx * dx + dy * dy)


def _merge(intervals):
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [list(ordered[0])]
    for left, right in ordered[1:]:
        if left <= merged[-1][1] + MERGE_EPS:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return [(left, right) for left, right in merged]


def route_lengths(route):
    """Cumulative arc length at every waypoint; entry zero is the start."""
    totals = [0.0]
    for a, b in zip(route, route[1:]):
        totals.append(totals[-1] + ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5)
    return totals


def polygon_arc_intervals(ring, segment_indexes, route, lengths):
    """Arc-length stretches of the route covered by one blocking polygon."""
    edges = semantics.sides(ring)
    covered = []
    for index in segment_indexes:
        a, b = route[index - 1], route[index]
        base = lengths[index - 1]
        span = lengths[index] - base
        for left, right in _segment_intervals(ring, edges, a, b):
            covered.append((base + left * span, base + right * span))
    return _merge(covered)


def union_millimetres(interval_sets, total_mm):
    merged = _merge([interval for group in interval_sets for interval in group])
    blocked = sum(right - left for left, right in merged)
    return min(round_mm(blocked), total_mm)


def round_mm(metres):
    return int(metres * 1000.0 + 0.5)


def patrol_tier(obstructed_mm):
    for ceiling, name in PATROL_BRACKETS:
        if obstructed_mm <= ceiling:
            return name
    return PATROL_TOP


# --------------------------------------------------------------------------- #
# Batch collection and read-back.
# --------------------------------------------------------------------------- #

def _route_entry(data, position):
    entry = data[position] if position < len(data) else None
    if not isinstance(entry, dict):
        raise ValueError(f'route at position {position + 1} must be an object')
    reference = entry.get('ref')
    if reference is not None:
        journal.identifier(reference, 'route ref')
    return entry, (reference if reference is not None else f'route-{position + 1}')


def collect(db, data):
    batch_id = journal.identifier(data.get('batch'), 'batch')
    routes = data.get('routes')
    if not isinstance(routes, list) or not 1 <= len(routes) <= MAX_ROUTES:
        raise ValueError(f'routes must contain 1–{MAX_ROUTES} entries')
    prepared_routes, references = [], []
    for position in range(len(routes)):
        entry, reference = _route_entry(routes, position)
        if reference in references:
            raise ValueError('duplicate route ref in batch')
        references.append(reference)
        prepared_routes.append((reference, semantics.query(entry)))
    digest = payload_hash([entry for entry, _ in prepared_routes])

    existing = db.execute(
        'SELECT * FROM closure_impact_batch WHERE batch_id=?', (batch_id,)).fetchone()
    if existing:
        if existing['query_digest'] != digest:
            raise ServiceError(409, 'impact_batch_reused',
                               'Batch identifier is bound to different routes')
        return _batch_summary(db, existing)

    version = journal.current(db)
    if version == 0:
        raise ServiceError(409, 'unpublished',
                           'Publish an evidence packet before collecting impact mileage')
    watermark = withdrawals.sequence(db)

    rows, attributions, dispositions, tiers = [], [], {}, {}
    for ordinal, (reference, prepared) in enumerate(prepared_routes, 1):
        result = decisions.evaluate_live(db, prepared, version)
        lengths = route_lengths(prepared['route'])
        total_mm = round_mm(lengths[-1])
        interval_sets, per_record = [], []
        for match in result['matches']:
            affected = match['affected_segments']
            if not affected:
                continue
            intervals = polygon_arc_intervals(
                match['polygon'], affected, prepared['route'], lengths)
            interval_sets.append(intervals)
            length_mm = min(round_mm(sum(right - left for left, right in intervals)), total_mm)
            per_record.append((match, length_mm))
        obstructed_mm = union_millimetres(interval_sets, total_mm)
        passable_mm = total_mm - obstructed_mm
        disposition = DISPOSITIONS[result['outcome']]
        tier = patrol_tier(obstructed_mm)
        dispositions[disposition] = dispositions.get(disposition, 0) + 1
        tiers[tier] = tiers.get(tier, 0) + 1
        rows.append((batch_id, ordinal, reference, prepared['plot'], encode(prepared),
                     total_mm, obstructed_mm, passable_mm, disposition, tier,
                     result['outcome'], len(per_record)))
        for match, length_mm in per_record:
            attributions.append((batch_id, ordinal, match['id'], match['source_packet'],
                                 match['first_version'], match['mode'], match['plot'],
                                 match['order'], length_mm))

    db.execute('''INSERT INTO closure_impact_batch
        (batch_id,query_digest,route_count,version,incident_sequence) VALUES(?,?,?,?,?)''',
               (batch_id, digest, len(rows), version, watermark))
    db.executemany(
        '''INSERT INTO closure_impact_route
        (batch_id,ordinal,route_ref,plot,query,total_mm,obstructed_mm,passable_mm,
         disposition,patrol_tier,outcome,attribution_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
        rows)
    db.executemany('''INSERT INTO closure_impact_attribution
        (batch_id,ordinal,record,source_packet,first_version,mode,plot,work_order,length_mm)
        VALUES(?,?,?,?,?,?,?,?,?)''', attributions)
    return _batch_summary(db, db.execute('SELECT * FROM closure_impact_batch WHERE batch_id=?',
                                         (batch_id,)).fetchone())


def _stale(db, row):
    if journal.current(db) != row['version']:
        return True, ['publication_changed']
    if withdrawals.sequence(db) != row['incident_sequence']:
        return True, ['incident_changed']
    return False, []


def _route_payload(row, stale, reasons):
    payload = {
        'ref': row['route_ref'], 'plot': row['plot'],
        'total_metres': _metres(row['total_mm']), 'total_mm': row['total_mm'],
        'obstructed_metres': _metres(row['obstructed_mm']), 'obstructed_mm': row['obstructed_mm'],
        'passable_metres': _metres(row['passable_mm']), 'passable_mm': row['passable_mm'],
        'disposition': row['disposition'], 'patrol_tier': row['patrol_tier'],
        'attribution_count': row['attribution_count'], 'stale': stale, 'stale_reasons': reasons,
    }
    return payload


def _metres(millimetres):
    return round(millimetres / 1000.0, 3)


def _load_batch(db, batch_id):
    row = db.execute(
        'SELECT * FROM closure_impact_batch WHERE batch_id=?', (batch_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'impact_batch_unknown',
                           'The requested closure impact batch is missing')
    return row


def read_batch(db, data):
    batch_id = journal.identifier(data.get('batch'), 'batch')
    row = _load_batch(db, batch_id)
    limit = journal.integer(data.get('limit', 50), 1, 100, 'limit')
    cursor = data.get('after')
    after = journal.identifier(cursor, 'after') if cursor is not None else ''
    records = db.execute('''SELECT * FROM closure_impact_route WHERE batch_id=? AND route_ref>?
        ORDER BY route_ref LIMIT ?''', (batch_id, after, limit + 1)).fetchall()
    stale, reasons = _stale(db, row)
    routes = []
    for item in records[:limit]:
        payload = _route_payload(item, stale, reasons)
        payload['attributions'] = [_attribution(entry) for entry in db.execute(
            '''SELECT record,source_packet,first_version,mode,plot,work_order,length_mm
            FROM closure_impact_attribution WHERE batch_id=? AND ordinal=? ORDER BY record''',
            (batch_id, item['ordinal']))]
        routes.append(payload)
    return {**_batch_head(row), 'stale': stale, 'stale_reasons': reasons, 'routes': routes,
            'next_after': records[limit - 1]['route_ref'] if len(records) > limit else None}


def read_route(db, data):
    batch_id = journal.identifier(data.get('batch'), 'batch')
    batch = _load_batch(db, batch_id)
    route_ref = journal.identifier(data.get('ref'), 'ref')
    row = db.execute('SELECT * FROM closure_impact_route WHERE batch_id=? AND route_ref=?',
                     (batch_id, route_ref)).fetchone()
    if row is None:
        raise ServiceError(404, 'impact_route_unknown', 'The requested route statistic is missing')
    payload = _route_payload(row, *_stale(db, batch))
    payload['attributions'] = [_attribution(entry) for entry in db.execute(
        '''SELECT record,source_packet,first_version,mode,plot,work_order,length_mm
        FROM closure_impact_attribution WHERE batch_id=? AND ordinal=? ORDER BY record''',
        (batch_id, row['ordinal']))]
    return {'batch': batch_id, **payload}


def list_batches(db, data):
    limit = journal.integer(data.get('limit', 25), 1, 100, 'limit')
    cursor = data.get('after')
    after = journal.identifier(cursor, 'after') if cursor is not None else ''
    rows = db.execute('''SELECT * FROM closure_impact_batch WHERE batch_id>?
        ORDER BY batch_id LIMIT ?''', (after, limit + 1)).fetchall()
    items = []
    for row in rows[:limit]:
        stale, reasons = _stale(db, row)
        items.append({**_batch_head(row), 'stale': stale, 'stale_reasons': reasons})
    next_after = rows[limit - 1]['batch_id'] if len(rows) > limit else None
    return {'batches': items, 'next_after': next_after}


def _attribution(row):
    return {'record': row['record'], 'source_packet': row['source_packet'],
            'first_version': row['first_version'], 'mode': row['mode'], 'plot': row['plot'],
            'work_order': row['work_order'], 'length_metres': _metres(row['length_mm']),
            'length_mm': row['length_mm']}


def _batch_head(row):
    return {'batch': row['batch_id'], 'route_count': row['route_count'],
            'version': row['version'], 'incident_sequence': row['incident_sequence']}


def _batch_summary(db, row):
    disposition_counts = dict(db.execute(
        'SELECT disposition,COUNT(*) FROM closure_impact_route '
        'WHERE batch_id=? GROUP BY disposition', (row['batch_id'],)))
    tier_counts = dict(db.execute(
        'SELECT patrol_tier,COUNT(*) FROM closure_impact_route '
        'WHERE batch_id=? GROUP BY patrol_tier', (row['batch_id'],)))
    stale, reasons = _stale(db, row)
    return {**_batch_head(row), 'disposition_counts': disposition_counts,
            'patrol_tier_counts': tier_counts, 'stale': stale, 'stale_reasons': reasons}
