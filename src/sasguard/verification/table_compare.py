"""Compare any SAS output table with its translated counterpart.

This is the general front door to the same policy-driven comparator that judges the CMS
pipeline. It needs no release configuration: two tables, the columns that identify a row
(or none, to compare rows in order), and numeric tolerances.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict

from sasguard.columns import resolve_column_name
from sasguard.data import ArtifactFormat, LoadedArtifact, load_keyed_artifact, text_columns
from sasguard.verification.artifact import ArtifactComparison
from sasguard.verification.comparator import ComparisonInputError, compare_artifacts
from sasguard.verification.policy import (
    ArtifactComparisonPolicy,
    ColumnComparisonPolicy,
    ComparisonKind,
    NumericTolerance,
)

ROW_KEY = "__SASGUARD_ROW"
DEFAULT_TOLERANCE = 1e-12
DETAILED_COLUMNS = 25

Key = tuple[str, ...]


class ColumnDifference(BaseModel):
    """How one column differs, with the first differing row in SAS order."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    column: str
    mismatched_cells: int
    missingness_mismatches: int
    max_abs_error: float | None = None
    first_key: str | None = None
    expected_value: str | None = None
    actual_value: str | None = None


class FirstDifference(BaseModel):
    """The first thing to look at when the tables disagree."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["missing_column", "extra_column", "missing_row", "extra_row", "value"]
    column: str | None = None
    key: str | None = None
    expected_value: str | None = None
    actual_value: str | None = None

    def describe(self) -> str:
        if self.kind == "missing_column":
            return f"column {self.column} is in the SAS output but not in the other table"
        if self.kind == "extra_column":
            return f"column {self.column} is in the other table but not in the SAS output"
        row = (
            self.key if self.key is not None and self.key.startswith("row ") else f"row {self.key}"
        )
        if self.kind == "missing_row":
            return f"{row} is in the SAS output but not in the other table"
        if self.kind == "extra_row":
            return f"{row} is in the other table but not in the SAS output"
        if self.key is None:
            return f"column {self.column} differs"
        return (
            f"column {self.column} at {self.key}: SAS has {self.expected_value}, "
            f"the other table has {self.actual_value}"
        )


class TableComparison(BaseModel):
    """Machine-readable result of ``sasguard compare``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    expected: str
    actual: str
    keys: list[str]
    row_order: bool
    ignored_columns: list[str]
    columns_compared: int
    policy: dict[str, object]
    comparison: ArtifactComparison
    column_differences: list[ColumnDifference]
    first_difference: FirstDifference | None


def build_policy(
    keys: Sequence[str] = (),
    *,
    absolute: float = DEFAULT_TOLERANCE,
    relative: float = DEFAULT_TOLERANCE,
    column_tolerances: dict[str, float] | None = None,
    exact_columns: Sequence[str] = (),
) -> ArtifactComparisonPolicy:
    """Build a comparison policy from plain options; no keys means compare rows in order."""
    tolerances = column_tolerances or {}
    clash = {name.casefold() for name in tolerances} & {name.casefold() for name in exact_columns}
    if clash:
        names = ", ".join(sorted(clash))
        raise ValueError(f"a column cannot be both exact and toleranced: {names}")
    rules = [ColumnComparisonPolicy(name=name, kind=ComparisonKind.EXACT) for name in exact_columns]
    rules += [
        ColumnComparisonPolicy(
            name=name,
            kind=ComparisonKind.NUMERIC,
            tolerance=NumericTolerance(absolute=value, relative=relative),
        )
        for name, value in tolerances.items()
    ]
    return ArtifactComparisonPolicy(
        keys=tuple(keys) or (ROW_KEY,),
        default_numeric_tolerance=NumericTolerance(absolute=absolute, relative=relative),
        columns=tuple(rules),
    )


def load_policy(path: Path) -> ArtifactComparisonPolicy:
    """Read a saved comparison policy (the JSON that ``--save-policy`` writes)."""
    return ArtifactComparisonPolicy.model_validate_json(path.read_text(encoding="utf-8"))


def _load_pair(
    expected_path: Path, actual_path: Path, keys: Sequence[str]
) -> tuple[LoadedArtifact, LoadedArtifact]:
    """Load both tables, reading CSV columns as text wherever the SAS side holds text."""
    expected = load_keyed_artifact(expected_path, keys)
    if expected.format is ArtifactFormat.SAS7BDAT:
        return expected, load_keyed_artifact(actual_path, keys, text=text_columns(expected))
    actual = load_keyed_artifact(actual_path, keys)
    if actual.format is ArtifactFormat.SAS7BDAT:
        expected = load_keyed_artifact(expected_path, keys, text=text_columns(actual))
    return expected, actual


