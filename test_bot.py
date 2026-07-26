"""Тесты парсера и генератора."""

import os
import shutil
import subprocess
import tempfile
import unittest

from confirm import ConfirmSession
from generator import (
    generate_comment,
    goal_to_seconds,
    goal_to_timestamp,
    goal_video_minute,
    minute_to_seconds,
    render_comment,
    seconds_to_timestamp,
)
from image_parser import _half_from_minute, _parse_goals_from_text
from image_generator import generate_match_image
from output import build_comment_output
from parser import Goal, Half, MatchResult, extract_youtube_urls, parse_match_results
from video import LocalVideo, VideoError, extract_frame, probe_duration


EXAMPLE_TEXT = """FC Kucha 3:6 FC Serega United

15' Filipp PlusMinus (Sandro Karchava)
22' Filipp PlusMinus (Dima Semin)
40' Bobeeo — Sandro Karchava (автогол)

Evgensky 11', 20', 31'
Andrei Tereshkov 33'
Egor Levin 20', 49' (Levan Kviki)"""

PAKUTA_TEXT = """YFC Pakuta 6:2 City United FC

4' David Benidze (Vova Orange)
8' Vova Orange (David Benidze)
18' Luka Kaladze (Arthur Parkour)
23' Arthur Parkour (Luka Kaladze)
38' Arman (David Benidze)
45' Luka Kaladze (Arthur Parkour)

6' Efim Tarasenko (Danya Shangin)
20' Efim Tarasenko (Danya Shangin)"""


class ParserTests(unittest.TestCase):
    def test_parse_example_match(self) -> None:
        match = parse_match_results(EXAMPLE_TEXT)
        self.assertEqual(match.home_team, "FC Kucha")
        self.assertEqual(match.away_team, "FC Serega United")
        self.assertEqual(match.score_home, 3)
        self.assertEqual(match.score_away, 6)
        self.assertEqual(len(match.goals), 9)

    def test_first_half_goals_count(self) -> None:
        match = parse_match_results(EXAMPLE_TEXT)
        first = [g for g in match.goals if g.half.value == 1]
        second = [g for g in match.goals if g.half.value == 2]
        self.assertEqual(len(first), 2)  # 15', 22' (40' > 25 → 2-й тайм)
        self.assertEqual(len(second), 7)

    def test_team_sides_pakuta(self) -> None:
        match = parse_match_results(PAKUTA_TEXT)
        home = [g for g in match.goals if g.side == "home"]
        away = [g for g in match.goals if g.side == "away"]
        self.assertEqual(len(home), 6)
        self.assertEqual(len(away), 2)

    def test_extract_youtube_url_variants(self) -> None:
        urls = extract_youtube_urls(
            "https://youtu.be/first_id https://www.youtube.com/shorts/second_id"
        )
        self.assertEqual(
            urls,
            [
                "https://youtu.be/first_id",
                "https://www.youtube.com/shorts/second_id",
            ],
        )


HALF_FORMAT_TEXT = """1-й тайм

6' Олег Степанов (Дима Дидимер)
13' Серго (Дима Дидимер)
16' Женя Ответра
20' Женя Ответра
21' Женя Ответра (Олег Степанов)
30' Миша Юров (Сандро Карчава)
33' Олег Степанов (Женя Ответра)
35' Соута
40' Александр Косенков (Андрей Раб)

2-й тайм

41' Александр Косенков
48' Александр Косенков"""


class ImageParserTests(unittest.TestCase):
    def test_parse_goal_line(self) -> None:
        self.assertEqual(_parse_goals_from_text("6' Олег Степанов (Дима Дидимер)", "home")[0].minute, 6)

    def test_reject_noise(self) -> None:
        goals = _parse_goals_from_text("8' 2 KUCHA 41' Aleksandr Kosenkov", "away")
        self.assertEqual(len(goals), 1)
        self.assertEqual(goals[0].minute, 41)
        self.assertIn("Kosenkov", goals[0].scorer)
        self.assertEqual(_parse_goals_from_text("0' Aleksandr K senk v", "home"), [])

    def test_split_merged_goals(self) -> None:
        text = "40' Aleksandr Kosenkov (Andrei Rab) 41' Aleksandr Kosenkov"
        goals = _parse_goals_from_text(text, "home")
        self.assertEqual(len(goals), 2)
        self.assertEqual(goals[1].minute, 41)

    def test_split_goals_with_ocr_homoglyph_minute(self) -> None:
        # OCR читает минуту 33' как 3З' (кириллическая З) — гол не должен
        # приклеиваться к предыдущему забившему.
        text = "21' Zhenya Otvetra (Oleg Slepanov) 3З' Slepanov"
        goals = _parse_goals_from_text(text, "home")
        self.assertEqual(len(goals), 2)
        self.assertEqual(goals[0].minute, 21)
        self.assertEqual(goals[0].scorer, "Zhenya Otvetra (Oleg Slepanov)")
        self.assertEqual(goals[1].minute, 33)
        self.assertEqual(goals[1].half, Half.SECOND)

    def test_extract_ocr_texts_formats(self) -> None:
        from image_parser import _extract_ocr_texts

        three = [([[0, 0], [1, 0], [1, 1], [0, 1]], "Goal", 0.9)]
        two = [[[[0, 0], [1, 0], [1, 1], [0, 1]], "Goal"]]
        self.assertEqual(_extract_ocr_texts(three), ["Goal"])
        self.assertEqual(_extract_ocr_texts(two), ["Goal"])

        self.assertEqual(_half_from_minute(21), Half.FIRST)
        self.assertEqual(_half_from_minute(41), Half.SECOND)


