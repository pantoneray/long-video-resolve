"""Regression tests for the Cantonese two-line title badge."""
import unittest
from pathlib import Path

from template_schema import read, validate_data


class CantoneseBadge(unittest.TestCase):
    def sample(self, code='yue', count=2):
        data = read(Path(__file__).with_name('example.json'))
        data.update(locale=code, language='粤语' if code == 'yue' else '西班牙语')
        data['badge'] = data['badge'][:count]
        return data

    def test_only_cantonese_accepts_two_lines(self):
        validate_data(self.sample(), 'yue')
        for code in ('es', 'ar', 'sv'):
            with self.subTest(code=code), self.assertRaises(ValueError):
                validate_data(self.sample(code), code)

    def test_three_lines_still_valid(self):
        for code in ('es', 'yue'):
            validate_data(self.sample(code, 3), code)

    def test_invalid_counts(self):
        for count in (0, 1, 4):
            data = self.sample()
            data['badge'] = [data['badge'][0]] * count
            with self.assertRaises(ValueError):
                validate_data(data, 'yue')

    def test_course_override_is_scoped_and_validated(self):
        lines = ['翻譯及口形由AI生成', '內容及場景均屬真實']
        validate_data(dict(self.sample(), course_badge_text=lines), 'yue')
        for code, count, value in [('es', 3, lines), ('yue', 3, lines),
                                   ('yue', 2, lines[:1]), ('yue', 2, ['', 'x']),
                                   ('yue', 2, ['x', 'a\nb'])]:
            with self.subTest(code=code, count=count, value=value), self.assertRaises(ValueError):
                validate_data(dict(self.sample(code, count), course_badge_text=value), code)
