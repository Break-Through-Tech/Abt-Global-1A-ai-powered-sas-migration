"""Plant realistic translation bugs in verified outputs and check that validation catches them.

A fault scorecard answers "how do you know the checker works?". It starts from the outputs of
a full-pipeline run that passed, applies one fault at a time to a copy, and runs the same
full-pipeline validation on the result. Each fault imitates the visible effect of a mistake a
SAS-to-Python translation can make (a population instead of a sample standard deviation, a
dropped hospital, provider IDs read as numbers, a star pushed across a boundary, and so on).

Controls are changes that do not alter any value, such as writing rows in another order or
adding floating-point noise far below the 1e-12 tolerance. They must still pass, which shows
the checker is not simply rejecting anything that differs byte for byte.

Faults change copies only; the baseline run and the supplied SAS artifacts are never written.
"""

from __future__ import annotations

import json
import math
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict

from sasguard.release import Release
from sasguard.verification.pipeline import (
    PipelineValidation,
    StageInput,
    StageSource,
    validate_pipeline,
)

Expectation = Literal["caught", "passes"]
Mutation = Callable[[pd.DataFrame], pd.DataFrame]

STAGE_DIRECTORIES = ("program0", "program1", "program2")


def _numbers(column: pd.Series) -> pd.Series:
    """Parse a text column into floats; empty text becomes NaN."""
    return pd.to_numeric(column.replace("", math.nan), errors="raise")


def _text(values: pd.Series) -> pd.Series:
    """Write floats back with full precision; NaN becomes empty text, as in the inputs."""
    return values.map(lambda value: "" if pd.isna(value) else format(float(value), ".17g"))


def _first_row(frame: pd.DataFrame, mask: pd.Series) -> int:
    matches = frame.index[mask]
    if len(matches) == 0:
        raise ValueError("fault target row not found in the baseline output")
    return int(matches[0])


# Mutations. Each takes and returns a frame of text cells, so untouched cells keep their exact
# original text.


def _add_low_volume_measure(frame: pd.DataFrame) -> pd.DataFrame:
    extra = pd.DataFrame([{"freq": "100", "measure_name": "MORT_30_CABG"}], columns=frame.columns)
    return pd.concat([frame, extra], ignore_index=True)


