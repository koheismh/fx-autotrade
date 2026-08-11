from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from fx_autotrade.backtest import BacktestResult
from fx_autotrade.cli import _load_config, _write_outputs, main
from fx_autotrade.datasets import DatasetStore, canonical_json_bytes


ROOT = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
    def test_backtest_writes_deterministic_artifacts(self) -> None:
        data = ROOT / "tests" / "fixtures" / "usdjpy_bid_ask.csv"
        config = ROOT / "configs" / "baseline.toml"
        with tempfile.TemporaryDirectory() as temp:
            first = Path(temp) / "first"
            second = Path(temp) / "second"
            args = [
                "backtest",
                "--data",
                str(data),
                "--config",
                str(config),
                "--output-dir",
                str(first),
            ]
            self.assertEqual(main(args), 0)
            args[-1] = str(second)
            self.assertEqual(main(args), 0)

            expected = {"trades.csv", "equity.csv", "rejections.csv", "metrics.json"}
            self.assertEqual({path.name for path in first.iterdir()}, expected)
            for name in expected:
                self.assertEqual((first / name).read_bytes(), (second / name).read_bytes())

            report = json.loads((first / "metrics.json").read_text(encoding="utf-8"))
            self.assertEqual(
                report["input_sha256"], hashlib.sha256(data.read_bytes()).hexdigest()
            )
            self.assertEqual(
                report["config_sha256"],
                hashlib.sha256(config.read_bytes()).hexdigest(),
            )
            self.assertIn("metrics", report)
            self.assertFalse(report["risk_halted"])
            self.assertEqual(
                set(report["config"]), {"backtest", "strategy", "reporting"}
            )
            self.assertEqual(
                report["config"]["strategy"],
                {"fast_window": 3, "slow_window": 8, "allow_short": True},
            )
            self.assertEqual(
                report["config"]["reporting"], {"periods_per_year": 1560}
            )

    def test_report_records_resolved_defaults_and_raw_config_hash(self) -> None:
        data = ROOT / "tests" / "fixtures" / "usdjpy_bid_ask.csv"
        config_text = """\
[backtest]
initial_balance = 1000000
risk_fraction = 0.0025
stop_distance = 0.50

[strategy]
fast_window = 3
slow_window = 8
"""
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            config = directory / "minimal.toml"
            output = directory / "output"
            config.write_text(config_text, encoding="utf-8")

            status = main(
                [
                    "backtest",
                    "--data",
                    str(data),
                    "--config",
                    str(config),
                    "--output-dir",
                    str(output),
                ]
            )

            self.assertEqual(status, 0)
            report = json.loads((output / "metrics.json").read_text(encoding="utf-8"))
            self.assertEqual(
                report["config_sha256"],
                hashlib.sha256(config.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                report["config"]["strategy"],
                {"fast_window": 3, "slow_window": 8, "allow_short": True},
            )
            self.assertEqual(
                report["config"]["reporting"], {"periods_per_year": 1560}
            )
            self.assertEqual(report["config"]["backtest"]["quote_to_account"], "1")
            self.assertEqual(report["config"]["backtest"]["min_units"], 1000)
            self.assertTrue(report["config"]["backtest"]["close_at_end"])

    def test_report_uses_engine_max_drawdown(self) -> None:
        config, strategy, periods_per_year = _load_config(
            ROOT / "configs" / "baseline.toml"
        )
        result = BacktestResult(
            initial_balance=Decimal("100"),
            final_balance=Decimal("100"),
            final_equity=Decimal("100"),
            max_drawdown=Decimal("0.125"),
            trades=(),
            equity_curve=(),
            rejected_orders=(),
            risk_halted=False,
            halt_reason=None,
        )
        with tempfile.TemporaryDirectory() as temp:
            report = _write_outputs(
                result=result,
                output_dir=Path(temp),
                config=config,
                strategy=strategy,
                periods_per_year=periods_per_year,
                input_sha256="data-hash",
                config_sha256="config-hash",
            )

        self.assertEqual(report["metrics"]["max_drawdown"], 0.125)

    def test_missing_input_returns_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            status = main(
                [
                    "backtest",
                    "--data",
                    str(Path(temp) / "missing.csv"),
                    "--config",
                    str(ROOT / "configs" / "baseline.toml"),
                    "--output-dir",
                    str(Path(temp) / "out"),
                ]
            )
        self.assertEqual(status, 1)

    def test_data_ingest_and_verify_commands_emit_machine_readable_json(self) -> None:
        ticks = ROOT / "tests" / "fixtures" / "mt5_ticks.csv"
        spec = ROOT / "tests" / "fixtures" / "mt5_symbol_spec.csv"
        with tempfile.TemporaryDirectory() as temp:
            store = Path(temp) / "datasets"
            output = io.StringIO()
            with redirect_stdout(output):
                status = main(
                    [
                        "data",
                        "ingest-mt5",
                        "--ticks",
                        str(ticks),
                        "--symbol-spec",
                        str(spec),
                        "--store",
                        str(store),
                        "--timeframe-seconds",
                        "60",
                    ]
                )

            self.assertEqual(status, 0)
            ingested = json.loads(output.getvalue())
            self.assertEqual(ingested["quality_gate"], "pass")
            self.assertEqual(ingested["normalized_bars"], 2)
            self.assertTrue(Path(ingested["manifest"]).is_file())
            self.assertEqual(
                set(ingested["artifacts"]),
                {"raw", "normalized", "quality", "symbol_spec"},
            )

            output = io.StringIO()
            with redirect_stdout(output):
                verify_status = main(
                    [
                        "data",
                        "verify",
                        "--store",
                        str(store),
                        "--dataset-id",
                        ingested["dataset_id"],
                    ]
                )
            verified = json.loads(output.getvalue())
            self.assertEqual(verify_status, 0)
            self.assertEqual(verified["status"], "verified")
            self.assertEqual(verified["dataset_id"], ingested["dataset_id"])
            self.assertEqual(verified["quality_gate"], "pass")

            manifest = DatasetStore(store).load_manifest(ingested["dataset_id"])
            DatasetStore(store).artifact_path(manifest.normalized.path).write_bytes(
                b"corrupt"
            )
            errors = io.StringIO()
            with redirect_stderr(errors):
                corrupt_status = main(
                    [
                        "data",
                        "verify",
                        "--store",
                        str(store),
                        "--dataset-id",
                        ingested["dataset_id"],
                    ]
                )
            self.assertEqual(corrupt_status, 1)
            self.assertIn("integrity", errors.getvalue())

    def test_data_quality_gate_returns_two_but_preserves_evidence(self) -> None:
        source_ticks = ROOT / "tests" / "fixtures" / "mt5_ticks.csv"
        spec = ROOT / "tests" / "fixtures" / "mt5_symbol_spec.csv"
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            ticks = directory / "abnormal.csv"
            ticks.write_text(
                source_ticks.read_text(encoding="utf-8").replace(
                    "1.1004,1.1006,6", "1.1004,1.1106,6"
                ),
                encoding="utf-8",
            )
            store = directory / "datasets"
            output = io.StringIO()
            with redirect_stdout(output):
                status = main(
                    [
                        "data",
                        "ingest-mt5",
                        "--ticks",
                        str(ticks),
                        "--symbol-spec",
                        str(spec),
                        "--store",
                        str(store),
                        "--timeframe-seconds",
                        "60",
                    ]
                )

            report = json.loads(output.getvalue())
            self.assertEqual(status, 2)
            self.assertEqual(report["quality_gate"], "review")
            self.assertTrue(Path(report["manifest"]).is_file())

            verify_output = io.StringIO()
            with redirect_stdout(verify_output):
                verify_status = main(
                    [
                        "data",
                        "verify",
                        "--store",
                        str(store),
                        "--dataset-id",
                        report["dataset_id"],
                    ]
                )
            self.assertEqual(verify_status, 2)
            self.assertEqual(
                json.loads(verify_output.getvalue())["quality_gate"], "review"
            )

    def test_data_verify_rejects_hash_valid_but_semantically_forged_report(self) -> None:
        ticks = ROOT / "tests" / "fixtures" / "mt5_ticks.csv"
        spec = ROOT / "tests" / "fixtures" / "mt5_symbol_spec.csv"
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            source_store = directory / "source"
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(
                    main(
                        [
                            "data",
                            "ingest-mt5",
                            "--ticks",
                            str(ticks),
                            "--symbol-spec",
                            str(spec),
                            "--store",
                            str(source_store),
                            "--timeframe-seconds",
                            "60",
                        ]
                    ),
                    0,
                )
            dataset_id = json.loads(output.getvalue())["dataset_id"]
            source = DatasetStore(source_store)
            manifest = source.load_manifest(dataset_id)
            quality = json.loads(
                source.artifact_path(manifest.quality.path).read_bytes()
            )
            quality["quality_gate"] = "review"
            quality["quality_gate_reasons"] = ["abnormal_spreads"]

            forged = DatasetStore(directory / "forged")
            forged_manifest = forged.ingest(
                raw=source.artifact_path(manifest.raw.path).read_bytes(),
                normalized=source.artifact_path(manifest.normalized.path).read_bytes(),
                quality=canonical_json_bytes(quality) + b"\n",
                symbol_spec=source.artifact_path(manifest.symbol_spec.path).read_bytes(),
                broker=manifest.broker,
                server=manifest.server,
                symbol=manifest.symbol,
                timeframe=manifest.timeframe,
                source=manifest.source,
                acquired_at=manifest.acquired_at,
                row_count=manifest.row_count,
                start_time=manifest.start_time,
                end_time=manifest.end_time,
                tool_version=manifest.tool_version,
            )

            errors = io.StringIO()
            with redirect_stderr(errors):
                status = main(
                    [
                        "data",
                        "verify",
                        "--store",
                        str(forged.root),
                        "--dataset-id",
                        forged_manifest.dataset_id,
                    ]
                )
            self.assertEqual(status, 1)
            self.assertIn("semantics", errors.getvalue())

    def test_data_cli_rejects_invalid_options_before_store_creation(self) -> None:
        ticks = ROOT / "tests" / "fixtures" / "mt5_ticks.csv"
        spec = ROOT / "tests" / "fixtures" / "mt5_symbol_spec.csv"
        with tempfile.TemporaryDirectory() as temp:
            for name, tail in (
                ("invalid multiplier", ["--spread-mad-multiplier", "NaN"]),
                ("huge multiplier", ["--spread-mad-multiplier", "1e1000000"]),
                ("invalid weekend", ["--weekend-window", "7", "0", "0", "0"]),
            ):
                with self.subTest(name=name):
                    store = Path(temp) / name.replace(" ", "-")
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        status = main(
                            [
                                "data",
                                "ingest-mt5",
                                "--ticks",
                                str(ticks),
                                "--symbol-spec",
                                str(spec),
                                "--store",
                                str(store),
                                "--timeframe-seconds",
                                "60",
                                *tail,
                            ]
                        )
                    self.assertEqual(status, 1)
                    self.assertIn("error:", errors.getvalue())
                    self.assertFalse(store.exists())

    def test_research_registry_commands_form_one_immutable_lifecycle(self) -> None:
        definition = {
            "hypothesis": "Breakout expectancy survives registered cost stress.",
            "strategy": "breakout-v1",
            "dataset_ids": ["a" * 64],
            "parameters": {"lookback": 20, "risk_fraction": 0.005},
            "evaluation_protocol": {
                "holdout_fraction": 0.2,
                "walk_forward": {"train_bars": 20, "test_bars": 10},
            },
            "created_at": "2026-08-05T00:00:00Z",
        }
        result_payload = {"accepted": False, "metrics": {"oos_sharpe": 0.4}}
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            registry = directory / "registry"
            definition_path = directory / "definition.json"
            result_path = directory / "result.json"
            definition_path.write_text(
                json.dumps(definition, ensure_ascii=False), encoding="utf-8"
            )
            result_path.write_text(
                json.dumps(result_payload, ensure_ascii=False), encoding="utf-8"
            )

            output = io.StringIO()
            with redirect_stdout(output):
                register_status = main(
                    [
                        "research",
                        "register",
                        "--registry",
                        str(registry),
                        "--definition",
                        str(definition_path),
                    ]
                )
            registered = json.loads(output.getvalue())
            trial_id = registered["trial_id"]
            self.assertEqual(register_status, 0)
            self.assertEqual(len(trial_id), 64)

            output = io.StringIO()
            with redirect_stdout(output):
                result_status = main(
                    [
                        "research",
                        "record-result",
                        "--registry",
                        str(registry),
                        "--trial-id",
                        trial_id,
                        "--status",
                        "completed",
                        "--result",
                        str(result_path),
                        "--recorded-at",
                        "2026-08-06T00:00:00Z",
                    ]
                )
            recorded = json.loads(output.getvalue())
            self.assertEqual(result_status, 0)
            self.assertEqual(recorded["trial_id"], trial_id)

            output = io.StringIO()
            with redirect_stdout(output):
                verify_status = main(
                    [
                        "research",
                        "verify-registry",
                        "--registry",
                        str(registry),
                    ]
                )
            verified = json.loads(output.getvalue())
            self.assertEqual(verify_status, 0)
            self.assertEqual(verified["status"], "verified")
            self.assertEqual(verified["trial_count"], 1)
            self.assertEqual(verified["result_count"], 1)

            errors = io.StringIO()
            with redirect_stderr(errors):
                duplicate_status = main(
                    [
                        "research",
                        "record-result",
                        "--registry",
                        str(registry),
                        "--trial-id",
                        trial_id,
                        "--status",
                        "completed",
                        "--result",
                        str(result_path),
                        "--recorded-at",
                        "2026-08-06T00:00:00Z",
                    ]
                )
            self.assertEqual(duplicate_status, 1)
            self.assertIn("immutable", errors.getvalue())

    def test_research_split_plan_keeps_final_holdout_and_purge_unseen(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            status = main(
                [
                    "research",
                    "split-plan",
                    "--samples",
                    "100",
                    "--holdout-fraction",
                    "0.20",
                    "--holdout-purge-size",
                    "5",
                    "--train-size",
                    "20",
                    "--test-size",
                    "10",
                    "--purge-size",
                    "2",
                    "--embargo-size",
                    "1",
                ]
            )

        plan = json.loads(output.getvalue())
        self.assertEqual(status, 0)
        self.assertEqual(plan["development"], {"start": 0, "stop": 75})
        self.assertEqual(plan["holdout_purged"], {"start": 75, "stop": 80})
        self.assertEqual(plan["final_holdout"], {"start": 80, "stop": 100})
        self.assertTrue(plan["folds"])
        self.assertTrue(
            all(fold["test"]["stop"] <= plan["development"]["stop"] for fold in plan["folds"])
        )
        for previous, current in zip(plan["folds"], plan["folds"][1:]):
            self.assertGreaterEqual(
                current["test"]["start"], previous["embargoed"]["stop"]
            )

    def test_research_cli_rejects_duplicate_json_keys_and_noncanonical_time(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            registry = directory / "registry"
            definition_path = directory / "definition.json"
            definition_path.write_text(
                '{"hypothesis":"a","hypothesis":"b"}', encoding="utf-8"
            )
            errors = io.StringIO()
            with redirect_stderr(errors):
                duplicate_status = main(
                    [
                        "research",
                        "register",
                        "--registry",
                        str(registry),
                        "--definition",
                        str(definition_path),
                    ]
                )
            self.assertEqual(duplicate_status, 1)
            self.assertIn("duplicate JSON key", errors.getvalue())

            definition_path.write_text(
                json.dumps(
                    {
                        "hypothesis": "h",
                        "strategy": "s",
                        "dataset_ids": ["a" * 64],
                        "parameters": {},
                        "evaluation_protocol": {},
                        "created_at": "2026-08-05T09:00:00+09:00",
                    }
                ),
                encoding="utf-8",
            )
            errors = io.StringIO()
            with redirect_stderr(errors):
                timestamp_status = main(
                    [
                        "research",
                        "register",
                        "--registry",
                        str(registry),
                        "--definition",
                        str(definition_path),
                    ]
                )
            self.assertEqual(timestamp_status, 1)
            self.assertIn("ending in Z", errors.getvalue())

            definition_path.write_bytes(
                b'{"hypothesis":"h","strategy":"s","dataset_ids":["'
                + (b"a" * 64)
                + b'"],"parameters":{"x":'
                + (b"[" * 80)
                + b"0"
                + (b"]" * 80)
                + b'},"evaluation_protocol":{},"created_at":"2026-08-05T00:00:00Z"}\n'
            )
            errors = io.StringIO()
            with redirect_stderr(errors):
                nesting_status = main(
                    [
                        "research",
                        "register",
                        "--registry",
                        str(registry),
                        "--definition",
                        str(definition_path),
                    ]
                )
            self.assertEqual(nesting_status, 1)
            self.assertIn("maximum JSON depth", errors.getvalue())

    def test_config_loader_rejects_coercion_and_unknown_keys(self) -> None:
        source = (ROOT / "configs" / "baseline.toml").read_text(encoding="utf-8")
        replacements = {
            "fractional min_units": ("min_units = 1000", "min_units = 1000.9"),
            "string boolean": ("close_at_end = true", 'close_at_end = "false"'),
            "fractional window": ("fast_window = 3", "fast_window = 3.9"),
            "numeric allow_short": ("allow_short = true", "allow_short = 1"),
            "fractional periods": (
                "periods_per_year = 1560",
                "periods_per_year = 1560.9",
            ),
            "unknown risk key": (
                "max_drawdown_fraction = 0.12",
                "max_drawdown_fracton = 0.12",
            ),
        }
        with tempfile.TemporaryDirectory() as temp:
            for name, (old, new) in replacements.items():
                with self.subTest(name=name):
                    path = Path(temp) / f"{name.replace(' ', '_')}.toml"
                    path.write_text(source.replace(old, new), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        _load_config(path)


if __name__ == "__main__":
    unittest.main()
