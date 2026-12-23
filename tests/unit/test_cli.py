import pytest

from taskmaster import __version__
from taskmaster.cli import main


def write_config(tmp_path, text):
    path = tmp_path / "taskmaster.yml"
    path.write_text(text, encoding="utf-8")
    return path


def test_no_args_prints_help(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "usage: taskmaster" in out
    assert "--config" in out


def test_version_flag_prints_version(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out == f"taskmaster {__version__}\n"


def test_valid_config_returns_zero(tmp_path, capsys):
    path = write_config(tmp_path, "programs:\n  web:\n    cmd: sleep 10\n")
    assert main(["-c", str(path)]) == 0
    captured = capsys.readouterr()
    assert "configuration OK (1 program(s))" in captured.out
    assert captured.err == ""


def test_invalid_config_returns_two_with_location(tmp_path, capsys):
    path = write_config(
        tmp_path,
        "programs:\n  web:\n    cmd: sleep 10\n    numprocs: 0\n",
    )
    assert main(["-c", str(path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "taskmaster: config error:" in captured.err
    assert "programs.web.numprocs: must be >= 1" in captured.err


def test_missing_config_returns_two(tmp_path, capsys):
    missing = tmp_path / "missing.yml"
    assert main(["-c", str(missing)]) == 2
    err = capsys.readouterr().err
    assert "taskmaster: config error:" in err
    assert "cannot read configuration file" in err
