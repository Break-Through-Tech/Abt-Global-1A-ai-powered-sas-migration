"""Read CSV and SAS7BDAT artifacts without changing identifier semantics."""

from __future__ import annotations

import csv
import datetime
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import pandas as pd
import pyreadstat

from sasguard.columns import resolve_column_name


class ArtifactFormat(StrEnum):
    """Artifact formats supported by the canonical loader."""

    CSV = "csv"
    SAS7BDAT = "sas7bdat"


class ArtifactLoadError(ValueError):
    """Raised when an artifact cannot satisfy the loader contract."""


@dataclass(frozen=True, slots=True, eq=False)
class LoadedArtifact:
    """A loaded table plus the source and resolved comparison-key metadata."""

    frame: pd.DataFrame = field(repr=False)
    source_path: Path
    format: ArtifactFormat
    key_column: str | None
    original_columns: tuple[str, ...] = ()

    @property
    def row_count(self) -> int:
        return len(self.frame.index)

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(self.frame.columns)


def _artifact_format(path: Path) -> ArtifactFormat:
    suffix = path.suffix.casefold()
    if suffix == ".csv":
        return ArtifactFormat.CSV
    if suffix == ".sas7bdat":
        return ArtifactFormat.SAS7BDAT
    raise ArtifactLoadError(f"unsupported artifact format for {path.name!r}")


def _resolve_key(key: str, columns: list[str] | tuple[str, ...]) -> str:
    try:
        return resolve_column_name(key, columns)
    except (KeyError, ValueError) as error:
        raise ArtifactLoadError(str(error)) from error


def _read_csv_header(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        header = next(csv.reader(stream), None)
    if not header:
        raise ArtifactLoadError(f"CSV artifact has no header: {path.name}")
    return header


def _parse_text_key(value: str) -> object:
    """Preserve identifier text while representing an empty field as missing."""
    return pd.NA if value == "" else value


def _validate_columns(columns: list[str]) -> None:
    if any(not isinstance(name, str) or not name.strip() for name in columns):
        raise ArtifactLoadError("artifact column names must be non-blank strings")
    canonical = [name.upper() for name in columns]
    if len(set(canonical)) != len(canonical):
        raise ArtifactLoadError("ambiguous case-insensitive column names")


def _selected_key(key: str | None, columns: list[str]) -> str | None:
    if key is not None:
        return _resolve_key(key, columns)
    if any(name.casefold() == "provider_id" for name in columns):
        return _resolve_key("PROVIDER_ID", columns)
    return None


def _read_csv(path: Path, key: str | None) -> tuple[pd.DataFrame, str | None]:
    columns = _read_csv_header(path)
    _validate_columns(columns)
    key_column = _selected_key(key, columns)
    frame = pd.read_csv(
        path,
        converters={key_column: _parse_text_key} if key_column is not None else {},
        low_memory=False,
        float_precision="round_trip",
    )
    return frame, key_column


def _read_sas7bdat(path: Path, key: str | None) -> tuple[pd.DataFrame, str | None]:
    loaded: tuple[pd.DataFrame, Any] = pyreadstat.read_sas7bdat(path)
    frame, _metadata = loaded
    columns = list(frame.columns)
    _validate_columns(columns)
    key_column = _selected_key(key, columns)
    # pyreadstat returns missing SAS character values as empty strings.
    # Match the missing values produced by pandas for empty CSV fields.
    for column in frame.select_dtypes(include=["object", "string"]).columns:
        values = frame[column]
        frame[column] = values.mask(values.eq(""), pd.NA)
    return frame, key_column


def _normalize_text_key(frame: pd.DataFrame, key_column: str, path: Path) -> pd.DataFrame:
    key_values = frame[key_column]
    nonmissing = key_values[key_values.notna()]
    if not nonmissing.map(lambda value: isinstance(value, str)).all():
        raise ArtifactLoadError(
            f"comparison key {key_column!r} must be textual in {path.name!r}; "
            "numeric identifiers cannot preserve leading zeros"
        )

    normalized = frame.copy(deep=False)
    normalized[key_column] = key_values.astype("string")
    return normalized


def load_artifact(path: Path, *, key: str | None = None) -> LoadedArtifact:
    """Load a table with uppercase names, optional textual keys, and missing values.

    An explicitly requested key must exist. With no requested key, PROVIDER_ID is
    protected as text when present, and unkeyed summary artifacts are supported.
    """
    source_path = path.resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"artifact file does not exist: {path}")

    artifact_format = _artifact_format(source_path)
    if artifact_format is ArtifactFormat.CSV:
        frame, key_column = _read_csv(source_path, key)
    else:
        frame, key_column = _read_sas7bdat(source_path, key)

    original_columns = tuple(frame.columns)
    normalized = (
        _normalize_text_key(frame, key_column, source_path)
        if key_column is not None
        else frame.copy(deep=False)
    )
    normalized.columns = [name.upper() for name in original_columns]
    return LoadedArtifact(
        frame=normalized,
        source_path=source_path,
        format=artifact_format,
        key_column=key_column.upper() if key_column is not None else None,
        original_columns=original_columns,
    )


