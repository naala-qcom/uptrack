# Uptrack

A generic upstream patch tracker for monitoring mailing-list and patchwork activity across multiple Linux subsystems.

Uptrack polls configured lore Atom feeds and Patchwork projects, stores normalized patch metadata in local state, and provides commands to list, inspect, open, and apply patches.

## Features

- Polls both lore Atom feeds and Patchwork REST API
- Deduplicates by message-id (`msgid`)
- Tracks patch state (`new`, `seen`, `ignored`)
- Supports subsystem tagging and filtering (`--subsystem`)
- Can hide patches already merged in a downstream branch (`qcom-next` by default)
- **`uptrack ls` — smart display-centric view**: lists display patches AND their dependency patches (clk, phy, power, interconnect, iommu, pinctrl, regulator, drm/bridge, drm/panel, …) that are on LKML/lore but NOT yet in `qcom-next`
- **LLM-based dependency classifier**: uses an OpenAI-compatible LLM to reason about whether a non-display patch is required by the MSM display driver; results are cached
- Paged list output (via `less`) with optional interactive selection
- Opens full thread content (cover letter + patches) in a cleaned, readable view
- Applies patches via `b4 am`

## Requirements

- Python 3.10+
- `curl`
- `b4` (required for `am` and `open`)
- Optional: `fzf` for interactive list selection
- Optional: `notify-send` for desktop notifications
- Optional: OpenAI-compatible API key for LLM dependency classification (`uptrack ls`)

## Installation

```bash
git clone <your-repo-url>
cd uptrack
./install.sh
```

This installs:

- `~/.local/bin/uptrack` (primary command)

If needed, add `~/.local/bin` to your `PATH`.

## Quick Start

```bash
uptrack fetch
uptrack ls                  # display patches + LLM-identified deps, not in qcom-next
uptrack ls --no-llm         # same but heuristics only (no LLM calls)
uptrack ls --all            # include already-merged patches
uptrack list                # full generic list
uptrack show 1
uptrack open 1
uptrack am 1
```

## Commands

- `fetch` - Poll sources and update local state
- `ls` - **Display-centric smart list**: show display patches + dependency patches not yet in qcom-next (uses LLM)
- `ls --no-llm` - Same as `ls` but skip LLM calls (heuristic subsystem matching only)
- `ls --all` - Include already-merged patches
- `ls --interactive` - Interactive selection mode
- `list` - Show paged patch list (unmerged only when merge-check is enabled)
- `list --interactive` - Interactive selection mode
- `list --all` - Include patches already merged in downstream branch
- `show <id>` - Show patch metadata
- `open <id-or-link>` - Open full thread content in lore-style cleaned view
- `am <id>` - Run `b4 am <msgid>`
- `watch --interval <seconds>` - Continuous polling loop
- `projects` - List Patchwork projects from API
- `projects --config-only` - List configured projects only
- `mark <id> seen|ignored` - Update patch label/state

## ID Resolution

For commands that take an id, you can use:

- list index (for example `1`)
- exact message-id (for example `<abc@host>`)
- unique title/msgid substring
- lore URL (for `open`)

## Subsystem Filtering

Use `--subsystem` before the subcommand:

```bash
uptrack --subsystem display list
uptrack --subsystem phy show 1
uptrack --subsystem clk open 3
```

Index-based ids are resolved within the filtered subsystem list.

## `uptrack ls` — Display + Dependency View

`uptrack ls` is the primary command for Qualcomm display work. It answers:

> _"Which patches are on LKML/lore that affect MSM display — either directly or as a dependency — and are not yet in qcom-next?"_

**Two-stage classification:**

1. **Heuristic (always active)** — patches whose `subsystem` tag matches a known display-dependency list (`clk`, `phy`, `regulator`, `power`, `interconnect`, `iommu`, `pinctrl`, `dma`, `gdsc`, `opp`, `devfreq`, `drm/bridge`, `drm/panel`, `pwm`, `reset`) are automatically included as dependencies.

2. **LLM classifier (optional)** — when `[llm].enabled = true`, any patch that isn't handled by the heuristic is sent to the configured LLM. The LLM is asked whether the patch is a dependency the Qualcomm MSM display driver needs. Results are cached in `<cache_dir>/llm-dep-cache.json` so each patch is only classified once.

**Output layout:**

