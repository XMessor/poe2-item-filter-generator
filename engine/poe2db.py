"""poe2db.tw as the primary item source: fetch its class pages and write a RePoE-format snapshot.

WHAT: Downloads the poe2db item class pages (structure.toml [poe2db]), parses every listed base
      (name, class, level and attribute requirements, defences, implicit text) and merges them
      over a RePoE snapshot into .infodump/poe2db-<date>_base_items.json + _item_classes.json,
      in RePoE's own format. Every engine module and rule generator reads it like a RePoE
      snapshot, with --repoe-version poe2db-<date>.
WHY:  On PoE2 1.0 launch day RePoE still exported 0.5 while poe2db already showed the 1.0 bases
      (user, 2026-12-11: poe2db primary, RePoE secondary). Writing RePoE's format keeps the rest
      of the engine unchanged, and switching back to RePoE is one line ([repoe] version).
HOW:  poe2db is primary: its bases, classes and listed values win. RePoE (the secondary source,
      [poe2db] secondary_version) fills what the lists do not show (tags, implicit ids, release
      state, the drop level of bases without a level requirement) and keeps the classes poe2db
      has no page for, and the bases named in [poe2db] keep_secondary (in the game although
      poe2db's class page misses them). A base RePoE does not know gets its drop level from its
      own item page.
      Downloads are untrusted data: they go into a fresh staging folder, are only parsed with
      regular expressions, and requests are spaced by delay_seconds with a generic client name.
      Pages already stored for the date are not fetched again.
      Usage: python -E -s -m engine.poe2db [--date YYYY-MM-DD] [--structure ...] [--dry-run]
"""
import argparse
import datetime
import html
import json
import re
import shutil
import sys
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

from engine.catalog import POE2DB_PREFIX, is_kept, snapshot_path
from engine.logsetup import get_logger

LOGGER = get_logger("poe2db")
TIMEOUT_SECONDS = 60
# One listed base on a class page: the text anchor (class "whiteitem <Class>" or
# "item_currency <Class>") followed by its property block.
ENTRY = re.compile(r'<div class="flex-grow-1 ms-2"><a class="(?:whiteitem|item_currency) ([A-Za-z_]+)"'
                   r'[^>]*href="([^"]+)"[^>]*>(?:<img[^>]*>)?([^<]+)</a>(.*?)(?=<div class="col">|$)', re.S)
# One gem on a gem page: a table row (icon anchor, then the name anchor) or a card (Lineage
# page). The anchor class is the gem colour (gem_blue, ...) or "gemitem" (e.g. lineage gems).
GEM_ANCHOR = r'<a class="(?:gem_\w+|gemitem)"[^>]*href="([^"]+)"[^>]*>([^<]+)</a>'
GEM_ROW = re.compile(r'<tr data-filters="[^"]*"><td><a class="(?:gem_\w+|gemitem)"[^>]*>.*?</a><td>' + GEM_ANCHOR, re.S)
GEM_CARD = re.compile(r'<div class="flex-grow-1 ms-2">(?:<div>)?' + GEM_ANCHOR)
REQUIRES = re.compile(r'<div class="requirements">(.*?)</div>', re.S)
IMPLICIT = re.compile(r'<div class="implicitMod">(.*?)</div>', re.S)
DROP_LEVEL = re.compile(r'<div class="name">DropLevel\b.*?<div class="value">(\d+)</div>', re.S)
# poe2db property label -> RePoE property key (the defence group comes from these).
DEFENCES = (("Armour", "armour"), ("Evasion Rating", "evasion"), ("Energy Shield", "energy_shield"))
ATTRIBUTES = (("Str", "strength"), ("Dex", "dexterity"), ("Int", "intelligence"))
ARMOUR_TAG = {"armour": "str", "evasion": "dex", "energy_shield": "int"}


# ----------------------------------------------------------------------------------------------
# Download
# WHAT: GET one poe2db page; fetch every missing class / item page into the date's page folder.
# WHY:  the stored pages make a rerun offline and repeatable, and show what the snapshot came from.
# HOW:  a page is written to a staging folder first and moved into place only when non-empty.
# ----------------------------------------------------------------------------------------------
def http_get(url, user_agent):
    """Response body of one GET request (text)."""
    try:
        request = urllib.request.Request(url, headers={"User-Agent": user_agent})
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.read().decode("utf-8", errors="replace")
    except Exception:
        LOGGER.exception("http_get failed: %s", url)
        raise


