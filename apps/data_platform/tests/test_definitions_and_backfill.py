from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from dagster import TimeWindowPartitionMapping, build_schedule_context

from apps.data_platform.config import DataPlaneConfig
from apps.data_platform.contracts import ORDERS_BUSINESS_TIMEZONE, SourceKind
from apps.data_platform.definitions import (
    _window,
    authoritative_orders,
    authoritative_transaction_job,
    authoritative_transaction_schedule,
    bounded_device_log,
    daily_partitions,
    defs,
    dimension_job,
    device_log_job,
    dimension_schedule,
    place_dimension,
    trade_job,
)
from apps.data_platform.pipeline import DataPlaneRunner
from apps.data_platform.selection import SOURCE_SELECTION, read_limit_for
from apps.data_platform.source import MongoSource
from product_ops.data_platform.backfill import _windows, build_parser, main


def test_dagster_repository_loads_all_typed_assets() -> None:
    keys = {
        key.to_user_string()
        for key in defs.resolve_asset_graph().get_all_asset_keys()
    }
    assert bounded_device_log.key.to_user_string() in keys
    assert len(keys) == len(SourceKind)


def test_large_sources_are_manual_and_bounded() -> None:
    device_log = SOURCE_SELECTION[SourceKind.DEVICE_LOG]
    trade = SOURCE_SELECTION[SourceKind.TRADE]
    assert device_log.default_scheduled is False
    assert device_log.max_records_per_run == 100_000
    assert trade.default_scheduled is False
    assert trade.max_records_per_run == 100_000
    assert device_log_job.name.endswith("_manual")
    assert trade_job.name.endswith("_manual")
    assert read_limit_for(SourceKind.DEVICE_LOG, 250_000) == 100_000


def test_daily_schedule_carries_previous_day_partition_key() -> None:
    context = build_schedule_context(
        scheduled_execution_time=datetime(2026, 7, 24, 1, tzinfo=UTC),
        repository_def=defs.get_repository_def(),
    )
    tick = dimension_schedule.evaluate_tick(context)
    assert [request.partition_key for request in tick.run_requests] == [
        "2026-07-23"
    ]


def test_native_orders_schedule_can_use_same_day_snapshot_before_taipei_cutoff() -> None:
    scenario = (
        (dimension_schedule, datetime(2026, 12, 1, 17, tzinfo=UTC), "0 1 * * *"),
        (authoritative_transaction_schedule, datetime(2026, 12, 1, 18, 30, tzinfo=UTC), "30 2 * * *"),
    )
    key = "2026-12-01"
    for schedule, tick_time, cron in scenario:
        context = build_schedule_context(scheduled_execution_time=tick_time, repository_def=defs.get_repository_def())
        tick = schedule.evaluate_tick(context)
        assert [item.partition_key for item in tick.run_requests] == [key]
        assert schedule.cron_schedule == cron
        assert schedule.execution_timezone == "Asia/Taipei"

    when = scenario[1][1]
    assert key in authoritative_orders.partitions_def.get_partition_keys(current_time=when)
    for target in (key, "2022-03-23"):
        result = TimeWindowPartitionMapping().get_upstream_mapped_partitions_result_for_partitions(
            authoritative_orders.partitions_def.subset_with_partition_keys([target]),
            authoritative_orders.partitions_def, place_dimension.partitions_def, current_time=when,
        )
        assert set(result.partitions_subset.get_partition_keys()) == {target}
        assert not result.required_but_nonexistent_partition_keys


