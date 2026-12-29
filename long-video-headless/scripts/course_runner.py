#!/usr/bin/env python3
# coding: utf-8
"""Course-level command DAG: fail-fast, hash cache, checkpoints and measured machine stages."""
import argparse
import ast
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
import copy
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from course_plan import (load, require, sha, check_source, frame_cues, course_run_directory,
                         require_course_run_directory, require_no_symlinks, course_temporary_path)
from resolve_course import (AUX_AUDIO_POLICY, SDK_PAUSED_EXIT, SDK_RETRY_EXIT, ResolveWritePaused,
                            auxiliary_scene_ranges, auxiliary_layout, load_protected_chanting_actions, sdk_uncertainty_path)
from fractions import Fraction
# LV_OBSERVABILITY_V1
import observability as obs


class ReviewPending(RuntimeError):
    def __init__(self, report):
        super().__init__(f'二号待核，见 {report}')
        self.report = report


class SceneSlots:
    """Atomic FIFO leases shared by all scene subprocesses in this batch."""
    def __init__(self,capacity):
        self.capacity=capacity;self.free=capacity;self.condition=threading.Condition();self.queue=[]

    @contextmanager
    def lease(self,count):
        require(0<count<=self.capacity,'Scene workers exceed shared budget')
        ticket=object();started=time.monotonic()
        with self.condition:
            self.queue.append(ticket)
            try:
                self.condition.wait_for(lambda:self.queue[0] is ticket and self.free>=count)
                self.queue.pop(0);self.free-=count;self.condition.notify_all()
            except BaseException:
                self.queue.remove(ticket);self.condition.notify_all();raise
        try:yield time.monotonic()-started
        finally:
            with self.condition:self.free+=count;self.condition.notify_all()


SDK_CALL_LIMITS = {'connect':20, 'probe':20, 'switch-save':45, 'load-project':45,
                   'create-project':45, 'save-project':45}
PROJECT_TRANSITIONS = {'switch-save','load-project','create-project'}
PENDING_REPORTS = {'residual_review':'residual-report.json', 'picture_plan':'short-picture-pending.json',
                   'decisions':'gap-pending.json', 'anchor_plan':'anchor-insert-pending.json'}
REVIEW_EXIT = 76
REVIEW_RANGES = {
    'scenes': [('scan.json', 'candidates', 'source-frame-points'),('scene-evidence.json','windows','source-frames')],
    'decisions': [('interpretation-candidates.json', 'candidates', 'source-frames'),
                  ('evidence-windows.json','windows','source-frames'),
                  ('source-languages.json','pending','language-facts'),
                  ('source-cleanup.json', 'dark_entries', 'source-frames'),
                  ('scenes.json', 'shots', 'source-frames')],
    'residual_review': [('residual-candidates.json', 'candidates', 'source-and-timeline-frames'),
                        ('residual-evidence-windows.json','windows','source-frames')],
    'anchor_plan': [('scenes.json', 'shots', 'source-frames'), ('edit.json', 'no_dub_gaps', 'source-and-timeline-frames'),
                    ('edit.json', 'insert_boundaries', 'timeline-boundaries')],
    'finish_check': [('edit.json', 'finish_catalog.joins', 'timeline-frame-points'),
                     ('cleanup.json', 'dark_entries', 'timeline-frames')],
}
PENDING_RANGES = {
    'anchor_plan': [('candidates','source-and-timeline-frames')],
    'decisions': [('candidates', 'source-frames')],
    'residual_review': [('repeat', 'source-and-timeline-frames'), ('uncertain', 'source-and-timeline-frames'),
                        ('gap_cleanup', 'source-and-timeline-frames'),
                        ('initial_pending', 'source-and-timeline-frames')],
    'picture_plan': [('candidates', 'source-and-timeline-frames')],
}


def review_request(run, stage, outputs, evidence, *, report=None, course=None, no_interpretation=False, python_executable=None):
    if report:
        require(report.is_file(), f'待补证回执缺失：{report}')
    sources = ([(report.name, key, coords) for key, coords in PENDING_RANGES[stage]]
               if report else REVIEW_RANGES.get(stage, []))
    tables = {}
    locations = []
    input_paths = set(evidence)
    fields = {'id', 'candidate_id', 'frame', 'source_frames', 'source_ranges', 'timeline_frames',
              'output_range', 'range', 'start', 'end', 'class', 'before', 'after', 'reason', 'reasons', 'outcome', 'status',
              'visual_protected', 'audio_uncertain'}
    fields.update(('kind','role','audio','picture','candidate_ids','boundary_frame'))
    for filename, key, coordinates in sources:
        path = run/filename
        if (not report and str(path) not in input_paths) or not path.is_file():
            continue
        if path not in tables:
            tables[path] = load(path)
        rows = tables[path]
        for part in key.split('.'):
            rows = rows.get(part, {})
        if rows:
            locations.append({'report':str(path), 'field':key, 'coordinates':coordinates, 'count':len(rows),
                              'preview':[{k:v for k,v in row.items() if k in fields} for row in rows[:8]]})
    if report and stage == 'residual_review':
        pending = tables[report]
        if pending.get('repeat') or pending.get('gap_cleanup') or pending.get('initial_pending'):
            outputs.append(str(run/'reviews/decisions.json'))
        if pending.get('uncertain'):
            outputs.append(str(run/'reviews/residual.json'))
    if stage == 'decisions':
        snapshot = run/'01.sdk.json'
        if str(snapshot) in input_paths and snapshot.is_file():
            from interpretation_review import caption_gaps
            before = tables[snapshot] if snapshot in tables else load(snapshot)
            gaps = caption_gaps([(c['start'],c['end']) for c in before['tracks']['subtitle']], before['end'])
            locations.append({'report':str(snapshot), 'coordinates':'source-frames', 'field':'subtitle_gaps',
                              'count':len(gaps), 'preview':gaps[:8], 'proposed_action':'clear-except-verified-events'})
    packet_name=('decision-evidence-windows.json' if report and stage=='decisions' else
                 'scene-evidence.json' if stage=='scenes' else
                 'residual-evidence-windows.json' if stage=='residual_review' else
                 'finish-evidence.json' if stage=='finish_check' else 'evidence-windows.json')
    prepared=Path(load(report).get('prepared_evidence','')) if report and stage=='decisions' else run/packet_name
    consume={'packet':str(prepared),'action':'read-prepared-audio-and-picture; submit only unresolved local results',
             'result_field':'local_review_results','record_command':'speech_evidence.py record-review',
             'reuse':'same source frames and hashes: no repeated extraction or review',
             'picture_scope':'frame samples locate conflicts; continuous evidence still requires a targeted clip'} if prepared.is_file() else None
    adapter = None
    try:
        from stage_router import STAGE_ROUTING, route_request
        if stage in STAGE_ROUTING:
            adapter = route_request(
                stage, pending_report=report, outputs=outputs, course=course, run=run,
                python_executable=(python_executable or sys.executable),
                no_interpretation=no_interpretation,
            )
    except Exception:
        adapter = None
    req = {'stage':stage, 'outputs_needed_from_agent':outputs, 'evidence':evidence, 'frame_locations':locations,
           'prepared_review':consume,'owner':'agent','terminal':False,
           'auto_continue': True, 'requires_user_input': False,
           'instruction':'由 Agent 按 review_adapter 执行 v2 确定性流水线（优先使用 subscription_runner.py plan/record/verify 与 deterministic_compiler.py，见 references/headless-commands.md），普通可修问题按规则自主修复、复检并执行 resume_argv 续跑（勿反复停下问用户“是否继续”），未变窗口不重抽帧送审'}
    if adapter is not None:
        req['review_adapter'] = adapter
    return req