def fetch_pages(names, folder, poe2db, staging_root):
    """Store each named page (poe2db path) as folder/<name>.html; returns how many were fetched."""
    try:
        missing = [name for name in names if not (folder / f"{safe_name(name)}.html").exists()]
        if not missing:
            return 0
        folder.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix="poe2db_staging_", dir=staging_root))
        try:
            for index, name in enumerate(missing):
                if index:
                    time.sleep(poe2db["delay_seconds"])
                body = http_get(poe2db["base_url"] + name, poe2db["user_agent"])
                if not body.strip():
                    raise ValueError(f"empty page: {name}")
                staged = staging / f"{safe_name(name)}.html"
                staged.write_text(body, encoding="utf-8")
                shutil.move(str(staged), folder / staged.name)
                print(f"  fetched {name}")
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return len(missing)
    except Exception:
        LOGGER.exception("fetch_pages failed: %d names into %s", len(names), folder)
        raise


def safe_name(href):
    """File name of a page: the poe2db path with URL escapes decoded and unsafe characters replaced."""
    try:
        return re.sub(r'[^A-Za-z0-9_.\-]', "_", urllib.parse.unquote(href))
    except Exception:
        LOGGER.exception("safe_name failed: %r", href)
        raise


# ----------------------------------------------------------------------------------------------
# Parsing
# WHAT: the listed bases of a class page and the gem names of a gem page, as plain records.
# WHY:  the parse is separate from the merge so it can be checked on stored pages alone.
# HOW:  a name listed twice in one class keeps its lowest level (as engine.catalog does).
# ----------------------------------------------------------------------------------------------
def plain(fragment):
    """Text of an HTML fragment: tags dropped, entities decoded, whitespace collapsed."""
    try:
        return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())
    except Exception:
        LOGGER.exception("plain failed")
        raise


def implicit_key(text):
    """The implicit text with its numbers replaced, so different rolls of one mod compare equal."""
    try:
        text = re.sub(r"\(\s*[\d.]+\s*\S\s*[\d.]+\s*\)", "#", text)
        return re.sub(r"[+-]?[\d.]+", "#", text)
    except Exception:
        LOGGER.exception("implicit_key failed: %r", text)
        raise


def parse_entry(token, href, name, block):
    """One listed base as a record with the values the class page shows."""
    try:
        record = {"name": html.unescape(name).strip(), "token": token, "href": href,
                  "level": None, "attributes": {}, "defences": {},
                  "implicits": [implicit_key(plain(m)) for m in IMPLICIT.findall(block)]}
        requires = REQUIRES.search(block)
        if requires:
            text = plain(requires.group(1))
            level = re.search(r"Level (\d+)", text)
            record["level"] = int(level.group(1)) if level else None
            for short, key in ATTRIBUTES:
                value = re.search(rf"(\d+) {short}\b", text)
                if value:
                    record["attributes"][key] = int(value.group(1))
        for label, key in DEFENCES:
            value = re.search(rf"{label}</span>:\s*<span[^>]*>(\d+)</span>", block)
            if value:
                record["defences"][key] = int(value.group(1))
        return record
    except Exception:
        LOGGER.exception("parse_entry failed: %r", name)
        raise


def parse_class_page(text):
    """Records of every base listed on a class page."""
    try:
        return [parse_entry(token, href, name, block) for token, href, name, block in ENTRY.findall(text)
                if name.strip() and not name.strip().startswith("[")]
    except Exception:
        LOGGER.exception("parse_class_page failed")
        raise


def parse_gem_page(text):
    """(href, name) of every gem on a gem page, in page order, without repeats or placeholders."""
    try:
        seen = {}
        for href, name in GEM_ROW.findall(text) + GEM_CARD.findall(text):
            name = html.unescape(name).strip()
            if not name.startswith("["):              # [DNT] placeholders, as in engine.catalog
                seen.setdefault(name, href)
        return [(href, name) for name, href in seen.items()]
    except Exception:
        LOGGER.exception("parse_gem_page failed")
        raise