def test_native_orders_and_explicit_backfill_use_one_taipei_window(monkeypatch) -> None:
    runner = Mock(spec=DataPlaneRunner)
    runner.run_partition.return_value.as_dict.return_value = {"status": "SUCCEEDED"}
    monkeypatch.setattr(DataPlaneRunner, "from_env", lambda: runner)
    monkeypatch.setattr(DataPlaneConfig, "from_env", lambda: SimpleNamespace(max_records_per_run=1_000))
    job = defs.resolve_job_def(authoritative_transaction_job.name)
    result = job.execute_in_process(partition_key="2026-12-01")
    assert result.success
    scheduled_kind, scheduled_window = runner.run_partition.call_args.args
    assert scheduled_kind is SourceKind.ORDERS
    assert scheduled_window.start == datetime(2026, 11, 30, 16, tzinfo=UTC)
    assert scheduled_window.end == datetime(2026, 12, 1, 16, tzinfo=UTC)
    assert scheduled_window.partition_key == "2026-12-01@Asia/Taipei"
    query = MongoSource._window_query(SourceKind.ORDERS, scheduled_window, None)
    assert query == {"$or": [
        {"updatedAt": {"$gte": scheduled_window.start, "$lt": scheduled_window.end}},
        {"createdAt": {"$gte": scheduled_window.start, "$lt": scheduled_window.end}},
    ]}

    runner.reset_mock()
    assert main([
        "--kind", "place", "--kind", "orders", "--start", "2026-12-01T00:00:00+08:00",
        "--end", "2026-12-02T00:00:00+08:00",
    ]) == 0
    place_call, orders_call = runner.run_partition.call_args_list
    kind, place_window = place_call.args
    assert kind is SourceKind.PLACE
    assert (place_window.start, place_window.end) == (scheduled_window.start, scheduled_window.end)
    assert place_window.partition_key == "2026-11-30__2026-12-01"
    assert orders_call.args == (SourceKind.ORDERS, scheduled_window)

    runner.reset_mock()
    assert main([
        "--kind", "orders", "--start", "2026-12-01T00:00:00Z", "--end", "2026-12-02T00:00:00Z",
    ]) == 0
    _, utc_window = runner.run_partition.call_args.args
    assert utc_window.start == datetime(2026, 12, 1, tzinfo=UTC)
    assert utc_window.end == datetime(2026, 12, 2, tzinfo=UTC)
    assert utc_window.partition_key == "2026-12-01__2026-12-02"


def test_taipei_business_day_cuts_0100_orders_and_the_0759_0800_cutover() -> None:
    """A Taipei business day D is [D-1 16:00Z, D 16:00Z), not the UTC day D.

    01:00 Taipei on D (D-1 17:00Z) belongs to D; 01:00 on D+1 (D 17:00Z)
    belongs to D+1. The former UTC bounds missed the first and took the second.
    """
    taipei = ORDERS_BUSINESS_TIMEZONE
    day, following = _window("2026-12-01", SourceKind.ORDERS), _window("2026-12-02", SourceKind.ORDERS)
    one_am, next_one_am = datetime(2026, 12, 1, 1, tzinfo=taipei), datetime(2026, 12, 2, 1, tzinfo=taipei)
    assert (day.start, day.end) == (datetime(2026, 11, 30, 16, tzinfo=UTC), datetime(2026, 12, 1, 16, tzinfo=UTC))
    assert day.start <= one_am < day.end
    assert not day.start <= next_one_am < day.end
    assert following.start <= next_one_am < following.end
    utc_day = _window("2026-12-01", SourceKind.PLACE)
    assert not utc_day.start <= one_am < utc_day.end and utc_day.start <= next_one_am < utc_day.end
    for when in (one_am, next_one_am):
        for window in (day, following):
            selected = MongoSource._window_query(SourceKind.ORDERS, window, None)["$or"]
            bounds = [predicate["createdAt"] for predicate in selected if "createdAt" in predicate]
            assert (bounds[0]["$gte"] <= when < bounds[0]["$lt"]) is (window.start <= when < window.end)

    # 08:00 Taipei is UTC midnight: the latest complete logical day advances only
    # then, and the Taipei orders window of that key has already closed.
    for when, expected in (
        (datetime(2026, 12, 1, 7, 59, tzinfo=taipei), "2026-11-29"),
        (datetime(2026, 12, 1, 8, 0, tzinfo=taipei), "2026-11-30"),
    ):
        key = daily_partitions.get_partition_keys(current_time=when)[-1]
        assert key == expected
        orders = _window(key, SourceKind.ORDERS)
        assert orders.partition_key == f"{key}@Asia/Taipei"
        assert orders.end <= when
        assert _window(key, SourceKind.PLACE).end <= when
    assert _window("2026-11-30", SourceKind.ORDERS).end == datetime(2026, 12, 1, 0, tzinfo=taipei)