class HalfFormatTests(unittest.TestCase):
    def test_parse_half_sections(self) -> None:
        match = parse_match_results(HALF_FORMAT_TEXT)
        self.assertEqual(len(match.goals), 11)
        first = [g for g in match.goals if g.half == Half.FIRST]
        second = [g for g in match.goals if g.half == Half.SECOND]
        self.assertEqual(len(first), 9)
        self.assertEqual(len(second), 2)
        self.assertEqual(second[0].minute, 41)
        self.assertEqual(second[1].minute, 48)

    def test_half_format_youtube_timestamps(self) -> None:
        match = parse_match_results(HALF_FORMAT_TEXT)
        comment = generate_comment(match, "https://youtu.be/a", "https://youtu.be/b")
        self.assertIn("5:50 — Олег Степанов", comment)
        self.assertIn("39:50 — Александр Косенков (Андрей Раб)", comment)
        self.assertIn("15:50 — Александр Косенков", comment)
        self.assertIn("22:50 — Александр Косенков", comment)
        self.assertNotIn("40:50", comment)

    def test_second_half_video_minute(self) -> None:
        match = parse_match_results(HALF_FORMAT_TEXT)
        second = [g for g in match.goals if g.half == Half.SECOND]
        self.assertEqual(goal_video_minute(second[0]), 16)  # 41' → 16' видео
        self.assertEqual(goal_to_timestamp(second[0]), "15:50")


    def test_timestamp_offset(self) -> None:
        self.assertEqual(minute_to_seconds(15), 15 * 60 - 10)
        self.assertEqual(seconds_to_timestamp(650), "10:50")

    def test_generate_comment_contains_links(self) -> None:
        match = parse_match_results(EXAMPLE_TEXT)
        first_half_url = "https://www.youtube.com/watch?v=AAAA1111"
        second_half_url = "https://www.youtube.com/watch?v=BBBB2222"
        comment = generate_comment(
            match,
            first_half_url,
            second_half_url,
        )
        self.assertIn("FC Kucha 3:6 FC Serega United", comment)
        self.assertIn(f"1-й тайм\n{first_half_url}", comment)
        self.assertIn(f"2-й тайм\n{second_half_url}", comment)
        self.assertIn("14:50 — Filipp PlusMinus", comment)
        self.assertIn("10:50 — Evgensky", comment)
        self.assertNotIn("15'", comment)

    def test_build_comment_output_has_no_image(self) -> None:
        match = parse_match_results(EXAMPLE_TEXT)
        output = build_comment_output(
            match,
            "https://youtu.be/AAAA1111",
            "https://youtu.be/BBBB2222",
        )
        self.assertIsNone(output.image_png)
        self.assertIn("https://youtu.be/AAAA1111", output.caption)

    def test_generate_match_image(self) -> None:
        match = parse_match_results(PAKUTA_TEXT)
        png = generate_match_image(match)
        self.assertTrue(png.startswith(b"\x89PNG"))


class _FakeSource:
    """Заглушка источника кадров для проверки логики ConfirmSession."""

    def __init__(self) -> None:
        self.calls: list[float] = []
        self.closed = False

    def frame_at(self, seconds: float) -> bytes:
        self.calls.append(seconds)
        return b"\xff\xd8fake-jpeg"

    def duration(self):
        return None

    def close(self) -> None:
        self.closed = True


