"""Local-only scheduler output contracts. Run with the editing environment."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ROUGH = ROOT/'long-video-headless/scripts'
FINE = ROOT/'long-video-fine-edit-headless'
sys.path.insert(0, str(ROUGH))
import scheduler_prompt as hints


class SchedulerOutput(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.course = self.root/'演讲.course.json'
        self.course.write_text('{}')
        self.marker = self.root/'.lvs-task.json'
        self.marker.write_text('{"lecture_key":"L1","other":"private"}')
        self.run = self.root/'临时/演讲/rough-cut'
        self.run.mkdir(parents=True)
        self.state = self.run/'state.json'
        self.row = dict(course=str(self.course), run=str(self.run), status='delivered',
                        completion_state='autonomous-pass')
        self.good = dict(self.row, final_pass=True, course_path=str(self.course))
        self.state.write_text(json.dumps(self.good))

    def cli(self, module, argv, function, result):
        out = StringIO()
        with (patch.object(sys,'argv',[module.__name__,*map(str,argv)]),
              patch.object(module,function,return_value=result), redirect_stdout(out)):
            module.main()
        self.assertNotIn('scheduler_sync_prompt',result)
        return out.getvalue()

    def test_vendor_copy_identical(self):
        self.assertEqual((ROUGH/'scheduler_prompt.py').read_bytes(),
                         (FINE/'vendor/long-video-resolve/scripts/scheduler_prompt.py').read_bytes())

    def test_missing_invalid_or_symlink(self):
        for data in (b'{', b'[]', b'{}', b'{"lecture_key":0}', b'{"lecture_key":"X\\nY"}',b'\xff'):
            self.marker.write_bytes(data)
            self.assertIs(hints.rough_output(self.row), self.row)
        self.marker.unlink()
        self.assertIs(hints.rough_output(self.row), self.row)
        target = self.root/'other'
        target.write_text('{"lecture_key":"other"}')
        try:
            self.marker.symlink_to(target)
        except OSError:
            self.skipTest('symlinks unavailable')
        self.assertIs(hints.rough_output(self.row), self.row)

    def test_per_course_and_non_mutation(self):
        before = self.state.read_bytes()
        marker = self.run.parent/'.lvs-task.json'
        marker.write_text('{"lecture_key":"L2"}')
        result = hints.rough_output(self.row)
        self.assertEqual(result['scheduler_sync_prompt']['lecture_key'],'L2')
        self.assertNotIn('scheduler_sync_prompt',self.row)
        self.assertEqual(self.state.read_bytes(),before)
        for change in (dict(status='offline-verified'),dict(completion_state='needs-listening'),
                       dict(final_pass=False),dict(course_path=str(self.root/'other'))):
            self.state.write_text(json.dumps({**self.good,**change}))
            self.assertIs(hints.rough_output(self.row),self.row)

    def test_compact_and_full_stdout_only(self):
        import course_runner
        for flags in ([],['--full']):
            argv=['course_runner.py','--course',str(self.course),'--run',str(self.run),*flags]
            out=StringIO()
            with (patch.object(sys,'argv',argv), patch.object(course_runner,'lock_course_content'),
                  patch.object(course_runner,'Runner'), patch('course_workflow.profile'),
                  patch.object(course_runner,'execute_courses',return_value=[self.row]),redirect_stdout(out)):
                self.assertEqual(course_runner.main(),0)
            data=json.loads(out.getvalue())
            self.assertEqual(data['courses'][0]['scheduler_sync_prompt']['stage'],'rough_cut_ready')
            stored=self.run/'observability/last-runner-result.json'
            self.assertNotIn(b'scheduler_sync_prompt',stored.read_bytes())

    def test_acceptance_and_resolve(self):
        import media_engine
        for stage in ('accept','accept-resolve'):
            argv=[stage,'--course',self.course,'--run',self.run]
            result = {'approved':True}
            raw = self.cli(media_engine,argv,stage.replace('-','_'),result)
            hint = json.loads(raw)['scheduler_sync_prompt']
            self.assertEqual(hint['stage'],'rough_cut_ready')
            self.assertEqual(hint['action'],'ask_user_before_sync')
            self.assertNotIn('private',raw)
            self.assertIn('人工听审',hint['message'])
            self.marker.unlink()
            self.assertEqual(self.cli(media_engine,argv,stage.replace('-','_'),result),'{"approved": true}\n')
            self.marker.write_text('{"lecture_key":"L1"}')

    def test_return_only_on_successful_publication(self):
        import heygen_return
        argv=['--course',self.course,'--run',self.run,'--request','request','--status-json','status']
        for status,versioned,expect in [('waiting-for-segments',False,False),('waiting-for-aux-assets',True,False),
                                        ('handoff-ready',False,True),('handoff-ready',True,True),
                                        ('already-handed-off',False,False),('already-handed-off',True,True)]:
            result = dict(status=status,handoff='handoff.json')
            raw=self.cli(heygen_return,argv+(['--new-base'] if versioned else []),'receive',result)
            if expect:
                self.assertEqual(json.loads(raw)['scheduler_sync_prompt']['stage'],'heygen_returned')
            else:
                self.assertEqual(raw,json.dumps(result,ensure_ascii=False)+'\n')

    def test_pre_render_never_asks_now(self):
        index={'status':'pre-render-ready'}
        hint=hints.prompt(index,self.course,'fine_edit_pre_render')['scheduler_sync_prompt']
        self.assertIn('不得提议',hint['message'])
        self.assertIn('正式渲染并验收',hint['message'])
        self.marker.unlink()
        self.assertIs(hints.prompt(index,self.course,'fine_edit_pre_render'),index)


if __name__ == '__main__':
    unittest.main()
