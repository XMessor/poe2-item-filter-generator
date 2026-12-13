"""Generate config/band_rules_gems.csv from the agreed gem rule (user, 2026-11-14).

WHAT: Uncut Skill/Spirit gems: one row per (gem type, gem level, AreaLevel window); Uncut Support
      gems: one row per level; one row per Lineage support gem. One column per band, cells in
      the agreed ASCII notation (3, 2, 0, 4, H, -).
WHY:  The rule is mechanical; generating the table avoids transcription errors.
HOW:  Skill/Spirit (user 2026-12-13, play-test: L2 hidden at area 4; replaces the band-wide
      rules of 2026-11-15 and the same morning): by drop level, at every area level the best
      level dropping there and everything above shows 3, the second best 2, lower ones hidden.
      Each level gets rows with its own AreaLevel window (area_min / area_max columns); a band
      cell is "-" only where the window lies outside the band - another row of the same level
      covers that band. Drop levels: RePoE/poe2db drop_level of "Uncut Skill Gem (Level N)",
      overridden by the user's gem table (SKILL_DROP_OVERRIDES) where they disagree.
      Support (user 2026-12-12): every level from the band's lowest visible one up (3), from
      SUPPORT_RANGES; from band min >= support_low_from shown levels drop to 0 (size 20).
      Lineage supports: level 4 in every band, by exact name from RePoE (possessive-named support
      gems, [DNT] placeholders excluded; non-ASCII names become an ASCII "contains" prefix).
      --dry-run prints only.
"""
import argparse
import csv
import io
import json
import re
import sys
import tomllib

from build_league_rules import ascii_match, load_names

LINEAGE_CLASS = "Support Skill Gem"      # RePoE class id
LINEAGE_PATTERN = r"\w's "               # possessive name, e.g. "Atziri's Allure"
SKILL_LEVEL_PATTERN = re.compile(r"^Uncut Skill Gem \(Level (\d+)\)$")
SKILL_LEVELS = range(1, 21)
SPIRIT_LEVELS = range(4, 21)
# The user's gem table (2026-11-14): 58-74 -> L17, 75+ -> L18, 79+ -> L19, 82+ -> L20. RePoE gives
# 59 for L14 and 62 for every level from 15, so from L14 the table wins.
SKILL_DROP_OVERRIDES = {14: 58, 15: 58, 16: 58, 17: 58, 18: 75, 19: 79, 20: 82}
# Uncut Support Gem (user 2026-12-12, replaces "only the best level"): (from level, to level,
# lowest visible gem level). A band takes the range covering most of it; every level from the
# lowest visible one up shows (3), even above the drop level, so an inventory drop never vanishes.
SUPPORT_RANGES = [(1, 15, 1), (16, 35, 2), (36, 50, 3), (51, 60, 4), (61, 999, 5)]


# ----------------------------------------------------------------------------------------------
# Skill / Spirit gems: AreaLevel windows by drop level
# ----------------------------------------------------------------------------------------------
def skill_drop_levels(repoe_path):
    """{gem level: area level it starts dropping at}, data first, then the user's table."""
    try:
        with open(repoe_path, encoding="utf-8") as handle:
            items = json.load(handle)
        drops = {}
        for item_id, item in items.items():
            match = SKILL_LEVEL_PATTERN.match(item.get("name") or "")
            if match and "Quest" not in item_id and item.get("drop_level"):
                level = int(match.group(1))
                drops[level] = min(drops.get(level, 999), int(item["drop_level"]))
        drops.update(SKILL_DROP_OVERRIDES)
        missing = [level for level in SKILL_LEVELS if level not in drops]
        if missing:
            raise ValueError(f"no drop level for skill gem levels {missing}")
        return drops
    except Exception as error:
        print(f"\033[91mSkill drop levels failed: {error}\033[0m")
        raise


def skill_cell(level, area, drops):
    """3 = best dropping level or above, 2 = second best, H = lower."""
    try:
        best = max(gem for gem, drop in drops.items() if drop <= area)
        if level >= best:
            return "3"
        return "2" if level == best - 1 else "H"
    except Exception as error:
        print(f"\033[91mSkill cell failed (L{level}, area {area}): {error}\033[0m")
        raise


def area_windows(level, drops, low, high):
    """[(from area, to area, cell)]: runs of equal cells over the area levels low..high."""
    try:
        windows = []
        for area in range(low, high + 1):
            cell = skill_cell(level, area, drops)
            if windows and windows[-1][2] == cell:
                windows[-1] = (windows[-1][0], area, cell)
            else:
                windows.append((area, area, cell))
        return windows
    except Exception as error:
        print(f"\033[91mArea windows failed (L{level}): {error}\033[0m")
        raise


