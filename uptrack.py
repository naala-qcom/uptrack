#!/usr/bin/env python3
#
# Copyright (c) 2026 Uptrack contributors
# SPDX-License-Identifier: MIT
#
"""Uptrack: generic upstream patch tracker."""

from __future__ import annotations

import argparse
import json
import mailbox
import os
import re
import shutil
import subprocess
import sys
import time
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
import http.client

USER_AGENT = "b4/0.16"
# ---------------------------------------------------------------------------
# Display-dependency subsystems: the LLM is asked whether a non-display patch
# belongs to any of these categories before it is included in `uptrack ls`.
# ---------------------------------------------------------------------------
DISPLAY_DEP_SUBSYSTEMS = [
    "clk", "regulator", "power", "interconnect", "iommu", "pinctrl",
    "phy", "dma", "smmu", "gdsc", "pm", "opp", "devfreq",
    "drm/bridge", "drm/panel", "fbdev", "pwm", "reset", "mux", "bus",
]

DISPLAY_DEP_PROMPT_TEMPLATE = """\
You are a Linux kernel subsystem dependency analyst.

Your task: decide whether the following kernel patch is a **dependency** that
the Qualcomm MSM display / DRM subsystem (drivers/gpu/drm/msm, mdss, dpu,
msm-dp, msm-dsi, msm-hdmi) is likely to need in order to build or function
correctly.

Typical display dependencies include — but are not limited to — patches in:
  clock (clk / gcc / dispcc / mdpcc), regulator / VREG / PMIC,
  GDSC power domains, interconnect / bandwidth / NoC,
  IOMMU / SMMU, pinctrl / pinmux, PHY (DSI PHY, DP PHY, LVDS PHY),
  DMA / HIDMA, OPP / devfreq, drm/bridge, drm/panel, PWM backlight,
  reset controller, PM / power management.

Patch title:  {title}
Subsystem tag: {subsystem}

Reply with ONLY one of:
  YES   — this patch is a display dependency
  NO    — this patch is NOT a display dependency

No explanation. No extra text. Just YES or NO."""

LORE_USER_AGENTS = [
    "b4/0.16",
    "b4/0.16-dev",
    "Wget/1.21",
    "Mozilla/5.0",
]
DEFAULT_CONFIG = "config.toml"
MERGE_SYNC_TIMEOUT = 30


class Colors:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"


def expand_path(path: str) -> Path:
    return Path(os.path.expanduser(path)).resolve()


def resolve_config_path(config_file: Path, value: str) -> Path:
    p = Path(os.path.expanduser(value))
    if p.is_absolute():
        return p.resolve()
    return (config_file.parent / p).resolve()


def _parse_value(raw: str) -> Any:
    value = raw.strip()
    if value.startswith('"') and value.endswith('"'):
        return value[1:-1]
    if value in ("true", "false"):
        return value == "true"
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def _parse_inline_table(raw: str) -> dict[str, Any]:
    body = raw.strip().strip("{} ")
    fields: dict[str, Any] = {}
    parts = re.split(r",\s*(?=\w+\s*=)", body)
    for part in parts:
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        fields[k.strip()] = _parse_value(v)
    return fields


def _parse_toml_minimal(path: Path) -> dict[str, Any]:
    """Schema-focused parser for this project's config.toml shape."""
    text = path.read_text(encoding="utf-8")
    cfg: dict[str, Any] = {
        "general": {},
        "sources": {"lore": {}, "patchwork": {}},
        "notify": {},
        "b4": {},
    }
    section: str | None = None
    array_key: str | None = None
    array_buf: list[str] = []

    def set_value(sec: str, key: str, value: Any) -> None:
        if sec == "sources.lore":
            cfg["sources"]["lore"][key] = value
        elif sec == "sources.patchwork":
            cfg["sources"]["patchwork"][key] = value
        else:
            cfg.setdefault(sec, {})[key] = value

    for line in text.splitlines():
        line = re.sub(r"\s+#.*$", "", line).strip()
        if not line:
            continue

        if array_key:
            array_buf.append(line)
            if line.endswith("]"):
                combined = " ".join(array_buf)
                inner = combined[combined.find("[") + 1 : combined.rfind("]")]
                if "{" in inner:
                    items = [_parse_inline_table(x) for x in re.findall(r"\{[^{}]+\}", inner)]
                else:
                    items = [s for s in re.findall(r'"([^"]+)"', inner)]
                set_value(section or "", array_key, items)
                array_key = None
                array_buf = []
            continue

        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue

        if "=" not in line or not section:
            continue

        key, value = [x.strip() for x in line.split("=", 1)]
        if value.startswith("[") and not value.endswith("]"):
            array_key = key
            array_buf = [value]
            continue
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            if inner.startswith("{"):
                set_value(section, key, [_parse_inline_table(x) for x in re.findall(r"\{[^{}]+\}", inner)])
            else:
                set_value(section, key, [s for s in re.findall(r'"([^"]+)"', inner)])
            continue

        set_value(section, key, _parse_value(value))

    return cfg


def load_config(path: Path) -> dict[str, Any]:
    config_path = path.resolve()
    if not config_path.exists():
        raise FileNotFoundError(f"Config not found: {config_path}")

    data = None

    try:
        import tomllib  # py311+

        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        try:
            import tomli

            data = tomli.loads(config_path.read_text(encoding="utf-8"))
        except Exception:
            data = _parse_toml_minimal(config_path)

    general = data.get("general", {})
    state_file = resolve_config_path(config_path, general.get("state_file", "~/.local/share/uptrack/state.json"))
    cache_dir = resolve_config_path(config_path, general.get("cache_dir", "~/.cache/uptrack"))

    data.setdefault("general", {})
    data["general"]["state_file"] = str(state_file)
    data["general"]["cache_dir"] = str(cache_dir)
    data["general"].setdefault("notify", True)
    data["general"].setdefault("color", True)
    data["general"].setdefault("default_subsystem", "default")

    data.setdefault("sources", {})
    data["sources"].setdefault("lore", {})
    data["sources"].setdefault("patchwork", {})
    data["sources"]["lore"].setdefault("enabled", True)
    data["sources"]["lore"].setdefault("feeds", [])
    data["sources"]["patchwork"].setdefault("enabled", True)
    data["sources"]["patchwork"].setdefault("base_url", "https://patchwork.kernel.org/api")
    data["sources"]["patchwork"].setdefault("projects", [])
    data["sources"]["patchwork"].setdefault("keywords", [])

    data.setdefault("notify", {})
    data["notify"].setdefault("command", "notify-send")
    data["notify"].setdefault("urgency", "normal")

    data.setdefault("b4", {})
    data["b4"].setdefault("am_opts", "--outdir /tmp/uptrack-patches")

    data.setdefault("merge_check", {})
    data["merge_check"].setdefault("enabled", False)
    data["merge_check"].setdefault("repo_url", "git@github.com:qualcomm-linux/kernel.git")
    data["merge_check"].setdefault("repo_path", "~/.cache/uptrack/repos/qualcomm-kernel")
    data["merge_check"].setdefault("branch", "qcom-next")
    data["merge_check"].setdefault("patchid_window_days", 365)
    data["merge_check"].setdefault("commit_prefixes", ["BACKPORT", "FROMLIST", "FROMGIT"])
    data["merge_check"].setdefault("use_patch_id_fallback", False)
    data["merge_check"].setdefault("clone_depth", 1000)
    data["merge_check"].setdefault("strict", False)
    data["merge_check"].setdefault("sync_timeout_sec", 30)
    data["merge_check"].setdefault("sync_min_interval_sec", 300)
    data["merge_check"]["repo_path"] = str(
        resolve_config_path(config_path, str(data["merge_check"].get("repo_path", "~/.cache/uptrack/repos/qualcomm-kernel")))
    )

    data.setdefault("llm", {})
    data["llm"].setdefault("enabled", False)
    data["llm"].setdefault("api_base", "https://api.openai.com/v1")
    data["llm"].setdefault("api_key_env", "OPENAI_API_KEY")
    data["llm"].setdefault("model", "gpt-4o-mini")
    data["llm"].setdefault("temperature", 0.0)
    data["llm"].setdefault("max_tokens", 5)
    data["llm"].setdefault("timeout_sec", 30)

    return data


def load_state(state_path: Path) -> dict[str, dict[str, Any]]:
    if not state_path.exists():
        return {}
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    # One-time migration: backfill version metadata for entries that predate
    # the parse_patch_version feature (they have no series_key stored).
    migrated = 0
    for item in state.values():
        if "series_key" not in item:
            pv = parse_patch_version(item.get("title", ""))
            if pv["series_key"]:
                item["patch_version"] = pv["patch_version"]
                item["patch_part"]    = pv["patch_part"]
                item["patch_total"]   = pv["patch_total"]
                item["series_key"]    = pv["series_key"]
                migrated += 1
    if migrated:
        try:
            save_state(state_path, state)
        except Exception:
            pass
    return state


