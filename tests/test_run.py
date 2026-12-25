"""run.py without Amazon or MySQL: options, exit codes, the run history line."""
from __future__ import annotations

import datetime as dt
import json

import pytest

import run
from app import spapi
from app.asins import load_asin_list
from app.config import PROJECT_ROOT
from app.spapi import ReportResult
from tests.conftest import make_item, make_report

N = len(load_asin_list(PROJECT_ROOT / "config" / "asins.txt").asins)  # 139 UK ASINs


def parse(argv):
    parser = run.build_parser()
    args = parser.parse_args(argv)
    run.validate_args(parser, args)
    return args


def test_period_requires_explicit_mode():
    with pytest.raises(SystemExit):
        parse(["--period", "2026-10-11", "2026-10-17"])


def test_dry_run_and_apply_are_exclusive():
    with pytest.raises(SystemExit):
        parse(["--period", "2026-10-11", "2026-10-17", "--dry-run", "--apply"])


def test_inspect_cannot_write():
    with pytest.raises(SystemExit):
        parse(["--inspect", "--apply"])


def test_weekly_defaults_to_dry_run():
    args = parse(["--weekly"])
    assert args.dry_run and not args.apply


def test_modes_are_exclusive():
    with pytest.raises(SystemExit):
        parse(["--inspect", "--weekly"])


def test_dry_run_flags():
    args = parse(["--period", "2026-10-11", "2026-10-17", "--dry-run"])
    assert args.dry_run and not args.apply


def test_inspect_without_mysql_settings_is_a_configuration_error():
    assert run.main(["--inspect"]) == 2


def test_bad_timezone_is_a_configuration_error(monkeypatch):
    monkeypatch.setenv("SQP_TIMEZONE", "Mars/Olympus")
    assert run.main(["--inspect"]) == 2


