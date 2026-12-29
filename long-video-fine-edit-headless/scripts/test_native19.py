"""Regression coverage for portable native caption profiles."""
import json
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from fine_overlay import caption_style, caption_events
from fine_body_headless import prepare_body_fonts
from fine_resolve_subtitle_regions import display_cues, region_styles, native_bindings, verify_fonts
from test_rc19_body import Renderer


class Native19(unittest.TestCase):
    def test_faces(self):
        assets = Path(__file__).resolve().parents[1]/'assets'
        samples = json.loads((assets/'native-19.json').read_bytes())
        self.assertEqual(len(samples),19)
        styles = []
        for code, sample in samples.items():
            style, _ = caption_style(code,(1920,1080),{},rc19=True)
            rows = region_styles({'caption_style':{'settings':style}})
            self.assertEqual(len(rows),len(sample['lines']))
            self.assertEqual(len(rows),1 if code=='yue' else 2)
            styles.extend(rows)
        self.assertEqual(len(native_bindings(styles)),16)

    def test_wrong_version(self):
        styles=[dict(family='Poppins',face='Regular')]
        resolve=Mock()
        resolve.Fusion().FontManager.GetFontList.return_value={'Poppins':{'Regular':__file__}}
        with self.assertRaisesRegex(ValueError,'核定文件不同'):
            verify_fonts(resolve,styles,native_bindings(styles))

    def test_yue_single(self):
        style,_=caption_style('yue',(1920,1080),{},rc19=True)
        style.update(caption_locale='yue',minimum_target_first_line_words=3)
        text='我哋點樣保持平靜？'
        snapshot=dict(tracks={'subtitle':[dict(cue_id='1',name=text+'\n中文',start=0,end=25)]},
                      start=0,main_frames=25,target_line_counts={'1':1})
        proof,changes=[],[]
        with TemporaryDirectory() as tmp:
            work=Path(tmp)
            faces,_=prepare_body_fonts(style,{},work/'source',Renderer(),text+'中文')
            ass,_=caption_events(snapshot,style,{},{},set(),Fraction(25),(1920,1080),40,
                               Renderer(),work,changes,faces,proof)
        self.assertNotIn('中文',ass)
        self.assertIn(text,ass)
        plan=dict(caption_style=dict(settings=style,glyph_readback=proof),dimensions=[1920,1080],caption_reflow=changes)
        self.assertEqual(display_cues(snapshot,plan)[0]['lines'][0],[text])
