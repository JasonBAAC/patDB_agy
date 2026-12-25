"""Minimal CLI entry point for PatentDB collection, reparsing, and multi-DB loading."""

from __future__ import annotations

import argparse
import csv
import logging
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from api_kipris import KiprisClient
from api_uspto import UsptoClient
from config import Config, check_disk_space, load_config, sanitize_text
from db_loader import MultiDBLoader, iter_raw_bundles, save_raw_bundle
from image_handler import fetch_images, resolve_image_mode
from parser import extract_partition_year, parse_bundle

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("patentdb")


def _parse_date(val: str) -> date:
    return date.fromisoformat(val.strip())


def _read_input_file(path: Path) -> list[str]:
    """Read application numbers from a TXT (one per line) or CSV file."""
    apps: list[str] = []
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames and any(
                k.lower() in ("applicationnumber", "app_no", "application_number")
                for k in reader.fieldnames
            ):
                key = next(
                    k
                    for k in reader.fieldnames
                    if k.lower() in ("applicationnumber", "app_no", "application_number")
                )
                for row in reader:
                    if row.get(key):
                        apps.append(row[key].strip())
            else:
                f.seek(0)
                for row in csv.reader(f):
                    if row and row[0].strip():
                        apps.append(row[0].strip())
    else:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                apps.append(s)
    return apps


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="patentdb",
        description="Minimal Patent Literature DB Collector (KIPRIS Plus & USPTO ODP -> SQLite3 / DuckDB / MongoDB)",
    )
    p.add_argument(
        "--country",
        nargs="+",
        default=["KR", "US"],
        help="Target 2-letter country code(s), e.g. KR US (default: KR US)",
    )
    p.add_argument(
        "--from",
        dest="date_from",
        help="Publication start date (YYYY-MM-DD). Defaults to yesterday if --app-no/--input-file not given.",
    )
    p.add_argument(
        "--to",
        dest="date_to",
        help="Publication end date (YYYY-MM-DD). Defaults to --from if omitted.",
    )
    p.add_argument(
        "--app-no",
        nargs="+",
        help="Specific application number(s) to collect (overrides date search).",
    )
    p.add_argument(
        "--input-file",
        type=Path,
        help="Path to TXT or CSV file listing application numbers to collect.",
    )
    p.add_argument(
        "--db",
        nargs="+",
        choices=["sqlite", "duckdb", "mongodb", "all"],
        default=["sqlite", "duckdb", "mongodb"],
        help="Target database(s) to load (default: sqlite duckdb mongodb).",
    )
    p.add_argument(
        "--partition",
        choices=["country_year", "country", "single"],
        default="country_year",
        help="SQLite3/DuckDB file partitioning strategy (default: country_year).",
    )
    p.add_argument(
        "--image",
        choices=["no", "yes", "ask"],
        default="no",
        help="Whether to download patent drawings & thumbnails (default: no).",
    )
    p.add_argument(
        "--mode",
        choices=["collect", "reparse"],
        default="collect",
        help="collect = API fetch + parse + DB load; reparse = re-parse saved raw files into DB.",
    )
    p.add_argument(
        "--year",
        help="Optional 4-digit year filter when using --mode reparse.",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum patents to process per country (useful for testing/batching).",
    )
    p.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip application numbers already present in all selected target DBs.",
    )
    p.add_argument(
        "--no-raw",
        action="store_true",
        help="Do not save raw compressed XML/JSON files under data/raw/.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Run discovery only and print counts/samples without downloading fulltext or writing DBs.",
    )
    p.add_argument(
        "--min-free-gb",
        type=float,
        default=None,
        help="Stop safely if free disk space drops below this GB threshold (default: 3.0).",
    )
    return p


def _process_and_load(
    config: Config,
    loader: MultiDBLoader,
    bundle: dict[str, Any],
    save_raw: bool,
    download_images: bool,
    image_headers: dict[str, str] | None = None,
) -> str:
    canonical, extra_meta = parse_bundle(bundle)
    country = bundle["country"].upper()
    app_no = canonical["app"]["applicationNumber"]
    year = extract_partition_year(canonical)

    if download_images:
        canonical["image"] = fetch_images(
            config, country, year, app_no, extra_meta, headers=image_headers
        )

    if save_raw:
        save_raw_bundle(config.data_dir, country, year, app_no, bundle, extra_meta)

    loader.upsert(
        country,
        year,
        canonical,
        preserve_existing_images=(not download_images),
    )
    return app_no


def run_reparse(args: argparse.Namespace, config: Config, loader: MultiDBLoader) -> int:
    total = 0
    for country in [c.upper() for c in args.country]:
        count = 0
        for bundle in iter_raw_bundles(config.data_dir, country, year=args.year):
            app_no = _process_and_load(
                config,
                loader,
                bundle,
                save_raw=False,
                download_images=False,
            )
            count += 1
            total += 1
            logger.info("[reparse:%s] loaded %s (%d)", country, app_no, count)
            if args.limit and count >= args.limit:
                break
        logger.info("[reparse:%s] completed %d patent(s)", country, count)
    return total


