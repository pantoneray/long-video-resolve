import unittest
from ja_timing import estimate
from fine_caption_layout import target_lines, caption_text_matches
from fine_overlay import caption_style
class LocalJapanese(unittest.TestCase):
    def test_mixed(self):
        r=estimate([dict(hiragana='あいう、 えおかき。'),dict(kind='藏文传承',start_seconds=1,end_seconds=3),dict(kind='饮水',start_seconds=5,end_seconds=6.5)])
        self.assertEqual(r['segments'][0],dict(kind='speech',count=7,seconds=1))
        self.assertEqual(r['total_seconds'],4.5)
    def test_reject(self):
        for x in [dict(hiragana='漢字。'),dict(kind='饮水',start_seconds=4,end_seconds=1)]:
            with self.assertRaises(ValueError):estimate([x])
    def test_source(self):
        s,_=caption_style('ja',(1920,1080),{},rc19=True)
        for k in ('target_font','chinese_font'):
            f=s[k]
            self.assertEqual((f['binding']['postscript'],f['binding']['face_index'],f['size'],f['tracking']),('HiraKakuPro-W3',3,42,-20))
    def test_break(self):
        src=['日々の暮らしの中で、心の平安を育てる。']
        result=target_lines(src,'ja',3,len,lambda v:len(v)<14)
        self.assertTrue(caption_text_matches(src+['中文'],1,result+['中文'],2,'ja'))
        self.assertEqual(''.join(result),src[0])
