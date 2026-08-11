"""Leakage-resistant splits and deterministic bootstrap validation tools.

The helpers in this module operate on positional samples.  Callers must first
align all instruments to the same ordered observation clock.  Bootstrap paths
then reuse one index for the complete row, preserving contemporaneous
cross-instrument and cross-strategy dependence.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
import math
import random
from typing import Iterable, Iterator, Sequence

from fx_autotrade.decimal_context import fixed_decimal_context


_MAX_SAMPLE_COUNT = 10_000_000
_MAX_MATRIX_ROWS = 500_000
_MAX_MATRIX_COLUMNS = 10_000
_MAX_MATRIX_CELLS = 5_000_000
_MAX_BOOTSTRAP_WORK = 100_000_000
_MAX_WALK_FORWARD_FOLDS = 100_000


@dataclass(frozen=True, slots=True)
class IndexRange:
    """A validated half-open positional range ``[start, stop)``."""

    start: int
    stop: int

    def __post_init__(self) -> None:
        for name in ("start", "stop"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
        if self.start < 0 or self.stop < self.start:
            raise ValueError("index range must satisfy 0 <= start <= stop")

    def __len__(self) -> int:
        return self.stop - self.start

    def to_dict(self) -> dict[str, int]:
        return {"start": self.start, "stop": self.stop}


@dataclass(frozen=True, slots=True)
class FinalHoldoutSplit:
    """Development and final holdout ranges at the end of one series."""

    development: IndexRange
    purged: IndexRange
    holdout: IndexRange
    requested_fraction: str

    def __post_init__(self) -> None:
        if self.development.start != 0:
            raise ValueError("development range must start at zero")
        if not (
            self.development.stop == self.purged.start
            and self.purged.stop == self.holdout.start
        ):
            raise ValueError("development, purge, and holdout must be contiguous")
        if len(self.development) == 0 or len(self.holdout) == 0:
            raise ValueError("development and holdout ranges must be non-empty")


@dataclass(frozen=True, slots=True)
class WalkForwardFold:
    """One causal train/purge/test/embargo layout.

    ``purged`` is the interval immediately before the test set and is never
    available to training.  ``embargoed`` begins after the test set; the next
    test fold starts only after this interval.  In a later fold those samples
    may enter training once they are fully historical.
    """

    fold: int
    train: IndexRange
    purged: IndexRange
    test: IndexRange
    embargoed: IndexRange

    def __post_init__(self) -> None:
        if isinstance(self.fold, bool) or not isinstance(self.fold, int):
            raise TypeError("fold must be an integer")
        if self.fold < 0:
            raise ValueError("fold must be non-negative")
        if not (
            self.train.stop == self.purged.start
            and self.purged.stop == self.test.start
            and self.test.stop == self.embargoed.start
        ):
            raise ValueError("walk-forward ranges must be ordered and contiguous")
        if len(self.train) == 0 or len(self.test) == 0:
            raise ValueError("walk-forward train and test ranges must be non-empty")


@dataclass(frozen=True, slots=True)
class RealityCheckResult:
    """White Reality Check result using a centered stationary bootstrap."""

    observed_statistic: float
    p_value: float
    best_strategy_index: int
    mean_differentials: tuple[float, ...]
    bootstrap_samples: int
    mean_block_length: float
    seed: int


@dataclass(frozen=True, slots=True)
class BootstrapRiskResult:
    """Distribution summary for synchronously bootstrapped portfolio returns."""

    path_count: int
    horizon: int
    initial_equity: float
    distress_floor: float
    distress_probability: float
    nonpositive_equity_probability: float
    final_equity_quantiles: dict[str, float]
    max_drawdown_quantiles: dict[str, float]
    worst_final_equity: float
    worst_max_drawdown: float
    mean_block_length: float
    seed: int


def _positive_integer(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _nonnegative_integer(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def final_holdout_split(
    sample_count: int,
    *,
    holdout_fraction: Decimal = Decimal("0.20"),
    minimum_development: int = 1,
    minimum_holdout: int = 1,
    purge_size: int = 0,
) -> FinalHoldoutSplit:
    """Seal the final fraction of observations behind one fixed boundary.

    The holdout size is rounded upward so the sealed share is never smaller
    than requested.  This object defines a procedural boundary; it cannot stop
    a user with direct filesystem access from reading the underlying data.
    """

    count = _positive_integer(sample_count, "sample_count")
    min_development = _positive_integer(
        minimum_development, "minimum_development"
    )
    min_holdout = _positive_integer(minimum_holdout, "minimum_holdout")
    purge = _nonnegative_integer(purge_size, "purge_size")
    if count > _MAX_SAMPLE_COUNT:
        raise ValueError("sample_count exceeds the safety limit")
    if not isinstance(holdout_fraction, Decimal) or not holdout_fraction.is_finite():
        raise TypeError("holdout_fraction must be a finite Decimal")
    if not Decimal("0") < holdout_fraction < Decimal("1"):
        raise ValueError("holdout_fraction must be between zero and one")
    _, digits, exponent = holdout_fraction.as_tuple()
    if len(digits) > 18 or exponent < -18 or exponent > 0:
        raise ValueError("holdout_fraction has an unsafe decimal representation")

    with fixed_decimal_context():
        requested = int(
            (Decimal(count) * holdout_fraction).to_integral_value(
                rounding=ROUND_CEILING
            )
        )
        fraction_text = format(holdout_fraction, "f")
    holdout_count = max(min_holdout, requested)
    holdout_start = count - holdout_count
    development_stop = holdout_start - purge
    if development_stop < min_development:
        raise ValueError("sample_count is too small for the requested holdout")
    return FinalHoldoutSplit(
        development=IndexRange(0, development_stop),
        purged=IndexRange(development_stop, holdout_start),
        holdout=IndexRange(holdout_start, count),
        requested_fraction=fraction_text,
    )


def walk_forward_splits(
    sample_count: int,
    *,
    train_size: int,
    test_size: int,
    purge_size: int = 0,
    embargo_size: int = 0,
    step_size: int | None = None,
    anchored: bool = False,
) -> tuple[WalkForwardFold, ...]:
    """Create complete causal rolling folds using positional bar counts.

    By default the next test begins after the current test plus its embargo.
    An explicit ``step_size`` is allowed only when it is at least that large,
    preventing overlapping OOS windows or silently bypassing the embargo.
    In rolling mode each train range has exactly ``train_size`` samples;
    anchored mode expands from index zero.
    """

    count = _positive_integer(sample_count, "sample_count")
    if count > _MAX_SAMPLE_COUNT:
        raise ValueError("sample_count exceeds the safety limit")
    training = _positive_integer(train_size, "train_size")
    testing = _positive_integer(test_size, "test_size")
    purge = _nonnegative_integer(purge_size, "purge_size")
    embargo = _nonnegative_integer(embargo_size, "embargo_size")
    if not isinstance(anchored, bool):
        raise TypeError("anchored must be a bool")
    minimum_step = testing + embargo
    if step_size is None:
        step = minimum_step
    else:
        step = _positive_integer(step_size, "step_size")
        if step < minimum_step:
            raise ValueError("step_size must cover the test and embargo ranges")

    first_test_start = training + purge
    if first_test_start + testing > count:
        raise ValueError("sample_count does not contain one complete walk-forward fold")
    fold_count = ((count - first_test_start - testing) // step) + 1
    if fold_count > _MAX_WALK_FORWARD_FOLDS:
        raise ValueError("walk-forward fold count exceeds the safety limit")
    folds: list[WalkForwardFold] = []
    test_start = first_test_start
    while test_start + testing <= count:
        train_stop = test_start - purge
        train_start = 0 if anchored else train_stop - training
        if train_start < 0:
            raise ValueError("train_size and purge_size exceed available samples")
        test_stop = test_start + testing
        folds.append(
            WalkForwardFold(
                fold=len(folds),
                train=IndexRange(train_start, train_stop),
                purged=IndexRange(train_stop, test_start),
                test=IndexRange(test_start, test_stop),
                embargoed=IndexRange(test_stop, min(count, test_stop + embargo)),
            )
        )
        test_start += step
    return tuple(folds)


def _finite_matrix(
    values: Iterable[Iterable[object]], *, name: str
) -> tuple[tuple[float, ...], ...]:
    rows: list[tuple[float, ...]] = []
    width: int | None = None
    try:
        row_iterator = iter(values)
    except TypeError as exc:
        raise TypeError(f"{name} must be an iterable of numeric rows") from exc
    for row_index, raw_row in enumerate(row_iterator):
        if row_index >= _MAX_MATRIX_ROWS:
            raise ValueError(f"{name} row count exceeds the safety limit")
        if isinstance(raw_row, (str, bytes)):
            raise TypeError(f"{name}[{row_index}] must be a numeric row")
        try:
            value_iterator = iter(raw_row)
        except TypeError as exc:
            raise TypeError(f"{name}[{row_index}] must be a numeric row") from exc
        if width is not None and (row_index + 1) * width > _MAX_MATRIX_CELLS:
            raise ValueError(f"{name} matrix size exceeds the safety limit")
        converted: list[float] = []
        for column_index, raw_value in enumerate(value_iterator):
            if column_index >= _MAX_MATRIX_COLUMNS:
                raise ValueError(f"{name} column count exceeds the safety limit")
            if width is not None and column_index >= width:
                raise ValueError(f"{name} must be rectangular")
            if isinstance(raw_value, bool):
                raise TypeError(
                    f"{name}[{row_index}][{column_index}] must be numeric"
                )
            try:
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise TypeError(
                    f"{name}[{row_index}][{column_index}] must be numeric"
                ) from exc
            if not math.isfinite(value):
                raise ValueError(
                    f"{name}[{row_index}][{column_index}] must be finite"
                )
            converted.append(value)
        row = tuple(converted)
        if not row:
            raise ValueError(f"{name} rows must not be empty")
        if width is None:
            width = len(row)
        elif len(row) != width:
            raise ValueError(f"{name} must be rectangular")
        rows.append(row)
        if width > _MAX_MATRIX_COLUMNS or len(rows) * width > _MAX_MATRIX_CELLS:
            raise ValueError(f"{name} matrix size exceeds the safety limit")
    if not rows:
        raise ValueError(f"{name} must not be empty")
    return tuple(rows)


def stationary_bootstrap_indices(
    sample_count: int,
    *,
    path_count: int,
    mean_block_length: float,
    seed: int,
    path_length: int | None = None,
) -> Iterator[tuple[int, ...]]:
    """Yield Politis–Romano stationary-bootstrap index paths.

    Every path has ``path_length`` positions (or ``sample_count`` when it is
    omitted).  A block restarts from a
    uniformly sampled row with probability ``1 / mean_block_length``;
    otherwise the prior row advances by one with circular wraparound.  Apply
    each index to an entire synchronous row, never independently by column.
    """

    count = _positive_integer(sample_count, "sample_count")
    paths = _positive_integer(path_count, "path_count")
    output_length = (
        count
        if path_length is None
        else _positive_integer(path_length, "path_length")
    )
    if count > _MAX_SAMPLE_COUNT or paths > 1_000_000:
        raise ValueError("stationary bootstrap dimension exceeds the safety limit")
    if output_length > _MAX_SAMPLE_COUNT or paths * output_length > _MAX_BOOTSTRAP_WORK:
        raise ValueError("stationary bootstrap workload exceeds the safety limit")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise TypeError("seed must be an integer")
    if isinstance(mean_block_length, bool):
        raise TypeError("mean_block_length must be numeric")
    try:
        block_length = float(mean_block_length)
    except (TypeError, ValueError, OverflowError) as exc:
        raise TypeError("mean_block_length must be numeric") from exc
    if not math.isfinite(block_length) or not 1 <= block_length <= count:
        raise ValueError("mean_block_length must be between 1 and sample_count")

    restart_probability = 1.0 / block_length
    generator = random.Random(seed)
    for _ in range(paths):
        current = generator.randrange(count)
        indices = [current]
        for _ in range(1, output_length):
            if generator.random() < restart_probability:
                current = generator.randrange(count)
            else:
                current = (current + 1) % count
            indices.append(current)
        yield tuple(indices)


def white_reality_check(
    performance_differentials: Sequence[Sequence[object]],
    *,
    bootstrap_samples: int = 10_000,
    mean_block_length: float = 10.0,
    seed: int = 0,
) -> RealityCheckResult:
    """Test whether the best rule beats a zero-differential benchmark.

    Rows are synchronous observations and columns are candidate strategies'
    net performance differentials versus one benchmark.  The observed test
    statistic is ``max_j sqrt(T) * mean_j``.  Bootstrap samples are centered
    by each strategy's observed mean and use one stationary-bootstrap index
    path across every column.  The reported p-value uses the conservative
    plus-one correction ``(exceedances + 1) / (B + 1)``.
    """

    matrix = _finite_matrix(
        performance_differentials, name="performance_differentials"
    )
    if len(matrix) < 2:
        raise ValueError("performance_differentials requires at least two rows")
    samples = _positive_integer(bootstrap_samples, "bootstrap_samples")
    row_count = len(matrix)
    column_count = len(matrix[0])
    if samples > 100_000 or samples * row_count * column_count > _MAX_BOOTSTRAP_WORK:
        raise ValueError("Reality Check workload exceeds the safety limit")
    means = tuple(
        math.fsum(row[column] for row in matrix) / row_count
        for column in range(column_count)
    )
    best_index = max(range(column_count), key=lambda column: means[column])
    scale = math.sqrt(row_count)
    observed = scale * means[best_index]

    exceedances = 0
    for indices in stationary_bootstrap_indices(
        row_count,
        path_count=samples,
        mean_block_length=mean_block_length,
        seed=seed,
    ):
        bootstrap_max = max(
            scale
            * (
                math.fsum(
                    matrix[index][column] - means[column] for index in indices
                )
                / row_count
            )
            for column in range(column_count)
        )
        if bootstrap_max >= observed:
            exceedances += 1
    p_value = (exceedances + 1) / (samples + 1)
    return RealityCheckResult(
        observed_statistic=observed,
        p_value=p_value,
        best_strategy_index=best_index,
        mean_differentials=means,
        bootstrap_samples=samples,
        mean_block_length=float(mean_block_length),
        seed=seed,
    )


def _numeric(value: object, name: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be numeric")
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise TypeError(f"{name} must be numeric") from exc
    if not math.isfinite(converted):
        raise ValueError(f"{name} must be finite")
    return converted


def _nearest_rank(values: list[float], probability: float) -> float:
    if not values:
        raise ValueError("quantile values must not be empty")
    ordered = sorted(values)
    rank = max(1, math.ceil(probability * len(ordered)))
    return ordered[rank - 1]


def bootstrap_portfolio_risk(
    synchronous_returns: Sequence[Sequence[object]],
    *,
    weights: Sequence[object],
    initial_equity: object,
    distress_floor: object,
    path_count: int = 10_000,
    horizon: int | None = None,
    mean_block_length: float = 10.0,
    seed: int = 0,
) -> BootstrapRiskResult:
    """Estimate equity and drawdown risk without breaking row dependence.

    ``synchronous_returns`` contains simple fractional returns: rows are
    aligned observation times and columns are instruments or strategies.
    Portfolio return is the fixed weighted sum of each complete row.  Once a
    path first reaches ``distress_floor`` it stops trading and keeps that
    equity, matching a fail-closed capital rule.  The default 10,000 paths is
    the Phase 3 minimum; callers should pre-register every seed and setting.
    """

    matrix = _finite_matrix(synchronous_returns, name="synchronous_returns")
    if len(matrix) < 2:
        raise ValueError("synchronous_returns requires at least two rows")
    if isinstance(weights, (str, bytes)):
        raise TypeError("weights must be a numeric sequence")
    try:
        weight_iterator = iter(weights)
    except TypeError as exc:
        raise TypeError("weights must be a numeric sequence") from exc
    converted_weight_values: list[float] = []
    matrix_width = len(matrix[0])
    for index, value in enumerate(weight_iterator):
        if index >= matrix_width:
            raise ValueError("weights must match the return-matrix column count")
        converted_weight_values.append(_numeric(value, f"weights[{index}]"))
    converted_weights = tuple(converted_weight_values)
    if len(converted_weights) != len(matrix[0]):
        raise ValueError("weights must match the return-matrix column count")
    if not any(weight != 0 for weight in converted_weights):
        raise ValueError("at least one portfolio weight must be non-zero")
    starting_equity = _numeric(initial_equity, "initial_equity")
    floor = _numeric(distress_floor, "distress_floor")
    if starting_equity <= 0:
        raise ValueError("initial_equity must be positive")
    if floor < 0 or floor >= starting_equity:
        raise ValueError("distress_floor must be non-negative and below initial_equity")
    paths = _positive_integer(path_count, "path_count")
    path_horizon = (
        len(matrix) if horizon is None else _positive_integer(horizon, "horizon")
    )
    if paths > 1_000_000 or path_horizon > 10_000_000:
        raise ValueError("bootstrap path_count or horizon exceeds the safety limit")
    if paths * path_horizon > _MAX_BOOTSTRAP_WORK:
        raise ValueError("bootstrap path workload exceeds the safety limit")

    portfolio_return_values: list[float] = []
    for row_index, row in enumerate(matrix):
        try:
            portfolio_return = math.fsum(
                value * weight for value, weight in zip(row, converted_weights)
            )
        except OverflowError as exc:
            raise ValueError(
                f"portfolio return at row {row_index} is not finite"
            ) from exc
        if not math.isfinite(portfolio_return):
            raise ValueError(f"portfolio return at row {row_index} is not finite")
        portfolio_return_values.append(portfolio_return)
    portfolio_returns = tuple(portfolio_return_values)
    final_equities: list[float] = []
    max_drawdowns: list[float] = []
    distress_count = 0
    nonpositive_count = 0
    for indices in stationary_bootstrap_indices(
        len(portfolio_returns),
        path_count=paths,
        mean_block_length=mean_block_length,
        seed=seed,
        path_length=path_horizon,
    ):
        equity = starting_equity
        peak = starting_equity
        max_drawdown = 0.0
        distressed = False
        nonpositive = False
        for index in indices:
            equity *= 1.0 + portfolio_returns[index]
            if not math.isfinite(equity):
                raise ValueError("bootstrapped equity became non-finite")
            peak = max(peak, equity)
            drawdown = (peak - equity) / peak
            max_drawdown = max(max_drawdown, drawdown)
            if equity <= 0:
                nonpositive = True
            if equity <= floor:
                distressed = True
                break
        final_equities.append(equity)
        max_drawdowns.append(max_drawdown)
        distress_count += int(distressed)
        nonpositive_count += int(nonpositive)

    labels = (("p01", 0.01), ("p05", 0.05), ("p50", 0.50), ("p95", 0.95), ("p99", 0.99))
    return BootstrapRiskResult(
        path_count=paths,
        horizon=path_horizon,
        initial_equity=starting_equity,
        distress_floor=floor,
        distress_probability=distress_count / paths,
        nonpositive_equity_probability=nonpositive_count / paths,
        final_equity_quantiles={
            label: _nearest_rank(final_equities, probability)
            for label, probability in labels
        },
        max_drawdown_quantiles={
            label: _nearest_rank(max_drawdowns, probability)
            for label, probability in labels
        },
        worst_final_equity=min(final_equities),
        worst_max_drawdown=max(max_drawdowns),
        mean_block_length=float(mean_block_length),
        seed=seed,
    )