def _row_order(policy: ArtifactComparisonPolicy) -> bool:
    return policy.keys == (ROW_KEY,)


def _drop(artifact: LoadedArtifact, ignored: Sequence[str]) -> LoadedArtifact:
    present = [name for name in ignored if name in artifact.frame.columns]
    return replace(artifact, frame=artifact.frame.drop(columns=present)) if present else artifact


def _with_row_numbers(artifact: LoadedArtifact, width: int) -> LoadedArtifact:
    numbers = [str(position).zfill(width) for position in range(1, artifact.row_count + 1)]
    frame = artifact.frame.assign(**{ROW_KEY: pd.array(numbers, dtype="string")})
    return replace(artifact, frame=frame, key_column=ROW_KEY)


def _resolve_ignored(
    ignored: Sequence[str], expected: LoadedArtifact, actual: LoadedArtifact
) -> list[str]:
    names = list(expected.frame.columns) + [
        column for column in actual.frame.columns if column not in expected.frame.columns
    ]
    resolved: list[str] = []
    for name in ignored:
        try:
            resolved.append(resolve_column_name(name, names))
        except (KeyError, ValueError) as error:
            raise ValueError(f"--ignore column is in neither table: {name}") from error
    return resolved


def _display(value: object) -> str:
    if value is None or value is pd.NA or (isinstance(value, float) and math.isnan(value)):
        return "missing"
    if isinstance(value, float):
        return format(value, ".17g")
    return str(value)


def _render_key(key: Key, names: tuple[str, ...], row_order: bool) -> str:
    if row_order:
        return f"row {int(key[0])}"
    if len(key) == 1:
        return f"{names[0]}={key[0]}"
    return ", ".join(f"{name}={value}" for name, value in zip(names, key, strict=True))


def _key_columns(artifact: LoadedArtifact, keys: tuple[str, ...]) -> list[str]:
    return [resolve_column_name(name, list(artifact.frame.columns)) for name in keys]


def _key_tuples(artifact: LoadedArtifact, columns: list[str]) -> list[Key]:
    return [tuple(values) for values in artifact.frame.loc[:, columns].itertuples(index=False)]


def _first_bad_key(
    expected: LoadedArtifact,
    actual: LoadedArtifact,
    expected_keys: list[Key],
    actual_keys: list[Key],
    fails: Callable[[LoadedArtifact, LoadedArtifact], bool],
) -> Key | None:
    """Binary-search the first SAS-order row that the comparator rejects."""
    shared = set(actual_keys)
    order = [key for key in expected_keys if key in shared]

    def failing(count: int) -> bool:
        chosen = set(order[:count])
        subset_expected = expected.frame[[key in chosen for key in expected_keys]]
        subset_actual = actual.frame[[key in chosen for key in actual_keys]]
        return fails(replace(expected, frame=subset_expected), replace(actual, frame=subset_actual))

    if not order or not failing(len(order)):
        return None
    low, high = 1, len(order)
    while low < high:
        middle = (low + high) // 2
        if failing(middle):
            high = middle
        else:
            low = middle + 1
    return order[low - 1]


def _column_policy(policy: ArtifactComparisonPolicy, column: str) -> ArtifactComparisonPolicy:
    rules = tuple(rule for rule in policy.columns if rule.name.casefold() == column.casefold())
    return policy.model_copy(update={"columns": rules})


