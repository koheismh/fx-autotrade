"""Deterministic statistical controls for strategy-selection bias.

The Sharpe ratios in this module are *not annualized*.  The probabilistic
Sharpe ratio (PSR) follows Bailey and Lopez de Prado::

    PSR(SR*) = Phi(
        (SR_hat - SR*) * sqrt(T - 1)
        / sqrt(1 - skew * SR_hat + (kurtosis - 1) * SR_hat**2 / 4)
    )

``kurtosis`` is Pearson kurtosis (Normal == 3), not excess kurtosis.  The
deflated Sharpe ratio (DSR) is PSR evaluated at the Bailey/Lopez de Prado
expected maximum Sharpe across independent trials.  The expected-maximum
approximation uses the Euler-Mascheroni weighted Normal quantiles and defaults
the null mean trial Sharpe to zero.

CSCV-PBO accepts a synchronous ``T x N`` return matrix (observations by
strategy), partitions its rows into an even number ``S`` of contiguous,
equal-sized blocks, and evaluates every ``C(S, S/2)`` in-sample selection.
Each split uses nonannualized mean/sample-deviation Sharpe.  The best IS
strategy's OOS midrank is divided by ``N + 1`` and converted to a logit; PBO
is the fraction of logits less than or equal to zero.

All public numeric inputs must be finite real numbers (``bool`` is rejected).
Undefined cases are rejected rather than silently assigned a value: PSR/DSR
require a positive asymptotic variance denominator, and every CSCV strategy
slice must have non-zero sample variance.  For deterministic ties, the
lowest strategy index wins an IS tie and OOS ties receive their midrank.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations
import math
from numbers import Real
from statistics import NormalDist, fmean, stdev
from typing import TypeAlias


Numeric: TypeAlias = Real | Decimal

_STANDARD_NORMAL = NormalDist()
_EULER_MASCHERONI = 0.5772156649015329
_MAX_CSCV_COMBINATIONS = 1_000_000
# C(22, 11) = 705,432, while C(24, 12) = 2,704,156.  Reject
# larger even partition counts before asking ``math.comb`` to construct an
# attacker-controlled giant integer.
_MAX_CSCV_PARTITIONS = 22
_MAX_RETURN_OBSERVATIONS = 500_000
_MAX_RETURN_STRATEGIES = 10_000
_MAX_RETURN_CELLS = 5_000_000
_MAX_CSCV_WORK = 100_000_000


@dataclass(frozen=True, slots=True)
class CSCVPBOResult:
    """Complete deterministic output of :func:`cscv_pbo`.

    ``oos_ranks`` are ascending performance ranks, so rank 1 is worst and
    rank ``strategy_count`` is best.  A tie uses the arithmetic midrank and
    therefore may be fractional.  Sequences follow the lexicographic order
    produced by ``combinations(range(partitions), partitions // 2)``.
    """

    pbo: float
    logits: tuple[float, ...]
    selected_strategy_indices: tuple[int, ...]
    oos_ranks: tuple[float, ...]
    observation_count: int
    strategy_count: int
    partitions: int
    combination_count: int


@dataclass(frozen=True, slots=True)
class SampleSharpeStatistics:
    """Nonannualized Sharpe and central moments from one return sample."""

    observations: int
    mean_return: float
    sample_standard_deviation: float
    sharpe: float
    skewness: float
    pearson_kurtosis: float


def _finite_real(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
        raise TypeError(f"{name} must be a real number")
    try:
        converted = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError(f"{name} must be finite and float-representable") from error
    if not math.isfinite(converted):
        raise ValueError(f"{name} must be finite")
    return converted


def _integer_at_least(name: str, value: object, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def normal_cdf(value: Numeric) -> float:
    """Return the standard Normal CDF for a finite real variate."""

    variate = _finite_real("value", value)
    return _STANDARD_NORMAL.cdf(variate)


def normal_inverse_cdf(probability: Numeric) -> float:
    """Return the standard Normal quantile for a probability strictly in (0, 1)."""

    p = _finite_real("probability", probability)
    if not 0.0 < p < 1.0:
        raise ValueError("probability must be strictly between 0 and 1")
    return _STANDARD_NORMAL.inv_cdf(p)


def sample_sharpe_statistics(returns: Iterable[Numeric]) -> SampleSharpeStatistics:
    """Compute the internally consistent inputs required by PSR/DSR.

    Sharpe uses the sample standard deviation (``n-1`` denominator).  Skewness
    and Pearson kurtosis use second through fourth central sample moments with
    denominator ``n``.  At least four non-constant finite returns are required;
    the result is deliberately not annualized.
    """

    try:
        collected: list[float] = []
        for index, value in enumerate(returns):
            if index >= _MAX_RETURN_OBSERVATIONS:
                raise ValueError("returns observation count exceeds the safety limit")
            collected.append(_finite_real(f"returns[{index}]", value))
        values = tuple(collected)
    except TypeError as error:
        raise TypeError("returns must be an iterable of real numbers") from error
    if len(values) < 4:
        raise ValueError("returns must contain at least four observations")
    mean = fmean(values)
    deviations = tuple(value - mean for value in values)
    second_sum = math.fsum(value * value for value in deviations)
    if second_sum <= 0.0 or not math.isfinite(second_sum):
        raise ValueError("returns must have positive finite variance")
    sample_deviation = math.sqrt(second_sum / (len(values) - 1))
    second_moment = second_sum / len(values)
    third_moment = math.fsum(value**3 for value in deviations) / len(values)
    fourth_moment = math.fsum(value**4 for value in deviations) / len(values)
    skewness = third_moment / (second_moment**1.5)
    kurtosis = fourth_moment / (second_moment * second_moment)
    moment_floor = 1.0 + skewness * skewness
    if kurtosis < moment_floor and math.isclose(
        kurtosis, moment_floor, rel_tol=1e-14, abs_tol=1e-14
    ):
        kurtosis = moment_floor
    sharpe = mean / sample_deviation
    outputs = (mean, sample_deviation, sharpe, skewness, kurtosis)
    if not all(math.isfinite(value) for value in outputs):
        raise ValueError("return statistics must be finite")
    return SampleSharpeStatistics(
        observations=len(values),
        mean_return=mean,
        sample_standard_deviation=sample_deviation,
        sharpe=sharpe,
        skewness=skewness,
        pearson_kurtosis=kurtosis,
    )


def _psr_denominator_squared(
    observed_sharpe: float, skewness: float, pearson_kurtosis: float
) -> float:
    if pearson_kurtosis < 1.0:
        raise ValueError("pearson_kurtosis must be at least 1")
    moment_floor = 1.0 + skewness * skewness
    if not math.isfinite(moment_floor) or pearson_kurtosis < moment_floor:
        raise ValueError(
            "pearson_kurtosis must satisfy Pearson's kurtosis-skewness inequality"
        )
    denominator_squared = (
        1.0
        - skewness * observed_sharpe
        + (pearson_kurtosis - 1.0) * observed_sharpe * observed_sharpe / 4.0
    )
    if not math.isfinite(denominator_squared) or denominator_squared <= 0.0:
        raise ValueError("PSR asymptotic variance denominator must be positive")
    return denominator_squared


def probabilistic_sharpe_ratio(
    observed_sharpe: Numeric,
    benchmark_sharpe: Numeric,
    observations: int,
    skewness: Numeric = 0.0,
    pearson_kurtosis: Numeric = 3.0,
) -> float:
    """Return the probability that the true Sharpe exceeds ``benchmark_sharpe``.

    ``observations`` is the number ``T`` of returns used for the supplied
    nonannualized Sharpe and must be at least two.  ``skewness`` and
    ``pearson_kurtosis`` must be moments of that same return sample.  Invalid
    moment combinations and a zero/non-finite asymptotic variance denominator
    raise ``ValueError``.
    """

    observed = _finite_real("observed_sharpe", observed_sharpe)
    benchmark = _finite_real("benchmark_sharpe", benchmark_sharpe)
    sample_size = _integer_at_least("observations", observations, 2)
    skew = _finite_real("skewness", skewness)
    kurtosis = _finite_real("pearson_kurtosis", pearson_kurtosis)
    denominator_squared = _psr_denominator_squared(observed, skew, kurtosis)
    try:
        statistic = (
            (observed - benchmark)
            * math.sqrt(sample_size - 1)
            / math.sqrt(denominator_squared)
        )
    except OverflowError as error:
        raise ValueError("PSR statistic must be finite") from error
    if not math.isfinite(statistic):
        raise ValueError("PSR statistic must be finite")
    return normal_cdf(statistic)


def expected_maximum_sharpe(
    trial_count: int,
    trial_sharpe_variance: Numeric,
    trial_sharpe_mean: Numeric = 0.0,
) -> float:
    """Approximate the expected maximum Sharpe across independent trials.

    The Bailey/Lopez de Prado approximation is::

        mean + sqrt(variance) * (
            (1-gamma) * Phi^-1(1 - 1/N)
            + gamma * Phi^-1(1 - 1/(N*e))
        )

    where ``gamma`` is the Euler-Mascheroni constant.  Trial Sharpes, their
    mean, and their variance must all be in nonannualized units.  For one
    trial, or zero trial variance, the expected maximum is defined as the
    supplied mean without evaluating the extreme-value approximation.
    """

    trials = _integer_at_least("trial_count", trial_count, 1)
    variance = _finite_real("trial_sharpe_variance", trial_sharpe_variance)
    mean = _finite_real("trial_sharpe_mean", trial_sharpe_mean)
    if variance < 0.0:
        raise ValueError("trial_sharpe_variance must be non-negative")
    if trials == 1 or variance == 0.0:
        return mean

    try:
        first_probability = 1.0 - 1.0 / trials
        second_probability = 1.0 - 1.0 / (trials * math.e)
    except OverflowError as error:
        raise ValueError(
            "trial_count is outside supported floating-point resolution"
        ) from error
    if not (
        0.0 < first_probability < 1.0
        and 0.0 < second_probability < 1.0
    ):
        raise ValueError("trial_count is outside supported floating-point resolution")
    expected = mean + math.sqrt(variance) * (
        (1.0 - _EULER_MASCHERONI)
        * normal_inverse_cdf(first_probability)
        + _EULER_MASCHERONI * normal_inverse_cdf(second_probability)
    )
    if not math.isfinite(expected):
        raise ValueError("expected maximum Sharpe must be finite")
    return expected


def deflated_sharpe_ratio(
    observed_sharpe: Numeric,
    *,
    trial_count: int,
    trial_sharpe_variance: Numeric,
    observations: int,
    skewness: Numeric = 0.0,
    pearson_kurtosis: Numeric = 3.0,
    trial_sharpe_mean: Numeric = 0.0,
) -> float:
    """Return the Bailey/Lopez de Prado deflated Sharpe probability.

    DSR is PSR with ``benchmark_sharpe`` set to
    :func:`expected_maximum_sharpe`.  Inputs use nonannualized Sharpe units;
    ``trial_count`` is the number of independent trials and
    ``trial_sharpe_variance`` is the variance across their Sharpe estimates.
    The default null trial mean is zero.  Degenerate cases inherit the strict
    PSR rules; one trial or zero trial variance merely uses the trial mean as
    the rejection threshold.
    """

    benchmark = expected_maximum_sharpe(
        trial_count,
        trial_sharpe_variance,
        trial_sharpe_mean,
    )
    return probabilistic_sharpe_ratio(
        observed_sharpe,
        benchmark,
        observations,
        skewness,
        pearson_kurtosis,
    )


def _coerce_return_matrix(
    strategy_returns: Iterable[Iterable[Numeric]],
) -> tuple[tuple[float, ...], ...]:
    matrix: list[tuple[float, ...]] = []
    strategy_count: int | None = None
    try:
        row_iterator = iter(strategy_returns)
    except TypeError as error:
        raise TypeError("strategy_returns must be an iterable of rows") from error
    for row_index, raw_row in enumerate(row_iterator):
        if row_index >= _MAX_RETURN_OBSERVATIONS:
            raise ValueError(
                "strategy_returns observation count exceeds the safety limit"
            )
        if isinstance(raw_row, (str, bytes)):
            raise TypeError(f"strategy_returns[{row_index}] must be an iterable row")
        try:
            value_iterator = iter(raw_row)
        except TypeError as error:
            raise TypeError(
                f"strategy_returns[{row_index}] must be an iterable row"
            ) from error
        if (
            strategy_count is not None
            and (row_index + 1) * strategy_count > _MAX_RETURN_CELLS
        ):
            raise ValueError("strategy_returns matrix size exceeds the safety limit")

        converted: list[float] = []
        for column, value in enumerate(value_iterator):
            if column >= _MAX_RETURN_STRATEGIES:
                raise ValueError(
                    "strategy_returns strategy count exceeds the safety limit"
                )
            if strategy_count is not None and column >= strategy_count:
                raise ValueError("strategy_returns must be a rectangular matrix")
            converted.append(
                _finite_real(f"strategy_returns[{row_index}][{column}]", value)
            )

        if strategy_count is None:
            strategy_count = len(converted)
            if strategy_count < 2:
                raise ValueError(
                    "strategy_returns must contain at least two strategies"
                )
        elif len(converted) != strategy_count:
            raise ValueError("strategy_returns must be a rectangular matrix")
        if (row_index + 1) * strategy_count > _MAX_RETURN_CELLS:
            raise ValueError("strategy_returns matrix size exceeds the safety limit")
        matrix.append(tuple(converted))
    if not matrix:
        raise ValueError("strategy_returns must not be empty")
    return tuple(matrix)


def _nonannualized_sharpe(values: list[float], context: str) -> float:
    try:
        mean = fmean(values)
        deviation = stdev(values)
    except OverflowError as error:
        raise ValueError(
            f"{context} Sharpe inputs produced a non-finite statistic"
        ) from error
    if not math.isfinite(mean) or not math.isfinite(deviation):
        raise ValueError(f"{context} Sharpe inputs produced a non-finite statistic")
    if deviation == 0.0:
        raise ValueError(f"{context} Sharpe is undefined for zero sample variance")
    sharpe = mean / deviation
    if not math.isfinite(sharpe):
        raise ValueError(f"{context} Sharpe must be finite")
    return sharpe


def _strategy_sharpes(
    matrix: tuple[tuple[float, ...], ...],
    row_indices: tuple[int, ...],
    *,
    split_index: int,
    label: str,
) -> tuple[float, ...]:
    strategy_count = len(matrix[0])
    return tuple(
        _nonannualized_sharpe(
            [matrix[row][strategy] for row in row_indices],
            f"CSCV split {split_index} {label} strategy {strategy}",
        )
        for strategy in range(strategy_count)
    )


def _ascending_midrank(scores: tuple[float, ...], strategy_index: int) -> float:
    target = scores[strategy_index]
    lower_count = sum(score < target for score in scores)
    equal_count = sum(score == target for score in scores)
    return 1.0 + lower_count + (equal_count - 1.0) / 2.0


def cscv_pbo(
    strategy_returns: Iterable[Iterable[Numeric]], partitions: int
) -> CSCVPBOResult:
    """Compute CSCV logits and the probability of backtest overfitting.

    Rows are synchronous observations and columns are candidate strategies.
    ``partitions`` is the even ``S`` and rows must divide evenly into its
    contiguous blocks.  Every one of the ``C(S, S/2)`` IS combinations is
    evaluated in lexicographic order, with its complement used OOS and both
    halves restored to original row order.

    The fixed performance statistic is mean return divided by sample standard
    deviation (nonannualized Sharpe).  Each half therefore needs at least two
    observations, and a zero-variance strategy in any evaluated half raises
    ``ValueError``.  IS ties choose the lowest column index; OOS ties use
    ascending midranks.  Relative rank is ``rank / (N + 1)``, logit is
    ``log(rank_fraction / (1-rank_fraction))``, and ``pbo`` includes every
    split whose logit is exactly zero.  To bound accidental combinatorial
    exhaustion, inputs requiring more than one million splits are rejected.
    """

    subset_count = _integer_at_least("partitions", partitions, 2)
    if subset_count % 2:
        raise ValueError("partitions must be even")
    if subset_count > _MAX_CSCV_PARTITIONS:
        raise ValueError(
            "CSCV partition count exceeds the combination safety limit"
        )
    combination_count = math.comb(subset_count, subset_count // 2)
    if combination_count > _MAX_CSCV_COMBINATIONS:
        raise ValueError(
            "CSCV split count exceeds the one-million-combination safety limit"
        )

    matrix = _coerce_return_matrix(strategy_returns)

    observation_count = len(matrix)
    strategy_count = len(matrix[0])
    if observation_count % subset_count:
        raise ValueError("observation count must be divisible by partitions")
    if observation_count // 2 < 2:
        raise ValueError("each CSCV half must contain at least two observations")
    if observation_count * strategy_count * combination_count > _MAX_CSCV_WORK:
        raise ValueError("CSCV workload exceeds the safety limit")

    block_size = observation_count // subset_count
    all_blocks = tuple(range(subset_count))
    logits: list[float] = []
    selected_indices: list[int] = []
    oos_ranks: list[float] = []

    for split_index, in_sample_blocks in enumerate(
        combinations(all_blocks, subset_count // 2)
    ):
        in_sample_set = frozenset(in_sample_blocks)
        in_sample_rows = tuple(
            row
            for row in range(observation_count)
            if row // block_size in in_sample_set
        )
        out_of_sample_rows = tuple(
            row
            for row in range(observation_count)
            if row // block_size not in in_sample_set
        )
        in_sample_scores = _strategy_sharpes(
            matrix,
            in_sample_rows,
            split_index=split_index,
            label="IS",
        )
        out_of_sample_scores = _strategy_sharpes(
            matrix,
            out_of_sample_rows,
            split_index=split_index,
            label="OOS",
        )
        best_score = max(in_sample_scores)
        selected = next(
            index for index, score in enumerate(in_sample_scores) if score == best_score
        )
        rank = _ascending_midrank(out_of_sample_scores, selected)
        relative_rank = rank / (strategy_count + 1.0)
        logit = math.log(relative_rank) - math.log1p(-relative_rank)
        if not math.isfinite(logit):
            raise ValueError("CSCV logit must be finite")
        selected_indices.append(selected)
        oos_ranks.append(rank)
        logits.append(logit)

    pbo = sum(logit <= 0.0 for logit in logits) / combination_count
    return CSCVPBOResult(
        pbo=pbo,
        logits=tuple(logits),
        selected_strategy_indices=tuple(selected_indices),
        oos_ranks=tuple(oos_ranks),
        observation_count=observation_count,
        strategy_count=strategy_count,
        partitions=subset_count,
        combination_count=combination_count,
    )
