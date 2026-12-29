import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from body_fonts import stage_body_fonts


class SubtitleKitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.skill = self.root/'new'
        (self.skill/'assets').mkdir(parents=True)
        self.data = b'ttcf-test-collection'
        self.sha = hashlib.sha256(self.data).hexdigest()
        face = {'binding': {'sha256': self.sha}}
        registry = {'additional_profiles': {'ja': {'style': {
            'target_font': face, 'chinese_font': face}}}}
        (self.skill/'assets/rc19-subtitle-styles.json').write_text(json.dumps(registry))

    def test_missing_is_reported_and_wrong_version_is_not_staged(self):
        src = self.root/'kit'
        src.mkdir()
        (src/'font.ttc').write_bytes(b'different')
        self.assertEqual(stage_body_fonts(self.skill, [src]), [self.sha])
        self.assertFalse((self.skill/'assets/body-fonts').exists())

    def test_reuse_and_identical_faces(self):
        src = self.root/'old/assets/body-fonts'
        src.mkdir(parents=True)
        (src/'collection.ttf').write_bytes(self.data)
        self.assertFalse(stage_body_fonts(self.skill, [], self.root/'old'))
        files = list((self.skill/'assets/body-fonts').iterdir())
        self.assertEqual([p.name for p in files], [self.sha+'.ttc'])
        self.assertEqual(files[0].read_bytes(), self.data)
