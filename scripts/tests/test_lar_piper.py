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
    assert "gdb -q -ex 'catch throw' -ex run --args lar" in out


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


# ------------------------------------------- WP3: stages and validation

def _load(lar_piper, card, tmp_path, params=()):
    import json
    path = tmp_path / "v.json"
    path.write_text(json.dumps(card))
    return lar_piper.load_pipeline_config(str(path), list(params))


def _invalid(lar_piper, card, tmp_path, params=()):
    with pytest.raises(lar_piper.PiperError) as ei:
        _load(lar_piper, card, tmp_path, params)
    return str(ei.value)


def test_parse_stage_types(lar_piper):
    s = lar_piper._parse_stage("a", "a.fcl")
    assert isinstance(s, lar_piper.SimpleStage) and s.fcl == "a.fcl" and s.name == "a"
    l = lar_piper._parse_stage("b", {"template": "t.fcl", "n_step": 12,
                                     "delete_intermediate_products": "yes",
                                     "last_step_products": "move"})
    assert isinstance(l, lar_piper.LoopStage)
    assert (l.n_step, l.skip_step, l.delete_intermediate, l.last_step_mode) == (12, 0, True, "move")
    assert l.n_digits == 2 and l.kind_label.endswith("12")


def test_parse_stage_unsupported_type(lar_piper):
    with pytest.raises(lar_piper.PiperError) as ei:
        lar_piper._parse_stage("a", 3)
    assert "unsupported definition type (int). Expected str or dict." in str(ei.value)


@pytest.mark.parametrize("fmt, expected", [
    ("04d", "0007"), ("{:04d}", "0007"), ("%04d", "0007"), (None, "7"),
])
def test_loop_stage_fmt_index(lar_piper, fmt, expected):
    st = lar_piper.LoopStage(name="x", template="t", n_step=10, index_format=fmt)
    assert st.fmt_index(7) == expected


@pytest.mark.parametrize("value, expected", [
    (True, True), (False, False), (1, True), (0, False),
    ("True", True), ("False", False), ("yes", True), ("No", False),
    ("ON", True), ("off", False), ("1", True), ("0", False),
])
def test_as_bool_truth_table(lar_piper, value, expected):
    assert lar_piper._as_bool(value, "k") is expected


@pytest.mark.parametrize("value", ["maybe", 2, -1, 1.5, None, [], ""])
def test_as_bool_rejects(lar_piper, value):
    with pytest.raises(lar_piper.PiperError) as ei:
        lar_piper._as_bool(value, "mykey")
    assert "mykey" in str(ei.value)


def test_keep_last_art_false_override_dry_run(run_piper):
    out, _, code = run_piper(["-n", "-p", "keep_last_art_file=False"], card_simple())
    assert code == 0
    reco = [l for l in out.splitlines() if "$ " in l and "reco.fcl" in l][0]
    assert " -o " not in reco and " -T " in reco


def test_keep_last_art_string_false_is_false(lar_piper, tmp_path):
    card = card_simple()
    card["keep_last_art_file"] = "False"
    assert _load(lar_piper, card, tmp_path).keep_last_art_file is False


def _with(card, **kw):
    card = card_simple() if card is None else card
    card.update(kw)
    return card


def _loop_with(**stage_kw):
    card = loop_card(None)
    card["stages"]["loop"].pop("loop_index_format", None)
    card["stages"]["loop"].update(stage_kw)
    return card