def _key_text(value: object) -> object:
    """Render one key value as text; whole numbers lose only their decimal point."""
    if value is None or value is pd.NA or (isinstance(value, float) and value != value):
        return pd.NA
    if isinstance(value, str):
        return value
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _dates_as_text(frame: pd.DataFrame) -> pd.DataFrame:
    """Render SAS date, time and datetime values as ISO text, as a CSV would hold them."""
    for column in frame.columns:
        values = frame[column]
        if pd.api.types.is_datetime64_any_dtype(values.dtype):
            frame[column] = values.map(lambda v: pd.NA if pd.isna(v) else v.isoformat(sep=" "))
        elif (
            values.dtype == object
            and values.map(lambda v: isinstance(v, datetime.date | datetime.time)).any()
        ):
            frame[column] = values.map(
                lambda v: (
                    v.isoformat(sep=" ")
                    if isinstance(v, datetime.datetime)
                    else v.isoformat()
                    if isinstance(v, datetime.date | datetime.time)
                    else v
                )
            )
    return frame


def text_columns(artifact: LoadedArtifact) -> tuple[str, ...]:
    """Columns of a loaded table that hold text rather than numbers."""
    return tuple(
        str(column)
        for column in artifact.frame.columns
        if not pd.api.types.is_numeric_dtype(artifact.frame[column].dtype)
        or pd.api.types.is_bool_dtype(artifact.frame[column].dtype)
    )


def load_keyed_artifact(
    path: Path, keys: Sequence[str] = (), *, text: Sequence[str] = ()
) -> LoadedArtifact:
    """Load any CSV or SAS7BDAT table for comparison on one or more text keys.

    CSV key columns, and CSV columns named in ``text`` (typically the character
    columns of the SAS side), are read as text, so codes keep their leading zeros.
    Numeric SAS key columns become text, with whole numbers written without a
    decimal point. SAS dates and times become ISO text. Column names are
    uppercased; ``key_column`` names the first key, if any.
    """
    source_path = path.resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"artifact file does not exist: {path}")
    artifact_format = _artifact_format(source_path)
    if artifact_format is ArtifactFormat.CSV:
        columns = _read_csv_header(source_path)
        _validate_columns(columns)
        resolved = [_resolve_key(key, columns) for key in keys]
        wanted = {name.casefold() for name in text}
        as_text = set(resolved) | {column for column in columns if column.casefold() in wanted}
        frame = pd.read_csv(
            source_path,
            converters={column: _parse_text_key for column in as_text},
            low_memory=False,
            float_precision="round_trip",
            encoding="utf-8-sig",
        )
    else:
        loaded: tuple[pd.DataFrame, Any] = pyreadstat.read_sas7bdat(source_path)
        frame = loaded[0]
        columns = list(frame.columns)
        _validate_columns(columns)
        resolved = [_resolve_key(key, columns) for key in keys]
        for column in frame.select_dtypes(include=["object", "string"]).columns:
            values = frame[column]
            frame[column] = values.mask(values.eq(""), pd.NA)
        frame = _dates_as_text(frame)
        for column in resolved:
            frame[column] = frame[column].map(_key_text)
    for column in resolved:
        frame[column] = frame[column].astype("string")
    original_columns = tuple(frame.columns)
    frame.columns = [name.upper() for name in original_columns]
    return LoadedArtifact(
        frame=frame,
        source_path=source_path,
        format=artifact_format,
        key_column=resolved[0].upper() if resolved else None,
        original_columns=original_columns,
    )
