"""Tests for comparing any SAS output with its translated counterpart."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from sasguard.cli import app
from sasguard.data.loading import _dates_as_text, load_keyed_artifact
from sasguard.verification.comparator import ComparisonInputError
from sasguard.verification.table_compare import (
    build_policy,
    compare_tables,
    load_policy,
    render_table_comparison,
)

ROOT = Path(__file__).resolve().parents[2]
STAR = ROOT / "data" / "Project_1" / "SAS Output" / "star_2025jul.sas7bdat"
STATS = ROOT / "data" / "Project_1" / "SAS Output" / "measure_average_stddev_2025jul.sas7bdat"


def _csv(path: Path, text: str) -> Path:
    path.write_bytes(text.encode("utf-8"))
    return path


@pytest.fixture
def pair(tmp_path: Path) -> tuple[Path, Path]:
    expected = _csv(tmp_path / "sas.csv", "ID,SCORE,LABEL\n001,1.5,a\n002,2.25,b\n003,,c\n")
    actual = _csv(tmp_path / "py.csv", "id,label,score\n003,c,\n002,b,2.25\n001,a,1.5\n")
    return expected, actual


def test_matching_tables_pass_regardless_of_row_order_and_column_case(
    pair: tuple[Path, Path],
) -> None:
    result = compare_tables(*pair, build_policy(["ID"]))
    assert result.passed
    assert result.first_difference is None
    assert result.columns_compared == 2


def test_first_value_difference_names_the_row_and_both_values(tmp_path: Path) -> None:
    expected = _csv(tmp_path / "sas.csv", "ID,SCORE\n001,1.5\n002,2.25\n003,4\n")
    actual = _csv(tmp_path / "py.csv", "ID,SCORE\n001,1.5\n002,2.5\n003,4.5\n")
    result = compare_tables(expected, actual, build_policy(["ID"]))
    assert not result.passed
    first = result.first_difference
    assert first is not None
    assert (first.kind, first.column, first.key) == ("value", "SCORE", "ID=002")
    assert (first.expected_value, first.actual_value) == ("2.25", "2.5")
    [column] = result.column_differences
    assert column.mismatched_cells == 2
    assert column.max_abs_error == pytest.approx(0.5)


def test_tolerance_absorbs_small_numeric_differences(tmp_path: Path) -> None:
    expected = _csv(tmp_path / "sas.csv", "ID,SCORE\nA,1.0\n")
    actual = _csv(tmp_path / "py.csv", "ID,SCORE\nA,1.0000001\n")
    assert not compare_tables(expected, actual, build_policy(["ID"])).passed
    assert compare_tables(expected, actual, build_policy(["ID"], absolute=1e-6)).passed
    column = build_policy(["ID"], column_tolerances={"score": 1e-6})
    assert compare_tables(expected, actual, column).passed


def test_exact_column_ignores_the_numeric_tolerance(tmp_path: Path) -> None:
    expected = _csv(tmp_path / "sas.csv", "ID,STARS\nA,3\n")
    actual = _csv(tmp_path / "py.csv", "ID,STARS\nA,3.4\n")
    assert compare_tables(expected, actual, build_policy(["ID"], absolute=1)).passed
    strict = build_policy(["ID"], absolute=1, exact_columns=["STARS"])
    assert not compare_tables(expected, actual, strict).passed


def test_missing_value_matches_only_missing(tmp_path: Path) -> None:
    expected = _csv(tmp_path / "sas.csv", "ID,SCORE\nA,\n")
    actual = _csv(tmp_path / "py.csv", "ID,SCORE\nA,0\n")
    result = compare_tables(expected, actual, build_policy(["ID"], absolute=1))
    assert not result.passed
    assert result.column_differences[0].missingness_mismatches == 1
    assert result.first_difference is not None
    assert result.first_difference.expected_value == "missing"


def test_keys_keep_leading_zeros(tmp_path: Path) -> None:
    expected = _csv(tmp_path / "sas.csv", "ID,SCORE\n010001,1\n")
    actual = _csv(tmp_path / "py.csv", "ID,SCORE\n10001,1\n")
    result = compare_tables(expected, actual, build_policy(["ID"]))
    assert result.comparison.missing_keys == ["010001"]
    assert result.comparison.extra_keys == ["10001"]
    assert result.first_difference is not None
    assert result.first_difference.describe() == (
        "row ID=010001 is in the SAS output but not in the other table"
    )


def test_composite_key(tmp_path: Path) -> None:
    expected = _csv(tmp_path / "sas.csv", "STATE,YEAR,RATE\nMA,2024,1\nMA,2025,2\nNY,2024,3\n")
    actual = _csv(tmp_path / "py.csv", "STATE,YEAR,RATE\nNY,2024,3\nMA,2025,9\nMA,2024,1\n")
    result = compare_tables(expected, actual, build_policy(["STATE", "YEAR"]))
    assert result.first_difference is not None
    assert result.first_difference.key == "STATE=MA, YEAR=2025"


def test_duplicate_key_suggests_a_composite_key(tmp_path: Path) -> None:
    expected = _csv(tmp_path / "sas.csv", "STATE,YEAR\nMA,2024\nMA,2025\n")
    with pytest.raises(ComparisonInputError, match="add another --key column"):
        compare_tables(expected, expected, build_policy(["STATE"]))


def test_without_a_key_rows_are_compared_in_order(tmp_path: Path) -> None:
    expected = _csv(tmp_path / "sas.csv", "NAME,N\n" + "".join(f"r{i},{i}\n" for i in range(12)))
    swapped = "NAME,N\n" + "".join(f"r{i},{i}\n" for i in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 10))
    actual = _csv(tmp_path / "py.csv", swapped)
    result = compare_tables(expected, actual, build_policy())
    assert result.row_order
    assert result.first_difference is not None
    assert result.first_difference.key == "row 11"
    extra = _csv(tmp_path / "extra.csv", expected.read_text(encoding="utf-8") + "r12,12\n")
    longer = compare_tables(expected, extra, build_policy())
    assert longer.first_difference is not None
    assert longer.first_difference.describe() == (
        "row 13 is in the other table but not in the SAS output"
    )


def test_ignored_columns_are_left_out_and_reported(tmp_path: Path) -> None:
    expected = _csv(tmp_path / "sas.csv", "ID,SCORE,RUN_AT\nA,1,monday\n")
    actual = _csv(tmp_path / "py.csv", "ID,SCORE\nA,1\n")
    assert not compare_tables(expected, actual, build_policy(["ID"])).passed
    result = compare_tables(expected, actual, build_policy(["ID"]), ignore=["run_at"])
    assert result.passed
    assert result.ignored_columns == ["RUN_AT"]
    assert "Ignored columns | RUN_AT" in render_table_comparison(result)
    with pytest.raises(ValueError, match="neither table"):
        compare_tables(expected, actual, build_policy(["ID"]), ignore=["nope"])
    with pytest.raises(ValueError, match="key column cannot be ignored"):
        compare_tables(expected, actual, build_policy(["ID"]), ignore=["id"])


def test_a_column_cannot_be_exact_and_toleranced() -> None:
    with pytest.raises(ValueError, match="both exact and toleranced"):
        build_policy(["ID"], column_tolerances={"A": 1}, exact_columns=["a"])


def test_sas_dates_become_iso_text() -> None:
    frame = pd.DataFrame(
        {
            "D": [datetime.date(2025, 7, 1), None],
            "T": pd.to_datetime(["2025-07-01 08:30:00", None]),
            "N": [1.0, 2.0],
        }
    )
    converted = _dates_as_text(frame)
    assert converted["D"].tolist()[0] == "2025-07-01"
    assert converted["T"].tolist()[0] == "2025-07-01 08:30:00"
    assert pd.isna(converted["T"].tolist()[1])
    assert converted["N"].tolist() == [1.0, 2.0]


def test_real_sas_star_output_against_its_csv_copy(tmp_path: Path) -> None:
    star = load_keyed_artifact(STAR, ["PROVIDER_ID"]).frame
    copy = tmp_path / "star.csv"
    star.to_csv(copy, index=False, lineterminator="\n")
    result = compare_tables(STAR, copy, build_policy(["provider_id"]))
    assert result.passed, result.first_difference
    assert result.comparison.expected_rows == 4566

    changed = star.copy()
    row = changed.index[changed["STAR"] == 3][0]
    changed.loc[row, "STAR"] = 4
    changed.to_csv(copy, index=False, lineterminator="\n")
    result = compare_tables(STAR, copy, build_policy(["PROVIDER_ID"]))
    assert result.first_difference is not None
    assert result.first_difference.column == "STAR"
    assert result.first_difference.key == f"PROVIDER_ID={changed.loc[row, 'PROVIDER_ID']}"
    assert (result.first_difference.expected_value, result.first_difference.actual_value) == (
        "3",
        "4",
    )


def test_csv_text_codes_follow_the_sas_column_type(tmp_path: Path) -> None:
    star = load_keyed_artifact(STAR, ["PROVIDER_ID"]).frame
    # Without a key, PROVIDER_ID is an ordinary column. SAS holds it as text, so the
    # CSV copy must be read as text too, or 010001 would wrongly become 10001.
    copy = tmp_path / "star.csv"
    star.to_csv(copy, index=False, lineterminator="\n")
    assert compare_tables(STAR, copy, build_policy()).passed


def _invoke(*args: str) -> tuple[int, str]:
    outcome = CliRunner().invoke(app, ["compare", *args])
    return outcome.exit_code, outcome.output


def test_cli_exit_codes_reports_and_saved_policies(tmp_path: Path) -> None:
    expected = _csv(tmp_path / "sas.csv", "ID,SCORE\n001,1.5\n002,2.25\n")
    actual = _csv(tmp_path / "py.csv", "ID,SCORE\n001,1.5\n002,2.5\n")

    code, output = _invoke(str(expected), str(expected), "-k", "ID")
    assert code == 0
    assert output.startswith("MATCH: 2 rows and 1 columns agree")

    report = tmp_path / "report"
    policy = tmp_path / "policy.json"
    code, output = _invoke(
        str(expected),
        str(actual),
        "--key",
        "ID",
        "--column-tolerance",
        "SCORE=0.1",
        "--save-policy",
        str(policy),
        "--report-directory",
        str(report),
    )
    assert code == 1
    assert "First difference: column SCORE at ID=002: SAS has 2.25" in output
    record = json.loads((report / "compare.json").read_text(encoding="utf-8"))
    assert record["passed"] is False
    assert "# Table comparison: DIFFERENT" in (report / "compare.md").read_text(encoding="utf-8")
    saved = load_policy(policy)
    assert saved.keys == ("ID",)
    assert saved.columns[0].tolerance is not None

    code, _ = _invoke(str(expected), str(actual), "--policy", str(policy))
    assert code == 1
    code, output = _invoke(str(expected), str(actual), "--policy", str(policy), "-k", "ID")
    assert code == 2
    assert "use one or the other" in output

    code, output = _invoke(
        str(expected), str(actual), "-k", "ID", "--report-directory", str(report)
    )
    assert code == 2
    assert "already exists" in output

    code, output = _invoke(str(expected), str(actual), "-k", "NOPE")
    assert code == 2
    assert "Cannot compare: comparison column not found: NOPE" in output

    code, _ = _invoke(str(expected), str(actual), "-k", "ID", "--column-tolerance", "SCORE")
    assert code == 2


def test_cli_compares_a_real_sas_summary_table_in_row_order(tmp_path: Path) -> None:
    stats = load_keyed_artifact(STATS).frame
    copy = tmp_path / "stats.csv"
    stats.to_csv(copy, index=False, lineterminator="\n")
    code, output = _invoke(str(STATS), str(copy))
    assert code == 0, output
    assert "rows compared in order" in output
