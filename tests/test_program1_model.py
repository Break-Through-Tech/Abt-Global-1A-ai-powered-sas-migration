"""Program 1 model protocol with a fake provider and a fake runner; not model-quality evidence.

Gold domain outputs are copied by the fake runner on the test host only. They stand in
for what a correct candidate would write and never enter a prompt or request.
"""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from sasguard.cli import app
from sasguard.config import load_project_configuration
from sasguard.data import load_artifact
from sasguard.execution.result import ExecutionResult, ExecutionStatus
from sasguard.prototypes import program1_model
from sasguard.prototypes.program0_model import ModelSettings
from sasguard.prototypes.program1_model import INPUT_FILENAME, program1_messages
from sasguard.verification.program1 import PROGRAM1_ARTIFACTS

ROOT = Path(__file__).resolve().parents[1]
KEY = "fake-program1-credential-552901"
PRIVATE_ID = "PRIVATE_HOSPITAL_ROW_7731"


@pytest.fixture(scope="module")
def gold() -> dict[str, object]:
    paths = load_project_configuration(
        ROOT / "configs/cms_2025jul.yaml", project_root=ROOT
    ).resolve_paths(ROOT)
    return {
        filename: load_artifact(paths.reference_sas7bdat[name], key="PROVIDER_ID").frame
        for filename, name in PROGRAM1_ARTIFACTS.items()
    }


def _response(code: str) -> bytes:
    return json.dumps(
        {
            "status": "completed",
            "model": "test-program1-protocol",
            "usage": {"input_tokens": 11, "output_tokens": 7},
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": json.dumps({"code": code})}],
                }
            ],
        }
    ).encode()


def _install_fakes(
    monkeypatch: pytest.MonkeyPatch, gold: dict[str, object], *, corrupt_first: bool
) -> list[bytes]:
    calls: list[bytes] = []
    runs: list[int] = []

    def submit(body: bytes, key: str, timeout: float) -> tuple[int, bytes]:
        assert key == KEY and KEY.encode() not in body
        calls.append(body)
        return 200, _response(f"print('candidate {len(calls)}')\n")

    def run(
        self: object,
        *,
        source_directory: Path,
        input_directory: Path,
        output_directory: Path,
        forbidden_host_paths: tuple[Path, ...],
    ) -> ExecutionResult:
        assert {path.name for path in input_directory.iterdir()} == {INPUT_FILENAME}
        assert (source_directory / "main.py").is_file()
        for filename, frame in gold.items():
            table = frame.copy()  # type: ignore[attr-defined]
            if corrupt_first and not runs and filename == "outcome_mortality.csv":
                table.loc[0, "PROVIDER_ID"] = PRIVATE_ID
                table["GRP_SCORE"] = table["GRP_SCORE"] + 0.25
            table.to_csv(output_directory / filename, index=False, float_format="%.17g")
        runs.append(1)
        return ExecutionResult(
            execution_id=uuid4(),
            status=ExecutionStatus.SUCCEEDED,
            exit_code=0,
            runtime_seconds=0.1,
            output_files=sorted(gold),
        )

    monkeypatch.setenv("SASGUARD_API_KEY", KEY)
    monkeypatch.setattr(program1_model, "_submit_request", submit)
    monkeypatch.setattr(program1_model.DockerExecutionRunner, "run", run)
    return calls


def _settings(repairs: int) -> ModelSettings:
    return ModelSettings(model="test-program1-protocol", repair_attempts=repairs)


def _assert_no_reference_values(bodies: list[bytes], gold: dict[str, object]) -> None:
    text = b"\n".join(bodies).decode()
    for frame in gold.values():
        scores = frame["GRP_SCORE"].dropna()  # type: ignore[index]
        for value in scores.iloc[:25]:
            assert f"{value:.17g}" not in text and repr(float(value)) not in text
    assert PRIVATE_ID not in text and "reference_python" not in text


