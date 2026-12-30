#!/usr/bin/env python3
"""Consume a local handoff. Align actual return audio, assemble and restore approved slots."""
from argparse import ArgumentParser, Namespace
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import time
import wave
from tempfile import TemporaryDirectory

# The two working skills are co-located. Use their shared local frame and SDK helpers.
_shared=Path(__file__).resolve().parents[2]/'long-video-resolve'
if __name__ == '__main__':
    # A standalone sample also needs the host Skill's observability module.
    sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'scripts'))
sys.path.insert(0,str(_shared/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from course_plan import frame_cues, load, require, safe, sha
from course_runner import run_lock
from course_workflow import activate
from delivery_plan import adopt, bound_file, frame_ms, record
from fine_naming import compatible_process_titles, fine_process_title
from resolve_course import (all_items, box, captions_in, get_media, get_timeline,
                            media_rows, sdk_lock, verify_display)
from resolve_revision import collect, digest, fingerprint, read_live
from scene_detection import identity, resolve as reviewed_scenes, scan as scan_video
from subtitles import accept_alignment, parse, partition, serialize
from fine_subtitle_display import POLICY as DISPLAY_POLICY, prepare_display, publish_sentences
from fine_sentence_alignment import adapter_config, sentence_input
from fine_work_media import internal_media


def read_handoff(path, *, require_canonical_path=True):
    handoff=load(path)
    require(handoff['schema'] in (1,2) and handoff['status']=='ready' and
            handoff['handoff_id']==digest({k:v for k,v in handoff.items() if k!='handoff_id'}),
            '交接未就绪或完整性校验失败')
    course=load(bound_file(handoff['course']))
    binding=handoff['binding']
    shared=load(bound_file(handoff['shared_plan']))
    snapshot=load(bound_file(handoff['anchors']))
    require(course['project']==binding['project'] and course['content']==binding['content']
            and snapshot['timeline_id']==binding['timeline_id'] and snapshot['project_id']==binding['project_id']
            and snapshot['fingerprint']==fingerprint(snapshot) and shared['binding']==binding,
            '交接、粗剪或锚点身份不一致')
    validate_padding_handoff(handoff,shared,snapshot,course)
    segments = handoff['segments']
    require(segments and [(r['ordinal'],r['frames']) for r in segments]==
            [(r['ordinal'],r['frames']) for r in shared['segments']]
            and len({r['task_id'] for r in segments})==len(segments),'回片有漏段、串段或重复任务')
    aux = handoff['axis03']
    require(aux['status'] in ('structural-pass','no-audience-or-inserts')
            and (not (handoff['inserts'] or handoff['audience']) or aux.get('project_id')==binding['project_id']),
            '交接缺少对应三号轴身份')
    directory = Path(course['root'])/'临时'/course['content']/'fine-edit'/safe(handoff['language'])
    if 'intake_revision' in handoff:
        revision = handoff['intake_revision']
        require(isinstance(revision,str) and re.fullmatch(r'[0-9a-f]{64}',revision),
                '交接缺少有效的换底板版本')
        directory = directory/'handoffs'/revision[:24]
    if require_canonical_path:
        def normal(candidate):
            value=str(candidate.resolve())
            if value.startswith('\\\\?\\UNC\\'):
                value='\\\\'+value[8:]
            elif value.startswith('\\\\?\\'):
                value=value[4:]
            return Path(value)
        require(normal(path)==normal(directory/'handoff.json'), '交接清单不在约定的课程语种目录')
    return handoff, course


def validate_padding_handoff(handoff, shared, snapshot, course):
    """Keep original 02 anchors and verify the common derived-frame map read-only."""
    reference=shared.get('padding_plan')
    require(reference==handoff.get('padding_plan'),'该语种共同补黑计划引用与共用底板不一致')
    if reference is None:
        require(not any('original_axis02' in row for row in handoff['inserts']),
                '中插含派生帧位却缺少共同补黑计划')
        return
    require(isinstance(reference,dict) and {'path','sha256'}<=set(reference),
            '共同补黑计划缺少同版文件引用，暂停该语种交接')
    from shared_padding import validate_plan,map_frame
    padding=validate_plan(load(bound_file(reference)),handoff['binding'])
    fps=Fraction(padding['rate'])
    require(Fraction(shared['rate'])==fps==Fraction(course['source']['rate'])
            and shared['source_frames']==padding['source_frames']==snapshot['end']-snapshot.get('start',0)
            and shared['frames']==padding['frames'],'共同补黑原二号或派生总帧、帧率不符')
    segments=shared['segments']
    require(segments and segments[0]['frames'][0]==0 and segments[-1]['frames'][1]==padding['frames']
            and all(a['frames'][1]==b['frames'][0] for a,b in zip(segments,segments[1:]))
            and all(0<=s['frames'][0]<s['frames'][1]<=padding['frames'] for s in segments),
            '共同补黑分段未完整覆盖派生底板')
    by_ordinal={s['ordinal']:s for s in segments}
    for item in handoff['inserts']:
        original=item.get('original_axis02')
        require(isinstance(original,dict) and set(original)=={'before','after'},
                '共同补黑中插缺少原二号成对锚点')
        try:
            left,right=original['before']['frame'],original['after']['frame']
            require(type(left) is int and type(right) is int and 0<=left<right<=padding['source_frames']
                    and left in padding['anchors'] and right in padding['anchors']
                    and str(left) in snapshot['markers'] and str(right) in snapshot['markers'],
                    '中插原二号锚点未对应原帧位或来源快照')
            a,b=map_frame(padding,left),map_frame(padding,right,side='before')
            require(item['before']=={**original['before'],'frame':a}
                    and item['after']=={**original['after'],'frame':b}
                    and ('axis02_frames' not in item or item['axis02_frames']==[a,b]),
                    '中插原二号／派生帧位或句子身份对应不符')
            segment=by_ordinal[item['ordinal']]
            require(segment['frames'][0]<=a<b<=segment['frames'][1]
                    and item['bottom_plate_offset_ms']==round(Fraction((a-segment['frames'][0])*1000)/fps),
                    '中插派生段号或段内偏移不符')
        except (KeyError,TypeError) as exc:
            raise ValueError('共同补黑中插锚点或分段字段缺失，暂停该语种交接') from exc


def run_alignment_tool(command, log_path, label, timeout, *, cwd=None):
    # Tool streams stay on disk, including output from adapters that emit media.
    with log_path.open('ab') as log:
        try:
            subprocess.run(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                           check=True, timeout=timeout, cwd=cwd)
        except subprocess.CalledProcessError as exc:
            raise ValueError(f'{label}失败（退出码 {exc.returncode}），本机日志 {log_path}') from None
        except subprocess.TimeoutExpired:
            raise ValueError(f'{label}超时，本机日志 {log_path}') from None
        except OSError:
            raise ValueError(f'{label}无法启动，本机日志 {log_path}') from None


class AlignmentSoftReview(Exception):
    """Raised when local alignment produced valid aligned SRT(s) but flagged specific cues/checkpoints for review."""
    def __init__(self, items):
        self.items = items
        super().__init__(f'声学对齐已完成并保留候选结果，{len(items)} 段存在局部待复核条目')


def _parse_flagged_cues(log_text, report):
    flagged = []
    if isinstance(report, dict):
        for key in ('review_cues', 'flagged_cues', 'recommended_review_cues', 'low_confidence_cues'):
            val = report.get(key)
            if isinstance(val, list):
                flagged.extend(str(x) for x in val)
        checkpoints = report.get('checkpoints')
        if isinstance(checkpoints, dict):
            for name, sample in checkpoints.items():
                if isinstance(sample, dict) and sample.get('matched') is not True and sample.get('cue_id') is not None:
                    flagged.append(str(sample['cue_id']))
    for m in re.finditer(r'Review recommended for \d+ cues[^:]*:\s*\[([^\]]+)\]', log_text or ''):
        for tok in m.group(1).split(','):
            tok = tok.strip().strip("'\"")
            if tok:
                flagged.append(tok)
    return list(dict.fromkeys(flagged))


def _extract_soft_review_paths(log_text, default_aligned, default_report):
    aligned_path = default_aligned if default_aligned.is_file() and default_aligned.stat().st_size > 0 else None
    report_path = default_report if default_report.is_file() and default_report.stat().st_size > 0 else None
    soft_status = False
    for line in reversed((log_text or '').splitlines()):
        s = line.strip()
        if s.startswith('{') and s.endswith('}'):
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get('status') in ('needs-acoustic-review', 'needs-review'):
                soft_status = True
                if aligned_path is None and obj.get('raw_aligned'):
                    p = Path(obj['raw_aligned'])
                    if p.is_file() and p.stat().st_size > 0:
                        aligned_path = p
                if report_path is None and obj.get('report'):
                    p = Path(obj['report'])
                    if p.is_file() and p.stat().st_size > 0:
                        report_path = p
                break
    return soft_status, aligned_path, report_path


def _verified_checkpoints(samples, aligned_cues):
    expected_ids = [aligned_cues[i].id for i in (0, len(aligned_cues) // 2, -1)]
    return (isinstance(samples, dict) and set(samples) == {'head', 'middle', 'tail'}
            and all(isinstance(s, dict) and s.get('matched') is True
                    and isinstance(s.get('evidence'), str) and s['evidence'].strip() for s in samples.values())
            and [samples[k].get('cue_id') for k in ('head', 'middle', 'tail')] == expected_ids)


def _apply_alignment_review(pending_record, aligned_cues, review_data, handoff_id):
    if not isinstance(review_data, dict) or review_data.get('handoff_id') != handoff_id:
        return None
    segs = review_data.get('segments')
    if not isinstance(segs, dict):
        return None
    entry = segs.get(str(pending_record['ordinal']))
    if not isinstance(entry, dict):
        return None
    if (entry.get('candidate_sha256') != pending_record['candidate_aligned']['sha256']
            or entry.get('audio_sha256') != pending_record['audio_sha256']
            or entry.get('target_sha256') != pending_record['target_sha256']):
        return None
    samples = entry.get('checkpoints')
    if not _verified_checkpoints(samples, aligned_cues):
        return None
    flagged = pending_record.get('flagged_cues', [])
    if flagged:
        cue_reviews = entry.get('flagged_cue_reviews')
        if not isinstance(cue_reviews, dict):
            return None
        for cid in flagged:
            row = cue_reviews.get(str(cid))
            if not isinstance(row, dict) or not str(row.get('evidence', '')).strip():
                return None
    return samples


def align(root, handoff, config_path, *, sentence_review=None, tool_runner=run_alignment_tool, review_path=None, workers=1):
    from concurrent.futures import ThreadPoolExecutor
    config=load(config_path)
    argv=config['argv']
    require(config['language_code'].casefold()==handoff['language_code'].casefold()
            and config['method']=='acoustic' and config['version'] and isinstance(argv,list) and argv
            and Path(argv[0]).is_absolute() and all(isinstance(v,str) for v in argv)
            and all(any(token in arg for arg in argv) for token in ('{audio}','{target}','{aligned}','{report}')),
            '需要登记本语种已验证的声学对齐工具及其输出')
    executable = record(Path(argv[0]))
    parent=root
    checks={}
    if sentence_review is not None:
        edition=sha(sentence_review)
        verified=load(sentence_review)
        require(verified.get('handoff_id')==handoff['handoff_id'] and
                isinstance(verified.get('segments'),dict) and set(verified['segments'])==
                {str(s['ordinal']) for s in handoff['segments']}, '逐句依据必须绑定本轮全部回片段')
        root=parent/'sentence-align'/edition
        active=parent/'sentence-adoption.json'
        if active.exists():
            require(load(active).get('review_sha256')==edition,'已有采用版，不能自动变更')
        else:
            require(not (parent/'process.json').exists(),'已有过程轴，不能直接替换既有字幕或改动中插对应')
        # Validate text and provenance for every segment before any acoustic work.
        for segment in handoff['segments']:
            n=segment['ordinal']
            checks[n]=sentence_input(bound_file(segment['srt']).read_bytes(),segment,verified['segments'][str(n)])
    review_data = load(review_path) if review_path and Path(review_path).is_file() else None

    def align_segment(segment):
        n=segment['ordinal']
        directory=root/'align'/f'{n:02d}'
        directory.mkdir(parents=True,exist_ok=True)
        receipt_path=directory/'alignment.json'
        pending_path=directory/'pending-acoustic-review.json'
        basis={'handoff_id':handoff['handoff_id'],'ordinal':n,'video':segment['video'],'srt':segment['srt'],
               'video_identity':identity(Path(segment['video']['path'])),
               'aligner':executable,'configuration_sha256':sha(config_path)}
        if sentence_review is not None:
            basis['sentence_review_sha256']=edition
        if receipt_path.is_file():
            saved=load(receipt_path)
            require(saved['basis']==basis,'更换对齐输入须建立新版本')
            bound_file(saved['aligned'])
            return ('done', saved)
        video=bound_file(segment['video'])
        original=bound_file(segment['srt']).read_bytes()
        counts=segment['target_line_counts']
        if n in checks:
            original,counts,source_map,_=checks[n]
        cues=parse(original).cues
        layout={'mode':'bilingual','target_line_counts':counts}
        target_data=serialize([replace(c,lines=partition(c,layout)[0]) for c in cues])
        duration=Fraction(segment['video_frames'],Fraction(segment['video_rate']))

        # Reuse persisted soft-review candidate if already computed for this exact basis.
        if pending_path.is_file():
            pending_rec = load(pending_path)
            if pending_rec.get('basis') == basis:
                cand_file = Path(pending_rec['candidate_aligned']['path'])
                if cand_file.is_file() and sha(cand_file) == pending_rec['candidate_aligned']['sha256']:
                    aligned_bytes = cand_file.read_bytes()
                    aligned_cues = parse(aligned_bytes).cues
                    approved_samples = _apply_alignment_review(pending_rec, aligned_cues, review_data, handoff['handoff_id'])
                    if approved_samples is not None:
                        evidence = {
                            'method': 'acoustic',
                            'language_code': handoff['language_code'],
                            'audio_sha256': pending_rec['audio_sha256'],
                            'target_sha256': pending_rec['target_sha256'],
                            'audio_duration_ms': pending_rec['audio_duration_ms'],
                            'checkpoints': {name: {k: sample[k] for k in ('cue_id', 'matched', 'evidence')}
                                            for name, sample in approved_samples.items()},
                        }
                        if pending_rec.get('output_timing') == 'raw-acoustic':
                            evidence.update(output_timing='raw-acoustic', display_policy_applied=False,
                                            report=pending_rec['persisted_report'],
                                            raw_timing_provenance=pending_rec['raw_timing_provenance'])
                        adopted = serialize([replace(c, start=t.start, end=t.end) for c, t in zip(cues, aligned_cues, strict=True)])
                        output = directory / 'acoustic-raw.srt'
                        adopt(output, adopted)
                        saved = {'basis': basis, 'aligned': record(output), 'evidence': evidence}
                        if n in checks:
                            saved['source_ids_by_sentence'] = source_map
                        adopt(receipt_path, saved)
                        return ('done', saved)
                    return ('pending', {
                        'id': f'align-seg-{n:02d}',
                        'ordinal': n,
                        'flagged_cues': pending_rec.get('flagged_cues', []),
                        'candidate_aligned': pending_rec['candidate_aligned'],
                        'persisted_report': pending_rec.get('persisted_report'),
                        'audio_sha256': pending_rec['audio_sha256'],
                        'target_sha256': pending_rec['target_sha256'],
                        'pending_record': record(pending_path),
                        'reason': pending_rec.get('reason', '局部声学复核'),
                    })

        with TemporaryDirectory(dir=directory) as tmp:
            paths={key:Path(tmp)/name for key,name in [('audio','return.wav'),('target','target.srt'),
                                                        ('aligned','aligned.srt'),('report','evidence.json')]}
            paths['target'].write_bytes(target_data)
            log_path=directory/'aligner.log'
            log_offset = log_path.stat().st_size if log_path.is_file() else 0
            try:
                from fine_runtime import resolve_media_binary
                ffmpeg_bin = resolve_media_binary('ffmpeg')
            except Exception:
                ffmpeg_bin = 'ffmpeg'
            tool_runner([ffmpeg_bin,'-nostdin','-v','error','-i',str(video),'-map','0:a:0','-vn',
                                '-ac','1','-ar','16000','-c:a','pcm_s16le',str(paths['audio'])],
                               log_path,f'第 {n} 段提取回片音频',max(60,math.ceil(duration)*2))
            vars={f'{{{key}}}':str(value) for key,value in paths.items()}
            vars['{language_code}']=handoff['language_code']
            command=[re.sub(r'\{[^}]+\}',lambda m:vars[m[0]],s) for s in argv]
            tool_error = None
            try:
                tool_runner(command,log_path,f'第 {n} 段本地声学对齐',
                                   config.get('timeout',max(120,math.ceil(duration)*4)),cwd=tmp)
            except ValueError as exc:
                tool_error = exc
            log_tail = ''
            if log_path.is_file():
                with log_path.open('rb') as fp:
                    fp.seek(log_offset)
                    log_tail = fp.read().decode('utf-8', errors='replace')
            with wave.open(str(paths['audio']),'rb') as pcm:
                audio_duration_ms=pcm.getnframes()*1000//pcm.getframerate()
            audio_digest = sha(paths['audio'])
            target_digest = sha(paths['target'])

            soft_status, aligned_file, report_file = _extract_soft_review_paths(log_tail, paths['aligned'], paths['report'])
            if tool_error is not None and aligned_file is None:
                raise tool_error

            aligned = aligned_file.read_bytes()
            accept_alignment(target_data,aligned,min(audio_duration_ms,math.floor(duration*1000)))
            report = None
            if report_file is not None:
                try:
                    report = load(report_file)
                except (OSError, ValueError):
                    if tool_error is None:
                        raise ValueError(f'第 {n} 段声学对齐报告无法读取，本机日志 {log_path}') from None
            elif tool_error is None:
                raise ValueError(f'第 {n} 段声学对齐报告无法读取，本机日志 {log_path}')

            persisted_report = None
            raw_provenance = None
            if report is not None and report_file is not None:
                if config.get('output_timing')=='raw-acoustic' and tool_error is None:
                    from fine_alignment_sample import validate_raw_contract
                    validate_raw_contract(config,report,aligned)
                persisted_report_path = directory/f'acoustic-evidence-{sha(report_file)[:16]}.json'
                adopt(persisted_report_path, report)
                persisted_report = record(persisted_report_path)
                raw_provenance = report.get('raw_timing_provenance')

            aligned_cues=parse(aligned).cues
            samples=report.get('checkpoints') if isinstance(report,dict) else None
            report_bound = (isinstance(report, dict)
                            and report.get('method')=='acoustic'
                            and report.get('language_code')==handoff['language_code']
                            and report.get('audio_sha256')==audio_digest
                            and report.get('target_sha256')==target_digest)
            strict_ok = (tool_error is None and not soft_status and report_bound
                         and _verified_checkpoints(samples, aligned_cues))

            if not strict_ok:
                # Persist the valid aligned SRT so CTC work is never discarded on soft review.
                cand_path = directory / f'raw-candidate-{sha(aligned_file)[:16]}.srt'
                adopt(cand_path, aligned)
                flagged_cues = _parse_flagged_cues(log_tail, report)
                pending_rec = {
                    'basis': basis,
                    'ordinal': n,
                    'audio_sha256': audio_digest,
                    'target_sha256': target_digest,
                    'audio_duration_ms': audio_duration_ms,
                    'candidate_aligned': record(cand_path),
                    'persisted_report': persisted_report,
                    'output_timing': config.get('output_timing'),
                    'raw_timing_provenance': raw_provenance,
                    'flagged_cues': flagged_cues,
                    'reason': str(tool_error) if tool_error is not None else '缺少绑定当前回片的首、中、尾实际声学核对',
                }
                adopt(pending_path, pending_rec)
                approved_samples = _apply_alignment_review(pending_rec, aligned_cues, review_data, handoff['handoff_id'])
                if approved_samples is None:
                    return ('pending', {
                        'id': f'align-seg-{n:02d}',
                        'ordinal': n,
                        'flagged_cues': flagged_cues,
                        'candidate_aligned': pending_rec['candidate_aligned'],
                        'persisted_report': persisted_report,
                        'audio_sha256': audio_digest,
                        'target_sha256': target_digest,
                        'pending_record': record(pending_path),
                        'reason': pending_rec['reason'],
                    })
                samples = approved_samples
            elif config.get('output_timing')=='raw-acoustic':
                adopt(directory/f'raw-candidate-{sha(aligned_file)[:16]}.srt',aligned)

            # Keep only the verified report fields in the adoption receipt.
            evidence={'method':'acoustic','language_code':handoff['language_code'],
                      'audio_sha256':audio_digest,'target_sha256':target_digest,
                      'audio_duration_ms':audio_duration_ms}
            if config.get('output_timing')=='raw-acoustic':
                evidence.update(output_timing='raw-acoustic',display_policy_applied=False,
                                report=persisted_report,raw_timing_provenance=raw_provenance)
            evidence['checkpoints']={name:{key:sample[key] for key in ('cue_id','matched','evidence')}
                                     for name,sample in samples.items()}
            adopted=serialize([replace(c,start=t.start,end=t.end) for c,t in zip(cues,aligned_cues,strict=True)])
        output=directory/'acoustic-raw.srt'
        adopt(output,adopted)
        saved={'basis':basis,'aligned':record(output),'evidence':evidence}
        if n in checks:
            saved['source_ids_by_sentence']=source_map
        adopt(receipt_path,saved)
        return ('done', saved)

    segments = list(handoff['segments'])
    effective_workers = max(1, min(int(workers or 1), len(segments)))
    if effective_workers > 1:
        with ThreadPoolExecutor(max_workers=effective_workers) as pool:
            outcomes = list(pool.map(align_segment, segments))
    else:
        outcomes = [align_segment(seg) for seg in segments]

    results = [payload for status, payload in outcomes if status == 'done']
    pending_items = [payload for status, payload in outcomes if status == 'pending']
    if pending_items:
        raise AlignmentSoftReview(pending_items)
    path=root/'alignment.json'
    adopt(path,{'handoff_id':handoff['handoff_id'],'segments':results})
    return path


def adopted_subtitle_dir(root,handoff):
    pointer=root/'sentence-adoption.json'
    if not pointer.is_file():
        return root
    active=load(pointer)
    require(active.get('handoff_id')==handoff['handoff_id'],'逐句采用版串任务')
    review=bound_file(active['review'])
    require(active['review_sha256']==sha(review),'逐句证明版本变更')
    alignment=bound_file(active['alignment'])
    require(alignment==root/'sentence-align'/active['review_sha256']/'alignment.json','逐句采用轴路径不符')
    return alignment.parent


def process_title(course, language):
    return fine_process_title(course, language)


def scan_returns(root, handoff, *, workers=2, observer=None):
    reports = []
    for segment in handoff['segments']:
        started = time.monotonic()
        directory = root / 'scenes' / f"{segment['ordinal']:02d}"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / 'scan.json'
        receipt = directory / 'scan-receipt.json'
        video = bound_file(segment['video'])
        basis = {'handoff_id': handoff['handoff_id'], 'video': segment['video'], 'identity': identity(video)}
        cached = receipt.is_file()
        if cached:
            old = load(receipt)
            old_basis = old['basis']
            require(old_basis['handoff_id'] == basis['handoff_id']
                    and old_basis['identity'] == basis['identity']
                    and old_basis['video']['sha256'] == basis['video']['sha256']
                    and Path(old_basis['video']['path']).samefile(video)
                    and bound_file(old['scan']).samefile(path), '回片扫描版本变化')
        else:
            scan_video(Namespace(video=video, report=path, workers=workers, block_seconds=600,
                                 checkpoint_dir=directory/'blocks', replace_report=True,
                                 timings=directory/'scene-timings.json'))
            require(load(path)['source']['identity'] == basis['identity'], '场检期间回片变化')
            adopt(receipt, {'basis': basis, 'scan': record(path)})
        if observer:
            observer(segment['ordinal'], cached, time.monotonic() - started)
        reports.append(str(path))
    return reports


def placements(root, handoff, course, *, subtitle_selection=None):
    fps=Fraction(load(bound_file(handoff['shared_plan']))['rate'])
    if subtitle_selection is None:
        subtitle_dir=adopted_subtitle_dir(root,handoff)
        adopted=load(subtitle_dir/'alignment.json')
        display=load(prepare_display(subtitle_dir,handoff))
        selected=zip(adopted['segments'],display['segments'],strict=True)
    else:
        selected=((None, row) for row in subtitle_selection['segments'])
    start=0
    rows, captions = [], []
    for segment, (aligned, shown) in zip(handoff['segments'],selected,strict=True):
        if aligned is not None:
            require(aligned['basis']['ordinal']==segment['ordinal'] and aligned['basis']['video']==segment['video']
                    and aligned['basis']['srt']==segment['srt'],'对齐回执串段')
        require(Fraction(segment['video_rate'])==fps,'回片帧率与工程不一致，需先核定实际帧映射')
        duration=segment['video_frames']
        directory=root/'scenes'/f"{segment['ordinal']:02d}"
        scan=load(directory/'scan-receipt.json')
        basis = scan['basis']
        video = bound_file(segment['video'])
        require(basis['handoff_id'] == handoff['handoff_id']
                and basis['video']['sha256'] == segment['video']['sha256']
                and Path(basis['video']['path']).samefile(video)
                and basis['identity'] == identity(video), '过程轴采用了其他回片的场景结果')
        review=directory/'review.json'
        source,cuts=reviewed_scenes(bound_file(scan['scan']),review if review.is_file() else None)
        require(source['frames']==duration and Fraction(source['rate'])==fps
                and Path(source['path']).samefile(video), '场景原帧映射不能用于该回片')
        cues=parse(bound_file(shown['display']).read_bytes()).cues
        caption_ids={}
        for a,b,cue in frame_cues(cues,fps,duration):
            identifier=str(len(captions)+1)
            captions.append(replace(cue,id=identifier,start=frame_ms(a+start,fps),end=frame_ms(b+start,fps)))
            caption_ids[cue.id]=identifier
        rows.append({'ordinal':segment['ordinal'],'range':[start,start+duration],'media':segment['video'],'cuts':cuts,
                     'caption_ids':caption_ids,'display':shown['display'],'acoustic':shown.get('acoustic'),
                     'display_policy':display['policy'] if aligned is not None else subtitle_selection['policy']})
        start+=duration
    return fps, rows, captions, start


def append_media(pool, media, ranges_to_append, kind, track):
    clips=pool.AppendToTimeline([{'mediaPoolItem':media,'startFrame':a,'endFrame':b,'recordFrame':start,
                                  'mediaType':kind,'trackIndex':track} for a,b,start in ranges_to_append])
    require(clips and len(clips)==len(ranges_to_append),'无法写入已绑定媒体范围')
    return clips


def check_process(timeline, course, expected, fps, captions, end):
    verify_display(timeline,course)
    require(timeline.GetStartFrame()==0 and timeline.GetEndFrame()==end,'过程轴实际范围不符')
    require(media_rows(timeline,'video')==sorted(expected['video']) and
            media_rows(timeline,'audio')==sorted(expected['audio']),'过程轴视频或音频引入不符')
    actual=sorted((round(c.GetStart()),round(c.GetEnd()),c.GetName().replace('\u2028','\n'))
                  for _,c in all_items(timeline,'subtitle'))
    require(actual==[(a,b,'\n'.join(c.lines)) for a,b,c in frame_cues(captions,fps,end)],'过程轴字幕回读不符')
    require(not timeline.GetIsTrackEnabled('video',2) and not timeline.GetIsTrackEnabled('audio',2)
            and not timeline.GetIsTrackEnabled('video',3),
            '对照声画轨未静音/隐藏')


def bound_process_timeline(project, receipt, handoff, names):
    require(receipt.get('handoff_id')==handoff['handoff_id']
            and receipt.get('project_id')==handoff['binding']['project_id']==project.GetUniqueId()
            and receipt.get('timeline_id'),'已有过程轴交接、工程或 ID 不符，不重建')
    matches=[]
    for i in range(1,project.GetTimelineCount()+1):
        candidate=project.GetTimelineByIndex(i)
        if candidate and candidate.GetUniqueId()==receipt['timeline_id']:
            matches.append(candidate)
    require(len(matches)==1 and matches[0].GetName() in names,
            '绑定的过程轴缺失或名称超出兼容范围；不改名、不重建')
    return matches[0]


def process_caption(root, data):
    """Resolve must import a new path for new bytes; old subtitle files remain intact."""
    path=root/'subtitle-cache'/f'process-{sha256(data).hexdigest()}.srt'
    adopt(path,data)
    return path


def refresh_process_display(root, handoff, course, manager, project, current, previous):
    """Refresh subtitle tails only on the unchanged adopted process, never rebuild it."""
    from copy import deepcopy
    from course_workflow import write
    from fine_work_media import DEPENDENCIES_BIN
    from timeline_delta import apply as apply_delta, plan as delta_plan
    fps,rows,captions,end=placements(root,handoff,course)
    subtitle=process_caption(root,serialize(captions))
    display_sources=[{'ordinal':r['ordinal'],'display':r['display'],'acoustic':r['acoustic']} for r in rows]
    if (previous.get('display_policy')==DISPLAY_POLICY and previous.get('display_sources')==display_sources
            and previous['adopted_srt']['sha256']==sha(subtitle)):
        bound_file(previous['adopted_srt'])
        return root/'process.json'
    def core(row):
        return {key:row[key] for key in ('ordinal','range','media','cuts','caption_ids')}
    binding={'handoff_id':handoff['handoff_id'],'previous_process':digest(previous),
             'subtitle':record(subtitle),'display_policy':DISPLAY_POLICY,'display_sources':display_sources}
    old=parse(bound_file(previous['adopted_srt']).read_bytes()).cues
    require([(c.id,c.start,c.lines) for c in old]==[(c.id,c.start,c.lines) for c in captions]
            and all(a.end<=b.end for a,b in zip(old,captions,strict=True)),
            '显示更新只能从同版声学稿延长字幕尾端，不改变正文、开口或已采用映射')
    cache=root/'subtitle-cache'
    plan_path=cache/f'display-update-{digest(binding)}.json'
    if plan_path.is_file():
        saved=load(plan_path)
        require(saved['binding']==binding,'显示字幕续跑计划与采用来源不符')
        change=saved['change'];before=change['before']
    else:
        before=collect(project,current)
        if (before['fingerprint']!=previous['fingerprint'] or end!=previous['main_frames']
                or str(fps)!=str(Fraction(previous['rate']))
                or [core(r) for r in rows]!=[core(r) for r in previous['placements']]):
            return {'status':'pending-display-mapping','timeline_id':previous['timeline_id'],
                    'previous_fingerprint':previous['fingerprint'],'current_fingerprint':before['fingerprint'],
                    'previous_srt':previous['adopted_srt'],'requested_srt':record(subtitle),
                    'resume_stage':'assemble','reason':'过程轴或分段映射已有后续修改；需用当前精剪阶段映射核准字幕尾端，保留现场，不重建整轴或重跑声学'}
        physical=frame_cues(captions,fps,end)
        actual=before['tracks']['subtitle']
        expected_old=frame_cues(old,fps,end)
        require(len(actual)==len(expected_old) and all(
            (r['start'],r['end'],r['track'],' '.join(r['name'].split()))==
            (a,b,1,' '.join(' '.join(c.lines).split())) for r,(a,b,c) in zip(actual,expected_old,strict=True)),
            '现有轴实际字幕未对应旧采用版，不能直接替换')
        after=deepcopy(before)
        after['tracks']['subtitle']=[{**row,'end':b} for row,(a,b,c) in zip(actual,physical,strict=True)]
        after['fingerprint']=fingerprint(after)
        change=delta_plan(before,after)
        require(all(o.get('kind')=='subtitle' if o['op']!='delete' else
                    all(r['kind']=='subtitle' for r in o['items']) for o in change['operations']),
                '字幕显示更新不得写音画或标记')
        adopt(plan_path,{'binding':binding,'change':change})
    require(before['fingerprint']==previous['fingerprint'] and before['timeline_id']==previous['timeline_id'],
            '显示更新未绑定原采用过程轴')
    after=change['after']
    require(all(after['tracks'][kind]==before['tracks'][kind] for kind in ('video','audio'))
            and after['markers']==before['markers'] and after['end']==before['end']
            and [(r['start'],r['end'],r['track'],' '.join(r['name'].split())) for r in after['tracks']['subtitle']]==
                [(a,b,1,' '.join(' '.join(c.lines).split())) for a,b,c in frame_cues(captions,fps,end)],
            '显示更新缓存未对应本版字幕或触及音画和锚点')
    if change['operations']:
        pool=project.GetMediaPool()
        folder=box(pool,box(pool,box(pool,pool.GetRootFolder(),course['course']),'口型翻译'),handoff['language'])
        folder=box(pool,folder,DEPENDENCIES_BIN)
        observed=apply_delta(change,current,project,folder,plan_path.with_suffix('.progress.json'),cache)
        require(manager.SaveProject(),'字幕显示更新保存失败')
    else:
        observed=before
    updated={**previous,'fingerprint':observed['fingerprint'],'adopted_srt':record(subtitle),
             'placements':[{**r,'path':str(bound_file(r['media']))} for r in rows],
             'display_policy':DISPLAY_POLICY,'display_sources':display_sources,'display_update':record(plan_path)}
    # process.json is the machine current pointer; preserve both immutable receipts first.
    for receipt in (previous,updated):
        adopt(root/'process-receipts'/f'{digest(receipt)}.json',receipt)
    write(root/'process.json',updated)
    return root/'process.json'


def assemble(root,handoff,course):
    from fine_source_reference import checked, comparison_clips
    reference_path=root/'source-reference.json'
    require(reference_path.is_file(),'组装前须建立同版原画/原声与回片内容对应；不能复制回片自身作对照')
    reference=checked(reference_path,handoff,course)
    title=process_title(course,handoff['language'])
    path=root/'process.json'
    binding=handoff['binding']
    with sdk_lock(wait=True):
        manager,project=activate(course)
        require(project.GetUniqueId()==binding['project_id'],'过程轴工程身份与交接不符')
        names=compatible_process_titles(course,handoff['language'])
        if path.is_file():
            previous=load(path)
            require(previous.get('source_reference')==record(reference_path),'已有过程轴缺同版原画对照记录；先核对并补录，不重建或覆盖正式轴')
            current=bound_process_timeline(project,previous,handoff,names)
            return refresh_process_display(root,handoff,course,manager,project,current,previous)
        current=get_timeline(project,title)
        if not current:
            legacy_names=names-{title}
            require(not any(get_timeline(project,name+suffix) for name in sorted(legacy_names)
                            for suffix in ('','（组装中）')),
                    '存在未绑定的旧名过程轴，先核对其 ID 和交接范围，不另建')
        fps, rows, captions, end=placements(root,handoff,course)
        expected={'video':[],'audio':[]}
        output_end=end
        for item in rows:
            item['path']=str(bound_file(item['media']))
            a,b=item['range']
            parts=[0,*item['cuts'],b-a]
            for kind in expected:
                expected[kind].extend((a+l,a+r,l,t,item['path']) for t in (1,) for l,r in zip(parts,parts[1:]))
        comparison=comparison_clips(reference,handoff,fps)
        for item in comparison:
            for kind in expected:
                expected[kind].append((item['start'],item['end'],item['src'],2,item['path']))
        audience=[]
        for asset in handoff['audience']:
            source=bound_file(asset['media'])
            a,b=asset['source_frames']
            require(Fraction(asset['source_rate'])==fps,'观众备件帧率与工程不同')
            audience.append((source,output_end,b-a))
            expected['video'].append((output_end,output_end+b-a,0,3,str(source)))
            output_end+=b-a
        subtitle=process_caption(root,serialize(captions))
        if not current:
            pending=title+'（组装中）'
            require(not get_timeline(project,pending),'存在半写过程轴，须回读该轴再续跑')
            sample=get_timeline(project,course['timelines']['02'])
            require(sample and all(callable(getattr(sample,m,None)) for m in
                    ('SetTrackEnable','GetIsTrackEnabled','SetClipsLinked')), '当前 SDK 缺少过程轴轨道隔离或链接接口')
            pool=project.GetMediaPool()
            folder=box(pool,box(pool,box(pool,pool.GetRootFolder(),course['course']),'口型翻译'),handoff['language'])
            require(pool.SetCurrentFolder(folder),'不能选择语种媒体池')
            current=pool.CreateEmptyTimeline(pending)
            require(current and project.SetCurrentTimeline(current) and current.SetStartTimecode('00:00:00:00'),'不能建立过程轴')
            for kind,target in [('video',3),('audio',2)]:
                for _ in range(target-current.GetTrackCount(kind)):
                    require(current.AddTrack(kind,'stereo') if kind=='audio' else current.AddTrack(kind),'过程轨道创建失败')
            require(current.SetTrackEnable('video',2,False) and current.SetTrackEnable('audio',2,False)
                    and current.SetTrackEnable('video',3,False),'不能隔离对照和备用声画')
            for item in rows:
                media=get_media(pool,folder,Path(item['path']))
                a,b=item['range']
                parts=[0,*item['cuts'],b-a]
                spans=[(l,r,a+l) for l,r in zip(parts,parts[1:])]
                for track in (1,):
                    video=append_media(pool,media,spans,1,track)
                    audio=append_media(pool,media,spans,2,track)
                    for v,h in zip(video,audio,strict=True):
                        require(current.SetClipsLinked([v,h],True),'过程音画链接失败')
            for original in reference['original']['segments'].values():
                internal_media(pool,folder,Path(original['path']))
            for item in comparison:
                original_media=internal_media(pool,folder,Path(item['path']))
                spans=[(item['src'],item['src']+item['end']-item['start'],item['start'])]
                videos=append_media(pool,original_media,spans,1,2)
                audios=append_media(pool,original_media,spans,2,2)
                for v,h in zip(videos,audios,strict=True):
                    require(current.SetClipsLinked([v,h],True),'原画原声对照链接失败')
            for source,a,length in audience:
                append_media(pool,internal_media(pool,folder,source),[(0,length,a)],1,3)
            captions_in(current,pool,internal_media(pool,folder,subtitle),captions,fps,end)
            check_process(current,course,expected,fps,captions,output_end)
            require(current.SetName(title) and manager.SaveProject(),'过程轴不能保存')
        else:
            check_process(current,course,expected,fps,captions,output_end)
        observed=collect(project,current)
        adopt(path,{'handoff_id':handoff['handoff_id'],'project_id':binding['project_id'],'timeline_id':observed['timeline_id'],
                    'fingerprint':observed['fingerprint'],'timeline':title,'adopted_srt':record(subtitle),
                    'main_frames':end,'rate':str(fps),'placements':rows,'display_policy':DISPLAY_POLICY,
                    'display_sources':[{'ordinal':r['ordinal'],'display':r['display'],'acoustic':r['acoustic']} for r in rows],
                    'source_reference':record(reference_path),'comparison_clips':comparison,
                    'seek_only_pieces':[r['id'] for r in reference['pieces'] if r.get('frame_sync') is not True]})
    return path


def restore_plan(root,handoff,course,review_path):
    if not handoff['inserts']:
        path = root/'restore-no-inserts.json'
        adopt(path,{'handoff_id':handoff['handoff_id'],'entries':[]})
        return path
    if handoff['schema']==2:
        return replacement_restore_plan(root,handoff,course,review_path)
    # Read the surviving clip map after 5.6. Original return frames are never used as current timeline frames.
    process=load(root/'process.json')
    review=load(review_path)
    require(process['handoff_id']==handoff['handoff_id'] and review['handoff_id']==handoff['handoff_id'],
            '中插映射所属回片版本不符')
    with sdk_lock(wait=True):
        activate(course)
        snap=read_live(process['project_id'],process['timeline_id'])
    require(review['candidate_fingerprint']==snap['fingerprint'],'5.7 底稿变化')
    fps=Fraction(process['rate'])
    adopted=load(adopted_subtitle_dir(root,handoff)/'alignment.json')['segments']
    selected_sources={s['basis']['ordinal']:s.get('source_ids_by_sentence') for s in adopted}
    alignments={s['basis']['ordinal']:parse(bound_file(s['aligned']).read_bytes()).cues for s in adopted}
    data={s['ordinal']:s for s in handoff['segments']}
    rows=[]
    require(set(review['boundaries'])=={i['event_id'] for i in handoff['inserts']},'回插审查范围遗漏事件')
    for item in handoff['inserts']:
        n = item['ordinal']
        cues={c.id:c for c in alignments[n]}
        groups=selected_sources[n] or data[n]['source_ids_by_cue']
        pair = [[cues[k] for k,ids in groups.items() if item[side]['cue_id'] in ids]
                for side in ('before','after')]
        require(all(len(side)==1 for side in pair),'同版回片缺少唯一的双锚点发言组')
        a,b = (side[0] for side in pair)
        video_path=data[n]['video']['path']
        clips=[r for r in snap['tracks']['video'] if r['track']==1 and r['path']==video_path]
        def current_frame(source_frame, *, end_boundary):
            candidates=[]
            for clip in clips:
                first=clip['src']
                last=first+clip['end']-clip['start']
                inside = (first < source_frame <= last) if end_boundary else (first <= source_frame < last)
                if inside:
                    candidates.append(clip['start']+source_frame-first)
            require(len(candidates)==1,'5.6 后同版回片的发声边界丢失或出现重复')
            return candidates[0]
        left=current_frame(math.ceil(Fraction(a.end,1000)*fps),end_boundary=True)
        right=current_frame(math.floor(Fraction(b.start,1000)*fps),end_boundary=False)
        proof=review['boundaries'][item['event_id']]
        start=proof['frame']
        source_frames=item['source_frames']
        length=source_frames[1]-source_frames[0]
        require(proof.get('evidence') and type(start) is int and left<=start<=right and length>0
                and Fraction(item['source_rate'])==fps,'回插刀口超出同语种实际发声边界')
        stop=start+length
        rows.append({'event_id':item['event_id'],'frame':start,'end':stop,
                     'aligned_speech_interval':[left,right],'media':item['media'],'source_frames':source_frames,
                     'evidence':proof['evidence'],
                     'slot_ready':stop<=right and not any(
                         start<row['end'] and row['start']<stop for kind in ('video','audio','subtitle')
                         for row in snap['tracks'][kind])})
    require(all(a['frame']<=b['frame'] for a,b in zip(rows,rows[1:])), '回插范围倒序')
    if all(r['slot_ready'] for r in rows):
        require(all(a['end']<=b['frame'] for a,b in zip(rows,rows[1:])), '已预留回插范围重叠')
    baseline=root/'restore'/f"{snap['fingerprint']}.sdk.json"
    if not baseline.exists():
        adopt(baseline,snap)
    key=digest([snap['fingerprint'],sha(review_path)])
    path=root/'restore'/f'{key}.json'
    adopt(path,{'handoff_id':handoff['handoff_id'],'project_id':snap['project_id'],'timeline_id':snap['timeline_id'],
                'baseline_fingerprint':snap['fingerprint'],'baseline':record(baseline),
                'review':record(review_path),'entries':rows})
    return path


def restore(root,handoff,course,plan_path):
    plan=load(plan_path)
    require(plan['handoff_id']==handoff['handoff_id'],'中插计划属于其他交接')
    entries=plan['entries']
    if not entries:
        return {'status':'no-inserts'}
    if plan.get('schema')==2:
        return replacement_restore(root,handoff,course,plan_path,plan)
    require(all(r['slot_ready'] for r in entries),'当前有未预留的中插空间，须在 5.7 定点腾出并重审范围')
    assets={i['event_id']:i for i in handoff['inserts']}
    require(set(assets)=={r['event_id'] for r in entries} and len(assets)==len(entries),'回插计划缺项或重复')
    for row in entries:
        item=assets[row['event_id']]
        require(item['media']==row['media'] and item['source_frames']==row['source_frames']
                and row['end']-row['frame']==row['source_frames'][1]-row['source_frames'][0],
                '回插素材、范围或时长不符')
    media_paths={r['event_id']:bound_file(r['media']) for r in entries}
    baseline=load(bound_file(plan['baseline']))
    review=load(bound_file(plan['review']))
    require(baseline['fingerprint']==fingerprint(baseline)==plan['baseline_fingerprint']
            and baseline['project_id']==plan['project_id'] and baseline['timeline_id']==plan['timeline_id'],
            '回插计划的原现场快照无效')
    require(review['handoff_id']==handoff['handoff_id'] and review['candidate_fingerprint']==baseline['fingerprint']
            and all(row['frame']==review['boundaries'][row['event_id']]['frame']
                    and row['evidence']==review['boundaries'][row['event_id']]['evidence']
                    and row['aligned_speech_interval'][0]<=row['frame']<row['end']<=row['aligned_speech_interval'][1]
                    for row in entries),'回插计划与采用的双边界审查不符')

    def signature(r):
        return (r['start'],r['end'],r['src'],r['path'],r['track'])

    def expected(row):
        return (row['frame'],row['end'],0,str(media_paths[row['event_id']]),1)

    def checked_progress(current):
        require(all(current[k]==baseline[k] for k in ('start','end','name','track_meta','settings','markers'))
                and current['tracks']['subtitle']==baseline['tracks']['subtitle'],
                '时间线结构或字幕、标记已被外部修改')
        states={}
        desired={expected(r) for r in entries}
        for kind in ('video','audio'):
            prior=baseline['tracks'][kind]
            prior_ids={signature(r) for r in prior}
            actual=current['tracks'][kind]
            require([r for r in actual if signature(r) in prior_ids]==prior,'回插范围外声画发生变化')
            added=[signature(r) for r in actual if signature(r) not in prior_ids]
            require(len(added)==len(set(added)) and set(added)<=desired,'现场含未登记的素材或重复回插')
            states[kind]=set(added)
        return states

    receipt=root/'restore.json'
    with sdk_lock(wait=True):
        manager,project=activate(course)
        current=read_live(plan['project_id'],plan['timeline_id'])
        if receipt.is_file():
            prior=load(receipt)
            require(prior['plan_sha256']==sha(plan_path) and prior['fingerprint']==current['fingerprint'],
                    '中插已执行或现场随后变化')
            return prior
        state=checked_progress(current)
        for row in entries:
            a,b=row['frame'],row['end']
            require(0<=a<b<=current['end'] and not any(a<v['end'] and v['start']<b for kind in ('video','audio','subtitle')
                    for v in baseline['tracks'][kind]),'回插会覆盖原素材')
        timeline=get_timeline(project,current['name'])
        require(timeline and project.SetCurrentTimeline(timeline),'无法选择当前过程轴')
        pool=project.GetMediaPool()
        folder=box(pool,box(pool,box(pool,pool.GetRootFolder(),course['course']),'口型翻译'),handoff['language'])
        require(pool.SetCurrentFolder(folder),'无法选择中插媒体池')
        media={key:internal_media(pool,folder,path) for key,path in media_paths.items()}
        for row in entries:
            a,b=row['frame'],row['end']
            clips=[]
            for kind,media_type in (('video',1),('audio',2)):
                if expected(row) in state[kind]:
                    clip, = [c for t,c in all_items(timeline,kind) if t==1 and round(c.GetStart())==a
                             and round(c.GetEnd())==b and c.GetMediaPoolItem().GetClipProperty('File Path')
                                 ==str(media_paths[row['event_id']])]
                    clips.append(clip)
                else:
                    clips+=append_media(pool,media[row['event_id']],[(0,b-a,a)],media_type,1)
            require(timeline.SetClipsLinked(clips,True),'中插原画和原声未链接')
        updated=collect(project,timeline)
        final=checked_progress(updated)
        require(all(added=={expected(r) for r in entries} for added in final.values())
                and all(r['audio_links']==[[r['start'],r['end']]] for r in updated['tracks']['video']
                        if signature(r) in final['video'])
                and manager.SaveProject(),'回插后声画链接、范围或保存未通过')
        result={'status':'inserts-restored','handoff_id':handoff['handoff_id'],
                'plan_sha256':sha(plan_path),'fingerprint':updated['fingerprint']}
        adopt(receipt,result)
        return result


def replacement_restore_plan(root,handoff,course,review_path,*, current_snapshot=None, subtitle_selection=None):
    from timeline_delta import replacement_plan
    from fine_source_reference import POLICY, checked, insert_restore_components
    process=load(root/'process.json'); review=load(review_path)
    if current_snapshot is None:
        reference = checked(root/'source-reference.json', handoff, course)
    else:
        reference = load(bound_file(process['source_reference']))
        require(reference.get('policy') == POLICY and reference.get('handoff_id') == handoff['handoff_id'],
                '5.7 须采用同版 v3 原画对应和恢复清单')
    require(process['handoff_id']==review['handoff_id']==handoff['handoff_id'],'中插审查版本不符')
    if current_snapshot is None:
        with sdk_lock(wait=True):
            activate(course)
            snapshot=read_live(process['project_id'],process['timeline_id'])
    else:
        snapshot=current_snapshot
        require(snapshot['project_id']==process['project_id'] and
                snapshot['timeline_id']==process['timeline_id'] and
                snapshot['fingerprint']==fingerprint(snapshot),'中插过程轴身份或指纹不符')
    require(review['candidate_fingerprint']==snapshot['fingerprint'],'中插审查不是当前过程轴')
    require(set(review['boundaries'])=={r['event_id'] for r in handoff['inserts']},'中插处理缺项或重复')
    if subtitle_selection is None:
        adopted=load(adopted_subtitle_dir(root,handoff)/'alignment.json')['segments']
        sources={row['basis']['ordinal']:(row['aligned'],row.get('source_ids_by_sentence')) for row in adopted}
    else:
        sources={segment['ordinal']:(row['display'],None) for segment,row in
                 zip(handoff['segments'],subtitle_selection['segments'],strict=True)}
    segments={r['ordinal']:r for r in handoff['segments']}
    fps=Fraction(process['rate']); entries=[]
    for item in handoff['inserts']:
        proof=review['boundaries'][item['event_id']]
        require(proof.get('evidence') and proof.get('speech_boundaries_verified') is True
                and proof.get('picture_boundaries_verified') is True,'需要实际回片声画边界取证，不套旧二号时码')
        start,stop=proof['range']
        require(type(start) is int and type(stop) is int and 0<=start<=stop<=snapshot['end'],'回片边界无效')
        mode=item.get('mode','insert'); require(mode in ('insert','replace'),'非恢复素材不得进入恢复入口')
        require((start==stop)==(mode=='insert'),'替换必须有现存范围，插入必须是接缝')
        segment=segments[item['ordinal']]; path=segment['video']['path']
        clips=[r for r in snapshot['tracks']['video'] if r['track']==1
               and Path(r['path']).resolve()==Path(path).resolve()]
        require(clips and min(r['start'] for r in clips)<=start<=stop<=max(r['end'] for r in clips),
                '中插不在对应语种分段的当前范围')
        adopted_srt,sentence_groups=sources[item['ordinal']]
        groups=sentence_groups or segment['source_ids_by_cue']
        cues=parse(bound_file(adopted_srt).read_bytes()).cues
        def current_frame(f, end):
            matches=[r['start']+f-r['src'] for r in clips
                     if (r['src']<f<=r['src']+r['end']-r['start'] if end else
                         r['src']<=f<r['src']+r['end']-r['start'])]
            require(len(matches)==1,'实际发声边界在过程轴丢失或重复')
            return matches[0]
        for side in ('before','after'):
            cid=item[side].get('cue_id')
            if cid is None: continue
            matched=[c for c in cues if cid in groups[c.id]]
            require(len(matched)==1,'中插前后发言未唯一对应同版定稿')
            cue=matched[0]
            boundary=current_frame(math.ceil(Fraction(cue.end,1000)*fps) if side=='before' else
                                   math.floor(Fraction(cue.start,1000)*fps),side=='before')
            require(boundary<=start if side=='before' else stop<=boundary,'中插侵入两侧实际发声')
        media=bound_file(item['media']); asset_frames=item.get('asset_frames',[0,item['source_frames'][1]-item['source_frames'][0]])
        require(Fraction(item['source_rate'])==fps,'中插素材与过程轴帧网格不同')
        components=insert_restore_components(reference,item,proof)
        if 'audio' in components:
            require(proof.get('original_av_verified') is True,'原声画恢复缺逐段核准依据')
            require(asset_frames[1]-asset_frames[0] == item['source_frames'][1]-item['source_frames'][0],
                    '中插音频必须与核准声音范围等长')
        entries.append({'event_id':item['event_id'],'frame':start,'end':stop,'components':components,
                        'asset_frames':asset_frames,'media':item['media'],'mode':mode,'evidence':proof['evidence']})
    change=replacement_plan(snapshot,entries)
    directory=root/'restore'; directory.mkdir(parents=True,exist_ok=True)
    key=digest({'handoff_id':handoff['handoff_id'],'review_sha256':sha(review_path),
                'source_reference':reference['review']})
    path=directory/(key+'.json')
    adopt(path,{'schema':2,'handoff_id':handoff['handoff_id'],'entries':entries,'change':change,
                'review':record(review_path),'project_id':process['project_id'],'timeline_id':process['timeline_id']})
    return path


def replacement_restore(root,handoff,course,plan_path,plan):
    from timeline_delta import apply as apply_delta, state
    from resolve_course import require_writable, save_current
    require(plan['handoff_id']==handoff['handoff_id'],'中插计划属于其他交接')
    bound_file(plan['review'])
    known={r['event_id']:r for r in handoff['inserts']}
    require(set(known)=={r['event_id'] for r in plan['entries']},'中插计划缺项或重复')
    for row in plan['entries']:
        require(row['media']==known[row['event_id']]['media'] and
                row['components']==known[row['event_id']].get('components',['video','audio']), '中插采用文件或组件被换')
        bound_file(row['media'])
    receipt=root/'restore.json'
    with sdk_lock(wait=True):
        manager,project=activate(course); require_writable(project)
        timeline=get_timeline(project,plan['change']['before']['name'])
        require(timeline and timeline.GetUniqueId()==plan['timeline_id'],'中插过程轴身份变化')
        if receipt.is_file():
            prior=load(receipt); actual=collect(project,timeline)
            require(prior['plan_sha256']==sha(plan_path) and prior['fingerprint']==actual['fingerprint'],'已恢复版本发生变化')
            return prior
        require(project.SetCurrentTimeline(timeline),'无法选择采用过程轴')
        pool=project.GetMediaPool()
        folder=box(pool,box(pool,box(pool,pool.GetRootFolder(),course['course']),'口型翻译'),handoff['language'])
        require(pool.SetCurrentFolder(folder),'无法选择对应语种媒体池')
        actual=apply_delta(plan['change'],timeline,project,folder,
                           plan_path.with_suffix('.progress.json'),root/'subtitle-cache')
        # Verify actual new asset audio routing and AV links; video-only retains existing speech.
        for item in plan['entries']:
            if item['components']==['video','audio']:
                path=str(bound_file(item['media']))
                for row in actual['tracks']['audio']:
                    if row['path']==path and row['track']==1:
                        mapping=row['channel_mapping']['track_mapping']['1']
                        require(mapping['channel_idx']==[1,2] and mapping['mute'] is False,'中插原声双声道异常')
        save_current(manager,project)
        result={'status':'inserts-restored','handoff_id':handoff['handoff_id'],
                'plan_sha256':sha(plan_path),'fingerprint':actual['fingerprint']}
        adopt(receipt,result)
        return result

def main():
    p=ArgumentParser(description=__doc__)
    p.add_argument('stage',choices=('check','source-reference','align','display','publish-sentence-draft','scan','assemble','restore-plan','restore','finishing-plan','audio-analysis','short-scan','cleanup-plan','cleanup-apply','progress',
                                   'caption-plan','caption-apply','delivery-plan','delivery-queue','delivery-render','delivery-finalize','delivery-accept'))
    p.add_argument('--handoff',type=Path)
    p.add_argument('--sample-manifest',type=Path)
    p.add_argument('--sample-output',type=Path)
    p.add_argument('--config',type=Path)
    p.add_argument('--adapter-registry',type=Path)
    p.add_argument('--sentence-review',type=Path)
    p.add_argument('--review',type=Path)
    p.add_argument('--snapshot',type=Path)
    p.add_argument('--plan',type=Path)
    p.add_argument('--approval',type=Path)
    a=p.parse_args()
    if a.sample_manifest:
        require(a.stage=='align' and not a.handoff and a.sample_output,'样例只用 align --sample-manifest --sample-output，不操作课程')
        from fine_alignment_sample import sample_alignment
        default=Path.home()/'.config/resolve-fine/alignment-adapters.json'
        result=sample_alignment(a.sample_manifest,a.sample_output,a.adapter_registry or default,a.config)
        print(json.dumps(result,ensure_ascii=False))
        return
    require(a.handoff and not a.sample_output,'课程阶段需要 --handoff')
    handoff,course=read_handoff(a.handoff)
    root=a.handoff.resolve().parent
    if a.stage=='progress':
        from fine_progress import evaluate
        require(a.review,'缺按步骤记录的精剪验收证据')
        result=evaluate(handoff,load(a.review))
        result['review']=record(a.review)
        print(json.dumps(result,ensure_ascii=False))
        return
    with run_lock(root/'.fine-edit.lock',wait=True):
        if a.stage=='check':
            for r in handoff['segments']:
                bound_file(r['video'])
                bound_file(r['srt'])
            for r in handoff['inserts']+handoff['audience']:
                bound_file(r['media'])
            from fine_source_reference import original_basis, checked
            original=original_basis(handoff,course)
            reference=root/'source-reference.json'
            if reference.is_file():
                value=checked(reference,handoff,course)
                result={'status':value['status'],'handoff_id':handoff['handoff_id'],'source_reference':record(reference),'pending':value['pending']}
            else:
                result={'status':'source-reference-required','handoff_id':handoff['handoff_id'],'original':original,
                        'next':'source-reference --review <同内容对应审查.json>','reason':'可继续独立拍屏；组装及删剪前须补原画原声对应'}
        elif a.stage=='source-reference':
            require(a.review,'原画对应需要已定位内容的 --review')
            from fine_source_reference import prepare
            target=prepare(root,handoff,course,a.review)
            result={'source_reference':str(target),'status':load(target)['status'],'pending':load(target)['pending']}
        elif a.stage=='finishing-plan':
            require(a.review and a.snapshot,'接头计划需要 --review 与同版 --snapshot；本入口不连接达芬奇')
            from fine_finishing import POLICY, make_plan
            result=make_plan(handoff,load(root/'process.json'),load(a.snapshot),load(a.review))
            result['inputs']={'snapshot':record(a.snapshot),'review':record(a.review)}
            target=root/'finishing'/f'plan-{POLICY}-{sha(a.snapshot)[:16]}-{sha(a.review)[:16]}.json'
            adopt(target,result)
            result={'path':str(target),'status':result['status'],'applied':False}
        elif a.stage in ('audio-analysis','short-scan','cleanup-plan'):
            require(a.snapshot,'本地清理阶段需要 --snapshot，不自动读取或修改正式工程')
            snapshot=load(a.snapshot);process=load(root/'process.json')
            if a.stage=='audio-analysis':
                require(a.review and a.config,'audio-analysis 需要 --review 与本地模型 --config')
                from fine_audio_analysis import analyze
                analysis_root=root/'audio-analysis'/f'{sha(a.snapshot)[:12]}-{sha(a.review)[:12]}-{sha(a.config)[:12]}'
                result=analyze(analysis_root,handoff,snapshot,load(a.review),load(a.config))
            elif a.stage=='short-scan':
                from fine_short_shots import scan
                main_end=load(a.review)['main_frames'][1] if a.review else None
                result=scan(snapshot,handoff,process,main_end=main_end)
            else:
                require(a.review,'cleanup-plan 需要当版保护及无效内容 --review')
                from fine_silence import make_plan
                result=make_plan(handoff,process,snapshot,load(a.review))
            result['inputs']={'snapshot':record(a.snapshot),'process':record(root/'process.json')}
            if a.review:result['inputs']['review']=record(a.review)
            if a.config:result['inputs']['config']=record(a.config)
            edition=digest(result['inputs'])[:16]
            target=root/'cleanup'/f'{a.stage}-{result.get("policy","v1")}-{edition}.json'
            adopt(target,result)
            result={'path':str(target),'status':result.get('status','offline-short-scan'),'applied':False}
        elif a.stage=='cleanup-apply':
            require(a.plan and a.approval,'cleanup-apply 需要确切 --plan 和独立测试 --approval')
            from fine_cleanup_apply import execute
            result=execute(root/'cleanup',handoff,a.plan,a.approval)
        elif a.stage=='align':
            require(not (a.config and a.adapter_registry),'指定独立配置或本机对齐库，不能同时指定')
            code=handoff['language_code']
            default=Path.home()/'.config'/'resolve-fine'/'alignment-adapters.json'
            config=adapter_config(a.config, None if a.config else (a.adapter_registry or default), code)
            if config is None:
                result={'status':'pending-local-adapter','language_code':code,
                        'reason':f'{code} 未登记经验证的本机声学工具，本轮只暂停该语种'}
            else:
                alignment=align(root,handoff,config,sentence_review=a.sentence_review)
                display=prepare_display(alignment.parent,handoff)
                result={'alignment':str(alignment),'display':str(display), 'display_status':'provisional-display'}
                if a.sentence_review:
                    inputs=load(a.sentence_review)
                    checks={}
                    for item,seg in zip(load(display)['segments'],handoff['segments'],strict=True):
                        key=str(item['ordinal'])
                        _,_,_,reviews=sentence_input(bound_file(seg['srt']).read_bytes(),seg,inputs['segments'][key])
                        checks[key]={'display_sha256':item['display']['sha256'],'cues':reviews}
                    proof=alignment.parent/f'sentence-publication-review-{DISPLAY_POLICY}-{digest(checks)}.json'
                    adopt(proof,{'handoff_id':handoff['handoff_id'],'segments':checks})
                    result.update(publish_sentences(alignment.parent,handoff,course,proof))
                    adopt(root/'sentence-adoption.json',{'handoff_id':handoff['handoff_id'],
                          'review_sha256':sha(a.sentence_review),'alignment':record(alignment),
                          'review':record(a.sentence_review)})
                    result['display_status']='verified-sentence-display'
        elif a.stage=='display':
            result={'display':str(prepare_display(adopted_subtitle_dir(root,handoff),handoff)),
                    'display_status':'provisional-display'}
        elif a.stage=='publish-sentence-draft':
            require(a.review is not None,'发布逐句双语定稿需要逐句确认文件')
            result=publish_sentences(adopted_subtitle_dir(root,handoff),handoff,course,a.review)
        elif a.stage=='caption-plan':
            from fine_caption_gaps import prepare
            require(a.review, '字幕收尾需要当前轴快照和边界证据')
            path=prepare(root,handoff,a.review)
            report=load(path)
            result={'plan':str(path),'status':report['status'],'pending':report['pending'],
                    'resume_argv':[sys.executable,str(Path(__file__).resolve()),
                        'caption-plan' if report['pending'] else 'caption-apply','--handoff',str(a.handoff.resolve()),
                        '--review' if report['pending'] else '--plan',str(a.review.resolve() if report['pending'] else path)]}
        elif a.stage=='caption-apply':
            from fine_caption_gaps import apply
            require(a.plan, '字幕收尾缺计划')
            result=apply(root,handoff,course,a.plan)
        elif a.stage=='scan':
            result={'scans':scan_returns(root,handoff)}
        elif a.stage=='assemble':
            process=assemble(root,handoff,course)
            result=process if isinstance(process,dict) else {'process':str(process)}
            if isinstance(process,dict) and process.get('resume_stage'):
                result['resume_argv']=[sys.executable,str(Path(__file__).resolve()),process['resume_stage'],'--handoff',str(a.handoff.resolve())]
        elif a.stage=='restore-plan':
            result={'plan':str(restore_plan(root,handoff,course,a.review))}
        elif a.stage=='restore':
            result=restore(root,handoff,course,a.plan)
        else:
            from fine_delivery import accept_delivery, finalize_delivery, plan_delivery, queue_delivery, render_delivery
            if a.stage=='delivery-plan':
                result=plan_delivery(root,handoff,course,a.review)
            elif a.stage=='delivery-queue':
                result=queue_delivery(root,handoff,course,a.approval)
            elif a.stage=='delivery-render':
                result=render_delivery(root,handoff,course,a.approval)
            elif a.stage=='delivery-finalize':
                result=finalize_delivery(root,handoff,course,a.approval)
            else:
                result=accept_delivery(root,handoff,course,a.approval,a.review)
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8',errors='backslashreplace')
    main()
