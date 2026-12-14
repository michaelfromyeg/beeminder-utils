# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

NOTION_API = "https://api.notion.com/v1"
BEEMINDER_API = "https://www.beeminder.com/api/v1"

MAX_RETRIES = 3
RETRY_BACKOFF = 2


def request_with_retry(req):
    for attempt in range(MAX_RETRIES):
        try:
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            retryable = e.code >= 500 or e.code == 429
            if not retryable or attempt == MAX_RETRIES - 1:
                # HTTPError's own message omits the body, which is where Notion and
                # Beeminder say what was actually wrong
                print(f"HTTP {e.code}: {e.read().decode(errors='replace')}")
                raise
            wait = RETRY_BACKOFF ** (attempt + 1)
            print(f"  retrying in {wait}s (HTTP {e.code})...")
            time.sleep(wait)
        except urllib.error.URLError:
            if attempt == MAX_RETRIES - 1:
                raise
            wait = RETRY_BACKOFF ** (attempt + 1)
            print(f"  retrying in {wait}s (connection error)...")
            time.sleep(wait)


def notion_query(data_source_id, token, filter_body):
    url = f"{NOTION_API}/data_sources/{data_source_id}/query"
    body = json.dumps(filter_body).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    # Pinned: from 2026-12-01, query results omit every property but the title
    req.add_header("Notion-Version", "2025-09-03")
    req.add_header("Content-Type", "application/json")
    return request_with_retry(req)


def current_day(tz_name):
    return datetime.now(ZoneInfo(tz_name)).date().isoformat()


def previous_day(day):
    return (datetime.fromisoformat(day).date() - timedelta(days=1)).isoformat()


def fetch_rows_due(data_source_id, token, day):
    """Every habit row due on `day`, following Notion's pagination."""
    rows = []
    cursor = None
    while True:
        body = {"filter": {"property": "Due", "date": {"equals": day}}}
        if cursor:
            body["start_cursor"] = cursor
        result = notion_query(data_source_id, token, body)
        rows.extend(result["results"])
        if not result.get("has_more"):
            return rows
        cursor = result["next_cursor"]


def count_complete(rows):
    """Rows whose Status is exactly Complete. Skipped shares Notion's "complete"
    status group but is not a completed habit, so it must not count."""
    return sum(
        1
        for row in rows
        if (row["properties"]["Status"].get("status") or {}).get("name") == "Complete"
    )


def beeminder_post_datapoint(username, goal, token, value, daystamp):
    url = f"{BEEMINDER_API}/users/{username}/goals/{goal}/datapoints.json"
    body = json.dumps(
        {
            "auth_token": token,
            "value": value,
            "daystamp": daystamp,
            "requestid": f"habits-{daystamp}",
        }
    ).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    return request_with_retry(req)


def main():
    notion_token = os.environ["NOTION_TOKEN"]
    notion_data_source = os.environ["NOTION_DATA_SOURCE_ID"]
    bm_token = os.environ["BEEMINDER_AUTH_TOKEN"]
    bm_username = os.environ["BEEMINDER_USERNAME"]
    bm_goal = os.environ.get("BEEMINDER_HABITS_GOAL", "habits")

    today = current_day(os.environ.get("TZ_NAME", "America/Los_Angeles"))
    yesterday = previous_day(today)

    # GitHub drops most scheduled runs (an "hourly" cron fires 1-3 times a day), so
    # the day's last run can land mid-afternoon. Re-syncing yesterday on every run
    # picks up evening completions; requestid makes the repost an overwrite.
    for day in (yesterday, today):
        print(f"querying notion for {day}...")
        rows = fetch_rows_due(notion_data_source, notion_token, day)

        # A revoked or wrong NOTION_TOKEN still returns 200 with zero rows, which is
        # indistinguishable from a real 0 once it reaches Beeminder: that is how this
        # sync posted 0 every hour for months without failing a run. Yesterday's rows
        # always exist, so none there means broken access. Today's rows are created
        # some time after midnight, so none yet just means it is early.
        if not rows:
            if day == yesterday:
                raise SystemExit(
                    f"no habit rows due {day}; refusing to post 0. "
                    "check NOTION_TOKEN's access to the data source."
                )
            print(f"no habit rows due {day} yet; skipping.")
            continue

        count = count_complete(rows)
        print(f"{day}: {count}/{len(rows)} habits completed.")
        beeminder_post_datapoint(bm_username, bm_goal, bm_token, count, day)
        print(f"posted {count} for {day} to beeminder/{bm_goal}.")


if __name__ == "__main__":
    main()