def test_a_run_writes_one_history_line(tmp_path):
    run.main(["--inspect"])
    lines = (tmp_path / "logs" / "cron.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "exit=2" in lines[0]


# --------------------------------------------------------------------------- fetching a week (fake SP-API)

PERIOD = ["--period", "2026-10-11", "2026-10-17"]


@pytest.fixture
def fake_amazon(monkeypatch, fake_table):
    """SpApiClient that answers every batch with one row per ASIN (or ``rows`` for the first ASIN only)."""
    calls = {"batches": [], "rows": None}

    class FakeClient:
        def __init__(self, settings):
            self.settings = settings

        def fetch_sqp(self, asins, start, end, save_dir=None, **kwargs):
            calls["batches"].append(asins)
            only = asins[:1] if calls["rows"] == "first-asin-only" else asins
            items = [make_item(asin=a, start=str(start), end=str(end)) for a in only]
            if calls["rows"] == "bad-row":
                items.append(make_item(asin=asins[0], query="bad", start=str(start), end=str(end),
                                       clickData__asinClickCount=-3))
            return [ReportResult(f"R{len(calls['batches'])}", "D1", asins, make_report(items, str(start), str(end)),
                                 None)]

    monkeypatch.setattr(spapi, "SpApiClient", FakeClient)
    monkeypatch.setenv("SPAPI_MARKETPLACE_ID", "A1F83G8C2ARO7P")
    return calls


def test_dry_run_fetches_every_asin_and_saves_the_rows(fake_amazon, project_dirs, capsys):
    assert run.main(PERIOD + ["--dry-run"]) == 0
    assert len(fake_amazon["batches"][0]) == N
    out = capsys.readouterr().out
    assert f"{N} requested, {N} returned, 0 missing" in out and "dry run: nothing written" in out
    assert (project_dirs / "reports" / "sqp_2026-10-11_2026-10-17_records.csv").read_text().count("\n") == N + 1


def test_missing_asins_are_reported(fake_amazon, capsys):
    fake_amazon["rows"] = "first-asin-only"
    assert run.main(PERIOD + ["--dry-run"]) == 0
    assert f"{N} requested, 1 returned, {N - 1} missing" in capsys.readouterr().out


def test_apply_stops_before_fetching_while_the_asin_count_is_not_the_expected_one(fake_amazon, monkeypatch):
    monkeypatch.setenv("EXPECTED_ASIN_COUNT", str(N + 1))
    assert run.main(PERIOD + ["--apply"]) == 2
    assert fake_amazon["batches"] == []


def test_rejected_rows_stop_the_week(fake_amazon, monkeypatch):
    monkeypatch.setenv("EXPECTED_ASIN_COUNT", str(N))
    fake_amazon["rows"] = "bad-row"
    assert run.main(PERIOD + ["--apply"]) == 7


def test_a_monday_start_is_refused_before_anything_is_fetched(fake_amazon):
    assert run.main(["--period", "2026-10-12", "2026-10-18", "--dry-run"]) == 5
    assert fake_amazon["batches"] == []


def test_weekly_asks_for_the_latest_available_week(fake_amazon, monkeypatch, capsys):
    monkeypatch.setattr(run, "today_in", lambda tz: dt.date(2026, 10, 28))
    assert run.main(["--weekly"]) == 0
    assert "week 2026-10-18..2026-10-24" in capsys.readouterr().out


def test_dry_run_shows_the_plan_and_writes_nothing(fake_amazon, fake_table, project_dirs, capsys):
    assert run.main(PERIOD + ["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"plan: {N} insert, 0 update" in out and fake_table.rows == []
    assert (project_dirs / "reports" / "sqp_2026-10-11_2026-10-17_plan.csv").read_text().count("insert") == N


def test_apply_writes_reads_back_and_weekly_then_skips_the_week(fake_amazon, fake_table, monkeypatch, capsys):
    monkeypatch.setenv("EXPECTED_ASIN_COUNT", str(N))
    monkeypatch.setattr(run, "today_in", lambda tz: dt.date(2026, 10, 21))  # latest week: 11-17 Oct
    assert run.main(["--weekly", "--apply"]) == 0
    assert len(fake_table.rows) == N and "nothing left to change" in capsys.readouterr().out
    assert run.main(["--weekly", "--apply"]) == 0  # second scheduled run that week
    assert len(fake_amazon["batches"]) == 1 and len(fake_table.rows) == N


def test_scheduled_runs_leave_a_week_written_by_hand_without_inserts_alone(fake_amazon, fake_table, monkeypatch,
                                                                           capsys):
    monkeypatch.setenv("EXPECTED_ASIN_COUNT", str(N))
    assert run.main(PERIOD + ["--apply", "--no-insert"]) == 0
    monkeypatch.setattr(run, "today_in", lambda tz: dt.date(2026, 10, 20))  # latest week: 11-17 Oct
    assert run.main(["--weekly", "--apply"]) == 0
    assert fake_table.rows == [] and len(fake_amazon["batches"]) == 1  # nothing inserted, Amazon not asked again


def test_a_manual_rerun_of_a_written_week_is_idempotent(fake_amazon, fake_table, monkeypatch, capsys):
    monkeypatch.setenv("EXPECTED_ASIN_COUNT", str(N))
    assert run.main(PERIOD + ["--apply"]) == 0
    assert run.main(PERIOD + ["--apply"]) == 0
    assert len(fake_table.rows) == N and f"plan: 0 insert, 0 update, 0 repair, {N} unchanged" in capsys.readouterr().out


def test_powerbi_db_names_from_the_daily_project_are_accepted(monkeypatch):
    monkeypatch.setenv("POWERBI_DB_HOST", "203.0.113.10")
    monkeypatch.setenv("POWERBI_DB_USER", "someone")
    monkeypatch.setenv("POWERBI_DB_PASSWORD", "not-a-real-password")
    settings = run.load_settings()
    assert (settings.db_host, settings.db_user, settings.db_table) == ("203.0.113.10", "someone", "brandanalytics_uk")


def test_the_uk_defaults(monkeypatch):
    settings = run.load_settings()
    assert settings.marketplace_id == "A1F83G8C2ARO7P"
    assert settings.sp_api_endpoint == "https://sellingpartnerapi-eu.amazon.com"
    assert (str(settings.timezone), settings.currency) == ("Europe/London", "GBP")


@pytest.mark.parametrize("name", ["DB_TABLE", "POWERBI_DB_TABLE"])
def test_the_us_table_is_refused(monkeypatch, name):
    monkeypatch.setenv(name, "2024BrandAnalytics")
    assert run.main(["--inspect"]) == 2


def test_week_44_is_the_latest_week_on_the_monday_after_it(fake_amazon, monkeypatch, capsys):
    monkeypatch.setattr(run, "today_in", lambda tz: dt.date(2026, 11, 2))
    assert run.main(["--weekly"]) == 0
    assert "week 2026-10-25..2026-10-31" in capsys.readouterr().out


def test_scrape_options_are_checked():
    for argv in (["--weekly-scrape", "--apply"], ["--sc-login", "--dry-run"],
                 ["--weekly", "--week", "2026-10-25", "2026-10-31"]):
        with pytest.raises(SystemExit):
            parse(argv)
    assert parse(["--weekly-scrape", "--dry-run", "--week", "2026-10-25", "2026-10-31"]).week == ["2026-10-25",
                                                                                                "2026-10-31"]


@pytest.fixture
def one_saved_page(monkeypatch):
    """Week 44 with one keyword, its page already saved; capture_week must not be needed."""
    from app import competitors
    from tests.test_competitors import make_capture

    settings = run.load_settings()
    folder = settings.data_dir / "sellercentral" / "2026-10-31"
    folder.mkdir(parents=True)
    asin = load_asin_list(PROJECT_ROOT / "config" / "asins.txt").asins[0]
    (folder / f"{asin}_dehumidifier.json").write_text(json.dumps(make_capture(asin=asin)), encoding="utf-8")
    monkeypatch.setattr(competitors, "queries_for_week", lambda *a, **k: {asin: ["dehumidifier"]})
    monkeypatch.setattr(competitors, "capture_week", lambda *a, **k: pytest.fail("all pages are saved"))
    calls = []
    monkeypatch.setattr(competitors, "load_week", lambda s, rows, end, dry_run=False: calls.append(dry_run) or
                        {"inserted": len(rows), "already_stored": 0, "total_before": 0, "total_after": len(rows)})
    return settings, calls


def test_a_scrape_dry_run_for_a_week_counts_and_writes_nothing(one_saved_page, capsys):
    settings, calls = one_saved_page
    assert run.main(["--weekly-scrape", "--dry-run", "--week", "2026-10-25", "2026-10-31"]) == 0
    assert calls == [True] and "would insert 1" in capsys.readouterr().out
    assert not run._loaded_marker(settings, dt.date(2026, 10, 31)).exists()  # a dry run is not a load


def test_a_scrape_for_a_week_stores_it(one_saved_page, capsys):
    settings, calls = one_saved_page
    assert run.main(["--weekly-scrape", "--week", "2026-10-25", "2026-10-31"]) == 0
    assert calls == [False] and "inserted 1" in capsys.readouterr().out
    assert run._loaded_pages(settings, dt.date(2026, 10, 31)) == 1


def test_weekly_scrape_stores_a_scraped_week_that_was_not_stored_yet(monkeypatch):
    # Without --week: a week whose pages are all saved but whose last load failed is stored by the next run.
    import contextlib

    settings = run.load_settings()
    calls = []
    monkeypatch.setattr(run, "_store", lambda args, s, logger, start, end, asins: calls.append((start, end)) or
                        (0, "stored"))
    monkeypatch.setattr(run, "_loaded_pages", lambda s, end: 0)

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *exc): pass
        def execute(self, *a): pass
        def fetchone(self): return {"d": dt.date(2026, 10, 31)}  # brandanalytics_uk.reporting_date is a DATE

    class Conn:
        def __enter__(self): return self
        def __exit__(self, *exc): pass
        def cursor(self): return Cursor()
        def rollback(self): pass

    monkeypatch.setattr(run.powerbi, "connect", lambda s, read_only=True: contextlib.nullcontext(Conn()))
    from app import competitors
    monkeypatch.setattr(competitors, "queries_for_week", lambda *a, **k: {"B0TESTAAAA": ["q"]})
    folder = settings.data_dir / "sellercentral" / "2026-10-31"
    folder.mkdir(parents=True)
    (folder / "B0TESTAAAA_q.json").write_text('{"search_query": "q"}', encoding="utf-8")
    assert run.main(["--weekly-scrape"]) == 0
    assert calls == [(dt.date(2026, 10, 25), dt.date(2026, 10, 31))]


def test_weeks_option_is_checked():
    for argv in (["--weekly", "--weeks", "2026-11-08", "2026-12-12"],
                 ["--weekly-scrape", "--week", "2026-11-08", "2026-11-14", "--weeks", "2026-11-08", "2026-12-12"]):
        with pytest.raises(SystemExit):
            parse(argv)
    assert run._week_range("2026-11-08", "2026-12-12") == [
        (dt.date(2026, 11, 8), dt.date(2026, 11, 14)), (dt.date(2026, 11, 15), dt.date(2026, 11, 21)),
        (dt.date(2026, 11, 22), dt.date(2026, 11, 28)), (dt.date(2026, 11, 29), dt.date(2026, 12, 5)),
        (dt.date(2026, 12, 6), dt.date(2026, 12, 12))]
    for first, last in (("2026-11-09", "2026-12-12"), ("2026-11-08", "2026-12-11"), ("2026-12-06", "2026-11-14")):
        with pytest.raises(run.PeriodError):
            run._week_range(first, last)


@pytest.fixture
def two_weeks(monkeypatch):
    """Weeks ending 2026-11-14 (finished and stored) and 2026-11-21 (two pages, none saved); a fake scrape saves
    pages as told by ``script``: an int saves that many pages, an exception is raised after saving none."""
    from app import competitors

    settings = run.load_settings()
    monkeypatch.setattr(competitors, "queries_for_week", lambda s, start, end, asins, top: {"B0TESTAAAA": ["a", "b"]})
    done = settings.data_dir / "sellercentral" / "2026-11-14"
    done.mkdir(parents=True)
    for q in ("a", "b"):
        competitors.page_file(done, "B0TESTAAAA", q).write_text(json.dumps({"search_query": q}), encoding="utf-8")
    loaded = {dt.date(2026, 11, 14): 2}
    monkeypatch.setattr(run, "_loaded_pages", lambda s, end: loaded.get(end, 0))
    monkeypatch.setattr(run, "RETRY_WAIT_SECONDS", 0)
    script, calls = [], []

    def fake_week(args, s, logger, start, end, asins, max_new):
        calls.append((end, max_new))
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        folder = s.data_dir / "sellercentral" / end.isoformat()
        folder.mkdir(parents=True, exist_ok=True)
        for q in ("a", "b")[:step]:
            competitors.page_file(folder, "B0TESTAAAA", q).write_text(json.dumps({"search_query": q}),
                                                                    encoding="utf-8")
        loaded[end] = len(list(folder.glob("*.json")))  # what _store records
        return 0, "stored"

    monkeypatch.setattr(run, "_scrape_week", fake_week)
    return script, calls


def test_weeks_skips_finished_weeks_and_retries_a_lost_connection(two_weeks, capsys):
    script, calls = two_weeks
    script.extend([RuntimeError("net::ERR_NAME_NOT_RESOLVED"), 2])
    assert run.main(["--weekly-scrape", "--weeks", "2026-11-08", "2026-11-21"]) == 0
    # Nov 14 is skipped; Nov 21 fails once, then is tried again (no page limit) and stored.
    assert [c[0] for c in calls] == [dt.date(2026, 11, 21)] * 2 and calls[0][1] is None
    assert "done (2 weeks)" in capsys.readouterr().out


def test_weeks_stops_on_a_sign_in_problem(two_weeks):
    from app.sellercentral import SellerCentralError

    script, calls = two_weeks
    script.append(SellerCentralError("the saved Seller Central sign-in has expired"))
    assert run.main(["--weekly-scrape", "--weeks", "2026-11-08", "2026-11-21"]) == 4
    assert len(calls) == 1


def test_weeks_gives_up_after_too_many_failures_in_a_row(two_weeks, monkeypatch):
    script, calls = two_weeks
    monkeypatch.setattr(run, "RETRY_LIMIT", 2)
    script.extend([RuntimeError("down")] * 3)
    assert run.main(["--weekly-scrape", "--weeks", "2026-11-15", "2026-11-21"]) == 1
    assert len(calls) == 3


def test_weeks_moves_on_when_a_page_cannot_be_saved(two_weeks):
    script, calls = two_weeks
    script.append(1)  # the whole week was gone through; one page stays empty
    assert run.main(["--weekly-scrape", "--weeks", "2026-11-15", "2026-11-21"]) == 0
    assert len(calls) == 1