def test_dimension_job_rereads_reference_snapshots_from_the_start(monkeypatch) -> None:
    runner = Mock(spec=DataPlaneRunner)
    runner.run_partition.return_value.as_dict.return_value = {"status": "SUCCEEDED"}
    monkeypatch.setattr(DataPlaneRunner, "from_env", lambda: runner)
    monkeypatch.setattr(DataPlaneConfig, "from_env", lambda: SimpleNamespace(max_records_per_run=1_000))
    job = defs.resolve_job_def(dimension_job.name)

    for _ in range(2):
        assert job.execute_in_process(partition_key="2026-12-01").success

    assert [(call.args[0], call.kwargs.get("resume", True)) for call in runner.run_partition.call_args_list] == [
        (SourceKind.MERCHANT, True), (SourceKind.PLACE, False), (SourceKind.DEVICE, False),
    ] * 2


def test_backfill_cli_requires_explicit_large_source_flags() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "--kind",
            "device_log",
            "--start",
            "2026-07-23T00:00:00Z",
            "--end",
            "2026-07-24T00:00:00Z",
            "--allow-device-log",
        ]
    )
    assert args.allow_device_log is True
    assert args.allow_trade is False


def test_backfill_range_is_partition_bounded() -> None:
    from datetime import UTC, datetime

    with pytest.raises(ValueError, match="max-partitions"):
        _windows(
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 3, 1, tzinfo=UTC),
            partition_days=1,
            max_partitions=31,
        )


@pytest.mark.parametrize(
    ("days", "partition_days", "options", "refusal"),
    [
        (31, 31, [], None),
        (32, 32, [], "between 1 and 31"),
        (32, 32, ["--no-resume"], "between 1 and 31"),
        (31, 31, ["--no-resume", "--settle-run"], None),
        (32, 32, ["--no-resume", "--settle-run"], None),
        (33, 33, ["--no-resume", "--settle-run"], "between 1 and 32"),
        (33, 32, ["--no-resume", "--settle-run"], "one window"),
        (64, 32, ["--no-resume", "--settle-run"], "one window"),
        (32, 32, ["--settle-run"], "--no-resume"),
        (32, 32, ["--no-resume", "--settle-run", "--kind=place"], "exactly --kind orders"),
    ],
)
def test_only_an_approved_settlement_may_read_one_32_day_window(
    monkeypatch, capsys, days: int, partition_days: int, options: list[str], refusal: str | None
) -> None:
    runner = Mock(spec=DataPlaneRunner)
    runner.run_partition.return_value.as_dict.return_value = {"run_id": "SIMULATED-reread"}
    runner.settle_order_run.return_value = [{"run_id": "SIMULATED"}]
    from_env = Mock(return_value=runner)
    config = Mock(return_value=SimpleNamespace(max_records_per_run=1_000))
    monkeypatch.setattr(DataPlaneRunner, "from_env", from_env)
    monkeypatch.setattr(DataPlaneConfig, "from_env", config)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    if "--settle-run" in options:
        at = options.index("--settle-run") + 1
        options = [
            *options[:at], "00000000-0000-4000-8000-000000000001", *options[at:],
            "--settlement-reason", "SIMULATED", "--settlement-evidence", "SIMULATED",
            "--settlement-approved-by", "approver", "--settlement-approved-at", "2026-03-10",
            "--settlement-recorded-by", "operator",
        ]
    argv = [
        "--kind", "orders", "--start", start.isoformat(),
        "--end", (start + timedelta(days=days)).isoformat(),
        "--partition-days", str(partition_days), *options,
    ]
    if refusal is None:
        assert main(argv) == 0
        (_, window), _ = runner.run_partition.call_args
        assert runner.run_partition.call_count == 1
        assert window.end - window.start == timedelta(days=days)
        assert runner.settle_order_run.called is ("--settle-run" in options)
        return
    with pytest.raises((SystemExit, ValueError)) as refused:
        main(argv)
    assert refusal in f"{refused.value} {capsys.readouterr().err}"
    # Refused before the source or the database is even configured.
    config.assert_not_called()
    from_env.assert_not_called()


@pytest.mark.parametrize("kind", ["trade", "device_log"])
def test_large_sources_keep_their_one_day_partitions(monkeypatch, kind: str) -> None:
    from_env = Mock()
    monkeypatch.setattr(DataPlaneRunner, "from_env", from_env)
    with pytest.raises(SystemExit, match="one-day partitions"):
        main([
            "--kind", kind, "--start", "2026-01-01", "--end", "2026-01-03",
            "--partition-days", "2", f"--allow-{kind.replace('_', '-')}",
        ])
    from_env.assert_not_called()
