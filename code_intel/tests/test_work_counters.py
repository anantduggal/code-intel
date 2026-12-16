"""The profiling API measures work separately for each invocation of a stage."""

import json

import click
from click.testing import CliRunner

from code_intel.profiling import count_work, profile_build, stage


def test_work_is_local_to_each_stage_and_build(tmp_path):
    @click.command()
    @profile_build
    def command():
        stage("parse")
        count_work("files")
        count_work("files", 3)
        stage("parse")
        count_work("symbols", 0)

    runner = CliRunner()
    assert runner.invoke(command).exit_code == 0
    for run in range(2):
        path = tmp_path / f"run-{run}.json"
        assert runner.invoke(command, ["--profile", str(path)]).exit_code == 0
        stages = json.loads(path.read_text())["stages"]
        assert [(s["stage"], s.get("work")) for s in stages] == [
            ("setup", None),
            ("parse", {"files": 4}),
            ("parse", {"symbols": 0}),
        ]
