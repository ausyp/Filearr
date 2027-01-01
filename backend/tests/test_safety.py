import os
import tempfile
import unittest
from unittest.mock import patch

from backend.core.safety import evaluate_safety, extract_filename_language
from backend.core.language import get_refined_language


class TestSafety(unittest.TestCase):
    def test_sample_file_is_rejected(self):
        fd, sample_path = tempfile.mkstemp(suffix='.Sample.mkv')
        os.close(fd)
        try:
            allowed, reason, _ = evaluate_safety(sample_path)
            self.assertFalse(allowed)
            self.assertEqual(reason, "Sample file")
        finally:
            os.unlink(sample_path)

    def test_small_file_is_rejected(self):
        with tempfile.NamedTemporaryFile(suffix=".mkv") as f:
            f.write(b"x" * 1024)
            f.flush()
            with patch('backend.core.safety.guessit', return_value={'title': 'Some Movie', 'year': 2020}):
                allowed, reason, _ = evaluate_safety(f.name)
            self.assertFalse(allowed)
            self.assertEqual(reason, "Too small to be full movie")

    @patch('backend.core.safety.os.path.getsize', return_value=400 * 1024 * 1024)
    def test_no_year_rejected(self, _):
        with patch('backend.core.safety.guessit', return_value={'title': 'Random Stuff'}):
            allowed, reason, _ = evaluate_safety('/tmp/Random.Stuff.mkv')
        self.assertFalse(allowed)
        self.assertEqual(reason, "No year in filename")

    @patch('backend.core.safety.os.path.getsize', return_value=400 * 1024 * 1024)
    def test_single_character_title_rejected(self, _):
        with patch('backend.core.safety.guessit', return_value={'title': 'X', 'year': 2020}):
            allowed, reason, _ = evaluate_safety('/tmp/X.2020.mkv')
        self.assertFalse(allowed)
        self.assertEqual(reason, "Suspicious short title")

    @patch('backend.core.safety.os.path.getsize', return_value=400 * 1024 * 1024)
    def test_short_real_titles_allowed(self, _):
        for title in ("Gu", "Spa", "Cup", "Haal"):
            with patch('backend.core.safety.guessit', return_value={'title': title, 'year': 2024}):
                allowed, reason, _ = evaluate_safety(f'/tmp/{title}.2024.mkv')
            self.assertTrue(allowed, f"{title}: {reason}")

    @patch('backend.core.safety.os.path.getsize', return_value=400 * 1024 * 1024)
    def test_year_after_non_breaking_space(self, _):
        allowed, reason, guess = evaluate_safety('/tmp/_Prathichaya_2026\xa0Malayalam_HQ_HDRip_1080p_x264_DD+5_1.mkv')
        self.assertTrue(allowed, reason)
        self.assertEqual((guess['title'], guess['year']), ('Prathichaya', 2026))

    @patch('backend.core.safety.os.path.getsize', return_value=400 * 1024 * 1024)
    def test_uploader_tag_dropped(self, _):
        allowed, reason, guess = evaluate_safety('/tmp/@manamoviesmowa_Varsham_2004_Telugu_True_HDRip_1080p_x265_HEVC_ DD5.mkv')
        self.assertTrue(allowed, reason)
        self.assertEqual((guess['title'], guess['year']), ('Varsham', 2004))

    @patch('backend.core.language.detect_language', return_value='eng')
    def test_filename_language_priority(self, _):
        filename_lang = extract_filename_language('Businessman.Tamil.2012.mkv')
        lang = get_refined_language('/tmp/Businessman.Tamil.2012.mkv', {'original_language': 'en'}, filename_lang=filename_lang)
        self.assertEqual(lang, 'tam')


if __name__ == '__main__':
    unittest.main()