def dominant_token(records):
    """The class token most bases of a page carry: the page's own class."""
    try:
        counts = Counter(record["token"] for record in records)
        return counts.most_common(1)[0][0] if counts else None
    except Exception:
        LOGGER.exception("dominant_token failed")
        raise


# ----------------------------------------------------------------------------------------------
# Merge
# WHAT: RePoE-format entries: poe2db bases over the RePoE secondary snapshot.
# WHY:  poe2db decides which bases exist and their listed values; RePoE supplies the fields the
#       lists lack, and the classes poe2db has no page for.
# HOW:  the class token maps to the RePoE class id with the spaces removed ("TwoHandSword" ->
#       "Two Hand Sword"); a token RePoE does not know becomes a new class id, named after its
#       page ("Crest_Shields" -> "Crest Shields"). A matched base starts from its RePoE entry.
# ----------------------------------------------------------------------------------------------
def repoe_index(raw_items):
    """{(name, class id): entry}: the kept entry of lowest drop level, else any entry."""
    try:
        index = {}
        for entry in raw_items.values():
            if not entry.get("name") or entry["name"].startswith("["):
                continue
            key = (entry["name"], entry["item_class"])
            old = index.get(key)
            rank = (not is_kept(entry), entry["drop_level"])
            if old is None or rank < (not is_kept(old), old["drop_level"]):
                index[key] = entry
        return index
    except Exception:
        LOGGER.exception("repoe_index failed")
        raise


def repoe_match(index, predecessor, name, class_id):
    """The RePoE entry of a base; a class that replaced a RePoE class is looked up under the old one too."""
    try:
        return index.get((name, class_id)) or index.get((name, predecessor.get(class_id)))
    except Exception:
        LOGGER.exception("repoe_match failed: %r %r", name, class_id)
        raise


def armour_tags(tags, defences):
    """RePoE tags with the `<attr>_armour` tag rebuilt from the listed defences."""
    try:
        group = "_".join(short for key, short in ARMOUR_TAG.items() if defences.get(key))
        kept = [tag for tag in tags if not (tag.endswith("_armour") and tag != "body_armour")]
        return kept + [f"{group}_armour"] if group else kept
    except Exception:
        LOGGER.exception("armour_tags failed: %r", defences)
        raise


def merged_entry(record, class_id, repoe_entry, implicit_ids, level_not_drop):
    """One RePoE-format entry: the RePoE entry (if any) with the poe2db values over it.

    The listed level requirement is also the drop level, except in the classes of
    `level_not_drop` (runes: the level to socket them); there the RePoE drop level stays, and a
    base RePoE does not know gets it from its item page.
    """
    try:
        entry = dict(repoe_entry) if repoe_entry else {
            "name": record["name"], "item_class": class_id, "release_state": "released",
            "drop_level": None, "tags": [], "implicits": [], "properties": {}, "requirements": None}
        entry["item_class"] = class_id
        entry["source"] = "poe2db+repoe" if repoe_entry else "poe2db"
        if record["level"] is not None:
            entry["requirements"] = {"level": record["level"],
                                     **{key: record["attributes"].get(key, 0) for _, key in ATTRIBUTES}}
            if class_id not in level_not_drop:
                entry["drop_level"] = record["level"]
        if record["defences"]:
            properties = dict(entry.get("properties") or {})
            for _, key in DEFENCES:
                properties[key] = {"min": record["defences"].get(key, 0), "max": record["defences"].get(key, 0)}
            entry["properties"] = properties
            entry["tags"] = armour_tags(entry.get("tags") or [], record["defences"])
        if not repoe_entry:
            entry["implicits"] = [implicit_ids.get((class_id, text), f"poe2db:{text}") for text in record["implicits"]]
        return entry
    except Exception:
        LOGGER.exception("merged_entry failed: %r", record.get("name"))
        raise


