"""Shared fixtures for the lar-piper tests (see test_lar_piper.py)."""
import importlib.util
import json
import pathlib
import subprocess
import sys

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "lar-piper.py"


def _is_failure(exc):
    """True for SystemExit (current behaviour) or a PiperError (future)."""
    return isinstance(exc, SystemExit) or type(exc).__name__ == "PiperError"


def _exit_code(exc):
    if isinstance(exc, SystemExit):
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    return 1


@pytest.fixture
def expect_failure():
    """expect_failure(callable) -> exit code; fails if callable does not fail.

    Accepts SystemExit or any exception whose class name is 'PiperError'.
    """
    def _expect(func, *args, **kwargs):
        try:
            func(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001
            if _is_failure(exc):
                return _exit_code(exc)
            raise
        raise AssertionError("expected the call to fail, but it returned normally")
    return _expect


@pytest.fixture
def lar_piper(monkeypatch):
    """A fresh copy of the lar-piper module, with subprocess disabled."""
    monkeypatch.setenv("COLUMNS", "10000")
    spec = importlib.util.spec_from_file_location("lar_piper", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "lar_piper", mod)  # needed by @dataclass
    spec.loader.exec_module(mod)

    if mod._RICH:  # wide, unhighlighted consoles; they follow sys.stdout/stderr
        from rich.console import Console
        mod._console = Console(width=10000, highlight=False)
        mod._err_console = Console(width=10000, stderr=True, highlight=False)

    mod._time_available = lambda: True   # host-independent /usr/bin/time wrapping

    def _forbidden(*a, **k):
        raise AssertionError("subprocess must never be called in tests")
    monkeypatch.setattr(subprocess, "Popen", _forbidden)
    monkeypatch.setattr(subprocess, "run", _forbidden)
    return mod


@pytest.fixture
def fhicl_dir(tmp_path, monkeypatch):
    """Fake FHICL_FILE_PATH directory with dummy .fcl files."""
    d = tmp_path / "fhicl"
    d.mkdir()
    for name in ("gen.fcl", "detsim.fcl", "reco.fcl", "ana.fcl"):
        (d / name).write_text("# dummy\n")
    (d / "loop_template.fcl").write_text("# dummy\nseed: @loop_index@\n")
    monkeypatch.setenv("FHICL_FILE_PATH", str(d))
    return d


@pytest.fixture(autouse=True)
def no_lar_pipe_path(monkeypatch):
    monkeypatch.delenv("LAR_PIPE_PATH", raising=False)


@pytest.fixture
def run_piper(lar_piper, fhicl_dir, tmp_path, monkeypatch, capsys):
    """run_piper(args, datacard, fmt="json") -> (stdout, stderr, exit_code).

    If datacard is not None it is written to tmp_path/datacard.<fmt> and its
    path is appended to args. Otherwise args are used unchanged.
    """
    def _run(args, datacard=None, fmt="json"):
        args = list(args)
        if datacard is not None:
            path = tmp_path / f"datacard.{fmt}"
            if fmt in ("yaml", "yml"):
                import yaml
                path.write_text(yaml.safe_dump(datacard))
            else:
                path.write_text(json.dumps(datacard, indent=2))
            args.append(str(path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["lar-piper"] + args)
        code = 0
        try:
            lar_piper.main()
        except BaseException as exc:  # noqa: BLE001
            if not _is_failure(exc):
                raise
            code = _exit_code(exc)
        cap = capsys.readouterr()
        return cap.out, cap.err, code
    return _run
