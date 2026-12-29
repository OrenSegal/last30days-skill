"""Timeline mode: period split, per-period inputs, merge and CLI wiring."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from lib import fanout, health, reddit_envelope, render, schema, x_envelope

SCRIPT = Path(__file__).resolve().parents[1] / "skills/last30days/scripts/last30days.py"
OLD, NEW = ("2026-01-01", "2026-06-30"), ("2026-07-01", "2026-12-31")


def _report(window, urls, *, state=health.OK, source="hackernews"):
    items, candidates, clusters = [], [], []
    for index, url in enumerate(urls, start=1):
        item = schema.SourceItem(
            item_id=f"X{index}", source=source, title=f"story {url}", body="", url=url,
            published_at=window[1],
        )
        items.append(item)
        candidates.append(schema.Candidate(
            candidate_id=url, item_id=item.item_id, source=source, title=item.title, url=url,
            snippet="", subquery_labels=["primary"], native_ranks={}, local_relevance=0.9,
            freshness=50, engagement=10, source_quality=0.8, rrf_score=0.1, sources=[source],
            source_items=[item], rerank_score=80.0, final_score=80.0 - index,
        ))
        clusters.append(schema.Cluster(f"cluster-{index}", item.title, [url], [url], [source], 80.0))
    return schema.Report(
        topic="t", range_from=window[0], range_to=window[1], generated_at=window[1],
        provider_runtime=schema.ProviderRuntime("local", "m", "m"),
        query_plan=schema.QueryPlan("opinion", "balanced_recent", "story", "t", [], {}),
        clusters=clusters, ranked_candidates=candidates, items_by_source={source: items},
        errors_by_source={},
        source_status={source: schema.SourceOutcome(source, state, items_returned=len(items))},
    )


@pytest.mark.parametrize("periods", [2, 3, 4, 5, 6])
def test_split_covers_every_day_once(periods):
    windows = fanout.split_window("2025-12-29", "2026-12-29", periods)
    assert len(windows) == periods
    assert (windows[0][0], windows[-1][1]) == ("2025-12-29", "2026-12-29")
    for (_, end), (start, _) in zip(windows, windows[1:]):
        assert date.fromisoformat(start) - date.fromisoformat(end) == timedelta(days=1)


@pytest.mark.parametrize("periods,start", [(1, "2025-01-01"), (7, "2025-01-01"), (4, "2026-12-10")])
def test_split_rejects_bad_period_counts_and_short_windows(periods, start):
    with pytest.raises(ValueError):
        fanout.split_window(start, "2026-12-29", periods)


def test_each_period_gets_its_own_unserved_x_posts():
    posts = [{"id": "", "date": "2026-02-01"}, {"id": "", "date": "2026-08-01"}]
    envelope = x_envelope.Envelope(
        path="p", sha256="s", status="ok", error_category="", provider="", window=(OLD[0], NEW[1]),
        topic_items=posts, lane_calls=[x_envelope.EnvelopeCall(0, "from", ["a"], posts)],
        counters={}, accepted=2, total=2, lane_counts={}, call_lanes=[],
    )
    old, new = fanout.x_posts_for_period(envelope, OLD), fanout.x_posts_for_period(envelope, NEW)
    assert old.take_topic() == posts[:1]
    assert new.take_topic() == posts[1:]
    assert [len(call.posts) for call in new.take_lanes()] == [1]
    assert envelope.take_topic() == posts


def test_each_period_reads_the_reddit_threads_afresh():
    envelope = reddit_envelope.Envelope("p", "s", "t", refs=[], counters={"off-topic": 0}, total=0)
    first, second = fanout.reddit_threads_for_period(envelope), fanout.reddit_threads_for_period(envelope)
    first.serve("a")
    first.counters["off-topic"] = 5
    assert first._kept is not None and second._kept is None
    assert second.counters == {"off-topic": 0}


def test_merge_interleaves_periods_and_drops_repeats():
    old = _report(OLD, ["https://a.test/1", "https://a.test/shared"])
    new = _report(NEW, ["https://a.test/2", "https://a.test/3", "https://a.test/shared"])
    merged = fanout.merge_periods([(OLD, old), (NEW, new)])
    assert (merged.range_from, merged.range_to) == (OLD[0], NEW[1])
    assert [c.title.rsplit("/", 1)[1] for c in merged.clusters] == ["2", "1", "3", "shared"]
    assert [c.cluster_id for c in merged.clusters] == [f"cluster-{n}" for n in range(1, 5)]
    by_id = {c.candidate_id: c for c in merged.ranked_candidates}
    assert len(by_id) == len(merged.ranked_candidates) == 4
    assert all(by_id[c.candidate_ids[0]].cluster_id == c.cluster_id for c in merged.clusters)
    # X1 exists in both periods; the URL decides, so both stories stay.
    assert len(merged.items_by_source["hackernews"]) == 4


def test_a_source_that_failed_in_one_period_is_partial():
    merged = fanout.merge_periods([
        (OLD, _report(OLD, [], state=health.TIMEOUT)), (NEW, _report(NEW, ["https://a.test/2"])),
    ])
    outcome = merged.source_status["hackernews"]
    assert outcome.state == schema.PARTIAL and "timeout in 1 of 2 periods" in outcome.detail


def test_a_partial_gap_keeps_the_count_it_returned():
    partial = _report(OLD, ["https://a.test/1"], state=schema.PARTIAL)
    partial.source_status["hackernews"].items_returned = 0
    merged = fanout.merge_periods([(OLD, partial), (NEW, _report(NEW, ["https://a.test/2"]))])
    assert "- Gaps: Hacker News (partial — 1 item returned)" in render.render_compact(merged)


def test_failed_period_is_named_and_one_survivor_is_not_a_timeline():
    middle = ("2026-07-01", "2026-09-30")
    windows = [OLD, middle, ("2026-10-01", "2026-12-31")]

    def runner(window):
        if window == middle:
            raise RuntimeError("boom")
        return _report(window, [f"https://a.test/{window[0]}"])

    merged = fanout.run_timeline(windows, runner)
    assert "2026-07-01 to 2026-09-30" in merged.warnings[0]
    text = render.render_compact(merged)
    section = text.split("## Timeline", 1)[1].split("## Ranked Evidence Clusters", 1)[0]
    assert "### 2026-07-01 to 2026-09-30\n- Not researched" in section
    assert section.count("- Dated items: Hacker News 1") == 2
    assert section.index("2026-01-01") < section.index("2026-10-01")
    assert schema.report_from_dict(schema.to_dict(merged)).artifacts["timeline"] == merged.artifacts["timeline"]

    def only_newest(window):
        if window != windows[-1]:
            raise RuntimeError("boom")
        return _report(window, ["https://a.test/x"])

    assert fanout.run_timeline(windows, only_newest) is None


def test_ordinary_report_has_no_timeline_block():
    assert "## Timeline" not in render.render_compact(_report(NEW, ["https://a.test/1"]))


def _cli(tmp_path, *args):
    env = {**os.environ, "HOME": str(tmp_path), "LAST30DAYS_CONFIG_DIR": str(tmp_path / "cfg"),
           "LAST30DAYS_SKIP_PREFLIGHT": "1", "LAST30DAYS_ALLOW_ENGINE_PLAN": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "Supabase", "--mock", *args],
        capture_output=True, text=True, timeout=120, env=env, stdin=subprocess.DEVNULL,
    )


def test_cli_runs_each_period_over_a_year_by_default(tmp_path):
    result = _cli(tmp_path, "--timeline=3", "--as-of=2026-12-29", "--emit=json", "--json-profile=raw")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert (report["range_from"], report["range_to"]) == ("2025-12-29", "2026-12-29")
    assert [(p["from"], p["to"]) for p in report["artifacts"]["timeline"]] == fanout.split_window(
        "2025-12-29", "2026-12-29", 3)


@pytest.mark.parametrize("extra", [
    ["--competitors-list=Firebase"], ["--hiring-signals"], ["--days=10"],
])
def test_cli_rejects_modes_and_windows_it_cannot_serve(tmp_path, extra):
    result = _cli(tmp_path, "--timeline=4", *extra)
    assert result.returncode == 2 and "--timeline" in result.stderr