def _column_difference(
    column: str,
    expected: LoadedArtifact,
    actual: LoadedArtifact,
    policy: ArtifactComparisonPolicy,
    locate: bool,
) -> ColumnDifference:
    expected_keys = _key_columns(expected, policy.keys)
    actual_keys = _key_columns(actual, policy.keys)
    actual_column = resolve_column_name(column, list(actual.frame.columns))
    narrow_expected = replace(expected, frame=expected.frame.loc[:, [*expected_keys, column]])
    narrow_actual = replace(actual, frame=actual.frame.loc[:, [*actual_keys, actual_column]])
    column_policy = _column_policy(policy, column)

    def compare(e: LoadedArtifact, a: LoadedArtifact) -> ArtifactComparison:
        return compare_artifacts(a, e, artifact=column, policy=column_policy)

    whole = compare(narrow_expected, narrow_actual)
    difference = ColumnDifference(
        column=column,
        mismatched_cells=whole.mismatched_cells,
        missingness_mismatches=whole.missingness_mismatches,
        max_abs_error=whole.max_abs_error,
    )
    if not locate:
        return difference
    expected_tuples = _key_tuples(narrow_expected, expected_keys)
    actual_tuples = _key_tuples(narrow_actual, actual_keys)
    key = _first_bad_key(
        narrow_expected,
        narrow_actual,
        expected_tuples,
        actual_tuples,
        lambda e, a: column in compare(e, a).mismatched_columns,
    )
    if key is None:
        return difference
    expected_value = expected.frame[column].iloc[expected_tuples.index(key)]
    actual_value = actual.frame[actual_column].iloc[actual_tuples.index(key)]
    return difference.model_copy(
        update={
            "first_key": _render_key(key, policy.keys, _row_order(policy)),
            "expected_value": _display(expected_value),
            "actual_value": _display(actual_value),
        }
    )


def _first_difference(
    comparison: ArtifactComparison,
    differences: list[ColumnDifference],
    policy: ArtifactComparisonPolicy,
) -> FirstDifference | None:
    if comparison.missing_columns:
        return FirstDifference(kind="missing_column", column=comparison.missing_columns[0])
    if comparison.extra_columns:
        return FirstDifference(kind="extra_column", column=comparison.extra_columns[0])

    def row_label(rendered: str) -> str:
        if _row_order(policy):
            return f"row {int(rendered)}"
        if len(policy.keys) == 1:
            return f"{policy.keys[0]}={rendered}"
        payload = json.loads(rendered)
        return ", ".join(f"{name}={value}" for name, value in payload.items())

    if comparison.missing_keys:
        return FirstDifference(kind="missing_row", key=row_label(comparison.missing_keys[0]))
    if comparison.extra_keys:
        return FirstDifference(kind="extra_row", key=row_label(comparison.extra_keys[0]))
    if differences:
        first = differences[0]
        return FirstDifference(
            kind="value",
            column=first.column,
            key=first.first_key,
            expected_value=first.expected_value,
            actual_value=first.actual_value,
        )
    return None


def compare_tables(
    expected_path: Path,
    actual_path: Path,
    policy: ArtifactComparisonPolicy,
    *,
    ignore: Sequence[str] = (),
) -> TableComparison:
    """Compare a trusted SAS output with another table under ``policy``.

    Raises ``ValueError`` (including ``ComparisonInputError``) when the tables cannot be
    aligned, for example when a key column is missing or a key value repeats.
    """
    row_order = _row_order(policy)
    keys = () if row_order else policy.keys
    expected, actual = _load_pair(expected_path, actual_path, keys)
    ignored = _resolve_ignored(ignore, expected, actual)
    if any(name.casefold() in {key.casefold() for key in keys} for name in ignored):
        raise ValueError("a key column cannot be ignored")
    expected, actual = _drop(expected, ignored), _drop(actual, ignored)
    if row_order:
        width = len(str(max(expected.row_count, actual.row_count, 1)))
        expected, actual = _with_row_numbers(expected, width), _with_row_numbers(actual, width)

    try:
        comparison = compare_artifacts(actual, expected, artifact=expected_path.name, policy=policy)
        differences = [
            _column_difference(column, expected, actual, policy, locate=position < DETAILED_COLUMNS)
            for position, column in enumerate(comparison.mismatched_columns)
        ]
    except ComparisonInputError as error:
        message = str(error)
        if "duplicate comparison-key" in message:
            message += "; add another --key column so each row is identified once"
        raise ComparisonInputError(message) from error

    key_names = {name.casefold() for name in policy.keys}
    columns_compared = sum(
        1
        for column in expected.frame.columns
        if column.casefold() not in key_names
        and column.casefold() in {name.casefold() for name in actual.frame.columns}
    )
    return TableComparison(
        passed=comparison.passed,
        expected=str(expected_path),
        actual=str(actual_path),
        keys=list(keys),
        row_order=row_order,
        ignored_columns=ignored,
        columns_compared=columns_compared,
        policy=policy.model_dump(mode="json"),
        comparison=comparison,
        column_differences=differences,
        first_difference=_first_difference(comparison, differences, policy),
    )


def _tolerance_text(policy: ArtifactComparisonPolicy) -> str:
    tolerance = policy.default_numeric_tolerance
    return f"absolute {tolerance.absolute:g}, relative {tolerance.relative:g}"