def window_rows(name, levels, drops, bands):
    """One row per (level, window); '-' in bands the window does not touch."""
    try:
        low, high = bands[0]["min"], bands[-1]["max"]
        rows = []
        for level in levels:
            for start, end, cell in area_windows(level, drops, low, high):
                cells = [cell if start <= band["max"] and end >= band["min"] else "-" for band in bands]
                rows.append([name, "contains", "15", str(level),
                             "" if start == low else str(start), "" if end == high else str(end)]
                            + cells + [""])
        return rows
    except Exception as error:
        print(f"\033[91mWindow rows failed ({name}): {error}\033[0m")
        raise


# ----------------------------------------------------------------------------------------------
# Support gems: a floor per band
# ----------------------------------------------------------------------------------------------
def range_overlap(entry, band):
    """Number of levels a (from, to, floor) range shares with a band."""
    try:
        low, high, _ = entry
        return max(0, min(high, band["max"]) - max(low, band["min"]) + 1)
    except Exception as error:
        print(f"\033[91mRange overlap failed ({entry}, {band}): {error}\033[0m")
        raise


def support_floor(band):
    """Lowest visible support level of a band: the range covering most of the band."""
    try:
        best = max(SUPPORT_RANGES, key=lambda entry: range_overlap(entry, band))
        if range_overlap(best, band) == 0:
            raise ValueError(f"no support range covers band {band}")
        return best[2]
    except Exception as error:
        print(f"\033[91mSupport floor failed ({band}): {error}\033[0m")
        raise


def support_rows(bands, support_low_from):
    """One row per Uncut Support Gem level."""
    try:
        rows = []
        for level in range(1, 6):
            cells = []
            for band in bands:
                shown = "0" if band["min"] >= support_low_from else "3"
                cells.append(shown if level >= support_floor(band) else "H")
            rows.append(["Uncut Support Gem", "contains", "15", str(level), "", ""] + cells + [""])
        return rows
    except Exception as error:
        print(f"\033[91mSupport rows failed: {error}\033[0m")
        raise


def lineage_rows(repoe_path, structure_path, bands):
    """One level-4 row per Lineage support gem, sorted by name."""
    try:
        by_class = load_names(repoe_path, structure_path)
        names = by_class.get(LINEAGE_CLASS, {})
        all_names = set().union(*by_class.values())   # BaseType match spans every class
        rows = []
        for name in sorted(n for n in names if re.search(LINEAGE_PATTERN, n)):
            match_name, match = ascii_match(name, all_names)
            rows.append([match_name, match, "16", "", "", ""] + ["4"] * len(bands) + ["lineage support"])
        return rows
    except Exception as error:
        print(f"\033[91mLineage rows failed: {error}\033[0m")
        raise


def build_rows(bands, args):
    try:
        drops = skill_drop_levels(args.repoe_base_items)
        return (window_rows("Uncut Skill Gem", SKILL_LEVELS, drops, bands)
                + window_rows("Uncut Spirit Gem", SPIRIT_LEVELS, drops, bands)
                + support_rows(bands, args.support_low_from)
                + lineage_rows(args.repoe_base_items, args.structure, bands))
    except Exception as error:
        print(f"\033[91mRow build failed: {error}\033[0m")
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repoe_base_items")
    parser.add_argument("structure")
    parser.add_argument("output_csv")
    parser.add_argument("--support-low-from", type=int, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        with open(args.structure, "rb") as handle:
            bands = tomllib.load(handle)["output"]["bands"]
        header = (["name", "match", "family", "gem_level", "area_min", "area_max"]
                  + [f"{b['min']}-{b['max']}" for b in bands] + ["note"])
        rows = build_rows(bands, args)
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
        text = buffer.getvalue()
        if any(ord(ch) > 127 for ch in text):
            print("\033[91mNon-ASCII character in output.\033[0m")
            sys.exit(1)
        if args.dry_run:
            print(text)
            print(f"\033[92mDry run OK ({len(rows)} rows), nothing written.\033[0m")
            return
        with open(args.output_csv, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        print(f"\033[92mWritten: {args.output_csv} ({len(rows)} rows)\033[0m")
    except SystemExit:
        raise
    except Exception:
        sys.exit(1)


if __name__ == "__main__":
    main()
