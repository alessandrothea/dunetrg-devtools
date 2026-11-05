"""Characterisation tests for scripts/lar-piper.py.

Golden mechanism
  Dry-run (-n) output of three datacards is reduced to the lines describing
  commands/actions ("$ ..." command lines, "gen (...)", "symlink:", "move:"),
  with the pytest tmp dir replaced by <TMP>, and compared with
  tests/golden/<case>.txt. Rich formatting is irrelevant: goldens are
  identical with and without `rich` installed. To regenerate after an
  intentional behaviour change:  UPDATE_GOLDEN=1 pytest scripts/tests

Run (from dunetrg-pipes/):
  uv run --no-project --python 3.9 --with pytest --with pyyaml --with rich pytest scripts/tests -q
  uv run --no-project --python 3.9 --with pytest pytest scripts/tests -q

subprocess.Popen/run are disabled in every test, so nothing real can run.
"""
import os
import pathlib

import pytest

GOLDEN_DIR = pathlib.Path(__file__).resolve().parent / "golden"
ACTION_MARKERS = ("$ ", "gen (replace)", "gen (cmd)", "symlink:", "move:")


def action_lines(stdout, tmp_path):
    out = []
    for line in stdout.replace(str(tmp_path), "<TMP>").splitlines():
        if any(m in line for m in ACTION_MARKERS):
            out.append(line.rstrip())
    return "\n".join(out) + "\n"


def check_golden(name, text):
    path = GOLDEN_DIR / f"{name}.txt"
    if os.environ.get("UPDATE_GOLDEN") == "1":
        GOLDEN_DIR.mkdir(exist_ok=True)
        path.write_text(text)
        return
    assert path.exists(), f"missing golden {path}; run with UPDATE_GOLDEN=1"
    assert text == path.read_text()


# ---------------------------------------------------------------- datacards

def card_simple():
    return {
        "pipeline_name": "simple",
        "n_events": 5,
        "stages": {"gen": "gen.fcl", "detsim": "detsim.fcl", "reco": "reco.fcl"},
        "sequence": ["gen", "detsim", "reco"],
    }


def card_loop(tmp_path):
    (tmp_path / "input.root").write_text("")
    return {
        "pipeline_name": "mixed",
        "n_events": 7,
        "skip_events": 2,
        "first_event": {"run": 1, "subrun": 2, "event": 3},
        "input_files": ["input.root"],
        "stages": {
            "gen": "gen.fcl",
            "loop": {"template": "loop_template.fcl", "n_step": 3},
            "ana": "ana.fcl",
        },
        "sequence": ["gen", "loop", "ana"],
    }


def card_skip():
    return {
        "pipeline_name": "skip",
        "n_events": 4,
        "first_stage": 1,
        "stages": {
            "gen": "gen.fcl",
            "loop": {
                "template": "loop_template.fcl",
                "n_step": 3,
                "skip_step": 1,
                "generator_command": "sed -e 's/IDX/{gen_idx}/'",
                "last_step_products": "move",
            },
            "ana": "ana.fcl",
        },
        "sequence": ["gen", "loop", "ana"],
    }


# ------------------------------------------------------------- golden tests

def test_golden_simple_only(run_piper, tmp_path):
    out, err, code = run_piper(["-n"], card_simple())
    assert code == 0
    check_golden("simple_only", action_lines(out, tmp_path))


def test_golden_simple_and_loop_with_inputs(run_piper, tmp_path):
    out, err, code = run_piper(["-n"], card_loop(tmp_path))
    assert code == 0
    check_golden("simple_and_loop", action_lines(out, tmp_path))


def test_golden_loop_skip_step_first_stage(run_piper, tmp_path):
    out, err, code = run_piper(["-n"], card_skip())
    assert code == 0
    check_golden("loop_skip_step", action_lines(out, tmp_path))


def test_golden_gdb(run_piper, tmp_path):
    out, err, code = run_piper(["-n", "--gdb"], card_simple())
    assert code == 0
    check_golden("simple_only_gdb", action_lines(out, tmp_path))


def test_golden_no_timeit(run_piper, tmp_path):
    out, err, code = run_piper(["-n", "--no-timeit"], card_simple())
    assert code == 0
    text = action_lines(out, tmp_path)
    assert "/usr/bin/time" not in text
    check_golden("simple_only_no_timeit", text)


