"""The CLI's human-readable output for a finished comparison."""

from __future__ import annotations

import pytest

from cli import _print_human
from engine.comparator import ComparisonMetadata, ComparisonResult, Finding


def _result(**kwargs: object) -> ComparisonResult:
    return ComparisonResult(
        metadata=ComparisonMetadata(total_workflows=1, total_steps=1, duration_seconds=1.0), **kwargs
    )


def test_notices_are_printed_in_plain_language(capsys: pytest.CaptureFixture[str]) -> None:
    _print_human(_result(notices=["identity_unclassified", "matching_inconclusive"]))

    out = capsys.readouterr().out
    assert "can't be told apart from an id this run generated" in out
    assert "may not be real differences" in out


def test_a_run_without_notices_prints_none(capsys: pytest.CaptureFixture[str]) -> None:
    finding = Finding(category="http", summary="GET /x: body changed: total", severity="changed")
    _print_human(_result(findings=[finding]))

    assert "Note:" not in capsys.readouterr().out
