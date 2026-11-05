#!/usr/bin/env python3
"""
lar-piper — LAr pipeline runner with rich terminal output.

Usage:
  lar-piper [-n|--dry-run] [-s|--summary] [-g|--gdb] [--no-timeit]
            [-p KEY=VALUE ...] <config.(json|jsonc|yaml|yml)>

Notes:
  - Requires `rich` for coloured output (pip install rich).
    Falls back to plain text if rich is not available.
  - YAML requires PyYAML (pip install pyyaml).
  - FCLs and loop templates are looked up as given, then in FHICL_FILE_PATH.
  - Pipeline datacards are searched via LAR_PIPE_PATH.
"""

from __future__ import annotations
import argparse
import difflib
import json
import os
import re
import shlex
import shutil
import sys
import subprocess
import pathlib
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

# ----------------------------
# Constants
# ----------------------------

_GDB_PREFIX = ("gdb", "-q", "-ex", "catch throw", "-ex", "run", "--args")
_TIME_PREFIX = ("/usr/bin/time", "-v")

# Input names with these prefixes are remote URLs: never made absolute/checked on disk.
_URL_PREFIXES = ("http://", "https://", "root://", "xroot://")

# Marker for the implicit (no generator_command) FCL template fallback.
# Safe in FHiCL: the language uses @word:: or @nil, never @word@ with trailing @.
LOOP_INDEX_MARKER = "@loop_index@"

_TOP_LEVEL_KEYS = (
    "pipeline_name", "n_events", "skip_events", "first_stage", "last_stage",
    "first_event", "keep_last_art_file", "keep_last_hist_file",
    "input_files", "input_file_lists", "stages", "sequence",
)
_STAGE_KEYS = (
    "template", "n_step", "skip_step", "generator_command",
    "delete_intermediate_products", "loop_index_format", "last_step_products",
)
_FIRST_EVENT_KEYS = ("run", "subrun", "event")


# ----------------------------
# Rich setup (optional dep)
# ----------------------------

try:
    from rich.console import Console
    from rich.table import Table
    from rich import box as _rich_box
    _console     = Console(highlight=False)
    _err_console = Console(stderr=True, highlight=False)
    _RICH = True
except ImportError:
    _console = _err_console = _rich_box = None
    _RICH = False


def _esc(s: Any) -> str:
    """Escape literal brackets so rich shows them as text.

    Convention: markup tags are written literally; every literal `[` in text
    must be escaped with `_esc()`."""
    return str(s).replace("[", "\\[")


def _strip_markup(s: str) -> str:
    """Plain-text fallback: drop markup tags and un-escape `\\[` back to `[`.

    Convention: markup tags are written literally; every literal `[` in text
    must be escaped with `_esc()`."""
    s = re.sub(r"(?<!\\)\[/?[a-zA-Z#@][^\[\]]*\]", "", s)
    return s.replace("\\[", "[")


def _print(msg: str = "", **kw) -> None:
    """lar-piper stdout message."""
    if _RICH:
        _console.print(msg, **kw)
    else:
        print(_strip_markup(msg))


def _warn(msg: str) -> None:
    """Warning to stderr."""
    if _RICH:
        _err_console.print(f"[yellow]Warning:[/yellow] {msg}")
    else:
        sys.stderr.write(f"Warning: {_strip_markup(msg)}\n")


def _error(msg: str) -> None:
    """Error to stderr (fatal errors are raised as PiperError instead)."""
    if _RICH:
        _err_console.print(f"[bold red]Error:[/bold red] {msg}")
    else:
        sys.stderr.write(f"Error: {_strip_markup(msg)}\n")


# ----------------------------
# Errors
# ----------------------------

