"""Mixed Tibetan/Chinese applies only to visible Chinese caption rows."""
from pathlib import Path
import unittest
from unittest.mock import patch
from fine_body_headless import himalaya_source
from fine_overlay import has_tibetan_chinese
from fine_resolve_subtitle_regions import region_cues
from fine_review_resolve import review_tracks, tibetan_stills


class TibetanChinese(unittest.TestCase):
    def test_visible_chinese_only(self):
        def visible(text, regions=2):
            snap = {'tracks':{'subtitle':[{'cue_id':1, 'name':text}]},
                    'target_line_counts':{'1':2}}
            style = {'layout':{'native_sample_1080':{'regions':regions}}}
            return has_tibetan_chinese(snap, style)
        self.assertTrue(visible('A\nB\n今天 བོད་ཡིག།'))
        self.assertFalse(visible('A\nB\n今天 བོད་ཡིག།', 1))
        self.assertFalse(visible('A\nབོད་ཡིག།\n今天'))

    def test_missing_or_wrong_font(self):
        with patch.object(Path,'is_file',return_value=False):
            with self.assertRaisesRegex(ValueError,'Microsoft Himalaya'):
                himalaya_source()
            self.assertEqual(tibetan_stills({},[{'lines':[['A'],['普通中文']]}],None),[])
        with patch.object(Path,'is_file',return_value=True), patch('fine_body_headless.obs.sha',return_value='wrong'):
            with self.assertRaisesRegex(ValueError,'Microsoft Himalaya'):
                himalaya_source()

    def test_omit_only_replaced_chinese_row(self):
        cues = [{'zh_still':{'path':'caption.png'}}, {'cue_id':'2'}]
        self.assertEqual(region_cues(cues,0),cues)
        self.assertEqual(region_cues(cues,1),cues[1:])
        self.assertEqual(review_tracks({})[0]['video'],4)
        self.assertIn(('video',5),review_tracks({5:[(0,25,'caption.png')]})[1])

    def test_archive_roundtrip_with_mixed_and_ordinary_rows(self):
        from tempfile import TemporaryDirectory
        from zipfile import ZipFile
        from fine_resolve_subtitle_regions import region_styles, verify_regions, write_regions

        styles = region_styles({'caption_style':{'settings':{
            'font':'Arial', 'style':'Regular', 'size':48, 'line_spacing':0, 'bottom':40,
            'chinese_font':{'font':'Noto Sans SC', 'style':'Regular', 'size':45}}}})
        cues = [{'cue_id':'1','start':0,'end':25, 'lines':[['One'], ['藏文 བོད།']],
                 'zh_still':{'path':'caption.png'}},
                {'cue_id':'2','start':25,'end':50, 'lines':[['Two'], ['普通中文']]}]
        with TemporaryDirectory() as folder:
            blank, native = Path(folder)/'blank.drt', Path(folder)/'test.drt'
            with ZipFile(blank, 'w') as z:
                z.writestr('SeqContainer/timeline.xml',
                           '<Sm2SequenceContainer><SubtitleTrackVec><Element>'
                           '<Sm2TiTrack DbId="a"><FieldsBlob/><Type>2</Type><SubType>0</SubType>'
                           '<Sequence>b</Sequence><Items/><UserDefinedName/><LayersVec/></Sm2TiTrack>'
                           '</Element></SubtitleTrackVec></Sm2SequenceContainer>')
            write_regions(blank, native, cues, styles, [1920,1080])
            verify_regions(native, cues, styles, [1920,1080])
            with ZipFile(native) as z:
                xml = z.read('SeqContainer/timeline.xml').decode()
                for text in ('One', 'Two', '普通中文'):
                    self.assertIn(text,xml)
                self.assertNotIn('བོད',xml)
