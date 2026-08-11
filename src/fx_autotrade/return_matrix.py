"""Strict, bounded loading of synchronous candidate-return CSV files.

The format intentionally has no CSV quoting or escaping rules::

    timestamp,candidate-a,candidate-b
    2026-01-01T00:00:00Z,0.001,-0.002

Every source byte read from the opened file is included in ``sha256``.  The
parser works one physical line at a time and enforces its resource limits while
streaming, rather than first materializing an attacker-controlled file.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import os
from os import PathLike
from pathlib import Path
import re
import stat
import unicodedata


_MAX_FILE_BYTES = 64 * 1024 * 1024
_MAX_PHYSICAL_LINE_BYTES = 1024 * 1024
_MAX_DATA_ROWS = 500_000
_MAX_CANDIDATE_COLUMNS = 10_000
_MAX_MATRIX_CELLS = 5_000_000
_MAX_CANDIDATE_NAME_CHARACTERS = 256
_READ_CHUNK_BYTES = 64 * 1024

# Keep Decimal construction and later conversion to binary floating point
# bounded.  Scientific notation, a leading plus sign, leading integer zeroes,
# and a decimal point without digits on both sides are deliberately excluded.
_PLAIN_RETURN_RE = re.compile(
    r"-?(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,18})?\Z"
)


class ReturnMatrixError(ValueError):
    """Raised when a return-matrix source cannot be loaded safely."""


@dataclass(frozen=True, slots=True)
class ReturnMatrix:
    """An immutable snapshot of one synchronous return matrix."""

    candidate_names: tuple[str, ...]
    timestamps: tuple[datetime, ...]
    returns: tuple[tuple[Decimal, ...], ...]
    sha256: str
    row_count: int


def _same_opened_file(left: os.stat_result, right: os.stat_result) -> bool:
    """Compare identity and mutation-relevant metadata where available."""

    return (
        left.st_dev == right.st_dev
        and left.st_ino == right.st_ino
        and left.st_size == right.st_size
        and left.st_mtime_ns == right.st_mtime_ns
    )


def _decode_line(line: bytes, row_number: int) -> str:
    try:
        return line.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ReturnMatrixError(
            f"physical row {row_number}: input must be valid UTF-8"
        ) from exc


def _validate_candidate_names(cells: list[str]) -> tuple[str, ...]:
    if not cells or cells[0] != "timestamp":
        raise ReturnMatrixError("header must begin exactly with 'timestamp'")
    names = cells[1:]
    if len(names) < 2:
        raise ReturnMatrixError("header must contain at least two candidates")
    if len(names) > _MAX_CANDIDATE_COLUMNS:
        raise ReturnMatrixError("candidate column count exceeds the safety limit")

    seen: set[str] = set()
    for index, name in enumerate(names, start=1):
        if not name or name != name.strip():
            raise ReturnMatrixError(
                f"candidate {index} must be non-empty trimmed text"
            )
        if len(name) > _MAX_CANDIDATE_NAME_CHARACTERS:
            raise ReturnMatrixError(
                f"candidate {index} name exceeds the safety limit"
            )
        if any(
            unicodedata.category(character) in {"Cc", "Cf"}
            for character in name
        ):
            raise ReturnMatrixError(
                f"candidate {index} must not contain control or format characters"
            )
        if name == "timestamp":
            raise ReturnMatrixError("'timestamp' is reserved for the time column")
        if name in seen:
            raise ReturnMatrixError("candidate names must be unique")
        seen.add(name)
    return tuple(names)


def _parse_timestamp(value: str, row_number: int) -> datetime:
    if not value.endswith("Z"):
        raise ReturnMatrixError(
            f"row {row_number}: timestamp must be canonical UTC ending in Z"
        )
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ReturnMatrixError(
            f"row {row_number}: timestamp is not a valid ISO 8601 value"
        ) from exc
    if parsed.utcoffset() != timedelta(0):
        raise ReturnMatrixError(f"row {row_number}: timestamp must be UTC")
    canonical = parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if value != canonical:
        raise ReturnMatrixError(
            f"row {row_number}: timestamp is not canonically formatted"
        )
    return parsed


def _parse_return(value: str, row_number: int, column_number: int) -> Decimal:
    if _PLAIN_RETURN_RE.fullmatch(value) is None:
        raise ReturnMatrixError(
            f"row {row_number}, column {column_number}: return must be a bounded "
            "plain decimal"
        )
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:  # Defensive: the regular expression is stricter.
        raise ReturnMatrixError(
            f"row {row_number}, column {column_number}: invalid decimal return"
        ) from exc
    if not parsed.is_finite():
        raise ReturnMatrixError(
            f"row {row_number}, column {column_number}: return must be finite"
        )
    return parsed


class _StreamingParser:
    def __init__(self) -> None:
        self.candidate_names: tuple[str, ...] | None = None
        self.timestamps: list[datetime] = []
        self.returns: list[tuple[Decimal, ...]] = []
        self.previous_timestamp: datetime | None = None
        self.physical_row_number = 0

    def consume(self, line: bytes) -> None:
        self.physical_row_number += 1
        row_number = self.physical_row_number
        if len(line) > _MAX_PHYSICAL_LINE_BYTES:
            raise ReturnMatrixError(
                f"physical row {row_number} exceeds the line safety limit"
            )
        if not line:
            raise ReturnMatrixError(f"physical row {row_number}: blank rows are forbidden")

        text = _decode_line(line, row_number)
        cells = text.split(",")
        if self.candidate_names is None:
            self.candidate_names = _validate_candidate_names(cells)
            return

        candidate_count = len(self.candidate_names)
        if len(cells) != candidate_count + 1:
            raise ReturnMatrixError(
                f"row {row_number}: expected {candidate_count + 1} columns, "
                f"got {len(cells)}"
            )
        next_row_count = len(self.timestamps) + 1
        if next_row_count > _MAX_DATA_ROWS:
            raise ReturnMatrixError("data row count exceeds the safety limit")
        if next_row_count * candidate_count > _MAX_MATRIX_CELLS:
            raise ReturnMatrixError("return matrix cell count exceeds the safety limit")

        timestamp = _parse_timestamp(cells[0], row_number)
        if self.previous_timestamp is not None and timestamp <= self.previous_timestamp:
            raise ReturnMatrixError(
                f"row {row_number}: timestamps must be strictly increasing"
            )
        row = tuple(
            _parse_return(value, row_number, column_number)
            for column_number, value in enumerate(cells[1:], start=2)
        )
        self.timestamps.append(timestamp)
        self.returns.append(row)
        self.previous_timestamp = timestamp

    def finish(self, digest: str) -> ReturnMatrix:
        if self.candidate_names is None:
            raise ReturnMatrixError("return matrix must not be empty")
        if not self.timestamps:
            raise ReturnMatrixError("return matrix must contain at least one data row")
        return ReturnMatrix(
            candidate_names=self.candidate_names,
            timestamps=tuple(self.timestamps),
            returns=tuple(self.returns),
            sha256=digest,
            row_count=len(self.timestamps),
        )


def _consume_complete_lines(buffer: bytearray, parser: _StreamingParser) -> None:
    while True:
        newline_index = buffer.find(b"\n")
        if newline_index < 0:
            break
        raw_line = bytes(buffer[:newline_index])
        del buffer[: newline_index + 1]
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if b"\r" in raw_line:
            raise ReturnMatrixError("bare carriage returns are forbidden")
        parser.consume(raw_line)


def _load_return_matrix_csv(path: Path) -> ReturnMatrix:
    requested_stat = path.stat()
    if not stat.S_ISREG(requested_stat.st_mode):
        raise ReturnMatrixError("return matrix path must name a regular file")
    if requested_stat.st_size > _MAX_FILE_BYTES:
        raise ReturnMatrixError("return matrix file exceeds the size safety limit")

    parser = _StreamingParser()
    digest = hashlib.sha256()
    buffer = bytearray()
    bytes_read = 0

    with path.open("rb") as handle:
        opened_stat = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened_stat.st_mode):
            raise ReturnMatrixError("return matrix path must name a regular file")
        if not _same_opened_file(requested_stat, opened_stat):
            raise ReturnMatrixError("return matrix changed before it could be opened")
        if opened_stat.st_size > _MAX_FILE_BYTES:
            raise ReturnMatrixError("return matrix file exceeds the size safety limit")

        first_chunk = True
        while True:
            chunk = handle.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            if first_chunk:
                first_chunk = False
                if chunk.startswith(b"\xef\xbb\xbf"):
                    raise ReturnMatrixError("UTF-8 byte-order marks are forbidden")
            if b'"' in chunk:
                raise ReturnMatrixError("CSV quotes and embedded quoted lines are forbidden")
            bytes_read += len(chunk)
            if bytes_read > _MAX_FILE_BYTES:
                raise ReturnMatrixError("return matrix file exceeds the size safety limit")
            digest.update(chunk)
            buffer.extend(chunk)
            _consume_complete_lines(buffer, parser)

            # A maximum-sized CRLF line may temporarily retain its trailing CR.
            if len(buffer) > _MAX_PHYSICAL_LINE_BYTES + 1 or (
                len(buffer) == _MAX_PHYSICAL_LINE_BYTES + 1
                and not buffer.endswith(b"\r")
            ):
                raise ReturnMatrixError("physical line exceeds the line safety limit")

        if buffer:
            if b"\r" in buffer:
                raise ReturnMatrixError("bare carriage returns are forbidden")
            parser.consume(bytes(buffer))

        final_opened_stat = os.fstat(handle.fileno())
        if (
            bytes_read != opened_stat.st_size
            or not _same_opened_file(opened_stat, final_opened_stat)
        ):
            raise ReturnMatrixError("return matrix changed while it was being read")

    final_path_stat = path.stat()
    if not _same_opened_file(opened_stat, final_path_stat):
        raise ReturnMatrixError("return matrix path changed while it was being read")
    return parser.finish(digest.hexdigest())


def load_return_matrix_csv(path: str | PathLike[str]) -> ReturnMatrix:
    """Load and authenticate a strict synchronous return-matrix CSV file.

    All expected input, decoding, parsing, and filesystem failures are
    normalized to :class:`ReturnMatrixError`.  The returned digest covers the
    exact bytes parsed from the same opened file handle.
    """

    try:
        return _load_return_matrix_csv(Path(path))
    except ReturnMatrixError:
        raise
    except (OSError, TypeError, ValueError, OverflowError) as exc:
        raise ReturnMatrixError(f"could not load return matrix: {exc}") from exc
