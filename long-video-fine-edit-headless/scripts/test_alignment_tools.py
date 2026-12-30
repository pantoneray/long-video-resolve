"""Distribution and fail-closed checks, without any model download or private repo."""
import ast
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import alignment_tools as tools


class BundledAlignmentTests(unittest.TestCase):
    def test_subtitle_coverage(self):
        styles = json.loads((tools.SKILL/"assets/rc19-subtitle-styles.json").read_bytes())
        native = set(styles["profiles"]) | set(styles["additional_profiles"])
        self.assertEqual(set(tools.LANG), native | {"pt"})
        self.assertEqual(len(native), 19)
        self.assertEqual(tools.MFA, {"hi", "es", "yue"})

    def test_shared_engine_routes(self):
        module = ast.parse((tools.ROOT/"ctc_languages/transcript.py").read_bytes())
        languages = next(n.value for n in module.body if isinstance(n, ast.Assign)
                         and getattr(n.targets[0], "id", None) == "LANGUAGES")
        self.assertEqual({k.value for k in languages.keys},
                         {v for k,v in tools.LANG.items() if tools.group(k) in ("omni","swedish")})
        for code in ("ar","id","pl","hi","es","yue"):
            folder = tools.ROOT / tools.LANG[code]
            self.assertTrue((folder / ("align_srt.py" if code in ("es","yue") else "script/align_srt.py")).is_file())

    def test_package_includes_code_and_dependencies(self):
        files = json.loads((tools.SKILL/"PACKAGE.json").read_bytes())["files"]
        for path in [*tools.ROOT.rglob("*.py"), *tools.ROOT.rglob("requirements.txt"),
                     Path(tools.__file__), tools.SKILL/"references/alignment.md"]:
            with self.subTest(path=path.name):
                self.assertEqual(files[path.relative_to(tools.SKILL).as_posix()], sha256(path.read_bytes()).hexdigest())
                if path.suffix == ".py":
                    ast.parse(path.read_bytes())

    def test_config_is_per_language_and_never_overwrites(self):
        with TemporaryDirectory() as tmp, patch.object(tools,"model_folder",return_value=Path(tmp)), \
                patch.object(tools.shutil,"which",return_value="ffmpeg"):
            args = SimpleNamespace(config=Path(tmp)/"ja.json", lang="ja", download=False)
            tools.prepare(args)
            config = json.loads(args.config.read_bytes())
            self.assertEqual(config["language_code"], "ja")
            self.assertEqual(config["output_timing"], "raw-acoustic")
            self.assertNotIn("verified-local", args.config.read_text())
            for key in ("audio","target","aligned","report"):
                self.assertIn("{"+key+"}", config["argv"])
            with self.assertRaises(FileExistsError):
                tools.prepare(args)

    def test_stale_config_and_colliding_outputs_block(self):
        args = SimpleNamespace(source="stale", aligned=Path("same"), report=Path("same"))
        with self.assertRaisesRegex(ValueError, "已更新"):
            tools.run(args)
        args.source = tools.fingerprint()
        with self.assertRaisesRegex(ValueError, "不同"):
            tools.run(args)
