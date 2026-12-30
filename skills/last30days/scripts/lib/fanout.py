"""Parallel sub-runs: one per entity (--competitors) or one per period (--timeline).

The orchestrator accepts a `main_runner()` for the topic and a
`competitor_runner(entity)` for each peer. It parallelizes their execution
via a `ThreadPoolExecutor` and collects per-entity Reports. Per-entity
failures are logged and dropped; the run survives as long as the main topic
plus at least one competitor succeed.

This module owns no business logic about pipeline arguments — the caller
(scripts/last30days.py main) builds the closures with the appropriate
config, depth, and overrides for each entity.

Timeline mode: one search over a long window spends the same result budget as
a 30-day one, so a year comes back with about one item per source per month.
``--timeline=N`` splits the window into N periods, runs the normal pipeline
once per period, and merges the results into one ordinary Report, so saving,
rendering, storing and follow-ups need no second report shape. The per-period
coverage lives in ``report.artifacts["timeline"]``.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import date, timedelta
from itertools import zip_longest
from typing import Any, Callable

from . import fetch_memo, fusion, health, http, log, reddit_envelope, schema, x_envelope, youtube_yt

MAX_PARALLEL_SUBRUNS = 6


def _log(msg: str) -> None:
    log.source_log("Fanout", msg, tty_only=False)


def run_competitor_fanout(
    *,
    main_topic: str,
    main_runner: Callable[[], schema.Report],
    competitors: list[str],
    competitor_runner: Callable[[str], schema.Report],
) -> list[tuple[str, schema.Report]]:
    """Run main + competitor pipelines in parallel; return surviving reports.

    Args:
        main_topic: Display label for the user's primary topic.
        main_runner: Zero-arg callable returning the main topic's Report.
        competitors: Ordered list of competitor entity names.
        competitor_runner: Callable(entity_name) -> Report for each peer.

    Returns:
        Ordered list of (entity_name, Report) tuples for runs that succeeded.
        Empty list if every run raised; the caller decides how to surface
        partial-failure modes.

        ``main_topic`` is NOT guaranteed to be present: a main run that raised
        is dropped like any other. Since the render treats element 0 as the
        comparison's subject, a caller must verify ``main_topic`` survived
        before using the list, or it will silently head the report with a
        competitor.
    """
    if not competitors:
        report = main_runner()
        return [(main_topic, report)]

    youtube_yt.reset_search_cache()

    workers = min(len(competitors) + 1, MAX_PARALLEL_SUBRUNS)

    def _run_one(label: str, fn: Callable[[], schema.Report]) -> tuple[str, schema.Report | None, Exception | None]:
        try:
            return label, fn(), None
        except Exception as exc:
            return label, None, exc

    submissions: list[tuple[str, Callable[[], schema.Report]]] = [
        (main_topic, main_runner),
    ]
    for entity in competitors:
        submissions.append((entity, lambda e=entity: competitor_runner(e)))

    with fetch_memo.run_scope(), ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            http.submit_with_context(executor, _run_one, label, fn): label
            for label, fn in submissions
        }
        results: dict[str, schema.Report] = {}
        for future in as_completed(futures):
            label, report, exc = future.result()
            if exc is not None:
                _log(f"Sub-run failed for {label!r}: {type(exc).__name__}: {exc}")
                continue
            assert report is not None
            results[label] = report

    return [(label, results[label]) for label, _ in submissions if label in results]


TIMELINE_ARTIFACT = "timeline"
MIN_PERIODS = 2
MAX_PERIODS = MAX_PARALLEL_SUBRUNS
MIN_PERIOD_DAYS = 7
TIMELINE_DEFAULT_DAYS = 365

Window = tuple[str, str]
_NOT_DEGRADED = {health.OK, schema.NO_RESULTS, schema.SKIPPED_UNCONFIGURED}


def period_label(window: Window) -> str:
    return f"{window[0]} to {window[1]}"


def split_window(from_date: str, to_date: str, periods: int) -> list[Window]:
    """``periods`` back-to-back windows, oldest first, sharing no day."""
    start, end = date.fromisoformat(from_date), date.fromisoformat(to_date)
    total = (end - start).days + 1
    if not MIN_PERIODS <= periods <= MAX_PERIODS:
        raise ValueError(f"--timeline takes {MIN_PERIODS} to {MAX_PERIODS} periods.")
    if total < periods * MIN_PERIOD_DAYS:
        raise ValueError(
            f"--timeline={periods} needs a window of at least {periods * MIN_PERIOD_DAYS} days; "
            "raise --days or use fewer periods."
        )
    edges = [start + timedelta(days=total * index // periods) for index in range(periods + 1)]
    return [
        (first.isoformat(), (following - timedelta(days=1)).isoformat())
        for first, following in zip(edges, edges[1:])
    ]


def x_posts_for_period(envelope: x_envelope.Envelope | None, window: Window) -> x_envelope.Envelope | None:
    """A fresh copy holding this period's posts: an envelope serves only once."""
    if envelope is None:
        return None

    def inside(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [post for post in posts if window[0] <= str(post.get("date") or "")[:10] <= window[1]]

    return replace(
        envelope,
        topic_items=inside(envelope.topic_items),
        lane_calls=[replace(call, posts=inside(call.posts)) for call in envelope.lane_calls],
        _lock=threading.Lock(),
    )


def reddit_threads_for_period(envelope: reddit_envelope.Envelope | None) -> reddit_envelope.Envelope | None:
    """A fresh copy per period. A thread's date is known only once it is read,
    so each period reads the list and keeps the threads inside its window."""
    if envelope is None:
        return None
    return reddit_envelope.Envelope(
        path=envelope.path, sha256=envelope.sha256, topic=envelope.topic,
        refs=list(envelope.refs), counters=dict(envelope.counters),
        total=envelope.total, notes=list(envelope.notes),
    )


def run_timeline(windows: list[Window], runner: Callable[[Window], schema.Report]) -> schema.Report | None:
    """Run every period in parallel and merge them. ``None`` when fewer than
    two survived, because one period shows no change over time."""
    by_label = {period_label(window): window for window in windows}
    newest, *older = reversed(by_label)
    survived = dict(run_competitor_fanout(
        main_topic=newest,
        main_runner=lambda: runner(by_label[newest]),
        competitors=older,
        competitor_runner=lambda name: runner(by_label[name]),
    ))
    if len(survived) < MIN_PERIODS:
        return None
    return merge_periods([(window, survived.get(name)) for name, window in by_label.items()])


def merge_periods(periods: list[tuple[Window, schema.Report | None]]) -> schema.Report:
    """One Report from the surviving periods (``periods`` is oldest first).

    The newest surviving period is the base, so facts about today (market data,
    open jobs) come from it. Clusters take turns by period, newest first, so a
    busy period cannot push another out of the shown list.
    """
    alive = [(window, report) for window, report in reversed(periods) if report is not None]
    base = alive[0][1]
    seen_candidates: set[str] = set()
    seen_items: set[str] = set()
    candidates: list[schema.Candidate] = []
    items_by_source: dict[str, list[schema.SourceItem]] = {}
    clusters_by_period: list[list[schema.Cluster]] = []
    errors: dict[str, str] = {}
    warnings: list[str] = []
    for window, report in alive:
        fresh = [c for c in report.ranked_candidates if c.candidate_id not in seen_candidates]
        kept = {c.candidate_id: c for c in fresh}
        seen_candidates |= kept.keys()
        candidates.extend(fresh)
        for source, items in report.items_by_source.items():
            bucket = items_by_source.setdefault(source, [])
            for item in items:
                key = f"{source}|{fusion.candidate_key(item)}"
                if key not in seen_items:
                    seen_items.add(key)
                    bucket.append(item)
        clusters = []
        for cluster in report.clusters:
            members = [cid for cid in cluster.candidate_ids if cid in kept]
            if members:
                leads = [cid for cid in cluster.representative_ids if cid in kept]
                clusters.append((replace(
                    cluster, candidate_ids=members, representative_ids=leads or members[:1],
                ), [kept[cid] for cid in members]))
        clusters_by_period.append(clusters)
        for source, error in report.errors_by_source.items():
            errors.setdefault(source, error)
        for warning in report.warnings:
            tagged = f"[{period_label(window)}] {warning}"
            if tagged not in warnings:
                warnings.append(tagged)

    merged_clusters: list[schema.Cluster] = []
    for turn in zip_longest(*clusters_by_period):
        for entry in turn:
            if entry is None:
                continue
            cluster, members = entry
            cluster_id = f"cluster-{len(merged_clusters) + 1}"
            merged_clusters.append(replace(cluster, cluster_id=cluster_id))
            for candidate in members:
                candidate.cluster_id = cluster_id

    failed = [period_label(window) for window, report in periods if report is None]
    if failed:
        warnings.insert(0, (
            f"Timeline is incomplete: {len(failed)} of {len(periods)} periods failed "
            f"({', '.join(failed)}). A failed period is not evidence of silence."
        ))
    return replace(
        base,
        range_from=periods[0][0][0],
        range_to=periods[-1][0][1],
        clusters=merged_clusters,
        ranked_candidates=sorted(candidates, key=lambda c: c.final_score, reverse=True),
        items_by_source=items_by_source,
        errors_by_source=errors,
        source_status=_merge_status([report for _, report in alive], items_by_source),
        warnings=warnings,
        artifacts={**base.artifacts, TIMELINE_ARTIFACT: [
            {
                "from": window[0],
                "to": window[1],
                "failed": report is None,
                "gaps": {
                    source: {
                        "state": outcome.state, "detail": outcome.detail,
                        "items_returned": outcome.items_returned
                        or len(report.items_by_source.get(source, [])),
                    }
                    for source, outcome in sorted((report.source_status if report else {}).items())
                    if outcome.state != health.OK
                },
            }
            for window, report in periods
        ]},
    )


def _merge_status(
    reports: list[schema.Report], items_by_source: dict[str, list[schema.SourceItem]],
) -> dict[str, schema.SourceOutcome]:
    """One outcome per source. A source that failed in some periods and worked
    in others is partial, so a gap is never reported as clean coverage."""
    merged: dict[str, schema.SourceOutcome] = {}
    for source in sorted({name for report in reports for name in report.source_status}):
        outcomes = [r.source_status[source] for r in reports if source in r.source_status]
        degraded = [o for o in outcomes if o.state not in _NOT_DEGRADED]
        clean = [o for o in outcomes if o.state == health.OK]
        count = len(items_by_source.get(source, []))
        if degraded and (clean or count):
            first = degraded[0]
            detail = f"{first.state} in {len(degraded)} of {len(reports)} periods"
            merged[source] = replace(
                first, state=schema.PARTIAL, items_returned=count,
                detail=f"{detail}: {first.detail}" if first.detail else detail,
            )
        else:
            merged[source] = replace((degraded or clean or outcomes)[0], items_returned=count)
    return merged
