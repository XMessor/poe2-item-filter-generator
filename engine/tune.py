"""One command for every filter setting: rule cells, rule rows, structure.toml values.

WHAT: Changes one setting, validates the whole config, rebuilds the 20 filters and prints which
      filter blocks changed. Rule changes go to overrides.csv, settings to structure.toml (or to
      the profile's copies with --profile).
WHY:  A settings change must never need code (user, 2026-12-15). The rule CSVs are rewritten by
      engine/rulegen, so a hand edit there is lost on the next regeneration; overrides.csv is
      applied on top of them and survives (engine.config.apply_overrides).
HOW:  python -m engine.tune <command> ...   (every write also accepts --dry-run and --profile)

        show SECTION [--where COL=VAL ...]
            effective rows of a rule section (overrides applied), in filter order
        rule SECTION --where COL=VAL ... (--set CELL [--bands B ...] | --cells C,C,...) [--column COL=VAL ...]
            change cells (and e.g. family/category) of the one row the key names
        rule SECTION --where COL=VAL ... --delete
            remove that row
        rule SECTION --add-after|--add-before "COL=VAL;COL=VAL" --where <new row key> (--set|--cells) ...
            insert a new row next to the anchor row; family/category/drop_level default to the anchor's
        unset SECTION --where COL=VAL ...
            drop the override rows of that key (back to the generated rule)
        set TABLE.KEY VALUE [--create]
            one structure.toml value, e.g. set categories.charm.border "155 155 155 255"

      Key columns (--where): name, match, item_class, rarity, gem_level, waystone_tier, area_min,
      area_max; a column left out means empty, as in the CSV. Cells: 0-5, b (beam), i (icon), H.
      Every write: backup to tmp/<date>_tune/, validate (restored on any error), build, block diff.
      --dry-run builds into a temporary folder and restores the changed file afterwards.

      Examples (charms, user 2026-12-15: normal 1, magic 2, rare 2b):
        python -m engine.tune rule flasks --where name=* match=class item_class=Charms rarity=rare --set 2b
        python -m engine.tune rule flasks --where name=* match=class item_class=Charms rarity=normal_magic --delete
        python -m engine.tune rule flasks --add-after "name=*;item_class=Charms;rarity=rare" \\
            --where name=* match=class item_class=Charms rarity=magic --set 2
"""
import argparse
import csv
import datetime
import io
import json
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

from engine.build import build_files, output_folder
from engine.catalog import excluded_bases, load_catalog, resolve_version
from engine.config import (OVERRIDE_KEY, apply_overrides, band_columns, parse_anchor, print_report, read_csv,
                           row_key, validate)
from engine.logsetup import get_logger
from engine.profile import STRUCTURE_FILE, load_config

