import unittest
from datetime import datetime, timedelta
from string import Formatter
from unittest.mock import patch

import phrases


class PhraseTests(unittest.TestCase):
    def setUp(self):
        history = patch.dict(phrases._recent, clear=True)
        history.start()
        self.addCleanup(history.stop)

    def test_catalog_is_unique_and_only_final_messages_mention_organizer(self):
        lines = []
        for stage, (regular, rare) in phrases.POOLS.items():
            self.assertTrue(regular and rare)
            for line in regular + rare:
                fields = [name for _, name, _, _ in Formatter().parse(line) if name is not None]
                self.assertEqual(fields, ["organizer"] if stage == "final" else [], line)
                lines.append(line)
        for pool in phrases.SPEED:
            self.assertTrue(pool)
            for line in pool:
                self.assertEqual(line.format(), line)
                lines.append(line)
        self.assertEqual(len({line.strip() for line in lines}), len(lines))

    @patch("phrases.random.random", return_value=0.05)
    def test_speed_boundaries(self, _roll):
        now = datetime(2026, 1, 1, 10)
        for index, minutes in enumerate((15, 60, 360, 1440)):
            for offset in (-1, 0):
                with self.subTest(minutes=minutes, offset=offset):
                    elapsed = timedelta(minutes=minutes, seconds=offset)
                    text = phrases.completed(1, 14, now, elapsed)
                    expected = phrases.SPEED[index + (offset == 0)]
                    self.assertTrue(any(line in text for line in expected), text)
                    self.assertIn(phrases.duration(elapsed), text)

    @patch("phrases.random.random", return_value=0.9)
    def test_retry_does_not_guess_duration(self, _roll):
        text = phrases.completed(1, 14, datetime(2026, 1, 1, 10))
        self.assertTrue(any(line in text for line in phrases.DONE))
        self.assertNotIn("Время сбора", text)

    def test_duration(self):
        for elapsed, expected in (
            (timedelta(seconds=59), "меньше минуты"),
            (timedelta(minutes=1), "1 мин"),
            (timedelta(minutes=61), "1 ч 1 мин"),
            (timedelta(days=1, hours=2, minutes=30), "1 день 2 ч"),
            (timedelta(days=4), "4 дня"),
            (timedelta(days=5), "5 дней"),
            (timedelta(days=11), "11 дней"),
            (timedelta(days=14), "14 дней"),
            (timedelta(days=21), "21 день"),
            (timedelta(days=22), "22 дня"),
            (timedelta(days=112), "112 дней"),
        ):
            with self.subTest(elapsed=elapsed):
                self.assertEqual(phrases.duration(elapsed), expected)

    def test_progress(self):
        for paid, total, filled, percent in (
            (0, 0, 0, 0),
            (10, 14, 7, 71),
            (11, 14, 8, 79),
            (19, 20, 9, 95),
            (14, 14, 10, 100),
        ):
            with self.subTest(paid=paid, total=total):
                bar, info = phrases.progress(paid, total).splitlines()
                self.assertEqual(bar, "🟩" * filled + "⬜" * (10 - filled))
                self.assertIn(f"{paid} из {total} · {percent}%", info)

    def test_rare_opening_keeps_payment_hint(self):
        with patch("phrases.random.random", side_effect=[0.0499, 0.05]):
            for pool in (phrases.START_RARE, phrases.START):
                text = phrases.started(1)
                self.assertTrue(any(line in text for line in pool))
                self.assertIn(phrases.PAYMENT_HINT, text)

    def test_short_pool_can_repeat_when_exhausted(self):
        with patch.dict(phrases.POOLS, start=(("only",), ("only",))):
            phrases.pick(1, "start")
            self.assertEqual(phrases.pick(1, "start"), "only")

    @patch.dict(phrases.POOLS, start=(("a", "b", "c", "d"), ("a", "b", "c", "d")))
    def test_three_recent_lines_are_excluded_per_chat_and_stage(self):
        with patch("phrases.random.random", return_value=0), patch(
            "phrases.random.choice", side_effect=lambda choices: choices[0]
        ):
            lines = [phrases.pick(1, "start") for _ in range(5)]
            self.assertEqual(len(set(lines[:4])), 4)
            self.assertEqual(lines[4], lines[0])
            self.assertEqual(phrases.pick(2, "start"), lines[0])
            for _ in range(4):
                phrases.pick(1, "gentle")
            self.assertEqual(phrases.pick(1, "start"), lines[1])
