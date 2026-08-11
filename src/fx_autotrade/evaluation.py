"""Integrated, deterministic Phase 3 return-matrix diagnostics.

This module deliberately performs diagnostics only.  It neither decides whether
a candidate is acceptable nor reads, unseals, or otherwise operates on a final
holdout.  Callers must keep those governance steps outside this API.

All Sharpe ratios are nonannualized.  The trial-Sharpe variance used by DSR is
the **population variance across the complete candidate set**, with denominator
``N`` (not the sample variance with denominator ``N - 1``).  The DSR rejection
threshold follows its zero-Sharpe null hypothesis, rather than adding the
empirical candidate mean.  Both conventions are emitted by
:meth:`ReturnMatrixEvaluation.to_dict` so a serialized result is self-describing.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import math
import unicodedata

from .statistics import (
    CSCVPBOResult,
    SampleSharpeStatistics,
    cscv_pbo,
    deflated_sharpe_ratio,
    sample_sharpe_statistics,
)
from .validation import (
    BootstrapRiskResult,
    RealityCheckResult,
    _finite_matrix,
    bootstrap_portfolio_risk,
    white_reality_check,
)


_MAX_CANDIDATE_NAME_LENGTH = 256
_POPULATION_VARIANCE_DENOMINATOR = "N (population variance)"
_DSR_NULL_TRIAL_SHARPE_MEAN = 0.0


@dataclass(frozen=True, slots=True)
class CandidateEvaluation:
    """One candidate's return moments, Sharpe, and deflated Sharpe ratio."""

    name: str
    sample_sharpe_statistics: SampleSharpeStatistics
    deflated_sharpe_ratio: float

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-safe representation containing finite primitives."""

        statistics = self.sample_sharpe_statistics
        return {
            "name": self.name,
            "sample_sharpe_statistics": {
                "observations": statistics.observations,
                "mean_return": statistics.mean_return,
                "sample_standard_deviation": statistics.sample_standard_deviation,
                "sharpe": statistics.sharpe,
                "skewness": statistics.skewness,
                "pearson_kurtosis": statistics.pearson_kurtosis,
                "sharpe_annualized": False,
            },
            "deflated_sharpe_ratio": self.deflated_sharpe_ratio,
        }


@dataclass(frozen=True, slots=True)
class ReturnMatrixEvaluation:
    """Complete output from :func:`evaluate_return_matrix`.

    ``trial_sharpe_variance`` is the population variance of every candidate
    Sharpe supplied to the call, so its denominator is ``trial_count`` (``N``).
    It is not an ``N - 1`` sample estimate.
    """

    candidates: tuple[CandidateEvaluation, ...]
    trial_sharpe_mean: float
    trial_sharpe_variance: float
    trial_sharpe_variance_denominator: str
    dsr_null_trial_sharpe_mean: float
    portfolio_weights: tuple[float, ...]
    cscv_pbo: CSCVPBOResult
    white_reality_check: RealityCheckResult
    portfolio_bootstrap_risk: BootstrapRiskResult

    def to_dict(self) -> dict[str, object]:
        """Return a deterministic JSON-safe tree of Python primitives."""

        pbo = self.cscv_pbo
        reality = self.white_reality_check
        risk = self.portfolio_bootstrap_risk
        names = tuple(candidate.name for candidate in self.candidates)
        return {
            "schema_version": "1",
            "scope": {
                "diagnostics_only": True,
                "performs_acceptance_decision": False,
                "opens_or_reads_final_holdout": False,
            },
            "sharpe_ensemble": {
                "trial_count": len(self.candidates),
                "mean": self.trial_sharpe_mean,
                "variance": self.trial_sharpe_variance,
                "variance_denominator": self.trial_sharpe_variance_denominator,
                "dsr_null_trial_sharpe_mean": self.dsr_null_trial_sharpe_mean,
                "trial_count_basis": (
                    "all candidate columns, treated as independent trials"
                ),
                "annualized": False,
            },
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "cscv_pbo": {
                "pbo": pbo.pbo,
                "logits": list(pbo.logits),
                "selected_strategy_indices": list(pbo.selected_strategy_indices),
                "selected_strategy_names": [
                    names[index] for index in pbo.selected_strategy_indices
                ],
                "oos_ranks": list(pbo.oos_ranks),
                "observation_count": pbo.observation_count,
                "strategy_count": pbo.strategy_count,
                "partitions": pbo.partitions,
                "combination_count": pbo.combination_count,
            },
            "white_reality_check": {
                "benchmark": "zero return differential",
                "observed_statistic": reality.observed_statistic,
                "p_value": reality.p_value,
                "best_strategy_index": reality.best_strategy_index,
                "best_strategy_name": names[reality.best_strategy_index],
                "mean_differentials": list(reality.mean_differentials),
                "bootstrap_samples": reality.bootstrap_samples,
                "mean_block_length": reality.mean_block_length,
                "seed": reality.seed,
            },
            "portfolio_bootstrap_risk": {
                "weights": list(self.portfolio_weights),
                "path_count": risk.path_count,
                "horizon": risk.horizon,
                "initial_equity": risk.initial_equity,
                "distress_floor": risk.distress_floor,
                "distress_probability": risk.distress_probability,
                "nonpositive_equity_probability": (
                    risk.nonpositive_equity_probability
                ),
                "final_equity_quantiles": dict(risk.final_equity_quantiles),
                "max_drawdown_quantiles": dict(risk.max_drawdown_quantiles),
                "worst_final_equity": risk.worst_final_equity,
                "worst_max_drawdown": risk.worst_max_drawdown,
                "mean_block_length": risk.mean_block_length,
                "seed": risk.seed,
            },
        }


def _candidate_names(
    candidate_names: Iterable[object], *, expected_count: int
) -> tuple[str, ...]:
    if isinstance(candidate_names, (str, bytes)):
        raise TypeError("candidate_names must be an iterable of names")
    try:
        iterator = iter(candidate_names)
    except TypeError as error:
        raise TypeError("candidate_names must be an iterable of names") from error

    names: list[str] = []
    seen: set[str] = set()
    for index, raw_name in enumerate(iterator):
        if index >= expected_count:
            raise ValueError(
                "candidate_names must match the return-matrix column count"
            )
        if not isinstance(raw_name, str):
            raise TypeError(f"candidate_names[{index}] must be a string")
        if not raw_name or raw_name != raw_name.strip():
            raise ValueError(
                f"candidate_names[{index}] must be non-empty trimmed text"
            )
        if len(raw_name) > _MAX_CANDIDATE_NAME_LENGTH:
            raise ValueError(
                f"candidate_names[{index}] exceeds the 256-character safety limit"
            )
        if any(unicodedata.category(character).startswith("C") for character in raw_name):
            raise ValueError(
                f"candidate_names[{index}] must not contain control or format characters"
            )
        if raw_name in seen:
            raise ValueError("candidate_names must be unique")
        seen.add(raw_name)
        names.append(raw_name)
    if len(names) != expected_count:
        raise ValueError("candidate_names must match the return-matrix column count")
    return tuple(names)


def _portfolio_weights(
    weights: Iterable[object], *, expected_count: int
) -> tuple[float, ...]:
    """Snapshot a bounded finite weight vector before repeated diagnostics."""

    if isinstance(weights, (str, bytes)):
        raise TypeError("weights must be an iterable of numeric values")
    try:
        iterator = iter(weights)
    except TypeError as error:
        raise TypeError("weights must be an iterable of numeric values") from error
    converted: list[float] = []
    for index, raw_value in enumerate(iterator):
        if index >= expected_count:
            raise ValueError("weights must match the return-matrix column count")
        if isinstance(raw_value, bool):
            raise TypeError(f"weights[{index}] must be numeric")
        try:
            value = float(raw_value)
        except (TypeError, ValueError, OverflowError) as error:
            raise TypeError(f"weights[{index}] must be numeric") from error
        if not math.isfinite(value):
            raise ValueError(f"weights[{index}] must be finite")
        converted.append(value)
    if len(converted) != expected_count:
        raise ValueError("weights must match the return-matrix column count")
    return tuple(converted)


def _population_mean_and_variance(values: Sequence[float]) -> tuple[float, float]:
    """Return finite mean and population variance (denominator ``N``)."""

    try:
        mean = math.fsum(values) / len(values)
        variance = math.fsum((value - mean) ** 2 for value in values) / len(values)
    except (OverflowError, ValueError) as error:
        raise ValueError("candidate Sharpe mean and variance must be finite") from error
    if not math.isfinite(mean) or not math.isfinite(variance):
        raise ValueError("candidate Sharpe mean and variance must be finite")
    # Round-off cannot make a sum of squares materially negative, but retain a
    # defensive check before passing the value into DSR.
    if variance < 0.0:
        raise ValueError("candidate Sharpe variance must be non-negative")
    return mean, variance


def evaluate_return_matrix(
    candidate_names: Iterable[object],
    synchronous_returns: Iterable[Iterable[object]],
    partitions: int,
    weights: Iterable[object],
    initial_equity: object,
    distress_floor: object,
    bootstrap_samples: int = 10_000,
    mean_block_length: float = 10.0,
    seed: int = 0,
) -> ReturnMatrixEvaluation:
    """Run the Phase 3 diagnostics over one synchronous candidate matrix.

    Rows are synchronous return observations and columns correspond exactly,
    in order, to ``candidate_names`` and ``weights``.  Matrix finiteness,
    rectangularity, dimensions, CSCV workload, bootstrap workload, numeric
    weights, equity settings, and stochastic parameters are validated by the
    existing Phase 3 lower-level APIs.  The shared bounded matrix validator is
    used to create one immutable snapshot, so one-shot inputs cannot change
    between diagnostics and the existing Phase 3 size limits are retained.

    For each column this function computes internally consistent sample Sharpe
    moments, then computes DSR with the complete candidate count, candidate
    Sharpe mean, and **population variance divided by ``N``**.  It also runs
    CSCV-PBO, White's Reality Check against a zero-return benchmark, and a
    synchronous fixed-weight portfolio bootstrap using ``bootstrap_samples``
    paths.  The function is deterministic for fixed inputs and ``seed``.

    This function makes no acceptance/rejection decision and performs no final
    holdout operation.
    """

    # Reuse the bounded Phase 3 validator rather than introducing a second set
    # of matrix limits in this integration layer.  Every downstream routine
    # validates this immutable snapshot again under its own workload limits.
    matrix = _finite_matrix(synchronous_returns, name="synchronous_returns")
    names = _candidate_names(candidate_names, expected_count=len(matrix[0]))
    if len(names) < 2:
        raise ValueError("return matrix must contain at least two candidates")
    resolved_weights = _portfolio_weights(weights, expected_count=len(names))

    # Validate the combinatorial design before performing the remaining
    # diagnostics, so an invalid or giant partition count fails early.
    pbo_result = cscv_pbo(matrix, partitions)

    column_statistics = tuple(
        sample_sharpe_statistics(row[column] for row in matrix)
        for column in range(len(names))
    )
    sharpes = tuple(statistics.sharpe for statistics in column_statistics)
    trial_mean, trial_variance = _population_mean_and_variance(sharpes)

    candidates = tuple(
        CandidateEvaluation(
            name=name,
            sample_sharpe_statistics=statistics,
            deflated_sharpe_ratio=deflated_sharpe_ratio(
                statistics.sharpe,
                trial_count=len(names),
                trial_sharpe_variance=trial_variance,
                observations=statistics.observations,
                skewness=statistics.skewness,
                pearson_kurtosis=statistics.pearson_kurtosis,
                trial_sharpe_mean=_DSR_NULL_TRIAL_SHARPE_MEAN,
            ),
        )
        for name, statistics in zip(names, column_statistics)
    )

    reality_result = white_reality_check(
        matrix,
        bootstrap_samples=bootstrap_samples,
        mean_block_length=mean_block_length,
        seed=seed,
    )
    risk_result = bootstrap_portfolio_risk(
        matrix,
        weights=resolved_weights,
        initial_equity=initial_equity,
        distress_floor=distress_floor,
        path_count=bootstrap_samples,
        mean_block_length=mean_block_length,
        seed=seed,
    )

    return ReturnMatrixEvaluation(
        candidates=candidates,
        trial_sharpe_mean=trial_mean,
        trial_sharpe_variance=trial_variance,
        trial_sharpe_variance_denominator=_POPULATION_VARIANCE_DENOMINATOR,
        dsr_null_trial_sharpe_mean=_DSR_NULL_TRIAL_SHARPE_MEAN,
        portfolio_weights=resolved_weights,
        cscv_pbo=pbo_result,
        white_reality_check=reality_result,
        portfolio_bootstrap_risk=risk_result,
    )