class PiperError(Exception):
    """A fatal, user-facing error. main() prints it and exits with exit_code."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


# ----------------------------
# Config loading
# ----------------------------

class JSONWithCommentsDecoder(json.JSONDecoder):
    def decode(self, s: str):
        s = '\n'.join(line if not line.lstrip().startswith('//') else '' for line in s.split('\n'))
        return super().decode(s)


def _import_yaml() -> Any:
    """Return the yaml module, or None if PyYAML is not installed (optional dep)."""
    try:
        import yaml
    except ImportError:
        return None
    return yaml


def _load_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f, cls=JSONWithCommentsDecoder)
    except json.JSONDecodeError as e:
        raise PiperError(f"parsing JSON: {_esc(e)}")
    if not isinstance(data, dict):
        raise PiperError("Top-level JSON must be an object.")
    return data


def _load_yaml(path: str) -> Dict[str, Any]:
    yaml = _import_yaml()
    if yaml is None:
        raise PiperError(
            "YAML requested but PyYAML is not installed.\n"
            "  Install with:  [bold]pip install pyyaml[/bold]\n"
            "  Or convert your YAML to JSON and use that."
        )
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except yaml.YAMLError as e:
        raise PiperError(f"parsing YAML: {_esc(e)}")
    if not isinstance(data, dict):
        raise PiperError("Top-level YAML must be a mapping.")
    return data


_LOADERS = {
    ".json":  _load_json,
    ".jsonc": _load_json,
    ".yaml":  _load_yaml,
    ".yml":   _load_yaml,
}


def load_config_file(path: str) -> Dict[str, Any]:
    """Load a datacard, choosing the loader from the file extension."""
    loader = _LOADERS.get(os.path.splitext(path)[1].lower())
    if loader is None:
        raise PiperError("unknown config extension. Please use one of: .json, .jsonc, .yaml, .yml")
    if not os.path.isfile(path):
        raise PiperError(f"file '{_esc(path)}' not found!")
    return loader(path)


# ----------------------------
# Utilities
# ----------------------------

def as_input_files(node: Any, key: str = "input_files",
                   errors: Optional[List[str]] = None) -> List[str]:
    """Normalise None / string / list-of-strings to a list of strings.
    Anything else is reported in *errors* (or raised if *errors* is None)."""
    if node is None:
        return []
    if isinstance(node, str):
        return [node]
    if isinstance(node, list) and all(isinstance(x, str) for x in node):
        return list(node)
    msg = f"{key} must be a string or a list of strings, got {_esc(repr(node))}"
    if errors is None:
        raise PiperError(msg)
    errors.append(msg)
    return []


def _is_url(s: str) -> bool:
    """True for remote inputs (http/https/root/xroot) that must be passed through untouched."""
    return s.startswith(_URL_PREFIXES)


def _build_source_args(flag: str, files: Sequence[str]) -> List[str]:
    """argv fragment `[flag, path, flag, path, ...]`; local paths are made absolute."""
    args: List[str] = []
    for f in files:
        args.extend([flag, f if _is_url(f) else str(pathlib.Path(f).absolute())])
    return args


def build_input_files_args(files: Sequence[str]) -> List[str]:
    return _build_source_args("-s", files)


def build_input_file_lists_args(lists: Sequence[str]) -> List[str]:
    return _build_source_args("-S", lists)


def _read_list_file(path: str) -> List[str]:
    """Read a plain-text input-list file and return the paths it contains.
    Lines starting with '#' and blank lines are ignored."""
    try:
        with open(path) as fh:
            return [ln.strip() for ln in fh if ln.strip() and not ln.strip().startswith('#')]
    except OSError as exc:
        raise PiperError(f"cannot read input_file_lists entry '[bold]{_esc(path)}[/bold]': {_esc(exc)}")


def _search_env_path(name: str, path_str: str) -> Optional[str]:
    """Search a colon-separated path string for *name* and return the first match, or None.
    The result is os.path.join(directory, name), so it is absolute exactly when the
    matching directory entry was absolute."""
    for directory in path_str.split(":"):
        if not directory:
            continue
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate):
            return candidate
    return None


def _resolve_config_path(name: str) -> str:
    """Resolve a pipeline datacard filename via LAR_PIPE_PATH."""
    if os.path.isabs(name) or os.path.isfile(name):
        return name
    lar_pipe_path = os.environ.get("LAR_PIPE_PATH", "")
    found = _search_env_path(name, lar_pipe_path)
    if found:
        return found
    searched = [d for d in lar_pipe_path.split(":") if d]
    locations = ["<CWD>"] + searched
    raise PiperError(
        f"config '[bold]{_esc(name)}[/bold]' not found in: {_esc(', '.join(locations))}\n"
        f"  Set [bold]LAR_PIPE_PATH[/bold] to a colon-separated list of datacard directories."
    )


def _resolve_fcl(name: str, bare_if_absolute_dir: bool = False) -> Optional[Tuple[str, str]]:
    """Locate a FCL file. Returns (found, stored) or None if not found.

    Lookup order: absolute path, CWD-relative path, then FHICL_FILE_PATH.
    *found* is the path where the file lives (for display). *stored* is what to
    use later, from any working directory:
      - absolute input name              -> unchanged
      - CWD match / relative-dir match   -> os.path.abspath(match)
      - match in an absolute FHICL dir   -> the bare *name* if *bare_if_absolute_dir*
                                            (lar does its own lookup), else the found path.
    """
    if os.path.isabs(name):
        return (name, name) if os.path.isfile(name) else None
    if os.path.isfile(name):
        return name, os.path.abspath(name)
    found = _search_env_path(name, os.environ.get("FHICL_FILE_PATH", ""))
    if found is None:
        return None
    if os.path.isabs(found):
        return found, (name if bare_if_absolute_dir else found)
    return found, os.path.abspath(found)


# ----------------------------
# Pipeline configuration
# ----------------------------

@dataclass
class SimpleStage:
    """A stage running one FCL file as-is."""
    name:     str
    fcl:      str
    fcl_path: Optional[str] = None      # set by preflight_check_fcls (see _resolve_fcl)

    @property
    def kind_label(self) -> str:
        return "simple"

    @property
    def fcl_name(self) -> str:
        """The FCL file to resolve in the pre-flight check."""
        return self.fcl


@dataclass
class LoopStage:
    """A stage running `lar` n_step times with per-step FCLs from a template."""
    name:                str
    template:            str
    n_step:              int
    skip_step:           int = 0
    generator_command:   Optional[str] = None
    delete_intermediate: bool = False
    index_format:        Optional[str] = None
    last_step_mode:      str = "symlink"
    template_path:       Optional[str] = None   # set by preflight_check_fcls (see _resolve_fcl)

    @property
    def kind_label(self) -> str:
        return f"loop \u00d7{self.n_step}"

    @property
    def fcl_name(self) -> str:
        """The FCL file to resolve in the pre-flight check."""
        return self.template

    @property
    def n_digits(self) -> int:
        """Width of the zero-padded step directory index."""
        return len(str(max(self.n_step - 1, 0)))

    def fmt_index(self, i: int) -> str:
        """Render the loop index per 'loop_index_format' (spec '04d', '{:04d}' or '%04d')."""
        if not self.index_format:
            return str(i)
        fmt = str(self.index_format)
        if "%" in fmt:
            return fmt % i
        if "{" in fmt:
            return fmt.format(i)
        return format(i, fmt)


Stage = Union[SimpleStage, LoopStage]


@dataclass
class PipelineConfig:
    config_path:         str
    pipeline_name:       str
    n_events:            int
    skip_events:         int
    first_stage:         int
    last_stage_run:      int             # resolved index of the last stage to execute
    first_event:         Any
    first_event_opt:     List[str]       # pre-built lar argv fragment, e.g. ["-e", "1:2:3"] (empty if not set)
    keep_last_art_file:  bool
    keep_last_hist_file: bool
    input_files:         List[str]
    input_file_lists:    List[str]
    stages:              Dict[str, Stage]
    sequence:            List[str]


# ----------------------------
# Run options
# ----------------------------

@dataclass(frozen=True)
class RunOptions:
    dry_run:  bool
    use_gdb:  bool = False
    timeit:   bool = True


# ----------------------------
# Input validation
# ----------------------------

def _check_input_files(files: List[str], dry_run: bool) -> None:
    """Verify that each path in *files* is accessible (local) or a recognised URL.
    In dry-run mode reports status without exiting."""
    if not files:
        return
    missing: List[str] = []
    for f in files:
        if _is_url(f):
            if dry_run:
                _print(f"  [blue]↗[/blue] input url:       [dim]{_esc(f)}[/dim]")
        elif os.path.isfile(f):
            if dry_run:
                _print(f"  [green]✔[/green] input exists:    [dim]{_esc(f)}[/dim]")
        else:
            if dry_run:
                _print(f"  [yellow]✘ input not found: {_esc(f)}[/yellow]")
            else:
                missing.append(f)
    if missing:
        # Report every missing file; the last one is raised so main() exits.
        for f in missing[:-1]:
            _error(f"input file not found: [bold]{_esc(f)}[/bold]")
        raise PiperError(f"input file not found: [bold]{_esc(missing[-1])}[/bold]")


def _check_input_file_lists(list_files: List[str], dry_run: bool) -> None:
    """Verify each list file is accessible, then verify every path it contains.
    Delegates to _check_input_files for the actual per-path checks."""
    if not list_files:
        return
    _check_input_files(list_files, dry_run)
    for lf in list_files:
        if os.path.isfile(lf):
            _check_input_files(_read_list_file(lf), dry_run)


# ----------------------------
# FCL resolution / preflight
# ----------------------------

def _resolve_stage_fcls(cfg: PipelineConfig, dry_run: bool
                        ) -> List[Tuple[int, str, str, Optional[str]]]:
    """Resolve the FCL of every in-range stage once and store the result on the
    stage (SimpleStage.fcl_path / LoopStage.template_path). Returns display rows
    (idx, stage name, fcl name, found path or None).

    Lookup (both stage kinds): absolute path, CWD, FHICL_FILE_PATH. In dry-run a
    missing loop template gets a '<name>' placeholder (with a warning); a missing
    simple FCL stays unresolved (None)."""
    rows: List[Tuple[int, str, str, Optional[str]]] = []
    for idx, name in enumerate(cfg.sequence):
        if idx < cfg.first_stage or idx > cfg.last_stage_run:
            continue
        stage = cfg.stages[name]
        hit = _resolve_fcl(stage.fcl_name, bare_if_absolute_dir=isinstance(stage, SimpleStage))
        found = hit[0] if hit else None
        stored = hit[1] if hit else None
        if isinstance(stage, LoopStage):
            if stored is None and dry_run:
                _warn(
                    f"template '[bold]{_esc(stage.template)}[/bold]' not found in FHICL_FILE_PATH — "
                    f"using placeholder in dry-run output."
                )
                stage.template_path = f"<{stage.template}>"
            else:
                stage.template_path = stored
        else:
            stage.fcl_path = stored
        rows.append((idx, name, stage.fcl_name, found))
    return rows


def preflight_check_fcls(cfg: PipelineConfig, dry_run: bool) -> None:
    """Resolve all FCL files for stages that will run (storing the results on the
    stages) and report. Collects all failures before reporting so the user sees
    everything at once."""
    rows = _resolve_stage_fcls(cfg, dry_run)

    missing = [r for r in rows if r[3] is None]

    table_rows: List[List[str]] = []
    for idx, name, fcl_name, resolved in rows:
        status = (
            f"[green]\u2714[/green] [dim]{_esc(resolved)}[/dim]" if resolved
            else "[bold red]\u2718  not found[/bold red]"
        )
        table_rows.append([str(idx), _esc(name), _esc(fcl_name), status])
    _render_table(
        "Pre-flight FCL check",
        [("#",     {"style": "dim", "width": 3}),
         ("Stage", {"style": "bold"}),
         ("FCL",   {"style": "cyan"}),
         ("Status", {})],
        table_rows,
    )

    if missing:
        if dry_run:
            _warn(f"{len(missing)} FCL file(s) not found (dry-run: continuing anyway)")
        else:
            raise PiperError(
                f"{len(missing)} FCL file(s) could not be resolved. "
                f"Check FHICL_FILE_PATH and stage definitions."
            )


# ----------------------------
# Output helpers
# ----------------------------

def _stage_rule(i: int, total: int, name: str, stage: Stage) -> None:
    """Print a stage separator using rich Rule or a plain bar."""
    tag = f"[{stage.kind_label}]"
    title = f"Stage {i + 1}/{total}: {name}  {tag}"
    if _RICH:
        _console.print()
        _console.rule(f"[bold green]{_esc(title)}[/bold green]", style="dim white", align="left")
    else:
        bar = "\u2500" * max(60, len(title) + 4)
        print(f"\n{bar}\n  {title}\n{bar}")


def _render_table(
    title: Optional[str],
    columns: Sequence[Tuple[str, Dict[str, Any]]],
    rows: Sequence[Sequence[str]],
    show_header: bool = True,
    row_styles: Optional[Sequence[str]] = None,
    footer: Optional[Sequence[str]] = None,
) -> None:
    """Print a table as a rich Table, or as fixed-width plain text without rich.

    *title* is plain text (bold rule with rich, underlined heading without).
    *columns* holds (header, add_column kwargs) pairs. Cells are markup strings:
    escape literal brackets with _esc(). *footer*, if given, is printed after a
    separator line (used for TOTAL rows)."""
    if _RICH:
        if title:
            _console.print()
            _console.rule(f"[bold]{_esc(title)}[/bold]", style="dim white", align="left")
        if show_header:
            tbl = Table(show_header=True, box=_rich_box.SIMPLE)
        else:
            tbl = Table(show_header=False, box=None, padding=(0, 2))
        for header, kwargs in columns:
            tbl.add_column(header, **kwargs)
        for i, row in enumerate(rows):
            tbl.add_row(*row, style=row_styles[i] if row_styles else None)
        if footer:
            tbl.add_section()
            tbl.add_row(*footer)
        _console.print(tbl)
        return

    if title:
        print(f"\n{title}")
        print("-" * max(40, len(title)))
    headers = [h for h, _ in columns]
    right = [kwargs.get("justify") == "right" for _, kwargs in columns]
    body = [[_strip_markup(c) for c in row] for row in rows]
    foot = [_strip_markup(c) for c in footer] if footer else None
    measured = body + ([foot] if foot else []) + ([headers] if show_header else [])
    widths = [max((len(r[j]) for r in measured), default=0) for j in range(len(columns))]

    def line(cells: Sequence[str]) -> str:
        parts = [c.rjust(widths[j]) if right[j] else c.ljust(widths[j])
                 for j, c in enumerate(cells)]
        return ("  " + "  ".join(parts)).rstrip()

    rule_line = "  " + "  ".join("-" * w for w in widths)
    if show_header:
        print(line(headers))
        print(rule_line)
    for r in body:
        print(line(r))
    if foot:
        print(rule_line)
        print(line(foot))
    print()


def _print_summary(cfg: PipelineConfig) -> None:
    """Print the pipeline configuration as a key/value table and a stage table."""
    fe_str = (
        f"{cfg.first_event['run']}:{cfg.first_event['subrun']}:{cfg.first_event['event']}"
        if isinstance(cfg.first_event, dict) else None
    )
    none_cell = "[dim](none)[/dim]"
    kv_rows = [
        ["pipeline",            f"[bold]{_esc(cfg.pipeline_name)}[/bold]"],
        ["config",              _esc(cfg.config_path)],
        ["input_file_lists",    _esc(' '.join(cfg.input_file_lists)) if cfg.input_file_lists else none_cell],
        ["input_files",         _esc(' '.join(cfg.input_files)) if cfg.input_files else none_cell],
        ["n_events",            str(cfg.n_events)],
        ["skip_events",         str(cfg.skip_events)],
        ["first_event",         _esc(fe_str) if fe_str is not None else none_cell],
        ["first_stage",         str(cfg.first_stage)],
        ["last_stage",          str(cfg.last_stage_run)],
        ["keep_last_art_file",  str(cfg.keep_last_art_file)],
        ["keep_last_hist_file", str(cfg.keep_last_hist_file)],
    ]
    _render_table(
        None,
        [("", {"style": "bold cyan", "no_wrap": True}), ("", {})],
        kv_rows,
        show_header=False,
    )

    stage_rows: List[List[str]] = []
    styles: List[str] = []
    for idx, name in enumerate(cfg.sequence):
        v = cfg.stages[name]
        if isinstance(v, LoopStage):
            sconf = _esc(f"template: {v.template}  last_step: {v.last_step_mode}")
        else:
            sconf = _esc(v.fcl)
        if idx < cfg.first_stage:
            skip_mark = f" [dim]{_esc('[before first_stage]')}[/dim]"
        elif idx > cfg.last_stage_run:
            skip_mark = f" [dim]{_esc('[after last_stage]')}[/dim]"
        else:
            skip_mark = ""
        out_of_range = idx < cfg.first_stage or idx > cfg.last_stage_run
        stage_rows.append([str(idx), _esc(name) + skip_mark, _esc(v.kind_label), sconf])
        styles.append("dim" if out_of_range else "")
    _render_table(
        None,
        [("#",             {"style": "dim", "width": 3}),
         ("Stage",         {"style": "bold"}),
         ("Type",          {"style": "cyan", "no_wrap": True}),
         ("Configuration", {})],
        stage_rows,
        row_styles=styles,
    )


# ----------------------------
# Timing helpers
# ----------------------------

def _fmt_duration(seconds: float) -> str:
    """Format a duration as Xh YYm ZZs (or shorter when leading units are zero)."""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def _print_stage_timing(name: str, stage_secs: float, total_secs: float) -> None:
    stage_str = _fmt_duration(stage_secs)
    total_str = _fmt_duration(total_secs)
    if _RICH:
        _console.print(
            f"  [dim]⏱  {_esc(name)} done in "
            f"[bold white]{stage_str}[/bold white]"
            f"  (pipeline total: [bold white]{total_str}[/bold white])[/dim]"
        )
    else:
        print(f"  ⏱  {name} done in {stage_str}  (pipeline total: {total_str})")


def _print_timing_summary(stage_times: List[Tuple[str, float]]) -> None:
    if not stage_times:
        return
    total_secs = sum(secs for _, secs in stage_times)
    cumulative = 0.0
    rows: List[List[str]] = []
    for name, secs in stage_times:
        cumulative += secs
        rows.append([_esc(name), _fmt_duration(secs), _fmt_duration(cumulative)])
    _render_table(
        "Timing summary",
        [("Stage",      {"style": "bold", "no_wrap": True}),
         ("Duration",   {"style": "cyan", "justify": "right"}),
         ("Cumulative", {"style": "dim cyan", "justify": "right"})],
        rows,
        footer=["[bold]TOTAL[/bold]", f"[bold]{_fmt_duration(total_secs)}[/bold]", ""],
    )


# ----------------------------
# Stage execution helpers
# ----------------------------

def _stage_outputs(directory: str, stage: str, pipeline: str) -> Tuple[str, str]:
    """Return (art_file, tfile) paths for *stage* inside *directory*."""
    return (
        f"{directory}/{stage}_{pipeline}.art.root",
        f"{directory}/{stage}_{pipeline}.tfile.root",
    )


def _step_dir(out_dir: str, i: int, n_digits: int) -> str:
    """Directory of loop step *i* inside a loop stage's output directory."""
    return f"{out_dir}/step_{i:0{n_digits}d}"


