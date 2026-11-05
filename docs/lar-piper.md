# lar-piper.py

A pipeline runner for LArSoft simulation chains. It reads a datacard (YAML or JSON) that describes a sequence of `lar` jobs, wires their inputs and outputs together automatically, and executes them in order. A dry-run mode prints every command without executing anything.

## Requirements

- Python 3.8+ (uses `shlex.join`)
- `lar` on `PATH`
- `pyyaml` (optional; `pip install pyyaml`) for YAML datacards and YAML-parsed `-p` values. JSON datacards work without it
- `rich` (optional; `pip install rich`) for coloured output. Without it, output is plain text
- `/usr/bin/time` (GNU time, optional) for timing `lar` calls. If it is missing, timing is disabled with a warning
- `gdb` only if you use `-g`
- `LAR_PIPE_PATH` — colon-separated list of directories searched for pipeline datacard files (optional; CWD and absolute paths always work without it)
- `FHICL_FILE_PATH` — needed when FCLs or loop templates are given by bare name

## Usage

```
lar-piper.py [-n] [-s] [-g] [--no-timeit] [-p KEY=VALUE ...] <config.(json|jsonc|yaml|yml)>
```

| Flag | Description |
|------|-------------|
| `-n`, `--dry-run` | Print commands without executing |
| `-s`, `--summary` | Print the pipeline summary and pre-flight FCL table, then exit |
| `-g`, `--gdb` | Run each `lar` invocation inside gdb (`catch throw` + `run`). `lar` runs directly under gdb, without the `/usr/bin/time` wrapper |
| `--no-timeit` | Disable the `/usr/bin/time -v` wrapper around `lar` calls. Timing is also disabled automatically under `-g`, and with a warning if `/usr/bin/time` is missing |
| `-p KEY=VALUE` | Override any config parameter (repeatable) |

## Datacard format

Datacards may be `.json`, `.jsonc`, `.yaml` or `.yml`. JSON files accept whole-line `//` comments only; trailing comments are not supported.

### Top-level fields

| Key | Type | Description |
|-----|------|-------------|
| `pipeline_name` | string | Used as a suffix in all output file names. Empty gives a warning |
| `n_events` | int | **Required.** Number of events for the first executed `lar` call (`-n`): an integer ≥ 1, or `-1` for all events |
| `skip_events` | int | Events to skip in the first executed `lar` call (`--nskip`); emitted only when > 0 |
| `first_event` | mapping | Keys `run`, `subrun`, `event` (all required). Emitted as `-e run:subrun:event` on the first executed `lar` call |
| `first_stage` | int | Index (into `sequence`) of the first stage to execute; earlier stages are skipped and their output is assumed to exist (default `0`) |
| `last_stage` | int | Index (into `sequence`) of the last stage to execute; later stages are not run (default: last) |
| `keep_last_art_file` | bool | Write the ROOT art file for the last entry of `sequence` (not `last_stage`) (default `True`) |
| `keep_last_hist_file` | bool | Write the histogram ROOT file for the last entry of `sequence` (not `last_stage`) (default `True`) |
| `input_files` | string or list | External input file(s) for the first stage of `sequence`; omit for generation pipelines. Accepts local paths or URLs (`http://`, `https://`, `root://`, `xroot://`). Local paths are made absolute and checked when their stage starts |
| `input_file_lists` | string or list | Plain-text list file(s), passed to `lar` with `-S`. Same stage as `input_files`. Each file has one path per line; blank lines and `#` lines are skipped by lar-piper's existence check. `lar` reads the list itself and runs in the stage directory, so write absolute paths in it |
| `stages` | mapping | Stage definitions (see below) |
| `sequence` | list | Ordered list of stage names to execute |

**Input files and `first_stage`:** `input_files` and `input_file_lists` feed only the first stage of `sequence`. If `first_stage > 0`, they are ignored with a warning, because the first executed stage reads the previous stage's output.

**Booleans** accept `true`/`false`, `yes`/`no`, `on`/`off` or `1`/`0` (case-insensitive; YAML/JSON booleans and the integers 0/1 also work). Anything else is an error.

**Stage range:** `first_stage` and `last_stage` must be valid indices into `sequence`, and `first_stage` ≤ `last_stage`.

### Validation