def _population_stddev(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    measures = [column for column in frame.columns if column not in {"_TYPE_", "_FREQ_", "_STAT_"}]
    n_row = _first_row(frame, frame["_STAT_"] == "N")
    std_row = _first_row(frame, frame["_STAT_"] == "STD")
    for column in measures:
        count = str(frame.at[n_row, column])
        stddev = str(frame.at[std_row, column])
        if count and stddev:
            n = float(count)
            frame.at[std_row, column] = format(float(stddev) * ((n - 1) / n) ** 0.5, ".17g")
    return frame


def _forget_reverse_scoring(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    frame["std_MORT_30_AMI"] = _text(-_numbers(frame["std_MORT_30_AMI"]))
    return frame


def _provider_ids_as_numbers(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    frame["PROVIDER_ID"] = frame["PROVIDER_ID"].map(
        lambda value: str(int(value)) if value.isdigit() else value
    )
    return frame


def _drop_one_hospital(frame: pd.DataFrame) -> pd.DataFrame:
    row = _first_row(frame, frame["GRP_SCORE"] != "")
    return frame.drop(index=row).reset_index(drop=True)


def _missing_as_zero(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    for column in [name for name in frame.columns if name.startswith("STD_")]:
        frame[column] = frame[column].replace("", "0")
    return frame


def _duplicate_one_hospital(frame: pd.DataFrame) -> pd.DataFrame:
    row = _first_row(frame, frame["GRP_SCORE"] != "")
    return pd.concat([frame, frame.loc[[row]]], ignore_index=True)


def _measure_count_off_by_one(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    counts = _numbers(frame["TOTAL_CNT"])
    smallest = counts[counts > 0].min()
    frame.loc[counts == smallest, "TOTAL_CNT"] = format(int(smallest) + 1, "d")
    return frame


def _float32_group_score(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    scores = _numbers(frame["GRP_SCORE"]).astype("float32").astype("float64")
    frame["GRP_SCORE"] = _text(scores)
    return frame


def _population_group_stddev(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    before = _numbers(frame["SCORE_BEFORE_STD"])
    n = int(before.notna().sum())
    mean = _numbers(frame["MEAN"])
    stddev = _numbers(frame["STDDEV"]) * ((n - 1) / n) ** 0.5
    frame["STDDEV"] = _text(stddev)
    frame["GRP_SCORE"] = _text((before - mean) / stddev)
    return frame


def _push_star_across_boundary(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    stars = _numbers(frame["STAR"])
    row = _first_row(frame, stars.between(1, 4))
    frame.loc[row, "STAR"] = format(int(stars[row]) + 1, "d")
    return frame


def _swap_two_stars(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    stars = _numbers(frame["STAR"])
    low = _first_row(frame, stars == 1)
    high = _first_row(frame, stars == 5)
    frame.loc[[low, high], "STAR"] = frame.loc[[high, low], "STAR"].to_numpy()
    return frame


def _rate_an_unrated_hospital(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    row = _first_row(frame, frame["STAR"] == "")
    frame.loc[row, "STAR"] = "3"
    return frame


def _wrong_peer_group_average(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    frame["SUMMARY_SCORE_NAT_PEER3"] = frame["SUMMARY_SCORE_NAT_PEER4"]
    return frame


def _round_summary_score(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    frame["SUMMARY_SCORE"] = _text(_numbers(frame["SUMMARY_SCORE"]).round(6))
    return frame


def _drop_a_column(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.drop(columns=["CNT_GRP"])


def _reverse_row_order(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.iloc[::-1].reset_index(drop=True)


def _reverse_column_order(frame: pd.DataFrame) -> pd.DataFrame:
    return frame[list(reversed(frame.columns))]


def _noise_below_tolerance(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    for column in frame.columns:
        values = _numbers(frame[column])
        frame[column] = _text(values * (1 + 1e-15))
    return frame


@dataclass(frozen=True)
class Fault:
    """One planted change and what validation should do with it."""

    identifier: str
    program: str
    output: str
    bug: str
    expected: Expectation
    mutate: Mutation


FAULTS: tuple[Fault, ...] = (
    Fault(
        "control-row-order",
        "Program 2",
        "program2/star_2025jul.csv",
        "Control: hospitals written in reverse order (no value changes).",
        "passes",
        _reverse_row_order,
    ),
    Fault(
        "control-column-order",
        "Program 1",
        "program1/ptexp.csv",
        "Control: columns written in reverse order (no value changes).",
        "passes",
        _reverse_column_order,
    ),
    Fault(
        "control-tiny-noise",
        "Program 2",
        "program2/national_average_2025jul.csv",
        "Control: floating-point noise of 1e-15 relative, far below the 1e-12 tolerance.",
        "passes",
        _noise_below_tolerance,
    ),
    Fault(
        "p0-low-volume-cutoff",
        "Program 0",
        "program0/less100_measure.csv",
        "Low-volume cutoff written as <= 100 instead of < 100, so an extra measure is listed.",
        "caught",
        _add_low_volume_measure,
    ),
    Fault(
        "p0-population-stddev",
        "Program 0",
        "program0/measure_average_stddev_2025jul.csv",
        "Measure standard deviations use the population formula (pandas ddof=0 / numpy "
        "default) instead of SAS's sample formula.",
        "caught",
        _population_stddev,
    ),
    Fault(
        "p0-reverse-scoring",
        "Program 0",
        "program0/std_data_2025jul_analysis.csv",
        "A lower-is-better measure (AMI mortality) is not sign-flipped when standardized.",
        "caught",
        _forget_reverse_scoring,
    ),
    Fault(
        "p0-provider-id-number",
        "Program 0",
        "program0/std_data_2025jul_analysis.csv",
        "Provider IDs read as numbers, so leading zeros are lost (010001 becomes 10001).",
        "caught",
        _provider_ids_as_numbers,
    ),
    Fault(
        "p1-dropped-hospital",
        "Program 1",
        "program1/outcome_mortality.csv",
        "One hospital silently dropped (for example by an inner join or a filter).",
        "caught",
        _drop_one_hospital,
    ),
    Fault(
        "p1-missing-as-zero",
        "Program 1",
        "program1/outcome_readmission.csv",
        "Missing standardized measure scores filled with 0 instead of staying missing.",
        "caught",
        _missing_as_zero,
    ),
    Fault(
        "p1-duplicate-hospital",
        "Program 1",
        "program1/outcome_safety.csv",
        "One hospital appears twice after a many-to-one merge.",
        "caught",
        _duplicate_one_hospital,
    ),
    Fault(
        "p1-measure-count",
        "Program 1",
        "program1/process.csv",
        "Off-by-one in the measure count for hospitals with the fewest measures.",
        "caught",
        _measure_count_off_by_one,
    ),
    Fault(
        "p1-float32",
        "Program 1",
        "program1/ptexp.csv",
        "Group scores computed in 32-bit floats (errors around 1e-8).",
        "caught",
        _float32_group_score,
    ),
    Fault(
        "p1-population-group-stddev",
        "Program 1",
        "program1/outcome_mortality.csv",
        "Group score standardized with the population standard deviation.",
        "caught",
        _population_group_stddev,
    ),
    Fault(
        "p2-star-boundary",
        "Program 2",
        "program2/star_2025jul.csv",
        "One hospital pushed across a star boundary (the kind of error a model made on 2 "
        "of 2,891 rated hospitals).",
        "caught",
        _push_star_across_boundary,
    ),
    Fault(
        "p2-swapped-stars",
        "Program 2",
        "program2/star_2025jul.csv",
        "Two hospitals' stars swapped (cluster labels mapped to the wrong star order).",
        "caught",
        _swap_two_stars,
    ),
    Fault(
        "p2-rated-unrated",
        "Program 2",
        "program2/star_2025jul.csv",
        "A hospital that should be unrated receives a star (eligibility rule skipped).",
        "caught",
        _rate_an_unrated_hospital,
    ),
    Fault(
        "p2-peer-group-average",
        "Program 2",
        "program2/national_average_2025jul.csv",
        "A peer-group national average computed over the wrong peer group.",
        "caught",
        _wrong_peer_group_average,
    ),
    Fault(
        "p2-rounded-summary",
        "Program 2",
        "program2/star_2025jul.csv",
        "Summary scores rounded to 6 decimals before export.",
        "caught",
        _round_summary_score,
    ),
    Fault(
        "p2-dropped-column",
        "Program 2",
        "program2/star_2025jul.csv",
        "An output column left out of the final dataset.",
        "caught",
        _drop_a_column,
    ),
)


class FaultResult(BaseModel):
    """What validation did with one fault."""

    model_config = ConfigDict(extra="forbid")

    identifier: str
    program: str
    output: str
    bug: str
    expected: Expectation
    status: str
    caught: bool
    as_expected: bool
    artifacts_passed: int
    artifacts_total: int
    failed_checks: list[str]
    first_divergence: str
    star_mismatches: int | None
    evidence: str


class FaultScorecard(BaseModel):
    """All fault results for one baseline run."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    baseline: str
    release_tag: str
    faults_planted: int
    faults_caught: int
    controls: int
    controls_passed: int
    all_as_expected: bool
    results: list[FaultResult]


def _read(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def _failed_checks(result: PipelineValidation) -> list[str]:
    failed: list[str] = []
    for stage in result.stages:
        for artifact in stage.artifacts:
            if not artifact.passed:
                failed.append(f"{stage.program}: {artifact.artifact}")
        for handoff in stage.handoff:
            if not handoff.passed:
                failed.append(f"{stage.program} handoff: {handoff.artifact}")
        if stage.handoff_error:
            failed.append(f"{stage.program} handoff: error")
    return failed


def _describe_divergence(result: PipelineValidation) -> str:
    divergence = result.earliest_divergence
    if divergence is None:
        return ""
    parts = [f"{divergence.program} {divergence.artifact}", divergence.kind]
    if divergence.column:
        parts.append(f"column {divergence.column}")
    if divergence.detail:
        parts.append(divergence.detail)
    return "; ".join(parts)


def _baseline_sources(baseline: Path) -> list[StageSource]:
    record = json.loads((baseline / "pipeline-validation.json").read_text(encoding="utf-8"))
    if record.get("status") != "PASS":
        raise ValueError(f"baseline run did not pass: {baseline}")
    stages = sorted(record["stages"], key=lambda stage: stage["stage"])
    return [StageSource(stage["source"]) for stage in stages]


def run_fault_scorecard(
    root: Path,
    baseline: Path,
    output: Path,
    release: Release,
    faults: tuple[Fault, ...] = FAULTS,
) -> FaultScorecard:
    """Apply each fault to a copy of the baseline outputs and validate the result."""
    baseline = baseline.resolve()
    sources = _baseline_sources(baseline)
    for directory in STAGE_DIRECTORIES:
        if not (baseline / directory).is_dir():
            raise ValueError(f"baseline run has no {directory} directory: {baseline}")
    output.mkdir(parents=True)
    results: list[FaultResult] = []
    for fault in faults:
        workspace = output / fault.identifier
        for directory in STAGE_DIRECTORIES:
            shutil.copytree(baseline / directory, workspace / directory)
        target = workspace / fault.output
        fault.mutate(_read(target)).to_csv(target, index=False, lineterminator="\n")
        program0, program1, program2 = (
            StageInput(source=source, output_directory=workspace / directory)
            for source, directory in zip(sources, STAGE_DIRECTORIES, strict=True)
        )
        validation = validate_pipeline(root, program0, program1, program2, release)
        (workspace / "pipeline-validation.json").write_text(
            validation.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
        caught = validation.status != "PASS"
        results.append(
            FaultResult(
                identifier=fault.identifier,
                program=fault.program,
                output=fault.output,
                bug=fault.bug,
                expected=fault.expected,
                status=validation.status,
                caught=caught,
                as_expected=caught == (fault.expected == "caught"),
                artifacts_passed=validation.artifacts_passed,
                artifacts_total=validation.artifacts_total,
                failed_checks=_failed_checks(validation),
                first_divergence=_describe_divergence(validation),
                star_mismatches=validation.star_mismatches,
                evidence=workspace.relative_to(root).as_posix(),
            )
        )
    planted = [result for result in results if result.expected == "caught"]
    controls = [result for result in results if result.expected == "passes"]
    scorecard = FaultScorecard(
        baseline=baseline.relative_to(root).as_posix(),
        release_tag=release.tag,
        faults_planted=len(planted),
        faults_caught=sum(result.caught for result in planted),
        controls=len(controls),
        controls_passed=sum(not result.caught for result in controls),
        all_as_expected=all(result.as_expected for result in results),
        results=results,
    )
    (output / "fault-scorecard.json").write_text(
        scorecard.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    (output / "fault-scorecard.md").write_text(render_fault_scorecard(scorecard), encoding="utf-8")
    return scorecard


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_fault_scorecard(scorecard: FaultScorecard) -> str:
    """Readable Markdown summary of a fault scorecard."""
    lines = [
        "# Fault-injection scorecard",
        "",
        f"Baseline: `{scorecard.baseline}` (release {scorecard.release_tag}).",
        "",
        f"Planted faults caught: **{scorecard.faults_caught} of {scorecard.faults_planted}**. "
        f"Controls passed: **{scorecard.controls_passed} of {scorecard.controls}**.",
        "",
        "Each fault was applied to a copy of verified outputs and checked with the same "
        "full-pipeline validation used for real runs. Controls change no values and must "
        "pass.",
        "",
        "| Fault | Program | Planted bug | Expected | Result | Caught by |",
        "|---|---|---|---|---|---|",
    ]
    for result in scorecard.results:
        outcome = "caught" if result.caught else "passed"
        mark = "" if result.as_expected else " (UNEXPECTED)"
        caught_by = result.first_divergence or ", ".join(result.failed_checks) or "-"
        lines.append(
            f"| `{result.identifier}` | {result.program} | {_cell(result.bug)} | "
            f"{result.expected} | {outcome}{mark} | {_cell(caught_by)} |"
        )
    lines += [
        "",
        "Scope: faults imitate the visible effect of translation bugs on output files; they "
        "do not modify any code or supplied SAS artifact.",
        "",
    ]
    return "\n".join(lines)