def test_passing_candidate_is_verified_on_host(
    monkeypatch: pytest.MonkeyPatch, gold: dict[str, object]
) -> None:
    calls = _install_fakes(monkeypatch, gold, corrupt_first=False)
    record, path = program1_model.run_program1_model(
        ROOT, upstream_program0=None, image="unused", settings=_settings(2)
    )
    assert record.status == "passed", record.model_dump_json(indent=2)
    assert len(calls) == 1 and len(record.attempts) == 1
    assert record.input_condition == "supplied_sas_intermediate"
    assert record.attempts[0].usage == {"input_tokens": 11, "output_tokens": 7}
    validation = json.loads((path.parent / "attempt-0/validation.json").read_bytes())
    assert validation["status"] == "passed"
    assert set(validation["input_passthrough"]) == set(PROGRAM1_ARTIFACTS)
    assert {p.name for p in (path.parent / "input").iterdir()} == {INPUT_FILENAME}
    _assert_no_reference_values(calls, gold)
    for file in path.parent.rglob("*"):
        if file.is_file():
            assert KEY.encode() not in file.read_bytes()


def test_failing_candidate_is_repaired_with_aggregate_feedback_only(
    monkeypatch: pytest.MonkeyPatch, gold: dict[str, object]
) -> None:
    calls = _install_fakes(monkeypatch, gold, corrupt_first=True)
    record, path = program1_model.run_program1_model(
        ROOT, upstream_program0=None, image="unused", settings=_settings(2)
    )
    assert record.status == "passed", record.model_dump_json(indent=2)
    assert [attempt.validation_status for attempt in record.attempts] == ["failed", "passed"]
    assert len(calls) == 2
    diagnostics = json.loads((path.parent / "attempt-0/diagnostics.json").read_bytes())
    mortality = diagnostics["artifacts"]["OUTCOME_MORTALITY"]
    assert mortality["passed"] is False and "GRP_SCORE" in mortality["mismatched_columns"]
    assert mortality["missing_key_count"] == 1 and mortality["extra_key_count"] == 1
    second = json.loads(calls[1])["input"]
    assert second[-1]["role"] == "user" and "OUTCOME_MORTALITY" in second[-1]["content"]
    _assert_no_reference_values(calls, gold)


def test_direct_baseline_makes_one_request(
    monkeypatch: pytest.MonkeyPatch, gold: dict[str, object]
) -> None:
    calls = _install_fakes(monkeypatch, gold, corrupt_first=True)
    record, path = program1_model.run_program1_model(
        ROOT, upstream_program0=None, image="unused", settings=_settings(0)
    )
    assert record.status == "failed" and len(calls) == 1
    assert not (path.parent / "attempt-0/diagnostics.json").exists()


def test_missing_key_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SASGUARD_API_KEY", raising=False)

    def forbidden(*args: object, **kwargs: object) -> tuple[int, bytes]:
        raise AssertionError("no request without a key")

    monkeypatch.setattr(program1_model, "_submit_request", forbidden)
    with pytest.raises(ValueError, match="SASGUARD_API_KEY"):
        program1_model.run_program1_model(ROOT, upstream_program0=None, image="unused")
    result = CliRunner().invoke(app, ["model-program1", "--image", "unused", "--reference-inputs"])
    assert result.exit_code == 2 and "SASGUARD_API_KEY" in result.output


def test_cli_requires_exactly_one_input_condition() -> None:
    result = CliRunner().invoke(app, ["model-program1", "--image", "unused"])
    assert result.exit_code == 2


def test_prompt_contains_source_headers_but_no_input_rows(tmp_path: Path) -> None:
    sentinel = "PRIVATE_INPUT_VALUE_381245"
    (tmp_path / INPUT_FILENAME).write_text(
        f"PROVIDER_ID,STD_MORT_30_AMI\n{sentinel},0.987654321123\n", encoding="utf-8"
    )
    text = json.dumps(program1_messages(ROOT, tmp_path))
    assert sentinel not in text and "0.987654321123" not in text
    assert "STD_MORT_30_AMI" in text and "outcome_mortality.csv" in text
    assert "reference_python" not in text


def test_unverified_upstream_never_stages_inputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SASGUARD_API_KEY", KEY)
    with pytest.raises((ValueError, OSError)):
        program1_model.run_program1_model(ROOT, upstream_program0=tmp_path, image="unused")