The whole datacard is validated after `-p` overrides and before anything runs. All problems found are reported together in one error message. Syntax and unknown-key errors in `-p` are raised at the first offending override. FCLs and loop templates are checked in a pre-flight table (`Pre-flight FCL check`) covering every stage that will run. A missing FCL is an error; in dry-run it is a warning. Input files are checked when their stage starts.

### Simple stage

```yaml
stages:
  gen: "prodmarley_nue_cc_flat_dunevd10kt_1x8x14_3view_30deg.fcl"
  g4:  "supernova_g4_dunevd10kt_1x8x14_3view_30deg.fcl"
```

The value is a path to an FCL file. FCL lookup order is: absolute path, then the current directory, then `FHICL_FILE_PATH`. Relative matches are converted to absolute paths, so `lar` finds them from the stage directory. `./` paths work as usual. A file found in an absolute `FHICL_FILE_PATH` entry is passed to `lar` by its bare name, which `lar` resolves itself, so files in `FHICL_FILE_PATH` can be referenced by name only.

### Loop stage

A stage whose value is a mapping is treated as a loop: `lar` is run `n_step` times, each time with a freshly generated FCL derived from a template.

```yaml
stages:
  detsim_loop:
    template: "detsim_dunevd10kt_1x8x14_3view_30deg_tpc_only_single_template.fcl"
    n_step: 112
    skip_step: 0                       # optional, default 0
    loop_index_format: "04d"           # optional, format of @loop_index@ in the template (default: plain int)
    generator_command: "sed 's/@loop_index@/process_apa_index: {gen_idx}/'"  # optional
    delete_intermediate_products: True # optional, default False
```

| Key | Required | Description |
|-----|----------|-------------|
| `template` | yes | FCL template filename; looked up like simple-stage FCLs (absolute path, CWD, `FHICL_FILE_PATH`) |
| `n_step` | yes | Total number of steps: an integer ≥ 1 |
| `skip_step` | no | Skip the first N steps (integer, 0 ≤ `skip_step` < `n_step`). Their output is assumed to exist; the output of step `skip_step - 1` is read as input by the first executed step |
| `loop_index_format` | no | Format of `@loop_index@` when substituted in the template FCL: a Python format spec (`04d`), `{:04d}` or `%04d`. Default: plain integer. Not applied to `generator_command` |
| `generator_command` | no | Shell command to produce the per-step FCL (see below) |
| `delete_intermediate_products` | no | Once a step succeeds, delete the previous step's `.art.root` and `.tfile.root`. When `skip_step > 0`, this includes the last skipped step's outputs. The last step's outputs are kept |
| `last_step_products` | no | How to expose the last step's output at the stage level: `"symlink"` (default) creates a relative symlink; `"move"` moves the file. Switching between the two across re-runs is fine: an existing destination is replaced |

#### FCL generation — two modes

**With `generator_command`** (external command):

The command is run through the shell in the step directory, with the (shell-quoted) template path appended, and stdout redirected to the step's FCL file:

```
<generator_command> <template_path> > <run_dir>/<stage>/step_<i>/<stage>.fcl
```

Two Python format placeholders are expanded in `generator_command` before it is executed:

| Placeholder | Expands to |
|-------------|-----------|
| `{gen_idx}` | Current loop index (integer, 0-based) |
| `{loop_index}` | The literal string `@loop_index@` (useful when the sed pattern and the marker are the same) |

Because the command goes through `str.format`, literal braces must be doubled (`{{` and `}}`), e.g. `awk '{{print $1}}'`. This is checked at validation time; any other `{name}` is rejected.

Example: `"sed 's/@loop_index@/process_apa_index: {gen_idx}/'"` with `n_step: 112` produces, for iteration 5 (step directories are zero-padded to 3 digits):
```
sed 's/@loop_index@/process_apa_index: 5/' /path/to/template.fcl > <run_dir>/detsim_loop/step_005/detsim_loop.fcl
```

**Without `generator_command`** (Python string replacement):

Every occurrence of `@loop_index@` in the template is replaced with the current loop index (formatted per `loop_index_format`). The result is written directly as the step's FCL. The template should contain the marker; if it does not, a warning is printed and all step FCLs will be identical:

```fhicl
process_apa_index: @loop_index@
```

`@loop_index@` is chosen as the marker because it is not a valid FHiCL directive (FHiCL uses `@word::` or `@nil`, never `@word@`), so it will not be mis-parsed by FHiCL tools.

#### Output layout for loop stages

