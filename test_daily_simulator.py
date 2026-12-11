import sqlite3
import re
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from daily_simulator import DailySimulator, EASTERN, research, session
from daily_news import discover_articles, read_feed, TRENDS


class DailySimulatorTests(unittest.TestCase):
    def test_trending_feed_extracts_linked_stories(self):
        xml = b"""<rss xmlns:ht="urn:trends"><channel><item><title>search topic</title>
            <pubDate>Thu, 03 Dec 2026 09:00:00 GMT</pubDate><ht:news_item>
            <ht:news_item_title>Example expands capacity</ht:news_item_title>
            <ht:news_item_url>https://example.org/story</ht:news_item_url></ht:news_item>
            </item></channel></rss>"""
        with patch("daily_news.requests.get") as get:
            get.return_value.content = xml
            _, rows, error = read_feed((TRENDS, "https://example.org/feed"))
        self.assertFalse(error)
        self.assertEqual([r["title"] for r in rows], ["Example expands capacity"])
        self.assertTrue(rows[0]["trend_time"])

    def test_yahoo_quote_uses_market_timestamp_and_price(self):
        stamp = datetime(2026, 12, 3, 9, 31, tzinfo=EASTERN)
        with tempfile.TemporaryDirectory() as directory, patch("daily_simulator.yf.Ticker") as ticker:
            sim = DailySimulator(Path(directory) / "test.db")
            ticker.return_value.history.return_value.empty = False
            ticker.return_value.history_metadata = dict(instrumentType="EQUITY", currency="USD",
                                                       regularMarketTime=stamp, regularMarketPrice=126.5)
            self.assertEqual(sim.quote("NEW", stamp.timestamp()), (stamp.timestamp(), 126.5))

    def test_market_wide_discovery_deduplicates_and_enriches_new_tickers(self):
        directory = ({"XYZ", "NEW"}, {"example": {"XYZ"}}, re.compile("example"))
        row = dict(title="Example expands capacity", summary="", publisher="Press",
                   url="", tags="Example (NASDAQ:NEW)", stamp=1, source="Trending business")
        def feed(item):
            return item[0], [dict(row, source=item[0])], ""
        with patch("daily_news.listing_names", return_value=directory), patch(
                "daily_news.read_feed", side_effect=feed), patch(
                "daily_news.yahoo_news", side_effect=lambda s, now: (s, [], "")) as yahoo:
            articles, note = discover_articles()
        self.assertEqual({a["symbol"] for a in articles}, {"XYZ", "NEW"})
        self.assertEqual(len(articles), 2)
        self.assertEqual(yahoo.call_count, 2)
        self.assertIn("Most popular: 1 items", note)

    def test_freezes_research_prices_and_settles_on_restart(self):
        def stamp(hour, minute):
            return datetime(2026, 11, 27, hour, minute, tzinfo=EASTERN).timestamp()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            sim = DailySimulator(path)
            ranks = [dict(symbol="AAPL", score=70, articles=[])]
            with patch("daily_simulator.research", return_value=(ranks, "ok")) as lookup:
                sim.step(lambda: stamp(9, 2))
                with patch.object(sim, "quote", return_value=(stamp(9, 29), 95)):
                    sim.step(lambda: stamp(9, 30))
                with patch.object(sim, "quote", return_value=(stamp(9, 31), 750)):
                    sim.step(lambda: stamp(9, 31))
                    sim.step(lambda: stamp(9, 31))
                with patch.object(sim, "quote", return_value=(stamp(12, 59), 770)):
                    sim.step(lambda: stamp(12, 59))
                with patch.object(DailySimulator, "close_price", return_value=780):
                    DailySimulator(path).step(lambda: stamp(14, 0))
                lookup.assert_called_once()
            with closing(sqlite3.connect(path)) as db:
                rows = db.execute("SELECT shares,entry,mark,closed FROM daily_positions").fetchall()
            self.assertEqual(rows, [(0.666666, 750, 780, stamp(13, 0))])
            snapshot = DailySimulator(path).snapshot()
            history = snapshot["equity_history"]
            self.assertEqual(len(history), 4)
            self.assertEqual(history[0]["value"], 500)
            self.assertAlmostEqual(history[2]["value"], 513.33332)
            self.assertEqual(history[-1]["value"], snapshot["equity"])
            self.assertAlmostEqual(snapshot["equity"], 519.99998)

    def test_daily_paper_only_allocates_to_positive_scores(self):
        now = datetime(2026, 12, 3, 9, 31, tzinfo=EASTERN)
        with tempfile.TemporaryDirectory() as directory:
            sim = DailySimulator(Path(directory) / "test.db")
            ranks = [dict(symbol="UP", score=75), dict(symbol="DOWN", score=-80)]
            with patch("daily_simulator.research",return_value=(ranks,"ok")), patch.object(
                    sim,"quote",return_value=(now.timestamp(),50)):
                sim.step(lambda: now.timestamp())
            with patch.object(sim,"close_price",side_effect=lambda s, day: 55 if s=="UP" else 40):
                sim.step(lambda: now.replace(hour=16).timestamp())
            with closing(sim.connect()) as db:
                shares = dict(db.execute("SELECT symbol,shares FROM daily_positions WHERE closed IS NOT NULL"))
            self.assertEqual(shares, {"UP":10})
            self.assertEqual(sim.snapshot()["equity"],550)

    def test_stop_exits_at_observed_gap_and_stays_closed(self):
        now = datetime(2026, 12, 3, 9, 31, tzinfo=EASTERN).timestamp()
        with tempfile.TemporaryDirectory() as directory:
            sim = DailySimulator(Path(directory) / "test.db")
            ranks = [dict(symbol="UP", score=75)]
            for offset, mark in [(0,100), (60,90.01), (120,87), (180,105)]:
                tick = now + offset
                with patch("daily_simulator.research", return_value=(ranks,"ok")), patch.object(sim,"quote",return_value=(tick,mark)):
                    sim.step(lambda: tick)
            with closing(sim.connect()) as db:
                self.assertEqual(tuple(db.execute("SELECT mark,closed FROM daily_positions").fetchone()), (87,now+120))

    def test_market_closures(self):
        self.assertIsNone(session(date(2026, 11, 26)))
        self.assertIsNone(session(date(2026, 7, 3)))
        self.assertEqual(session(date(2027, 12, 31))[1].hour, 16)

    def test_late_start_skips_research_and_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            sim = DailySimulator(Path(directory) / "test.db")
            noon = datetime(2026, 12, 3, 12, tzinfo=EASTERN).timestamp()
            with patch("daily_simulator.research") as lookup:
                sim.step(lambda: noon)
                lookup.assert_not_called()
            self.assertEqual(sim.snapshot()["positions"], [])

    def test_ranking_and_sources(self):
        articles = [dict(article_id=str(i), symbol=s, title="Headline", published_at="now",
                         publisher="Publisher", source="Most popular", url="") for i, s in enumerate(["A","A","B","C"])]
        scores = {str(i): {"score": v} for i, v in enumerate([70, 10, 60, -10])}
        with patch("daily_simulator.discover_articles", return_value=(articles, "ok")), patch("daily_simulator.earnings_and_financials_score", return_value=0), patch("daily_simulator.sector_trend", return_value=0), patch(
                "daily_simulator.score_articles", return_value=scores):
            ranks, _ = research()
        self.assertEqual([(r["symbol"], r["score"]) for r in ranks], [("B",18), ("A",12)])
        self.assertEqual(len(ranks[1]["articles"]), 2)

    def test_large_batch_scores_every_distinct_headline_before_selecting_positions(self):
        articles = [dict(article_id=str(i), symbol=f"STK{i % 40}", title=f"Story {i}",
                         publisher="Publisher", source="Earnings", published_at="", url="")
                    for i in range(1200)]
        def score(batch):
            self.assertEqual(len(batch), 1200)
            return {row["article_id"]: {"score": int(row["symbol"][3:]) - 3} for row in batch}
        with patch("daily_simulator.discover_articles", return_value=(articles, "coverage")), patch("daily_simulator.earnings_and_financials_score", return_value=0), patch("daily_simulator.sector_trend", return_value=0), patch(
                "daily_simulator.score_articles", side_effect=score):
            ranked, note = research()
        self.assertEqual([r["symbol"] for r in ranked], ["STK39","STK38","STK37","STK36","STK35"])
        self.assertEqual([r["side"] for r in ranked], ["Long"] * 5)
        self.assertIn("1200 headlines across 40 stocks", note)