def _time_available() -> bool:
    """True if /usr/bin/time (GNU time, used for `-v`) is executable on this host."""
    return os.access("/usr/bin/time", os.X_OK)


def _lar_argv(
    cfg_file: str,
    src_args: Sequence[str],
    event_args: Sequence[str],
    out_root_args: Sequence[str],
    out_tfs_args: Sequence[str],
    opts: RunOptions,
) -> List[str]:
    """Build the argv of one `lar` call (wrapped in gdb, or /usr/bin/time -v)."""
    argv: List[str] = [
        "lar", "-c", cfg_file,
        *src_args, *event_args,
        *out_root_args, *out_tfs_args,
    ]
    if opts.use_gdb:
        # gdb must run lar itself, so there is no time wrapper under gdb.
        return [*_GDB_PREFIX, *argv]
    if opts.timeit:
        return [*_TIME_PREFIX, *argv]
    return argv


def run_lar_stage(
    cfg_file: str,
    src_args: Sequence[str],
    event_args: Sequence[str],
    out_root_args: Sequence[str],
    out_tfs_args: Sequence[str],
    opts: RunOptions,
    cwd: str,
    prefix: str = "",
) -> None:
    """Build, print and (unless dry-run) execute a single `lar` command in *cwd*.
    lar writes straight to the terminal; a failure raises CalledProcessError."""
    argv = _lar_argv(cfg_file, src_args, event_args, out_root_args, out_tfs_args, opts)
    _print(f"{prefix}[bold]$[/bold] [cyan]{_esc(shlex.join(argv))}[/cyan]", soft_wrap=True)

    if opts.dry_run:
        return

    sys.stdout.flush()   # keep our output ordered before the child's
    try:
        subprocess.run(argv, cwd=cwd, check=True)
    except FileNotFoundError as exc:
        raise PiperError(f"cannot execute '{_esc(argv[0])}': {_esc(exc.strerror or exc)}", exit_code=127)