def save_state(state_path: Path, state: dict[str, dict[str, Any]]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def load_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json_file(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")


def _session_index_path(config: dict[str, Any]) -> Path:
    return expand_path(str(config["general"]["cache_dir"])) / "session-index.json"


def save_session_index(config: dict[str, Any], entries: list[tuple[str, dict[str, Any]]]) -> None:
    """Persist the displayed list order so numeric IDs stay consistent across commands."""
    index = {str(i): msgid for i, (msgid, _) in enumerate(entries, start=1)}
    save_json_file(_session_index_path(config), index)


def load_session_index(config: dict[str, Any]) -> dict[str, str]:
    """Load the last-displayed list order. Returns {} if not found."""
    return load_json_file(_session_index_path(config), default={})


def http_get_json(url: str) -> Any:
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def http_get_text(url: str, accept: str = "application/atom+xml") -> str:
    # lore can return 403 HTML for some user-agents; try a small fallback set.
    if shutil.which("curl"):
        for ua in LORE_USER_AGENTS:
            cmd = [
                "curl",
                "-sSL",
                "-A",
                ua,
                "-H",
                f"Accept: {accept}",
                url,
            ]
            proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
            out = proc.stdout or ""
            if proc.returncode == 0 and ("<feed" in out or out.lstrip().startswith("<?xml")):
                return out
    for ua in LORE_USER_AGENTS:
        req = Request(url, headers={"User-Agent": ua, "Accept": accept})
        with urlopen(req, timeout=30) as resp:
            out = resp.read().decode("utf-8", errors="replace")
            if "<feed" in out or out.lstrip().startswith("<?xml"):
                return out
    raise RuntimeError(f"Failed to fetch XML feed: {url}")


# ---------------------------------------------------------------------------
# Patch version / series helpers
# ---------------------------------------------------------------------------

# Matches: [PATCH], [PATCH v3], [PATCH v3 2/5], [RFC PATCH v2 00/14],
#          [PATCH RFC v2 1/1], [PATCH v2], etc.
_PATCH_TAG_RE = re.compile(
    r"\[(?:RFC\s+)?PATCH(?:\s+RFC)?(?:\s+v(\d+))?(?:\s+(\d+)/(\d+))?\]",
    re.IGNORECASE,
)


def parse_patch_version(title: str) -> dict:
    """
    Parse a patch title and return a dict with:
      patch_version  int   version number (1 if unversioned, 0 if no patch tag)
      patch_part     int   part index (0 for cover letter / single patches)
      patch_total    int   total parts (0 if unknown)
      series_key     str   normalised title usable as a series identity key
                           (tag stripped, part stripped, whitespace collapsed,
                            lowercased, "re:" prefix removed)
    Returns all-zero / empty-string values when the title contains no patch tag.
    """
    t = re.sub(r"^Re:\s*", "", title.strip(), flags=re.IGNORECASE)

    m = _PATCH_TAG_RE.search(t)
    if not m:
        return {"patch_version": 0, "patch_part": 0, "patch_total": 0, "series_key": ""}

    version = int(m.group(1)) if m.group(1) else 1
    part = int(m.group(2)) if m.group(2) else 0
    total = int(m.group(3)) if m.group(3) else 0

    key = _PATCH_TAG_RE.sub("", t).strip()
    key = re.sub(r"\s+", " ", key).lower()
    return {
        "patch_version": version,
        "patch_part": part,
        "patch_total": total,
        "series_key": key,
    }


def normalize_msgid(msgid: str) -> str:
    m = msgid.strip()
    if m.startswith("<") and m.endswith(">"):
        return m
    if "@" in m and not (m.startswith("<") and m.endswith(">")):
        return f"<{m}>"
    return m


def extract_msgid_from_text(text: str) -> str | None:
    if not text:
        return None
    text = unquote(text)
    m = re.search(r"<([^>]+@[^>]+)>", text)
    if m:
        return normalize_msgid(f"<{m.group(1)}>")
    # RFC5322 atext for unquoted local-part, commonly seen in lore msgids.
    m = re.search(r"([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9_.\-]+)", text)
    if m:
        return normalize_msgid(m.group(1))
    return None


def extract_msgid_from_url(url: str) -> str | None:
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    segments = [s for s in parsed.path.split("/") if s]
    candidates = list(reversed(segments))
    for c in candidates:
        msgid = extract_msgid_from_text(c)
        if msgid:
            return msgid
    return extract_msgid_from_text(url)


def fetch_lore_items(config: dict[str, Any]) -> list[dict[str, Any]]:
    lore_cfg = config["sources"]["lore"]
    if not lore_cfg.get("enabled", True):
        return []

    items: list[dict[str, Any]] = []
    default_subsystem = str(config.get("general", {}).get("default_subsystem", "default"))
    for feed in lore_cfg.get("feeds", []):
        url = feed.get("url")
        if not url:
            continue
        try:
            xml_text = http_get_text(url)
            root = ET.fromstring(xml_text)
        except Exception as exc:
            print(f"[warn] lore fetch failed: {url}: {exc}", file=sys.stderr)
            continue

        ns = {"a": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("a:entry", ns):
            title = (entry.findtext("a:title", default="", namespaces=ns) or "").strip()
            date = (entry.findtext("a:updated", default="", namespaces=ns) or "").strip()
            entry_id = (entry.findtext("a:id", default="", namespaces=ns) or "").strip()

            link_url = ""
            link_elem = entry.find("a:link", ns)
            if link_elem is not None:
                link_url = (link_elem.attrib.get("href") or "").strip()
            url_value = link_url or entry_id

            msgid = (
                extract_msgid_from_text(entry_id)
                or extract_msgid_from_url(link_url)
                or extract_msgid_from_url(url_value)
            )
            if not msgid:
                continue

            items.append(
                {
                    "msgid": msgid,
                    "title": title or msgid,
                    "date": date,
                    "url": url_value,
                    "source": "lore",
                    "feed_label": feed.get("label", ""),
                    "subsystem": str(feed.get("subsystem", default_subsystem)),
                }
            )
    return items


def _iter_patchwork_results(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("results"), list):
            return [x for x in data["results"] if isinstance(x, dict)]
    return []


def fetch_patchwork_items(config: dict[str, Any]) -> list[dict[str, Any]]:
    pw_cfg = config["sources"]["patchwork"]
    if not pw_cfg.get("enabled", True):
        return []

    base = pw_cfg.get("base_url", "https://patchwork.kernel.org/api").rstrip("/")
    keywords = [k.lower() for k in pw_cfg.get("keywords", [])]
    default_subsystem = str(config.get("general", {}).get("default_subsystem", "default"))

    items: list[dict[str, Any]] = []
    for project in pw_cfg.get("projects", []):
        pid = project.get("id")
        if pid is None:
            continue
        url = f"{base}/patches/?project={pid}&order=-date&page=1"
        try:
            data = http_get_json(url)
        except Exception as exc:
            print(f"[warn] patchwork fetch failed for project {pid}: {exc}", file=sys.stderr)
            continue

        for patch in _iter_patchwork_results(data):
            title = str(patch.get("name") or patch.get("title") or "").strip()
            if keywords and title:
                t = title.lower()
                if not any(k in t for k in keywords):
                    continue

            msgid = normalize_msgid(str(patch.get("msgid") or "").strip())
            if not msgid:
                continue

            date = str(patch.get("date") or patch.get("submitter_date") or "")
            web_url = str(patch.get("web_url") or patch.get("url") or "")
            items.append(
                {
                    "msgid": msgid,
                    "title": title or msgid,
                    "date": date,
                    "url": web_url,
                    "source": "patchwork",
                    "project": project.get("name", str(pid)),
                    "subsystem": str(project.get("subsystem", default_subsystem)),
                }
            )
    return items


def merge_items(state: dict[str, dict[str, Any]], items: list[dict[str, Any]]) -> tuple[int, int]:
    added = 0
    updated = 0
    for item in items:
        # Skip reply threads and non-patch emails — they add noise, not signal
        if not is_patch_submission(item.get("title", "")):
            continue
        msgid = item["msgid"]
        prev = state.get(msgid)
        pv = parse_patch_version(item.get("title", ""))
        if not prev:
            entry = {
                "title": item.get("title", msgid),
                "date": item.get("date", ""),
                "url": item.get("url", ""),
                "source": item.get("source", ""),
                "subsystem": item.get("subsystem", "default"),
                "seen": False,
                "label": "new",
            }
            if pv["series_key"]:
                entry["patch_version"] = pv["patch_version"]
                entry["patch_part"] = pv["patch_part"]
                entry["patch_total"] = pv["patch_total"]
                entry["series_key"] = pv["series_key"]
            state[msgid] = entry
            added += 1
            continue

        # Keep user state fields, refresh metadata.
        prev["title"] = item.get("title", prev.get("title", msgid))
        prev["date"] = item.get("date", prev.get("date", ""))
        prev["url"] = item.get("url", prev.get("url", ""))
        prev["source"] = item.get("source", prev.get("source", ""))
        prev["subsystem"] = item.get("subsystem", prev.get("subsystem", "default"))
        # Always refresh version metadata in case title was corrected
        if pv["series_key"]:
            prev["patch_version"] = pv["patch_version"]
            prev["patch_part"] = pv["patch_part"]
            prev["patch_total"] = pv["patch_total"]
            prev["series_key"] = pv["series_key"]
        updated += 1
    return added, updated


def is_tty() -> bool:
    return sys.stdout.isatty() and sys.stdin.isatty()


def colorize(text: str, color: str, enabled: bool) -> str:
    if not enabled:
        return text
    return f"{color}{text}{Colors.RESET}"


def parse_date_key(s: str) -> float:
    if not s:
        return 0.0
    s2 = s.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s2).timestamp()
    except Exception:
        return 0.0


def is_patch_submission(title: str) -> bool:
    """Return True only for real patch submission emails, not replies or non-patch threads."""
    t = title.strip()
    # Exclude reply threads
    if re.match(r"^Re:\s*", t, re.IGNORECASE):
        return False
    # Must contain a [PATCH ...] tag to be a submission
    return bool(_PATCH_TAG_RE.search(t))


# Matches standard kernel patch msgid formats to extract a series-level key:
#   <YYYYMMDDHHMMSS.PID-N-author@host>  →  "YYYYMMDDHHMMSS.PID"
#   <YYYYMMDD-slug-vV-N-hash@host>      →  "YYYYMMDD-slug-vV"
_MSGID_RE1 = re.compile(r"^(\d{14,}\.\d+)-\d+-[^@]+@")
_MSGID_RE2 = re.compile(r"^(\d{8}-(?:[a-z0-9]+-)*(?:v\d+-)?)\d+-[a-f0-9]{8,}@")


def msgid_series_key(msgid: str) -> str | None:
    """
    Extract a series-grouping key from a lore-style message-id.
    Returns None when the msgid does not match a known multi-part format.
    """
    clean = msgid.strip("<>").lower()
    m = _MSGID_RE1.match(clean)
    if m:
        return m.group(1)
    m = _MSGID_RE2.match(clean)
    if m:
        return m.group(1).rstrip("-")
    return None


def collapse_to_versions(
    entries: list[tuple[str, dict[str, Any]]],
) -> list[tuple[str, dict[str, Any]]]:
    """
    Collapse a list of (msgid, item) entries so that all parts of the same
    patch series+version are represented by a single row (the cover letter
    when available, otherwise the lowest-numbered part).

    Grouping strategy (in priority order):
      1. msgid_series_key(msgid)  — shared msgid prefix, e.g. "20261101175553.53746"
         This is the most reliable: all parts of a series share the same
         timestamp+pid prefix in their message-id regardless of subject.
      2. (series_key, patch_version) from the title — fallback for msgids that
         don't match the standard kernel format.

    Entries that cannot be grouped pass through unchanged.
    """
    buckets: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    passthrough: list[tuple[str, dict[str, Any]]] = []
    seen_order: list[str] = []

    for msgid, item in entries:
        # Strategy 1: msgid prefix
        bkey = msgid_series_key(msgid)
        if bkey:
            # Qualify with version number so v3 and v4 of the same slug stay separate
            ver = int(item.get("patch_version", 1))
            bkey = f"{bkey}::v{ver}"
        else:
            # Strategy 2: title-derived series_key
            sk = str(item.get("series_key", ""))
            ver = int(item.get("patch_version", 0))
            if sk and ver > 0:
                bkey = f"title::{sk}::v{ver}"

        if not bkey:
            passthrough.append((msgid, item))
            continue

        if bkey not in buckets:
            buckets[bkey] = []
            seen_order.append(bkey)
        buckets[bkey].append((msgid, item))

    result: list[tuple[str, dict[str, Any]]] = []
    for bkey in seen_order:
        parts = sorted(buckets[bkey], key=lambda kv: int(kv[1].get("patch_part", 999)))
        # Prefer cover letter (patch_part == 0); fall back to lowest part
        representative = parts[0]
        for mid, itm in parts:
            if int(itm.get("patch_part", -1)) == 0:
                representative = (mid, itm)
                break
        rep_msgid, rep_item = representative
        # Annotate with series size from patch_total; fall back to actual count
        total_parts = max((int(i.get("patch_total", 0)) for _, i in parts), default=0)
        actual_parts = len([i for _, i in parts if int(i.get("patch_part", 0)) > 0])
        effective_total = total_parts or (actual_parts if actual_parts > 1 else 0)
        if effective_total > 0:
            rep_item["_series_parts_total"] = effective_total
            rep_item["_series_parts_fetched"] = actual_parts
        # Carry forward any version-upgrade annotations
        for _, itm in parts:
            if itm.get("newer_than_merged"):
                rep_item["newer_than_merged"] = True
                rep_item["merged_version"] = itm["merged_version"]
                break
        result.append((rep_msgid, rep_item))

    result.extend(passthrough)
    result.sort(key=lambda kv: parse_date_key(kv[1].get("date", "")), reverse=True)
    return result


def sorted_entries(
    state: dict[str, dict[str, Any]],
    subsystem: str | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    rows = [
        (k, v) for k, v in state.items()
        if is_patch_submission(v.get("title", ""))
    ]
    if subsystem:
        rows = [(k, v) for k, v in rows if str(v.get("subsystem", "default")) == subsystem]
    return sorted(rows, key=lambda kv: parse_date_key(kv[1].get("date", "")), reverse=True)


def lore_thread_url(msgid: str) -> str:
    clean = msgid.strip("<>")
    return f"https://lore.kernel.org/all/{quote(clean, safe='@._+-')}/"


def resolve_id(
    query: str,
    state: dict[str, dict[str, Any]],
    subsystem: str | None = None,
    config: dict[str, Any] | None = None,
) -> str | None:
    if query in state:
        if subsystem and str(state[query].get("subsystem", "default")) != subsystem:
            return None
        return query

    if query.isdigit() and config is not None:
        # Consult the session index written by the last list/ls command so that
        # numeric IDs always refer to the same entry the user saw on screen.
        session = load_session_index(config)
        if query in session:
            msgid = session[query]
            if msgid in state:
                return msgid

    entries = sorted_entries(state, subsystem=subsystem)
    if query.isdigit():
        idx = int(query)
        if 1 <= idx <= len(entries):
            return entries[idx - 1][0]

    pool = entries if subsystem else list(state.items())
    matches = [msgid for (msgid, item) in pool if query in msgid or query.lower() in item.get("title", "").lower()]
    if len(matches) == 1:
        return matches[0]
    return None


def resolve_any_target(
    query: str,
    state: dict[str, dict[str, Any]],
    subsystem: str | None = None,
    config: dict[str, Any] | None = None,
) -> str | None:
    msgid = resolve_id(query, state, subsystem=subsystem, config=config)
    if msgid:
        return msgid
    msgid = extract_msgid_from_url(query) or extract_msgid_from_text(query)
    if msgid:
        return normalize_msgid(msgid)
    return None


def maybe_notify(config: dict[str, Any], title: str, body: str) -> None:
    if not config["general"].get("notify", True):
        return
    cmd = (config.get("notify", {}).get("command") or "").strip()
    if not cmd:
        return
    if shutil.which(cmd) is None:
        return
    # Avoid noisy failures in non-desktop/headless shells.
    if cmd == "notify-send":
        if not (
            os.environ.get("DISPLAY")
            or os.environ.get("WAYLAND_DISPLAY")
            or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        ):
            return
    urgency = config.get("notify", {}).get("urgency", "normal")
    try:
        subprocess.run([cmd, "-u", urgency, title, body], check=False, capture_output=True)
    except Exception:
        pass


def cmd_fetch(args: argparse.Namespace, config: dict[str, Any], state: dict[str, dict[str, Any]]) -> int:
    lore_items = fetch_lore_items(config)
    pw_items = fetch_patchwork_items(config)
    all_items = lore_items + pw_items

    added, updated = merge_items(state, all_items)
    save_state(expand_path(config["general"]["state_file"]), state)

    print(f"Fetched {len(all_items)} items (lore={len(lore_items)} patchwork={len(pw_items)}), new={added}, updated={updated}")

    if added > 0:
        maybe_notify(config, "uptrack", f"{added} new patch(es)")
    return 0


def _version_tag(item: dict[str, Any], color: bool) -> str:
    """Return coloured upgrade and series-size markers, e.g. '[v4↑v2] [3p]'."""
    parts: list[str] = []
    if item.get("newer_than_merged"):
        ver = item.get("patch_version", "?")
        merged_ver = item.get("merged_version", "?")
        parts.append(colorize(f"[v{ver}\u2191v{merged_ver}]", Colors.YELLOW, color))
    total = item.get("_series_parts_total", 0)
    if total > 0:
        parts.append(colorize(f"[{total}p]", Colors.BLUE, color))
    return (" ".join(parts) + " ") if parts else ""


def print_list(entries: list[tuple[str, dict[str, Any]]], color: bool) -> None:
    if not entries:
        print("No patches in state. Run: uptrack fetch")
        return

    for i, (msgid, item) in enumerate(entries, start=1):
        label = item.get("label", "new")
        seen = item.get("seen", False)
        source = item.get("source", "?")
        subsystem = item.get("subsystem", "default")
        marker = " " if seen else "*"
        if label == "ignored":
            label_str = colorize(label, Colors.RED, color)
        elif label == "new":
            label_str = colorize(label, Colors.GREEN, color)
        else:
            label_str = colorize(label, Colors.YELLOW, color)

        idx = colorize(f"{i:3d}", Colors.CYAN, color)
        src = colorize(source, Colors.MAGENTA, color)
        vtag = _version_tag(item, color)
        print(f"{idx} {marker} [{src}] [{subsystem}] [{label_str}] {vtag}{item.get('date', '')} {item.get('title', '')}")
        if msgid:
            print(f"      {msgid}")


def format_list(entries: list[tuple[str, dict[str, Any]]], color: bool) -> str:
    if not entries:
        return "No patches in state. Run: uptrack fetch\n"

    lines: list[str] = []
    for i, (msgid, item) in enumerate(entries, start=1):
        label = item.get("label", "new")
        seen = item.get("seen", False)
        source = item.get("source", "?")
        subsystem = item.get("subsystem", "default")
        marker = " " if seen else "*"
        if label == "ignored":
            label_str = colorize(label, Colors.RED, color)
        elif label == "new":
            label_str = colorize(label, Colors.GREEN, color)
        else:
            label_str = colorize(label, Colors.YELLOW, color)

        idx = colorize(f"{i:3d}", Colors.CYAN, color)
        src = colorize(source, Colors.MAGENTA, color)
        vtag = _version_tag(item, color)
        lines.append(f"{idx} {marker} [{src}] [{subsystem}] [{label_str}] {vtag}{item.get('date', '')} {item.get('title', '')}")
        if msgid:
            lines.append(f"      {msgid}")
    return "\n".join(lines) + "\n"


def output_with_pager(text: str) -> None:
    if not is_tty() or shutil.which("less") is None:
        print(text, end="")
        return
    env = os.environ.copy()
    env.setdefault("LESS", "FRX")
    subprocess.run(["less"], input=text, text=True, env=env, check=False)


def _noninteractive_git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")
    return env


def _git(
    repo: Path,
    args: list[str],
    input_text: str | None = None,
    timeout_sec: int | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo)] + args,
        input=input_text,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        env=_noninteractive_git_env(),
        timeout=timeout_sec,
        check=False,
    )


def _clear_stale_git_locks(repo: Path) -> None:
    """Remove leftover git lock files that block fetch/clone operations."""
    for lock_name in ("shallow.lock", "index.lock", "packed-refs.lock"):
        lock_file = repo / ".git" / lock_name
        try:
            if lock_file.exists():
                lock_file.unlink()
                print(f"[info] removed stale lock: {lock_file.name}", file=sys.stderr)
        except OSError:
            pass


def _fetch_with_progress(
    repo: Path,
    fetch_args: list[str],
    timeout_sec: int,
    label: str = "qcom-next",
) -> subprocess.CompletedProcess[str]:
    """
    Run git fetch and show a live progress line on stderr so the user knows
    uptrack is not frozen.  Falls back to silent capture if not a TTY.
    """
    _clear_stale_git_locks(repo)
    cmd = ["git", "-C", str(repo)] + fetch_args
    if not sys.stderr.isatty():
        # Non-interactive: silent capture (CI, pipes, etc.)
        return subprocess.run(
            cmd, text=True, encoding="utf-8", errors="replace", capture_output=True,
            env=_noninteractive_git_env(), timeout=timeout_sec, check=False,
        )

    print(f"[merge-check] fetching {label}...", end=" ", flush=True, file=sys.stderr)
    start = time.monotonic()
    proc = subprocess.run(
        cmd, text=True, encoding="utf-8", errors="replace", capture_output=True,
        env=_noninteractive_git_env(), timeout=timeout_sec, check=False,
    )
    elapsed = time.monotonic() - start
    if proc.returncode == 0:
        print(f"done ({elapsed:.1f}s)", flush=True, file=sys.stderr)
    else:
        print(f"failed ({elapsed:.1f}s)", flush=True, file=sys.stderr)
    return proc


def ensure_merge_repo(config: dict[str, Any]) -> tuple[Path, str, str] | None:
    mc = config.get("merge_check", {})
    if not mc.get("enabled", False):
        return None

    strict = bool(mc.get("strict", True))
    repo_url = str(mc.get("repo_url", "")).strip()
    branch = str(mc.get("branch", "qcom-next")).strip()
    repo = Path(str(mc.get("repo_path", "~/.cache/uptrack/repos/qualcomm-kernel"))).resolve()
    timeout_sec = int(mc.get("sync_timeout_sec", MERGE_SYNC_TIMEOUT))
    clone_depth = int(mc.get("clone_depth", 1000))

    def _handle(msg: str) -> None:
        if strict:
            raise RuntimeError(msg)
        print(f"[warn] {msg}; showing all entries", file=sys.stderr)

    def _have_local_branch_ref() -> bool:
        for cand in [f"refs/remotes/origin/{branch}", f"refs/heads/{branch}", branch]:
            if _git(repo, ["rev-parse", "--verify", cand]).returncode == 0:
                return True
        return False

    def _fetch_branch() -> subprocess.CompletedProcess[str]:
        # Explicit refspec guarantees refs/remotes/origin/<branch> is created/updated.
        fetch_args = [
            "fetch",
            "origin",
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
            "--prune",
        ]
        if clone_depth > 0:
            fetch_args += ["--depth", str(clone_depth)]
        return _fetch_with_progress(repo, fetch_args, timeout_sec, label=branch)

    def _fetch_branch_with_retry() -> subprocess.CompletedProcess[str]:
        # Always clear stale locks before attempting a fetch
        _clear_stale_git_locks(repo)
        proc = _fetch_branch()
        if proc.returncode != 0:
            # One retry after clearing locks (handles race where lock appeared mid-run)
            _clear_stale_git_locks(repo)
            proc = _fetch_branch()
        return proc

    if not repo_url or not branch:
        _handle("merge_check is enabled but repo_url/branch is missing")
        return None

    if not (repo / ".git").exists():
        repo.parent.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run(
                [
                    "git",
                    "clone",
                    "--filter=blob:none",
                    "--no-tags",
                    "--no-checkout",
                    "--single-branch",
                    "--depth",
                    str(clone_depth),
                    "--branch",
                    branch,
                    repo_url,
                    str(repo),
                ],
                text=True,
                capture_output=True,
                env=_noninteractive_git_env(),
                timeout=timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired:
            # Fallback without checkout for slow networks/large repos.
            repo.mkdir(parents=True, exist_ok=True)
            init = _git(repo, ["init"])
            if init.returncode != 0:
                _handle("merge_check clone timed out and init fallback failed")
                return None
            _git(repo, ["remote", "remove", "origin"])
            add = _git(repo, ["remote", "add", "origin", repo_url])
            if add.returncode != 0:
                _handle("merge_check clone timed out and remote setup failed")
                return None
            try:
                proc = _fetch_branch_with_retry()
            except subprocess.TimeoutExpired:
                _handle("merge_check clone and bootstrap fetch timed out")
                return None
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                _handle(f"merge_check bootstrap fetch failed: {err}")
                return None
            proc = None
        if proc and proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            _handle(f"failed to clone merge_check repo: {err}")
            return None
    else:
        # Keep cached repo remote aligned with config (e.g. migrate ssh->https).
        cur = _git(repo, ["remote", "get-url", "origin"])
        current_url = cur.stdout.strip() if cur.returncode == 0 else ""
        if current_url and current_url != repo_url:
            _git(repo, ["remote", "set-url", "origin", repo_url])
        # Repo exists but branch ref may be missing from an interrupted/partial clone.
        if not _have_local_branch_ref():
            try:
                proc = _fetch_branch_with_retry()
            except subprocess.TimeoutExpired:
                _handle("merge_check bootstrap fetch timed out")
                return None
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                _handle(f"failed merge_check bootstrap fetch: {err}")
                return None

    # Refresh origin/<branch>, but honour a minimum interval to avoid a slow
    # network fetch on every single `uptrack list` invocation.
    min_interval = int(mc.get("sync_min_interval_sec", 300))
    fetch_ts_file = repo / ".git" / "uptrack-last-fetch"
    last_fetch: float = 0.0
    try:
        last_fetch = float(fetch_ts_file.read_text().strip())
    except Exception:
        pass
    age = time.monotonic() - last_fetch   # approximate; monotonic resets on reboot
    # Also fall back to real clock stored in file for cross-process freshness
    try:
        last_fetch_wall = float(fetch_ts_file.read_text().strip())
        age = time.time() - last_fetch_wall
    except Exception:
        pass

    needs_fetch = (age >= min_interval) or not _have_local_branch_ref()
    if needs_fetch:
        fetch_ok = False
        try:
            proc = _fetch_branch_with_retry()
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                if _have_local_branch_ref():
                    print(f"[warn] failed to update merge_check repo ({err}); using cached local qcom-next snapshot", file=sys.stderr)
                else:
                    _handle(f"failed to update merge_check repo: {err}")
                    return None
            else:
                fetch_ok = True
        except subprocess.TimeoutExpired:
            if _have_local_branch_ref():
                print("[warn] merge_check fetch timed out; using cached local qcom-next snapshot", file=sys.stderr)
            else:
                _handle("merge_check fetch timed out")
                return None
        # Record successful fetch timestamp
        if fetch_ok:
            try:
                fetch_ts_file.write_text(str(time.time()))
            except Exception:
                pass
    else:
        remaining = int(min_interval - age)
        print(f"[merge-check] using cached qcom-next (refresh in {remaining}s)", file=sys.stderr)

    branch_ref = None
    for cand in [f"refs/remotes/origin/{branch}", f"refs/heads/{branch}", branch]:
        proc = _git(repo, ["rev-parse", "--verify", cand])
        if proc.returncode == 0:
            branch_ref = cand
            break
    if not branch_ref:
        _handle(f"merge_check branch not found: {branch}")
        return None

    head = _git(repo, ["rev-parse", branch_ref]).stdout.strip()
    if not head:
        _handle("unable to resolve merge_check branch head")
        return None
    return repo, branch_ref, head


def load_branch_patch_ids(config: dict[str, Any], repo: Path, branch_ref: str, head: str) -> set[str]:
    window_days = int(config.get("merge_check", {}).get("patchid_window_days", 365))
    cache_dir = expand_path(str(config["general"]["cache_dir"]))
    branch_slug = f"{branch_ref.replace('/', '_')}-{window_days}d"
    cache_file = cache_dir / "merge-check" / f"patchids-{branch_slug}.json"
    cached = load_json_file(cache_file, default={})
    if cached.get("head") == head and isinstance(cached.get("patch_ids"), list):
        return set(str(x) for x in cached["patch_ids"])

    print("[info] rebuilding qcom-next patch-id index...", file=sys.stderr)
    log_cmd = ["git", "-C", str(repo), "log", "--no-merges"]
    if window_days > 0:
        log_cmd.append(f"--since={window_days}.days.ago")
    log_cmd += ["--pretty=format:", "-p", branch_ref]
    p1 = subprocess.Popen(
        log_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p2 = subprocess.Popen(
        ["git", "patch-id", "--stable"],
        stdin=p1.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert p1.stdout is not None
    p1.stdout.close()
    out2, err2 = p2.communicate()
    err1 = p1.stderr.read() if p1.stderr else ""
    rc1 = p1.wait()
    rc2 = p2.returncode
    if rc1 != 0 or rc2 != 0:
        err = (err1 or "") + ("\n" + err2 if err2 else "")
        raise RuntimeError(f"failed to build patch-id index: {err.strip()}")

    ids: set[str] = set()
    for line in out2.splitlines():
        parts = line.split()
        if parts:
            ids.add(parts[0].strip())

    save_json_file(
        cache_file,
        {
            "head": head,
            "branch_ref": branch_ref,
            "patch_ids": sorted(ids),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return ids


def _subject_has_prefix(subject: str, prefixes: list[str]) -> bool:
    s = subject.strip().upper()
    for raw in prefixes:
        p = str(raw).strip().upper()
        if not p:
            continue
        if s.startswith(f"{p}:") or s.startswith(f"{p} ") or s.startswith(f"[{p}]"):
            return True
    return False


def load_commit_link_msgids(config: dict[str, Any], repo: Path, branch_ref: str, head: str) -> set[str]:
    cache_dir = expand_path(str(config["general"]["cache_dir"]))
    cache_file = cache_dir / "merge-check" / f"commit-links-{branch_ref.replace('/', '_')}.json"
    cached = load_json_file(cache_file, default={})
    if cached.get("head") == head and isinstance(cached.get("msgids"), list):
        return set(str(x) for x in cached["msgids"])

    prefixes = list(config.get("merge_check", {}).get("commit_prefixes", ["BACKPORT", "FROMLIST", "FROMGIT"]))
    fmt = "%H%x1f%s%x1f%b%x1e"
    proc = _git(repo, ["log", branch_ref, f"--pretty=format:{fmt}"])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"failed to read commit log for merge_check: {err}")

    msgids: set[str] = set()
    for rec in proc.stdout.split("\x1e"):
        rec = rec.strip()
        if not rec:
            continue
        parts = rec.split("\x1f", 2)
        if len(parts) < 3:
            continue
        _commit, subject, body = parts
        if not _subject_has_prefix(subject, prefixes):
            continue

        for line in body.splitlines():
            l = line.strip()
            if l.lower().startswith("link:"):
                link = l.split(":", 1)[1].strip()
                for cand in (extract_msgid_from_url(link), extract_msgid_from_text(link)):
                    if cand:
                        msgids.add(normalize_msgid(cand))
        for m in re.findall(r"<[^>\s]+@[^>\s]+>", body):
            # Try URL extraction first to handle <//lore.kernel.org/all/<msgid>/> style
            extracted = extract_msgid_from_url(m) or extract_msgid_from_text(m)
            msgids.add(normalize_msgid(extracted if extracted else m))

    save_json_file(
        cache_file,
        {
            "head": head,
            "branch_ref": branch_ref,
            "prefixes": prefixes,
            "msgids": sorted(msgids),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return msgids


def fetch_single_message_mbox(msgid: str, b4_path: str) -> str | None:
    proc = subprocess.run(
        [b4_path, "mbox", "--single-message", msgid, "-o", "-"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def compute_patch_id(mbox_text: str) -> str | None:
    proc = subprocess.run(
        ["git", "patch-id", "--stable"],
        input=mbox_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    parts = proc.stdout.splitlines()[0].split()
    return parts[0].strip() if parts else None


def msgid_candidates(msgid: str, item: dict[str, Any]) -> list[str]:
    out = [normalize_msgid(msgid)]
    url = str(item.get("url", ""))
    for alt in (extract_msgid_from_url(url) if url else None, extract_msgid_from_text(url)):
        if alt:
            norm = normalize_msgid(alt)
            if norm not in out:
                out.append(norm)
    return out


def filter_unmerged_entries(entries: list[tuple[str, dict[str, Any]]], config: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    strict = bool(config.get("merge_check", {}).get("strict", True))
    repo_info = ensure_merge_repo(config)
    if not repo_info:
        return entries
    repo, branch_ref, head = repo_info

    use_patch_id = bool(config.get("merge_check", {}).get("use_patch_id_fallback", False))
    branch_patch_ids: set[str] = set()
    if use_patch_id:
        try:
            branch_patch_ids = load_branch_patch_ids(config, repo, branch_ref, head)
        except Exception as exc:
            if strict:
                raise RuntimeError(f"merge_check failed: {exc}")
            print(f"[warn] merge_check disabled for this run: {exc}", file=sys.stderr)
            return entries
    try:
        commit_link_msgids = load_commit_link_msgids(config, repo, branch_ref, head)
    except Exception as exc:
        if strict:
            raise RuntimeError(f"failed to index qcom-next commit links: {exc}")
        print(f"[warn] failed to index qcom-next commit links: {exc}", file=sys.stderr)
        commit_link_msgids = set()

    b4_path = ""
    if use_patch_id:
        b4_path = shutil.which("b4") or "/usr2/naala/bin/b4"
        if not Path(b4_path).exists():
            if strict:
                raise RuntimeError("b4 not found; cannot evaluate merge_check patch-ids")
            print("[warn] b4 not found; cannot evaluate merge_check patch-ids, showing all entries", file=sys.stderr)
            return entries

    cache_dir = expand_path(str(config["general"]["cache_dir"]))
    status_file = cache_dir / "merge-check" / "status.json"
    status_cache = load_json_file(status_file, default={})
    cache_entries = status_cache.get("entries", {}) if isinstance(status_cache, dict) else {}
    if not isinstance(cache_entries, dict):
        cache_entries = {}

    # -----------------------------------------------------------------
    # Pass 1: determine merged status for every entry
    # -----------------------------------------------------------------
    # merged_decision maps msgid -> bool
    # series_merged_versions maps series_key -> highest version merged in qcom-next
    merged_decision: dict[str, bool] = {}
    series_merged_versions: dict[str, int] = {}
    changed = False

    for msgid, item in entries:
        rec = cache_entries.get(msgid, {})
        merged: bool | None = None

        if rec.get("branch_head") == head and isinstance(rec.get("merged"), bool):
            merged = bool(rec["merged"])
        elif isinstance(rec.get("patch_id"), str) and rec.get("patch_id"):
            merged = rec["patch_id"] in branch_patch_ids
            rec["merged"] = merged
            rec["branch_head"] = head
            rec["checked_at"] = datetime.now(timezone.utc).isoformat()
            changed = True
        else:
            found_msgid = False
            for cand in msgid_candidates(msgid, item):
                if cand in commit_link_msgids:
                    found_msgid = True
                    break
            if found_msgid:
                merged = True
                rec["merged"] = True
                rec["reason"] = "commit-link-msgid"
                rec["branch_head"] = head
                rec["checked_at"] = datetime.now(timezone.utc).isoformat()
                changed = True
            else:
                if use_patch_id:
                    mbox = fetch_single_message_mbox(msgid, b4_path)
                    if mbox:
                        patch_id = compute_patch_id(mbox)
                        if patch_id:
                            merged = patch_id in branch_patch_ids
                            rec["patch_id"] = patch_id
                            rec["reason"] = "patch-id"
                            rec["merged"] = merged
                            rec["branch_head"] = head
                            rec["checked_at"] = datetime.now(timezone.utc).isoformat()
                            changed = True
                if merged is None:
                    merged = False
                    rec["merged"] = False
                    rec["reason"] = "link-no-match"
                    rec["branch_head"] = head
                    rec["checked_at"] = datetime.now(timezone.utc).isoformat()
                    changed = True

        cache_entries[msgid] = rec
        merged_decision[msgid] = bool(merged)

        # Track highest version that is confirmed merged, per series
        if merged:
            skey = str(item.get("series_key", ""))
            ver = int(item.get("patch_version", 0))
            if skey and ver > 0:
                prev_max = series_merged_versions.get(skey, 0)
                if ver > prev_max:
                    series_merged_versions[skey] = ver

    # -----------------------------------------------------------------
    # Pass 2: build filtered list; annotate version-upgrade entries
    # -----------------------------------------------------------------
    filtered: list[tuple[str, dict[str, Any]]] = []
    for msgid, item in entries:
        is_merged = merged_decision.get(msgid, False)
        if is_merged:
            # Already in qcom-next — skip
            continue

        skey = str(item.get("series_key", ""))
        ver = int(item.get("patch_version", 0))

        if skey and ver > 0 and skey in series_merged_versions:
            merged_ver = series_merged_versions[skey]
            if ver > merged_ver:
                # Newer version on LKML — always show, annotate clearly
                item["newer_than_merged"] = True
                item["merged_version"] = merged_ver
            elif ver <= merged_ver:
                # Older or same version already merged — hide
                continue

        filtered.append((msgid, item))

    if changed:
        save_json_file(
            status_file,
            {
                "branch_ref": branch_ref,
                "branch_head": head,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "entries": cache_entries,
            },
        )
    return filtered


def _list_with_fzf(entries: list[tuple[str, dict[str, Any]]]) -> str | None:
    if shutil.which("fzf") is None or not is_tty():
        return None

    lines = []
    for i, (msgid, item) in enumerate(entries, start=1):
        line = (
            f"{i}\t{item.get('source', '')}\t{item.get('subsystem', 'default')}\t"
            f"{item.get('label', '')}\t{item.get('date', '')}\t{item.get('title', '')}\t{msgid}"
        )
        lines.append(line)

    try:
        proc = subprocess.run(
            ["fzf", "--ansi", "--prompt", "patch> ", "--delimiter", "\t", "--with-nth", "1,2,3,4,5,6"],
            input="\n".join(lines),
            text=True,
            capture_output=True,
            check=False,
        )
    except Exception:
        return None

    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    selected = proc.stdout.strip().split("\t")
    if len(selected) < 7:
        return None
    return selected[-1]


def _list_with_prompt(entries: list[tuple[str, dict[str, Any]]]) -> str | None:
    if not is_tty():
        return None
    try:
        raw = input("Select patch index to show (Enter to skip): ").strip()
    except EOFError:
        return None
    if not raw:
        return None
    if not raw.isdigit():
        return None
    idx = int(raw)
    if idx < 1 or idx > len(entries):
        return None
    return entries[idx - 1][0]


def show_patch(msgid: str, item: dict[str, Any]) -> None:
    print(f"msgid:   {msgid}")
    print(f"title:   {item.get('title', '')}")
    print(f"date:    {item.get('date', '')}")
    print(f"source:  {item.get('source', '')}")
    print(f"subsys:  {item.get('subsystem', 'default')}")
    print(f"label:   {item.get('label', '')}")
    print(f"seen:    {item.get('seen', False)}")
    print(f"url:     {item.get('url', '')}")
    print(f"thread:  {lore_thread_url(msgid)}")
    ver = item.get("patch_version")
    if ver:
        total_p = item.get("_series_parts_total", 0)
        series_str = f" ({total_p} patches)" if total_p else ""
        print(f"version: v{ver}{series_str}")
    if item.get("series_key"):
        print(f"series:  {item['series_key']}")
    if item.get("newer_than_merged"):
        merged_v = item["merged_version"]
        this_v = item.get("patch_version")
        print(f"upgrade: v{merged_v} is in qcom-next; this is v{this_v} (newer by {this_v - merged_v} version(s))")


def cmd_list(args: argparse.Namespace, config: dict[str, Any], state: dict[str, dict[str, Any]]) -> int:
    entries = sorted_entries(state, subsystem=args.subsystem)
    if not args.all:
        try:
            entries = filter_unmerged_entries(entries, config)
        except RuntimeError as exc:
            print(f"merge-check error: {exc}", file=sys.stderr)
            print("hint: use 'uptrack list --all' to bypass merge-check temporarily", file=sys.stderr)
            return 2
    entries = collapse_to_versions(entries)
    save_session_index(config, entries)
    color = bool(config["general"].get("color", True))
    if args.interactive:
        print_list(entries, color)
    else:
        output_with_pager(format_list(entries, color))
        return 0

    selected = _list_with_fzf(entries)
    if selected is None:
        selected = _list_with_prompt(entries)
    if selected and selected in state:
        print()
        show_patch(selected, state[selected])
    return 0


def cmd_show(args: argparse.Namespace, config: dict[str, Any], state: dict[str, dict[str, Any]]) -> int:
    msgid = resolve_id(args.id, state, subsystem=args.subsystem, config=config)
    if not msgid:
        print(f"Patch not found: {args.id}", file=sys.stderr)
        return 2
    show_patch(msgid, state[msgid])
    return 0


def cmd_am(args: argparse.Namespace, config: dict[str, Any], state: dict[str, dict[str, Any]]) -> int:
    msgid = resolve_id(args.id, state, subsystem=args.subsystem, config=config)
    if not msgid:
        print(f"Patch not found: {args.id}", file=sys.stderr)
        return 2

    b4_path = shutil.which("b4") or "/usr2/naala/bin/b4"
    if not Path(b4_path).exists():
        print("b4 not found in PATH", file=sys.stderr)
        return 2

    am_opts = config.get("b4", {}).get("am_opts", "--outdir /tmp/uptrack-patches")
    cmd = [b4_path, "am", msgid] + am_opts.split()
    print("Running:", " ".join(cmd))
    return subprocess.run(cmd, check=False).returncode


def _decode_message_text(msg: mailbox.mboxMessage) -> str:
    if msg.is_multipart():
        parts: list[str] = []
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            if part.get_filename():
                continue
            ctype = part.get_content_type()
            if ctype != "text/plain":
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            parts.append(payload.decode(charset, errors="replace"))
        return "\n".join(parts).strip()
    payload = msg.get_payload(decode=True)
    if payload is None:
        raw = msg.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = msg.get_content_charset() or "utf-8"
    return payload.decode(charset, errors="replace").strip()


def _render_lore_like_thread(mbox_text: str) -> str:
    with tempfile.NamedTemporaryFile("w+", encoding="utf-8", delete=False) as tf:
        tf.write(mbox_text)
        tmp_path = tf.name

    out_lines: list[str] = []
    try:
        mbox = mailbox.mbox(tmp_path)
        messages = list(mbox)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    for idx, msg in enumerate(messages, start=1):
        if idx > 1:
            out_lines.append("\n" + ("-" * 78) + "\n")
        out_lines.append(f"Message {idx}/{len(messages)}")
        out_lines.append(f"From: {msg.get('From', '')}")
        out_lines.append(f"To: {msg.get('To', '')}")
        cc = msg.get("Cc", "")
        if cc:
            out_lines.append(f"Cc: {cc}")
        out_lines.append(f"Subject: {msg.get('Subject', '')}")
        out_lines.append(f"Date: {msg.get('Date', '')}")
        out_lines.append(f"Message-Id: {msg.get('Message-Id', msg.get('Message-ID', ''))}")
        out_lines.append("")
        body = _decode_message_text(msg)
        out_lines.append(body if body else "[no text/plain body]")
    return "\n".join(out_lines).rstrip() + "\n"


def _find_cover_letter(msgid: str, state: dict[str, dict[str, Any]]) -> str:
    """
    Given any patch msgid, return the cover-letter msgid of the same
    series+version if one exists in state, otherwise return msgid unchanged.
    The cover letter is the entry with patch_part == 0 for the same
    (series_key, patch_version).
    """
    item = state.get(msgid, {})
    skey = item.get("series_key", "")
    ver  = item.get("patch_version", 0)
    part = item.get("patch_part", 0)
    if not skey or ver == 0 or part == 0:
        return msgid   # already a cover letter or no series info
    for mid, entry in state.items():
        if (entry.get("series_key") == skey
                and entry.get("patch_version") == ver
                and entry.get("patch_part") == 0):
            return mid
    return msgid   # no cover letter found, use original


def cmd_open(args: argparse.Namespace, config: dict[str, Any], state: dict[str, dict[str, Any]]) -> int:
    target = args.id_or_link
    msgid = resolve_any_target(target, state, subsystem=args.subsystem, config=config)
    if not msgid:
        print(f"Could not resolve patch target: {target}", file=sys.stderr)
        return 2

    b4_path = shutil.which("b4") or "/usr2/naala/bin/b4"
    if not Path(b4_path).exists():
        print("b4 not found in PATH", file=sys.stderr)
        return 2

    # Prefer the cover letter of the series so b4 fetches the full thread
    msgid = _find_cover_letter(msgid, state)

    candidates: list[str] = [msgid]
    item = state.get(msgid, {})
    item_url = str(item.get("url", ""))
    for alt in (
        extract_msgid_from_url(item_url) if item_url else None,
        extract_msgid_from_url(target),
        extract_msgid_from_text(target),
    ):
        if alt:
            alt_norm = normalize_msgid(alt)
            if alt_norm not in candidates:
                candidates.append(alt_norm)

    proc = None
    for candidate in candidates:
        b4_cmd = [b4_path, "mbox", candidate, "-o", "-"]
        proc = subprocess.run(b4_cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            msgid = candidate
            break
    assert proc is not None
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if err:
            print(err, file=sys.stderr)
        return proc.returncode

    rendered = _render_lore_like_thread(proc.stdout or "")
    if is_tty() and shutil.which("less"):
        env = os.environ.copy()
        env.setdefault("LESS", "FRX")
        return subprocess.run(["less", "-R"], input=rendered, text=True, env=env, check=False).returncode
    print(rendered, end="")
    return 0


def cmd_watch(args: argparse.Namespace, config: dict[str, Any], state: dict[str, dict[str, Any]]) -> int:
    interval = args.interval
    state_path = expand_path(config["general"]["state_file"])
    print(f"Watching for new patches every {interval}s. Ctrl-C to stop.")

    while True:
        before = len(state)
        lore_items = fetch_lore_items(config)
        pw_items = fetch_patchwork_items(config)
        added, _updated = merge_items(state, lore_items + pw_items)

        if added > 0:
            print(f"[{datetime.now().isoformat(timespec='seconds')}] new patches: {added}")
            maybe_notify(config, "uptrack", f"{added} new patch(es)")
        else:
            print(f"[{datetime.now().isoformat(timespec='seconds')}] no new patches (total={len(state)})")

        if len(state) != before:
            save_state(state_path, state)

        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            print("\nStopped.")
            return 0


def cmd_projects(args: argparse.Namespace, config: dict[str, Any], state: dict[str, dict[str, Any]]) -> int:
    pw_cfg = config["sources"]["patchwork"]
    base = pw_cfg.get("base_url", "https://patchwork.kernel.org/api").rstrip("/")

    if args.config_only:
        for p in pw_cfg.get("projects", []):
            print(f"{p.get('id')}\t{p.get('name', '')}\t{p.get('subsystem', '')}")
        return 0

    try:
        data = http_get_json(f"{base}/projects/?page=1")
    except Exception as exc:
        print(f"Failed to fetch projects from patchwork API: {exc}", file=sys.stderr)
        return 2

    rows = _iter_patchwork_results(data)
    if not rows:
        print("No projects returned by API.")
        return 0

    for p in rows:
        pid = p.get("id")
        name = p.get("name", "")
        link = p.get("link_name", "")
        print(f"{pid}\t{name}\t{link}")
    return 0


def cmd_mark(args: argparse.Namespace, config: dict[str, Any], state: dict[str, dict[str, Any]]) -> int:
    msgid = resolve_id(args.id, state, subsystem=args.subsystem, config=config)
    if not msgid:
        print(f"Patch not found: {args.id}", file=sys.stderr)
        return 2

    entry = state[msgid]
    if args.status == "seen":
        entry["seen"] = True
        entry["label"] = "seen"
    elif args.status == "ignored":
        entry["seen"] = True
        entry["label"] = "ignored"

    save_state(expand_path(config["general"]["state_file"]), state)
    print(f"Marked {msgid} as {entry['label']}")
    return 0


# ---------------------------------------------------------------------------
# LLM-based display-dependency classifier
# ---------------------------------------------------------------------------

def _load_llm_config(config: dict[str, Any]) -> dict[str, Any]:
    """Return the [llm] section with defaults filled in."""
    llm = dict(config.get("llm", {}))
    llm.setdefault("enabled", False)
    llm.setdefault("api_base", "https://api.openai.com/v1")
    llm.setdefault("api_key_env", "OPENAI_API_KEY")
    llm.setdefault("model", "gpt-4o-mini")
    llm.setdefault("temperature", 0.0)
    llm.setdefault("max_tokens", 5)
    llm.setdefault("timeout_sec", 30)
    return llm


def _llm_classify_one(title: str, subsystem: str, llm: dict[str, Any]) -> bool:
    """Call the LLM and return True if the patch is a display dependency."""
    prompt = DISPLAY_DEP_PROMPT_TEMPLATE.format(title=title, subsystem=subsystem)
    api_key = os.environ.get(str(llm["api_key_env"]), "")
    api_base = str(llm["api_base"]).rstrip("/")
    model = str(llm["model"])
    timeout = int(llm["timeout_sec"])

    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": float(llm["temperature"]),
        "max_tokens": int(llm["max_tokens"]),
    }).encode()

    parsed = urlparse(api_base)
    host = parsed.netloc or parsed.path
    path = (parsed.path.rstrip("/") if parsed.netloc else "") + "/chat/completions"
    use_https = parsed.scheme != "http"

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "uptrack/1.0",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    ConnCls = http.client.HTTPSConnection if use_https else http.client.HTTPConnection
    conn = ConnCls(host, timeout=timeout)
    try:
        conn.request("POST", path, body=payload, headers=headers)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()

    if resp.status not in (200, 201):
        raise RuntimeError(f"LLM API returned HTTP {resp.status}: {body[:200]}")

    data = json.loads(body)
    answer = (
        data.get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
        .strip()
        .upper()
    )
    return answer.startswith("YES")


def load_dep_cache(config: dict[str, Any]) -> dict[str, Any]:
    cache_dir = expand_path(str(config["general"]["cache_dir"]))
    cache_file = cache_dir / "llm-dep-cache.json"
    return load_json_file(cache_file, default={})


def save_dep_cache(config: dict[str, Any], cache: dict[str, Any]) -> None:
    cache_dir = expand_path(str(config["general"]["cache_dir"]))
    cache_file = cache_dir / "llm-dep-cache.json"
    save_json_file(cache_file, cache)


def _heuristic_is_display_dep(title: str, subsystem: str) -> bool | None:
    """
    Fast path: return True/False without calling the LLM when the answer is
    obvious from the subsystem tag alone.  Return None when uncertain.
    """
    sub = subsystem.lower()
    # definitely a display subsystem already tracked under "display"
    if sub in ("display",):
        return False   # not a "dependency" — it IS display
    # known display dep subsystems → definitely YES
    for dep in DISPLAY_DEP_SUBSYSTEMS:
        if dep in sub:
            return True
    return None   # uncertain — ask the LLM


def classify_display_dependencies(
    entries: list[tuple[str, dict[str, Any]]],
    config: dict[str, Any],
    *,
    verbose: bool = False,
) -> list[tuple[str, dict[str, Any]]]:
    """
    Given a list of (msgid, item) entries, return only those that are either:
      - directly in the "display" subsystem, OR
      - classified by heuristic/LLM as a display dependency.

    Items are tagged with ``dep_display=True`` when they pass the LLM check.
    """
    llm = _load_llm_config(config)
    llm_enabled = bool(llm.get("enabled", False))

    dep_cache = load_dep_cache(config)
    cache_changed = False
    result: list[tuple[str, dict[str, Any]]] = []

    for msgid, item in entries:
        subsystem = str(item.get("subsystem", "default"))

        # Always include direct display patches
        if subsystem == "display":
            result.append((msgid, item))
            continue

        # Fast heuristic path
        heuristic = _heuristic_is_display_dep(item.get("title", ""), subsystem)
        if heuristic is True:
            item["dep_display"] = True
            result.append((msgid, item))
            continue
        if heuristic is False:
            # skip: same as display, already listed above
            continue

        # LLM gate
        if not llm_enabled:
            continue

        # Check cache first
        cached = dep_cache.get(msgid)
        if isinstance(cached, dict) and "is_dep" in cached:
            if cached["is_dep"]:
                item["dep_display"] = True
                result.append((msgid, item))
            continue

        # Call LLM
        title = str(item.get("title", ""))
        try:
            is_dep = _llm_classify_one(title, subsystem, llm)
        except Exception as exc:
            if verbose:
                print(f"[warn] LLM classify failed for {msgid}: {exc}", file=sys.stderr)
            continue

        dep_cache[msgid] = {
            "is_dep": is_dep,
            "title": title,
            "subsystem": subsystem,
            "classified_at": datetime.now(timezone.utc).isoformat(),
        }
        cache_changed = True

        if is_dep:
            item["dep_display"] = True
            result.append((msgid, item))

    if cache_changed:
        save_dep_cache(config, dep_cache)

    return result


# ---------------------------------------------------------------------------
# `ls` command — display-centric smart list
# ---------------------------------------------------------------------------

def cmd_ls(args: argparse.Namespace, config: dict[str, Any], state: dict[str, dict[str, Any]]) -> int:
    """
    List display patches + their dependencies that are on LKML/lore but NOT
    yet in the configured downstream branch (qcom-next by default).

    Equivalent to: uptrack list --subsystem display  PLUS any patches that the
    LLM/heuristic identifies as display dependencies (clk, phy, power, …).
    """
    # Gather all entries (no subsystem pre-filter — we want dep patches too)
    all_entries = sorted_entries(state, subsystem=None)

    # Filter out already-merged entries (the merge-check gate)
    if not args.all:
        try:
            all_entries = filter_unmerged_entries(all_entries, config)
        except RuntimeError as exc:
            print(f"merge-check error: {exc}", file=sys.stderr)
            print("hint: use 'uptrack ls --all' to bypass merge-check temporarily", file=sys.stderr)
            return 2

    # Keep display patches + LLM/heuristic-identified dependencies
    entries = classify_display_dependencies(all_entries, config, verbose=True)
    entries = collapse_to_versions(entries)
    save_session_index(config, entries)

    color = bool(config["general"].get("color", True))

    if args.interactive:
        print_list(entries, color)
    else:
        # Annotate dep patches visually before formatting
        output_with_pager(_format_ls(entries, color))
        return 0

    selected = _list_with_fzf(entries)
    if selected is None:
        selected = _list_with_prompt(entries)
    if selected and selected in state:
        print()
        show_patch(selected, state[selected])
    return 0


def _format_ls(entries: list[tuple[str, dict[str, Any]]], color: bool) -> str:
    """
    Like format_list but adds a [dep] marker for non-display dependency patches
    and groups output: display patches first, then dependencies.
    """
    if not entries:
        return "No display patches in state. Run: uptrack fetch\n"

    display_entries = [(m, i) for m, i in entries if str(i.get("subsystem", "")) == "display"]
    dep_entries = [(m, i) for m, i in entries if str(i.get("subsystem", "")) != "display"]

    lines: list[str] = []

    if display_entries:
        hdr = colorize("── Display patches ──────────────────────────────────", Colors.BOLD, color)
        lines.append(hdr)
        for i, (msgid, item) in enumerate(display_entries, start=1):
            lines.extend(_ls_row(i, msgid, item, color, dep=False))

    if dep_entries:
        lines.append("")
        hdr = colorize("── Display dependencies (LLM/heuristic) ─────────────", Colors.CYAN, color)
        lines.append(hdr)
        for i, (msgid, item) in enumerate(dep_entries, start=len(display_entries) + 1):
            lines.extend(_ls_row(i, msgid, item, color, dep=True))

    return "\n".join(lines) + "\n"


def _ls_row(idx: int, msgid: str, item: dict[str, Any], color: bool, dep: bool) -> list[str]:
    label = item.get("label", "new")
    seen = item.get("seen", False)
    source = item.get("source", "?")
    subsystem = item.get("subsystem", "default")
    marker = " " if seen else "*"

    if label == "ignored":
        label_str = colorize(label, Colors.RED, color)
    elif label == "new":
        label_str = colorize(label, Colors.GREEN, color)
    else:
        label_str = colorize(label, Colors.YELLOW, color)

    idx_str = colorize(f"{idx:3d}", Colors.CYAN, color)
    src_str = colorize(source, Colors.MAGENTA, color)
    sub_str = colorize(subsystem, Colors.YELLOW if dep else Colors.BLUE, color)
    dep_tag = colorize("[dep]", Colors.CYAN, color) + " " if dep else ""
    vtag = _version_tag(item, color)

    row1 = f"{idx_str} {marker} [{src_str}] [{sub_str}] [{label_str}] {dep_tag}{vtag}{item.get('date', '')} {item.get('title', '')}"
    row2 = f"      {msgid}"
    return [row1, row2]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="uptrack: generic upstream patch tracker")
    p.add_argument("--config", default=DEFAULT_CONFIG, help="Path to config.toml")
    p.add_argument(
        "--subsystem",
        default=None,
        help="Filter to a subsystem tag (from feed/project 'subsystem' in config)",
    )

    sp = p.add_subparsers(dest="cmd", required=True)

    sp.add_parser("fetch", help="Fetch lore + patchwork and update state")
    p_list = sp.add_parser("list", help="Patch list (paged via less by default)")
    p_list.add_argument(
        "--interactive",
        action="store_true",
        help="Enable interactive selection (fzf/numbered prompt)",
    )
    p_list.add_argument(
        "--all",
        action="store_true",
        help="Include entries already merged in configured downstream branch",
    )

    p_show = sp.add_parser("show", help="Show patch details")
    p_show.add_argument("id", help="msgid, list index, or unique substring")

    p_am = sp.add_parser("am", help="Run b4 am for a patch")
    p_am.add_argument("id", help="msgid, list index, or unique substring")

    p_open = sp.add_parser("open", help="Open full patch thread content (series + cover letter)")
    p_open.add_argument("id_or_link", help="list index, msgid, unique substring, or lore URL")

    p_watch = sp.add_parser("watch", help="Fetch loop with notifications")
    p_watch.add_argument("--interval", type=int, default=300, help="Polling interval in seconds")

    p_projects = sp.add_parser("projects", help="List patchwork project IDs")
    p_projects.add_argument("--config-only", action="store_true", help="Only print projects from config")

    p_mark = sp.add_parser("mark", help="Mark patch state")
    p_mark.add_argument("id", help="msgid, list index, or unique substring")
    p_mark.add_argument("status", choices=["seen", "ignored"])

    p_ls = sp.add_parser(
        "ls",
        help=(
            "List display patches + display dependencies not yet in qcom-next. "
            "Uses LLM to identify dependency patches (clk, phy, power, etc.)."
        ),
    )
    p_ls.add_argument(
        "--interactive",
        action="store_true",
        help="Enable interactive selection (fzf/numbered prompt)",
    )
    p_ls.add_argument(
        "--all",
        action="store_true",
        help="Include entries already merged in configured downstream branch",
    )
    p_ls.add_argument(
        "--no-llm",
        action="store_true",
        dest="no_llm",
        help="Disable LLM classification for this run (heuristics only)",
    )

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    config = load_config(Path(args.config))
    state_path = expand_path(config["general"]["state_file"])
    state = load_state(state_path)

    # Allow --no-llm flag on the ls command to disable LLM for this run
    if getattr(args, "no_llm", False):
        config.setdefault("llm", {})["enabled"] = False

    handlers = {
        "fetch": cmd_fetch,
        "list": cmd_list,
        "ls": cmd_ls,
        "show": cmd_show,
        "am": cmd_am,
        "open": cmd_open,
        "watch": cmd_watch,
        "projects": cmd_projects,
        "mark": cmd_mark,
    }
    return handlers[args.cmd](args, config, state)


if __name__ == "__main__":
    raise SystemExit(main())