@pytest.mark.parametrize("card_fn, expected", [
    (lambda: _with(None, sequence=["gen", "nostage"]), "nostage"),
    (lambda: _with(None, sequence=[]), "sequence is empty"),
    (lambda: _with(None, sequence="gen"), "sequence must be a list"),
    (lambda: _with(None, sequence=["gen", 3]), "sequence must be a list of stage names"),
    (lambda: _with(None, stages=["gen.fcl"]), "stages must be a mapping"),
    (lambda: _with(None, stages={"gen": 5}, sequence=["gen"]), "unsupported definition type"),
    (lambda: _with(None, first_stage="x"), "first_stage must be an integer"),
    (lambda: _with(None, first_stage=True), "first_stage must be an integer"),
    (lambda: _with(None, last_stage=1.5), "last_stage must be an integer"),
    (lambda: _with(None, first_stage=3), "first_stage must be in 0..2"),
    (lambda: _with(None, first_stage=-1), "first_stage must be in 0..2"),
    (lambda: _with(None, last_stage=3), "last_stage must be in 0..2"),
    (lambda: _with(None, first_stage=2, last_stage=1), "first_stage (2) must be <= last_stage (1)"),
    (lambda: _loop_with(template=""), "stages.loop.template"),
    (lambda: _loop_with(template=4), "stages.loop.template"),
    (lambda: _loop_with(n_step=0), "stages.loop.n_step must be an integer >= 1, got 0"),
    (lambda: _loop_with(n_step=True), "stages.loop.n_step must be an integer >= 1"),
    (lambda: _loop_with(n_step="abc"), "stages.loop.n_step must be an integer"),
    (lambda: _loop_with(skip_step=3), "stages.loop.skip_step must be < n_step"),
    (lambda: _loop_with(skip_step=-1), "stages.loop.skip_step must be an integer >= 0"),
    (lambda: _loop_with(last_step_products="copy"), "stages.loop.last_step_products"),
    (lambda: _loop_with(loop_index_format="{:zz}"), "stages.loop.loop_index_format"),
    (lambda: _loop_with(loop_index_format=4), "stages.loop.loop_index_format must be a string"),
    (lambda: _loop_with(generator_command=["sed"]), "stages.loop.generator_command must be a string"),
    (lambda: _loop_with(delete_intermediate_products="maybe"), "stages.loop.delete_intermediate_products"),
    (lambda: _with(None, input_files=5), "input_files must be a string or a list"),
    (lambda: _with(None, input_file_lists=[1]), "input_file_lists must be a string or a list"),
    (lambda: _with(None, n_events="many"), "n_events must be an integer"),
    (lambda: _with(None, skip_events=1.5), "skip_events must be an integer"),
    (lambda: _with(None, keep_last_art_file="maybe"), "keep_last_art_file must be a boolean"),
    (lambda: _with(None, keep_last_hist_file=2), "keep_last_hist_file must be a boolean"),
    (lambda: _with(None, first_event={"run": 1}), "first_event is missing required keys"),
    (lambda: _with(None, first_event=5), "first_event must be a mapping"),
])
def test_validation_errors(lar_piper, tmp_path, card_fn, expected):
    msg = _invalid(lar_piper, card_fn(), tmp_path)
    assert msg.startswith("invalid pipeline configuration:")
    assert expected in msg


def test_loop_n_step_is_required(lar_piper, tmp_path):
    card = _loop_with()
    del card["stages"]["loop"]["n_step"]
    assert "stages.loop.n_step is required" in _invalid(lar_piper, card, tmp_path)


def test_all_errors_reported_at_once(lar_piper, tmp_path):
    card = _loop_with(n_step=0)
    card["n_events"] = "many"
    msg = _invalid(lar_piper, card, tmp_path)
    lines = msg.splitlines()
    assert any("n_step" in l for l in lines)
    assert any("n_events" in l for l in lines)
    assert all(l.startswith("  - ") for l in lines[1:])


def test_integer_strings_accepted(lar_piper, tmp_path):
    cfg = _load(lar_piper, loop_card(None), tmp_path,
                ["stages.loop.n_step=5", "n_events=3"])
    assert cfg.stages["loop"].n_step == 5 and cfg.n_events == 3


def test_last_stage_defaults_to_end(lar_piper, tmp_path):
    cfg = _load(lar_piper, card_simple(), tmp_path)
    assert cfg.last_stage_run == 2 and cfg.first_stage == 0


def test_duplicate_sequence_entry_warns(run_piper):
    card = card_simple()
    card["sequence"].append("gen")
    out, err, code = run_piper(["-n"], card)
    assert code == 0
    assert "more than once" in err


def test_empty_pipeline_name_warns(run_piper):
    card = card_simple()
    card["pipeline_name"] = ""
    out, err, code = run_piper(["-n"], card)
    assert code == 0
    assert "pipeline_name is empty" in err


def test_validation_failure_exits_nonzero_via_main(run_piper):
    card = loop_card(None)
    card["stages"]["loop"]["n_step"] = 0
    out, err, code = run_piper(["-n"], card)
    assert code != 0 and "invalid pipeline configuration" in err