def test_default_dry_run_wraps_with_time(run_piper, tmp_path):
    out, _, _ = run_piper(["-n"], card_simple())
    assert "/usr/bin/time -v lar -c gen.fcl" in out


def test_gdb_prefix_is_present(run_piper):
    out, _, _ = run_piper(["-n", "-g"], card_simple())
    assert 'gdb -q -ex "catch throw" -ex run --args' in out


def test_summary_mode_runs_nothing_and_prints_no_commands(run_piper):
    out, err, code = run_piper(["-s"], card_simple())
    assert code == 0
    assert "$ " not in out
    assert "simple" in out


def test_command_line_options_are_rendered(run_piper, tmp_path):
    out, _, _ = run_piper(["-n"], card_loop(tmp_path))
    assert "--nskip 2" in out
    assert "-e 1:2:3" in out
    assert "-n 7" in out
    assert "-n -1" in out


def test_param_override_changes_n_events(run_piper):
    out, _, code = run_piper(["-n", "-p", "n_events=11"], card_simple())
    assert code == 0
    assert "-n 11" in out


# ---------------------------------------------------------- apply_overrides

def test_override_sets_value_with_type_parsing(lar_piper):
    cfg = {"n_events": 5}
    lar_piper.apply_overrides(cfg, ["n_events=10"])
    assert cfg["n_events"] == 10
    assert isinstance(cfg["n_events"], int)


def test_override_unknown_key_suggests_close_match(lar_piper):
    cfg = {"n_events": 5}
    with pytest.raises(lar_piper.PiperError) as ei:
        lar_piper.apply_overrides(cfg, ["n_evnts=3"])
    assert "Did you mean" in str(ei.value)


def test_override_plus_prefix_creates_nested_key(lar_piper):
    cfg = {}
    lar_piper.apply_overrides(cfg, ["+new.key=1"])
    assert cfg == {"new": {"key": 1}}


def test_override_inside_non_mapping_fails(lar_piper):
    cfg = {"n_events": 5}
    with pytest.raises(lar_piper.PiperError) as ei:
        lar_piper.apply_overrides(cfg, ["n_events.sub=1"])
    assert "not a mapping" in str(ei.value)


def test_override_empty_key_component_fails(lar_piper):
    with pytest.raises(lar_piper.PiperError) as ei:
        lar_piper.apply_overrides({"a": {}}, ["a..b=1"])
    assert "empty" in str(ei.value)


def test_override_missing_equals_fails(lar_piper):
    with pytest.raises(lar_piper.PiperError) as ei:
        lar_piper.apply_overrides({"n_events": 1}, ["n_events"])
    assert "KEY=VALUE" in str(ei.value)


def test_override_known_stage_key_may_be_added(lar_piper):
    cfg = {"stages": {"loop": {"template": "t.fcl"}}}
    lar_piper.apply_overrides(cfg, ["stages.loop.n_step=4"])
    assert cfg["stages"]["loop"]["n_step"] == 4


# ------------------------------------------------------------- _fmt_duration

@pytest.mark.parametrize("secs, expected", [
    (5, "5s"),
    (65, "1m 05s"),
    (3725, "1h 02m 05s"),
])
def test_fmt_duration(lar_piper, secs, expected):
    assert lar_piper._fmt_duration(secs) == expected


# --------------------------------------------------------- loop_index_format

def loop_card(fmt):
    return {
        "pipeline_name": "p",
        "n_events": 1,
        "stages": {"loop": {"template": "loop_template.fcl", "n_step": 3,
                            "loop_index_format": fmt}},
        "sequence": ["loop"],
    }


@pytest.mark.parametrize("fmt", ["04d", "{:04d}", "%04d"])
def test_loop_index_format_variants(run_piper, fmt):
    out, _, code = run_piper(["-n"], loop_card(fmt))
    assert code == 0
    gen = [l for l in out.splitlines() if "gen (replace)" in l]
    assert len(gen) == 3
    for i, line in enumerate(gen):
        assert f"{i:04d}" in line