def run_collect(args: argparse.Namespace, config: Config, loader: MultiDBLoader | None) -> int:
    explicit_apps: list[str] = []
    if args.app_no:
        explicit_apps.extend(args.app_no)
    if args.input_file:
        explicit_apps.extend(_read_input_file(args.input_file))

    date_from = _parse_date(args.date_from) if args.date_from else (date.today() - timedelta(days=1))
    date_to = _parse_date(args.date_to) if args.date_to else date_from
    min_free = args.min_free_gb if args.min_free_gb is not None else config.min_free_gb

    total_loaded = 0
    for country in [c.upper() for c in args.country]:
        check_disk_space(config.db_dir, min_free)

        if country == "US":
            client = UsptoClient(config)
            if explicit_apps:
                targets = explicit_apps[: args.limit] if args.limit else explicit_apps
                logger.info("[US] Explicit targets: %d", len(targets))
                if args.dry_run:
                    print("US dry-run targets:", targets[:10])
                    continue
                download_imgs = resolve_image_mode(args.image, len(targets))
                for idx, raw_no in enumerate(targets, start=1):
                    check_disk_space(config.db_dir, min_free)
                    try:
                        rec = client.get_application(raw_no)
                        bundle = client.fetch_bundle(rec)
                        app_no = _process_and_load(
                            config,
                            loader,  # type: ignore[arg-type]
                            bundle,
                            save_raw=not args.no_raw,
                            download_images=download_imgs,
                            image_headers={"X-API-KEY": config.uspto_api_key},
                        )
                        total_loaded += 1
                        logger.info("[US] (%d/%d) loaded %s", idx, len(targets), app_no)
                    except Exception as exc:
                        logger.error("[US] failed %s: %s", raw_no, sanitize_text(str(exc)))
            else:
                logger.info("[US] Discovering Utility Patents %s..%s", date_from, date_to)
                records = client.search_by_pub_date(date_from, date_to, limit=args.limit)
                logger.info("[US] Discovered %d patent(s)", len(records))
                if args.dry_run:
                    sample = [r.get("applicationNumberText") for r in records[:10]]
                    print(f"US dry-run count={len(records)} sample={sample}")
                    continue
                download_imgs = resolve_image_mode(args.image, len(records))
                for idx, rec in enumerate(records, start=1):
                    check_disk_space(config.db_dir, min_free)
                    raw_no = str(rec.get("applicationNumberText") or "")
                    pub_date = (rec.get("applicationMetaData") or {}).get("earliestPublicationDate") or ""
                    year = pub_date[:4] if len(pub_date) >= 4 else "unknown"
                    norm_no = f"US{client.clean_app_no(raw_no)}"
                    if args.skip_existing and loader and loader.exists_in_all("US", year, norm_no):
                        logger.info("[US] (%d/%d) skip existing %s", idx, len(records), norm_no)
                        continue
                    try:
                        bundle = client.fetch_bundle(rec)
                        app_no = _process_and_load(
                            config,
                            loader,  # type: ignore[arg-type]
                            bundle,
                            save_raw=not args.no_raw,
                            download_images=download_imgs,
                            image_headers={"X-API-KEY": config.uspto_api_key},
                        )
                        total_loaded += 1
                        logger.info("[US] (%d/%d) loaded %s", idx, len(records), app_no)
                    except Exception as exc:
                        logger.error("[US] failed %s: %s", raw_no, sanitize_text(str(exc)))

        elif country == "KR":
            client = KiprisClient(config)
            if explicit_apps:
                items = [
                    {"applicationNumber": client.clean_app_no(a)}
                    for a in explicit_apps
                    if client.is_kr_patent(a)
                ]
                if args.limit:
                    items = items[: args.limit]
            else:
                logger.info("[KR] Discovering KR Patents %s..%s", date_from, date_to)
                items = client.search_by_open_date(date_from, date_to, limit=args.limit)
            logger.info("[KR] Discovered %d patent(s)", len(items))
            if args.dry_run:
                sample = [it["applicationNumber"] for it in items[:10]]
                print(f"KR dry-run count={len(items)} sample={sample}")
                continue
            download_imgs = resolve_image_mode(args.image, len(items))
            for idx, item in enumerate(items, start=1):
                check_disk_space(config.db_dir, min_free)
                raw_no = item["applicationNumber"]
                open_dt = item.get("openDate") or ""
                year = open_dt[:4] if len(open_dt) >= 4 else "unknown"
                norm_no = f"KR{raw_no}"
                if args.skip_existing and loader and loader.exists_in_all("KR", year, norm_no):
                    logger.info("[KR] (%d/%d) skip existing %s", idx, len(items), norm_no)
                    continue
                try:
                    bundle = client.fetch_bundle(raw_no, discovery=item)
                    app_no = _process_and_load(
                        config,
                        loader,  # type: ignore[arg-type]
                        bundle,
                        save_raw=not args.no_raw,
                        download_images=download_imgs,
                    )
                    total_loaded += 1
                    logger.info("[KR] (%d/%d) loaded %s", idx, len(items), app_no)
                except Exception as exc:
                    logger.error("[KR] failed %s: %s", raw_no, sanitize_text(str(exc)))
        else:
            logger.warning(
                "Country %s adapter is not implemented yet (currently supported: KR, US).",
                country,
            )

    return total_loaded


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_config()

    loader: MultiDBLoader | None = None
    if not args.dry_run:
        loader = MultiDBLoader(config, targets=args.db, partition=args.partition)

    try:
        if args.mode == "reparse":
            assert loader is not None
            count = run_reparse(args, config, loader)
        else:
            count = run_collect(args, config, loader)
        logger.info("Done. Total loaded: %d", count)
        return 0
    finally:
        if loader is not None:
            loader.close()


if __name__ == "__main__":
    sys.exit(main())
