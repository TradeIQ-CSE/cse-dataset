import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from scripts.publish_eod import (
    DeliveryError,
    ROOT,
    build_request,
    canonical_digest,
    deliver,
    load_calendar_entry,
    latest_closed_trade_date,
    main,
)


class FakeResponse:
    def __init__(self, status_code, payload, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


def valid_request():
    return {
        "batch_id": "b" * 64,
        "trade_date": "2026-09-04",
        "market_digest": "a" * 64,
        "validation": {"accepted": 1},
    }


def valid_receipt():
    return {
        "batch_id": "b" * 64,
        "trade_date": "2026-09-04",
        "status": "succeeded",
        "market_digest": "a" * 64,
        "records_accepted": 1,
    }


class PublishEodTests(unittest.TestCase):
    @patch("scripts.publish_eod.deliver")
    def test_daily_cli_accepts_after_midnight_but_refuses_stale_session(self, mock_deliver):
        with tempfile.TemporaryDirectory(dir=ROOT / "data") as directory:
            root = Path(directory)
            result, _ = self.make_files(root)
            payload = json.loads(result.read_text())
            payload["captured_at"] = "2026-09-04T19:00:00Z"
            result.write_text(json.dumps(payload))
            mock_deliver.return_value = valid_receipt()
            args = ["publish_eod.py", "--result-manifest", str(result),
                    "--calendar-path", str(ROOT / "config/trading_calendar.csv"),
                    "--api-url", "http://localhost:3001", "--token", "test",
                    "--out-dir", str(root / "delivery")]
            with patch("sys.argv", args), patch("scripts.publish_eod.datetime") as clock:
                clock.fromisoformat.side_effect = datetime.fromisoformat
                clock.combine.side_effect = datetime.combine
                clock.now.return_value = datetime.fromisoformat("2026-09-05T00:35:00+05:30")
                main()
                self.assertEqual(mock_deliver.call_args.args[0]["trade_date"], "2026-09-04")
                mock_deliver.reset_mock()
                clock.now.return_value = datetime.fromisoformat("2026-09-07T18:00:00+05:30")
                with self.assertRaisesRegex(DeliveryError, "does not match expected date"):
                    main()
                mock_deliver.assert_not_called()

    def make_files(self, root: Path, *, status="accepted", rejected=0):
        accepted = root / "accepted.csv"
        metadata = root / "metadata.csv"
        calendar = root / "calendar.csv"
        result = root / "result.json"
        pd.DataFrame(
            [
                {
                    "date": "2026-09-04",
                    "symbol": "TEST.N0000",
                    "open": 10,
                    "high": 12,
                    "low": 9.5,
                    "close": 11.25,
                    "volume": 1234,
                    "validation_warnings": "",
                    "ohlc_repaired": False,
                }
            ]
        ).to_csv(accepted, index=False)
        pd.DataFrame(
            [
                {
                    "symbol": "TEST.N0000",
                    "company_name": "Test PLC",
                    "shares_outstanding": 1000000,
                }
            ]
        ).to_csv(metadata, index=False)
        pd.DataFrame(
            [
                {
                    "date": "2026-09-04",
                    "is_trading_day": "true",
                    "source": "test CSE calendar",
                    "verified_at": "2026-09-01T00:00:00Z",
                }
            ]
        ).to_csv(calendar, index=False)
        result.write_text(
            json.dumps(
                {
                    "contract_version": "1",
                    "status": status,
                    "target_date": "2026-09-04",
                    "source_name": "cse_trade_summary_current",
                    "captured_at": "2026-09-04T09:18:00Z",
                    "source_date_method": "colombo_capture_date",
                    "raw_payload_hash": "b" * 64,
                    "accepted_path": str(accepted.relative_to(ROOT)),
                    "metadata_path": str(metadata.relative_to(ROOT)),
                    "validation": {
                        "row_count": 1,
                        "accepted_rows": 1,
                        "rejected_rows": rejected,
                        "ohlc_repaired_rows": 0,
                        "failures": [],
                    },
                }
            )
        )
        return result, calendar

    def test_builds_deterministic_contract_from_current_accepted_artifact(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "data") as directory:
            result, calendar = self.make_files(Path(directory))
            with patch("scripts.publish_eod._git_commit", return_value="c" * 40):
                first = build_request(
                    result, calendar, expected_trade_date="2026-09-04"
                )
                second = build_request(
                    result, calendar, expected_trade_date="2026-09-04"
                )

        self.assertEqual(first, second)
        self.assertEqual(first["validation"], {"processed": 1, "accepted": 1, "rejected": 0, "repaired": 0})
        self.assertEqual(first["prices"][0]["close"], "11.2500")
        self.assertEqual(first["securities"][0]["shares_outstanding"], "1000000")
        self.assertEqual(len(first["batch_id"]), 64)
        self.assertEqual(len(first["market_digest"]), 64)

    def test_market_digest_depends_only_on_canonical_price_content(self):
        first = {
            "symbol": "AAAA.N0000",
            "open": "10.0000",
            "high": "12.0000",
            "low": "9.5000",
            "close": "11.2500",
            "volume": "1234",
        }
        second = {**first, "symbol": "BBBB.N0000"}

        self.assertEqual(
            canonical_digest([first, second]),
            canonical_digest([second, first]),
        )
        self.assertNotEqual(
            canonical_digest([first]),
            canonical_digest([{**first, "close": "11.2600"}]),
        )

    def test_refuses_rejected_current_invocation(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "data") as directory:
            result, calendar = self.make_files(Path(directory), status="rejected")
            with self.assertRaisesRegex(DeliveryError, "current collection invocation"):
                build_request(result, calendar)

    def test_refuses_before_close_capture(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "data") as directory:
            result, calendar = self.make_files(Path(directory))
            payload = json.loads(result.read_text())
            payload["captured_at"] = "2026-09-04T08:00:00Z"
            result.write_text(json.dumps(payload))
            with self.assertRaisesRegex(DeliveryError, "before the configured"):
                build_request(
                    result, calendar, expected_trade_date="2026-09-04"
                )

    def test_refuses_manifest_for_an_unexpected_date(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "data") as directory:
            result, calendar = self.make_files(Path(directory))
            with self.assertRaisesRegex(DeliveryError, "does not match expected date"):
                build_request(
                    result, calendar, expected_trade_date="2026-09-05"
                )

    @patch("scripts.publish_eod.deliver")
    def test_stale_manifest_never_calls_delivery(self, mock_deliver):
        with tempfile.TemporaryDirectory(dir=ROOT / "data") as directory:
            root = Path(directory)
            result, calendar = self.make_files(root)
            args = [
                "publish_eod.py",
                "--result-manifest",
                str(result),
                "--calendar-path",
                str(calendar),
                "--expected-trade-date",
                "2026-09-05",
                "--api-url",
                "http://localhost:3001",
                "--token",
                "secret",
                "--out-dir",
                str(root / "delivery"),
            ]
            with patch("sys.argv", args), self.assertRaisesRegex(
                DeliveryError, "does not match expected date"
            ):
                main()
        mock_deliver.assert_not_called()

    @patch("scripts.publish_eod.time.sleep", return_value=None)
    def test_retries_transient_post_and_returns_receipt(self, _sleep):
        request_body = valid_request()
        session = FakeSession(
            [
                FakeResponse(200, {"data": None}),
                FakeResponse(503, {"error": {"code": "INTERNAL"}}),
                FakeResponse(201, {"data": valid_receipt()}),
            ]
        )
        receipt = deliver(
            request_body,
            api_url="http://localhost:3001",
            token="secret",
            session=session,
        )
        self.assertEqual(receipt["batch_id"], "b" * 64)
        self.assertEqual([call[0] for call in session.calls], ["GET", "POST", "POST"])

    def test_rejects_repeated_snapshot_before_posting(self):
        request_body = valid_request()
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    {"data": {"trade_date": "2026-09-03", "market_digest": "a" * 64}},
                )
            ]
        )
        with self.assertRaisesRegex(DeliveryError, "repeats the accepted snapshot"):
            deliver(
                request_body,
                api_url="http://localhost:3001",
                token="secret",
                session=session,
            )
        self.assertEqual(len(session.calls), 1)

    def test_replay_returns_existing_receipt_without_posting(self):
        session = FakeSession([FakeResponse(200, {"data": valid_receipt()})])

        receipt = deliver(
            valid_request(),
            api_url="http://localhost:3001",
            token="secret",
            session=session,
            prefer_existing_receipt=True,
        )

        self.assertEqual(receipt, valid_receipt())
        self.assertEqual([call[0] for call in session.calls], ["GET"])
        self.assertTrue(session.calls[0][1].endswith("/" + "b" * 64))

    def test_rejects_invalid_or_mismatched_receipt(self):
        session = FakeSession(
            [
                FakeResponse(200, {"data": None}),
                FakeResponse(201, {"data": {}}),
            ]
        )

        with self.assertRaisesRegex(DeliveryError, "batch_id does not match"):
            deliver(
                valid_request(),
                api_url="http://localhost:3001",
                token="secret",
                session=session,
            )

    def test_rejects_non_loopback_cleartext_url(self):
        session = FakeSession([])

        with self.assertRaisesRegex(DeliveryError, "must use HTTPS"):
            deliver(
                valid_request(),
                api_url="http://localhost.evil",
                token="secret",
                session=session,
            )

        self.assertEqual(session.calls, [])