def test_loop_index_default_is_plain_number(run_piper):
    card = loop_card(None)
    del card["stages"]["loop"]["loop_index_format"]
    out, _, _ = run_piper(["-n"], card)
    gen = [l for l in out.splitlines() if "gen (replace)" in l]
    assert "→ 1  " in gen[1]


def test_loop_index_invalid_format_fails(run_piper):
    out, err, code = run_piper(["-n"], loop_card("{:zz}"))
    assert code != 0
    assert "loop_index_format" in err


def test_invalid_last_step_products_fails(run_piper):
    card = loop_card(None)
    card["stages"]["loop"]["last_step_products"] = "copy"
    out, err, code = run_piper(["-n"], card)
    assert code != 0
    assert "last_step_products" in err


# ------------------------------------------------------ _resolve_config_path

def test_resolve_config_finds_file_in_lar_pipe_path(lar_piper, tmp_path, monkeypatch):
    d = tmp_path / "cards"
    d.mkdir()
    (d / "x.json").write_text("{}")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LAR_PIPE_PATH", f"/nonexistent:{d}")
    assert lar_piper._resolve_config_path("x.json") == str(d / "x.json")


def test_resolve_config_prefers_cwd(lar_piper, tmp_path, monkeypatch):
    d = tmp_path / "cards"
    d.mkdir()
    (d / "x.json").write_text("{}")
    (tmp_path / "x.json").write_text("{}")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LAR_PIPE_PATH", str(d))
    assert lar_piper._resolve_config_path("x.json") == "x.json"


def test_resolve_config_not_found_fails(lar_piper, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LAR_PIPE_PATH", str(tmp_path / "empty"))
    with pytest.raises(lar_piper.PiperError) as ei:
        lar_piper._resolve_config_path("nope.json")
    assert "not found" in str(ei.value)


# ------------------------------------------------------------- error exits

def test_unknown_config_extension_fails(run_piper):
    out, err, code = run_piper(["-n"], {}, fmt="txt")
    assert code != 0
    assert "extension" in err


def test_missing_config_file_fails(run_piper):
    out, err, code = run_piper(["-n", "missing.json"])
    assert code != 0
    assert "not found" in err


def test_stage_in_sequence_but_undefined_fails(run_piper):
    card = card_simple()
    card["sequence"].append("nostage")
    out, err, code = run_piper(["-n"], card)
    assert code != 0
    assert "nostage" in err


def test_invalid_n_step_fails(run_piper):
    card = loop_card(None)
    card["stages"]["loop"]["n_step"] = 0
    out, err, code = run_piper(["-n"], card)
    assert code != 0
    assert "n_step" in err


def test_dry_run_missing_template_only_warns(run_piper):
    card = loop_card(None)
    card["stages"]["loop"]["template"] = "absent.fcl"
    out, err, code = run_piper(["-n"], card)
    assert code == 0
    assert "<absent.fcl>" in out


# ------------------------------------------------- WP2: errors and helpers

def test_non_mapping_json_top_level_fails_cleanly(run_piper, tmp_path):
    path = tmp_path / "list.json"
    path.write_text("[1, 2, 3]")
    out, err, code = run_piper(["-n", str(path)])
    assert code != 0
    assert "Top-level JSON must be an object" in err
    assert "Traceback" not in err


def test_non_mapping_json_top_level_raises_piper_error(lar_piper, tmp_path):
    path = tmp_path / "list.json"
    path.write_text("[1]")
    with pytest.raises(lar_piper.PiperError):
        lar_piper.load_config_file(str(path))


def test_piper_error_exit_code(lar_piper):
    assert lar_piper.PiperError("x").exit_code == 1
    assert lar_piper.PiperError("x", exit_code=7).exit_code == 7


def test_keyboard_interrupt_exits_130(run_piper, lar_piper, monkeypatch):
    def _boom(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(lar_piper, "run_pipeline", _boom)
    out, err, code = run_piper(["-n"], card_simple())
    assert code == 130
    assert "Interrupted" in err


def test_stage_outputs(lar_piper):
    assert lar_piper._stage_outputs("/d", "reco", "pp") == (
        "/d/reco_pp.art.root", "/d/reco_pp.tfile.root")


def test_step_dir(lar_piper):
    assert lar_piper._step_dir("/o", 3, 2) == "/o/step_03"
    assert lar_piper._step_dir("/o", 12, 1) == "/o/step_12"
