"""No source subtitle or translated text changes during speech-rate estimation."""
from pathlib import Path
import tempfile
import unittest

from batch_merge import discover_languages_from_dir
from merge_policy import language_policy, expected_duration
from speech_units import hiragana_reading
from subtitles import Cue, count_units, merge, parse, serialize, sha, translate


class SpeechRates(unittest.TestCase):
    def test_merge(self):
        for lang, text, units, rate in (
            ('pl-PL','Zażółć gęślą jaźń! 12',17,750),
            ('ur-PK','سَلام، ۱۲!',6,650), ('bn-BD','বাংলা ১২৩।',5,650),
            ('es','¿Qué tal 12?',8,800), ('sv','Å ä ö, 123.',6,800),
            ('hi','नमस्ते भारत',5,348), ('ja','こんにちは、世界！',8,420),
            ('yue','你 好， 3！',5,400), ('ar','س ل، ١.',5,700),
        ):
            with self.subTest(lang=lang):
                policy = language_policy(lang)
                self.assertEqual((policy['rate'], policy['check_duration_ms']), (rate,120000))
                src = serialize([Cue('1',0,3000,('中文',))])
                translated, layout = translate(src, {'source_sha256':sha(src),'source_language':'zh',
                    'target_language':lang,'translations':{'1':[text]}})
                raw=translated['bilingual']
                plan={'source_sha256':sha(raw),'target_language':lang,'mode':'rate',**policy,
                      'end_limit_ms':3000,'layout':layout['layout'],
                      'groups':[{'cue_ids':['1'],'sentence_reviewed':True}],
                      'merge_constraints':{'speakers_by_cue':{'1':'lecturer'},'protected_ranges_ms':[]}}
                output,audit=merge(raw,plan)
                cue=parse(output).cues[0]
                self.assertEqual(cue.lines,(text,'中文'))
                self.assertEqual(audit['groups'][0]['units'],units)
                self.assertLessEqual(abs(cue.end - expected_duration(units,rate)),1)

    def test_regional_rates(self):
        for code, name in [('ur-PK','乌尔都语（巴基斯坦）'),('bn-BD','Bangla (Bangladesh)')]:
            policy = language_policy(code)
            self.assertEqual(policy, language_policy(name))
            self.assertEqual(policy, language_policy(code[:2]))
            self.assertEqual(expected_duration(650, policy['rate']), 60000)
            with self.assertRaises(ValueError):
                language_policy(code, {'rate': 700})
            with tempfile.TemporaryDirectory() as tmp:
                for label in (name, code, code.replace('-', '_')):
                    p = Path(tmp)/('课_' + label + '.srt')
                    p.touch()
                    self.assertEqual([x['code'] for x in discover_languages_from_dir(Path(tmp), only_codes=[code])], [code[:2]])
                    p.unlink()
                (Path(tmp)/(code[:2]+'-IN.srt')).touch()
                self.assertFalse(discover_languages_from_dir(Path(tmp), only_codes=[code]))

    def test_polish_rate_and_discovery(self):
        policy = language_policy('pl')
        self.assertEqual(policy['counter'], 'unicode_letters_digits')
        self.assertEqual(policy['rate'], 750)
        self.assertEqual(expected_duration(750, policy['rate']), 60000)
        with self.assertRaises(ValueError):
            language_policy('pl-PL', {'rate': 650})
        with tempfile.TemporaryDirectory() as tmp:
            for label in ('pl','pl-PL','pl_PL','波兰语','Polish','Polski','język polski'):
                self.assertEqual(language_policy(label), policy)
                path = Path(tmp)/('课_' + label + '.srt')
                path.touch()
                for codes in (None, ['pl-PL']):
                    found = discover_languages_from_dir(Path(tmp), only_codes=codes)
                    self.assertEqual([item['code'] for item in found], ['pl'])
                path.unlink()

    def test_kana(self):
        self.assertEqual(hiragana_reading('東京、テスト。'), 'とうきょうてすと')
        self.assertEqual(hiragana_reading(' きょう、は いいね！'), 'きょうはいいね')
        self.assertEqual(hiragana_reading('１２'), 'じゅうに')
        self.assertEqual(expected_duration(7, language_policy('ja-JP')['rate']), 1000)

    def test_syllables(self):
        self.assertEqual(count_units(['हिंदी','राम।'], 'hindi_syllables'),3)
        self.assertEqual(expected_duration(29, language_policy('hi-IN')['rate']),5000)

    def test_spaces(self):
        for lang in ['ar','yue']:
            self.assertEqual(count_units(['X  ٣!','字。'],language_policy(lang)['counter']),5)
        for lang in ['es','sv','de']:
            self.assertEqual(count_units(['X  ٣!','字。'],language_policy(lang)['counter']),3)

    def test_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            d=Path(tmp)
            for filename in ['lesson_Spanish','第1讲_瑞典语','第一讲_hi','Japanese','字幕_阿语','粤语','Chinese']:
                (d/(filename+'.srt')).touch()
            found=discover_languages_from_dir(d)
            self.assertEqual({x['code'] for x in found}, {'es','sv','hi','ja','ar','yue'})