def merge(class_records, gem_records, raw_items, raw_classes, poe2db):
    """(base_items, item_classes, report) in RePoE format."""
    try:
        index = repoe_index(raw_items)
        by_token = {key.replace(" ", ""): key for key in raw_classes}
        class_names = {key: value for key, value in raw_classes.items()}
        superseded = set(poe2db.get("superseded", {}))
        predecessor = {new: old for old, news in poe2db.get("superseded", {}).items() for new in news}
        records = {}
        for page, page_records in class_records.items():
            own = dominant_token(page_records)
            for record in page_records:
                class_id = by_token.get(record["token"], record["token"])
                if class_id not in class_names:
                    class_names[class_id] = {"name": page.replace("_", " ") if record["token"] == own else record["token"]}
                key = (record["name"], class_id)
                if key not in records or (record["level"] or 0) < (records[key]["level"] or 0):
                    records[key] = record
        # implicit text -> RePoE ids, learnt from the bases both sources know
        implicit_ids = {}
        for (name, class_id), record in records.items():
            repoe_entry = repoe_match(index, predecessor, name, class_id)
            if repoe_entry and len(record["implicits"]) == len(repoe_entry.get("implicits") or []):
                for text, implicit in zip(record["implicits"], repoe_entry["implicits"]):
                    implicit_ids.setdefault((class_id, text), implicit)
        entries, report = {}, {"matched": 0, "new": [], "dropped_classes": Counter(), "gems_new": []}
        for (name, class_id), record in sorted(records.items()):
            repoe_entry = repoe_match(index, predecessor, name, class_id)
            if repoe_entry:
                report["matched"] += 1
            else:
                report["new"].append((name, class_id, record["href"]))
            entries[f"poe2db/{class_id}/{name}"] = merged_entry(record, class_id, repoe_entry, implicit_ids,
                                                                set(poe2db.get("level_not_drop", ())))
        poe2db_classes = {class_id for _, class_id in records}
        gems_by_name = {name: entry for (name, class_id), entry in index.items() if class_id.endswith("Skill Gem")}
        for page, (gem_class, rows) in gem_records.items():
            poe2db_classes.add(gem_class)
            for href, name in rows:
                repoe_entry = index.get((name, gem_class)) or gems_by_name.get(name)
                class_id = repoe_entry["item_class"] if repoe_entry else gem_class
                key = f"poe2db/{class_id}/{name}"
                if key in entries:
                    continue
                # a new gem gets drop level 1: gems are filtered by name and gem level, never by
                # drop level, so no item page is fetched for them
                entry = dict(repoe_entry) if repoe_entry else {
                    "name": name, "item_class": class_id, "release_state": "released", "drop_level": 1,
                    "tags": [], "implicits": [], "properties": {}, "requirements": None}
                entry["source"] = "poe2db+repoe" if repoe_entry else "poe2db-gem"
                entries[key] = entry
                if not repoe_entry:
                    report["gems_new"].append((name, class_id, href.removeprefix("/us/")))
        keep = set(poe2db.get("keep_secondary", ()))
        for key, entry in raw_items.items():
            if entry.get("name") in keep:
                entries[key] = dict(entry, source="repoe-kept")
                continue
            if entry["item_class"] in poe2db_classes or entry["item_class"] in superseded:
                report["dropped_classes"][entry["item_class"]] += is_kept(entry)
                continue
            entries[key] = dict(entry, source="repoe")
        for class_id in superseded:
            class_names.pop(class_id, None)
        return entries, class_names, report
    except Exception:
        LOGGER.exception("merge failed")
        raise


def fill_drop_levels(entries, report, pages_folder, poe2db, staging_root, dry_run):
    """Drop level of every base RePoE did not know, from its own item page (fetched if missing)."""
    try:
        need = {key: entry for key, entry in entries.items() if entry.get("source") == "poe2db"}
        hrefs = {key: next(href for name, class_id, href in report["new"]
                           if name == entry["name"] and class_id == entry["item_class"])
                 for key, entry in need.items()}
        folder = pages_folder / "items"
        missing = [href for href in hrefs.values() if not (folder / f"{safe_name(href)}.html").exists()]
        if dry_run:
            print(f"  {len(missing)} item pages would be fetched for drop levels")
            return []
        fetch_pages(sorted(set(missing)), folder, poe2db, staging_root)
        unknown = []
        for key, entry in need.items():
            text = (folder / f"{safe_name(hrefs[key])}.html").read_text(encoding="utf-8")
            match = DROP_LEVEL.search(text)
            listed = entry["drop_level"] if entry["item_class"] not in poe2db.get("level_not_drop", ()) else None
            if match:
                entry["drop_level"] = int(match.group(1))
                if listed is not None and listed != entry["drop_level"]:
                    report.setdefault("drop_vs_level", []).append((entry["name"], listed, entry["drop_level"]))
            elif listed is None:
                entry["drop_level"] = 1
                unknown.append(entry["name"])
        return unknown
    except Exception:
        LOGGER.exception("fill_drop_levels failed")
        raise