def summary_lines(result: TableComparison) -> list[str]:
    """Plain-language lines for the terminal."""
    comparison = result.comparison
    keyed = "rows compared in order" if result.row_order else f"key {', '.join(result.keys)}"
    policy = ArtifactComparisonPolicy.model_validate(result.policy)
    if result.passed:
        return [
            f"MATCH: {comparison.expected_rows:,} rows and {result.columns_compared} columns agree "
            f"({keyed}; numeric tolerance {_tolerance_text(policy)}).",
        ]
    lines = ["DIFFERENT"]
    if result.first_difference is not None:
        lines.append(f"First difference: {result.first_difference.describe()}")
    lines.append(
        f"Rows: SAS {comparison.expected_rows:,}, other {comparison.actual_rows:,}; "
        f"{len(comparison.missing_keys):,} missing, {len(comparison.extra_keys):,} extra."
    )
    if comparison.missing_columns:
        lines.append(f"Missing columns: {', '.join(comparison.missing_columns)}")
    if comparison.extra_columns:
        lines.append(f"Extra columns: {', '.join(comparison.extra_columns)}")
    for difference in result.column_differences:
        lines.append(f"  {difference.column}: {difference.mismatched_cells:,} cells differ")
    return lines


def _cell(text: str | None) -> str:
    return "" if text is None else text.replace("|", "\\|")


def render_table_comparison(result: TableComparison) -> str:
    """A Markdown report of one comparison."""
    comparison = result.comparison
    policy = ArtifactComparisonPolicy.model_validate(result.policy)
    status = "MATCH" if result.passed else "DIFFERENT"
    keyed = "compared in order (no key)" if result.row_order else ", ".join(result.keys)
    lines = [
        f"# Table comparison: {status}",
        "",
        "| | |",
        "|---|---|",
        f"| SAS output | `{_cell(result.expected)}` |",
        f"| Compared with | `{_cell(result.actual)}` |",
        f"| Rows identified by | {_cell(keyed)} |",
        f"| Numeric tolerance | {_tolerance_text(policy)} |",
        f"| Rows | SAS {comparison.expected_rows:,}, other {comparison.actual_rows:,} |",
        f"| Columns compared | {result.columns_compared} |",
    ]
    if policy.columns:
        rules = "; ".join(
            f"{rule.name}: exact"
            if rule.kind is ComparisonKind.EXACT
            else f"{rule.name}: absolute {rule.tolerance.absolute:g}"
            if rule.tolerance is not None
            else f"{rule.name}: numeric"
            for rule in policy.columns
        )
        lines.append(f"| Column rules | {_cell(rules)} |")
    if result.ignored_columns:
        lines.append(f"| Ignored columns | {_cell(', '.join(result.ignored_columns))} |")
    if result.first_difference is not None:
        lines += ["", f"**First difference:** {_cell(result.first_difference.describe())}"]
    if comparison.missing_columns or comparison.extra_columns:
        lines += ["", "## Columns", ""]
        if comparison.missing_columns:
            lines.append(f"- Only in the SAS output: {', '.join(comparison.missing_columns)}")
        if comparison.extra_columns:
            lines.append(f"- Only in the other table: {', '.join(comparison.extra_columns)}")
    if comparison.missing_keys or comparison.extra_keys:
        lines += [
            "",
            "## Rows",
            "",
            f"- Only in the SAS output: {len(comparison.missing_keys):,}",
            f"- Only in the other table: {len(comparison.extra_keys):,}",
        ]
    if result.column_differences:
        lines += [
            "",
            "## Values",
            "",
            "| Column | Cells that differ | Missing on one side | Largest difference "
            "| First row | SAS value | Other value |",
            "|---|---:|---:|---:|---|---|---|",
        ]
        for difference in result.column_differences:
            largest = "" if difference.max_abs_error is None else f"{difference.max_abs_error:.3g}"
            lines.append(
                f"| {_cell(difference.column)} | {difference.mismatched_cells:,} "
                f"| {difference.missingness_mismatches:,} | {largest} "
                f"| {_cell(difference.first_key)} | {_cell(difference.expected_value)} "
                f"| {_cell(difference.actual_value)} |"
            )
    lines += [
        "",
        "Missing values match only missing values. Key columns are compared as text, so "
        "leading zeros count.",
        "",
    ]
    return "\n".join(lines)