def _classify_runner_pause(status, blocking_stage, error_text, requests):
    """Distinguish genuine user-required stops from Agent-recoverable check failures."""
    text = f'{blocking_stage or ""} {error_text or ""}'.lower()
    user_signals = (
        'actual_listening_pass', 'text_only', 'needs-listening',
        'needs_confirmation', 'classification conflicts',
        '源视频已变化', '原中文字幕已变化', 'missing', 'ffmpeg', 'libass',
        'vfr', 'fps', 'frame_rate', 'unsupported', '授权', 'approval',
    )
    if any(tok in text for tok in user_signals) and not requests:
        return {
            'auto_continue': False,
            'requires_user_input': True,
            'recovery_guidance': f'检测到需人工/环境介入的阻断项（{blocking_stage or status}）：{error_text}',
        }
    hint_map = {
        'finish_check': '请读取 evidence/join-review/failing-joins.json 或 editorial-qc.json，按规则补剪/补证后重跑 Stage 6 与 deterministic_compiler.py finish，再执行 resume_argv 续跑（勿等用户说“继续”）。',
        'decisions': '请读取 gap-pending.json，按 review_adapter 补齐局部听看取证并编译 deterministic_compiler.py decisions，再执行 resume_argv 续跑（勿等用户说“继续”）。',
        'residual_review': '请读取 residual-report.json，按规则补剪/复听后重跑 deterministic_compiler.py residual 或 decisions，再执行 resume_argv 续跑（勿等用户说“继续”）。',
        'anchor_plan': '请读取 anchor-insert-pending.json 或 Stage 4 产物，补齐中插/视觉取证并编译 anchors，再执行 resume_argv 续跑（勿等用户说“继续”）。',
        'picture_plan': '请读取 short-picture-pending.json，完成短镜头取证并重跑 picture 编译，再执行 resume_argv 续跑（勿等用户说“继续”）。',
    }
    return {
        'auto_continue': True,
        'requires_user_input': False,
        'recovery_guidance': hint_map.get(
            blocking_stage,
            f'阶段 {blocking_stage or status} 可由 Agent 按 Skill 规则自主补证/修复、复检并执行 resume_argv 续跑，无需询问用户“是否继续”。',
        ),
    }


def evidence_paths(bundle):
    paths=set();seen=set()
    for row in bundle.get('local_review_results',[]):paths.add(row['path'])
    for row in bundle.get('evidence_files',{}).values():
        path=row['path'];paths.add(path)
        if path in seen or row.get('kind') not in ('raw_audio_analysis','semantic_review'):continue
        seen.add(path)
        if Path(path).is_file():
            try:data=load(path)
            except (ValueError,OSError):continue  # Stage validation reports the concrete bad proof.
            paths.update(r['path'] for key in ('source_records','picture_inputs') for r in data.get(key,[]))
    for row in bundle.get('local_review_results',[]):
        if Path(row['path']).is_file():
            try:data=load(row['path'])
            except (ValueError,OSError):continue
            audio=data.get('audio')
            if audio:paths.add(audio['path'])
            paths.update(r['path'] for r in data.get('picture',[]))
    return paths


def batch_status(results):
    statuses = {r['status'] for r in results}
    if statuses == {'delivered'}:
        return 'delivered', 0
    if not statuses or 'failed' in statuses:
        return 'failed', 1
    if statuses & {'needs-agent', 'needs-evidence'}:
        return 'in-progress', REVIEW_EXIT
    return 'paused-resolve', SDK_PAUSED_EXIT


def failure_status(error):
    if isinstance(error, ResolveWritePaused):
        return 'paused-resolve'
    if isinstance(error, ReviewPending):
        return 'needs-evidence'
    return 'failed'


def atomic(path, data):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as f:
        json.dump(data, f, ensure_ascii=False, indent=2); f.write('\n'); tmp = f.name
    os.replace(tmp, path)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class RunLockBusy(BlockingIOError):
    """The file was opened, but another operation owns its lock."""