# ------------------------------------------------------------ WP4
import subprocess
import sys


def test_is_url_and_source_args(lar_piper, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for u in ("http://h/x", "https://h/x", "root://host//eos/x.root", "xroot://h//x"):
        assert lar_piper._is_url(u)
    assert not lar_piper._is_url("/eos/x.root") and not lar_piper._is_url("a/root://x")
    args = lar_piper.build_input_files_args(["root://host//eos/x.root", "rel/in.root"])
    assert args == ["-s", "root://host//eos/x.root", "-s", str(tmp_path / "rel/in.root")]
    assert lar_piper.build_input_file_lists_args(["l.txt"]) == ["-S", str(tmp_path / "l.txt")]


def _stages(lar_piper, card, tmp_path):
    return _load(lar_piper, card, tmp_path)


def test_fcl_in_launch_cwd_stored_absolute(lar_piper, tmp_path, monkeypatch, fhicl_dir):
    (tmp_path / "local.fcl").write_text("#")
    monkeypatch.chdir(tmp_path)
    card = card_simple()
    card["stages"]["gen"] = "local.fcl"
    cfg = _load(lar_piper, card, tmp_path)
    lar_piper.preflight_check_fcls(cfg, False)
    assert cfg.stages["gen"].fcl_path == str(tmp_path / "local.fcl")


def test_fcl_via_relative_fhicl_path_entry_stored_absolute(lar_piper, tmp_path, monkeypatch):
    sub = tmp_path / "sub"
    sub.mkdir()
    for n in ("gen.fcl", "detsim.fcl", "reco.fcl"):
        (sub / n).write_text("#")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FHICL_FILE_PATH", "sub")
    cfg = _load(lar_piper, card_simple(), tmp_path)
    lar_piper.preflight_check_fcls(cfg, False)
    assert cfg.stages["gen"].fcl_path == str(sub / "gen.fcl")


def test_fcl_in_absolute_fhicl_dir_keeps_bare_name(lar_piper, tmp_path, monkeypatch, fhicl_dir):
    monkeypatch.chdir(tmp_path)
    cfg = _load(lar_piper, card_simple(), tmp_path)
    lar_piper.preflight_check_fcls(cfg, False)
    assert cfg.stages["gen"].fcl_path == "gen.fcl"


def test_loop_template_stored_absolute(lar_piper, tmp_path, monkeypatch, fhicl_dir):
    monkeypatch.chdir(tmp_path)
    cfg = _load(lar_piper, loop_card(None), tmp_path)
    lar_piper.preflight_check_fcls(cfg, False)
    assert cfg.stages["loop"].template_path == str(fhicl_dir / "loop_template.fcl")


def test_dry_run_missing_template_warns_with_placeholder(run_piper):
    card = loop_card(None)
    card["stages"]["loop"]["template"] = "absent.fcl"
    out, err, code = run_piper(["-n"], card)
    assert code == 0 and "<absent.fcl>" in out and "absent.fcl" in err


def test_gdb_dry_run_argv_has_no_time(run_piper):
    out, err, code = run_piper(["-n", "--gdb"], card_simple())
    assert code == 0
    cmds = [l for l in out.splitlines() if "$ " in l]
    assert cmds and all("/usr/bin/time" not in l for l in cmds)
    assert all("$ gdb -q -ex 'catch throw' -ex run --args lar" in l for l in cmds)
    assert "disabled under --gdb" in out


def test_time_unavailable_warns_and_disables(run_piper, lar_piper, monkeypatch):
    monkeypatch.setattr(lar_piper, "_time_available", lambda: False)
    out, err, code = run_piper(["-n"], card_simple())
    assert code == 0
    assert "/usr/bin/time" not in out.replace("not found", "")
    assert "$ lar -c gen.fcl" in out
    assert "/usr/bin/time not found" in err


def _fake_run(calls, rc=0):
    def fake(argv, cwd=None, check=False, shell=False, **kw):
        calls.append((argv, cwd, shell))
        if rc:
            if check:
                raise subprocess.CalledProcessError(rc, argv)
            return subprocess.CompletedProcess(argv, rc)
        if not shell:
            args = list(argv)
            for flag in ("-o", "-T"):
                if flag in args:
                    pathlib.Path(args[args.index(flag) + 1]).write_text("x")
        return subprocess.CompletedProcess(argv, 0)
    return fake


def _exec_card():
    return {
        "pipeline_name": "p", "n_events": 2,
        "stages": {"gen": "gen.fcl",
                   "loop": {"template": "loop_template.fcl", "n_step": 2}},
        "sequence": ["gen", "loop"],
    }


def test_execution_uses_argv_lists_and_cwd(run_piper, lar_piper, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(subprocess, "run", _fake_run(calls))
    before = tmp_path
    out, err, code = run_piper(["--no-timeit"], _exec_card())
    assert code == 0, err
    assert os.getcwd() == str(before)
    assert [c[2] for c in calls] == [False] * 3
    assert all(isinstance(c[0], list) and c[0][0] == "lar" for c in calls)
    assert [c[1] for c in calls] == [
        f"{tmp_path}/gen", f"{tmp_path}/loop/step_0", f"{tmp_path}/loop/step_1"]
    assert calls[0][0][:3] == ["lar", "-c", "gen.fcl"]
    assert calls[1][0][:3] == ["lar", "-c", f"{tmp_path}/loop/step_0/loop.fcl"]
    # last step published as symlinks
    link = tmp_path / "loop" / "loop_p.art.root"
    assert link.is_symlink() and link.exists()


def test_execution_failure_propagates_exit_code(run_piper, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run([], rc=3))
    out, err, code = run_piper(["--no-timeit"], _exec_card())
    assert code == 3 and "failed (exit code 3)" in err


def test_generator_command_runs_in_step_dir(run_piper, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(subprocess, "run", _fake_run(calls))
    card = _exec_card()
    card["stages"]["loop"]["generator_command"] = "sed 's/X/{gen_idx}/'"
    out, err, code = run_piper(["--no-timeit"], card)
    assert code == 0, err
    gens = [c for c in calls if c[2]]
    assert len(gens) == 2 and gens[0][1] == f"{tmp_path}/loop/step_0"
    assert isinstance(gens[0][0], str) and gens[0][0].startswith("sed 's/X/0/'")


def test_run_pipeline_resolves_lazily(lar_piper, monkeypatch, tmp_path, fhicl_dir):
    monkeypatch.chdir(tmp_path)
    cfg = _load(lar_piper, loop_card(None), tmp_path)
    lar_piper.run_pipeline(cfg, lar_piper.RunOptions(dry_run=True))
    assert cfg.stages["loop"].template_path == str(fhicl_dir / "loop_template.fcl")


def test_publish_symlink_over_existing_file(lar_piper, tmp_path):
    (tmp_path / "step").mkdir()
    src = tmp_path / "step" / "a.root"
    src.write_text("new")
    dst = tmp_path / "a.root"
    dst.write_text("old")
    lar_piper._publish_last_step([(str(src), str(dst))], "symlink", str(tmp_path), False)
    assert dst.is_symlink() and dst.read_text() == "new"


def test_publish_move_over_existing_symlink(lar_piper, tmp_path):
    (tmp_path / "step").mkdir()
    src = tmp_path / "step" / "a.root"
    src.write_text("new")
    dst = tmp_path / "a.root"
    os.symlink("step/a.root", dst)
    lar_piper._publish_last_step([(str(src), str(dst))], "move", str(tmp_path), False)
    assert not dst.is_symlink() and dst.read_text() == "new" and not src.exists()


@pytest.mark.parametrize("mode", ["symlink", "move"])
def test_publish_missing_source_warns(lar_piper, tmp_path, capsys, mode):
    dst = tmp_path / "a.root"
    lar_piper._publish_last_step([(str(tmp_path / "nope"), str(dst))], mode, str(tmp_path), False)
    assert not os.path.lexists(dst)
    assert "not found" in capsys.readouterr().err


def test_generator_command_literal_braces_rejected(lar_piper, tmp_path):
    card = _loop_with(generator_command="awk '{print $1}'")
    msg = _invalid(lar_piper, card, tmp_path)
    assert "generator_command" in msg and "{{" in msg


# ------------------------------------------------------------------ WP5

def _cmd_lines(out):
    return [l.split("$ ", 1)[1] for l in out.splitlines() if "$ " in l]


def _ev_card(**kw):
    card = card_simple()
    card.update(n_events=5, skip_events=2, first_event={"run": 1, "subrun": 2, "event": 3})
    card.update(kw)
    return card


def test_event_selection_only_on_first_call(run_piper):
    out, _, code = run_piper(["-n"], _ev_card())
    assert code == 0
    cmds = _cmd_lines(out)
    assert len(cmds) == 3
    assert "-c gen.fcl -n 5 --nskip 2 -e 1:2:3 -o " in cmds[0]
    for c in cmds[1:]:
        assert "-n -1" in c and "--nskip" not in c and " -e " not in c


def test_event_selection_first_stage_simple(run_piper):
    out, _, code = run_piper(["-n"], _ev_card(first_stage=2))
    assert code == 0
    cmds = _cmd_lines(out)
    assert len(cmds) == 1 and "reco.fcl" in cmds[0]
    assert "-n 5 --nskip 2 -e 1:2:3" in cmds[0]


def _loop3_card(**kw):
    card = _ev_card(**kw)
    card["stages"]["loop"] = {"template": "loop_template.fcl", "n_step": 3}
    card["sequence"] = ["loop", "reco"]
    return card


def test_event_selection_loop_entry_with_skip_step(run_piper):
    card = _loop3_card()
    card["stages"]["loop"]["skip_step"] = 1
    out, _, code = run_piper(["-n"], card)
    assert code == 0
    cmds = _cmd_lines(out)
    assert len(cmds) == 3   # steps 1, 2 and reco
    assert "-n 5 --nskip 2 -e 1:2:3" in cmds[0] and "step_1" in cmds[0]
    assert "-n -1" in cmds[1] and "step_2" in cmds[1] and "--nskip" not in cmds[1]
    assert "-n -1" in cmds[2] and " -e " not in cmds[2]


def test_event_selection_loop_stage0_gets_nskip(run_piper):
    out, _, code = run_piper(["-n"], _loop3_card())
    cmds = _cmd_lines(out)
    assert "-n 5 --nskip 2 -e 1:2:3" in cmds[0] and "step_0" in cmds[0]
    for c in cmds[1:]:
        assert "-n -1" in c and "--nskip" not in c and " -e " not in c


def test_event_selection_no_nskip_when_zero(run_piper):
    out, _, code = run_piper(["-n"], _ev_card(skip_events=0))
    assert code == 0
    assert "--nskip" not in out
    out, _, _ = run_piper(["-n"], _loop3_card(skip_events=0))
    assert "--nskip" not in out


def test_first_stage_ignores_inputs_with_warning(run_piper, tmp_path):
    (tmp_path / "in.root").write_text("")
    out, err, code = run_piper(["-n"], _ev_card(first_stage=1, input_files=["in.root"]))
    assert code == 0
    assert err.count("ignored because first_stage") == 1
    assert "in.root" not in "".join(_cmd_lines(out))


@pytest.mark.parametrize("value, ok", [(-1, True), (1, True), (0, False), (-2, False)])
def test_n_events_range(lar_piper, tmp_path, value, ok):
    card = card_simple()
    card["n_events"] = value
    if ok:
        assert _load(lar_piper, card, tmp_path).n_events == value
    else:
        assert "n_events must be an integer >= 1, or -1" in _invalid(lar_piper, card, tmp_path)


def test_n_events_required(lar_piper, tmp_path):
    card = card_simple()
    del card["n_events"]
    assert "n_events is required" in _invalid(lar_piper, card, tmp_path)
    card["n_events"] = None
    assert "n_events is required" in _invalid(lar_piper, card, tmp_path)


def test_n_events_string_override_ok(lar_piper, tmp_path):
    card = card_simple()
    del card["n_events"]
    assert _load(lar_piper, card, tmp_path, ["+n_events=10"]).n_events == 10


def test_delete_intermediate_removes_art_and_tfile(run_piper, monkeypatch, tmp_path):
    monkeypatch.setattr(subprocess, "run", _fake_run([]))
    card = {"pipeline_name": "p", "n_events": 2,
            "stages": {"loop": {"template": "loop_template.fcl", "n_step": 3,
                                "delete_intermediate_products": True}},
            "sequence": ["loop"]}
    out, err, code = run_piper(["--no-timeit"], card)
    assert code == 0, err
    for i in (0, 1):
        for ext in ("art", "tfile"):
            assert not (tmp_path / "loop" / f"step_{i}" / f"loop_p.{ext}.root").exists()
    for ext in ("art", "tfile"):
        assert (tmp_path / "loop" / "step_2" / f"loop_p.{ext}.root").exists()
        link = tmp_path / "loop" / f"loop_p.{ext}.root"
        assert link.is_symlink() and link.exists()
    assert out.count("deleted:") == 4


# ------------------------------------------------------------------ WP6
# Terminal output: literal brackets are escaped with _esc(), so text such as
# "[step 0]" or a list repr survives both the rich and the plain-text path.

def test_loop_step_prefix_is_visible_in_dry_run(run_piper, tmp_path):
    out, _, code = run_piper(["-n"], card_loop(tmp_path))
    assert code == 0
    assert "[step 0]" in out and "[step 2]" in out


def test_stage_separator_shows_kind_tags(run_piper, tmp_path):
    out, _, _ = run_piper(["-n"], card_simple())
    assert "Stage 1/3: gen  [simple]" in out
    out, _, _ = run_piper(["-n"], card_loop(tmp_path))
    assert "[loop ×3]" in out


def test_esc_strip_markup_round_trip(lar_piper):
    assert lar_piper._strip_markup("[bold]x[/bold] " + lar_piper._esc("[a] b[1]")) == "x [a] b[1]"


@pytest.mark.parametrize("name", ["run[1]", "run[bold]"])
def test_bracketed_pipeline_name_appears_intact_in_commands(run_piper, name):
    card = card_simple()
    card["pipeline_name"] = name
    out, _, code = run_piper(["-n"], card)
    assert code == 0
    cmds = _cmd_lines(out)
    assert len(cmds) == 3 and all(name in c for c in cmds)


def test_list_repr_in_validation_error_keeps_brackets(run_piper):
    card = card_simple()
    card["sequence"] = [1, 2]
    out, err, code = run_piper(["-n"], card)
    assert code != 0
    assert "got [1, 2]" in err


def test_timing_summary_lists_completed_stages_on_failure(run_piper, monkeypatch):
    def fake(argv, cwd=None, check=False, shell=False, **kw):
        if any("detsim.fcl" in a for a in argv):
            raise subprocess.CalledProcessError(3, argv)
        args = list(argv)
        for flag in ("-o", "-T"):
            if flag in args:
                pathlib.Path(args[args.index(flag) + 1]).write_text("x")
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(subprocess, "run", fake)
    out, err, code = run_piper(["--no-timeit"], card_simple())
    assert code == 3
    assert "failed (exit code 3)" in err
    assert "Timing summary" in out
    summary = out.split("Timing summary", 1)[1]
    names = [l.split()[0] for l in summary.splitlines() if l.strip()]
    assert "gen" in names and "TOTAL" in names
    assert "detsim" not in names


# ---------------------------------------------------------------------------
# Follow-up fixes after WP8
# ---------------------------------------------------------------------------

def test_malformed_param_value_is_a_clean_error(run_piper):
    # With PyYAML this used to raise yaml.YAMLError (traceback); without it the
    # raw string is kept and rejected by validation. Either way: clean failure.
    _, err, code = run_piper(["-n", "-p", "n_events=[1,"], card_simple())
    assert code != 0
    assert "Traceback" not in err


def test_negative_skip_events_rejected(lar_piper, tmp_path):
    card = card_simple()
    card["skip_events"] = -1
    assert "skip_events must be an integer >= 0" in _invalid(lar_piper, card, tmp_path)


def test_dry_run_does_not_flag_outputs_of_earlier_stages(run_piper):
    out, _, code = run_piper(["-n"], _ev_card())
    assert code == 0
    assert "input not found" not in out


def test_unknown_extension_message_lists_jsonc(lar_piper):
    with pytest.raises(lar_piper.PiperError) as e:
        lar_piper.load_config_file("card.toml")
    assert ".jsonc" in str(e.value)
