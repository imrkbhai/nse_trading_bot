import unittest
from datetime import date

from dashboard.app import create_app
from market.nse_participants import ParticipantFileMissing, ParticipantOIService, parse_participant_oi

HEADER = ("Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short       ,"
          "Option Index Call Long,Option Index Put Long,Option Index Call Short,Option Index Put Short,"
          "Option Stock Call Long,Option Stock Put Long,Option Stock Call Short,Option Stock Put Short,"
          "Total Long Contracts      ,Total Short Contracts")


def participant_csv(day: date, fii_index_long: int = 45046, fii_call_long: int = 508221) -> str:
    return "\n".join([
        f'""Participant wise Open Interest (no. of contracts) in Equity Derivatives as on {day:%b %d, %Y}"",,,,,,,,,,,,,,',
        HEADER,
        "Client,153321,84107,3192248,257777,2251626,2063144,2220232,2419640,2048026,810386,1096456,916339,10518751,6994550",
        "DII,49735,29043,330271,4527145,10865,56066,1246,1764,8801,44889,451540,21876,500627,5032614",
        f"FII,{fii_index_long},131534,3514719,2562148,{fii_call_long},679632,545489,428531,233100,275581,306109,231518,5256299,4205329",
        "Pro,39506,42924,717139,407307,686780,709572,690525,658480,957337,876065,1393159,837188,3986399,4029583",
        "TOTAL,287608,287608,7754377,7754377,3457492,3508414,3457492,3508414,3247264,2006921,3247264,2006921,20262076,20262076",
    ])


class ParticipantParsingTests(unittest.TestCase):
    def test_parses_nse_file_and_derives_net_positions(self):
        parsed = parse_participant_oi(participant_csv(date(2026, 12, 8)))

        self.assertEqual(parsed["as_of"], "2026-12-08")
        self.assertEqual(set(parsed["participants"]), {"FII", "DII", "Pro", "Client"})
        fii = parsed["participants"]["FII"]
        self.assertEqual(fii["fut_stk_short"], 2562148)            # header cell had trailing spaces
        self.assertEqual(fii["fut_idx_net"], 45046 - 131534)
        self.assertEqual(fii["fut_idx_long_pct"], round(45046 / (45046 + 131534) * 100, 2))
        self.assertEqual(fii["opt_idx_call_net"], 508221 - 545489)
        self.assertEqual(fii["opt_idx_put_net"], 679632 - 428531)

    def test_rejects_files_without_the_expected_layout(self):
        with self.assertRaisesRegex(ValueError, "Client Type"):
            parse_participant_oi("<html>not found</html>")
        missing_row = "\n".join(line for line in participant_csv(date(2026, 12, 8)).splitlines() if not line.startswith("DII"))
        with self.assertRaisesRegex(ValueError, "DII"):
            parse_participant_oi(missing_row)


class ParticipantHistoryTests(unittest.TestCase):
    def setUp(self):
        # Wed 9 Dec has no file yet; Sat/Sun are skipped without requests.
        self.files = {
            date(2026, 12, 8): participant_csv(date(2026, 12, 8), fii_index_long=50000, fii_call_long=510000),
            date(2026, 12, 7): participant_csv(date(2026, 12, 7), fii_index_long=45000, fii_call_long=500000),
            date(2026, 12, 4): participant_csv(date(2026, 12, 4), fii_index_long=40000, fii_call_long=490000),
        }
        self.requested = []

        def fetch(day):
            self.requested.append(day)
            if day not in self.files:
                raise ParticipantFileMissing(day.isoformat())
            return self.files[day]

        self.service = ParticipantOIService(fetch_text=fetch, today=lambda: date(2026, 12, 9))

    def test_history_returns_latest_sessions_with_day_on_day_changes(self):
        history = self.service.history(2)

        self.assertEqual([s["date"] for s in history["sessions"]], ["2026-12-07", "2026-12-08"])
        self.assertEqual(history["latest"]["date"], "2026-12-08")
        fii = history["latest"]["participants"]["FII"]
        self.assertEqual(fii["fut_idx_net_chg"], 5000)
        self.assertEqual(fii["opt_idx_call_net_chg"], 10000)
        # The oldest row shown still has a change, from the extra session fetched behind it.
        self.assertEqual(history["sessions"][0]["participants"]["FII"]["fut_idx_net_chg"], 5000)
        self.assertNotIn(date(2026, 12, 6), self.requested)       # weekend skipped

    def test_published_sessions_are_cached_and_validation_is_enforced(self):
        self.service.history(2)
        first_requests = len(self.requested)
        self.service.history(2)
        self.assertEqual(len(self.requested), first_requests)      # today's 404 is retried only after a delay
        for bad in (0, 61, True):
            with self.assertRaises(ValueError):
                self.service.history(bad)

    def test_route_serves_history_and_validates_days(self):
        client = create_app(participant_oi=self.service).test_client()
        response = client.get("/api/market/fii-dii/participants?days=2")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["latest"]["date"], "2026-12-08")
        self.assertEqual(client.get("/api/market/fii-dii/participants?days=abc").status_code, 400)
        self.assertEqual(client.get("/api/market/fii-dii/participants?days=999").status_code, 400)

        page = client.get("/fii-dii").get_data(as_text=True)
        self.assertIn("F&amp;O positions by participant", page)
        self.assertIn("/api/market/fii-dii/participants", page)


if __name__ == "__main__":
    unittest.main()
