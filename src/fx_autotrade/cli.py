"""Command-line interface for deterministic research and data ingestion."""

from __future__ import annotations

import argparse
import csv
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tomllib
from typing import Any, Mapping, Sequence

from fx_autotrade.backtest import BacktestConfig, BacktestEngine, BacktestResult
from fx_autotrade.data import load_quote_bars_csv
from fx_autotrade.datasets import DatasetError, DatasetStore
from fx_autotrade.marketdata import WeekendWindow
from fx_autotrade.metrics import compute_metrics
from fx_autotrade.evaluation import evaluate_return_matrix
from fx_autotrade.phase2_pipeline import (
    DEFAULT_MAX_QUALITY_BARS,
    DEFAULT_MAX_RANGE_DAYS,
    DEFAULT_MAX_SPREAD_POINTS,
    DEFAULT_MAX_TICK_COUNT,
    DEFAULT_MAX_TICK_INPUT_BYTES,
    ingest_mt5_dataset,
    verify_phase2_dataset,
)
from fx_autotrade.registry import RegistryError, TrialRegistry
from fx_autotrade.return_matrix import load_return_matrix_csv
from fx_autotrade.validation import final_holdout_split, walk_forward_splits
from fx_autotrade.strategies.baseline import MovingAverageCrossStrategy


EVENT_POLICY = (
    "open gap protection -> open drawdown gate -> queued next-bar target -> "
    "post-execution drawdown gate -> intrabar protection -> close "
    "mark/drawdown -> next signal; on the adverse intrabar path the first "
    "reachable margin/stop/drawdown threshold wins, while margin takes "
    "precedence when the open gaps through both margin and stop thresholds"
)

_PHASE3_EVALUATION_PROTOCOL_KEYS = frozenset(
    {
        "schema_version",
        "scope",
        "partitions",
        "bootstrap_samples",
        "mean_block_length",
        "seed",
        "initial_equity",
        "distress_floor",
        "portfolio_weighting",
    }
)
_CANONICAL_PHASE3_DECIMAL_RE = re.compile(
    r"(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,18})?\Z"
)


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{name} must be numeric")
    try:
        result = Decimal(str(value))
    except Exception as exc:  # Decimal raises several concrete parse errors.
        raise ValueError(f"{name} must be numeric") from exc
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    return result