class ConfirmSessionLogicTests(unittest.TestCase):
    def _session(self):
        goals = [
            Goal(minute=3, scorer="First Scorer", half=Half.FIRST),
            Goal(minute=41, scorer="Second Scorer", half=Half.SECOND),
        ]
        first, second = _FakeSource(), _FakeSource()
        return ConfirmSession(goals, first, second), first, second

    def test_candidates_and_routing(self) -> None:
        session, first, second = self._session()
        self.assertEqual(session.total(), 2)
        self.assertEqual(session.current().seconds, goal_to_seconds(session.current().goal))
        session.frame()
        self.assertEqual(first.calls, [3 * 60 - 10])  # 1-й тайм -> first source
        self.assertEqual(second.calls, [])

    def test_nudge_and_confirm_flow(self) -> None:
        session, first, second = self._session()
        session.nudge(-5)
        session.nudge(1)
        self.assertEqual(session.current().seconds, 3 * 60 - 10 - 4)
        self.assertFalse(session.confirm())  # ещё есть 2-й гол
        self.assertEqual(session.current().goal.minute, 41)
        session.frame()
        self.assertEqual(second.calls, [(41 - 25) * 60 - 10])  # 2-й тайм -> second source
        self.assertTrue(session.confirm())  # последний
        self.assertTrue(session.done())
        results = session.results()
        self.assertEqual(results[0].seconds, 3 * 60 - 10 - 4)
        self.assertEqual(results[1].seconds, (41 - 25) * 60 - 10)

    def test_nudge_clamped_at_zero(self) -> None:
        session, _first, _second = self._session()
        for _ in range(1000):
            session.nudge(-5)
        self.assertEqual(session.current().seconds, 0)

    def test_close_closes_sources(self) -> None:
        session, first, second = self._session()
        session.close()
        self.assertTrue(first.closed)
        self.assertTrue(second.closed)


class RenderCommentTests(unittest.TestCase):
    def test_render_uses_confirmed_seconds(self) -> None:
        match = MatchResult(
            home_team="FC A",
            away_team="FC B",
            score_home=1,
            score_away=1,
            goals=[
                Goal(minute=3, scorer="First Scorer", half=Half.FIRST),
                Goal(minute=41, scorer="Second Scorer", half=Half.SECOND),
            ],
        )
        comment = render_comment(
            match,
            "https://youtu.be/AAA",
            "https://youtu.be/BBB",
            [(match.goals[0], 170), (match.goals[1], 950)],
        )
        self.assertIn("FC A 1:1 FC B", comment)
        self.assertIn("1-й тайм\nhttps://youtu.be/AAA", comment)
        self.assertIn("2:50 — First Scorer", comment)
        self.assertIn("2-й тайм\nhttps://youtu.be/BBB", comment)
        self.assertIn("15:50 — Second Scorer", comment)

    def test_render_rejects_bad_url(self) -> None:
        match = MatchResult(None, None, None, None, [Goal(3, "X", Half.FIRST)])
        with self.assertRaises(ValueError):
            render_comment(match, "not-a-url", "https://youtu.be/BBB", [(match.goals[0], 10)])


def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg не установлен")
class VideoFrameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._dir = tempfile.mkdtemp(prefix="timecoder_test_")
        cls.video = os.path.join(cls._dir, "test.mp4")
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=120:size=320x240:rate=10",
                "-pix_fmt", "yuv420p", cls.video,
            ],
            check=True,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls._dir, ignore_errors=True)

    def test_extract_frame_returns_jpeg(self) -> None:
        frame = extract_frame(self.video, 4.0)
        self.assertTrue(frame.startswith(b"\xff\xd8"))  # JPEG magic
        self.assertGreater(len(frame), 500)

    def test_extract_frame_missing_file(self) -> None:
        with self.assertRaises(VideoError):
            extract_frame(os.path.join(self._dir, "nope.mp4"), 1.0)

    def test_probe_duration(self) -> None:
        dur = probe_duration(self.video)
        self.assertIsNotNone(dur)
        self.assertAlmostEqual(dur, 120.0, delta=2.0)

    def test_confirm_session_with_real_video(self) -> None:
        # Гол на 1-й минуте -> кандидат 50с (в пределах 120-секундного видео).
        goals = [Goal(minute=1, scorer="Real Scorer", half=Half.FIRST)]
        source = LocalVideo(self.video)
        session = ConfirmSession(goals, source, LocalVideo(self.video))
        self.assertEqual(session.current().seconds, 50)
        frame = session.frame()
        self.assertTrue(frame.startswith(b"\xff\xd8"))
        session.nudge(5)
        self.assertEqual(session.current().seconds, 55)
        frame2 = session.frame()
        self.assertTrue(frame2.startswith(b"\xff\xd8"))
        self.assertTrue(session.confirm())


if __name__ == "__main__":
    unittest.main()
