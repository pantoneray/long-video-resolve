"""Regression checks for the RC19 .29-dev.17 localized overlay revisions."""
import unittest
from pathlib import Path

from PIL import Image

from fine_title_headless import Line, fit_block
import fine_flying_titles as titles
import json


class LocalizedTitleTests(unittest.TestCase):
    def test_multiterm_indonesian_qa_fits_without_changing_date(self):
        rules = json.loads((titles.ASSETS.parent/'layout-constraints.json').read_text('utf8'))['left']
        widths = {'BSA · New York': 183, 'Sesi tanya jawab': 186, '19 Nov 2017': 145}
        def measure(line):
            w = widths[line.text] + round((len(line.text)-1)*line.spacing)
            return 32, 32, 32+w, 32+int(line.size*.70)
        fields = {key:[Line(text, 'Test', 37.192 if key=='topic' else 29.231, 0, 400)]
                  for key,text in zip(('topic','venue','date'), widths)}
        for locale, kind, right in [('id','target_course',397),('id','chinese_course',351),
                                    ('fr','target_course',351)]:
            layout = dict(headless_rc19_layout=True, locale=locale, content_category='qa', rc19_left=rules)
            placed, rows, _ = fit_block(kind,fields,1920,1080,measure,layout)
            self.assertEqual(rows[0][::2],[50,right])
            self.assertEqual(rows[1][::2],[50,397])
            self.assertEqual(placed[2][1].size,37.192)
            self.assertEqual(placed[1][4][0]-placed[0][4][2],16)
        self.assertEqual(rules['max_width_expansion'],1.65)
        # A legal 1.65x fit should keep the original two-pixel rounding allowance.
        widths['BSA · New York'] = 280
        layout.update(locale='id')
        _, rows, _ = fit_block('target_course',fields,1920,1080,measure,layout)
        self.assertEqual(rows[0][2],399)
        self.assertEqual(rows[1][2],399)

    def test_metadata_baseline_follows_font_not_ink_bottom(self):
        rules = json.loads((titles.ASSETS.parent/'layout-constraints.json').read_text('utf8'))['left']
        fields = {k: [Line(t, 'Test', size, 0, 400)]
                  for k,t,size in [('topic','University',32),('venue','Fragerunde',24),('date','19 Nov',24)]}
        for locale in ('de','fr','it','tr','id','mg','mn'):
            for category in ('qa','lecture'):
                for descender in (0, 4, 5, -3):
                    with self.subTest(locale=locale, category=category, descender=descender):
                        def measure(line):
                            return {'University':(32,34,340,60), 'Fragerunde':(32,36,182,54+descender),
                                    '19 Nov':(32,37,142,54)}[line.text]
                        layout = dict(headless_rc19_layout=True, locale=locale,
                                      content_category=category, rc19_left=rules)
                        placed, rows, _ = fit_block('target_course',fields,1920,1080,measure,layout)
                        label,date = placed[:2]
                        self.assertEqual(label[3],date[3])
                        self.assertEqual(label[4][3]-date[4][3],descender)
                        self.assertEqual(rows[1][3],rules['max_bottom_px'])
                        self.assertEqual(rows[1][::2],rows[0][::2])

    def test_qa_metadata_drop_is_local_and_scales_with_height(self):
        import fine_title_headless as title
        from fine_title_geometry import fixed_geometry
        from types import SimpleNamespace
        rules = json.loads((titles.ASSETS.parent/'layout-constraints.json').read_text('utf8'))['left']
        fields = {k: [Line(t, 'Test', size, 0, 400)]
                  for k,t,size in [('topic','University',32),('venue','Label',24),('date','19 Nov',24)]}
        with fixed_geometry(title, SimpleNamespace()):
            for scale in (1, 2):
                def measure(line):
                    w,h = {'University':(308,26), 'Label':(150,22), '19 Nov':(110,17)}[line.text]
                    return 32,32,32+w*scale,32+h*scale
                for locale in ('id','mn','mg','fr'):
                    for kind in ('target_course','chinese_course'):
                        for category in ('qa','lecture'):
                            with self.subTest(locale=locale,kind=kind,category=category,scale=scale):
                                layout = dict(headless_rc19_layout=True, locale=locale,
                                              content_category=category, rc19_left=rules)
                                placed, rows, bar = title.fit_block(kind, fields, 1920*scale, 1080*scale,
                                                                   measure, layout)
                                drop = locale != 'fr' and category == 'qa' and kind == 'target_course'
                                self.assertEqual(bar[2] - rows[1][3], (3 if drop else 6)*scale)
                                self.assertEqual(rows[0][1] - bar[1], 6*scale)
                                if kind == 'target_course':
                                    self.assertEqual(placed[0][3], placed[1][3])

    def test_title_only_preview_does_not_probe_empty_caption_fonts(self):
        from unittest.mock import patch
        import fine_overlay
        style = dict(size=30, font='Test', target_font=dict(font='A', style='Regular'),
                     chinese_font=dict(font='B', style='Regular'))
        faces = {'A|Regular': ('A', {}), 'B|Regular': ('B', {})}
        with patch.object(fine_overlay, 'font_check', side_effect=AssertionError('empty subset')):
            output = fine_overlay.caption_events(
                {'tracks': {'subtitle': []}}, style, {}, {}, set(), 25, (1920,1080),
                20, None, None, [], body_faces=faces)
        self.assertEqual(output, ('', []))

    def test_static_target_badges_match_all_roles(self):
        root = Path(__file__).resolve().parents[1]/'assets/static-titles'
        for code in ('de','fr','it','uk','tr','he','my'):
            with self.subTest(locale=code):
                ref = None
                for name in ('corner-target','course-corner-only','speaker-target-badge'):
                    with Image.open(root/code/'overlays'/(name+'.png')) as im:
                        crop = im.crop((1600,900,1920,1080))
                        if ref is None:
                            ref = crop.tobytes()
                        self.assertEqual(ref,crop.tobytes())
                        if code=='my':
                            first = crop.crop((0,0,320,103))
                            self.assertEqual(first.getbbox(),(76,46,304,98))
                            self.assertIsNone(first.crop((116,0,165,103)).getbbox())
                        elif code == 'he':
                            # Ignore the faint outer shadow when measuring the lettering.
                            ink = crop.getchannel('A').point(lambda a: 255 if a >= 128 else 0)
                            self.assertEqual(ink.getbbox(), (121, 88, 304, 166))
                        elif code == 'uk':
                            self.assertEqual(crop.getbbox(), (121, 83, 304, 167))
                        else:
                            left = 149 if code == 'fr' else 121
                            self.assertEqual(crop.getbbox(), (left, 88, 304, 167))

    def test_arabic_standard_and_nonstandard_qa_alignment(self):
        from fine_overlay import verify_qa_title_rows
        from fine_title_headless import ArabicHeading
        rules = json.loads((titles.ASSETS.parent/'layout-constraints.json').read_text('utf8'))['left']
        widths = {'قاعة النور': 180, 'جلسة أسئلة وأجوبة': 210, '08/11/2025': 140}
        def measure(line):
            base = widths[line.text]
            pct = getattr(line, 'width_percent', 100.0)
            w = round(base * pct / 100.0) + round((len(line.text) - 1) * line.spacing)
            return 32, 32, 32 + w, 32 + int(line.size * 0.70)
        fields = {
            'topic': [Line('قاعة النور', 'Cairo', 42, 0, 400)],
            'venue': [Line('جلسة أسئلة وأجوبة', 'Cairo', 37, 0, 400)],
            'date': [Line('08/11/2025', 'Cairo', 37, 0, 400)],
        }
        review = {'translation_source': {
            'language': 'ar',
            'fields': {'title': 'جلسة أسئلة وأجوبة', 'venue': 'قاعة النور', 'date': '08/11/2025', 'speaker': 'بتدريس كِنبو سودارغيه'},
            'chinese_fields': {'topic': '现场互动', 'venue': '耶鲁大学', 'date': '2025/11/08', 'speaker': '索达吉堪布宣讲'},
            'course': {'content': '问答'},
        }}

        # Standard layout: Arabic target_course uses single-run ArabicHeading (spacing=0) and date on the left.
        std_layout = dict(headless_rc19_layout=True, locale='ar', content_category='qa', rc19_left=rules)
        placed, rows, _ = fit_block('target_course', fields, 1920, 1080, measure, std_layout)
        heading_line = placed[2][1]
        self.assertIsInstance(heading_line, ArabicHeading)
        self.assertEqual(heading_line.spacing, 0)
        self.assertLessEqual(heading_line.width_percent, 165.0)
        self.assertEqual([placed[0][0].text, placed[1][0].text], ['08/11/2025', 'جلسة أسئلة وأجوبة'])
        fitted_std = {'target_course': {
            'rows': rows,
            'fields': [{'text': orig.text, 'visible_px': box} for orig, _, _, _, box in placed],
        }}
        self.assertEqual(
            verify_qa_title_rows(fitted_std, review, scheduled_roles={'target_course'}, locale='ar', standard_layout=True),
            'source-and-visible-rows-verified',
        )

        # Non-standard layout: Arabic target_course keeps venue-left / date-right and verifier matches.
        widths['قاعة النور'] = 360
        nonstd_layout = dict(headless_rc19_layout=False, locale='ar', content_category='qa')
        placed_ns, rows_ns, _ = fit_block('target_course', fields, 1920, 1080, measure, nonstd_layout)
        self.assertEqual([placed_ns[0][0].text, placed_ns[1][0].text], ['جلسة أسئلة وأجوبة', '08/11/2025'])
        fitted_ns = {'target_course': {
            'rows': rows_ns,
            'fields': [{'text': orig.text, 'visible_px': box} for orig, _, _, _, box in placed_ns],
        }}
        self.assertEqual(
            verify_qa_title_rows(fitted_ns, review, scheduled_roles={'target_course'}, locale='ar', standard_layout=False),
            'source-and-visible-rows-verified',
        )
