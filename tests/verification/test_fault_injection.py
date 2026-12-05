"""Tests for the fault-injection scorecard."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from uuid import uuid4

import pandas as pd
import pytest
from typer.testing import CliRunner

from sasguard.cli import app
from sasguard.verification import fault_injection as fi

ROOT = Path(__file__).resolve().parents[2]
RUNS = ROOT / "reports" / "runs"


def _frame(data: dict[str, list[str]]) -> pd.DataFrame:
    return pd.DataFrame(data, dtype=str)


def test_fault_identifiers_are_unique_and_include_controls() -> None:
    identifiers = [fault.identifier for fault in fi.FAULTS]
    assert len(identifiers) == len(set(identifiers))
    assert {fault.expected for fault in fi.FAULTS} == {"caught", "passes"}
    programs = {fault.program for fault in fi.FAULTS if fault.expected == "caught"}
    assert programs == {"Program 0", "Program 1", "Program 2"}


def test_provider_ids_lose_leading_zeros_but_text_ids_are_kept() -> None:
    frame = _frame({"PROVIDER_ID": ["010001", "01014F", "450001"]})
    assert fi._provider_ids_as_numbers(frame)["PROVIDER_ID"].tolist() == [
        "10001",
        "01014F",
        "450001",
    ]


def test_population_stddev_shrinks_only_the_std_row() -> None:
    frame = _frame(
        {
            "_TYPE_": ["0", "0"],
            "_FREQ_": ["9", "9"],
            "_STAT_": ["N", "STD"],
            "M1": ["4", "2"],
        }
    )
    changed = fi._population_stddev(frame)
    assert changed.loc[0, "M1"] == "4"
    assert float(changed.loc[1, "M1"]) == pytest.approx(2 * (3 / 4) ** 0.5)


def test_star_faults_change_exactly_the_intended_cells() -> None:
    frame = _frame({"PROVIDER_ID": ["a", "b", "c", "d"], "STAR": ["1", "", "5", "3"]})
    assert fi._push_star_across_boundary(frame)["STAR"].tolist() == ["2", "", "5", "3"]
    assert fi._swap_two_stars(frame)["STAR"].tolist() == ["5", "", "1", "3"]
    assert fi._rate_an_unrated_hospital(frame)["STAR"].tolist() == ["1", "3", "5", "3"]
    assert frame["STAR"].tolist() == ["1", "", "5", "3"]


def test_noise_control_keeps_missing_cells_missing() -> None:
    frame = _frame({"A": ["0.5", ""]})
    changed = fi._noise_below_tolerance(frame)
    assert changed.loc[1, "A"] == ""
    assert float(changed.loc[0, "A"]) == pytest.approx(0.5, rel=1e-14)


def test_missing_target_row_is_reported() -> None:
    with pytest.raises(ValueError, match="not found"):
        fi._rate_an_unrated_hospital(_frame({"STAR": ["1", "2"]}))


def test_unknown_fault_is_rejected() -> None:
    outcome = CliRunner().invoke(
        app,
        [
            "fault-scorecard",
            "--baseline",
            "reports/runs/none",
            "--fault",
            "no-such-fault",
            "--project-root",
            str(ROOT),
        ],
    )
    assert outcome.exit_code == 2
    assert "Unknown fault: no-such-fault" in outcome.output


def test_scorecard_catches_faults_and_passes_controls_on_real_outputs() -> None:
    baseline = RUNS / f"test-fault-baseline-{uuid4()}"
    output = RUNS / f"test-fault-scorecard-{uuid4()}"
    try:
        built = CliRunner().invoke(
            app,
            [
                "validate-pipeline",
                "--run-human-references",
                "--run-reference-program2",
                "--output-directory",
                str(baseline),
                "--project-root",
                str(ROOT),
            ],
        )
        assert built.exit_code == 0, built.output
        outcome = CliRunner().invoke(
            app,
            [
                "fault-scorecard",
                "--baseline",
                str(baseline),
                "--fault",
                "control-row-order",
                "--fault",
                "p0-provider-id-number",
                "--fault",
                "p2-star-boundary",
                "--output-directory",
                str(output),
                "--project-root",
                str(ROOT),
            ],
        )
        assert outcome.exit_code == 0, outcome.output
        assert "Planted faults caught: 2 of 2. Controls passed: 1 of 1." in outcome.output
        record = json.loads((output / "fault-scorecard.json").read_text(encoding="utf-8"))
        assert record["all_as_expected"] is True
        star = next(r for r in record["results"] if r["identifier"] == "p2-star-boundary")
        assert "column STAR" in star["first_divergence"]
        assert (output / "fault-scorecard.md").is_file()
        untouched = pd.read_csv(baseline / "program2" / "star_2025jul.csv", dtype=str)
        assert len(untouched) == 4566
    finally:
        shutil.rmtree(baseline, ignore_errors=True)
        shutil.rmtree(output, ignore_errors=True)