# ----------------------------------------------------------------------------------------------
# CLI
# WHAT: fetch the pages of a date, parse, merge, write the snapshot; --dry-run writes nothing.
# ----------------------------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--date", default=datetime.date.today().isoformat(), help="snapshot date (default: today)")
    parser.add_argument("--structure", default="config/structure.toml")
    parser.add_argument("--project-root", default=".")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        with open(args.structure, "rb") as handle:
            structure = tomllib.load(handle)
        repoe, poe2db = structure["repoe"], structure["poe2db"]
        if not poe2db.get("secondary_version"):
            # removed when RePoE caught up with 1.0 (user 2026-12-17); poe2db is used again only
            # when RePoE lags behind a new game version
            print("\033[91mSet [poe2db] secondary_version in structure.toml to the newest stored RePoE "
                  "version (engine.fetch --dry-run lists them) before using poe2db again.\033[0m")
            sys.exit(1)
        root = Path(args.project_root)
        version = POE2DB_PREFIX + args.date
        pages_folder = root / repoe["folder"] / poe2db["pages_pattern"].format(version=version)
        staging_root = root / "tmp"
        names = list(poe2db["class_pages"]) + list(poe2db["gem_pages"])
        stored = [name for name in names if (pages_folder / f"{safe_name(name)}.html").exists()]
        print(f"poe2db snapshot \033[93m{version}\033[0m: {len(stored)} of {len(names)} pages stored in {pages_folder}")
        if args.dry_run and len(stored) < len(names):
            print(f"\033[92mDry run: would fetch {len(names) - len(stored)} pages, then merge over "
                  f"RePoE {poe2db['secondary_version']}.\033[0m")
            return
        if not args.dry_run:
            fetch_pages(names, pages_folder, poe2db, staging_root)
        class_records = {page: parse_class_page((pages_folder / f"{safe_name(page)}.html").read_text(encoding="utf-8"))
                         for page in poe2db["class_pages"]}
        gem_records = {page: (gem_class, parse_gem_page((pages_folder / f"{safe_name(page)}.html").read_text(encoding="utf-8")))
                       for page, gem_class in poe2db["gem_pages"].items()}
        secondary = poe2db["secondary_version"]
        with open(snapshot_path(root, repoe, secondary, "base_items"), encoding="utf-8") as handle:
            raw_items = json.load(handle)
        with open(snapshot_path(root, repoe, secondary, "item_classes"), encoding="utf-8") as handle:
            raw_classes = json.load(handle)
        entries, class_names, report = merge(class_records, gem_records, raw_items, raw_classes, poe2db)
        unknown = fill_drop_levels(entries, report, pages_folder, poe2db, staging_root, args.dry_run)
        sources = Counter(entry["source"] for entry in entries.values())
        print(f"  bases: {dict(sources)}; new to RePoE {secondary}: {len(report['new'])} bases, {len(report['gems_new'])} gems")
        print(f"  RePoE classes replaced by poe2db: {dict(report['dropped_classes'])}")
        for name, listed, dropped in report.get("drop_vs_level", []):
            print(f"  \033[93mdrop level {dropped} differs from level requirement {listed}: {name}\033[0m")
        if unknown:
            print(f"  \033[93mno drop level found (set to 1): {', '.join(unknown)}\033[0m")
        if args.dry_run:
            print("\033[92mDry run: nothing written.\033[0m")
            return
        for file, data in (("base_items", entries), ("item_classes", class_names)):
            target = snapshot_path(root, repoe, version, file)
            target.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
            print(f"\033[92mStored {target} ({len(data)} entries)\033[0m")
    except Exception as error:
        LOGGER.exception("poe2db CLI failed: %r", vars(args))
        print(f"\033[91mpoe2db failed: {error} (details: .log/engine.log)\033[0m")
        sys.exit(1)


if __name__ == "__main__":
    main()