Each iteration runs in its own subdirectory (`step_<i>`, zero-padded to the width of `n_step - 1`, e.g. `step_000` … `step_111` for `n_step: 112`) and writes its ROOT outputs there. Each step reads the previous step's `.art.root` as its input.

```
<stage>/
  <stage>_<pipeline_name>.art.root    ← last iteration's art output (stage-level input for next stage)
  <stage>_<pipeline_name>.tfile.root  ← last iteration's TFileService output
  step_000/
    <stage>.fcl                       ← generated FCL (kept)
    <stage>_<pipeline_name>.art.root  ← deleted after step_001 succeeds if delete_intermediate_products: True
    <stage>_<pipeline_name>.tfile.root
  step_001/
    ...
  step_<N-1>/
    <stage>.fcl
    <stage>_<pipeline_name>.art.root
    <stage>_<pipeline_name>.tfile.root
```

The stage-level files are relative symlinks to the last step's outputs (`last_step_products: symlink`, the default), or the outputs themselves moved up from the last step directory (`last_step_products: move`). If a last-step output does not exist, a warning is printed and it is not published.

### Full example datacard

```yaml
pipeline_name: "vd_marley_1x8x14"
n_events: 1
skip_events: 0
first_stage: 2
keep_last_hist_file: True
keep_last_art_file: True

stages:
  gen: "prodmarley_nue_cc_flat_dunevd10kt_1x8x14_3view_30deg.fcl"
  g4:  "supernova_g4_dunevd10kt_1x8x14_3view_30deg.fcl"

  detsim_loop:
    template: "detsim_dunevd10kt_1x8x14_3view_30deg_tpc_only_single_template.fcl"
    n_step: 112
    delete_intermediate_products: True

  detsim_pds: "detsim_dunevd10kt_1x8x14_3view_30deg_pds_only.fcl"

sequence:
  - "gen"
  - "g4"
  - "detsim_loop"
  - "detsim_pds"
```

## CLI parameter overrides (`-p`)

Any config value can be overridden on the command line without editing the datacard. Keys use dot notation for nested fields. Values are parsed as YAML (as JSON if PyYAML is not installed; otherwise the raw string is kept), so types are inferred automatically.

```bash
# Change event count
lar-piper.py -p n_events=10 pipeline.yaml

# Resume a loop from step 36 (step 35's outputs must exist)
lar-piper.py -p stages.detsim_loop.skip_step=36 pipeline.yaml

# Combine multiple overrides with dry-run
lar-piper.py -n -p first_stage=2 -p stages.detsim_loop.n_step=5 pipeline.yaml

# Override a boolean
lar-piper.py -p keep_last_art_file=False pipeline.yaml
```

Key names are validated: a key must already exist in the datacard or be a known parameter (top-level options, stage fields such as `n_step`/`skip_step`, `first_event.run|subrun|event`). Unknown names are rejected with a "did you mean" suggestion, and `stages.<name>` must be an existing stage. To create a key on purpose, prefix it with `+` (`-p +stages.extra=foo.fcl` adds a simple stage; remember to add it to `sequence` too, and a new loop stage also needs `n_step`).

## Timing and exit codes

Each completed stage prints its duration. A timing summary table of the completed stages is printed at the end of every real run, and also after a failure or Ctrl-C. Dry-run prints no timing.

| Exit code | Meaning |
|-----------|---------|
| `0` | Success |
| `1` | Datacard or configuration error |
| `2` | Command-line usage error |
| `127` | `lar` could not be executed |
| `130` | Interrupted (Ctrl-C) |
| other | Exit code of the failing `lar` call (or of the `generator_command`) |

A `lar` killed by a signal reports a negative code; the shell shows it wrapped (e.g. `245` for SIGSEGV).

## Output structure

For a pipeline with stages `gen → g4 → detsim_loop → detsim_pds`, run from directory `<run_dir>`:

```
<run_dir>/
  gen/
    gen_<pipeline_name>.art.root
    gen_<pipeline_name>.tfile.root
  g4/
    g4_<pipeline_name>.art.root
    g4_<pipeline_name>.tfile.root
  detsim_loop/
    detsim_loop_<pipeline_name>.art.root     ← output of last iteration
    detsim_loop_<pipeline_name>.tfile.root
    step_000/  step_001/  step_002/  ...     ← per-iteration subdirs with FCLs and outputs
  detsim_pds/
    detsim_pds_<pipeline_name>.art.root
    detsim_pds_<pipeline_name>.tfile.root
```