def _integer(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def _boolean(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _reject_unknown_keys(
    table: dict[str, object],
    allowed: set[str],
    table_name: str,
) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        joined = ", ".join(unknown)
        raise ValueError(f"unknown key(s) in {table_name}: {joined}")


def _load_config(path: Path) -> tuple[BacktestConfig, MovingAverageCrossStrategy, int]:
    with path.open("rb") as handle:
        document = tomllib.load(handle, parse_float=Decimal)
    try:
        backtest = document["backtest"]
        strategy = document["strategy"]
        reporting = document.get("reporting", {})
    except (KeyError, TypeError) as exc:
        raise ValueError("config requires [backtest] and [strategy] tables") from exc
    if not isinstance(backtest, dict) or not isinstance(strategy, dict):
        raise ValueError("[backtest] and [strategy] must be tables")
    if not isinstance(reporting, dict):
        raise ValueError("[reporting] must be a table")
    _reject_unknown_keys(document, {"backtest", "strategy", "reporting"}, "root")
    _reject_unknown_keys(
        backtest,
        {
            "initial_balance",
            "risk_fraction",
            "stop_distance",
            "quote_to_account",
            "slippage_price",
            "commission_per_unit",
            "min_units",
            "unit_step",
            "margin_rate",
            "maintenance_margin_ratio",
            "max_drawdown_fraction",
            "close_at_end",
        },
        "[backtest]",
    )
    _reject_unknown_keys(
        strategy,
        {"fast_window", "slow_window", "allow_short"},
        "[strategy]",
    )
    _reject_unknown_keys(reporting, {"periods_per_year"}, "[reporting]")

    cfg = BacktestConfig(
        initial_balance=_decimal(backtest["initial_balance"], "initial_balance"),
        risk_fraction=_decimal(backtest["risk_fraction"], "risk_fraction"),
        stop_distance=_decimal(backtest["stop_distance"], "stop_distance"),
        quote_to_account=_decimal(
            backtest.get("quote_to_account", 1), "quote_to_account"
        ),
        slippage_price=_decimal(
            backtest.get("slippage_price", 0), "slippage_price"
        ),
        commission_per_unit=_decimal(
            backtest.get("commission_per_unit", 0), "commission_per_unit"
        ),
        min_units=_integer(backtest.get("min_units", 1_000), "min_units"),
        unit_step=_integer(backtest.get("unit_step", 1_000), "unit_step"),
        margin_rate=_decimal(backtest.get("margin_rate", Decimal("0.04")), "margin_rate"),
        maintenance_margin_ratio=_decimal(
            backtest.get("maintenance_margin_ratio", 1),
            "maintenance_margin_ratio",
        ),
        max_drawdown_fraction=_decimal(
            backtest.get("max_drawdown_fraction", Decimal("0.12")),
            "max_drawdown_fraction",
        ),
        close_at_end=_boolean(backtest.get("close_at_end", True), "close_at_end"),
    )
    model = MovingAverageCrossStrategy(
        fast_window=_integer(strategy["fast_window"], "fast_window"),
        slow_window=_integer(strategy["slow_window"], "slow_window"),
        allow_short=_boolean(strategy.get("allow_short", True), "allow_short"),
    )
    periods_per_year = _integer(
        reporting.get("periods_per_year", 1_560), "periods_per_year"
    )
    if periods_per_year <= 0:
        raise ValueError("periods_per_year must be positive")
    return cfg, model, periods_per_year


def _timestamp(value: object) -> str:
    return value.isoformat().replace("+00:00", "Z")  # type: ignore[union-attr]


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _decimal_text(value)
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _write_outputs(
    result: BacktestResult,
    output_dir: Path,
    config: BacktestConfig,
    strategy: MovingAverageCrossStrategy,
    periods_per_year: int,
    input_sha256: str,
    config_sha256: str,
) -> dict[str, object]:
    output_dir.mkdir(parents=True, exist_ok=True)

    trades_path = output_dir / "trades.csv"
    with trades_path.open("w", encoding="utf-8", newline="") as handle:
        columns = [
            "entry_time",
            "exit_time",
            "side",
            "units",
            "entry_price",
            "exit_price",
            "gross_pnl",
            "entry_commission",
            "exit_commission",
            "net_pnl",
            "exit_reason",
        ]
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for trade in result.trades:
            writer.writerow(
                {
                    "entry_time": _timestamp(trade.entry_time),
                    "exit_time": _timestamp(trade.exit_time),
                    "side": trade.side,
                    "units": trade.units,
                    "entry_price": _decimal_text(trade.entry_price),
                    "exit_price": _decimal_text(trade.exit_price),
                    "gross_pnl": _decimal_text(trade.gross_pnl),
                    "entry_commission": _decimal_text(trade.entry_commission),
                    "exit_commission": _decimal_text(trade.exit_commission),
                    "net_pnl": _decimal_text(trade.net_pnl),
                    "exit_reason": trade.exit_reason,
                }
            )

    equity_path = output_dir / "equity.csv"
    with equity_path.open("w", encoding="utf-8", newline="") as handle:
        columns = [
            "timestamp",
            "balance",
            "equity",
            "peak_equity",
            "drawdown",
            "used_margin",
            "position_side",
            "position_units",
        ]
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for point in result.equity_curve:
            writer.writerow(
                {
                    "timestamp": _timestamp(point.timestamp),
                    "balance": _decimal_text(point.balance),
                    "equity": _decimal_text(point.equity),
                    "peak_equity": _decimal_text(point.peak_equity),
                    "drawdown": _decimal_text(point.drawdown),
                    "used_margin": _decimal_text(point.used_margin),
                    "position_side": point.position_side,
                    "position_units": point.position_units,
                }
            )

    rejections_path = output_dir / "rejections.csv"
    with rejections_path.open("w", encoding="utf-8", newline="") as handle:
        columns = ["timestamp", "signal", "requested_units", "reason"]
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for rejection in result.rejected_orders:
            writer.writerow(
                {
                    "timestamp": _timestamp(rejection.timestamp),
                    "signal": rejection.signal,
                    "requested_units": rejection.requested_units,
                    "reason": rejection.reason,
                }
            )

    metrics = compute_metrics(
        initial_balance=result.initial_balance,
        equity_values=[point.equity for point in result.equity_curve],
        trade_pnls=[trade.net_pnl for trade in result.trades],
        periods_per_year=periods_per_year,
    )
    # The engine observes intrabar and post-execution drawdown gates that a
    # close-only equity stream cannot reconstruct.  Its high-water result is
    # therefore authoritative for the report.
    metrics["max_drawdown"] = float(result.max_drawdown)
    report: dict[str, object] = {
        "engine_version": "0.1.0",
        "scope": {
            "instruments": 1,
            "max_net_positions": 1,
            "account_currency_equals_quote_currency": config.quote_to_account
            == Decimal("1"),
            "constant_quote_to_account": _decimal_text(config.quote_to_account),
        },
        "event_policy": EVENT_POLICY,
        "input_sha256": input_sha256,
        "config_sha256": config_sha256,
        "seed": 0,
        "config": {
            "backtest": _json_safe(asdict(config)),
            "strategy": _json_safe(asdict(strategy)),
            "reporting": {"periods_per_year": periods_per_year},
        },
        "metrics": metrics,
        "risk_halted": result.risk_halted,
        "halt_reason": result.halt_reason,
        "rejected_order_count": len(result.rejected_orders),
        "final_balance": _decimal_text(result.final_balance),
        "final_equity": _decimal_text(result.final_equity),
    }
    metrics_path = output_dir / "metrics.json"
    metrics_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        + "\n",
        encoding="utf-8",
    )
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fx-autotrade")
    subparsers = parser.add_subparsers(dest="command", required=True)
    backtest = subparsers.add_parser("backtest", help="run a deterministic backtest")
    backtest.add_argument("--data", required=True, type=Path)
    backtest.add_argument("--config", required=True, type=Path)
    backtest.add_argument("--output-dir", required=True, type=Path)

    data = subparsers.add_parser(
        "data", help="ingest and verify immutable market-data datasets"
    )
    data_subparsers = data.add_subparsers(dest="data_command", required=True)
    ingest = data_subparsers.add_parser(
        "ingest-mt5", help="validate and store one MT5 Bid/Ask tick export"
    )
    ingest.add_argument("--ticks", required=True, type=Path)
    ingest.add_argument("--symbol-spec", required=True, type=Path)
    ingest.add_argument("--store", required=True, type=Path)
    ingest.add_argument("--timeframe-seconds", required=True, type=int)
    ingest.add_argument(
        "--weekend-window",
        nargs=4,
        type=int,
        metavar=(
            "START_WEEKDAY",
            "START_SECOND_UTC",
            "END_WEEKDAY",
            "END_SECOND_UTC",
        ),
        help=(
            "optional half-open weekly UTC closure; weekdays are Monday=0 "
            "through Sunday=6"
        ),
    )
    ingest.add_argument(
        "--spread-mad-multiplier",
        default="6",
        help="wide-spread threshold multiplier (default: 6)",
    )
    ingest.add_argument(
        "--max-spread-points",
        default=format(DEFAULT_MAX_SPREAD_POINTS, "f"),
        help=(
            "absolute spread review threshold in symbol points "
            f"(default: {DEFAULT_MAX_SPREAD_POINTS})"
        ),
    )
    ingest.add_argument(
        "--source-label",
        default="MT5 CopyTicksRange export",
        help="human-readable provenance label",
    )
    ingest.add_argument(
        "--max-input-bytes", type=int, default=DEFAULT_MAX_TICK_INPUT_BYTES
    )
    ingest.add_argument("--max-ticks", type=int, default=DEFAULT_MAX_TICK_COUNT)
    ingest.add_argument(
        "--max-range-days", type=int, default=DEFAULT_MAX_RANGE_DAYS
    )
    ingest.add_argument(
        "--max-quality-bars", type=int, default=DEFAULT_MAX_QUALITY_BARS
    )

    verify = data_subparsers.add_parser(
        "verify", help="authenticate a stored manifest and all four artifacts"
    )
    verify.add_argument("--store", required=True, type=Path)
    verify.add_argument("--dataset-id", required=True)

    research = subparsers.add_parser(
        "research", help="preregister trials and create leakage-safe split plans"
    )
    research_subparsers = research.add_subparsers(
        dest="research_command", required=True
    )
    register = research_subparsers.add_parser(
        "register", help="immutably preregister one trial from a JSON definition"
    )
    register.add_argument("--registry", required=True, type=Path)
    register.add_argument("--definition", required=True, type=Path)

    result = research_subparsers.add_parser(
        "record-result", help="record one terminal completed or failed result"
    )
    result.add_argument("--registry", required=True, type=Path)
    result.add_argument("--trial-id", required=True)
    result.add_argument("--status", required=True, choices=("completed", "failed"))
    result.add_argument("--result", required=True, type=Path)
    result.add_argument("--recorded-at", required=True)

    registry_verify = research_subparsers.add_parser(
        "verify-registry", help="authenticate every trial and result record"
    )
    registry_verify.add_argument("--registry", required=True, type=Path)

    split_plan = research_subparsers.add_parser(
        "split-plan", help="create a final holdout and walk-forward index plan"
    )
    split_plan.add_argument("--samples", required=True, type=int)
    split_plan.add_argument("--holdout-fraction", default="0.20")
    split_plan.add_argument("--holdout-purge-size", type=int, default=0)
    split_plan.add_argument("--train-size", required=True, type=int)
    split_plan.add_argument("--test-size", required=True, type=int)
    split_plan.add_argument("--purge-size", type=int, default=0)
    split_plan.add_argument("--embargo-size", type=int, default=0)
    split_plan.add_argument("--step-size", type=int)
    split_plan.add_argument("--anchored", action="store_true")

    evaluate_registry = research_subparsers.add_parser(
        "evaluate-registry",
        help=(
            "evaluate every preregistered trial in one development-OOS "
            "return matrix"
        ),
    )
    evaluate_registry.add_argument("--registry", required=True, type=Path)
    evaluate_registry.add_argument("--returns", required=True, type=Path)
    evaluate_registry.add_argument(
        "--output",
        type=Path,
        help="optional new JSON evidence file; an existing path is never overwritten",
    )
    return parser


def _run_backtest(args: argparse.Namespace) -> int:
    data_path: Path = args.data
    config_path: Path = args.config
    raw_data = data_path.read_bytes()
    input_sha256 = hashlib.sha256(raw_data).hexdigest()
    raw_config = config_path.read_bytes()
    config_sha256 = hashlib.sha256(raw_config).hexdigest()
    bars = load_quote_bars_csv(data_path)
    config, strategy, periods_per_year = _load_config(config_path)
    result = BacktestEngine(config).run(bars, strategy)
    report = _write_outputs(
        result,
        args.output_dir,
        config,
        strategy,
        periods_per_year,
        input_sha256,
        config_sha256,
    )
    print(
        json.dumps(
            {
                "final_equity": report["final_equity"],
                "metrics": report["metrics"],
                "output_dir": args.output_dir.as_posix(),
            },
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
    )
    return 0


def _parse_cli_decimal(value: str, name: str) -> Decimal:
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} must be a decimal number") from exc
    if not parsed.is_finite():
        raise ValueError(f"{name} must be finite")
    return parsed


def _run_data_ingest_mt5(args: argparse.Namespace) -> int:
    weekend_window = (
        WeekendWindow(*args.weekend_window)
        if args.weekend_window is not None
        else None
    )
    result = ingest_mt5_dataset(
        tick_csv=args.ticks,
        symbol_spec_csv=args.symbol_spec,
        store_root=args.store,
        timeframe_seconds=args.timeframe_seconds,
        weekend_window=weekend_window,
        abnormal_spread_mad_multiplier=_parse_cli_decimal(
            args.spread_mad_multiplier, "spread_mad_multiplier"
        ),
        max_spread_points=_parse_cli_decimal(
            args.max_spread_points, "max_spread_points"
        ),
        source_label=args.source_label,
        max_tick_input_bytes=args.max_input_bytes,
        max_tick_count=args.max_ticks,
        max_range_days=args.max_range_days,
        max_quality_bars=args.max_quality_bars,
    )
    manifest = result.manifest
    store = DatasetStore(args.store)
    payload = {
        "dataset_id": manifest.dataset_id,
        "manifest": store.artifact_path(
            f"manifests/{manifest.dataset_id}.json"
        ).as_posix(),
        "normalized_bars": manifest.row_count,
        "quality_gate": result.quality_report["quality_gate"],
        "quality_gate_reasons": result.quality_report["quality_gate_reasons"],
        "artifacts": {
            "raw": manifest.raw.to_dict(),
            "normalized": manifest.normalized.to_dict(),
            "quality": manifest.quality.to_dict(),
            "symbol_spec": manifest.symbol_spec.to_dict(),
        },
    }
    print(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
    )
    return 0 if result.quality_report["quality_gate"] == "pass" else 2


def _run_data_verify(args: argparse.Namespace) -> int:
    store = DatasetStore(args.store)
    result = verify_phase2_dataset(store, args.dataset_id)
    manifest = result.manifest
    quality_gate = result.quality_report["quality_gate"]
    print(
        json.dumps(
            {
                "dataset_id": manifest.dataset_id,
                "status": "verified",
                "quality_gate": quality_gate,
                "quality_gate_reasons": result.quality_report[
                    "quality_gate_reasons"
                ],
                "broker": manifest.broker,
                "server": manifest.server,
                "symbol": manifest.symbol,
                "timeframe": manifest.timeframe,
                "row_count": manifest.row_count,
                "artifacts": {
                    "raw": manifest.raw.to_dict(),
                    "normalized": manifest.normalized.to_dict(),
                    "quality": manifest.quality.to_dict(),
                    "symbol_spec": manifest.symbol_spec.to_dict(),
                },
            },
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
    )
    return 0 if quality_gate == "pass" else 2


def _load_strict_json_object(
    path: Path, label: str, *, max_bytes: int = 4 * 1024 * 1024
) -> dict[str, Any]:
    with path.open("rb") as handle:
        raw = handle.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"{label} exceeds the {max_bytes}-byte safety limit")

    def reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key in {label}: {key}")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant in {label}: {value}")

    try:
        decoded = json.loads(
            raw,
            object_pairs_hook=reject_duplicate_pairs,
            parse_constant=reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} must be strict UTF-8 JSON") from exc
    except RecursionError as exc:
        raise ValueError(f"{label} exceeds the JSON nesting safety limit") from exc
    if not isinstance(decoded, dict):
        raise ValueError(f"{label} must be a JSON object")
    return decoded