def _publish_last_step(pairs: Sequence[Tuple[str, str]], mode: str,
                       out_dir: str, dry_run: bool) -> None:
    """Place the last step's outputs (src, dst) at the stage level, by relative
    symlink (mode "symlink") or move (mode "move"). Anything already at the
    destination is replaced; a missing source is warned about and skipped."""
    for src, dst in pairs:
        if mode == "symlink":
            # Relative targets keep the directory structure portable.
            rel_target = os.path.relpath(src, out_dir)
            _print(f"  [dim]\u2192 symlink:[/dim] [cyan]{_esc(dst)}[/cyan] \u2192 [dim]{_esc(rel_target)}[/dim]")
        else:
            _print(f"  [dim]\u2192 move:[/dim] [cyan]{_esc(src)}[/cyan] \u2192 [dim]{_esc(dst)}[/dim]")
        if dry_run:
            continue
        if not os.path.exists(src):
            _warn(f"last-step output not found, not publishing: [bold]{_esc(src)}[/bold]")
            continue
        if os.path.lexists(dst):
            os.unlink(dst)
        if mode == "symlink":
            os.symlink(rel_target, dst)
        else:
            shutil.move(src, dst)


def run_loop_stage(
    stage: LoopStage,
    pipeline_name: str,
    out_dir: str,
    src_args: Sequence[str],
    entry_args: Sequence[str],
    follow_args: Sequence[str],
    is_last_stage: bool,
    keep_last_art_file: bool,
    keep_last_hist_file: bool,
    opts: RunOptions,
) -> str:
    """
    Execute a loop stage: run `lar` n_step times with per-step FCLs.
    The first executed step (index skip_step) gets *entry_args*, every later
    step *follow_args* (see _event_selection). For a stage that is not the
    pipeline's entry stage the caller passes follow_args for both.
    Returns the path to the last step's ROOT output file.
    """
    dry_run        = opts.dry_run
    stage_name     = stage.name
    template       = stage.template
    n_step         = stage.n_step
    n_digits       = stage.n_digits
    skip_step      = stage.skip_step
    gen_cmd_tmpl   = stage.generator_command
    delete_inter   = stage.delete_intermediate
    last_step_mode = stage.last_step_mode
    _fmt_index     = stage.fmt_index

    template_path = stage.template_path   # resolved once by preflight_check_fcls
    if template_path is None:
        if not dry_run:
            raise PiperError(f"template '[bold]{_esc(template)}[/bold]' of stage '{_esc(stage_name)}' was not resolved.")
        template_path = f"<{template}>"

    step_src_args: List[str]
    if skip_step > 0:
        last_skipped_dir  = _step_dir(out_dir, skip_step - 1, n_digits)
        last_skipped_root, _ = _stage_outputs(last_skipped_dir, stage_name, pipeline_name)
        step_src_args = ["-s", last_skipped_root]
        _check_input_files([last_skipped_root], dry_run)
        _print(
            f"  [dim]\u23e9 skipping steps [bold]0..{skip_step - 1}[/bold]; "
            f"assuming input: {_esc(last_skipped_root)}[/dim]"
        )
    else:
        step_src_args = list(src_args)

    prev_root_file: Optional[str] = None
    prev_hist_file: Optional[str] = None

    # Outputs the final step will actually write (mirrors the -o / -T logic).
    last_makes_root = (not is_last_stage) or keep_last_art_file
    last_makes_hist = (not is_last_stage) or keep_last_hist_file

    for i in range(n_step):
        step_is_last = (i == n_step - 1)
        step_tag  = _esc(f"[step {i}]")   # literal text, shown as-is
        step_dir  = _step_dir(out_dir, i, n_digits)
        step_fcl  = f"{step_dir}/{stage_name}.fcl"
        step_root, step_hist = _stage_outputs(step_dir, stage_name, pipeline_name)

        if i < skip_step:
            prev_root_file = step_root
            prev_hist_file = step_hist
            continue

        if not dry_run:
            if not os.path.isdir(step_dir):
                os.makedirs(step_dir)
                _print(f"  {step_tag} [green]\u271a Created:[/green] {_esc(step_dir)}")

        # --- FCL generation ---
        if gen_cmd_tmpl is not None:
            gen_cmd      = gen_cmd_tmpl.format(gen_idx=i, loop_index=LOOP_INDEX_MARKER)
            full_gen_cmd = f"{gen_cmd} {shlex.quote(template_path)} > {shlex.quote(step_fcl)}"
            _print(f"  {step_tag} [cyan]gen[/cyan] (cmd): {_esc(full_gen_cmd)}")
            if not dry_run:
                # shell=True only here: generator_command is a user-written shell
                # snippet (pipes, redirection, quoting). Not needed for lar itself.
                sys.stdout.flush()
                rc = subprocess.run(full_gen_cmd, shell=True, cwd=step_dir).returncode
                if rc != 0:
                    raise PiperError(
                        f"generator command failed at step {i}.\n"
                        f"  Command: {_esc(full_gen_cmd)}",
                        exit_code=rc,
                    )
        else:
            _print(
                f"  {step_tag} [cyan]gen[/cyan] (replace): "
                f"[dim]'{LOOP_INDEX_MARKER}'[/dim] \u2192 [bold]{_esc(_fmt_index(i))}[/bold]"
                f"  {_esc(template_path)} \u2192 {_esc(step_fcl)}"
            )
            if not dry_run:
                with open(template_path, "r", encoding="utf-8") as fh:
                    content = fh.read()
                if i == skip_step and LOOP_INDEX_MARKER not in content:
                    _warn(
                        f"stage '[bold]{_esc(stage_name)}[/bold]': template '[bold]{_esc(template)}[/bold]' "
                        f"does not contain '{LOOP_INDEX_MARKER}' — all step FCLs will be identical."
                    )
                content = content.replace(LOOP_INDEX_MARKER, _fmt_index(i))
                with open(step_fcl, "w", encoding="utf-8") as fh:
                    fh.write(content)

        # --- lar invocation ---
        out_root_args = (
            ["-o", step_root] if (not step_is_last) or last_makes_root else []
        )
        out_tfs_args = (
            ["-T", step_hist] if (not step_is_last) or last_makes_hist else []
        )

        run_lar_stage(
            cfg_file=step_fcl,
            src_args=step_src_args,
            event_args=entry_args if i == skip_step else follow_args,
            out_root_args=out_root_args,
            out_tfs_args=out_tfs_args,
            opts=opts,
            cwd=step_dir,
            prefix=f"  {step_tag} ",
        )

        if delete_inter and not dry_run:
            for old in (prev_root_file, prev_hist_file):
                if old is not None and os.path.isfile(old):
                    os.remove(old)
                    _print(f"  {step_tag} [dim red]\u2717 deleted:[/dim red] {_esc(old)}")

        prev_root_file = step_root
        prev_hist_file = step_hist
        step_src_args  = ["-s", step_root]

    # Place the last step's outputs in out_dir so downstream stages and the
    # user can reference them at the stage level without knowing the step index.
    link_root, link_hist = _stage_outputs(out_dir, stage_name, pipeline_name)

    # Only publish the last step's outputs that were actually produced.
    pairs: List[Tuple[str, str]] = []
    if last_makes_root:
        pairs.append((prev_root_file, link_root))
    if last_makes_hist:
        pairs.append((prev_hist_file, link_hist))
    _publish_last_step(pairs, last_step_mode, out_dir, dry_run)

    return link_root


