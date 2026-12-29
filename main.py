"""Minimal CLI entry point for PatentDB streaming collection, reparsing, and multi-DB loading."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from api_kipris import KiprisClient
from api_uspto import UsptoClient
from config import (
    Config,
    DBEventLogger,
    check_disk_space,
    load_config,
    sanitize_text,
    setup_logging,
)
from db_loader import MultiDBLoader, iter_raw_bundles, save_raw_bundle
from image_handler import fetch_images, resolve_image_mode
from parser import extract_partition_month, extract_partition_year, parse_bundle

logger = logging.getLogger("patentdb")


def _parse_date(val: str) -> date:
    return date.fromisoformat(val.strip())


def record_failure(
    data_dir: Path,
    country: str,
    stage: str,
    target: str,
    err: Exception,
    event_logger: DBEventLogger | None = None,
) -> None:
    """Append failed date/patent entries to data/failed.jsonl and DB event log."""
    fail_file = data_dir / "failed.jsonl"
    fail_file.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "country": country,
        "stage": stage,
        "target": target,
        "error": sanitize_text(str(err)),
    }
    with fail_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    if event_logger:
        event_logger.log(
            "LOAD_ERROR",
            level=logging.ERROR,
            country=country,
            stage=stage,
            target=target,
            error=str(err),
        )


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
        choices=["country_month", "country_year", "country", "single"],
        default="country_month",
        help="SQLite3/DuckDB file partitioning strategy (default: country_month, e.g. patent_KR_202612.duckdb).",
    )
    p.add_argument(
        "--remote-dir",
        type=Path,
        default=None,
        help="Remote network drive root directory (uses <dir>/db and <dir>/data, with automatic local fallback).",
    )
    p.add_argument(
        "--remote-db-dir",
        type=Path,
        default=None,
        help="Remote network drive directory specifically for db/ (overrides REMOTE_DB_DIR).",
    )
    p.add_argument(
        "--remote-data-dir",
        type=Path,
        default=None,
        help="Remote network drive directory specifically for data/ (overrides REMOTE_DATA_DIR).",
    )
    p.add_argument(
        "--log-dir",
        type=Path,
        default=None,
        help="Directory for patentdb.log and db_load_events.jsonl (default: logs).",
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
        "--rps",
        type=float,
        default=None,
        help="Override API rate limit (requests per second) for this run.",
    )
    p.add_argument(
        "--chunk-days",
        type=int,
        default=7,
        help="Date chunk size in days for US streaming discovery (default: 7).",
    )
    p.add_argument(
        "--us-page-size",
        type=int,
        default=50,
        help="USPTO search page size before adaptive 413 shrinking (default: 50).",
    )
    p.add_argument(
        "--include-weekends",
        action="store_true",
        help="Include Saturdays/Sundays in KR openDate discovery (skipped by default).",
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
    event_logger: DBEventLogger | None = None,
    image_headers: dict[str, str] | None = None,
) -> str:
    canonical, extra_meta = parse_bundle(bundle)
    country = bundle["country"].upper()
    app_no = canonical["app"]["applicationNumber"]
    year = extract_partition_year(canonical)
    period = extract_partition_month(canonical)

    if download_images:
        canonical["image"] = fetch_images(
            config, country, year, app_no, extra_meta, headers=image_headers
        )
        if event_logger:
            event_logger.log(
                "IMAGE_SAVED",
                country=country,
                applicationNumber=app_no,
                drawings=len(canonical["image"]["drawingPath"] or []),
                has_thumbnail=bool(canonical["image"]["thumbnailPath"]),
            )

    if save_raw:
        save_raw_bundle(
            config.data_dir,
            country,
            year,
            app_no,
            bundle,
            extra_meta,
            event_logger=event_logger,
            is_remote=config.data_is_remote,
        )

    loader.upsert(
        country,
        period,
        canonical,
        preserve_existing_images=(not download_images),
    )
    return app_no


def run_reparse(
    args: argparse.Namespace,
    config: Config,
    loader: MultiDBLoader,
    event_logger: DBEventLogger,
    counters: dict[str, int],
) -> int:
    total = 0
    for country in [c.upper() for c in args.country]:
        count = 0
        for bundle in iter_raw_bundles(config.data_dir, country, year=args.year):
            try:
                app_no = _process_and_load(
                    config,
                    loader,
                    bundle,
                    save_raw=False,
                    download_images=False,
                    event_logger=event_logger,
                )
                count += 1
                total += 1
                counters["loaded"] += 1
                logger.info("[reparse:%s] loaded %s (%d)", country, app_no, count)
            except Exception as exc:
                counters["failed"] += 1
                raw_no = str(bundle.get("raw_app_no") or "unknown")
                logger.error("[reparse:%s] failed %s: %s", country, raw_no, sanitize_text(str(exc)))
                record_failure(config.data_dir, country, "reparse", raw_no, exc, event_logger)
            if args.limit and count >= args.limit:
                break
        logger.info("[reparse:%s] completed %d patent(s)", country, count)
    return total


def _collect_kr(
    args: argparse.Namespace,
    config: Config,
    loader: MultiDBLoader | None,
    event_logger: DBEventLogger,
    counters: dict[str, int],
    explicit_apps: list[str],
    date_from: date,
    date_to: date,
    min_free: float,
) -> int:
    client = KiprisClient(config, rps_override=args.rps)
    loaded = 0
    seen_apps: set[str] = set()
    download_imgs = False if args.dry_run else resolve_image_mode(args.image, len(explicit_apps))

    if explicit_apps:
        items = [
            {"applicationNumber": client.clean_app_no(a)}
            for a in explicit_apps
            if client.is_kr_patent(a)
        ]
        if args.limit:
            items = items[: args.limit]
        counters["discovered"] += len(items)
        logger.info("[KR] Explicit targets: %d", len(items))
        if args.dry_run:
            print(f"KR dry-run count={len(items)} sample={[i['applicationNumber'] for i in items[:10]]}")
            return 0
        for idx, item in enumerate(items, start=1):
            check_disk_space(config.db_dir, min_free)
            raw_no = item["applicationNumber"]
            try:
                bundle = client.fetch_bundle(raw_no, discovery=item)
                app_no = _process_and_load(
                    config,
                    loader,  # type: ignore[arg-type]
                    bundle,
                    save_raw=not args.no_raw,
                    download_images=download_imgs,
                    event_logger=event_logger,
                )
                loaded += 1
                counters["loaded"] += 1
                logger.info("[KR] (%d/%d) loaded %s", idx, len(items), app_no)
            except Exception as exc:
                counters["failed"] += 1
                logger.error("[KR] failed %s: %s", raw_no, sanitize_text(str(exc)))
                record_failure(config.data_dir, "KR", "fetch", raw_no, exc, event_logger)
        return loaded

    # Day-by-day streaming collection: discover 1 day -> immediately fetch & load
    skip_weekends = not args.include_weekends
    logger.info(
        "[KR] Streaming KR Patents %s..%s (skip_weekends=%s)",
        date_from,
        date_to,
        skip_weekends,
    )
    dry_total = 0
    for day in client.iter_open_dates(date_from, date_to, skip_weekends=skip_weekends):
        if args.limit and loaded >= args.limit:
            break
        check_disk_space(config.db_dir, min_free)
        remaining = (args.limit - loaded) if args.limit else None
        try:
            day_items = client.search_single_open_date(day, limit=remaining)
        except Exception as exc:
            counters["failed"] += 1
            logger.error("[KR] discovery failed for %s: %s", day.isoformat(), sanitize_text(str(exc)))
            record_failure(config.data_dir, "KR", "discovery", day.isoformat(), exc, event_logger)
            continue

        if not day_items:
            continue
        counters["discovered"] += len(day_items)

        if args.dry_run:
            dry_total += len(day_items)
            logger.info("[KR] %s: discovered %d (total=%d)", day.isoformat(), len(day_items), dry_total)
            if args.limit and dry_total >= args.limit:
                break
            continue

        logger.info("[KR] %s: discovered %d patent(s)", day.isoformat(), len(day_items))
        day_loaded = 0
        day_skipped = 0
        for item in day_items:
            if args.limit and loaded >= args.limit:
                break
            raw_no = item["applicationNumber"]
            if raw_no in seen_apps:
                continue
            seen_apps.add(raw_no)
            open_dt = item.get("openDate") or day.strftime("%Y%m%d")
            digits = re.sub(r"[^0-9]", "", open_dt)
            period = digits[:6] if len(digits) >= 6 else day.strftime("%Y%m")
            norm_no = f"KR{raw_no}"
            if args.skip_existing and loader and loader.exists_in_all("KR", period, norm_no):
                day_skipped += 1
                counters["skipped"] += 1
                event_logger.log(
                    "SKIP_EXISTING",
                    country="KR",
                    period=period,
                    applicationNumber=norm_no,
                )
                continue
            check_disk_space(config.db_dir, min_free)
            try:
                bundle = client.fetch_bundle(raw_no, discovery=item)
                app_no = _process_and_load(
                    config,
                    loader,  # type: ignore[arg-type]
                    bundle,
                    save_raw=not args.no_raw,
                    download_images=download_imgs,
                    event_logger=event_logger,
                )
                loaded += 1
                day_loaded += 1
                counters["loaded"] += 1
                logger.info("[KR] %s loaded %s (total=%d)", day.isoformat(), app_no, loaded)
            except Exception as exc:
                counters["failed"] += 1
                logger.error("[KR] failed %s: %s", raw_no, sanitize_text(str(exc)))
                record_failure(config.data_dir, "KR", "fetch", raw_no, exc, event_logger)
        if day_skipped:
            logger.info("[KR] %s summary: loaded=%d skipped=%d", day.isoformat(), day_loaded, day_skipped)

    if args.dry_run:
        print(f"KR dry-run total={dry_total}")
    return loaded


def _collect_us(
    args: argparse.Namespace,
    config: Config,
    loader: MultiDBLoader | None,
    event_logger: DBEventLogger,
    counters: dict[str, int],
    explicit_apps: list[str],
    date_from: date,
    date_to: date,
    min_free: float,
) -> int:
    client = UsptoClient(config, rps_override=args.rps)
    loaded = 0
    seen_apps: set[str] = set()
    download_imgs = False if args.dry_run else resolve_image_mode(args.image, len(explicit_apps))

    if explicit_apps:
        targets = explicit_apps[: args.limit] if args.limit else explicit_apps
        counters["discovered"] += len(targets)
        logger.info("[US] Explicit targets: %d", len(targets))
        if args.dry_run:
            print(f"US dry-run count={len(targets)} sample={targets[:10]}")
            return 0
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
                    event_logger=event_logger,
                    image_headers={"X-API-KEY": config.uspto_api_key},
                )
                loaded += 1
                counters["loaded"] += 1
                logger.info("[US] (%d/%d) loaded %s", idx, len(targets), app_no)
            except Exception as exc:
                counters["failed"] += 1
                logger.error("[US] failed %s: %s", raw_no, sanitize_text(str(exc)))
                record_failure(config.data_dir, "US", "fetch", raw_no, exc, event_logger)
        return loaded

    # Page-by-page streaming collection within each date chunk (avoids buffering 8,000+ records in RAM)
    logger.info(
        "[US] Streaming Utility Patents %s..%s (chunk_days=%d, page_size=%d)",
        date_from,
        date_to,
        args.chunk_days,
        args.us_page_size,
    )
    dry_total = 0
    for c_start, c_end in client.iter_date_chunks(date_from, date_to, chunk_days=args.chunk_days):
        if args.limit and loaded >= args.limit:
            break
        check_disk_space(config.db_dir, min_free)
        chunk_label = f"{c_start.isoformat()}..{c_end.isoformat()}"
        chunk_loaded = 0
        chunk_skipped = 0
        try:
            page_iter = client.iter_search_pages_by_pub_date(
                c_start,
                c_end,
                limit=(1 if args.dry_run else None),
                page_size=args.us_page_size,
            )
            for records, page_offset, chunk_total in page_iter:
                if args.dry_run:
                    dry_total += chunk_total
                    counters["discovered"] += chunk_total
                    logger.info("[US] %s: discovered %d (total=%d)", chunk_label, chunk_total, dry_total)
                    break

                counters["discovered"] += len(records)
                logger.info(
                    "[US] %s: page offset=%d got %d/%d patent(s)",
                    chunk_label,
                    page_offset,
                    len(records),
                    chunk_total,
                )
                for rec in records:
                    if args.limit and loaded >= args.limit:
                        break
                    raw_no = client.clean_app_no(str(rec.get("applicationNumberText") or ""))
                    if not raw_no or raw_no in seen_apps:
                        continue
                    seen_apps.add(raw_no)
                    pub_date = (rec.get("applicationMetaData") or {}).get("earliestPublicationDate") or ""
                    digits = re.sub(r"[^0-9]", "", pub_date)
                    period = digits[:6] if len(digits) >= 6 else c_start.strftime("%Y%m")
                    norm_no = f"US{raw_no}"
                    if args.skip_existing and loader and loader.exists_in_all("US", period, norm_no):
                        chunk_skipped += 1
                        counters["skipped"] += 1
                        event_logger.log(
                            "SKIP_EXISTING",
                            country="US",
                            period=period,
                            applicationNumber=norm_no,
                        )
                        continue
                    check_disk_space(config.db_dir, min_free)
                    try:
                        bundle = client.fetch_bundle(rec)
                        app_no = _process_and_load(
                            config,
                            loader,  # type: ignore[arg-type]
                            bundle,
                            save_raw=not args.no_raw,
                            download_images=download_imgs,
                            event_logger=event_logger,
                            image_headers={"X-API-KEY": config.uspto_api_key},
                        )
                        loaded += 1
                        chunk_loaded += 1
                        counters["loaded"] += 1
                        logger.info("[US] %s loaded %s (total=%d)", chunk_label, app_no, loaded)
                    except Exception as exc:
                        counters["failed"] += 1
                        logger.error("[US] failed %s: %s", raw_no, sanitize_text(str(exc)))
                        record_failure(config.data_dir, "US", "fetch", raw_no, exc, event_logger)
                if args.limit and loaded >= args.limit:
                    break
        except Exception as exc:
            counters["failed"] += 1
            logger.error("[US] discovery failed for %s: %s", chunk_label, sanitize_text(str(exc)))
            record_failure(config.data_dir, "US", "discovery", chunk_label, exc, event_logger)
            continue

        if chunk_skipped:
            logger.info("[US] %s summary: loaded=%d skipped=%d", chunk_label, chunk_loaded, chunk_skipped)

    if args.dry_run:
        print(f"US dry-run total={dry_total}")
    return loaded


def run_collect(
    args: argparse.Namespace,
    config: Config,
    loader: MultiDBLoader | None,
    event_logger: DBEventLogger,
    counters: dict[str, int],
) -> int:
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
        free_gb = check_disk_space(config.db_dir, min_free)
        event_logger.log(
            "DISK_CHECK",
            country=country,
            db_dir=config.db_dir,
            free_gb=round(free_gb, 2),
            min_free_gb=min_free,
        )
        if country == "KR":
            total_loaded += _collect_kr(
                args, config, loader, event_logger, counters, explicit_apps, date_from, date_to, min_free
            )
        elif country == "US":
            total_loaded += _collect_us(
                args, config, loader, event_logger, counters, explicit_apps, date_from, date_to, min_free
            )
        else:
            logger.warning(
                "Country %s adapter is not implemented yet (currently supported: KR, US).",
                country,
            )
    return total_loaded


def main(argv: list[str] | None = None) -> int:
    t0 = time.monotonic()
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_config(
        remote_root_override=args.remote_dir,
        remote_db_override=args.remote_db_dir,
        remote_data_override=args.remote_data_dir,
        log_dir_override=args.log_dir,
    )
    log_file = setup_logging(config.log_dir)
    event_logger = DBEventLogger(config.log_dir)

    # Log resolved storage destinations (remote vs local fallback)
    if not config.db_is_remote and "fallback" in config.db_storage_reason:
        logger.warning(config.db_storage_reason)
    else:
        logger.info(config.db_storage_reason)
    if not config.data_is_remote and "fallback" in config.data_storage_reason:
        logger.warning(config.data_storage_reason)
    else:
        logger.info(config.data_storage_reason)

    event_logger.log(
        "RUN_START",
        mode=args.mode,
        countries=[c.upper() for c in args.country],
        date_from=args.date_from,
        date_to=args.date_to,
        target_dbs=args.db,
        partition=args.partition,
        skip_existing=args.skip_existing,
        image_mode=args.image,
        db_dir=config.db_dir,
        db_storage="remote" if config.db_is_remote else "local",
        db_storage_reason=config.db_storage_reason,
        data_dir=config.data_dir,
        data_storage="remote" if config.data_is_remote else "local",
        data_storage_reason=config.data_storage_reason,
        log_file=log_file,
    )

    counters = {"discovered": 0, "loaded": 0, "skipped": 0, "failed": 0}
    loader: MultiDBLoader | None = None
    run_status = "OK"
    exit_code = 0

    try:
        if not args.dry_run:
            loader = MultiDBLoader(
                config,
                targets=args.db,
                partition=args.partition,
                event_logger=event_logger,
            )
        if args.mode == "reparse":
            assert loader is not None
            count = run_reparse(args, config, loader, event_logger, counters)
        else:
            count = run_collect(args, config, loader, event_logger, counters)
        logger.info("Done. Total loaded: %d", count)
    except KeyboardInterrupt:
        run_status = "INTERRUPTED"
        exit_code = 130
        logger.warning("Interrupted by user. Closing databases cleanly...")
    except Exception as exc:
        run_status = "ERROR"
        exit_code = 1
        logger.exception("Fatal error during run: %s", sanitize_text(str(exc)))
        event_logger.log("RUN_FATAL", level=logging.ERROR, error=str(exc))
    finally:
        db_stats = loader.stats if loader is not None else {}
        if loader is not None:
            loader.close()
        event_logger.log(
            "RUN_SUMMARY",
            status=run_status,
            discovered=counters["discovered"],
            loaded=counters["loaded"],
            skipped=counters["skipped"],
            failed=counters["failed"],
            db_stats=db_stats,
            elapsed_sec=round(time.monotonic() - t0, 2),
        )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