def _parse_registry_timestamp(value: object, name: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError(f"{name} must be a canonical UTC timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid UTC timestamp") from exc
    if parsed.utcoffset() != timedelta(0) or (
        parsed.isoformat().replace("+00:00", "Z") != value
    ):
        raise ValueError(f"{name} must be canonically formatted")
    return parsed


def _run_research_register(args: argparse.Namespace) -> int:
    definition = _load_strict_json_object(args.definition, "trial definition")
    expected = {
        "hypothesis",
        "strategy",
        "dataset_ids",
        "parameters",
        "evaluation_protocol",
        "created_at",
    }
    if set(definition) != expected:
        raise ValueError("trial definition keys do not match the required schema")
    trial = TrialRegistry(args.registry).register_trial(
        hypothesis=definition["hypothesis"],
        strategy=definition["strategy"],
        dataset_ids=definition["dataset_ids"],
        parameters=definition["parameters"],
        evaluation_protocol=definition["evaluation_protocol"],
        created_at=_parse_registry_timestamp(definition["created_at"], "created_at"),
    )
    print(
        json.dumps(
            trial.to_dict(), ensure_ascii=False, sort_keys=True, allow_nan=False
        )
    )
    return 0


def _run_research_record_result(args: argparse.Namespace) -> int:
    result_payload = _load_strict_json_object(args.result, "trial result")
    result = TrialRegistry(args.registry).record_result(
        args.trial_id,
        status=args.status,
        result=result_payload,
        recorded_at=_parse_registry_timestamp(args.recorded_at, "recorded_at"),
    )
    print(
        json.dumps(
            result.to_dict(), ensure_ascii=False, sort_keys=True, allow_nan=False
        )
    )
    return 0


def _run_research_verify_registry(args: argparse.Namespace) -> int:
    snapshot = TrialRegistry(args.registry).verify_all()
    print(
        json.dumps(
            {
                "status": "verified",
                "trial_count": len(snapshot.trials),
                "result_count": len(snapshot.results),
                "trial_ids": [trial.trial_id for trial in snapshot.trials],
                "results": [
                    {
                        "result_id": result.result_id,
                        "status": result.status,
                        "trial_id": result.trial_id,
                    }
                    for result in snapshot.results
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
    )
    return 0


def _run_research_split_plan(args: argparse.Namespace) -> int:
    holdout = final_holdout_split(
        args.samples,
        holdout_fraction=_parse_cli_decimal(
            args.holdout_fraction, "holdout_fraction"
        ),
        purge_size=args.holdout_purge_size,
    )
    folds = walk_forward_splits(
        holdout.development.stop,
        train_size=args.train_size,
        test_size=args.test_size,
        purge_size=args.purge_size,
        embargo_size=args.embargo_size,
        step_size=args.step_size,
        anchored=args.anchored,
    )
    print(
        json.dumps(
            {
                "sample_count": args.samples,
                "holdout_fraction": holdout.requested_fraction,
                "development": holdout.development.to_dict(),
                "holdout_purged": holdout.purged.to_dict(),
                "final_holdout": holdout.holdout.to_dict(),
                "folds": [
                    {
                        "fold": fold.fold,
                        "train": fold.train.to_dict(),
                        "purged": fold.purged.to_dict(),
                        "test": fold.test.to_dict(),
                        "embargoed": fold.embargoed.to_dict(),
                    }
                    for fold in folds
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
    )
    return 0


def _strict_protocol_integer(value: object, name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"phase3_evaluation.{name} must be an integer")
    if value < minimum:
        raise ValueError(
            f"phase3_evaluation.{name} must be at least {minimum}"
        )
    return value


def _strict_protocol_decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, str) or _CANONICAL_PHASE3_DECIMAL_RE.fullmatch(value) is None:
        raise ValueError(
            f"phase3_evaluation.{name} must be a canonical non-negative decimal string"
        )
    parsed = Decimal(value)
    if not parsed.is_finite():  # Defensive: the regular expression is stricter.
        raise ValueError(f"phase3_evaluation.{name} must be finite")
    return parsed


def _phase3_evaluation_settings(protocol: Mapping[str, object]) -> dict[str, object]:
    value = protocol.get("phase3_evaluation")
    if not isinstance(value, Mapping):
        raise ValueError("evaluation_protocol.phase3_evaluation must be an object")
    if set(value) != _PHASE3_EVALUATION_PROTOCOL_KEYS:
        raise ValueError(
            "phase3_evaluation keys do not match the required schema"
        )
    if value["schema_version"] != "1":
        raise ValueError("unsupported phase3_evaluation.schema_version")
    if value["scope"] != "development-oos":
        raise ValueError("phase3_evaluation.scope must be 'development-oos'")
    if value["portfolio_weighting"] != "equal":
        raise ValueError("phase3_evaluation.portfolio_weighting must be 'equal'")

    partitions = _strict_protocol_integer(value["partitions"], "partitions", minimum=2)
    bootstrap_samples = _strict_protocol_integer(
        value["bootstrap_samples"], "bootstrap_samples", minimum=10_000
    )
    seed = _strict_protocol_integer(value["seed"], "seed", minimum=0)
    if isinstance(value["mean_block_length"], bool) or not isinstance(
        value["mean_block_length"], (int, float)
    ):
        raise ValueError("phase3_evaluation.mean_block_length must be numeric")
    mean_block_length = float(value["mean_block_length"])
    if not math.isfinite(mean_block_length) or mean_block_length <= 0:
        raise ValueError(
            "phase3_evaluation.mean_block_length must be positive and finite"
        )
    initial_equity = _strict_protocol_decimal(value["initial_equity"], "initial_equity")
    distress_floor = _strict_protocol_decimal(value["distress_floor"], "distress_floor")
    if initial_equity <= 0:
        raise ValueError("phase3_evaluation.initial_equity must be positive")
    if distress_floor >= initial_equity:
        raise ValueError(
            "phase3_evaluation.distress_floor must be below initial_equity"
        )
    return {
        "partitions": partitions,
        "bootstrap_samples": bootstrap_samples,
        "mean_block_length": mean_block_length,
        "seed": seed,
        "initial_equity": initial_equity,
        "distress_floor": distress_floor,
    }


def _write_new_json(path: Path, encoded: bytes) -> None:
    """Publish one evidence file without replacing any existing path."""

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise ValueError(f"output path is already occupied: {path}") from exc


def _run_research_evaluate_registry(args: argparse.Namespace) -> int:
    if args.output is not None and args.output.exists():
        raise ValueError(f"output path is already occupied: {args.output}")

    snapshot = TrialRegistry(args.registry).verify_all()
    trials = snapshot.trials
    if len(trials) < 2:
        raise ValueError("registry must contain at least two preregistered trials")

    first_trial = trials[0]
    common_dataset_ids = first_trial.dataset_ids
    common_protocol = first_trial.evaluation_protocol
    for trial in trials[1:]:
        if trial.dataset_ids != common_dataset_ids:
            raise ValueError("all registry trials must use identical dataset_ids")
        if trial.evaluation_protocol != common_protocol:
            raise ValueError(
                "all registry trials must use an identical evaluation_protocol"
            )
    settings = _phase3_evaluation_settings(common_protocol)

    matrix = load_return_matrix_csv(args.returns)
    registered_ids = {trial.trial_id for trial in trials}
    matrix_ids = set(matrix.candidate_names)
    if matrix_ids != registered_ids:
        missing = len(registered_ids - matrix_ids)
        unexpected = len(matrix_ids - registered_ids)
        raise ValueError(
            "return matrix candidate headers must match all registry trial IDs "
            f"(missing={missing}, unexpected={unexpected})"
        )

    candidate_count = len(matrix.candidate_names)
    weights = tuple(1.0 / candidate_count for _ in range(candidate_count))
    diagnostics = evaluate_return_matrix(
        matrix.candidate_names,
        matrix.returns,
        settings["partitions"],
        weights,
        settings["initial_equity"],
        settings["distress_floor"],
        bootstrap_samples=settings["bootstrap_samples"],
        mean_block_length=settings["mean_block_length"],
        seed=settings["seed"],
    )
    protocol_dict = first_trial.to_dict()["evaluation_protocol"]
    report = {
        "schema_version": "1",
        "declared_scope": "development-oos",
        "performs_acceptance_decision": False,
        "opens_or_reads_final_holdout": False,
        "return_matrix": {
            "sha256": matrix.sha256,
            "row_count": matrix.row_count,
            "start_time": _timestamp(matrix.timestamps[0]),
            "end_time": _timestamp(matrix.timestamps[-1]),
            "candidate_trial_ids_in_column_order": list(matrix.candidate_names),
        },
        "registry": {
            "trial_count": len(trials),
            "result_count": len(snapshot.results),
            "all_trial_ids": [trial.trial_id for trial in trials],
            "strategy_labels": {
                trial.trial_id: trial.strategy for trial in trials
            },
            "common_dataset_ids": list(common_dataset_ids),
            "all_registry_trials_included": True,
            "local_registry_limitations": (
                "hashes are not signatures; external inventory is required to "
                "detect whole-registry deletion or authorized rehashing"
            ),
        },
        "evaluation_protocol": protocol_dict,
        "diagnostics": diagnostics.to_dict(),
    }
    encoded = (
        json.dumps(
            report,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        + b"\n"
    )
    if args.output is not None:
        _write_new_json(args.output, encoded)
    sys.stdout.write(encoded.decode("utf-8"))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "backtest":
            return _run_backtest(args)
        if args.command == "data" and args.data_command == "ingest-mt5":
            return _run_data_ingest_mt5(args)
        if args.command == "data" and args.data_command == "verify":
            return _run_data_verify(args)
        if args.command == "research" and args.research_command == "register":
            return _run_research_register(args)
        if args.command == "research" and args.research_command == "record-result":
            return _run_research_record_result(args)
        if args.command == "research" and args.research_command == "verify-registry":
            return _run_research_verify_registry(args)
        if args.command == "research" and args.research_command == "split-plan":
            return _run_research_split_plan(args)
        if args.command == "research" and args.research_command == "evaluate-registry":
            return _run_research_evaluate_registry(args)
        parser.error("unsupported command")
    except (
        OSError,
        DatasetError,
        RegistryError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - exercised through main().
    raise SystemExit(main())
