import json
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import call, patch

import pytest

from habits import count_complete, fetch_rows_due, main, notion_query, previous_day


def row(status):
    """A Notion query result row, with only the properties habits.py reads."""
    return {"properties": {"Status": {"status": {"name": status} if status else None}}}


def test_count_complete_counts_complete_rows():
    rows = [row("Complete"), row("To-do"), row("Complete")]
    assert count_complete(rows) == 2


def test_count_complete_ignores_skipped():
    # Skipped sits in Notion's "complete" status group but is not a completed habit
    rows = [row("Complete"), row("Skipped"), row("Skipped")]
    assert count_complete(rows) == 1


def test_count_complete_ignores_empty_status():
    rows = [row("Complete"), row(None)]
    assert count_complete(rows) == 1


@pytest.fixture
def notion_server(monkeypatch):
    """A local stand-in for Notion that only knows the data source `ds123`, and
    rejects anything else the way Notion rejects a multi-source database."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            found = (
                self.path == "/v1/data_sources/ds123/query"
                and self.headers["Notion-Version"] == "2025-09-03"
            )
            body = (
                {"results": [row("Complete")], "has_more": False}
                if found
                else {"code": "validation_error", "message": "multiple data sources"}
            )
            self.send_response(200 if found else 400)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(
        "habits.NOTION_API", f"http://127.0.0.1:{server.server_port}/v1"
    )
    yield
    server.shutdown()
    server.server_close()


def test_notion_query_reads_a_data_source(notion_server):
    result = notion_query("ds123", "tok", {})
    assert result == {"results": [row("Complete")], "has_more": False}


def test_rejected_request_prints_the_api_error_body(notion_server, capsys):
    # HTTPError alone reads "400 Bad Request", which hid why this sync broke
    with pytest.raises(urllib.error.HTTPError):
        notion_query("unknown", "tok", {})

    assert capsys.readouterr().out == (
        'HTTP 400: {"code": "validation_error", "message": "multiple data sources"}\n'
    )


@patch("habits.notion_query")
def test_fetch_rows_due_filters_on_the_given_day(mock_query):
    mock_query.return_value = {"results": [row("Complete")], "has_more": False}

    fetch_rows_due("ds123", "tok", "2026-08-23")

    assert mock_query.call_args_list == [
        call(
            "ds123",
            "tok",
            {"filter": {"property": "Due", "date": {"equals": "2026-08-23"}}},
        )
    ]


@patch("habits.notion_query")
def test_fetch_rows_due_follows_pagination(mock_query):
    mock_query.side_effect = [
        {"results": [row("Complete")], "has_more": True, "next_cursor": "cur1"},
        {"results": [row("To-do"), row("Complete")], "has_more": False},
    ]

    rows = fetch_rows_due("ds123", "tok", "2026-08-23")

    assert len(rows) == 3
    assert mock_query.call_args_list[1] == call(
        "ds123",
        "tok",
        {
            "filter": {"property": "Due", "date": {"equals": "2026-08-23"}},
            "start_cursor": "cur1",
        },
    )


def notion_rows_by_day(rows_by_day):
    """A notion_query stand-in that answers each Due-date query from a dict."""

    def query(data_source_id, token, body):
        day = body["filter"]["date"]["equals"]
        return {"results": rows_by_day.get(day, []), "has_more": False}

    return query


def set_env(monkeypatch):
    monkeypatch.setenv("NOTION_TOKEN", "ntok")
    monkeypatch.setenv("NOTION_DATA_SOURCE_ID", "ds123")
    monkeypatch.setenv("BEEMINDER_AUTH_TOKEN", "btok")
    monkeypatch.setenv("BEEMINDER_USERNAME", "user")


def test_previous_day_crosses_a_month_boundary():
    assert previous_day("2026-12-01") == "2026-11-30"


@patch("habits.beeminder_post_datapoint")
@patch("habits.notion_query")
@patch("habits.current_day")
def test_main_posts_yesterday_and_today(mock_day, mock_query, mock_post, monkeypatch):
    # yesterday is re-posted every run so evening completions reach Beeminder even
    # when GitHub skipped every run after mid-afternoon
    set_env(monkeypatch)
    mock_day.return_value = "2026-08-23"
    mock_query.side_effect = notion_rows_by_day(
        {
            "2026-08-22": [row("Complete"), row("Complete"), row("Complete")],
            "2026-08-23": [row("Complete"), row("To-do"), row("Skipped")],
        }
    )

    main()

    assert mock_post.call_args_list == [
        call("user", "habits", "btok", 3, "2026-08-22"),
        call("user", "habits", "btok", 1, "2026-08-23"),
    ]


@patch("habits.beeminder_post_datapoint")
@patch("habits.notion_query")
@patch("habits.current_day")
def test_main_skips_today_when_its_rows_do_not_exist_yet(
    mock_day, mock_query, mock_post, monkeypatch
):
    # Notion creates the day's rows some time after midnight; an early run must
    # still sync yesterday and must not fail
    set_env(monkeypatch)
    mock_day.return_value = "2026-08-23"
    mock_query.side_effect = notion_rows_by_day({"2026-08-22": [row("Complete")]})

    main()

    assert mock_post.call_args_list == [call("user", "habits", "btok", 1, "2026-08-22")]


@patch("habits.beeminder_post_datapoint")
@patch("habits.notion_query")
@patch("habits.current_day")
def test_main_refuses_to_post_when_yesterday_has_no_rows(
    mock_day, mock_query, mock_post, monkeypatch
):
    # A revoked NOTION_TOKEN returns 200 with zero rows; posting that 0 would derail
    # the goal, so the run must fail loudly instead
    set_env(monkeypatch)
    mock_day.return_value = "2026-08-23"
    mock_query.side_effect = notion_rows_by_day({})

    with pytest.raises(SystemExit, match="no habit rows due 2026-08-22"):
        main()

    assert mock_post.call_count == 0


@patch("habits.beeminder_post_datapoint")
@patch("habits.notion_query")
@patch("habits.current_day")
def test_main_posts_zero_when_rows_are_due_but_none_complete(
    mock_day, mock_query, mock_post, monkeypatch
):
    set_env(monkeypatch)
    mock_day.return_value = "2026-08-23"
    mock_query.side_effect = notion_rows_by_day(
        {"2026-08-22": [row("To-do"), row("Missed")]}
    )

    main()

    assert mock_post.call_args_list == [call("user", "habits", "btok", 0, "2026-08-22")]


@patch("habits.beeminder_post_datapoint")
@patch("habits.notion_query")
@patch("habits.current_day")
def test_main_honours_the_habits_goal_override(
    mock_day, mock_query, mock_post, monkeypatch
):
    set_env(monkeypatch)
    monkeypatch.setenv("BEEMINDER_HABITS_GOAL", "habits2")
    mock_day.return_value = "2026-08-23"
    mock_query.side_effect = notion_rows_by_day({"2026-08-22": [row("Complete")]})

    main()

    assert mock_post.call_args_list == [
        call("user", "habits2", "btok", 1, "2026-08-22")
    ]