class CommittedCalendarTests(unittest.TestCase):
    def test_latest_closed_session_handles_midnight_weekend_holiday_and_close(self):
        for stamp, expected in [
            ("2026-10-14T01:00:00+05:30", "2026-10-13"),
            ("2026-10-17T01:00:00+05:30", "2026-10-16"),
            ("2026-10-19T14:29:00+05:30", "2026-10-16"),
            ("2026-10-19T14:30:00+05:30", "2026-10-19"),
            ("2026-08-26T18:00:00+05:30", "2026-08-25"),
        ]:
            with self.subTest(stamp=stamp):
                self.assertEqual(latest_closed_trade_date(
                    ROOT / "config/trading_calendar.csv", now=datetime.fromisoformat(stamp)
                ), expected)

    def test_latest_closed_session_handles_2026_to_2027_rollover(self):
        for stamp, expected in [
            ("2027-01-01T01:34:26+05:30", "2026-12-31"),
            ("2027-01-01T18:00:00+05:30", "2026-12-31"),
            ("2027-01-04T14:29:00+05:30", "2026-12-31"),
            ("2027-01-04T14:30:00+05:30", "2027-01-04"),
            ("2027-01-15T18:00:00+05:30", "2027-01-14"),
        ]:
            with self.subTest(stamp=stamp):
                self.assertEqual(
                    latest_closed_trade_date(
                        ROOT / "config/trading_calendar.csv",
                        now=datetime.fromisoformat(stamp),
                    ),
                    expected,
                )

    def test_expired_calendar_is_not_used_to_publish_old_data(self):
        with self.assertRaisesRegex(DeliveryError, "calendar does not cover"):
            latest_closed_trade_date(ROOT / "config/trading_calendar.csv",
                                     now=datetime.fromisoformat("2028-01-03T18:00:00+05:30"))

    # The calendar daily_update.yml delivers with, read the way delivery reads it.
    def test_2026_calendar_closes_cse_holidays(self):
        calendar = ROOT / "config/trading_calendar.csv"
        self.assertEqual(
            load_calendar_entry(calendar, "2026-09-11")["source"],
            "CSE circular 07-10-2025",
        )
        with self.assertRaisesRegex(DeliveryError, "non-trading"):
            load_calendar_entry(calendar, "2026-08-26")

    def test_2027_calendar_covers_all_weekdays_and_closes_cse_holidays(self):
        calendar_path = ROOT / "config/trading_calendar.csv"
        holidays_2027 = [
            "2027-01-01",
            "2027-01-15",
            "2027-01-22",
            "2027-02-04",
            "2027-03-10",
            "2027-03-22",
            "2027-03-26",
            "2027-04-13",
            "2027-04-14",
            "2027-04-20",
            "2027-05-17",
            "2027-05-19",
            "2027-05-20",
            "2027-06-18",
            "2027-08-16",
            "2027-09-15",
            "2027-10-15",
            "2027-10-28",
            "2027-12-13",
        ]
        entry = load_calendar_entry(calendar_path, "2027-01-04")
        self.assertEqual(entry["source"], "CSE Holiday Calendar 2027 (cse.lk)")
        self.assertEqual(entry["verified_at"], "2027-01-01T00:00:00Z")

        for holiday in holidays_2027:
            with self.subTest(holiday=holiday):
                with self.assertRaisesRegex(DeliveryError, "non-trading"):
                    load_calendar_entry(calendar_path, holiday)

        df = pd.read_csv(calendar_path, dtype=str).fillna("")
        dates_all = df["date"].tolist()
        self.assertEqual(dates_all, sorted(dates_all))
        self.assertEqual(len(dates_all), len(set(dates_all)))

        rows_2027 = df.loc[df["date"].str.startswith("2027-")]
        dates_2027 = rows_2027["date"].tolist()
        expected_weekdays = [
            (date(2027, 1, 1) + timedelta(days=offset)).isoformat()
            for offset in range(365)
            if (date(2027, 1, 1) + timedelta(days=offset)).weekday() < 5
        ]
        self.assertEqual(len(dates_2027), 261)
        self.assertEqual(len(dates_2027), len(set(dates_2027)))
        self.assertTrue(all(date.fromisoformat(d).weekday() < 5 for d in dates_2027))
        self.assertEqual(dates_2027, expected_weekdays)

        trading_2027 = rows_2027.loc[rows_2027["is_trading_day"] == "true", "date"].tolist()
        closed_2027 = rows_2027.loc[rows_2027["is_trading_day"] == "false", "date"].tolist()
        self.assertEqual(len(trading_2027), 242)
        self.assertEqual(len(closed_2027), 19)
        self.assertEqual(closed_2027, holidays_2027)


if __name__ == "__main__":
    unittest.main()