@contextmanager
def run_lock(path, *, wait=False):
    path = Path(path)
    with path.open('a+b') as f:
        if os.name == 'nt':
            import msvcrt
            # This lock covers the first byte, including on an empty file.
            f.seek(0)
            def acquire():
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

            busy_errors = (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
        else:
            import fcntl
            def acquire():
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

            busy_errors = (errno.EACCES, errno.EAGAIN)
        while True:
            try:
                acquire()
            except OSError as exc:
                if exc.errno not in busy_errors:
                    raise
                if not wait:
                    raise RunLockBusy(exc.errno, exc.strerror, str(path)) from exc
                time.sleep(0.15)
            else:
                break
        yield


def preflight(course, config, offline=False):
    require(sys.version_info >= (3, 10), 'Use the configured Python >=3.10; do not fall back to another interpreter')
    require(Path(config['python']).resolve() == Path(sys.executable).resolve(), 'Run with the exact configured Python')
    require(config.get('required_modules') is not None and config.get('models') is not None,
            'Declare required_modules and local model files before computation')
    from setup_env import resolve_binary
    try:
        from ffmpeg_env import ffmpeg_subprocess_env
    except ImportError:
        ffmpeg_subprocess_env = None
    observed_bins = {}
    for binary in ('ffmpeg', 'ffprobe'):
        bpath = resolve_binary(binary)
        require(bpath, 'Install '+binary+' and expose it on PATH (or set LV_FFMPEG_BIN / LV_FFPROBE_BIN)')
        cmd_bin = bpath if (os.environ.get('LV_FFMPEG_BIN' if binary == 'ffmpeg' else 'LV_FFPROBE_BIN') or (bpath and Path(bpath).is_file())) else binary
        sub_env = ffmpeg_subprocess_env(bin_path=cmd_bin) if callable(ffmpeg_subprocess_env) else None
        proc = subprocess.run([cmd_bin, '-version'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15, check=True, env=sub_env)
        out_text = proc.stdout if isinstance(proc.stdout, str) else ''
        first_line = out_text.splitlines()[0] if out_text.splitlines() else None
        observed_bins[binary] = {'path': bpath, 'ok': True, 'version': first_line}
    if not offline and os.environ.get('LV_SKIP_ENGINE_CHECK') != '1':
        from setup_env import check_engines, check_package_integrity, check_provider_config
        # Only skip binary version parsing when subprocess.run is mocked without text output in unit tests.
        if all(observed_bins[b]['version'] is not None for b in ('ffmpeg', 'ffprobe')):
            eng = check_engines(binaries=observed_bins, smoke_ffmpeg=False)
            require(eng['ok'], 'Engine version check failed: ' + '; '.join(eng['failures']))
        if os.environ.get('LV_SKIP_AUDIO_BACKEND_CHECK') != '1':
            prov = check_provider_config()
            require(
                prov['ready'],
                f"Audio listening backend check failed ({prov.get('active_backend')}): "
                f"{prov.get('blocking_reason') or 'no audio-capable backend'}. "
                f"{prov.get('recommended_action') or ''}",
            )
        if os.environ.get('LV_ALLOW_DIRTY_SKILL') != '1':
            pkg = check_package_integrity()
            require(
                pkg['ok'],
                f"Skill package integrity mismatch (version={pkg.get('version')}, "
                f"missing={pkg['missing'][:5]}, modified={pkg['modified'][:5]}); "
                "re-install the official release package or run setup_env.py doctor",
            )
    # Validate dependencies without requiring an active Resolve session for file work.
    modules = list(config['required_modules'])
    for module in modules:
        result = subprocess.run([sys.executable, '-c', 'import importlib; importlib.import_module(__import__("sys").argv[1])', module],
                                capture_output=True, timeout=90)
        remedy = ('; check the configured launcher and official SDK module/library paths'
                  if module == 'DaVinciResolveScript' else '; install requirements.txt with '+sys.executable)
        require(result.returncode == 0, 'Missing/unusable module '+module+remedy)
    for model in config['models']:
        require(Path(model).is_file() and Path(model).stat().st_size > 0, 'Prepare local model file: '+model)
    m = load(course)
    journal_path = Path(course).resolve().parent / '.relocate-journal.json'
    require(
        not journal_path.is_file(),
        f'Unfinished relocation journal detected at {journal_path}; run course_relocate.py recover before resuming',
    )
    cues = check_source(m)
    frame_cues(cues, Fraction(m['source']['rate']), m['source']['frames'])
    require(len(set(m['timelines'].values())) == 3, 'Three timeline names must be unique')
    # Full source hash is computed once per source identity, then pinned to this stat tuple.
    return {'course_sha256': sha(course), 'subtitle_sha256': sha(m['srt']), 'source': m['source'],
            'python': sys.executable, 'offline': offline}


def stage_code(step, expand):
    """Hash only this command's local import closure plus declared dynamic code."""
    queue=[Path(expand(x)).resolve() for argv in (step['argv'], step.get('reconcile_argv', []))
           for x in argv if x.endswith('.py')]
    queue += [Path(expand(x)).resolve() for x in step.get('code_inputs',[])]
    result={}
    while queue:
        path=queue.pop()
        if str(path) in result:continue
        require(path.is_file(),'Missing stage code: '+str(path));result[str(path)]=sha(path)
        if path.suffix!='.py':continue
        tree=ast.parse(path.read_text(encoding='utf-8'),filename=str(path))
        for node in ast.walk(tree):
            names=[x.name for x in node.names] if isinstance(node,ast.Import) else [node.module] if isinstance(node,ast.ImportFrom) and node.module else []
            for name in names:
                local=path.parent/(name.split('.')[0]+'.py')
                if local.is_file():queue.append(local.resolve())
    return result


def source_hash_cached(video, directory):
    from scene_detection import identity
    video=Path(video).resolve();directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    bound=[str(video),identity(video)];key=digest(bound);path=directory/(key+'.json')
    with run_lock(directory/(key+'.lock'), wait=True):
        old=load(path) if path.exists() else {}
        if old.get('identity')!=bound:
            old={'identity':bound,'sha256':sha(video)}
            require(identity(video)==bound[1],'Source changed during full hashing');atomic(path,old)
        require(identity(video)==bound[1],'Source changed during cache lookup')
    return old


class Runner:
    def __init__(self, course, config, run, resume=False, offline=False, *, received_at=None, config_path=None):
        self.course=Path(course).resolve(); self.config=config
        self.builtin = config.get('workflow') == 'rough-cut'
        self.run = (require_course_run_directory(load(self.course), run)
                    if self.builtin and not offline else Path(run).resolve())
        if self.builtin and not offline:
            require_no_symlinks(self.run)
        self.run.mkdir(parents=True, exist_ok=True); self.resume=resume; self.offline=offline
        self.mutex=threading.Lock(); self.state_path=self.run/'state.json'
        self.received_at = time.time() if received_at is None else received_at
        self.vars={'python':sys.executable,'scripts':str(Path(__file__).parent.resolve()),
                   'course':str(self.course),'run':str(self.run)}
        self.config_path = Path(config_path).resolve() if config_path else None
        from scene_detection import worker_budget
        self.scene_slots=SceneSlots(min(config.get('scene_process_budget',4),worker_budget()))
        self.scene_workers=self.scene_slots.capacity
        self.scene_wait_seconds=0
        self.scene_pool=None

    def continuation(self):
        launcher = sys.executable
        argv = [launcher, str(Path(__file__).resolve()), '--course', str(self.course), '--run', str(self.run)]
        if self.config_path:
            argv += ['--config', str(self.config_path)]
        if self.config.get('interpretation'):
            argv += ['--interpretation', self.config['interpretation']]
        for key, flag in (('video_category', '--category'), ('video_subprofile', '--subprofile')):
            if self.config.get(key):
                argv += [flag, self.config[key]]
        if self.config.get('render_review_mp4') is not None:
            argv.append('--render-review-mp4' if self.config['render_review_mp4'] else '--no-render-review-mp4')
        if self.offline:
            argv.append('--offline')
        return [*argv, '--resume']

    def load_state(self):
        if self.builtin:
            (self.run/'reviews').mkdir(exist_ok=True)
        if self.state_path.exists():
            require(self.resume, 'Run exists; use --resume')
            self.state=load(self.state_path)
            require(self.state.get('course_path', str(self.course)) == str(self.course), 'Run bound to another course')
        else:
            self.state={'schema':1, 'stages':{}, 'invocations':[], 'assumptions':[
                'Delete verified packaged intro in working copy; retain source timeline',
                'Use joint machine evidence without intermediate human confirmation',
                'Recheck uncertain speech with local evidence and protect independently meaningful interactions'],
                'human_review_status':'not-recorded', 'final_pass':False}
        if self.config.get('content_route'):
            self.state['content_route'] = self.config['content_route']
        self.state.setdefault('course_path', str(self.course))
        self.state.setdefault('received_at_epoch', self.received_at)
        # Worker counts are scheduling facts, never pinned semantic input/cache keys.

    def expand(self, value):
        for key, text in self.vars.items(): value=value.replace('{'+key+'}', text)
        return value

    def save(self): atomic(self.state_path,self.state)

    def outputs(self, step):
        result={}
        for value in step['outputs']:
            p=Path(self.expand(value)); require(p.is_file(), 'Missing output: '+str(p)); result[str(p)]=sha(p)
        return result

    def key(self, step):
        paths=[self.expand(x) for x in step.get('inputs',[])]
        for value in step.get('evidence_inputs', []):
            paths.extend(evidence_paths(load(self.expand(value))))
        code=stage_code(step,self.expand)
        dependencies={}
        for dep in step.get('needs',[]):
            outputs=self.state['stages'][dep]['outputs']
            selected=step.get('dependency_outputs',{}).get(dep)
            if selected is not None:
                keys=[self.expand(x) for x in selected]
                require(all(k in outputs for k in keys),'Selected dependency output missing: '+dep)
                outputs={k:outputs[k] for k in keys}
            dependencies[dep]=outputs
        semantic=dict(step)
        if step.get('resource')=='scene-scan':
            argv=list(semantic['argv'])
            if '--workers' in argv:
                i=argv.index('--workers');del argv[i:i+2]
            semantic['argv']=argv
        optional={self.expand(p):sha(self.expand(p)) if Path(self.expand(p)).is_file() else None
                  for p in step.get('optional_inputs',[])}
        for item in step.get('optional_evidence_inputs',[]):
            path=Path(self.expand(item))
            if path.is_file():
                for item in evidence_paths(load(path)):
                    target=Path(item);optional[str(target)]=sha(target) if target.is_file() else None
        binding=self.binding
        if self.builtin and step['id'] in ('scene_scan', 'scene_evidence', 'scenes', 'source_cleanup_scan'):
            binding={k:self.binding.get(k) for k in ('source', 'source_sha256', 'subtitle_sha256', 'python', 'offline')}
        if self.builtin and step.get('binding_scope')=='source-audio':
            from speech_evidence import audio_binding
            binding={k:self.binding.get(k) for k in ('source','python','offline')}
            binding['audio']=audio_binding(load(self.course))
        if step['id'] not in ('scene_scan', 'scene_evidence', 'scenes', 'audio_analysis', 'source_cleanup_scan') and self.config.get('content_route'):
            semantic['policy_digest'] = self.config['content_route']['policy_digest']
        return digest([binding,semantic,{p:sha(p) if Path(p).is_file() else None for p in set(paths)},code,dependencies,optional])

    def cached_outputs_match(self, step, previous):
        try:
            if previous.get('outputs')!=self.outputs(step):return False
            if step.get('prepared_media'):
                for output in step['outputs']:
                    for row in load(self.expand(output)).get('windows',[]):
                        media=[*row.get('picture',[]),*([row['audio']] if row.get('audio') else []),*([row['video']] if row.get('video') else [])]
                        for entry in media:
                            if not Path(entry['path']).is_file() or sha(entry['path'])!=entry['sha256']:return False
            return True
        except (ValueError, OSError):return False

    def sdk_command(self, argv, step, key, env, *, phase, timeout, log=None):
        fence = sdk_uncertainty_path()
        with tempfile.TemporaryDirectory(dir=self.run,prefix='.sdk-call-') as tmp, tempfile.TemporaryFile() as output, \
                tempfile.TemporaryFile() as errors:
            progress = Path(tmp)/'progress.json'
            command = [self.expand(arg) for arg in argv]
            started = time.monotonic()
            observed = {'operation':phase,'started':started,'mutates':phase=='apply' and not self.builtin}
            with subprocess.Popen(command,stdout=log if log is not None else output,stderr=errors,
                                  env={**env,'LV_RESOLVE_PROGRESS':str(progress)}) as child:
                def remember_unknown():
                    if (observed.get('mutates') or observed.get('stage_mutates')) and not fence.is_file():
                        atomic(fence,{'run':str(self.run),'stage':step['id'],'input_fingerprint':key,
                                      'operation':observed['operation'],
                                      'project_transition':observed['operation'] in PROJECT_TRANSITIONS
                                                           and not observed.get('stage_mutates')})
                try:
                    while child.poll() is None:
                        if progress.is_file():
                            observed = load(progress)
                        now = time.monotonic()
                        operation = observed['operation']
                        limit = SDK_CALL_LIMITS.get(operation,timeout)
                        if now-started >= timeout or now-observed['started'] >= limit:
                            remember_unknown()
                            raise ResolveWritePaused(f'Resolve SDK 超时（{operation}）。保留检查点，恢复后先回读',
                                                     retryable=True)
                        try:
                            child.wait(timeout=min(0.25,timeout-(now-started),limit-(now-observed['started'])))
                        except subprocess.TimeoutExpired:
                            pass
                except BaseException:
                    try:
                        if progress.is_file():
                            observed = load(progress)
                        remember_unknown()
                    finally:
                        if child.poll() is None:
                            child.kill()  # Only terminate this SDK client, never Resolve.
                    raise
                if child.returncode < 0 or child.returncode in (SDK_PAUSED_EXIT,SDK_RETRY_EXIT):
                    if progress.is_file():
                        observed = load(progress)
                    remember_unknown()
                if child.returncode < 0:
                    raise ResolveWritePaused(f'Resolve SDK 客户端中断（{observed["operation"]}），恢复后先回读',
                                             retryable=True)
            output.seek(0); errors.seek(0)
            stderr = errors.read()
            if log is not None and stderr:
                log.write(stderr)
            return subprocess.CompletedProcess(command,child.returncode,
                                               output.read().decode('utf-8','replace'),
                                               stderr.decode('utf-8','replace'))

    def probe_sdk(self, step, key, *, recovering=False):
        env = dict(os.environ,PYTHONUTF8='1')
        if recovering:
            env['LV_RESOLVE_RECOVER_READ_ONLY'] = '1'
        result = self.sdk_command(['{python}','{scripts}/course_workflow.py','sdk_probe',
                                   '--course','{course}','--run','{run}'],
                                  step,key,env,phase='probe',timeout=SDK_CALL_LIMITS['probe'])
        if result.returncode in (SDK_PAUSED_EXIT,SDK_RETRY_EXIT):
            raise ResolveWritePaused(result.stderr.strip() or 'Resolve SDK 暂不可读',
                                     retryable=result.returncode==SDK_RETRY_EXIT)
        require(result.returncode==0,'Resolve SDK 探测失败：'+result.stderr[-1000:])

    def recover_sdk(self):
        path = sdk_uncertainty_path()
        if not path.is_file():
            return
        pending = load(path)
        if pending['run']!=str(self.run):
            raise ResolveWritePaused(f"Resolve 有待核对的 SDK 操作：{pending['run']} / {pending['stage']}")
        step, = [step for step in self.config['stages'] if step['id']==pending['stage']]
        key = pending['input_fingerprint']
        if self.key(step)!=key:
            raise ResolveWritePaused('待回读的 SDK 操作输入已变化，须先恢复该次计划的版本')
        if pending['project_transition']:
            self.probe_sdk(step,key,recovering=True)
        else:
            try:
                self.reconcile(step,key,{},recovering=True)
            except ValueError as exc:
                raise ResolveWritePaused(f"Resolve 写入结果仍待定点核对（{step['id']}）：{exc}") from exc
        path.unlink()

    def reconcile(self, step, key, attempt, previous_key=None, *, recovering=False):
        require(step.get('reconcile_argv'), 'SDK outcome uncertain; provide read-only reconcile_argv; never retry blindly')
        env=dict(os.environ, LV_STAGE_FINGERPRINT=key, LV_PREVIOUS_STAGE_FINGERPRINT=previous_key or '', PYTHONUTF8='1')
        if recovering:
            env['LV_RESOLVE_RECOVER_READ_ONLY'] = '1'
        p=self.sdk_command(step['reconcile_argv'],step,key,env,phase='reconcile',timeout=step.get('timeout',600))
        if p.returncode in (SDK_PAUSED_EXIT,SDK_RETRY_EXIT):
            raise ResolveWritePaused(p.stderr.strip() or 'Resolve 暂停写入',retryable=p.returncode==SDK_RETRY_EXIT)
        require(p.returncode==0, 'Read-only SDK reconciliation failed: '+p.stderr[-1000:])
        result=json.loads(p.stdout)
        require(result.get('input_fingerprint')==key and type(result.get('complete')) is bool,
                'Reconcile response must bind input_fingerprint and complete')
        require(not result.get('ambiguous'), 'SDK state ambiguous; correct reconciliation before writing')
        # Incomplete is safe to retry only when adapter proves no earlier side effect exists.
        require(result['complete'] or result.get('safe_to_apply') is True, 'Incomplete SDK operation not safe to retry')
        attempt['reconciliation']=result
        return result['complete']

    def stage(self, step, submitted_at=None):
        queue_seconds=max(0,time.monotonic()-submitted_at) if submitted_at is not None else None
        if step.get('resource')=='scene-scan':
            with self.scene_slots.lease(self.scene_workers) as seconds:
                self.scene_wait_seconds=seconds
                return self._stage(step, queue_seconds)
        if step.get("kind")=="sdk":
            lock=Path(tempfile.gettempdir())/("long-video-resolve-runner-"+str(os.getuid() if hasattr(os,"getuid") else os.getlogin())+".lock")
            for attempt in range(3):
                try:
                    with run_lock(lock, wait=True):
                        return self._stage(step, queue_seconds)
                except ResolveWritePaused as exc:
                    if not exc.retryable or attempt==2:
                        raise
                    time.sleep(2**attempt)
        return self._stage(step, queue_seconds)

    def _stage(self, step, queue_seconds=None):
        name=step['id']; started=time.time(); tick=time.monotonic()
        attempt={'status':'running','start':datetime.now(timezone.utc).isoformat(),
                 'input_fingerprint':None,'exit_code':None,'error':None,'outputs':{},
                 'invocation_id':getattr(self,'trace_invocation_id',None),'executor_queue_seconds':queue_seconds,
                 'subprocess_attempts':[]}
        if step.get('resource')=='scene-scan':
            attempt['scene_scheduling']={'workers':self.scene_workers,'batch_budget':self.scene_slots.capacity,
                                         'queue_seconds':self.scene_wait_seconds}
        # Copy-on-publish: only this thread mutates `attempt`; shared `self.state` receives locked deep copies.
        with self.mutex:
            previous=copy.deepcopy(self.state['stages'].get(name,{}))
            attempts=list(previous.get('attempts',[]))+[copy.deepcopy(attempt)]
            attempt_idx=len(attempts)-1
            self.state['stages'][name]={**previous,'attempts':attempts}
            self.save()
        stage_updates={}
        try:
            with obs.clock(attempt,'hash_seconds'):
                key=self.key(step)
            attempt['input_fingerprint']=key
            sdk=step.get('kind')=='sdk'
            if sdk:
                self.recover_sdk()
                if not self.builtin:
                    self.probe_sdk(step,key)
            unchanged=previous.get('input_fingerprint')==key
            if sdk and (previous or step.get('reconcile_first')):
                require(self.builtin or unchanged or previous.get('status') != 'passed' and
                        not any(a.get('input_fingerprint') not in (None, key) for a in previous.get('attempts', [])),
                        'SDK inputs changed; create a new version/run and reconcile target IDs')
                with obs.clock(attempt,'reconcile_seconds'):
                    complete=self.reconcile(step,key,attempt,previous.get('input_fingerprint'))
            else:complete=False
            with obs.clock(attempt,'cache_check_seconds'):
                cached = unchanged and previous.get('status')=='passed' and self.cached_outputs_match(step, previous)
            if (cached and not sdk) or complete:
                with obs.clock(attempt,'output_check_seconds'):
                    attempt.update(status='cache-hit',exit_code=0,outputs=self.outputs(step))
            else:
                retries=1 if sdk else int(step.get('attempts',3))
                require(1<=retries<=3,'attempts must be 1..3')
                try:
                    from ffmpeg_env import ffmpeg_subprocess_env
                    base_env = ffmpeg_subprocess_env()
                except Exception:
                    base_env = dict(os.environ)
                env=dict(base_env, LV_STAGE_FINGERPRINT=key, LV_SOURCE_SHA256=self.binding['source_sha256'],
                         LV_RECEIVED_AT_EPOCH=str(self.state['received_at_epoch']), PYTHONUTF8='1')
                env.pop('LV_ROUGH_OFFLINE_FIXTURE',None)
                if self.offline:
                    env['LV_ROUGH_OFFLINE_FIXTURE'] = '1'
                for n in range(retries):
                    sub={'ordinal':n+1,'start_epoch':time.time(),'exit_code':None,'error':None}
                    attempt['subprocess_attempts'].append(sub)
                    with (self.run/(name+'.log')).open('ab') as log:
                        try:
                            with obs.clock(attempt,'process_seconds'), obs.clock(sub,'seconds'):
                                p = (self.sdk_command(step['argv'],step,key,env,phase='apply',
                                                      timeout=step.get('timeout',1800),log=log) if sdk else
                                     subprocess.run(self.command(step),stdout=log,stderr=subprocess.STDOUT,
                                                    timeout=step.get('timeout',1800),env=env))
                            sub['exit_code']=p.returncode
                            attempt['exit_code']=p.returncode
                            if sdk and p.returncode in (SDK_PAUSED_EXIT,SDK_RETRY_EXIT):
                                raise ResolveWritePaused(p.stderr.strip() or f'Resolve 暂停写入，见 {self.run/(name+".log")}',
                                                         retryable=p.returncode==SDK_RETRY_EXIT)
                            if self.builtin and p.returncode == REVIEW_EXIT and name in PENDING_REPORTS:
                                raise ReviewPending(self.run/PENDING_REPORTS[name])
                        except subprocess.TimeoutExpired:
                            sub['error']='TimeoutExpired'
                            if n+1 == retries:
                                raise
                        except BaseException as sub_error:
                            sub['error']=type(sub_error).__name__
                            raise
                    if attempt['exit_code']==0:break
                    if n+1<retries:
                        with obs.clock(attempt,'retry_wait_seconds'):time.sleep(2**n)
                require(attempt['exit_code']==0,'Stage failed; see '+str(self.run/(name+'.log')))
                with obs.clock(attempt,'output_check_seconds'):
                    attempt.update(status='passed',outputs=self.outputs(step))
            stage_updates={'status':'passed','input_fingerprint':key,'outputs':copy.deepcopy(attempt['outputs'])}
        except BaseException as exc:
            status = failure_status(exc)
            attempt.update(status=status,error=type(exc).__name__+': '+str(exc))
            stage_updates={'status':status}
            raise
        finally:
            if step.get('resource')=='scene-scan':
                attempt['scene_scheduling']['cache_hit']=attempt['status']=='cache-hit'
                attempt['scene_scheduling']['executed_workers']=0 if attempt['status']=='cache-hit' else self.scene_workers
                timing=self.run/'scene-timings.json'
                if timing.is_file():attempt['scene_scheduling']['last_scan']=load(timing)
            attempt.update(end=datetime.now(timezone.utc).isoformat(),seconds=time.monotonic()-tick,start_epoch=started)
            published=copy.deepcopy(attempt)
            with self.mutex:
                self.state['stages'][name]['attempts'][attempt_idx]=published
                if stage_updates:
                    self.state['stages'][name].update(stage_updates)
                self.save()

    def command(self,step):
        argv=[self.expand(x) for x in step['argv']]
        if step.get('resource')=='scene-scan' and '--workers' in argv:
            argv[argv.index('--workers')+1]=str(self.scene_workers)
        return argv

    def validate_config(self):
        steps=self.config['stages']; ids=[x['id'] for x in steps]
        require(1<=int(self.config.get('workers',2))<=2, 'Shared course workers must be 1..2')
        required={'scene_scan','decisions','resolve_01','resolve_02','resolve_03','anchors','readback','finish_check'}
        if self.config.get('interpretation') != 'absent':
            required.add('audio_analysis')
        else:
            require('audio_analysis' not in ids, 'No-interpretation profile must omit audio_analysis')
        if self.builtin:
            required.update(('rough_delivery','picture_plan','picture_cleanup','cleanup_scan'))
            if self.config.get('interpretation') != 'absent':
                required.update(('interpretation_candidates','interpretation_evidence','residual_candidates','residual_evidence','residual_review'))
        require(required <= set(ids), 'Missing workflow stages: '+str(sorted(required-set(ids))))
        require(len(ids)==len(set(ids)), 'Duplicate stage IDs')
        graph={s['id']:set(s.get('needs',[])) for s in steps}
        require(all(d <= set(ids) for d in graph.values()), 'Missing dependency')
        def ancestors(name, seen=None):
            seen=set() if seen is None else seen
            require(name not in seen, 'Cyclic stage dependencies')
            return set().union(*(ancestors(x,seen|{name})|{x} for x in graph[name])) if graph[name] else set()
        deps={x:ancestors(x) for x in ids}
        order = {'resolve_01':{'scene_scan'},'decisions':required & {'audio_analysis','resolve_01'},
                 'resolve_02':{'decisions','resolve_01'},'resolve_03':{'resolve_02'},
                 'anchors':{'resolve_02'},'readback':{'anchors','resolve_02'},'finish_check':{'readback'}}
        if self.builtin:
            order.update(rough_delivery={'finish_check','anchors','decisions'},
                         picture_plan={'readback','anchors','scenes','decisions'},
                         picture_cleanup={'picture_plan'},
                         cleanup_scan={'picture_cleanup'},
                         resolve_03={'rough_delivery'})
            order['finish_check'].add('cleanup_scan')
            if 'residual_review' in required:
                order.update(interpretation_candidates={'audio_analysis','scenes'},
                             residual_candidates={'interpretation_candidates','resolve_02'},
                             residual_review={'residual_candidates'})
                order['decisions'].add('interpretation_candidates')
                for name in ('anchors','finish_check','rough_delivery'):
                    order[name].add('residual_review')
        else:
            order['readback'].add('resolve_03')
        for target, needs in order.items():
            require(needs <= deps[target], 'Wrong stage order: '+target)
        for stage in steps:
            require(stage.get('outputs') and stage.get('argv'), 'Stage missing command/outputs')
            if stage['id'].startswith('resolve_') or stage['id'] in ('anchors','picture_cleanup'):
                require(stage.get('kind')=='file', 'Timeline stages use the file backend')
            require(stage.get('kind')!='sdk', 'This skill uses the file backend')
            if stage['id']=='picture_cleanup':
                require('readback' in deps[stage['id']] and 'picture_cleanup' in deps['finish_check'],
                        'Picture cleanup must follow source readback and precede finish_check')
            selectors=stage.get('dependency_outputs',{})
            require(set(selectors)<=graph[stage['id']], 'Output selector must name a direct dependency')
            for dep,paths in selectors.items():
                declared=next(s for s in steps if s['id']==dep)['outputs']
                require(isinstance(paths,list) and paths and len(paths)==len(set(paths))
                        and set(map(self.expand,paths))<=set(map(self.expand,declared)), 'Invalid selected dependency outputs')
            # Validate adapters and all externally supplied inputs before full-source work.
            for token in stage['argv'][1:]:
                value=self.expand(token)
                if value.endswith('.py'):require(Path(value).is_file(), 'Prepare stage adapter: '+value)

    def execute(self, file_pool=None, sdk_pool=None):
        started=time.time(); invocation={'start_epoch':started,'status':'running','trace_id':obs.ident()}
        self.trace_invocation_id=invocation['trace_id']
        if self.builtin and not self.offline:
            require_course_run_directory(load(self.course), self.run)
            require_no_symlinks(self.run)
        with run_lock(self.run/'.lock'):
            self.load_state()
            invocation['runtime_metadata']=obs.safe(obs.runtime_metadata)
            obs.safe(obs.emit,self.run,'invocation_begin',invocation_id=self.trace_invocation_id)
            obs.safe(obs.observe_resume,self.run,self.state.get('requests',[]),self.trace_invocation_id)
            self.state.pop('requests', None)
            self.state.pop('blocking_stage', None)
            self.state.pop('completion_state', None)
            self.state.update(status='running', final_pass=False, autonomous_edit_pass=False)
            if (self.builtin and not self.offline) or self.config_path:
                self.state['resume_argv'] = self.continuation()
            self.state['invocations'].append(invocation);self.save()
            try:
                self.validate_config()
                t=time.monotonic(); self.binding=dict(preflight(self.course,self.config,self.offline))
                m=load(self.course); video=Path(m['source']['path'])
                if self.builtin and not self.offline:
                    default_cache = course_temporary_path(m, '.long-video-headless-cache')
                    cache_dir = Path(self.config.get('cache_dir', default_cache)).resolve()
                    require(cache_dir == default_cache, f'粗剪缓存必须在本课临时目录：{default_cache}')
                    require_no_symlinks(cache_dir)
                else:
                    cache_dir=Path(self.config.get('cache_dir',self.run.parent/'.long-video-headless-cache'))
                old=source_hash_cached(video,cache_dir/'source-hashes')
                atomic(self.run/'source-hash.json',old)
                self.binding['source_sha256']=old['sha256']
                self.state['binding']=self.binding;invocation['preflight_seconds']=time.monotonic()-t
                self.save()
                steps=self.config['stages']; ids=[s['id'] for s in steps]
                require(len(ids)==len(set(ids)),'Duplicate stage IDs')
                for s in steps:
                    require(s['id'].replace('_','').isalnum() and s['argv'] and s['outputs'],'Invalid stage specification')
                    require(set(s.get('needs',[]))<=set(ids),'Missing dependency')
                    require(s.get('kind') in ('analysis','file','sdk'),'Unknown stage kind')
                    if self.builtin and not self.offline:
                        require(all(Path(self.expand(path)).resolve().is_relative_to(self.run)
                                    for path in s['outputs']), '生产粗剪阶段不得写出课程运行目录')
                    if s['kind']=='sdk':require(not self.offline and s.get('reconcile_argv'),'Live SDK requires reconciliation')
                    # Every Python command must use the configured interpreter.
                    for argv in (s['argv'],s.get('reconcile_argv',[])):
                        if argv:
                            cmd=self.expand(argv[0]); base=Path(cmd).name
                            require(not base.startswith('python') or Path(cmd).resolve()==Path(sys.executable).resolve(),
                                    'All stages must use {python}')
                if file_pool is None:
                    with ThreadPoolExecutor(max_workers=int(self.config.get('workers',2))) as files, \
                            ThreadPoolExecutor(max_workers=1) as sdk,ThreadPoolExecutor(max_workers=1) as scans:
                        self.scene_pool=scans
                        requests = self.advance(steps, files, sdk)
                else:
                    requests = self.advance(steps, file_pool, sdk_pool)
                if requests:
                    self.state.update(status='needs-agent', requests=requests, final_pass=False)
                    invocation['status']='needs-agent'
                    return self.state
                self.state.pop('requests', None)
                autonomous = False
                if self.builtin and not self.offline:
                    self.receipts = self.delivery_receipts()
                    autonomous = True
                elif not self.offline:
                    readback=next(s for s in steps if s['id']=='readback')
                    report=load(self.expand(readback['outputs'][0]))
                    require(all(report.get(k) is True for k in ('mechanical_structure_pass',
                        'safe_deletions_verified','speech_boundary_policy_verified','live_readback_verified')),
                        'Readback incomplete; inspect report and retry failed stage')
                    require(report.get('content_evidence_pass') is True or
                            report.get('errors',{}).get('content_evidence')==['unresolved_review_turns'],
                            'Content evidence failed beyond retained review turns')
                    anchor=next(s for s in steps if s['id']=='anchors')
                    require(load(self.expand(anchor['outputs'][0])).get('anchors_verified') is True, 'Anchor receipt missing')
                    finish=next(s for s in steps if s['id']=='finish_check')
                    final=load(self.expand(finish['outputs'][0]))
                    require(final.get('policy')=='edit-finish-v1' and final.get('finish_pass') is True
                            and final.get('live_readback_verified') is True and final.get('repairable_issues_remaining')==[]
                            and final.get('project_id')==report['project_id'] and final.get('timeline_id')==report['timeline_id'],
                            'Finish gate incomplete; do not hand off intermediate edit')
                    from resolve_revision import read_live, fingerprint
                    require(fingerprint(read_live(final['project_id'],final['timeline_id']))==final.get('candidate_fingerprint'),
                            'Final timeline changed after finish check')
                    autonomous = report.get('content_evidence_pass') is True and final.get('autonomous_edit_pass') is True
                completion = 'offline-verified' if self.offline else 'autonomous-pass' if autonomous else 'needs-evidence'
                status = 'offline-verified' if self.offline else 'delivered' if self.builtin else 'machine-reviewed'
                self.state.update(status=status,
                                  completion_state=completion, autonomous_edit_pass=autonomous,
                                  human_review_status='pending', final_pass=autonomous)
                invocation['status']='passed'
            except BaseException as exc:
                status = failure_status(exc)
                invocation.update(status=status,error=type(exc).__name__+': '+str(exc))
                self.state['status']=status
                raise
            finally:
                invocation.update(end_epoch=time.time(),machine_wall_seconds=time.time()-started)
                self.save()
                obs.safe(obs.invocation_finished,self.run,self.state,invocation)
        return self.state

    def delivery_receipts(self):
        finish, rough, auxiliary = [load(self.run/name) for name in
                                    ('finish-report.json', 'rough-delivery.json', '03.receipt.json')]
        require(finish.get('actual_listening_pass') is not False and finish.get('completion_state') != 'needs-listening',
                '本版未经过真实音频听审（audio_capability=text_only / actual_listening_pass=false），'
                '禁止签发 final_pass=true；请改用 Antigravity、T3 Code 跨模型委派或正式多模态 API 完成真实听审')
        require(finish.get('editorial_qc_pass') is not False, 'P0 剪辑门禁未通过，禁止签发交付')
        if finish.get('policy') == 'edit-finish-v1' or (self.run / 'evidence' / 'join-review' / 'manifest.json').is_file():
            require(finish.get('editorial_qc_pass') is True, '缺少 P0 剪辑门禁通过回执（editorial_qc_pass=true）')
        require(rough.get('completion_state') == 'autonomous-pass' and finish.get('final_pass') is True
                and finish.get('live_readback_verified') is True
                and rough.get('candidate_fingerprint') and rough.get('timeline_id')
                and finish.get('candidate_fingerprint') == rough.get('candidate_fingerprint')
                and finish.get('timeline_id') == rough.get('timeline_id'),
                '二号缺少本版通过回执')
        scenes_path = self.run/'scenes.json'
        expected = [list(row) for row in auxiliary_scene_ranges(
            load(scenes_path), load(self.run/'edit.json'),
            protected_actions=load_protected_chanting_actions(self.run, mode='frozen'),
        )]
        from resolve_course import validate_protected_audio_plan
        validate_protected_audio_plan(self.run, load(self.run/'scenes.json'), load(self.run/'edit.json'),
                                      load_protected_chanting_actions(self.run, mode='frozen'))
        if auxiliary.get('status') == 'structural-pass':
            source = load(self.run/'01.sdk.json')
            require(expected and auxiliary.get('audio_policy') == AUX_AUDIO_POLICY
                    and auxiliary.get('source_ranges') == expected
                    and auxiliary.get('layout_policy') == 'packed-assets-v1'
                    and auxiliary.get('assets') == auxiliary_layout(expected)
                    and auxiliary.get('scene_sha256') == sha(scenes_path)
                    and auxiliary.get('parent_fingerprint') == source.get('fingerprint')
                    and auxiliary.get('project_id') == finish.get('project_id') == source.get('project_id')
                    and auxiliary.get('parent_timeline_id') == source.get('timeline_id')
                    and auxiliary.get('timeline_id') not in (None, source.get('timeline_id'), rough.get('timeline_id'))
                    and bool(auxiliary.get('fingerprint')), '三号回执与本版一号或工程不符')
        else:
            require(auxiliary.get('status') == 'no-audience-or-inserts' and not expected,
                    '三号未完成或缺少无需提取的依据')
        from resolve_revision import read_live
        actual=read_live(finish['project_id'],finish['timeline_id'])
        require(actual['fingerprint']==finish['candidate_fingerprint'], 'Final OTIO changed after finish check')
        if auxiliary.get('status')=='structural-pass':
            require(read_live(auxiliary['project_id'],auxiliary['timeline_id'])['fingerprint']==auxiliary['fingerprint'], '03 OTIO changed')
        return rough, auxiliary

    def advance(self, steps, files, sdk):
        done = set()
        pending = {s['id']: s for s in steps}
        jobs = {}
        failures = []
        ready = []

        def missing(step):
            return [self.expand(x) for x in step.get('review_inputs', []) if not Path(self.expand(x)).is_file()]

        while pending or jobs:
            ready = [s for s in pending.values() if set(s.get('needs', [])) <= done]
            for step in ready:
                if not missing(step):
                    pool = (sdk if step['kind']=='sdk' else self.scene_pool
                            if step.get('resource')=='scene-scan' and self.scene_pool is not None else files)
                    jobs[pool.submit(self.stage, step, time.monotonic())] = pending.pop(step['id'])
            if not jobs:
                require(ready or failures, 'Cyclic stage dependencies')
                break
            completed, _ = wait(jobs, return_when=FIRST_COMPLETED)
            for job in completed:
                step = jobs.pop(job)
                try:
                    job.result()
                except Exception as exc:
                    failures.append((step['id'], exc))
                else:
                    done.add(step['id'])
        requests = [self.request(s, outputs) for s in ready if (outputs := missing(s))]
        requests.extend(self.request(next(s for s in steps if s['id']==name), [], report=error.report)
                        for name, error in failures if isinstance(error, ReviewPending))
        if failures:
            if requests:
                self.state['requests'] = requests
            name, error = next(((n,e) for n,e in failures if failure_status(e)=='failed'),failures[0])
            self.state['blocking_stage'] = name
            if failure_status(error) != 'failed':
                raise error
            raise ValueError(f'{name}: {error}') from error
        return requests

    def request(self, step, outputs, *, report=None):
        evidence = [p for dep in step.get('needs', []) for p in self.state['stages'][dep]['outputs']]
        if self.builtin:
            if report:
                evidence.append(str(report))
                if step['id'] == 'picture_plan':
                    outputs = [str(self.run/'reviews/picture.json')]
                elif step['id'] == 'decisions':
                    outputs = [str(self.run/'reviews/decisions.json')]
            req=review_request(
                self.run, step['id'], outputs, evidence, report=report,
                course=self.course, no_interpretation=(self.config.get('interpretation') == 'absent'),
                python_executable=sys.executable,
            )
        else:
            req={'stage':step['id'], 'outputs_needed_from_agent':outputs, 'evidence':evidence}
        return obs.safe(obs.register_request,self.run,req,getattr(self,'trace_invocation_id',None),
                        'needs-evidence' if report else 'needs-agent') or req


def intake_courses(path):
    from argparse import Namespace
    from course_plan import initialize
    config = load(path)
    rows = config['clips']
    require(isinstance(rows, list) and rows, 'Intake needs at least one clip')
    identities = set()
    projects = {}
    jobs = []
    failures = []
    for index, row in enumerate(rows):
        row = {**{k: config[k] for k in ('video_category', 'video_subprofile', 'interpretation', 'category', 'subprofile') if k in config}, **row}
        row['video_category'] = row.get('video_category') or row.get('category')
        row['video_subprofile'] = row.get('video_subprofile') or row.get('subprofile')
        if row.get('needs_confirmation') and row.get('classification_confirmed') is not True:
            failures.append({'status': 'needs-evidence', 'clip': index+1,
                             'error': 'Intake classification conflicts require confirmation',
                             'conflicts': row.get('conflicts', [])})
            continue
        mode = row.get('interpretation', 'unknown')
        require(mode in ('absent','present','unknown'), 'Invalid interpretation classification')
        if 'course' in row:
            course = Path(row['course']).resolve()
            if not course.is_file():
                failures.append({'status':'failed', 'clip':index+1, 'error':f'Course manifest missing: {course}'})
                continue
            manifest = load(course)
            root, name, source, subtitle = map(str, (manifest['root'], manifest['content'],
                                                        manifest['source']['path'], manifest['srt']))
            project = manifest['project']
        else:
            from course_plan import course_location
            args = Namespace(**{**row, 'root':Path(config['root']), 'part':row.get('part'),
                                'video':Path(row['video']), 'srt':Path(row['srt'])})
            root, name, project, _ = course_location(args)
            source, subtitle = str(args.video.resolve()), str(args.srt.resolve())
            course = root/(name+'.course.json')
        identity = (str(root).casefold(), name.casefold())
        require(identity not in identities, f'Clip name collides with another intake item: {name}')
        require(projects.setdefault(project.casefold(), identity[0]) == identity[0],
                f'Resolve project name maps to more than one directory: {project}')
        identities.add(identity)
        jobs.append((course, mode, None if 'course' in row else args, source, subtitle, index, row))
    pairs = []
    for course, mode, args, source, subtitle, index, row in jobs:
        try:
            if course.exists():
                manifest = load(course)
                require(manifest['source']['path'] == source and manifest['srt'] == subtitle,
                        f'Existing course is bound to different inputs: {course}')
                if args:
                    require(manifest['date_reference'] == args.date_reference, f'Existing course date reference differs: {course}')
            else:
                lock = Path(tempfile.gettempdir()) / f"long-video-resolve-intake-{digest(str(course.parent))}.lock"
                with run_lock(lock, wait=True):
                    initialize(args, report=False)
            from content_contract import resolve_content_route
            resolve_content_route(load(course), video_category=config.get('video_category') or config.get('category'),
                                  video_subprofile=config.get('video_subprofile') or config.get('subprofile'),
                                  interpretation=config.get('interpretation'))
            resolve_content_route(load(course), video_category=row.get('video_category'),
                                  video_subprofile=row.get('video_subprofile'), interpretation=mode)
            manifest = load(course)
            if not manifest.get('content_route') and (row.get('video_category') or row.get('video_subprofile')):
                lock_course_content(course, category=row.get('video_category'),
                                    subprofile=row.get('video_subprofile'), interpretation=mode)
            pairs.append((course, mode, index))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            failures.append({'status':'failed', 'clip':index+1, 'error':str(exc)})
    return pairs, failures


def execute_courses(jobs):
    if not jobs:
        return []
    from scene_detection import worker_allocations,worker_budget
    capacity=min([worker_budget(),*[job.config.get('scene_process_budget',4) for job in jobs]])
    slots=SceneSlots(capacity)
    for job,workers in zip(jobs,worker_allocations(len(jobs),capacity)):
        job.scene_slots=slots;job.scene_workers=workers
    def execute(job, files, sdk):
        result = {'course':str(job.course), 'run':str(job.run), 'state':str(job.state_path)}
        try:
            state = job.execute(files, sdk)
            result.update(status=state['status'], completion_state=state.get('completion_state'))
            if state['status'] == 'delivered':
                result['delivery'], result['auxiliary'] = job.receipts
                result['human_review_prompt'] = {
                    'checkpoint': 'pre-subtitle-merge',
                    'must_notify_user': True,
                    'message': '粗剪已完成交付（01/02/03 轴及审片报告已就绪）。进入字幕合并前，请先主动提醒人工检查粗剪交付结果，并列出 6 大硬边界卡点清单待确认后再运行 batch_merge.py。',
                    'next_step': '先主动提示人工查看粗剪交付结果并确认 6 大卡点，再执行 batch_merge.py --checkpoints-confirmed',
                }
        except Exception as exc:
            status = failure_status(exc)
            state = getattr(job, 'state', {})
            result.update(status=status, error=str(exc))
            if isinstance(exc, ResolveWritePaused):
                result['retryable'] = exc.retryable
            stage = state.get('stages', {}).get('rough_delivery')
            invocations = state.get('invocations', [])
            if stage and invocations and stage.get('status') == 'passed':
                last = stage['attempts'][-1]
                if last.get('start_epoch',0) >= invocations[-1]['start_epoch']:
                    try:
                        result['delivery'] = load(job.run/'rough-delivery.json')
                    except (OSError, ValueError):
                        pass
        if state.get('requests'):
            result['requests'] = state['requests']
        if state.get('blocking_stage'):
            result['blocking_stage'] = state['blocking_stage']
            result['log'] = str(job.run/(state['blocking_stage']+'.log'))
        if result['status'] in ('needs-agent', 'needs-evidence', 'paused-resolve', 'failed'):
            result['owner']='agent'
            result['terminal']=False
            result['resume_argv'] = state.get('resume_argv') or job.continuation()
            result['next_action'] = {
                'needs-agent':'prepare-evidence', 'needs-evidence':'resolve-evidence',
                'paused-resolve':'reconcile-when-ready', 'failed':'diagnose-failed-stage',
            }[result['status']]
            result.update(_classify_runner_pause(
                result['status'],
                result.get('blocking_stage'),
                result.get('error'),
                result.get('requests'),
            ))
        result['observability_report']=str(job.run/'observability'/'performance.html') if (job.run/'observability'/'performance.html').is_file() else None
        return result

    with ThreadPoolExecutor(max_workers=2) as files, ThreadPoolExecutor(max_workers=1) as sdk, \
            ThreadPoolExecutor(max_workers=min(2,len(jobs),capacity)) as scans, \
            ThreadPoolExecutor(max_workers=min(4, len(jobs))) as courses:
        for job in jobs:job.scene_pool=scans
        return list(courses.map(lambda job: execute(job, files, sdk), jobs))


def lock_course_content(course, *, category=None, subprofile=None, interpretation=None):
    from content_contract import resolve_content_route
    with run_lock(Path(course).parent/'.content-route.lock', wait=True):
        manifest = load(course)
        route = resolve_content_route(manifest, video_category=category, video_subprofile=subprofile,
                                      interpretation=interpretation)
        for key, source in (('source_video_sha256', manifest['source']['path']), ('srt_sha256', manifest['srt'])):
            expected = manifest.get(key)
            require(isinstance(expected, str) and len(expected) == 64,
                    'Legacy project lacks same-source hash evidence; 补分类与来源指纹后续跑')
            if key == 'source_video_sha256':
                cache = course_temporary_path(manifest, '.long-video-headless-cache') / 'source-hashes'
                actual = source_hash_cached(Path(source), cache)['sha256']
            else:
                actual = sha(source)
            require(actual == expected, 'Content route source hash mismatch: ' + key)
        manifest.update({k: route[k] for k in ('video_category', 'video_subprofile', 'interpretation')}, content_route=route)
        atomic(course, manifest)
        return route


def _persist_runner_result(row):
    if not isinstance(row, dict) or not row.get('run'):
        return None
    try:
        run_p = Path(row['run'])
        if not run_p.is_dir():
            return None
        dest = run_p / 'observability' / 'last-runner-result.json'
        atomic(dest, row)
        return str(dest)
    except OSError:
        return None


def _compact_course_row(row, result_path=None):
    if not isinstance(row, dict) or not ({'run', 'course', 'state'} & row.keys()):
        return dict(row) if isinstance(row, dict) else row
    keep_keys = (
        'clip', 'course', 'run', 'state', 'status', 'completion_state',
        'blocking_stage', 'error', 'retryable', 'owner', 'terminal',
        'auto_continue', 'requires_user_input', 'recovery_guidance',
        'next_action', 'resume_argv', 'log', 'observability_report',
        'human_review_prompt',
    )
    out = {k: row[k] for k in keep_keys if k in row}
    rpath = result_path or row.get('result_path')
    if rpath is not None:
        out['result_path'] = rpath
    if 'requests' in row:
        slim_reqs = []
        for req in row.get('requests') or []:
            if not isinstance(req, dict):
                continue
            ra = req.get('review_adapter') or {}
            ro = req.get('observability') or {}
            slim = {'stage': req.get('stage')}
            if ro.get('request_id'):
                slim['request_id'] = ro['request_id']
            if ro.get('items_path'):
                slim['items_path'] = ro['items_path']
            if 'item_count' in ro:
                slim['item_count'] = ro['item_count']
            if ra.get('pending_report'):
                slim['pending_report'] = ra['pending_report']
            if ra.get('subscription_plan_argv'):
                slim['subscription_plan_argv'] = ra['subscription_plan_argv']
            if ra.get('api_batch_argv'):
                slim['api_batch_argv'] = ra['api_batch_argv']
            if ra.get('compiler_argv'):
                slim['compiler_argv'] = ra['compiler_argv']
            slim_reqs.append(slim)
        out['requests'] = slim_reqs
    return out


def main():
    from scheduler_prompt import rough_output
    received_at = time.time()
    p=argparse.ArgumentParser(description=__doc__)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument('--course', type=Path)
    source.add_argument('--intake', type=Path)
    p.add_argument('--config', type=Path);p.add_argument('--run', type=Path)
    p.add_argument('--interpretation', choices=('absent','present','unknown'), default='unknown')
    p.add_argument('--category', choices=('speech','qa','course'), default=None, help='Explicit video category override (speech/qa/course)')
    p.add_argument('--subprofile', default=None, help='Explicit video subprofile override (e.g. course.standard, qa.interpreted)')
    p.add_argument('--render-review-mp4', dest='render_review_mp4', action='store_true', default=None, help='Force rendering 02-review.mp4 preview')
    p.add_argument('--no-render-review-mp4', dest='render_review_mp4', action='store_false', help='Skip 02-review.mp4 preview (direct Resolve review)')
    p.add_argument('--received-at-epoch', type=float, help='Original task intake time, including evidence and prep')
    p.add_argument('--resume',action='store_true');p.add_argument('--offline',action='store_true')
    p.add_argument('--full', action='store_true', help='Print full JSON result to stdout instead of compact summary')
    p.add_argument('--compact', action='store_true', help='Compatibility alias for default compact stdout')
    a=p.parse_args()
    is_full = bool(a.full) and not bool(a.compact)
    try:
        received_at = received_at if a.received_at_epoch is None else a.received_at_epoch
        require(0 < received_at <= time.time(), 'Invalid intake timestamp')
        if a.config:
            require(a.course and a.run, 'Custom config needs --course and --run')
            supplied = load(a.config)
            require(a.offline or ('stages' not in supplied and not supplied.get('allow_custom_stages')),
                    'Production --config forbids custom stages; use environment/scheduling parameters only')
            if not a.offline:
                lock_course_content(a.course, category=a.category, subprofile=a.subprofile, interpretation=a.interpretation)
                from course_workflow import profile
                supplied = {**supplied, **profile(a.course, a.interpretation, environment=supplied,
                           video_category=a.category, video_subprofile=a.subprofile, render_review_mp4=a.render_review_mp4)}
            job = Runner(a.course, supplied, a.run, a.resume, a.offline,
                         received_at=received_at, config_path=a.config)
            if not job.builtin:
                state = job.execute()
                out_row = {'status':state['status'],'completion_state':state.get('completion_state'),
                           'state':str(a.run/'state.json')}
                rpath = _persist_runner_result({**out_row, 'run': str(job.run)})
                if rpath and not is_full:
                    out_row['result_path'] = rpath
                print(json.dumps(out_row, ensure_ascii=False, **({} if is_full else {'separators': (',', ':')})))
                return 0
            result, = execute_courses([job])
            rpath = _persist_runner_result(result)
            out_row = rough_output(result if is_full else _compact_course_row(result, rpath))
            print(json.dumps(out_row, ensure_ascii=False, **({} if is_full else {'separators': (',', ':')})))
            return 0 if result['status'] == 'offline-verified' else batch_status([result])[1]
        require(not a.offline, '--offline is only for explicit test configs; built-in mode is live')
        require(not (a.intake and a.run), 'A batch uses its own run directory per clip')
        from course_workflow import profile
        pairs, failures = intake_courses(a.intake) if a.intake else ([(a.course, a.interpretation, 0)], [])
        env_path = Path.home()/'.long-video-headless/environment.json'
        environment = load(env_path) if env_path.is_file() else None
        jobs = []
        for course, mode, _ in pairs:
            lock_course_content(course, category=a.category, subprofile=a.subprofile, interpretation=mode)
            manifest = load(course)
            run = a.run or course_run_directory(manifest)
            picture_repair = (run/'reviews/picture.json').is_file()
            jobs.append(Runner(course, profile(course, mode, len(pairs), environment, picture_repair=picture_repair,
                                               video_category=a.category, video_subprofile=a.subprofile,
                                               render_review_mp4=a.render_review_mp4), run, a.resume,
                               received_at=received_at))
        result = [{**row, 'clip':index+1} for (_, _, index), row in zip(pairs, execute_courses(jobs))]
        result = sorted(result + failures, key=lambda row: row['clip'])
        status, exit_code = batch_status(result)
        if is_full:
            for row in result:
                _persist_runner_result(row)
            print(json.dumps({'status':status, 'courses':[rough_output(row) for row in result]}, ensure_ascii=False))
        else:
            compact_courses = [rough_output(_compact_course_row(row, _persist_runner_result(row))) for row in result]
            print(json.dumps({'status':status, 'courses':compact_courses}, ensure_ascii=False, separators=(',', ':')))
        return exit_code
    except Exception as exc:
        print(json.dumps({'status':'failed','error':str(exc)},ensure_ascii=False),file=sys.stderr);return 1


if __name__=='__main__':sys.exit(main())
