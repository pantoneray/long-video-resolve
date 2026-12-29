"""Read back RC19 Chinese outlines and Burmese glyph gaps with the actual renderer."""
from fractions import Fraction
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from fine_body_headless import prepare_body_fonts
from fine_overlay import caption_events, caption_style, header, ink_box, matte_boxes, stage_fonts
from fine_runtime import record


class Renderer:
    render_environment = {'ffmpeg':{'path':shutil.which('ffmpeg')}}
    ref = staticmethod(record)

    @staticmethod
    def command(argv, *, cwd, capture=False):
        return subprocess.run(argv,cwd=cwd,check=True,capture_output=True).stdout


@unittest.skipUnless(shutil.which('ffmpeg'),'requires FFmpeg/libass')
class BodyReadback(unittest.TestCase):
    def test_russian_em_preview_and_native_sizes(self):
        from fine_resolve_subtitle_regions import region_styles
        style, _ = caption_style('ru', (1920,1080), {}, rc19=True)
        mn, _ = caption_style('mn', (1920,1080), {}, rc19=True)
        self.assertNotIn('ass_match_native_em', mn['layout'])
        native = region_styles({'caption_style': {'settings': style}})
        self.assertEqual([(v['family'], v['size']) for v in native],
                         [('Arial Unicode MS',48), ('Noto Sans SC',45)])
        text = 'Как сохранить спокойствие в эпоху перемен'
        style.update(caption_locale='ru', minimum_target_first_line_words=3)
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            faces, _ = prepare_body_fonts(style, {}, work/'source', Renderer(), text+'中文')
            snap = {'tracks':{'subtitle':[{'cue_id':'1','name':text+'\n中文','start':0,'end':25}]},
                    'target_line_counts':{'1':1}}
            for case in ('plain','reflow'):
                dest = work/case
                dest.mkdir()
                proof = []
                opts = {} if case=='plain' else dict(flyer_regions={'badge':[obstacle]},
                    flyer_clips=[{'kind':'badge','frames':[0,25]}])
                ass, _ = caption_events(snap,style,{},{},set(),Fraction(25),(1920,1080),
                                        40,Renderer(),dest,[],faces,proof,**opts)
                top = proof[0]['styled_boxes'][0]
                obstacle = [top[2]-12,top[1],top[2]+12,top[3]]
                self.assertEqual(proof[0]['gaps_px'], [5] if case=='plain' else [12,5])
                self.assertEqual(ass.count(r'\fs64'), 2 if case=='plain' else 4)
                self.assertEqual(ass.count(r'\fs65'), 2)

    def test_french_width_and_native_project_limit(self):
        from fine_review_resolve import planned_line_limit, set_project_line_limit
        from fine_resolve_subtitle_regions import region_styles
        from unittest.mock import Mock, patch
        with patch('fine_body_headless.pingfang_medium', return_value=None):
            style, _ = caption_style('fr', (1920,1080), {}, rc19=True)
        style.update(caption_locale='fr', minimum_target_first_line_words=3)
        styles = region_styles({'caption_style': {'settings': style}})
        self.assertEqual([(v['family'],v['face'],v['size']) for v in styles],
                         [('Arial','Regular',48),('Noto Sans SC','Medium',45)])
        for v in styles:
            self.assertEqual((v['outline'],v['outline_rgb'],v['shadow'],v['horizontal_scale']),
                             (1,[0,0,0],[2,-2,3],1))
        with patch('fine_body_headless.pingfang_medium', return_value={'style':'Medium'}):
            self.assertEqual(caption_style('fr', (1920,1080), {}, rc19=True)[0]['chinese_font']['font'],
                             'Noto Sans SC')
        short = 'et tout ce qui se passe dans le rêve — ces trois éléments existent tous.'
        long = 'Mais dans le bouddhisme tibétain, par exemple pour la pratique effective du tantra,'
        rows = [dict(cue_id=str(i), name=text+'\n中文', start=25*i, end=25*(i+1))
                for i,text in enumerate([short, long])]
        snapshot = {'tracks': {'subtitle': rows}, 'target_line_counts': {'0':1,'1':1}}
        proof, reflow = [], []
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            faces,_ = prepare_body_fonts(style,{},work/'fonts-src',Renderer(),short+long+'中文')
            caption_events(snapshot,style,{},{},set(),Fraction(25),(1920,1080),40,
                           Renderer(),work,reflow,faces,proof)
        self.assertEqual([row['cue_id'] for row in reflow], ['1'])
        self.assertTrue(reflow[0]['display_lines'][1].startswith('par exemple'))
        self.assertTrue(all(max(row['native_widths_px']) <= 1520 for row in proof))
        cues = [{'lines': [[short], ['中文']]}]
        project = Mock()
        project.GetSetting.return_value = '60'
        self.assertEqual(planned_line_limit(project,style,cues,importing=True), (len(short),60))
        with self.assertRaises(ValueError):
            planned_line_limit(project,style,cues,importing=False)
        project.SetSetting.assert_not_called()
        project.GetSetting.return_value = '100'
        self.assertEqual(planned_line_limit(project,style,cues,importing=True), (100,None))
        with self.assertRaises(ValueError):
            set_project_line_limit(project, 72)

    def render_cue(self, locale, lines, work):
        style,_ = caption_style(locale,(1920,1080),{},rc19=True)
        font_refs,_ = prepare_body_fonts(style,{},work/'source',Renderer(),''.join(lines))
        snapshot = {'tracks':{'subtitle':[{'cue_id':'1','name':'\n'.join(lines),'start':0,'end':25}]},
                    'target_line_counts':{'1':len(lines)-1}}
        used,proof = set(),[]
        contents,_ = caption_events(snapshot,style,{}, {},used,Fraction(25),(1920,1080),40,
                                    Renderer(),work,[],font_refs,proof)
        return contents,proof[0],used

    def test_other_native_language_faces_render_with_chinese(self):
        samples = {'id':'Salam', 'mg':'Salama', 'he':'שלום', 'de':'Hallo',
                   'it':'Ciao', 'mn':'Сайн', 'ta':'வணக்கம்', 'tr':'Merhaba','uk':'Привіт'}
        with tempfile.TemporaryDirectory() as directory:
            for locale,text in samples.items():
                with self.subTest(locale=locale):
                    work = Path(directory)/locale
                    work.mkdir()
                    _,measured,_ = self.render_cue(locale,[text,'中文'],work)
                    self.assertEqual(len(measured['glyph_boxes']),2)
                    self.assertEqual(measured['bottom_px'], 1016 if locale == 'ta' else 1040)

    def test_flyer_collision_tries_a_fitting_natural_break(self):
        text = 'Vedo molte persone arrivare domani a scuola.'
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            style, _ = caption_style('it', (1920, 1080), {}, rc19=True)
            style.update(minimum_target_first_line_words=3, caption_locale='it', minimum_clearance=8)
            style['layout'] = {**style['layout'], 'minimum_target_chinese_gap_px': 8}
            fonts, _ = prepare_body_fonts(style, {}, work/'source', Renderer(), text+'中文')
            snapshot = {'tracks':{'subtitle':[{'cue_id':'1', 'name':text+'\n中文', 'start':0, 'end':25}]},
                        'target_line_counts':{'1':1}}
            first, retry = work/'first', work/'retry'
            first.mkdir()
            retry.mkdir()
            first_proof = []
            caption_events(snapshot, style, {}, {}, set(), Fraction(25), (1920, 1080), 40,
                           Renderer(), first, [], fonts, first_proof)
            _, top, right, bottom = first_proof[0]['styled_boxes'][0]
            flyer = [right-20, top, right+25, bottom]
            result, proof = [], []
            caption_events(snapshot, style, {}, {}, set(), Fraction(25), (1920, 1080), 40,
                           Renderer(), retry, result, fonts, proof,
                           flyer_regions={'ai':[flyer]}, flyer_clips=[{'kind':'ai','frames':[0,25]}])
            self.assertEqual(result[0]['target_line_count'], 2)
            self.assertGreaterEqual(len(result[0]['display_lines'][0].split()), 3)
            self.assertEqual(proof[0]['bottom_px'], first_proof[0]['bottom_px'])

    def test_native_body_outline_and_measured_burmese_gaps(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            fr = work/'fr'
            fr.mkdir()
            ass,_,_ = self.render_cue('fr',['Salut','中文'],fr)
            front = [line for line in ass.splitlines() if line.startswith('Dialogue: 3,')]
            self.assertIn(r'\bord1\3c&H000000&',front[0])
            self.assertIn(r'\fscx100',front[0])
            self.assertIn(r'\bord1\3c&H000000&',front[1])
            my = work/'my'
            my.mkdir()
            ass,proof,used = self.render_cue('my',['မြန်မာ','မင်္ဂလာပါ','中文'],my)
            front = [line+'\n' for line in ass.splitlines() if line.startswith('Dialogue: 3,')]
            # Independently render each positioned fill alone, exactly as the native glyph check does.
            bare = [re.sub(r'\\bord[\d.]+',r'\\bord0',line) for line in front]
            stage_fonts(used,my/'audit-fonts')
            boxes = [ink_box(mask) for mask in matte_boxes(Renderer(),my,(1920,1080),
                            header(1920,1080,'Noto Sans SC',45,40),bare)]
            self.assertEqual([list(box) for box in boxes],proof['glyph_boxes'])
            self.assertEqual([b[1]-a[3] for a,b in zip(boxes,boxes[1:])],[12,5])
            self.assertEqual(boxes[-1][3],1040)

    def test_em_compensated_width_wraps_overflowing_tamil_and_myanmar(self):
        from fine_caption_layout import native_line_length
        from fine_overlay import ass_em_scale
        from fine_timeline import PROVENANCE, wrap_caption

        # 58 UTF-16 units (<= 60 CPL): raw libass fs=45 is ~1353 px (< 1500),
        # but Resolve's full 45 ppem width is ~1676 px (> 1500) and must wrap.
        ta_wide = 'நம்முடைய வாழ்க்கையில் எல்லா மனிதர்களுக்கும் உண்மையான அன்பு'
        ta_fit = 'பிறருக்குக் கொடுக்க விரும்பும் அன்பு நம் மனதில்'
        # 57 UTF-16 units (<= 60 CPL): Noto Sans Myanmar win/upm = 2.184, so raw libass
        # is < 800 px while Resolve's native width exceeds 1500 px; stacked glyphs stay 1 line.
        my_fit = 'ဗုဒ္ဓဘာသာ သတ္တဝါအပေါင်း မေတ္တာတရား ကျင့်ကြံအားထုတ်'
        my_wide = 'အာကာသ သာသနာ မဟာသမယ ဘာသာစကား သမာဓိ ပညာ မေတ္တာ ကရုဏာ မုဒိတာ'
        self.assertLessEqual(native_line_length(ta_wide), 60)
        self.assertLessEqual(native_line_length(my_wide), 60)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for locale, fit_text, wide_text, expected_scale in (
                ('ta', ta_fit, ta_wide, 1.24),
                ('my', my_fit, my_wide, 2.184),
            ):
                with self.subTest(locale=locale):
                    work = root / locale
                    work.mkdir()
                    style, _ = caption_style(locale, (1920, 1080), {}, rc19=True)
                    style.update(caption_locale=locale, minimum_target_first_line_words=3,
                                 native_characters_per_line=60)
                    faces, _ = prepare_body_fonts(style, {}, work / 'fonts-src', Renderer(),
                                                  fit_text + wide_text + '中文')
                    target_key = f"{style['target_font']['font']}|{style['target_font']['style']}"
                    self.assertAlmostEqual(ass_em_scale(faces[target_key][1]['path']), expected_scale, places=2)
                    rows = [
                        {'cue_id': '1', 'name': fit_text + '\n中文', 'start': 0, 'end': 25},
                        {'cue_id': '2', 'name': wide_text + '\n中文', 'start': 25, 'end': 50},
                    ]
                    snapshot = {'tracks': {'subtitle': rows}, 'target_line_counts': {'1': 1, '2': 1}}
                    reflow, proof = [], []
                    caption_events(snapshot, style, {}, {}, set(), Fraction(25), (1920, 1080), 40,
                                   Renderer(), work, reflow, faces, proof)
                    self.assertEqual([row['cue_id'] for row in reflow], ['2'])
                    self.assertEqual(reflow[0]['target_line_count'], 2)

            # Verify two-line safe ceiling (1700 px) admits a 1632 px / 1485 px Tamil cue
            # while still rejecting a cue whose best two-line split exceeds 1700 px.
            ta_fallback = (
                'அப்போது நான் அவற்றை இயல்பாக எதிர்கொள்ள வேண்டும். அப்படிச்\n'
                'செய்தால், அன்றாட வாழ்வின் மகிழ்ச்சியை அனுபவிக்க முடியும்.'
            )
            ta_too_wide = (
                'ஒருவேளை இப்போதைக்குக் கவலைப்படத் தேவையில்லாமல் இருக்கலாம்.\n'
                'மறுபிறவியைப் போலவே அக்கறை கொள்ளாத விஷயங்களாக இருந்தால்,'
            )
            fb_work = root / 'ta-fallback'
            fb_work.mkdir()
            ta_style, _ = caption_style('ta', (1920, 1080), {}, rc19=True)
            ta_style.update(caption_locale='ta', minimum_target_first_line_words=3,
                            native_characters_per_line=60)
            fb_faces, _ = prepare_body_fonts(ta_style, {}, fb_work / 'fonts-src', Renderer(),
                                             ta_fallback + ta_too_wide + '中文')
            fb_pass, fb_fail = fb_work / 'pass', fb_work / 'fail'
            fb_pass.mkdir()
            fb_fail.mkdir()
            fb_reflow, fb_proof = [], []
            caption_events(
                {'tracks': {'subtitle': [{'cue_id': '37', 'name': ta_fallback + '\n中文', 'start': 0, 'end': 25}]},
                 'target_line_counts': {'37': 2}},
                ta_style, {}, {}, set(), Fraction(25), (1920, 1080), 40,
                Renderer(), fb_pass, fb_reflow, fb_faces, fb_proof,
            )
            self.assertEqual(len(fb_proof[0]['glyph_boxes']), 3)
            with self.assertRaisesRegex(ValueError, '无法排成单行或首行至少 3 词的两行'):
                caption_events(
                    {'tracks': {'subtitle': [{'cue_id': '99', 'name': ta_too_wide + '\n中文', 'start': 0, 'end': 25}]},
                     'target_line_counts': {'99': 2}},
                    ta_style, {}, {}, set(), Fraction(25), (1920, 1080), 40,
                    Renderer(), fb_fail, [], fb_faces, [],
                )

            # Verify OS/2 win metrics take precedence over hhea (Noto Sans SemiBold: 1.519 vs 1.362).
            mg_work = root / 'mg'
            mg_work.mkdir()
            mg_style, _ = caption_style('mg', (1920, 1080), {}, rc19=True)
            mg_faces, _ = prepare_body_fonts(mg_style, {}, mg_work / 'fonts-src', Renderer(), 'Salama中文')
            self.assertAlmostEqual(ass_em_scale(mg_faces['Noto Sans|SemiBold'][1]['path']), 1.519, places=2)

            media = root / 'clip.mp4'
            media.write_bytes(b'x')
            wrapped, _ = wrap_caption({
                'provenance': PROVENANCE, 'start': 0, 'main_frames': 50, 'end': 50,
                'settings': {'timelineFrameRate': '25'}, 'sources': {},
                'tracks': {
                    'video': [{'track': 1, 'path': str(media), 'start': 0, 'end': 50, 'src': 0}],
                    'audio': [{'track': 1, 'path': str(media), 'start': 0, 'end': 50, 'src': 0}],
                    'subtitle': [{'track': 1, 'cue_id': '1', 'name': ta_wide + '\n中文', 'start': 0, 'end': 25}],
                },
                'target_line_counts': {'1': 1},
            }, 'ta')
            self.assertEqual(wrapped['target_line_counts']['1'], 2)

    def test_myanmar_long_utf16_guillemet_cue_and_project_limit(self):
        from unittest.mock import Mock
        from fine_caption_layout import native_line_length
        from fine_review_resolve import planned_line_limit

        long_my = 'ပုံမှန်ဆို အဆုံးမှာ «တံဆိပ်၊ တံဆိပ်၊ တံဆိပ်» လို့ လျှို့ဝှက်တံဆိပ် သုံးထပ် ခတ်ပြီး «လျှို့ဝှက်ထားပါ၊ လျှို့ဝှက်ထားပါ» လို့ ဆိုပါတယ်။'
        self.assertGreater(native_line_length(long_my), 120)
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            style, _ = caption_style('my', (1920, 1080), {}, rc19=True)
            style.update(caption_locale='my', minimum_target_first_line_words=3,
                         native_characters_per_line=None)
            faces, _ = prepare_body_fonts(style, {}, work / 'fonts-src', Renderer(), long_my + '中文')
            snapshot = {
                'tracks': {'subtitle': [{'cue_id': '375', 'name': long_my + '\n中文', 'start': 0, 'end': 25}]},
                'target_line_counts': {'375': 1},
            }
            reflow, proof = [], []
            caption_events(snapshot, style, {}, {}, set(), Fraction(25), (1920, 1080), 40,
                           Renderer(), work, reflow, faces, proof)
            self.assertEqual([row['cue_id'] for row in reflow], ['375'])
            self.assertEqual(reflow[0]['target_line_count'], 2)
            target_lines = reflow[0]['display_lines'][:2]
            max_len = max(native_line_length(line) for line in target_lines)
            self.assertGreater(max_len, 60)
            cues = [{'lines': [target_lines, ['中文']]}]
            project = Mock()
            project.GetSetting.return_value = '60'
            self.assertEqual(planned_line_limit(project, style, cues, importing=True), (max_len, 60))
            with self.assertRaises(ValueError):
                planned_line_limit(project, style, cues, importing=False)

    def test_tamil_long_utf16_cue_and_project_limit(self):
        from unittest.mock import Mock
        from fine_caption_layout import native_line_length
        from fine_review_resolve import planned_line_limit

        long_ta = 'வழக்கமாக இறுதியில் «முத்திரை, முத்திரை, முத்திரை» என்று மூன்று முத்திரைகளால் சீலிட்டு, இரகசியமாகக் காக்கச் சொல்வார்கள்.'
        self.assertEqual(native_line_length(long_ta), 119)
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            style, _ = caption_style('ta', (1920, 1080), {}, rc19=True)
            style.update(caption_locale='ta', minimum_target_first_line_words=3,
                         native_characters_per_line=None)
            faces, _ = prepare_body_fonts(style, {}, work / 'fonts-src', Renderer(), long_ta + '中文')
            snapshot = {
                'tracks': {'subtitle': [{'cue_id': '375', 'name': long_ta + '\n中文', 'start': 0, 'end': 25}]},
                'target_line_counts': {'375': 1},
            }
            reflow, proof = [], []
            caption_events(snapshot, style, {}, {}, set(), Fraction(25), (1920, 1080), 40,
                           Renderer(), work, reflow, faces, proof)
            self.assertEqual([row['cue_id'] for row in reflow], ['375'])
            self.assertEqual(reflow[0]['target_line_count'], 2)
            target_lines = reflow[0]['display_lines'][:2]
            max_len = max(native_line_length(line) for line in target_lines)
            self.assertGreater(max_len, 60)
            cues = [{'lines': [target_lines, ['中文']]}]
            project = Mock()
            project.GetSetting.return_value = '60'
            self.assertEqual(planned_line_limit(project, style, cues, importing=True), (max_len, 60))
            with self.assertRaises(ValueError):
                planned_line_limit(project, style, cues, importing=False)
