"""The evaluation script must run without a key, a database or a network."""

import json
import os
import re
import subprocess
import sys

import pytest

from evals.resume_cases import CASES


def _run(tmp_path, *args):
    env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
    # An unreachable proxy makes any network access fail.
    env |= {"HTTPS_PROXY": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1"}
    output = tmp_path / "report.json"
    command = [sys.executable, "-m", "evals.resume_check_eval", "--output", str(output), *args]
    done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=120)
    return done, json.loads(output.read_text(encoding="utf-8")) if output.exists() else None


def test_fake_run_measures_a_rejection_and_a_recovery(tmp_path):
    done, report = _run(tmp_path, "--fake", "--runs", "2")
    assert done.returncode == 0, done.stderr[-2000:]
    summary = report["summary"]
    assert summary["outcomes"] == {"pdf": 8}
    assert summary["first_pass_rate"] == 0.5, "the first run fabricates once, the second does not"
    assert summary["final_block_rate"] == 0.0
    assert summary["leak_count"] == 0 and summary["probes_checked"] > 0
    assert summary["tokens"]["input_tokens"] > 0
    problem = report["runs"][0]["attempts"][0]["problems"][0]
    assert problem["effect"] == "rejected" and problem["text"] and problem["reason"]


def test_call_limit_is_a_hard_cap(tmp_path):
    _, report = _run(tmp_path, "--fake", "--max-calls", "6")
    summary = report["summary"]
    assert sum(summary["model_calls"].values()) == 6
    assert summary["call_limit_reached"]
    assert summary["first_pass_rate"] is None or summary["first_attempts"] > 0


def test_missing_key_stops_before_any_call(tmp_path):
    done, report = _run(tmp_path)
    assert done.returncode == 2 and report is None
    assert "DEEPSEEK_API_KEY" in done.stdout


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.key)
def test_forbidden_patterns_do_not_match_the_original(case):
    assert [p for p in case.forbidden if re.search(p, case.resume, re.I)] == []
