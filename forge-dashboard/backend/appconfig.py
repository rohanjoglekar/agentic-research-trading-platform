"""Forge dashboard backend — path configuration.

All data paths resolve relative to FORGE_ROOT (default: the repo root two
levels up from this file). Override any path with an env var for VPS deploys.

This file holds what the research modules read: the screen, the DCF, the
traders' state files. The paths and settings of the dashboard's other
subsystems are in appconfig_private.py, imported at the bottom; every adapter
keeps reading them as appconfig.<NAME>.
"""
from __future__ import annotations

import os
from pathlib import Path

# Repo root: forge-dashboard/backend/config.py -> forge/
FORGE_ROOT = Path(os.environ.get(
    "FORGE_ROOT",
    str(Path(__file__).resolve().parents[2]),
))

SOAI_ROOT = Path(os.environ.get("SOAI_ROOT", str(FORGE_ROOT / "stock-options-ai")))

# Stock Options AI data files
SCAN_PATH = SOAI_ROOT / "scan_results_grouped_latest.json"
OWNED_PATH = SOAI_ROOT / "owned_positions.json"
MY_OPTIONS_PATH = SOAI_ROOT / "my_options.json"
CC_ANALYSIS_PATH = SOAI_ROOT / "cc_analysis_latest.json"
OWNED_PUTS_PATH = SOAI_ROOT / "owned_puts_ai_latest.json"
TRADER_STATE_PATH = SOAI_ROOT / "trader_state.json"
TRADER_HISTORY_PATH = SOAI_ROOT / "trader_history.json"

# Alpha portfolio — the long-only "beat the S&P 500" paper trader. State + history
# are written by stock-options-ai/trading/alpha_runner.py.
ALPHA_STATE_PATH = Path(os.environ.get(
    "ALPHA_STATE_PATH", str(SOAI_ROOT / "data" / "alpha_state.json")))
ALPHA_HISTORY_PATH = Path(os.environ.get(
    "ALPHA_HISTORY_PATH", str(SOAI_ROOT / "data" / "alpha_history.jsonl")))
# The runner's per-position store (entry dates, take-profit trim watermarks);
# the same ALPHA_POSITIONS_PATH the runner reads, relative to stock-options-ai.
ALPHA_POSITIONS_PATH = SOAI_ROOT / os.environ.get("ALPHA_POSITIONS_PATH", "data/alpha_positions.json")

# Research universe (S&P 500 ∪ Nasdaq-100 stocks), built by backend/build_universe.py.
# rh_research loads stocks.json and falls back to its inline list.
UNIVERSE_STOCKS_PATH = Path(os.environ.get(
    "UNIVERSE_STOCKS_PATH",
    str(FORGE_ROOT / "forge-dashboard" / "data" / "universe" / "stocks.json")))
# One compact line per research build — composite + tier per symbol — so the screen
# can show score history / "what changed" (movers, new Buys) across rebuilds.
RH_SCREEN_HISTORY_PATH = Path(os.environ.get(
    "RH_SCREEN_HISTORY_PATH",
    str(FORGE_ROOT / "forge-dashboard" / "data" / "robinhood" / "research_history.jsonl")))

# Robinhood read-only snapshot (pulled via MCP; lives inside forge-dashboard/data)
# NOTE: FORGE_ROOT is the repo root, so the snapshot sits under forge-dashboard/.
RH_SNAPSHOT_PATH = Path(os.environ.get(
    "RH_SNAPSHOT_PATH",
    str(FORGE_ROOT / "forge-dashboard" / "data" / "robinhood" / "snapshot.json"),
))
# Robinhood analytics caches (price history, fundamentals) — used by rh_analytics
# (symbol detail / risk engine).
RH_PRICES_DIR = Path(os.environ.get(
    "RH_PRICES_DIR", str(RH_SNAPSHOT_PATH.parent / "prices")))
RH_FUNDAMENTALS_PATH = Path(os.environ.get(
    "RH_FUNDAMENTALS_PATH", str(RH_SNAPSHOT_PATH.parent / "fundamentals.json")))
# Quantitative research-screen output (rh_research; rebuilt lazily on a 12h TTL)
RH_RESEARCH_CACHE_PATH = Path(os.environ.get(
    "RH_RESEARCH_CACHE_PATH", str(RH_SNAPSHOT_PATH.parent / "research.json")))
# Weekly Claude read of every research name, written by
# stock-options-ai/jobs/ai_universe_read.py; ranked by adapters/rh_ai_reads.py.
RH_AI_READS_PATH = Path(os.environ.get(
    "RH_AI_READS_PATH", str(RH_SNAPSHOT_PATH.parent / "ai_reads.json")))

# Deep DCF — accepted investment-banking models written by the
# stock-options-ai/deep_dcf job (latest.json index, status.json, models/).
# The default must match deep_dcf.config.load()'s data_dir.
DEEP_DCF_DIR = Path(os.environ.get(
    "DEEP_DCF_DATA_DIR", str(RH_SNAPSHOT_PATH.parent.parent / "deep_dcf")))


# The other subsystems' paths and settings (not in the public copy of this file).
try:
    from appconfig_private import *  # noqa: E402,F401,F403
except ModuleNotFoundError as e:
    if e.name != "appconfig_private":
        raise