# ----------------------------
# CLI helpers
# ----------------------------

def _parse_override_value(s: str) -> Any:
    """Parse a -p override value using YAML if available, else JSON, else raw string."""
    yaml = _import_yaml()
    if yaml is not None:
        try:
            return yaml.safe_load(s)
        except yaml.YAMLError as e:
            raise PiperError(f"cannot parse --param value {_esc(repr(s))}: {_esc(e)}")
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return s


def _known_children(path: Tuple[str, ...]) -> Tuple[str, ...]:
    """Parameter names valid at `path` even when absent from the datacard."""
    if not path:
        return _TOP_LEVEL_KEYS
    if len(path) == 2 and path[0] == "stages":
        return _STAGE_KEYS
    if path == ("first_event",):
        return _FIRST_EVENT_KEYS
    return ()


def apply_overrides(cfg: Dict[str, Any], params: List[str]) -> None:
    """Apply KEY=VALUE overrides to cfg in-place. KEY may use dot notation.

    Every key must already exist in the config or be a known parameter name;
    anything else is rejected with a suggestion. Prefix the key with '+'
    (e.g. -p +my.new.key=1) to deliberately create a new key.
    """
    for param in params:
        if "=" not in param:
            raise PiperError(f"--param '[bold]{_esc(param)}[/bold]' must be in KEY=VALUE form.")
        key_path, _, raw_value = param.partition("=")
        allow_new = key_path.startswith("+")
        if allow_new:
            key_path = key_path[1:]
        keys  = key_path.split(".")
        if not all(keys):
            raise PiperError(f"--param '{_esc(param)}': empty component in key path '[bold]{_esc(key_path)}[/bold]'.")
        value = _parse_override_value(raw_value)

        node = cfg
        for i, k in enumerate(keys):
            if not isinstance(node, dict):
                raise PiperError(f"--param '{_esc(param)}': '[bold]{_esc('.'.join(keys[:i]))}[/bold]' is not a mapping, "
                       f"cannot set '{_esc(k)}' inside it.")
            if k not in node:
                known = _known_children(tuple(keys[:i]))
                if not allow_new and k not in known:
                    parent = '.'.join(keys[:i]) or "<top level>"
                    candidates = sorted(set(node) | set(known))
                    msg = (f"--param '{_esc(param)}': unknown parameter "
                           f"'[bold]{_esc(k)}[/bold]' in {_esc(parent)}.")
                    close = difflib.get_close_matches(k, candidates, n=3)
                    if close:
                        msg += f" Did you mean: {_esc(', '.join(close))}?"
                    elif candidates:
                        msg += f" Valid names: {_esc(', '.join(candidates))}."
                    msg += " Use '+KEY=VALUE' to create a new key on purpose."
                    raise PiperError(msg)
                if i < len(keys) - 1:
                    node[k] = {}
            if i < len(keys) - 1:
                node = node[k]
        node[keys[-1]] = value
        _print(f"  [bold yellow]\u21ba[/bold yellow] override  [bold]{_esc(key_path)}[/bold] = {_esc(repr(value))}")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="lar-piper",
        description="LAr pipeline runner with rich terminal output.",
    )
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="Print commands without executing")
    p.add_argument("-s", "--summary", action="store_true",
                   help="Print the pipeline summary table and exit")
    p.add_argument("-g", "--gdb", action="store_true",
                   help="Run lar inside gdb (catch throw + run)")
    p.add_argument("--no-timeit", action="store_true",
                   help="Disable /usr/bin/time -v wrapping around lar calls")
    p.add_argument("-p", "--param", metavar="KEY=VALUE", action="append",
                   default=[], dest="params",
                   help="Override a config parameter (dot notation, repeatable; unknown names are rejected, prefix with + to create a new key)")
    p.add_argument("config", help="Pipeline datacard (.json | .yaml | .yml)")
    return p.parse_args()


