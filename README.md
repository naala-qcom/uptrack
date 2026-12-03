# Uptrack

Uptrack tracks upstream Linux kernel patches that affect Qualcomm MSM display
and all subsystems that display depends on (clocks, PHYs, power domains,
interconnect, IOMMU, pinctrl, regulators, DRM bridges/panels, etc.).

It polls lore Atom feeds and Patchwork, filters out patches already present in
the `qcom-next` downstream branch, and shows only what is genuinely pending.

## What it tracks

**Direct display patches** — `drivers/gpu/drm/msm`, DPU, DSI, DP, HDMI, MDSS.

**Display dependency patches** — anything that can affect display:
- Clock drivers: `dispcc`, `mdpcc`, `gcc` display clocks
- PHY drivers: DSI PHY, DP PHY, QMP combo PHY
- Power domains / GDSC
- Interconnect / bandwidth votes
- IOMMU / SMMU
- Pinctrl / pinmux
- Regulators / PMIC VREG
- DRM bridges and panels
- DMA, OPP, devfreq, reset controllers

Dependency classification uses a two-stage approach:
1. **Heuristic** — subsystem tag matched against a known dependency list (zero cost, always on)
2. **LLM classifier** — optional OpenAI-compatible LLM asked whether the patch
   affects `drivers/gpu/drm/msm`; results cached so each patch is classified once

## Requirements

- Python 3.10+
- `curl`
- `b4` (for `am` and `open`)
- SSH access to `github.com` (for qcom-next merge-check)
- Optional: `fzf` for interactive selection
- Optional: `notify-send` for desktop notifications
- Optional: OpenAI-compatible API key for LLM dependency classification

## Installation

```bash
git clone git@github.com:naala-qcom/uptrack.git
cd uptrack
./install.sh
```

Installs `~/.local/bin/uptrack`. Add `~/.local/bin` to `PATH` if needed.

## Quick start

```bash
uptrack fetch          # pull latest patches from lore + patchwork
uptrack ls             # show display + dependency patches not in qcom-next
uptrack show 3         # show details for patch #3
uptrack open 3         # read full thread (cover letter + patches)
uptrack am 3           # apply patch #3 with b4
uptrack mark 3 seen    # mark as seen
```

## Commands

| Command | Description |
|---|---|
| `fetch` | Poll lore feeds and Patchwork, update local state |
| `ls` | List display + dependency patches not yet in qcom-next |
| `ls --all` | Same but include already-merged patches |
| `ls --interactive` | Interactive mode: fzf or numbered prompt to select a patch |
| `ls --no-llm` | Skip LLM classifier, use heuristics only |
| `show <id>` | Show patch metadata (msgid, version, series, upgrade status) |
| `open <id>` | Open full thread via `b4 mbox` (always fetches cover letter) |
| `am <id>` | Apply patch with `b4 am` |
| `mark <id> seen\|ignored` | Update patch label |
| `watch` | Continuous fetch loop with desktop notifications |
| `projects` | List Patchwork project IDs from API |

`<id>` can be a list index (`3`), exact message-id, or unique title substring.
Index numbers from `uptrack ls` are consistent across `show`, `open`, `am`, and `mark`.

## `uptrack ls` output

```
── Display patches ──────────────────────────────────
  1 * [lore] [display] [new] [2p] 2026-11-01 [PATCH 0/2] drm/msm: add SM8550 DPU support
      <20261101212458.2431191-1-author@host>

  4 * [lore] [display] [new] [v4↑v2] [3p] 2026-10-30 [PATCH v4 0/3] drm/msm/dsi: fix DSC slice config
      <20261030-dsi-dsc-v4-0-abc123@host>

── Display dependencies (LLM/heuristic) ─────────────
  8 * [lore] [clk] [new] [dep] [2p] 2026-10-29 [PATCH 0/2] clk: qcom: dispcc-sm8750: add display clocks
      <20261029-dispcc-v1-0-def456@host>
```

**Markers:**
- `*` — not yet seen
- `[Np]` — series has N patches (cover letter represents all)
- `[vN↑vM]` — newer version on LKML (vN) while qcom-next has vM
- `[dep]` — dependency patch (not direct display, but display needs it)

## Merge check

Uptrack clones `qcom-next` shallowly (depth 1000) and builds an index of
message-ids from commit `Link:` trailers for commits prefixed with
`BACKPORT:`, `FROMLIST:`, or `FROMGIT:`. Patches whose message-id appears
in this index are considered merged and hidden from `uptrack ls`.

The clone is refreshed at most once every 5 minutes (`sync_min_interval_sec`).
On timeout or network failure uptrack falls back to the cached snapshot with
a warning rather than erroring out.

## Patch version tracking

Each patch series version is a single row. If qcom-next has v2 and LKML has
v3 and v4, both appear:

```
  5 * [lore] [display] [new] [v4↑v2] [5p] ...  [PATCH v4 0/5] drm/msm: feature
  6 * [lore] [display] [new] [v3↑v2] [5p] ...  [PATCH v3 0/5] drm/msm: feature
```

Older versions that are already superseded by what is in qcom-next are hidden.

## Configuration

Default config: `config.toml` in the uptrack directory.

```toml
[general]
state_file = "~/.local/share/uptrack/state.json"
cache_dir  = ".uptrack/cache"

[sources.lore]
enabled = true
feeds = [
    # Direct display
    { url = "https://lore.kernel.org/all/?q=drm%2Fmsm&x=A", label = "drm/msm", subsystem = "display" },
    # Display dependency: clock
    { url = "https://lore.kernel.org/all/?q=dispcc+qualcomm&x=A", label = "dispcc", subsystem = "clk" },
    # ... more feeds
]

[sources.patchwork]
enabled  = true
projects = [
    { id = 21,  name = "dri-devel",     subsystem = "display" },
    { id = 107, name = "linux-arm-msm", subsystem = "display" },
]
keywords = ["drm/msm", "dpu", "mdss", "dispcc", ...]

[merge_check]
enabled               = true
repo_url              = "git@github.com:qualcomm-linux/kernel.git"
repo_path             = ".uptrack/repos/qualcomm-kernel"
branch                = "qcom-next"
clone_depth           = 1000
commit_prefixes       = ["BACKPORT", "FROMLIST", "FROMGIT"]
sync_timeout_sec      = 30
sync_min_interval_sec = 300
strict                = false

[llm]
enabled     = false
api_base    = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"   # env-var name, never stored here
model       = "gpt-4o-mini"
```

### Enabling LLM classification

```bash
export OPENAI_API_KEY=sk-...
# set enabled = true in [llm] section
uptrack ls
```

Any OpenAI-compatible endpoint works (Ollama, vLLM, llama.cpp):

```toml
[llm]
enabled  = true
api_base = "http://localhost:11434/v1"
model    = "llama3"
```

## State file

`~/.local/share/uptrack/state.json` — one entry per message-id:

```json
{
  "<msgid@host>": {
    "title": "[PATCH v4 0/3] drm/msm: ...",
    "date": "2026-11-01T18:00:20Z",
    "source": "lore",
    "subsystem": "display",
    "patch_version": 4,
    "patch_part": 0,
    "patch_total": 3,
    "series_key": "drm/msm: ...",
    "seen": false,
    "label": "new"
  }
}
```

## License

MIT (SPDX: `MIT`)
