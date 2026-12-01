def test_parse_when_reads_every_feed_date_style():
    from t2.news.crawl import parse_when

    assert parse_when("Mon, 30 Nov 2026 10:00:00 +0530") == "2026-11-30T04:30:00+00:00"
    assert parse_when("29-NOV-2026 19:21") == "2026-11-29T13:51:00+00:00"
    assert parse_when("01-May-2026 16:15") == "2026-05-01T10:45:00+00:00"
    assert parse_when("01-Dec-2026") == "2026-11-30T18:30:00+00:00"
    assert parse_when("2026-12-01 18:35:46") == "2026-12-01T13:05:46+00:00"
    assert parse_when("25 Nov, 2026 +0530") == "2026-11-24T18:30:00+00:00"  # SEBI
    assert parse_when("not a date") is None


def test_fix_dates_rewrites_old_rows(tmp_path):
    from t2.news.crawl import fix_dates
    from t2.news.store import connect

    con = connect(tmp_path / "news.db")
    sql = (
        "insert into items (id, source, category, url, first_seen_at, published_at)"
        " values (?, 'x', 'news', 'u', 't', ?)"
    )
    con.execute(sql, ("a", "29-NOV-2026 19:21"))
    con.execute(sql, ("b", "2026-11-30T04:30:00+00:00"))
    assert fix_dates(con) == 1
    assert con.execute("select published_at from items where id='a'").fetchone()[0] == "2026-11-29T13:51:00+00:00"