def _build_first_event_opt(first_event: Any) -> List[str]:
    """Convert a (validated) first_event config value to a lar -e argv fragment."""
    if not isinstance(first_event, dict):
        return []
    return ["-e", f"{first_event['run']}:{first_event['subrun']}:{first_event['event']}"]


# ----------------------------
# Datacard validation / parsing
# ----------------------------

_TRUE_STRINGS  = ("true", "yes", "on", "1")
_FALSE_STRINGS = ("false", "no", "off", "0")


def _as_bool(value: Any, key: str) -> bool:
    """Strict boolean coercion: bool, ints 0/1, or true/false/yes/no/on/off/1/0 strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in _TRUE_STRINGS:
            return True
        if low in _FALSE_STRINGS:
            return False
    raise PiperError(f"{_esc(key)} must be a boolean (true/false), got {_esc(repr(value))}")


def _as_int(value: Any, key: str, errors: List[str],
            minimum: Optional[int] = None) -> Optional[int]:
    """Coerce an int or integer-valued string (bools rejected). On failure append
    a message naming *key* to *errors* and return None."""
    result: Optional[int] = None
    if isinstance(value, int) and not isinstance(value, bool):
        result = value
    elif isinstance(value, str):
        try:
            result = int(value.strip())
        except ValueError:
            result = None
    if result is None or (minimum is not None and result < minimum):
        bound = f" >= {minimum}" if minimum is not None else ""
        errors.append(f"{_esc(key)} must be an integer{bound}, got {_esc(repr(value))}")
        return None
    return result


def _opt_bool(raw: Dict[str, Any], key: str, default: bool, errors: List[str],
              prefix: str = "") -> bool:
    """Read an optional boolean key (None/absent -> default), collecting errors."""
    value = raw.get(key)
    if value is None:
        return default
    try:
        return _as_bool(value, f"{prefix}{key}")
    except PiperError as e:
        errors.append(str(e))
        return default


def _parse_stage(name: str, raw: Any, errors: Optional[List[str]] = None) -> Optional[Stage]:
    """Map a datacard stage definition to a Stage (str -> SimpleStage, dict -> LoopStage).

    Problems are appended to *errors*; if *errors* is None a PiperError is raised
    instead. Returns None when the definition is invalid."""
    local: List[str] = [] if errors is None else errors
    n_before = len(local)
    key = f"stages.{name}"   # raw: escaped where interpolated into a message
    stage: Optional[Stage] = None

    if isinstance(raw, str):
        if raw.strip():
            stage = SimpleStage(name=name, fcl=raw)
        else:
            local.append(f"{_esc(key)} must be a non-empty FCL filename")
    elif isinstance(raw, dict):
        stage = _parse_loop_stage(name, raw, local)
    else:
        local.append(
            f"stage '[bold]{_esc(name)}[/bold]' has unsupported definition type "
            f"({type(raw).__name__}). Expected str or dict."
        )

    if errors is None and len(local) > n_before:
        raise PiperError("invalid pipeline configuration:\n" + "\n".join(f"  - {m}" for m in local))
    return stage if len(local) == n_before else None


def _parse_loop_stage(name: str, raw: Dict[str, Any], errors: List[str]) -> Optional[LoopStage]:
    key = f"stages.{name}"   # raw: escaped where interpolated into a message
    ekey = _esc(key)
    n_before = len(errors)

    template = raw.get("template")
    if not isinstance(template, str) or not template.strip():
        errors.append(f"{ekey}.template is required and must be a non-empty string, got {_esc(repr(template))}")
        template = ""

    n_step: Optional[int] = None
    if raw.get("n_step") is None:
        errors.append(f"{ekey}.n_step is required (an integer >= 1)")
    else:
        n_step = _as_int(raw["n_step"], f"{key}.n_step", errors, minimum=1)

    skip_step = 0
    if raw.get("skip_step") is not None:
        sk = _as_int(raw["skip_step"], f"{key}.skip_step", errors, minimum=0)
        if sk is not None:
            if n_step is not None and sk >= n_step:
                errors.append(f"{ekey}.skip_step must be < n_step ({n_step}), got {sk}")
            else:
                skip_step = sk

    mode = raw.get("last_step_products")
    if mode is None:
        mode = "symlink"
    if mode not in ("symlink", "move"):
        errors.append(f"{ekey}.last_step_products must be 'symlink' or 'move', got {_esc(repr(mode))}")

    gen_cmd = raw.get("generator_command")
    if gen_cmd is not None and not isinstance(gen_cmd, str):
        errors.append(f"{ekey}.generator_command must be a string, got {_esc(repr(gen_cmd))}")
        gen_cmd = None
    if gen_cmd is not None:
        try:
            gen_cmd.format(gen_idx=0, loop_index=LOOP_INDEX_MARKER)
        except (KeyError, IndexError, ValueError, AttributeError, TypeError) as e:
            errors.append(
                f"{ekey}.generator_command is not a valid format string "
                f"({type(e).__name__}: {_esc(e)}). Only {{gen_idx}} and {{loop_index}} may appear "
                f"in braces; literal braces must be doubled ({{{{ }}}}), "
                f"e.g. awk '{{{{print $1}}}}'"
            )

    delete_inter = _opt_bool(raw, "delete_intermediate_products", False, errors, prefix=f"{key}.")

    index_fmt = raw.get("loop_index_format")
    if index_fmt is not None and not isinstance(index_fmt, str):
        errors.append(f"{ekey}.loop_index_format must be a string, got {_esc(repr(index_fmt))}")
        index_fmt = None

    if isinstance(index_fmt, str):
        _check_index_format(key, index_fmt, errors)

    if len(errors) > n_before or n_step is None:
        return None
    return LoopStage(
        name=name, template=template, n_step=n_step, skip_step=skip_step,
        generator_command=gen_cmd, delete_intermediate=delete_inter,
        index_format=index_fmt or None, last_step_mode=mode,
    )


def _check_index_format(key: str, index_fmt: str, errors: List[str]) -> None:
    probe = LoopStage(name="", template="", n_step=1, index_format=index_fmt or None)
    try:
        probe.fmt_index(0)
    except (ValueError, TypeError, KeyError, IndexError) as e:
        errors.append(f"{_esc(key)}.loop_index_format {_esc(repr(index_fmt))} is invalid: {_esc(e)}")


def _validate_config(cfg: Dict[str, Any], config_path: str) -> PipelineConfig:
    """Parse and validate a datacard (overrides already applied). Raises ONE
    PiperError listing every problem found."""
    errors: List[str] = []

    # --- stages / sequence ---
    raw_stages = cfg.get("stages")
    if raw_stages is None:
        raw_stages = {}
    stages: Dict[str, Stage] = {}
    stages_ok = isinstance(raw_stages, dict)
    if not stages_ok:
        errors.append(f"stages must be a mapping/object, got {_esc(type(raw_stages).__name__)}")
    else:
        for sname, sraw in raw_stages.items():
            stage = _parse_stage(str(sname), sraw, errors)
            if stage is not None:
                stages[str(sname)] = stage

    raw_seq = cfg.get("sequence")
    if raw_seq is None:
        raw_seq = []
    sequence: List[str] = []
    if not isinstance(raw_seq, list):
        errors.append(f"sequence must be a list/array, got {type(raw_seq).__name__}")
    elif not all(isinstance(x, str) for x in raw_seq):
        errors.append(f"sequence must be a list of stage names (strings), got {_esc(repr(raw_seq))}")
    else:
        sequence = list(raw_seq)
        if not sequence:
            errors.append("sequence is empty: list at least one stage")
        if stages_ok:
            for n in dict.fromkeys(sequence):
                if n not in raw_stages:
                    errors.append(f"sequence: stage '{_esc(n)}' is not defined in stages")
        seen = set()
        for n in sequence:
            if n in seen:
                _warn(f"stage '[bold]{_esc(n)}[/bold]' appears more than once in sequence; "
                      f"its runs write to the same directory.")
            seen.add(n)

    # --- stage range ---
    n_stages = len(sequence)
    first_stage = 0
    if cfg.get("first_stage") is not None:
        fs = _as_int(cfg["first_stage"], "first_stage", errors)
        if fs is not None:
            first_stage = fs
    last_stage_run = n_stages - 1
    last_given = cfg.get("last_stage") is not None
    if last_given:
        ls = _as_int(cfg["last_stage"], "last_stage", errors)
        if ls is not None:
            last_stage_run = ls
        else:
            last_given = False
    if n_stages > 0:
        first_ok = 0 <= first_stage < n_stages
        if not first_ok:
            errors.append(f"first_stage must be in 0..{n_stages - 1} (sequence has {n_stages} stages), got {first_stage}")
        if last_given and not (0 <= last_stage_run < n_stages):
            errors.append(f"last_stage must be in 0..{n_stages - 1} (sequence has {n_stages} stages), got {last_stage_run}")
        elif last_given and first_ok and first_stage > last_stage_run:
            errors.append(f"first_stage ({first_stage}) must be <= last_stage ({last_stage_run})")

    # --- scalars ---
    n_events = 0
    if cfg.get("n_events") is None:
        errors.append("n_events is required (an integer >= 1, or -1 for all events)")
    else:
        ne = _as_int(cfg["n_events"], "n_events", errors)
        if ne is not None:
            if ne == -1 or ne >= 1:
                n_events = ne
            else:
                errors.append(f"n_events must be an integer >= 1, or -1 for all events, "
                              f"got {_esc(repr(cfg['n_events']))}")
    skip_events = 0
    if cfg.get("skip_events") is not None:
        skip_events = _as_int(cfg["skip_events"], "skip_events", errors, minimum=0) or 0

    keep_art  = _opt_bool(cfg, "keep_last_art_file", True, errors)
    keep_hist = _opt_bool(cfg, "keep_last_hist_file", True, errors)

    input_files      = as_input_files(cfg.get("input_files"), "input_files", errors)
    input_file_lists = as_input_files(cfg.get("input_file_lists"), "input_file_lists", errors)

    first_event = cfg.get("first_event")
    if first_event is not None:
        if not isinstance(first_event, dict):
            errors.append(f"first_event must be a mapping with keys "
                          f"{_esc(list(_FIRST_EVENT_KEYS))}, got {_esc(repr(first_event))}")
        else:
            missing = [k for k in _FIRST_EVENT_KEYS if k not in first_event]
            if missing:
                errors.append(f"first_event is missing required keys: {_esc(missing)}")

    pipeline_name = str(cfg.get("pipeline_name", "") or "")

    if errors:
        raise PiperError("invalid pipeline configuration:\n" + "\n".join(f"  - {m}" for m in errors))

    if not pipeline_name:
        _warn("pipeline_name is empty; output files will be named like 'gen_.art.root'.")

    return PipelineConfig(
        config_path         = config_path,
        pipeline_name       = pipeline_name,
        n_events            = n_events,
        skip_events         = skip_events,
        first_stage         = first_stage,
        last_stage_run      = last_stage_run,
        first_event         = first_event,
        first_event_opt     = _build_first_event_opt(first_event),
        keep_last_art_file  = keep_art,
        keep_last_hist_file = keep_hist,
        input_files         = input_files,
        input_file_lists    = input_file_lists,
        stages              = stages,
        sequence            = sequence,
    )


def _event_selection(cfg: PipelineConfig) -> Tuple[List[str], List[str]]:
    """(entry_args, follow_args): event-selection argv for the first executed
    `lar` call, and for every other call."""
    entry = ["-n", str(cfg.n_events)]
    if cfg.skip_events > 0:
        entry += ["--nskip", str(cfg.skip_events)]
    entry += cfg.first_event_opt
    return entry, ["-n", "-1"]


def load_pipeline_config(config_arg: str, params: List[str]) -> PipelineConfig:
    """Load, apply overrides, validate, and return the pipeline configuration."""
    config_path = _resolve_config_path(config_arg)
    cfg = load_config_file(config_path)
    apply_overrides(cfg, params)
    return _validate_config(cfg, config_path)


def run_pipeline(cfg: PipelineConfig, opts: RunOptions) -> None:
    """Execute the pipeline stage sequence."""
    dry_run = opts.dry_run
    pipeline_start = time.monotonic()
    stage_times: List[Tuple[str, float]] = []
    base_dir      = os.getcwd()
    out_root_file = ""

    # preflight_check_fcls normally resolved every FCL already; resolve here if
    # run_pipeline is called directly (raises PiperError for missing FCLs).
    in_range = [cfg.stages[n] for k, n in enumerate(cfg.sequence)
                if cfg.first_stage <= k <= cfg.last_stage_run]
    if any((st.template_path if isinstance(st, LoopStage) else st.fcl_path) is None
           for st in in_range):
        if any(r[3] is None for r in _resolve_stage_fcls(cfg, dry_run)) and not dry_run:
            raise PiperError("FCL file(s) could not be resolved. "
                             "Check FHICL_FILE_PATH and stage definitions.")

    entry_args, follow_args = _event_selection(cfg)
    if cfg.first_stage > 0 and (cfg.input_files or cfg.input_file_lists):
        _warn(f"input_files/input_file_lists are ignored because first_stage is "
              f"{cfg.first_stage}: the entry stage reads the previous stage's output.")

    try:
        for i, s in enumerate(cfg.sequence):
            # keep_last_* refer to the final element of the sequence, not to
            # last_stage (which only truncates the run).
            apply_keep_flags = (i == len(cfg.sequence) - 1)

            stage = cfg.stages[s]   # load_pipeline_config guarantees every sequence name is defined

            _stage_rule(i, len(cfg.sequence), s, stage)

            if i == 0:
                src_args = (build_input_files_args(cfg.input_files)
                            + build_input_file_lists_args(cfg.input_file_lists))
                check_direct = cfg.input_files
                check_lists  = cfg.input_file_lists
            else:
                src_args     = ["-s", out_root_file]
                check_direct = [out_root_file]
                check_lists  = []
            is_entry   = (i == cfg.first_stage)
            event_args = entry_args if is_entry else follow_args

            out_dir       = f"{base_dir}/{s}"
            out_root_file, out_tfs_file = _stage_outputs(out_dir, s, cfg.pipeline_name)

            if i < cfg.first_stage:
                _print(f"  [dim]\u23e9 skipped (before first_stage) — output assumed at {_esc(out_root_file)}[/dim]")
                continue
            if i > cfg.last_stage_run:
                _print(f"  [dim]\u23e9 skipped (after last_stage)[/dim]")
                continue

            stage_start = time.monotonic()

            # In a dry run, outputs of earlier stages of this run don't exist yet.
            if not (dry_run and i > cfg.first_stage):
                _check_input_files(check_direct, dry_run)
                _check_input_file_lists(check_lists, dry_run)

            if not dry_run:
                if not os.path.isdir(out_dir):
                    os.makedirs(out_dir)
                    _print(f"  [green]\u271a Created:[/green] {_esc(out_dir)}")

            try:
                if isinstance(stage, LoopStage):
                    out_root_file = run_loop_stage(
                        stage=stage,
                        pipeline_name=cfg.pipeline_name,
                        out_dir=out_dir,
                        src_args=src_args,
                        entry_args=event_args,
                        follow_args=follow_args,
                        is_last_stage=apply_keep_flags,
                        keep_last_art_file=cfg.keep_last_art_file,
                        keep_last_hist_file=cfg.keep_last_hist_file,
                        opts=opts,
                    )
                else:
                    out_root_args = ["-o", out_root_file] if (not apply_keep_flags or cfg.keep_last_art_file) else []
                    out_tfs_args  = ["-T", out_tfs_file]  if (not apply_keep_flags or cfg.keep_last_hist_file) else []
                    run_lar_stage(
                        cfg_file=stage.fcl_path or stage.fcl,   # None only for a missing FCL in dry-run
                        src_args=src_args,
                        event_args=event_args,
                        out_root_args=out_root_args,
                        out_tfs_args=out_tfs_args,
                        opts=opts,
                        cwd=out_dir,
                    )
            except subprocess.CalledProcessError as exc:
                raise PiperError(
                    f"stage '[bold]{_esc(s)}[/bold]' failed (exit code {exc.returncode}).",
                    exit_code=exc.returncode,
                )

            if not dry_run:
                stage_secs = time.monotonic() - stage_start
                total_secs = time.monotonic() - pipeline_start
                stage_times.append((s, stage_secs))
                _print_stage_timing(s, stage_secs, total_secs)

    finally:
        # Print the timing of the stages that completed, even if a stage failed
        # or the run was interrupted.
        if not dry_run:
            _print_timing_summary(stage_times)


# ----------------------------
# Main
# ----------------------------

def main() -> None:
    try:
        args = parse_args()
        cfg  = load_pipeline_config(args.config, args.params)

        _print_summary(cfg)
        preflight_check_fcls(cfg, args.dry_run)

        if args.summary:
            return

        timeit = not args.no_timeit
        if timeit and args.gdb:
            _print("[dim]note: timing (/usr/bin/time) is disabled under --gdb[/dim]")
            timeit = False
        elif timeit and not _time_available():
            _warn("/usr/bin/time not found; timing of lar calls is disabled.")
            timeit = False
        opts = RunOptions(dry_run=args.dry_run, use_gdb=args.gdb, timeit=timeit)
        run_pipeline(cfg, opts)
    except PiperError as e:
        _error(str(e))
        sys.exit(e.exit_code)
    except KeyboardInterrupt:
        _error("Interrupted")
        sys.exit(130)


if __name__ == "__main__":
    main()