```
── Display patches ──────────────────────────────────
  1 * [lore] [display] [new] 2026-11-30 drm/msm: add support for …
        <abc123@kernel.org>

── Display dependencies (LLM/heuristic) ─────────────
  5 * [lore] [clk] [new] [dep] 2026-11-29 clocks: qcom: dispcc: add …
        <def456@kernel.org>
```

## LLM Configuration

Configure the LLM in `config.toml`:

```toml
[llm]
enabled = true                       # enable LLM classifier
api_base = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"       # env-var name (never stored in config)
model = "gpt-4o-mini"
temperature = 0.0
max_tokens = 5
timeout_sec = 30
```

The API key is read at runtime from the environment variable named by `api_key_env`. Any OpenAI-compatible endpoint (Ollama, vLLM, llama.cpp server, etc.) works — just set `api_base` accordingly.

**Disable for a single run:**

```bash
uptrack ls --no-llm
```

**Cache:** LLM classification results are stored in `<cache_dir>/llm-dep-cache.json`. Delete or edit this file to re-classify patches.

## Configuration

Default config file: `config.toml`

Key sections:

- `[general]` - state/cache paths, color, notify, default subsystem
- `[sources.lore]` - feed list with labels and optional `subsystem`
- `[sources.patchwork]` - project list with optional `subsystem`, keyword filter
- `[notify]` - notification command settings
- `[b4]` - `b4 am` options
- `[merge_check]` - downstream branch comparison (msg-id + patch-id)
- `[llm]` - LLM classifier for `uptrack ls` dependency detection

### Subsystem tagging convention

| `subsystem` value | Meaning |
|---|---|
| `display` | Direct MSM display patch |
| `clk` | Clock driver (dispcc, mdpcc, gcc) |
| `phy` | PHY driver (DSI, DP, LVDS) |
| `interconnect` | Interconnect / bandwidth votes |
| `power` | Power domain / GDSC |
| `regulator` | Regulator / PMIC |
| `iommu` | IOMMU / SMMU |
| `pinctrl` | Pin control / mux |
| `drm/bridge` | DRM bridge drivers |
| `drm/panel` | DRM panel drivers |
| `dma` | DMA engine |

## Downstream Merge Check

When `[merge_check].enabled = true`, `uptrack list` and `uptrack ls` hide patches already present in the configured downstream branch.

Matching strategy:

- commit-by-commit scan of `qcom-next` for configured subject prefixes
- extract `Link:` trailers and message-ids from commit messages
- msg-id match against tracked upstream entries
- optional fallback patch-id match (`git patch-id --stable`) using single-message mbox from lore

Default config:

```toml
[merge_check]
enabled = true
repo_url = "https://github.com/qualcomm-linux/kernel.git"
repo_path = ".uptrack/repos/qualcomm-kernel"
branch = "qcom-next"
patchid_window_days = 365
commit_prefixes = ["BACKPORT", "FROMLIST", "FROMGIT"]
use_patch_id_fallback = false
clone_depth = 1000
strict = true
sync_timeout_sec = 120
```

Notes:

- Uptrack fetches latest `origin/qcom-next` on every `list`/`ls` before filtering.
- Relative paths in `config.toml` are resolved from the config file directory.
- `patchid_window_days` limits patch-id indexing to recent downstream commits for performance.
- `0` means full history (more accurate but can be very slow on large branches).
- `commit_prefixes` controls which downstream commits are considered for `Link:` based matching.
- `use_patch_id_fallback` enables slower diff-based matching when commit-link msg-id is missing.
- `clone_depth` keeps the merge-check clone shallow to reduce disk usage.
- `strict = true` makes `uptrack list`/`ls` fail instead of silently showing all entries when merge-check is unavailable.

## State File

Default state path:

- `~/.local/share/uptrack/state.json`

Each entry includes:

- `title`
- `date`
- `url`
- `source` (`lore` or `patchwork`)
- `subsystem`
- `seen`
- `label`
- `dep_display` (set to `true` on dependency patches included by `ls`)

## Notes

- Python TOML loading order: `tomllib` -> `tomli` -> built-in minimal fallback parser
- `open` uses `b4 mbox` and renders a cleaned thread view
- `watch` can send notifications when new patches are found
- LLM dep-cache is stored in `<cache_dir>/llm-dep-cache.json`; delete to re-classify

## License

MIT (SPDX: `MIT`)