LOGGER = get_logger("tune")
OVERRIDE_HEADER_START = ["section", "action", "anchor"]
HEADER_LINE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(#.*)?$")
ANY_HEADER = re.compile(r"^\s*\[")
SHOWN_BLOCKS = 6


# ----------------------------------------------------------------------------------------------
# Small parsers
# ----------------------------------------------------------------------------------------------
def parse_pairs(items, allowed=None):
    """{column: value} of 'COL=VAL' arguments; a column outside `allowed` is an error."""
    try:
        pairs = {}
        for item in items or []:
            column, sep, value = item.partition("=")
            if not sep:
                raise ValueError(f"{item!r}: expected COL=VAL")
            if allowed is not None and column not in allowed:
                raise ValueError(f"{column!r} is not a key column ({', '.join(allowed)})")
            pairs[column.strip()] = value.strip()
        return pairs
    except Exception:
        LOGGER.exception("parse_pairs failed: %r", items)
        raise


def toml_literal(raw):
    """A TOML value text for a command-line value: valid TOML as is, else a quoted string."""
    try:
        try:
            tomllib.loads(f"v = {raw}")
            return raw
        except tomllib.TOMLDecodeError:
            return json.dumps(raw)
    except Exception:
        LOGGER.exception("toml_literal failed: %r", raw)
        raise


# ----------------------------------------------------------------------------------------------
# overrides.csv
# WHAT: reading, writing and changing the override rows of one config layer.
# ----------------------------------------------------------------------------------------------
def override_header(structure, config_dir):
    """Header of overrides.csv: action columns, the key, then every column of the rule CSVs."""
    try:
        columns = OVERRIDE_HEADER_START + list(OVERRIDE_KEY)
        bands = [f"{band['min']}-{band['max']}" for band in structure["output"]["bands"]]
        for section in structure["output"]["sections"]:
            if section["source"].startswith("band_rules_"):
                header = read_csv(config_dir / section["source"])[0]
                columns += [c for c in header if c not in columns and c not in bands and c != "note"]
        return columns + [c for c in bands if c not in columns] + ["note"]
    except Exception:
        LOGGER.exception("override_header failed")
        raise


def read_overrides(path, structure, config_dir):
    """(header, [row dict]) of an overrides file; the header gains every column it lacks."""
    try:
        wanted = override_header(structure, config_dir)
        if not path.exists():
            return wanted, []
        header, rows, _findings = read_csv(path)
        header = wanted + [c for c in header if c not in wanted]
        return header, [row for _line, row in rows]
    except Exception:
        LOGGER.exception("read_overrides failed: %s", path)
        raise


def overrides_text(header, rows):
    """CSV text of the override rows (ASCII is checked by engine.config)."""
    try:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=header, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        writer.writerows({column: row.get(column) or "" for column in header} for row in rows)
        return buffer.getvalue()
    except Exception:
        LOGGER.exception("overrides_text failed")
        raise


def same_override(row, section, key, actions):
    """True if an override row targets `key` of `section` with one of `actions`."""
    try:
        action = (row.get("action") or "").strip() or "set"
        return (row.get("section") == section and action in actions
                and row_key({column: row.get(column, "") for column in OVERRIDE_KEY}) == key)
    except Exception:
        LOGGER.exception("same_override failed: %r", row)
        raise


def cell_values(args, band_names):
    """{band column: cell} from --set/--bands or --cells."""
    try:
        if args.cells:
            cells = [cell.strip() for cell in args.cells.split(",")]
            if len(cells) != len(band_names):
                raise ValueError(f"--cells needs {len(band_names)} values ({', '.join(band_names)}), got {len(cells)}")
            return dict(zip(band_names, cells))
        if args.set is None:
            return {}
        bands = args.bands or band_names
        unknown = [band for band in bands if band not in band_names]
        if unknown:
            raise ValueError(f"unknown bands {unknown}; bands: {', '.join(band_names)}")
        return {band: args.set for band in bands}
    except Exception:
        LOGGER.exception("cell_values failed")
        raise


def section_table(structure, config_dir, section):
    """(header, rows) of a section's rule CSV, as generated (no overrides)."""
    try:
        sources = {s["name"]: s["source"] for s in structure["output"]["sections"]}
        source = sources.get(section)
        if not source or not source.startswith("band_rules_"):
            names = [n for n, s in sources.items() if s.startswith("band_rules_")]
            raise ValueError(f"section {section!r} has no rule CSV; rule sections: {', '.join(names)}")
        header, rows, _findings = read_csv(config_dir / source)
        return header, rows
    except Exception:
        LOGGER.exception("section_table failed: %s", section)
        raise


def changed_rule_rows(args, structure, config_dir, rows):
    """The override rows after the `rule` or `unset` command."""
    try:
        header, table = section_table(structure, config_dir, args.section)
        band_names = band_columns(header)
        where = parse_pairs(args.where, OVERRIDE_KEY)
        key = row_key(where)
        if args.command == "unset":
            kept = [row for row in rows if not same_override(row, args.section, key, {"set", "delete", "add_before", "add_after"})]
            if len(kept) == len(rows):
                raise ValueError("no override row has that key")
            return kept
        extra = parse_pairs(args.column)
        if args.delete:
            return rows + [dict(where, section=args.section, action="delete")]
        cells = cell_values(args, band_names)
        anchor_text = args.add_after or args.add_before
        if anchor_text:
            anchor_key = parse_anchor(anchor_text)
            effective, _problems = apply_overrides(header, table, [(0, r) for r in rows], args.section)
            anchor_row = next((row for _l, row in effective if row_key(row) == anchor_key), {})
            defaults = {c: anchor_row.get(c, "") for c in ("family", "category", "drop_level") if c in header}
            action = "add_after" if args.add_after else "add_before"
            return rows + [dict(defaults, **where, **extra, **cells, section=args.section, action=action, anchor=anchor_text)]
        if not cells and not extra:
            raise ValueError("nothing to change: give --set, --cells, --column or --delete")
        for row in rows:
            if same_override(row, args.section, key, {"set"}):
                row.update(extra, **cells)
                return rows
        return rows + [dict(where, **extra, **cells, section=args.section, action="set")]
    except Exception:
        LOGGER.exception("changed_rule_rows failed")
        raise


# ----------------------------------------------------------------------------------------------
# structure.toml
# WHAT: a text edit of one `key = value` line, verified by parsing the whole file again.
# ----------------------------------------------------------------------------------------------
def table_span(lines, table):
    """(first line, end line) of a [table] body; the root table is ''. None if the table is missing."""
    try:
        start = 0
        if table:
            start = next((i + 1 for i, line in enumerate(lines)
                          if (m := HEADER_LINE.match(line)) and m.group(1).strip() == table), None)
            if start is None:
                return None
        end = next((i for i in range(start, len(lines)) if ANY_HEADER.match(lines[i])), len(lines))
        return start, end
    except Exception:
        LOGGER.exception("table_span failed: %s", table)
        raise


def value_end(rest):
    """Length of the value at the start of `rest` (the text after 'key ='), or None if it spans lines."""
    try:
        cuts = [len(rest)] + [i for i, ch in enumerate(rest) if ch == "#"]
        for cut in cuts:
            try:
                tomllib.loads(f"v = {rest[:cut]}")
                return len(rest[:cut].rstrip())
            except tomllib.TOMLDecodeError:
                continue
        return None
    except Exception:
        LOGGER.exception("value_end failed: %r", rest)
        raise


def set_toml_text(text, dotted, raw_value, create):
    """structure.toml text with TABLE.KEY set to the value; verified against a full re-parse."""
    try:
        table, _dot, key = dotted.rpartition(".")
        literal = toml_literal(raw_value)
        lines = text.splitlines(keepends=True)
        span = table_span(lines, table)
        if span is None:
            if not create:
                raise ValueError(f"no [{table}] table (use --create to add it)")
            lines += ["\n" if lines and lines[-1].strip() else "", f"[{table}]\n", f"{key} = {literal}\n"]
        else:
            start, end = span
            pattern = re.compile(rf"^(\s*{re.escape(key)}\s*=\s*)(.*)$", re.DOTALL)
            found = next((i for i in range(start, end) if pattern.match(lines[i])), None)
            if found is None:
                if not create:
                    raise ValueError(f"[{table or 'root'}] has no key {key!r} (use --create to add it)")
                last = max((i for i in range(start, end) if lines[i].strip()), default=start - 1)
                lines.insert(last + 1, f"{key} = {literal}\n")
            else:
                prefix, rest = pattern.match(lines[found]).groups()
                length = value_end(rest)
                if length is None:
                    raise ValueError(f"{dotted} spans several lines: edit it by hand")
                lines[found] = prefix + literal + rest[length:]
        new_text = "".join(lines)
        expected = tomllib.loads(text) if text.strip() else {}
        node = expected
        for part in table.split(".") if table else []:
            node = node.setdefault(part, {})
        node[key] = tomllib.loads(f"v = {literal}")["v"]
        if tomllib.loads(new_text) != expected:
            raise ValueError(f"editing {dotted} would change more than that value - edit it by hand")
        return new_text
    except Exception:
        LOGGER.exception("set_toml_text failed: %s", dotted)
        raise


def check_known_setting(structure, dotted, create):
    """A setting must exist in the merged structure unless --create (catches typos)."""
    try:
        node = structure
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                if create:
                    return
                raise ValueError(f"unknown setting {dotted!r} (use --create to add a new one)")
            node = node[part]
        if isinstance(node, dict):
            raise ValueError(f"{dotted!r} is a table: set one of its keys ({', '.join(node)})")
    except Exception:
        LOGGER.exception("check_known_setting failed: %s", dotted)
        raise


# ----------------------------------------------------------------------------------------------
# Build and report
# ----------------------------------------------------------------------------------------------
def build_now(args, quiet=False):
    """(files, error count) of the config as it is on disk now; files is None when it has errors."""
    try:
        config_dir, structure = load_config(args.config, args.profile)
        version = resolve_version(None, structure["repoe"])
        catalog = load_catalog(args.project_root, structure["repoe"], version, excluded_bases(config_dir, structure))
        findings = validate(config_dir, structure, catalog)
        errors = sum(1 for f in findings if f.level == "error") if quiet else print_report(findings)
        if errors:
            return None, errors
        files, _built, _skipped = build_files(config_dir, structure, catalog, version)
        return files, 0
    except Exception:
        LOGGER.exception("build_now failed")
        raise


def blocks(text):
    """Filter blocks of a file text (blank-line separated)."""
    try:
        return [block.strip("\n") for block in re.split(r"\n\s*\n", text) if block.strip()]
    except Exception:
        LOGGER.exception("blocks failed")
        raise


def report_diff(before, after):
    """Per file: blocks removed/added; then the changed blocks of the file with the fewest changes."""
    try:
        first = None
        for name in sorted(after):
            old, new = blocks(before.get(name, "")), blocks(after[name])
            removed = [b for b in old if b not in new]
            added = [b for b in new if b not in old]
            if removed or added:
                print(f"  {name}: -{len(removed)} +{len(added)} blocks")
                if first is None or len(removed) + len(added) < len(first[1]) + len(first[2]):
                    first = (name, removed, added)
        if first is None:
            print("\033[93mNo filter block changed.\033[0m")
            return
        name, removed, added = first
        print(f"\nChanged blocks of {name}:")
        for sign, group in (("-", removed), ("+", added)):
            for block in group[:SHOWN_BLOCKS]:
                print("\n".join(f"{sign} {line}" for line in block.splitlines()) + "\n")
            if len(group) > SHOWN_BLOCKS:
                print(f"{sign} ... {len(group) - SHOWN_BLOCKS} more")
    except Exception:
        LOGGER.exception("report_diff failed")
        raise


def apply_change(args, target, new_text):
    """Back up `target`, write `new_text`, validate and build; restore on errors or --dry-run."""
    try:
        original = target.read_text(encoding="utf-8") if target.exists() else None
        before, _errors = build_now(args, quiet=True)
        backup = Path(args.project_root) / "tmp" / f"{datetime.date.today():%Y-%m-%d}_tune"
        backup.mkdir(parents=True, exist_ok=True)
        if original is not None:
            stamp = datetime.datetime.now().strftime("%H%M%S")
            shutil.copy2(target, backup / f"{target.parent.name}_{target.stem}_{stamp}{target.suffix}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_text, encoding="utf-8", newline="\n")
        restore = True
        try:
            after, errors = build_now(args)
            if errors:
                print(f"\033[91m{target} restored: the change leaves {errors} config error(s).\033[0m")
                return 1
            report_diff(before or {}, after)
            if args.dry_run:
                print(f"\033[92mDry run: {target} restored, no filter written.\033[0m")
                return 0
            config_dir, structure = load_config(args.config, args.profile)
            out_dir = output_folder(None, config_dir, structure)
            out_dir.mkdir(parents=True, exist_ok=True)
            for name, text in after.items():
                (out_dir / name).write_text(text, encoding="utf-8", newline="\n")
            restore = False
            print(f"\033[92mSaved {target}; {len(after)} filters written to {out_dir}.\033[0m")
            return 0
        finally:
            if restore:
                if original is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_text(original, encoding="utf-8", newline="\n")
    except Exception:
        LOGGER.exception("apply_change failed: %s", target)
        raise


# ----------------------------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------------------------
def write_layer(args):
    """Folder the change goes into: the profile with --profile, else the config folder."""
    try:
        return Path(args.profile) if args.profile else Path(args.config)
    except Exception:
        LOGGER.exception("write_layer failed")
        raise


def command_show(args):
    """Print the effective rows of a section (generated rows + overrides), optionally filtered."""
    try:
        config_dir, structure = load_config(args.config, args.profile)
        header, table = section_table(structure, config_dir, args.section)
        overrides_path = config_dir / structure["overrides"]["file"]
        overrides = read_csv(overrides_path)[1] if overrides_path.exists() else []
        rows, problems = apply_overrides(header, table, overrides, args.section)
        where = parse_pairs(args.where, OVERRIDE_KEY)
        columns = [c for c in header if c != "note"]
        print(",".join(columns))
        for line, row in rows:
            if all(row.get(column, "") == value for column, value in where.items()):
                origin = "  <- override" if row != table_row(table, row) else ""
                print(",".join(row.get(column, "") for column in columns) + origin)
        for line, message in problems:
            print(f"\033[91moverrides line {line}: {message}\033[0m")
        return 0
    except Exception:
        LOGGER.exception("command_show failed")
        raise


def table_row(table, row):
    """The generated row with the same key as `row` (empty dict if the overrides added it)."""
    try:
        key = row_key(row)
        return next((r for _l, r in table if row_key(r) == key), {})
    except Exception:
        LOGGER.exception("table_row failed")
        raise


def command_rule(args):
    """rule / unset: change overrides.csv of the write layer."""
    try:
        config_dir, structure = load_config(args.config, args.profile)
        target = write_layer(args) / structure["overrides"]["file"]
        source = target if target.exists() else config_dir / structure["overrides"]["file"]
        header, rows = read_overrides(source, structure, config_dir)
        rows = changed_rule_rows(args, structure, config_dir, rows)
        return apply_change(args, target, overrides_text(header, rows))
    except ValueError as error:
        print(f"\033[91m{error}\033[0m")
        return 1
    except Exception:
        LOGGER.exception("command_rule failed")
        raise


def command_set(args):
    """set: one structure.toml value in the write layer."""
    try:
        _config_dir, structure = load_config(args.config, args.profile)
        check_known_setting(structure, args.setting, args.create)
        target = write_layer(args) / STRUCTURE_FILE
        text = target.read_text(encoding="utf-8") if target.exists() else ""
        # a profile file holds only changed keys, so new tables and keys are normal there
        new_text = set_toml_text(text, args.setting, args.value, args.create or bool(args.profile))
        return apply_change(args, target, new_text)
    except ValueError as error:
        print(f"\033[91m{error}\033[0m")
        return 1
    except Exception:
        LOGGER.exception("command_set failed")
        raise


def parser_of():
    """The argument parser with its subcommands."""
    try:
        parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
        common = argparse.ArgumentParser(add_help=False)
        common.add_argument("--config", default="config")
        common.add_argument("--profile", default=None, help="write into this profile folder instead of --config")
        common.add_argument("--project-root", default=".")
        common.add_argument("--dry-run", action="store_true", help="show the filter change, keep every file")
        commands = parser.add_subparsers(dest="command", required=True)
        show = commands.add_parser("show", parents=[common], help="effective rows of a rule section")
        show.add_argument("section")
        show.add_argument("--where", nargs="*", default=[])
        rule = commands.add_parser("rule", parents=[common], help="change, delete or add a rule row")
        rule.add_argument("section")
        rule.add_argument("--where", nargs="+", required=True, help="key of the row: COL=VAL ...")
        rule.add_argument("--set", default=None, help="one cell value for --bands (default: every band)")
        rule.add_argument("--bands", nargs="+", default=None, help="band columns, e.g. 1-15 16-30")
        rule.add_argument("--cells", default=None, help="all band cells, comma-separated, in band order")
        rule.add_argument("--column", nargs="+", default=[], help="other columns: family=12 category=charm ...")
        group = rule.add_mutually_exclusive_group()
        group.add_argument("--delete", action="store_true")
        group.add_argument("--add-after", default=None, help="anchor row key: 'COL=VAL;COL=VAL'")
        group.add_argument("--add-before", default=None, help="anchor row key: 'COL=VAL;COL=VAL'")
        unset = commands.add_parser("unset", parents=[common], help="remove the overrides of a key")
        unset.add_argument("section")
        unset.add_argument("--where", nargs="+", required=True)
        setting = commands.add_parser("set", parents=[common], help="one structure.toml value")
        setting.add_argument("setting", help="TABLE.KEY, e.g. categories.charm.border")
        setting.add_argument("value")
        setting.add_argument("--create", action="store_true", help="allow a new key or table")
        return parser
    except Exception:
        LOGGER.exception("parser_of failed")
        raise


def main():
    args = parser_of().parse_args()
    try:
        handlers = {"show": command_show, "rule": command_rule, "unset": command_rule, "set": command_set}
        sys.exit(handlers[args.command](args))
    except SystemExit:
        raise
    except Exception as error:
        LOGGER.exception("tune failed: %r", vars(args))
        print(f"\033[91mTune failed: {error} (details: .log/engine.log)\033[0m")
        sys.exit(1)


if __name__ == "__main__":
    main()
