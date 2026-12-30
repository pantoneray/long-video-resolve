#!/usr/bin/env python3
"""RC19 fine-edit command runner. No Resolve API, UI, or external service calls."""
from argparse import ArgumentParser
import re
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from hashlib import sha256
import json
import math
import sys
import time
import wave

from fine_runtime import Runtime, Pending, require, load, bound_file, record, fingerprint, adopt, obs, wait_for_lock, run_directory, canonical_path
from fine_runtime import default_resource_root
from fine_workflow import ordered_steps, check_result
from resolve_revision import mapped
from fine_edit import (read_handoff, align, scan_returns, replacement_restore_plan,
                       run_alignment_tool, AlignmentSoftReview)
from fine_sentence_alignment import adapter_config, sentence_input
from fine_subtitle_display import prepare_display, publish_sentences, POLICY
from fine_caption_gaps import plan_gaps
from fine_video_fades import POLICY as VIDEO_FADE_POLICY, video_fade_plan
from fine_title_headless import POLICY as LEFT_FIT_POLICY
from fine_timeline import (_placement_scene_maps, is_untouched_native_short_shot,
                           apply_subtitle_review, auto_subtitle_timing, subtitle_items)
from fine_runtime import find_template_placeholders
from fine_timeline import (assemble, rate_of, rebind, apply_blue, apply_inserts, contained_audio_links,
    cut_items, apply_cut_review, subtitle_items, apply_subtitle_review, wrap_caption,
    captions_data, PROVENANCE)
from fine_speech_silence import (POLICY as SILENCE_POLICY, REVIEW_POLICIES as SILENCE_REVIEW_POLICIES,
                                 RIPPLE_MARKER_POLICY, SPEECH_CACHE_VALIDATION, VAD_RATE,
                                 apply_approved_cuts, speech_scan, speech_frames,
                                 silence_plan, return_events)
from fine_silence_comparison import (APPROVAL_POLICY as SILENCE_APPROVAL_POLICY,
                                     GATE_POLICY as SILENCE_GATE_POLICY,
                                     comparison_axis_name, validate_human_silence_approval)
from fine_silence_preferences import (PREFERENCES_POLICY as SILENCE_PREFERENCES_POLICY,
                                      annotate_cut_slots, apply_preferences_to_cuts,
                                      course_preference_binding, default_preferences_path,
                                      deleted_rough_group_ids, load_course_preferences,
                                      resolve_content_deletion_spans)
from fine_headless_integrity import (freeze_baseline, build_speech_ledger, require_audit,
                                      require_merged_cue_protection, rough_cue_audio, subtract)
from fine_sound_level import POLICY as LEVEL_POLICY, analyze_pcm
from fine_a1_balance import A1_BALANCE_POLICY, REVIEW_LU, balance_issues
from fine_a1_continuity import A1Continuity, POLICY as CONTINUITY_POLICY
from fine_a1_dynamics import InternalSpeechWindows, material_gap_growth
from fine_a1_endings import (
    POLICY as ENDING_POLICY, ending_regressions, peak_level as ending_peak_level, plan_endings,
)
from fine_a1_field import POLICY as FIELD_LEVEL_POLICY, apply_field_audio, field_clip_kinds
from fine_a1_join import POLICY as JOIN_POLICY, candidates as join_candidates, matched_delta, plan_joins, render_join_pcm
from fine_a1_leveling import POLICY as LEVELING_POLICY, plan_leveling, unresolved_quiet_speech_clips
from fine_a1_join_spikes import acceptable_seam, gain_edges, level as spike_level, nearby_spikes
from fine_a1_voice import VOICE_POLICY, measure_voice, weighted_frames
from fine_a1_turns import TURN_POLICY, compare_turns, measure_turns, resolve_turns
from fine_local_volume import (
    plan_a1_gains, limit_gain_edges,
    LOCAL_REVIEW_POLICY, compare_local_levels, local_level_candidates, local_review_complete,
    group_local_candidates,
)
from fine_source_reference import (SourceReferenceInputError, covers, original_basis, reference_input,
                                   prepare as prepare_reference, checked as check_reference)
from fine_short_shots import scan as scan_short_shots
from fine_short_shots import check_outcomes as verify_short_shots
from fine_finishing_headless import AUDIENCE_POLICY, NATIVE_FADE_POLICY, finish, native_restoration, realign_cutaways, restoration_readback
from fine_field_audio import (marker_requests, match_marker_events, scan_items,
                              field_audio_review, final_a1_readback)
from timeline_delta import replacement_plan
from fine_media import audio_report, frame_stats, gain_edge_amplitudes, render_pcm, sample, stream, true_peak_frames
from fine_probe import probe_inputs, probe_tool
from fine_cut_evidence import build_cut_evidence, detect_flash_frame_alerts
from fine_handoff_notes import extract_handoff_review_notes, write_fine_review_report
from fine_review_templates import closing_applause
from fine_overlay import prepare_title_plan, build_overlay, verify_raster_width
from fine_caption_layout import caption_text_matches
from fine_resolve_subtitle_regions import FORMAT as RESOLVE_CAPTION_FORMAT
from fine_title_pack import load_profile, match_pack
from fine_content_category import resolve as resolve_category, canonical as canonical_category
from fine_dedication_outro import (OUTRO_POLICY, conform_outro_media, is_outro_required,
                                   legacy_lotus_outro_insert_ids, resolve_legacy_outro_deletion_spans,
                                   resolve_outro_dir, resolve_outro_file,
                                   save_course_outro_config, save_user_outro_config,
                                   user_outro_config_path)
from fine_title_source import verify_source_row
from course_plan import frame_cues, safe
from delivery_plan import frame_ms
from subtitles import parse, serialize


def preflight(rt, handoff, course, tool, cache_root, workers):
    require(course['resolution'] and course['source']['rate'], 'Missing course grid')
    require_merged_cue_protection(handoff)
    files = []
    inputs = []
    checks = []
    rate = Fraction(load(bound_file(handoff['shared_plan']))['rate'])
    for i, row in enumerate(handoff['segments'], 1):
        ref = rt.ref(obs.io_path(row['video']['path']))
        require(ref['sha256'] == row['video']['sha256'], 'Return file changed')
        files.extend([ref, rt.ref(bound_file(row['srt']))])
        role = f'return-{i:02d}'
        inputs.append((role, ref))
        checks.append((role, row, 'return'))
    for group in ('audience', 'inserts'):
        for i, row in enumerate(handoff[group], 1):
            ref = rt.ref(obs.io_path(row['media']['path']))
            require(ref['sha256'] == row['media']['sha256'], 'Auxiliary media changed')
            files.append(ref)
            role = f'{group}-{i:02d}'
            inputs.append((role, ref))
            checks.append((role, row, group))
    audio_insert_roles = {role for role, row, group in checks
                          if group == 'inserts' and row.get('components', ['video','audio']) == ['video','audio']}
    data = probe_inputs(rt, inputs, tool, cache_root, workers, audio_roles=audio_insert_roles)
    for role, row, group in checks:
        media = row['video'] if group == 'return' else row['media']
        info = data[role]
        video = stream(info, 'video')
        frames = int(video['nb_read_frames'])
        if group == 'return':
            stream(info, 'audio')
            require(Fraction(video['avg_frame_rate']) == rate == Fraction(row['video_rate'])
                    and Fraction(video['r_frame_rate']) == rate and frames == row['video_frames'],
                    f"Return grid differs for {role} ({media['path']}): "
                    f"decoded {frames} frames at {video['avg_frame_rate']} (nominal {video['r_frame_rate']}), "
                    f"handoff {row['video_frames']} frames at {row['video_rate']}, course {rate}")
        else:
            require(Fraction(video['avg_frame_rate']) == rate == Fraction(row['source_rate']),
                    f"Auxiliary frame rate differs for {role} ({media['path']}): "
                    f"decoded {video['avg_frame_rate']}, handoff {row['source_rate']}, course {rate}")
            extent = row.get('asset_frames', [0, row['source_frames'][1] - row['source_frames'][0]])
            require(0 <= extent[0] < extent[1] <= frames,
                    f"Auxiliary extent {extent} is outside {frames} frames for {role} ({media['path']})")
            if group == 'inserts' and row.get('components', ['video','audio']) == ['video','audio']:
                stream(info, 'audio')
    return {'files': files, 'status': 'ready',
            'media_grid': {role: {'sha256': ref['sha256'],
                                 'frames': int(stream(data[role], 'video')['nb_read_frames']),
                                 'rate': stream(data[role], 'video')['avg_frame_rate']}
                           for role, ref in inputs}}


def alignment_stage(rt,handoff,config,sentence_review,review_path=None):
    def measured(command,log_path,label,timeout,*,cwd=None):
        start=time.monotonic(); epoch=time.time(); status=None
        error = None
        try:
            run_alignment_tool(command,log_path,label,timeout,cwd=cwd)
            status=0
        except Exception as exc:
            error = str(exc)
            status = getattr(exc.__context__, 'returncode', None)
            raise
        finally:
            elapsed=time.monotonic()-start
            source = next((s for s in handoff['segments'] if f"{s['ordinal']:02d}" == log_path.parent.name), {})
            failed_inputs = {key: source[key]['path'] for key in ('video', 'srt') if error and key in source}
            rt.attempt['process_seconds']=rt.attempt.get('process_seconds',0)+elapsed
            rt.attempt['subprocess_attempts'].append({'tool':Path(command[0]).name,'seconds':elapsed,
                'exit_code':status,'error':error,
                'operation':'audio-extract' if Path(command[0]).stem.lower() == 'ffmpeg' else 'ctc',
                'segment':log_path.parent.name,'call':label,'log':str(log_path),
                'adapter_config':str(config),'language':handoff['language_code'],
                **({'source_inputs':failed_inputs} if failed_inputs else {}),
                'start_epoch':epoch,'end_epoch':time.time(),
                'task_id':obs.task_id(rt.run)})
    baseline=freeze_baseline(rt.run,handoff)
    if review_path is not None and review_path.is_file() and find_template_placeholders(load(review_path)):
        raise Pending(review_path, '声学复核回执仍含未填写的字段', kind='needs-evidence')
    try:
        output=align(rt.run,handoff,config,sentence_review=sentence_review,
                     tool_runner=measured,review_path=review_path)
    except AlignmentSoftReview as exc:
        raise Pending(review_path or (rt.run/'reviews'/'alignment-review.json'),
                      str(exc), exc.items, kind='needs-evidence') from exc
    display=prepare_display(output.parent,handoff)
    if sentence_review:
        inputs=load(sentence_review)
        checks={}
        for item,seg in zip(load(display)['segments'],handoff['segments'],strict=True):
            key=str(seg['ordinal'])
            _,_,_,reviews=sentence_input(bound_file(seg['srt']).read_bytes(),seg,inputs['segments'][key])
            checks[key]={'display_sha256':item['display']['sha256'],'cues':reviews}
        review=output.parent/f'sentence-publication-review-{POLICY}-{obs.digest(checks)}.json'
        adopt(review,{'handoff_id':handoff['handoff_id'],'segments':checks})
        publish_sentences(output.parent,handoff,load(bound_file(handoff['course'])),review)
        adopt(rt.run/'sentence-adoption.json',{'handoff_id':handoff['handoff_id'],
            'review_sha256':obs.sha(sentence_review),'alignment':rt.ref(output),'review':rt.ref(sentence_review)})
    ledger=build_speech_ledger(rt.run,handoff)
    files=[rt.ref(output),rt.ref(display),rt.ref(baseline),rt.ref(ledger)]
    for row in load(output)['segments']:
        files.append(row['aligned'])
    for row in load(display)['segments']:
        files.extend([row['display'],row['acoustic'],row['pause_evidence']])
    return {'alignment':str(output),'display':str(display),'files':files}


def scan_stage(rt,handoff):
    observations = []
    def observe(ordinal, cached, seconds):
        path = rt.run / 'scenes' / f'{ordinal:02d}' / 'scene-timings.json'
        observations.append({'segment': ordinal, 'mode': 'receipt-readback' if cached else 'scan',
                             'seconds': seconds, 'recorded_scan_timing': obs.load(path)})
    rt.attempt['scene_scheduling'] = {'workers': rt.workers, 'segment_timings': observations}
    try:
        paths=scan_returns(rt.run,handoff,workers=rt.workers,observer=observe)
    except ModuleNotFoundError as exc:
        raise Pending(rt.run/'environment.json',f'Install the RC17 local scene dependency: {exc.name}',
                      kind='pending-local-dependency') from exc
    files=[rt.ref(Path(p)) for p in paths]
    for seg in handoff['segments']:
        files.append(rt.ref(rt.run/'scenes'/f'{seg["ordinal"]:02d}'/'scan-receipt.json'))
    timings=[rt.run/'scenes'/f'{s["ordinal"]:02d}'/'scene-timings.json' for s in handoff['segments']]
    timings=[p for p in timings if p.is_file()]
    files.extend(rt.ref(p) for p in timings)
    return {'files':files,'scene_reports':paths}


def select_subtitles(rt, handoff, selection_path):
    selection = load(selection_path)
    require(selection.get('selection') == 'user-approved-for-edit'
            and selection.get('language') == handoff['language_code'], 'Subtitle selection does not match handoff')
    source = bound_file({'path': selection['srt_path'], 'sha256': selection['sha256']})
    cues = parse(source.read_bytes()).cues
    require(len(cues) == selection['cue_count'], 'Selected subtitle count differs')
    rows = []
    offset = 0
    index = 0
    for segment in handoff['segments']:
        originals = parse(bound_file(segment['srt']).read_bytes()).cues
        local = []
        rate = Fraction(segment['video_rate'])
        duration = segment['video_frames']
        for original, cue in zip(originals, cues[index:index + len(originals)], strict=True):
            require(original.lines == cue.lines, 'Selected subtitle text differs from local source')
            local.append(replace(cue, id=original.id, start=cue.start - offset, end=cue.end - offset))
        frame_cues(local, rate, duration)
        data = serialize(local)
        path = rt.run / 'subtitle-cache' / (f'selected-{segment["ordinal"]:02d}-' + sha256(data).hexdigest() + '.srt')
        adopt(path, data)
        rows.append({'display': rt.ref(path)})
        index += len(originals)
        offset += frame_ms(duration, rate)
    require(index == len(cues), 'Selected subtitles extend beyond the source text')
    return {'policy': selection['timing_policy'], 'segments': rows,
            'files': [rt.ref(selection_path), rt.ref(source), *(row['display'] for row in rows)]}


def source_reference_stage(rt, handoff, course, review_path, existing_path, *,
                           field_review_path=None, marker_axes=(), preferences_data=None):
    items = []
    path = review_path
    shared_plan = handoff['shared_plan']['path']
    try:
        original = original_basis(handoff, course)
        for ordinal, row in original['segments'].items():
            items.append({'id': f'original-{ordinal}', 'original': row})
        shared_restores = (
            [ev for ev in (preferences_data.get('shared_restore_events') or [])
             if isinstance(ev, dict) and ev.get('approved_by_human', True) is True]
            if isinstance(preferences_data, dict) and preferences_data.get('approved_by_human') is True
            else []
        )
        if shared_restores:
            items.append({
                'id': 'course-shared-restore-events',
                'shared_restore_events': shared_restores,
                'note': '来自同课已审阅语种的跨语种共享原画原声补回事件，请在 source-reference.json 中按 V1+A1 同步恢复登记',
            })
        if review_path.is_file():
            path = prepare_reference(rt.run, handoff, course, review_path)
            reference = load(path)
        elif existing_path.is_file():
            path = existing_path
            reference = check_reference(path, handoff, course)
        else:
            raise Pending(review_path, '核对实际上传粗剪的原画原声与回片并登记对应关系及恢复记录', items)
        inputs = [rt.ref(path), rt.ref(bound_file(reference['review']))]
        shared = bound_file(handoff['shared_plan'])
        provenance=handoff.get('provenance',{})
        registry = (bound_file(provenance['local_media_registration'])
                    if provenance.get('scope')=='user-confirmed-local-source' else shared.parent/'return-tasks.json')
        inputs.append(rt.ref(shared))
        with reference_input(registry):
            inputs.append(rt.ref(registry))
        for row in original['segments'].values():
            inputs.extend(rt.ref(bound_file(row[key])) for key in ('media', 'export_receipt'))
        inputs.extend(rt.ref(bound_file(row['evidence'])) for row in reference['pieces'] + reference['events'])
        return {'reference': inputs[0], 'files': inputs, 'pending': reference['pending'],
                **source_audio_audit(rt, handoff, reference, review_path,
                                     field_review_path or review_path.with_name('field-audio.json'),
                                     marker_axes, inputs)}
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        details = {}
        if isinstance(exc, SourceReferenceInputError):
            path = exc.path
            details = exc.details
        elif getattr(exc, 'filename', None):
            path = Path(exc.filename)
        reason = str(exc)
        if details.get('review_path'):
            reason += f"。完成核验后同步 {details['review_path']} 中的凭据 SHA-256"
        missing = {'id': 'source-reference-input', 'path': str(path), 'reason': reason,
                   'shared_plan': shared_plan, 'language': handoff['language_code'], **details}
        raise Pending(path, reason, [missing, *items], 'needs-evidence') from exc


def source_audio_audit(rt, handoff, reference, review_path, field_review_path, marker_axes, inputs):
    axes = [handoff['anchors'], *handoff.get('source_marker_axes', []), *marker_axes]
    axes = list({row['sha256']: row for row in axes}.values())
    markers = marker_requests(handoff, axes)
    matched, missing = match_marker_events(markers, reference)
    approvals = {}
    for marker in matched:
        for part in marker['events']:
            approvals.setdefault(part['event_id'], []).append(part['rough_frames'])
    unjustified = []
    for row in reference['restoration_required']:
        if row.get('restore_original_audio'):
            offset = row['rough_frames'][0] - row['source_frames'][0]
            a, b = row['audio_source_frames']
            if not covers(a + offset, b + offset, approvals.get(row['event_id'], [])):
                unjustified.append(row['event_id'])
    if missing or unjustified:
        raise Pending(review_path, '粗剪原声标记和恢复清单未逐帧对账', [
            {'id': 'source-audio-markers', 'axes': axes, 'unresolved': missing,
             'unapproved_replacements': unjustified}], 'needs-evidence')
    field_items = scan_items(handoff, reference)
    try:
        field = load(field_review_path)
        require(field['handoff_id'] == handoff['handoff_id']
                and field['marker_axes'] == axes,
                '须核对本轮采用的全部粗剪与审核轴')
        field_audio_review(field_items, reference, field)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Pending(field_review_path, str(exc), [
            {'id': 'independent-field-audio', 'handoff_id': handoff['handoff_id'],
             'marker_axes': axes, 'scans': field_items}], 'needs-evidence') from exc
    inputs.extend(rt.ref(bound_file(row)) for row in axes)
    field_ref = rt.ref(field_review_path)
    inputs.append(field_ref)
    return {'field_audio_review': field_ref, 'source_audio_markers': matched}


def assembly_stage(rt,handoff,course,reference,subtitle_selection=None):
    from scene_detection import resolve as resolve_scenes
    for seg in handoff['segments']:
        folder=rt.run/'scenes'/f'{seg["ordinal"]:02d}'
        path=folder/'scan.json'
        review=folder/'review.json'
        items=[{'id':f'{seg["ordinal"]}-{row["frame"]}','frame':row['frame'],
                'kind':'scene','source_frames':[row['frame'],row['frame']+1]} for row in load(path)['candidates']
               if row['status']!='confirmed']
        if items and not review.is_file():
            raise Pending(review,'Scene candidate needs the local scene review',items)
        try:
            resolve_scenes(path,review if review.is_file() else None)
        except ValueError as exc:
            raise Pending(review,str(exc),items,'needs-evidence') from exc
    source_reference = load(bound_file(reference))
    snapshot,placements=assemble(rt.run,handoff,course,source_reference,subtitle_selection=subtitle_selection)
    ref=rt.snapshot('5.2-assembly',snapshot)
    subtitle=rt.run/'subtitle-cache'/('assembled-'+sha256(captions_data(snapshot)).hexdigest()+'.srt')
    adopt(subtitle,captions_data(snapshot))
    process={'handoff_id':handoff['handoff_id'],'project_id':snapshot['project_id'],
        'timeline_id':snapshot['timeline_id'],'fingerprint':snapshot['fingerprint'],
        'main_frames':snapshot['main_frames'],'rate':str(rate_of(snapshot)),
        'timeline':snapshot['name'],'placements':placements,'adopted_srt':rt.ref(subtitle),
        'source_reference':reference,
        'seek_only_pieces':[row['id'] for row in source_reference['pieces'] if row.get('frame_sync') is not True]}
    path=rt.run/'process.json'
    obs.atomic(path,process)
    return {'snapshot':ref,'process':rt.ref(path),'files':[ref,rt.ref(path),process['adopted_srt']]}


def measure_a1_level(rt, snapshot, pcm, *, adjusted, comparison_basis=None, excluded=(), speaker_turns=None):
    turns = resolve_turns(snapshot) if speaker_turns is None else speaker_turns
    scan_path, speech = speech_scan(rt, snapshot, pcm)
    scan_ref = rt.ref(scan_path)
    basis = {'policy': LEVEL_POLICY, 'local_review_policy': LOCAL_REVIEW_POLICY, 'voice_policy': VOICE_POLICY,
             'candidate_fingerprint': snapshot['fingerprint'],
             'pcm': pcm, 'vad_report': scan_ref, 'adjusted_audio': adjusted}
    basis.update(excluded_ambient_frames=list(excluded), a1_turn_policy=TURN_POLICY, a1_speaking_turns=turns,
                 a1_balance_policy=A1_BALANCE_POLICY, a1_join_policy=JOIN_POLICY,
                 a1_continuity_policy=CONTINUITY_POLICY, a1_ending_policy=ENDING_POLICY,
                 a1_leveling_policy=LEVELING_POLICY)
    if comparison_basis is not None:
        basis['initial_measurement_sha256'] = comparison_basis['sha256']
    folder = rt.run/'volume'/obs.digest(basis)
    path = folder/'sound-level.json'
    if not path.is_file():
        frame_ranges, _ = speech_frames(snapshot, speech)
        frame_ranges = [part for extent in frame_ranges for part in subtract(extent,excluded)]
        original_windows = ()
        initial = {}
        if comparison_basis is not None:
            initial = load(bound_file(comparison_basis))
            original_windows = [window['frames'] for window in initial['speech_400ms_windows']]
            if 'a1_speaking_turns' in initial:
                require(turns == initial['a1_speaking_turns'], 'A1 turn readback must use the original speaker boundaries')
        report = analyze_pcm(folder, snapshot, [0, snapshot['main_frames']],
                             bound_file(pcm), frame_ranges, adjusted=adjusted, comparison_frames=original_windows)
        peak = report['metrics']['true_peak_dbtp']
        report['adjusted_true_peak_pass'] = peak is None or peak <= -3
        report['limitation'] = '全片响度统计辅助定位，结合剪后相邻讲话核对局部音量。'
        voice_snapshot = {**snapshot, 'a1_speakers': turns} if turns else snapshot
        voice = measure_voice(rt, voice_snapshot, pcm, frame_ranges, excluded, initial=comparison_basis,
                              speech_windows=report['speech_400ms_windows'])
        report.update(voice)
        rate = float(rate_of(snapshot))
        measured_turns, turn_candidates = measure_turns(turns, report['speech_400ms_windows'], rate)
        turn_comparisons = []
        if initial.get('a1_turn_measurements'):
            repeated, _ = measure_turns(turns, initial['speech_400ms_windows'], rate,
                                        readback=report.get('comparison_400ms_windows', []))
            turn_comparisons = compare_turns(initial['a1_turn_measurements'], repeated)
        report.update(a1_turn_measurements=measured_turns, a1_turn_candidates=turn_candidates,
                      a1_turn_comparisons=turn_comparisons)
        candidates = [*local_level_candidates(report, rate), *voice['a1_voice_candidates'], *turn_candidates,
                      *voice['a1_balance_candidates']]
        if candidates or not report['adjusted_true_peak_pass']:
            report['status'] = 'measured-requires-review'
        adopt(path, {**report, **basis, 'local_candidates': candidates})
    report = load(path)
    require(all(report.get(k) == v for k, v in basis.items()), 'A1 level report is stale')
    bound_file(report['measurement_metadata'])
    return rt.ref(path), report


def a1_changes_from_original(snapshot, candidate):
    """Combine successive gains at the original clip boundaries."""
    from bisect import bisect_right

    clips = sorted((row for row in snapshot['tracks']['audio'] if row['track'] == 1), key=lambda row: row['start'])
    starts = [row['start'] for row in clips]
    changes = []
    for row in sorted(candidate['tracks']['audio'], key=lambda item: item['start']):
        if row['track'] != 1:
            continue
        a, b, gain = row['start'], row['end'], row.get('gain_db', 0)
        original = clips[bisect_right(starts, a) - 1]
        before = original.get('gain_db', 0)
        if gain == before:
            continue
        if (changes and a > original['start'] and changes[-1]['frames'][1] == a
                and changes[-1]['gain_db'] == gain):
            changes[-1]['frames'][1] = b
        else:
            changes.append({'frames': [a, b], 'gain_db': gain})
    return changes


def balance_a1(snapshot, measured, check_level, *, ffmpeg, gains=None, manual=(), protected=(), use_join_curves=False, preview_level=None):
    """Apply bounded automatic passes to verified PCM previews."""
    pcm, initial_ref, report = measured
    original_pcm = bound_file(pcm)
    manual = list(manual)
    gains = gains or {}
    current, changes = with_a1_gains(snapshot, gains, manual)
    if changes:
        pcm, ref, report = check_level(current, adjusted=True, comparison_basis=initial_ref)
    else:
        ref = initial_ref
    rate = rate_of(snapshot)
    total = snapshot['main_frames']
    fixed = [r['frames'] for r in changes]
    if use_join_curves and report.get('a1_join_support'):
        fixed = [*[row['frames'] for row in manual],
                 *[[row['start'], row['end']] for row in snapshot['tracks']['audio']
                   if row['track'] == 1 and str(row['start']) in gains]]
        current, (pcm, ref, report), automatic, history = plan_leveling(
            current, (pcm, ref, report), check_level, ffmpeg=ffmpeg, fixed=fixed,
            protected=protected, comparison_basis=initial_ref, click_check=new_transition_clicks,
            preview_level=preview_level)
        # Residual pass: if any sustained speech clip still lags > 3.0 LU after pass 1,
        # run one bounded residual leveling pass before handing off to join/field passes.
        if unresolved_quiet_speech_clips(report, rate=float(rate), threshold_lu=3.0):
            current2, (pcm2, ref2, report2), auto2, hist2 = plan_leveling(
                current, (pcm, ref, report), check_level, ffmpeg=ffmpeg, fixed=fixed,
                protected=protected, comparison_basis=initial_ref, click_check=new_transition_clicks,
                preview_level=preview_level)
            if auto2 and hist2 and hist2[-1].get('accepted'):
                current, pcm, ref, report = current2, pcm2, ref2, report2
                automatic = [*automatic, *auto2]
                history = [*history, *hist2]
        return {'snapshot': current, 'pcm': pcm, 'ref': ref, 'levels': report, 'changes': changes,
                'automatic': automatic, 'assessed': [{**row, 'needs_audition': True}
                             for row in report.get('a1_turn_candidates', [])], 'passes': history}
    history, assessed = [], []

    def score(levels):
        peak_excess = max((value + 3 for key, value in levels['metrics'].items()
                           if key in ('sample_peak_dbfs', 'true_peak_dbtp') and value is not None), default=0)
        return max(0, peak_excess), sum(max(0, value - REVIEW_LU) for value in balance_issues(levels).values())

    for _ in range(3):
        source = bound_file(pcm)
        peaks, energy, boundary = frame_stats(source, total, rate, gain_edges=True)
        clips = sorted((r for r in current['tracks']['audio'] if r['track'] == 1), key=lambda r: r['start'])
        peak_bad, current_excess = score(report)
        options = {}
        if 'a1_clip_measurements' in report and (peak_bad or current_excess):
            options = {'turn_true_peaks': true_peak_frames(source, total, rate, ffmpeg),
                       'edge_amplitudes': lambda frames: gain_edge_amplitudes(source, rate, frames)}
        plan_levels = report
        if use_join_curves:
            plan_levels = {**report, 'a1_balance_candidates': [row for row in report.get('a1_balance_candidates', ())
                           if row['reason'] != 'short-speech-level-at-cut']}
        regions, assessed = plan_a1_gains(plan_levels, clips, peaks, energy, float(rate), fixed=fixed,
                                          protected=protected, boundary=boundary, **options)
        if not regions:
            break
        cut_ids = {r['id'] for r in report.get('a1_balance_candidates', ()) if r['automatic']}
        for _retry in range(3):
            preview, proposed = with_a1_gains(current, {}, regions)
            net = a1_changes_from_original(snapshot, preview)
            preview, net_changes = with_a1_gains(snapshot, {}, net)
            preview_pcm, preview_ref, result = check_level(preview, adjusted=True, comparison_basis=initial_ref)
            exposed = set()
            # A quiet step in one pass can compound with a preceding pass.
            for starting_pcm, changes_to_check in ((source, proposed), (original_pcm, net_changes)):
                edges = sorted({f for row in changes_to_check for f in row['frames'] if 0 < f < total})
                exposed.update(row['frame'] for row in check_gain_edges(
                    starting_pcm, bound_file(preview_pcm), edges, rate, changes_to_check) if row['needs_audition'])
            new_cuts = [row for row in result.get('a1_balance_candidates', ())
                        if row['reason'] == 'short-speech-level-at-cut' and row['automatic']
                        and row['id'] not in cut_ids]
            peak_next, next_excess = score(result)
            improved = peak_next < peak_bad - .01 or (peak_next <= peak_bad + .001
                                                       and next_excess < current_excess - .05)
            accept = improved and not exposed and not new_cuts
            history.append({'accepted': accept, 'pcm': preview_pcm, 'measurement': preview_ref,
                            'proposed_regions': len(regions), 'new_gain_jumps': [row['frame'] for row in new_cuts],
                            'exposed_edges': sorted(exposed), 'worsened_adjacent_levels': [],
                            'peak_excess_db': round(peak_next, 3),
                            'speech_excess_lu': round(next_excess, 3)})
            if accept:
                current, pcm, ref, report = preview, preview_pcm, preview_ref, result
                changes = net_changes
                break
            blocked = [part for row in new_cuts for part in row['windows']]
            reduced = [row for row in regions if not any(row['frames'][0] <= f <= row['frames'][1] for f in exposed)
                       and not any(a < row['frames'][1] and row['frames'][0] < b for a, b in blocked)]
            if not reduced or len(reduced) == len(regions):
                break
            if 'edge_amplitudes' in options:
                limit_gain_edges(reduced, options['edge_amplitudes'], total)
            reduced = [row for row in reduced if row['delta_db']]
            if not reduced:
                break
            regions = reduced
        if not history[-1]['accepted']:
            break
    automatic = [{**row, 'frames': frames} for row in a1_changes_from_original(snapshot, current)
                 for frames in subtract(row['frames'], fixed)] if any(p['accepted'] for p in history) else []
    return {'snapshot': current, 'pcm': pcm, 'ref': ref, 'levels': report, 'changes': changes,
            'automatic': automatic, 'assessed': assessed, 'passes': history}


def apply_join_pass(current, measured, measure, target_for, *, ffmpeg, protected=(), comparison_basis=None):
    """Keep .19 leveling and accept short envelopes only after PCM readback."""
    pcm, ref, report = measured
    history = []
    if not report.get('a1_join_support') or not gain_edges(report):
        return current, measured, [], history
    rate = rate_of(current)
    frames = current['main_frames']
    source = bound_file(pcm)
    energy = weighted_frames(source, frames, rate, ffmpeg)
    cuts = [row for row in report['a1_cut_measurements'] if row.get('voiced_masks')]
    clips = {row['start']: row for row in current['tracks']['audio'] if row['track'] == 1}
    spikes = nearby_spikes(clips, report, energy, float(rate), protected=protected)
    interior = InternalSpeechWindows(energy, report['a1_join_support'],
                                      (r['frame'] for r in report['a1_cut_measurements']), float(rate))
    skip = set()
    for attempt in range(2):
        proposed, changes = plan_joins(current, report, energy, protected=protected, skip=skip, spikes=spikes)
        if not changes:
            break
        f = target_for(proposed)
        try:
            preview = render_join_pcm(source,current,proposed,f)
        except ValueError as exc:
            history.append({'accepted':False, 'reason':str(exc)})
            break
        preview_ref, observed = measure(proposed,preview,comparison_basis=comparison_basis or ref)
        next_energy = weighted_frames(f, frames, rate, ffmpeg)
        pairs = {r['frame']:(matched_delta(energy,r),matched_delta(next_energy,r)) for r in cuts
                 if r['continuous_source'] and r['content']=='speech'}
        anchors = {point for change in changes for point in change['at']}
        spike_anchors = {change['spike']['frame'] for change in changes if 'spike' in change}
        spike_checks = [{**item, 'after_lufs': round(spike_level(next_energy, item['frames'],
                                                                item['voiced_mask']), 3)}
                        for item in spikes]
        interior_flags = interior.regressions(next_energy)
        regressions = {row['frame'] for row in interior_flags if row['blocking']}
        for k, (a, b) in pairs.items():
            if k in spike_anchors:
                if not acceptable_seam(a,b):
                    regressions.add(k)
            elif material_gap_growth(a,b) or (k in anchors and abs(b)>abs(a)+.20):
                regressions.add(k)
        regressions.update(row['frame'] for row in spike_checks if row['frame'] in spike_anchors
                           and row['before_lufs'] - row['after_lufs'] < .65)
        regressions.update(new_transition_clicks(source, f, sorted(anchors), rate))
        good_peak = observed['sample_peak_pass'] and observed['adjusted_true_peak_pass']
        improvement = sum(abs(pairs[k][0])-abs(pairs[k][1]) for k in anchors - spike_anchors)
        accepted = good_peak and not regressions and (improvement >= .20 or bool(spike_anchors))
        history.append({'accepted':accepted, 'anchors':sorted(anchors), 'recheck':preview_ref,
                        'new_jumps':sorted(regressions), 'peak_pass':good_peak,
                        'nearby_spikes':spike_checks,
                        'before_after':{str(k):[round(v,3) for v in pairs[k]] for k in sorted(anchors)}})
        if accepted:
            return proposed,(preview,preview_ref,observed),changes,history
        if not good_peak or not regressions:
            break
        pad = round(float(rate)*.4)
        skip.update(k for row in changes if any(f-pad<row['frames'][1] and row['frames'][0]<f+pad
                                                 for f in regressions) for k in row['at'])
    if spikes and not history:
        history.append({'accepted': False, 'nearby_spikes': spikes})
    elif spikes and 'nearby_spikes' not in history[-1]:
        history[-1]['nearby_spikes'] = spikes
    return current,measured,[],history


def apply_continuity_pass(current, measured, measure, target_for, *, ffmpeg, protected=(), comparison_basis=None):
    """Jointly plan short gains and accept the measured result as one pass."""
    pcm, ref, report = measured
    if not report.get('a1_join_support'):
        return current, measured, [], [], []
    source = bound_file(pcm)
    rate, frames = rate_of(current), current['main_frames']
    energy = weighted_frames(source, frames, rate, ffmpeg)
    audit = A1Continuity(current, report, energy, protected=protected)
    skip, history = set(), []
    for _ in range(3):
        proposed, changes, residual = audit.plan(current, skip=skip)
        if not changes:
            return current, measured, [], residual, history
        path = target_for(proposed)
        preview = render_join_pcm(source, current, proposed, path)
        output_ref, observed = measure(proposed, preview, comparison_basis=comparison_basis or ref)
        after = weighted_frames(path, frames, rate, ffmpeg)
        bad = set(audit.regressions(after))
        points = {f for row in changes for f in row['extent'] if 0 < f < frames}
        bad.update(new_transition_clicks(source, path, sorted(points), rate))
        for row in changes:
            if row['reason'] == 'short-peak':
                row['after_lu'] = round(audit.peak_excess(after,row),3)
            else:
                row['after_lu'] = round(abs(audit.junction_gap(after,row['frame'])),3)
            if abs(row['before_lu']) - row['after_lu'] < .35:
                bad.add(row['frame'])
        peak_ok = observed['sample_peak_pass'] and observed['adjusted_true_peak_pass']
        history.append({'accepted':peak_ok and not bad, 'changes':changes, 'new_jumps':sorted(bad),
                        'peak_pass':peak_ok,'recheck':output_ref})
        if peak_ok and not bad:
            for row in residual:
                row['after_lu'] = (round(audit.peak_excess(after,row),3) if row['reason']=='short-peak'
                                   else round(audit.junction_gap(after,row['frame']),3))
            return proposed, (preview,output_ref,observed), changes, residual, history
        if not peak_ok:
            # Positive corrections are the only ones that can raise the existing peak.
            rejected = {row['clip_start'] for row in changes if row['amount'] > 0}
        else:
            rejected = set()
        pad = round(float(rate)*.4)
        rejected.update(row['clip_start'] for row in changes if any(
            row['extent'][0]-pad <= f <= row['extent'][1]+pad for f in bad))
        if not rejected - skip:
            break
        skip.update(rejected)
    _, _, residual = audit.plan(current, skip=audit.clips)
    return current, measured, [], residual, history


def apply_ending_pass(current, measured, measure, target_for, *, ffmpeg, protected=(), comparison_basis=None):
    """Accept grouped ending curves after checking the rendered PCM."""
    pcm, ref, report = measured
    if not report.get('a1_join_support'):
        return current, measured, [], []
    rate, frames = rate_of(current), current['main_frames']
    source = bound_file(pcm)
    prior = weighted_frames(source, frames, rate, ffmpeg)
    audit = A1Continuity(current, report, prior, protected=protected)
    width = max(1,round(.08*float(rate)))
    skip, history = set(), []
    for _ in range(3):
        proposed, edits = plan_endings(current, audit, skip=skip)
        if not edits:
            break
        path = target_for(proposed)
        preview = render_join_pcm(source,current,proposed,path)
        next_ref, observed = measure(proposed,preview,comparison_basis=comparison_basis or ref)
        result = weighted_frames(path,frames,rate,ffmpeg)
        bad = set(ending_regressions(audit,result,edits))
        points = {f for edit in edits for extent in edit['changes'] for f in extent if 0 < f < frames}
        bad.update(new_transition_clicks(source,path,sorted(points),rate))
        for edit in edits:
            a,b = edit['frames']
            edit['after_lufs'] = round(ending_peak_level(result,a,b,width),3)
            if edit['before_lufs']-edit['after_lufs'] < .45:
                bad.add(edit['frame'])
        peak_ok = observed['sample_peak_pass'] and observed['adjusted_true_peak_pass']
        history.append({'accepted':peak_ok and not bad,'changed_endings':len(edits),'new_jumps':sorted(bad),
                        'peak_pass':peak_ok,'recheck':next_ref})
        if peak_ok and not bad:
            return proposed, (preview,next_ref,observed), edits, history
        blocked = {a for edit in edits for a,b in edit['changes']
                   if any(a-width<=f<=b+width for f in bad)}
        if not peak_ok or not blocked - skip:
            break
        skip.update(blocked)
    return current, measured, [], history


def volume_stage(rt,snapshot,review_path, *, restored_audio=(), handoff=None, source_reference=None):
    clips = sorted((r for r in snapshot['tracks']['audio'] if r['track']==1),key=lambda r:r['start'])
    turns = resolve_turns(snapshot, handoff=handoff, source_reference=source_reference)
    field_kinds = field_clip_kinds(snapshot, restored_audio=restored_audio, source_reference=source_reference)
    restored_items = restored_audio.values() if isinstance(restored_audio, dict) else restored_audio
    excluded = [[int(frame),int(frame)+row['duration']] for frame,row in snapshot.get('markers',{}).items()
                if row['color']=='Green' and set(row.get('note','').split('；')) &
                {'laughter','applause','chanting','interaction'}]
    for restored in restored_items:
        excluded.extend([r['start'],r['end']] for r in clips
                        if r['path']==restored['path'] and r['src'] < restored['src']+restored['end']-restored['start']
                        and restored['src'] < r['src']+r['end']-r['start'])
    excluded.sort()

    def measure_levels(candidate, a1, *, adjusted=True, comparison_basis=None):
        with obs.clock(rt.attempt, 'volume_a1_measure_seconds'):
            options = {'excluded':excluded} if excluded else {}
            if turns:
                options['speaker_turns'] = turns
            return measure_a1_level(rt, candidate, a1, adjusted=adjusted, comparison_basis=comparison_basis, **options)

    def target_for(candidate):
        return rt.run/'pcm'/candidate['fingerprint']/'A1.wav'

    def check_level(candidate, *, adjusted, comparison_basis=None):
        with obs.clock(rt.attempt, 'volume_a1_pcm_seconds'):
            a1 = render_pcm(rt, candidate, 1, target_for(candidate))
        ref, levels = measure_levels(candidate, a1, adjusted=adjusted, comparison_basis=comparison_basis)
        rt.attempt.setdefault('volume_checks', []).append({
            'adjusted': adjusted,
            'sample_peak_dbfs': levels['metrics']['sample_peak_dbfs'],
            'true_peak_dbtp': levels['metrics']['true_peak_dbtp'],
        })
        return a1, ref, levels

    def preview_level(before, source, candidate, *, comparison_basis):
        with obs.clock(rt.attempt, 'volume_a1_pcm_seconds'):
            a1 = render_join_pcm(bound_file(source), before, candidate, target_for(candidate).with_name('A1-level.wav'))
        return a1, lambda: measure_levels(candidate, a1, comparison_basis=comparison_basis)

    try:
        a1, initial_ref, levels = check_level(snapshot, adjusted=False)
    except ImportError as exc:
        raise Pending(review_path, f'本机 A1 VAD 缺少依赖：{exc}', kind='pending-local-dependency') from exc
    review = load(review_path) if review_path.is_file() else {}
    review_status = 'absent'
    if review:
        if (review.get('candidate_fingerprint') == snapshot['fingerprint']
                and review.get('handoff_id') == rt.state['binding']['handoff_id']):
            review_status = 'bound'
        else:
            review = {}
            review_status = 'ignored-stale'
    uneven = levels['speech_distribution']['uneven_review_trigger']
    bound = review.get('measurement_sha256') == initial_ref['sha256'] and bool(review.get('evidence'))
    if review and not bound:
        review = {}
        review_status = 'ignored-stale'
    human = bound and review.get('verification_method') in ('human_audition','human_listening')
    gains = review.get('gains_db', {})
    manual = review.get('gain_regions', [])
    automatic, assessed, passes = [], [], []
    initial_levels = levels
    before_pcm = a1
    measured_ref = initial_ref
    use_auto = review.get('use_recommended_auto_gains', not human) is True
    join_changes, join_history, join_review = [], [], []
    continuity_changes, continuity_review, continuity_history = [], [], []
    ending_changes, ending_history = [], []
    field_changes, field_history = [], []
    leveled_pcm = a1
    if use_auto:
        balanced = balance_a1(snapshot, (a1, initial_ref, levels), check_level, gains=gains, manual=manual,
                              protected=excluded, ffmpeg=rt.render_environment['ffmpeg']['path'],
                              use_join_curves=True, preview_level=preview_level)
        after, changed = balanced['snapshot'], balanced['changes']
        automatic, assessed, passes = balanced['automatic'], balanced['assessed'], balanced['passes']
        if passes and passes[-1]['accepted']:
            assessed.extend({'frames':[frame,frame+1], 'measurement':'peak-limited-change',
                             'needs_audition':True} for frame in passes[-1].get('peak_limited_review', ()))
            assessed.extend({**dip, 'measurement':'rollback-sustained-loss', 'needs_audition':True}
                            for dip in passes[-1].get('rollback_dips', ()))
        a1, measured_ref, levels = balanced['pcm'], balanced['ref'], balanced['levels']
        leveled_pcm = a1
        before_joins = join_candidates(levels)
        manual_frames = [row['frames'] for row in manual]
        manual_frames += [[r['start'],r['end']] for r in clips if str(r['start']) in gains]
        after, (a1, measured_ref, levels), join_changes, join_history = apply_join_pass(
            after, (a1,measured_ref,levels), measure_levels,
            lambda candidate: target_for(candidate).with_name('A1-join.wav'),
            ffmpeg=rt.render_environment['ffmpeg']['path'], protected=[*excluded,*manual_frames],
            comparison_basis=initial_ref)
        join_check = join_history[-1] if join_history else {}
        observed_pairs = join_check.get('before_after', {}) if join_changes else {}
        for spike in join_check.get('nearby_spikes', ()):
            final = spike.get('after_lufs', spike['before_lufs']) if join_changes else spike['before_lufs']
            if final - spike['reference_lufs'] >= 2.:
                join_review.append({**spike, 'after_lufs': final, 'reason': 'nearby-speech-spike'})
        for row in before_joins:
            f = row['frame']
            _, remaining = observed_pairs.get(str(f), (row['delta_lu'], row['delta_lu']))
            if material_gap_growth(row['without_gain_delta_lu'], remaining):
                join_review.append({'frame':f, 'before_lu':row['delta_lu'], 'after_lu':remaining,
                                    'without_gain_delta_lu':row['without_gain_delta_lu']})
        after, (a1, measured_ref, levels), continuity_changes, continuity_review, continuity_history = (
            apply_continuity_pass(after, (a1,measured_ref,levels), measure_levels,
                                  lambda candidate: target_for(candidate).with_name('A1-continuity.wav'),
                                  ffmpeg=rt.render_environment['ffmpeg']['path'],
                                  protected=[*excluded,*manual_frames], comparison_basis=initial_ref))
        after, (a1, measured_ref, levels), ending_changes, ending_history = (
            apply_ending_pass(after, (a1,measured_ref,levels), measure_levels,
                              lambda candidate: target_for(candidate).with_name('A1-ending.wav'),
                              ffmpeg=rt.render_environment['ffmpeg']['path'],
                              protected=[*excluded,*manual_frames], comparison_basis=initial_ref))
        after, (a1, measured_ref, levels), field_changes, field_history = (
            apply_field_audio(after, (a1,measured_ref,levels), measure_levels,
                              lambda candidate: target_for(candidate).with_name('A1-field.wav'),
                              field_kinds=field_kinds, ffmpeg=rt.render_environment['ffmpeg']['path'],
                              fixed=manual_frames, comparison_basis=initial_ref,
                              click_check=new_transition_clicks))
    else:
        after, changed = with_a1_gains(snapshot, gains, manual)
    adjusted = after['fingerprint'] != snapshot['fingerprint']
    observed = review.get('observed', {})
    local_candidates = list(initial_levels['local_candidates'])
    for row in review.get('speech_review_ranges', []):
        start, end = row['frames']
        reason = row['reason']
        require(type(start) is int and type(end) is int and 0 <= start < end <= snapshot['main_frames']
                and reason in ('across-speech-trend', 'speaker-change', 'speech-level'),
                'Invalid additional A1 speech review range')
        candidate_id = f'{reason}:{start}-{end}'
        if all(item['id'] != candidate_id for item in local_candidates):
            local_candidates.append({'id': candidate_id, 'frames': [start, end], 'reason': reason})
    items = [{'id':'A1-level', 'measurement':initial_ref, 'segments':initial_levels['speech_segments'],
              'local_candidates':local_candidates,'recommended_auto_gains':{'auto_gain_regions':automatic}}]
    if handoff is not None:
        handoff_notes = extract_handoff_review_notes(handoff, snapshot)
        if handoff_notes['rate_review_items']:
            items[0]['rough_cut_rate_review_items'] = handoff_notes['rate_review_items']
    auditioned = (bound and observed.get('uneven_regions_auditioned') is True
                  and review.get('level_decision') ==
                  ('locally_adjusted_and_remeasured' if adjusted else 'natural_dynamics_accepted'))
    local_decisions = review.get('local_decisions') or []
    local_auditioned = bound and bool(local_candidates) and local_review_complete(local_candidates, local_decisions)
    chosen_adjustments = {row['id'] for row in local_decisions
                          if isinstance(row, dict) and 'id' in row and row.get('result') == 'adjust'}
    if not adjusted and chosen_adjustments.intersection(item['id'] for item in local_candidates):
        items[0]['pcm'] = a1
        raise Pending(review_path, 'Apply the selected gain adjustments on A1', items)
    if human and ((uneven and not auditioned) or (local_candidates and not local_auditioned)):
        items[0]['pcm'] = a1
        raise Pending(review_path, 'Listen to the flagged A1 speech with adjacent context '
                      'and record the gain decision before continuing', items)
    comparisons = []
    verified_gains = []
    checked_edges = []
    if adjusted:
        if not bound and not automatic and not join_changes and not continuity_changes and not ending_changes and not field_changes:
            raise Pending(review_path, 'Bind the local gain decision to the current A1 measurement', items)
        if not use_auto:
            a1, measured_ref, levels = check_level(after, adjusted=True, comparison_basis=initial_ref)
            leveled_pcm = a1
        gain_candidates = [{'id':f'gain:{a}-{b}','reason':'speech-level','frames':[a,b]}
                           for a,b in (r['frames'] for r in changed)]
        comparisons = compare_local_levels(initial_levels, levels, [*local_candidates,*gain_candidates])
        if automatic or not human:
            rate = rate_of(snapshot)
            _, energy = frame_stats(bound_file(before_pcm),snapshot['main_frames'],rate)
            _, final_energy = frame_stats(bound_file(leveled_pcm),snapshot['main_frames'],rate)
            for change in changed:
                a,b = change['frames']
                before_rms = float(energy[a:b].mean())
                after_rms = float(final_energy[a:b].mean())
                delta = change['after_db']-change['before_db']
                observed_db = 10*math.log10(max(after_rms,1e-20)/max(before_rms,1e-20))
                verified_gains.append({**change,'measured_change_db':round(observed_db,3),
                                       'verified': before_rms <= 1e-20 or abs(delta-observed_db)<.35})
            edges = sorted({at for change in changed for at in change['frames'] if 0<at<snapshot['main_frames']})
            checked_edges = check_gain_edges(bound_file(before_pcm),bound_file(leveled_pcm),edges,rate,changed)
    if not levels['sample_peak_pass'] or not levels['adjusted_true_peak_pass']:
        raise Pending(review_path, 'A1 峰值超限，请核对受影响区间并补充局部增益',
                      [{**items[0],'pcm':a1,'final_measurement':measured_ref,'applied_gains':changed}])
    if adjusted:
        worsened = [row['id'] for row in comparisons if row['trend_worsened'] and row['id'] in chosen_adjustments]
        adjusted_candidates = {row['id']: row for row in [*local_candidates, *levels['local_candidates']]}
        approvals = [row for row in (review.get('adjusted_local_decisions') or [])
                     if isinstance(row, dict) and row.get('result') == 'keep']
        adjusted_item = {'id': 'A1-adjusted', 'measurement': measured_ref, 'pcm': a1,
                         'local_candidates': list(adjusted_candidates.values()),
                         'same_window_comparisons': comparisons, 'worsened_trends': worsened,
                         'turn_comparisons': levels.get('a1_turn_comparisons', [])}
        if worsened:
            raise Pending(review_path, 'Revise A1 gains where the matched-window speech trend worsened', [adjusted_item])
        if human and not (review.get('adjusted_measurement_sha256') == measured_ref['sha256']
                and all(observed.get(k) is True for k in ('adjusted_distribution_remeasured','sync_verified','cut_joints_auditioned'))
                and (not levels['speech_distribution']['uneven_review_trigger']
                     or observed.get('uneven_regions_auditioned') is True)
                and local_review_complete(adjusted_candidates.values(), approvals)):
            raise Pending(review_path, 'Verify the adjusted A1 with the same speech windows and listen through the joints',
                          [adjusted_item])
    if any(not item['verified'] for item in verified_gains):
        raise Pending(review_path, 'A1 增益写入后的原位音频复测不符',
                      [{'measurement':measured_ref,'gain_readback':verified_gains,'pcm':a1}])
    with obs.clock(rt.attempt, 'volume_final_audio_report_seconds'):
        report, tracks = audio_report(rt, after, a1=a1)
    ref=rt.snapshot('5.10-volume',after)
    voice_comparisons = levels.get('a1_voice_comparisons', [])
    final_candidates = levels.get('local_candidates', [])
    voice_reviews = levels.get('a1_voice_candidates', [])
    gain_edge_reviews = [row for row in checked_edges if row['needs_audition']]
    unresolved_quiet = unresolved_quiet_speech_clips(levels, rate=float(rate_of(after)))
    decision_data = {'before':initial_ref, 'after':measured_ref, 'gains':changed,
                     'audition_review':rt.ref(review_path) if auditioned or local_auditioned else None,
                     'cut_joints':levels['cut_joints'], 'same_window_comparisons':comparisons,
                     'gain_source':'automatic' if automatic or join_changes or continuity_changes or ending_changes or field_changes else 'bound-review' if adjusted else 'unchanged',
                     'machine_review_status':'measured',
                     'human_audition_status':'reviewed' if human else 'not-listened',
                     'a1_audition_due':not human and bool(local_candidates or final_candidates or changed or join_changes or join_review or continuity_changes or continuity_review or ending_changes or field_changes or uneven or
                                          gain_edge_reviews or unresolved_quiet or
                                          not assessed or any(row['needs_audition'] for row in assessed)),
                     'unresolved_quiet_speech_clips':unresolved_quiet,
                     'speech_regions_reviewed':assessed, 'auto_gain_regions':automatic,
                     'voice_comparisons':voice_comparisons,
                     'turn_comparisons':levels.get('a1_turn_comparisons', []),
                     'clip_coverage':len(levels.get('a1_clip_measurements', [])),
                     'cut_coverage':len(levels.get('a1_cut_measurements', [])),
                     'cut_comparisons':levels.get('a1_cut_comparisons', []),
                     'balance_passes':passes, 'short_join_curves':join_changes, 'short_join_checks':join_history,
                     'unresolved_short_joins':join_review if use_auto else join_candidates(levels),
                     'continuity_curves':continuity_changes,'continuity_checks':continuity_history,
                     'continuity_review':continuity_review,
                     'ending_curves':ending_changes,'ending_checks':ending_history,
                     'field_audio_changes':field_changes,'field_audio_checks':field_history,
                     'remaining_balance_candidates':levels.get('a1_balance_candidates', []),
                     'local_voice_review_zones':group_local_candidates(voice_reviews, rate_of(snapshot),
                                                                       merge_gap_seconds=.25),
                     'gain_readback':verified_gains,'gain_edges':checked_edges,
                     'volume_review_status':review_status}
    decision=rt.run/'volume'/f'decision-{obs.digest(decision_data)}.json'
    adopt(decision, decision_data)
    return {'snapshot':ref,'audio':rt.ref(report),'tracks':tracks,'sound_level':measured_ref,
            'volume_decision':rt.ref(decision),
            'files':[ref,rt.ref(report),initial_ref,measured_ref,rt.ref(decision),levels['vad_report'],
                     levels['measurement_metadata'],*tracks.values()]}


def new_transition_clicks(before, after, frames, rate):
    """Identify newly isolated sample discontinuities in the actual PCM."""
    import numpy as np
    suspect = []
    with wave.open(str(before),'rb') as source, wave.open(str(after),'rb') as adjusted:
        for frame in frames:
            position = sample(frame,rate)
            jumps = []
            for pcm in (source, adjusted):
                span = min(48, position, pcm.getnframes()-position)
                if span < 2:
                    continue
                pcm.setpos(position-span)
                block = np.frombuffer(pcm.readframes(2*span),dtype='<i4').reshape(-1,2)
                slopes = np.abs(np.diff(block.astype(float),axis=0)).max(axis=1) / 2**31
                center = span-1
                adjacent = max(slopes[:center].max(), slopes[center+1:].max())
                jumps.append((slopes[center],adjacent))
            if len(jumps)==2:
                (old,_), (actual,nearby) = jumps
                if actual > max(.004, old+.002, nearby*1.25):
                    suspect.append(frame)
    return suspect


def check_gain_edges(before, after, frames, rate, changes):
    from struct import unpack

    factors = {edge:[1.0,1.0] for edge in frames}
    for row in changes:
        a,b = row['frames']
        scale = 10**((row['after_db']-row['before_db'])/20)
        if a in factors:
            factors[a][1] = scale
        if b in factors:
            factors[b][0] = scale
    result = []
    with wave.open(str(before),'rb') as original, wave.open(str(after),'rb') as adjusted:
        for frame in frames:
            position = sample(frame,rate)-1
            jumps = []
            for pcm in (original,adjusted):
                pcm.setpos(position)
                ax,ay,bx,by = unpack('<4i', pcm.readframes(2))
                jumps.append(((bx-ax)/2**31,(by-ay)/2**31))
            scale = min(factors[frame])
            step = max(abs(y-x*scale) for x,y in zip(*jumps))
            result.append({'frame':frame,'gain_step_fs':round(step,6),'needs_audition':step>.004})
    return result


def with_a1_gains(snapshot, gains, regions):
    clips = [r for r in snapshot['tracks']['audio'] if r['track']==1]
    starts = {str(r['start']):r for r in clips}
    require(set(gains)<=starts.keys(),'Gain review references unknown A1 clip')
    changes = [(starts[k]['start'],starts[k]['end'],v) for k,v in gains.items()]
    for row in regions:
        a,b=row['frames']
        require(type(a) is int and type(b) is int and 0<=a<b<=snapshot['main_frames'],
                'Invalid local A1 gain range')
        changes.append((a,b,row['gain_db']))
    if not changes:
        return snapshot, []
    for _,_,gain in changes:
        require(type(gain) in (int,float) and math.isfinite(gain),'Invalid A1 gain')
    changes.sort()
    require(all(x[1]<=y[0] for x,y in zip(changes,changes[1:])),'Overlapping A1 gains')
    after=deepcopy(snapshot)
    audio=[]
    receipt=[]
    for clip in after['tracks']['audio']:
        if clip['track']!=1:
            audio.append(clip)
            continue
        start,end=clip['start'],clip['end']
        local=[(max(a,start),min(b,end),gain) for a,b,gain in changes if a<end and start<b
               and gain!=clip.get('gain_db',0)]
        edges=sorted({start,end,*[f for a,b,_ in local for f in (a,b)]})
        for a,b in zip(edges,edges[1:]):
            part=dict(clip,start=a,end=b)
            if a!=start or b!=end:
                part['src']=clip['src']+a-start
                if 'source_end' in part:
                    part['source_end']=part['src']+b-a
                require(not clip.get('fade_in_frames') and not clip.get('fade_out_frames'),
                        'Local gain split crosses an existing fade')
            for x,y,gain in local:
                if (x,y)==(a,b):
                    part['gain_db']=gain
                    receipt.append({'frames':[a,b],'before_db':clip.get('gain_db',0),'after_db':gain})
            audio.append(part)
    after['tracks']['audio']=audio
    if regions and receipt:
        for clip in after['tracks']['video']:
            if clip['track']==1:
                clip['audio_links'] = contained_audio_links(clip, audio)
    return rebind(after),receipt


def silence_stage(rt,handoff,course,process,snapshot,tracks,review_path,approval_path,*,restored=None,
                  handoff_path=None,preferences_path=None,auto_apply_preferences=False):
    try:
        with obs.clock(rt.attempt, 'silence_candidates_seconds'):
            scan_path, speech = speech_scan(rt, snapshot, tracks['A1'])
    except ImportError as exc:
        raise Pending(review_path, f'本机 A1 VAD 缺少依赖：{exc}', kind='pending-local-dependency') from exc
    scan_ref = rt.ref(scan_path)
    source_reference = load(bound_file(process['source_reference']))
    events = return_events(snapshot, handoff, source_reference)
    restored_audio = (restored or {}).get('restored_audio') or {}
    restored_spans = []
    restored_event_ids = set()
    skipped_outro_ids = set()
    if restored and restored.get('restore'):
        restore_receipt = load(bound_file(restored['restore']))
        skipped_outro_ids.update(restore_receipt.get('skipped_legacy_outro_inserts') or ())
        kind_by_id = {row['event_id']: row['kind'] for row in source_reference['restoration_required']}
        for event_id, rec in (restore_receipt.get('component_readback') or {}).items():
            frames = rec.get('frames')
            if isinstance(frames, list) and len(frames) == 2 and frames[0] < frames[1]:
                restored_spans.append({
                    'event_id': event_id,
                    'kind': kind_by_id.get(event_id, 'insert'),
                    'frames': [int(frames[0]), int(frames[1])],
                })
                restored_event_ids.add(event_id)
    route_cat = resolve_category(handoff, course).get('category')
    if is_outro_required(route_cat, handoff, course):
        skipped_outro_ids.update(legacy_lotus_outro_insert_ids(handoff))
    if skipped_outro_ids:
        events = [ev for ev in events if ev.get('event_id') not in skipped_outro_ids]
    reservations = []
    for event in source_reference['restoration_required']:
        if event['event_id'] in restored_event_ids or event['event_id'] in skipped_outro_ids:
            continue
        segment = next(row for row in handoff['segments'] if row['ordinal'] == event['ordinal'])
        returned = bound_file(segment['video'])
        a, b = event['return_frames']
        windows = []
        for clip in snapshot['tracks']['video']:
            if clip['track'] != 1 or not clip.get('path') or Path(clip['path']).resolve() != returned:
                continue
            left = max(a, clip['src'])
            right = min(b, clip['src'] + clip['end'] - clip['start'])
            if left < right:
                base = clip['start'] - clip['src']
                windows.append([left + base, right + base])
        if b > a:
            require(sum(right - left for left, right in windows) == b - a,
                    '现场声回接预留范围未完整映射当前回片')
            reservations.extend(windows)
    ledger_ref = rt.ref(build_speech_ledger(rt.run, handoff))
    ledger = load(bound_file(ledger_ref))
    pref_file, pref_data = (
        load_course_preferences(handoff, handoff_path, explicit_path=preferences_path)
        if (handoff_path or preferences_path) else (None, None)
    )
    pref_ref = rt.ref(pref_file) if pref_file is not None else None
    deleted_groups = deleted_rough_group_ids(pref_data)
    all_groups = rough_cue_audio(ledger, handoff, snapshot, restored_audio=restored_audio)
    content_deletions = resolve_content_deletion_spans(pref_data, all_groups) if deleted_groups else []
    if skipped_outro_ids:
        content_deletions = [*content_deletions, *resolve_legacy_outro_deletion_spans(handoff, source_reference, snapshot)]
    groups = [g for g in all_groups if g['cue_id'] not in deleted_groups] if deleted_groups else all_groups
    del_receipt_path = rt.run / 'integrity' / 'human-content-deletions.json'
    if deleted_groups and pref_ref is not None:
        del_receipt_path.parent.mkdir(parents=True, exist_ok=True)
        obs.atomic(del_receipt_path, {
            'handoff_id': handoff['handoff_id'],
            'approved_by_human': True,
            'preferences_ref': pref_ref,
            'deleted_rough_groups': sorted(deleted_groups),
            'content_deletions': content_deletions,
        })
    elif del_receipt_path.is_file():
        del_receipt_path.unlink(missing_ok=True)
    _, isolated = speech_frames(snapshot, speech)
    candidates = [{'id': 'a1-silence', 'policy': SILENCE_POLICY, 'speech_scan': scan_ref,
                   'snapshot': rt.snapshot('5.2-silence-input', snapshot), 'tracks': tracks,
                   'known_green_events': events, 'source_reference': process['source_reference'],
                   'restored_spans': restored_spans,
                   'isolated_samples': isolated, 'vad_sample_rate': VAD_RATE,
                   'speech_ledger': ledger_ref, 'rough_cue_audio': groups,
                   'frames': [0, snapshot['main_frames']],
                   'last_subtitle_end': max((r['end'] for r in snapshot['tracks']['subtitle']), default=0)}]
    handoff_notes = extract_handoff_review_notes(handoff, snapshot)
    if handoff_notes['protected_audio_hints']:
        candidates[0]['rough_cut_protected_audio_hints'] = handoff_notes['protected_audio_hints']
    review = rt.review(review_path, snapshot, candidates)
    reviewed_scan = review.get('a1_speech_scan') or {}
    if (review.get('policy') not in SILENCE_REVIEW_POLICIES
            or reviewed_scan.get('sha256') != scan_ref['sha256']
            or Path(reviewed_scan.get('path', '')).resolve() != scan_path.resolve()
            or review.get('protection_scan_complete') is not True or not review.get('protection_evidence')
            or review.get('green_boundaries_checked') is not True
            or not all(row.get('boundary_evidence') and
                       all(row['boundary_evidence']!=event['evidence'] for event in events)
                       for row in review.get('protected',[]))):
        raise Pending(review_path, '须绑定同版 A1 VAD，逐个核定绿标事件边界', candidates, 'needs-evidence')

    with obs.clock(rt.attempt, 'silence_plan_seconds'):
        try:
            marked, plan = silence_plan(snapshot, speech, review, events, rough_groups=groups,
                                        restore_reservations=reservations, restored_spans=restored_spans,
                                        content_deletions=content_deletions)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Pending(review_path, str(exc), candidates, 'needs-evidence') from exc
        if plan['checks']['tail_candidates'] and not (
                review.get('tail', {}).get('target_content_complete') is True
                and review['tail'].get('evidence')):
            raise Pending(review_path, '请核对片尾原画原声、译文完整性和保留事件',
                          [{**candidates[0], 'tail_candidates': plan['checks']['tail_candidates']}], 'needs-evidence')
        marked = rebind(marked)
        proposed_mark_ref = rt.snapshot('5.5-marked-proposed', marked)
        require_audit(rt.run, handoff, marked, cuts=plan['remove_frames'])

        route = resolve_category(handoff, course)
        category = route.get('category') if route.get('category') in ('lecture', 'qa', 'course') else None
        axis_name = comparison_axis_name(handoff['language'], category)
        rate = rate_of(marked)
        settings = marked.get('settings') or {}
        width = int(settings.get('timelineResolutionWidth') or 1920)
        height = int(settings.get('timelineResolutionHeight') or 1080)
        c_binding = course_preference_binding(handoff)
        pref_default = str(default_preferences_path(handoff_path)) if handoff_path else None
        raw_cuts = [list(pair) for pair in plan['remove_frames']]
        annotated_raw = annotate_cut_slots(
            raw_cuts, rough_groups=groups, restored_spans=restored_spans,
            snapshot=marked, handoff=handoff, source_reference=source_reference,
        )
        pref_excluded = []
        pref_actions = []
        if pref_data is not None:
            effective_proposed, pref_excluded, pref_actions = apply_preferences_to_cuts(annotated_raw, pref_data)
            annotated_effective = annotate_cut_slots(
                effective_proposed, rough_groups=groups, restored_spans=restored_spans,
                snapshot=marked, handoff=handoff, source_reference=source_reference,
            )
        else:
            effective_proposed = raw_cuts
            annotated_effective = annotated_raw

        cut_items = [
            {
                **row,
                'duration_frames': row['frames'][1] - row['frames'][0],
                'duration_seconds': round(float((row['frames'][1] - row['frames'][0]) / rate), 3),
            }
            for row in annotated_effective
        ]
        comparison_packet = {
            'policy': SILENCE_GATE_POLICY,
            'handoff_id': handoff['handoff_id'],
            'language': handoff['language'],
            'language_code': handoff['language_code'],
            'content_category': category,
            'course_binding': c_binding,
            'default_preferences_path': pref_default,
            'axis_name': axis_name,
            'dimensions': [width, height],
            'marked_snapshot': proposed_mark_ref,
            'marked_fingerprint': marked['fingerprint'],
            'proposed_cuts': [list(pair) for pair in effective_proposed],
            'raw_proposed_cuts': raw_cuts,
            'cut_items': cut_items,
            'preferences_applied': {
                'preferences_ref': pref_ref,
                'source_language': pref_data.get('source_language') if pref_data else None,
                'actions': pref_actions,
                'excluded_cuts': pref_excluded,
            } if pref_data is not None else None,
            'a1_speech_scan': scan_ref,
            'protection_review': rt.ref(review_path),
            'approval_path': str(approval_path),
        }
        packet_path = rt.run / 'silence' / 'comparison-packet.json'
        obs.atomic(packet_path, comparison_packet)
        packet_ref = rt.ref(packet_path)

        gate_item = {
            'id': 'human-silence-comparison-review',
            'policy': SILENCE_APPROVAL_POLICY,
            'axis_name': axis_name,
            'comparison_packet': packet_ref,
            'marked_fingerprint': marked['fingerprint'],
            'approval_path': str(approval_path),
            'proposed_cut_count': len(cut_items),
            'proposed_cut_frames': sum(row['duration_frames'] for row in cut_items),
            'proposed_cuts': cut_items,
            'preferences_applied': comparison_packet['preferences_applied'],
            'import_command': f'python -X utf8 scripts/fine_review_resolve.py --silence-comparison "{packet_path}"',
            'approve_command': f'python -X utf8 scripts/fine_review_resolve.py --approve-silence "{packet_path}"',
        }
        if not approval_path.is_file() and auto_apply_preferences:
            require(pref_data is not None and pref_ref is not None,
                    '启用 --auto-apply-preferences 需要同课已人工签发的 silence-preferences.json（请先人工审阅至少一个语种的静音对照轴）')
            auto_approval = {
                'policy': SILENCE_APPROVAL_POLICY,
                'handoff_id': handoff['handoff_id'],
                'marked_fingerprint': marked['fingerprint'],
                'comparison_packet': packet_ref,
                'comparison_packet_sha256': packet_ref['sha256'],
                'preferences_ref': pref_ref,
                'approved_by_human': True,
                'reviewed_by': pref_data.get('reviewed_by') or 'human-editor',
                'review_note': (
                    f"自动套用同课 {pref_data.get('source_language', '')} 人工静音偏好"
                    f"（保留/微调 {len(pref_actions)} 处，剩余待删 {len(effective_proposed)} 处）"
                ),
                'source': 'course-silence-preferences-auto',
                'proposed_cut_count': len(raw_cuts),
                'approved_cut_count': len(effective_proposed),
                'approved_cuts': [list(pair) for pair in effective_proposed],
                'excluded_cuts': pref_excluded,
                'applied_preferences': pref_actions,
            }
            approval_path.parent.mkdir(parents=True, exist_ok=True)
            obs.atomic(approval_path, auto_approval)
        if not approval_path.is_file():
            pref_hint = (
                f"（已按同课 {pref_data.get('source_language', '')} 偏好预应用 {len(pref_actions)} 处修改；如需免停顿直接套用偏好放行，可加 --auto-apply-preferences）"
                if pref_data is not None else ''
            )
            raise Pending(
                approval_path,
                f'请先在达芬奇生成并人工审阅 {axis_name}（共 {len(cut_items)} 处待删静音）{pref_hint}，'
                '确认刀口并通过 --approve-silence 写入人工批准回执后再执行 5.6 删静音及后续步骤',
                [gate_item],
                kind='waiting-human',
            )
        try:
            approval_data = load(approval_path)
            approved_cuts, excluded_cuts = validate_human_silence_approval(
                approval_data,
                handoff_id=handoff['handoff_id'],
                marked_fingerprint=marked['fingerprint'],
                packet_ref=packet_ref,
                proposed_cuts=raw_cuts,
                course_binding=c_binding,
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Pending(
                approval_path,
                f'人工静音刀口审核回执未通过校验：{exc}',
                [{**gate_item, 'validation_error': str(exc)}],
                kind='waiting-human',
            ) from exc

    with obs.clock(rt.attempt, 'silence_apply_seconds'):
        marked, plan = apply_approved_cuts(marked, plan, approved_cuts, excluded_cuts)
        marked = rebind(marked)
        mark_ref = rt.snapshot('5.5-marked', marked)
        require_audit(rt.run,handoff,marked,cuts=plan['remove_frames'])
        after = apply_blue(marked, plan)
    with obs.clock(rt.attempt, 'silence_verify_seconds'):
        ref = rt.snapshot('5.6-ripple', after)
        actual = load(bound_file(ref))
        readback = rough_cue_audio(ledger, handoff, actual, restored_audio=restored_audio,
                                   deleted_rough_groups=deleted_groups)
        for before, current in zip(groups, readback, strict=True):
            expected = [mapped(frame, plan['remove_frames']) for frame in before['frames']]
            require(current['frames'] == expected,
                    f"粗剪字幕 {before['cue_id']} 合拢后 A1 帧位不符，预期 {expected}，实际 {current['frames']}")
        plan['checks']['speech_ledger'] = ledger_ref
        plan['checks']['rough_cue_audio_after'] = readback
        if plan['predicted']:
            require(all(actual[k] == v for k, v in plan['predicted'].items()), 'Actual ripple timeline differs')
    post_restore_entries = []
    if restored and restored.get('restore'):
        pre_rec = load(bound_file(restored['restore']))
        pre_rb = pre_rec.get('component_readback') or {}
        for entry in pre_rec.get('entries') or []:
            rb = pre_rb.get(entry['event_id'])
            if rb:
                na = mapped(rb['frames'][0], plan['remove_frames'])
                nb = mapped(rb['frames'][1], plan['remove_frames'])
                post_restore_entries.append({**entry, 'frame': na, 'end': nb})
    result = {**plan, 'applied': True, 'a1_speech_scan': scan_ref, 'review': rt.ref(review_path),
              'comparison_packet': packet_ref, 'human_approval': rt.ref(approval_path),
              'post_edit_snapshot': ref, 'marked_snapshot': mark_ref,
              'observed_short_shots': scan_short_shots(actual, handoff, process, main_end=actual['main_frames'],
                                                       provenance=PROVENANCE, restored=post_restore_entries),
              'status': 'ripple-applied' if plan['remove_frames'] else 'no-auto-eligible-blue',
              'render_verification': 'pending until approved render'}
    plan_path = rt.run / 'silence' / f'applied-{obs.digest(result)}.json'
    adopt(plan_path, result)
    return {'snapshot': ref, 'blue_plan': rt.ref(plan_path), 'comparison_packet': packet_ref,
            'human_approval': rt.ref(approval_path),
            'files': [proposed_mark_ref, mark_ref, ref, rt.ref(plan_path), packet_ref,
                      rt.ref(approval_path), scan_ref, *plan['checks']['pending_sound_evidence']]}


def restore_stage(rt,handoff,course,snapshot,process,review_path,subtitle_selection):
    from fine_source_reference import POLICY
    reference = load(bound_file(process['source_reference']))
    require(reference.get('policy') == POLICY and reference.get('handoff_id') == handoff['handoff_id'],
            '5.7 须采用同版 v4 原画对应和恢复清单')
    route = resolve_category(handoff, course)
    skipped_outro_ids = (
        set(legacy_lotus_outro_insert_ids(handoff))
        if is_outro_required(route.get('category'), handoff, course)
        else set()
    )
    required = [row for row in reference['restoration_required'] if row['event_id'] not in skipped_outro_ids]
    items=[{**row, 'id':row['event_id'], 'reason':'核查当前轴恢复位置及两侧实际发声、画面'} for row in required]
    review = rt.review(review_path,snapshot,items) if required else {'boundaries': {}}
    try:
        boundaries = {k: v for k, v in review['boundaries'].items() if k not in skipped_outro_ids}
        require(set(boundaries) == {row['event_id'] for row in required}, '恢复事件审查不完整')
        inserts = [row for row in handoff['inserts']
                   if row['event_id'] in boundaries and row['event_id'] not in skipped_outro_ids]
        insert_ids = {row['event_id'] for row in inserts}
        entries = []
        if inserts:
            filtered = rt.run/'restore'/f'insert-review-{obs.digest(review)}.json'
            adopt(filtered, {**review, 'boundaries': {k: boundaries[k] for k in sorted(insert_ids)}})
            plan_path = replacement_restore_plan(rt.run,{**handoff,'inserts':inserts},course,filtered,
                                                 current_snapshot=snapshot,subtitle_selection=subtitle_selection)
            entries.extend(load(plan_path)['entries'])
        entries.extend(native_restoration(row, boundaries[row['event_id']], snapshot, handoff, reference)
                       for row in required if row['event_id'] not in insert_ids)
        after = apply_inserts(snapshot, replacement_plan(snapshot, entries, allow_audio_only=True)) if entries else snapshot
        ref = rt.snapshot('5.7-restored', after)
        restored, readback = restoration_readback(snapshot, load(bound_file(ref)), after,
                                                   entries, required, boundaries)
    except (ValueError,OSError,KeyError,TypeError) as exc:
        raise Pending(review_path,str(exc),items,'needs-evidence') from exc
    result = {'source_reference': process['source_reference'], 'entries': entries, 'snapshot': ref,
              'restored_audio': restored, 'component_readback': readback, 'applied': bool(entries),
              'applied_before_silence': True,
              'skipped_legacy_outro_inserts': sorted(skipped_outro_ids),
              'output_audio_track': 'A1', 'comparison_track_in_output': False}
    receipt = rt.run/'restore'/f'headless-{obs.digest(result)}.json'
    adopt(receipt, result)
    return {'snapshot':ref,'restore':rt.ref(receipt),'files':[ref,rt.ref(receipt)],
            'status':'restored' if entries else 'no-restoration','entries':entries,'restored_audio':restored}


def remap_restored_after_silence(rt, restored_pre, silence):
    """Map pre-5.6 restored insert/chanting coordinates onto the post-5.6 rippled timeline."""
    plan = load(bound_file(silence['blue_plan']))
    cuts = plan.get('remove_frames') or []
    pre_receipt = load(bound_file(restored_pre['restore']))
    if not pre_receipt.get('entries') or not cuts:
        return {**restored_pre, 'snapshot': silence['snapshot']}
    pre_readback = pre_receipt.get('component_readback') or {}
    new_readback = {}
    for event_id, rec in pre_readback.items():
        a, b = rec['frames']
        na, nb = mapped(a, cuts), mapped(b, cuts)
        require(nb - na == b - a, f'已回接中插 {event_id} 在 5.6 静音合拢中被切分，禁止删除中插内部帧')
        new_readback[event_id] = {**rec, 'frames': [na, nb]}
    new_entries = []
    for entry in pre_receipt['entries']:
        event_id = entry['event_id']
        na, nb = new_readback[event_id]['frames']
        new_entries.append({**entry, 'frame': na, 'end': nb})
    new_audio = {}
    for event_id, clip in (pre_receipt.get('restored_audio') or {}).items():
        na, nb = mapped(clip['start'], cuts), mapped(clip['end'], cuts)
        require(nb - na == clip['end'] - clip['start'], f'已回接原声 {event_id} 在 5.6 合拢后长度变化')
        new_audio[event_id] = {**clip, 'start': na, 'end': nb}
    post_receipt = {
        **pre_receipt,
        'snapshot': silence['snapshot'],
        'pre_silence_restore': restored_pre['restore'],
        'silence_cuts_applied': cuts,
        'entries': new_entries,
        'restored_audio': new_audio,
        'component_readback': new_readback,
        'applied_before_silence': True,
    }
    receipt_path = rt.run / 'restore' / f'post-silence-{obs.digest(post_receipt)}.json'
    adopt(receipt_path, post_receipt)
    receipt_ref = rt.ref(receipt_path)
    return {
        'snapshot': silence['snapshot'],
        'restore': receipt_ref,
        'files': [silence['snapshot'], receipt_ref],
        'status': restored_pre['status'],
        'entries': new_entries,
        'restored_audio': new_audio,
    }


def review_stage(rt,snapshot,review_path,items,apply,stage):
    if items:
        review=rt.review(review_path,snapshot,items)
        try:
            after=apply(snapshot,review)
        except (ValueError,KeyError,TypeError) as exc:
            raise Pending(review_path,str(exc),items,'needs-evidence') from exc
    else:
        after=snapshot
    ref=rt.snapshot(stage,after)
    return {'snapshot':ref,'files':[ref]}


def short_scan(rt, snapshot, handoff, process, restored):
    report = scan_short_shots(snapshot, handoff, process, main_end=snapshot['main_frames'],
                              provenance=PROVENANCE, restored=restored['entries'])
    path = rt.run/'shots'/f'short-{snapshot["fingerprint"]}.json'
    adopt(path, report)
    return report, rt.ref(path)


def cut_stage(rt, snapshot, handoff, process, restored, review_path):
    report, scan_ref = short_scan(rt, snapshot, handoff, process, restored)
    source_ref = None
    if restored and restored.get('restore'):
        try:
            restore_doc = load(bound_file(restored['restore']))
            if restore_doc.get('source_reference'):
                source_ref = load(bound_file(restore_doc['source_reference']))
        except (OSError, ValueError, KeyError):
            source_ref = None
    items = cut_items(snapshot, report['short_shots'], handoff=handoff, source_reference=source_ref)
    flash_alerts = detect_flash_frame_alerts(rt, snapshot, handoff, items) if review_path.is_file() else {}
    try:
        result = review_stage(rt, snapshot, review_path, items,
                              lambda s, r: apply_cut_review(s, r, items, flash_alerts=flash_alerts), '5.8-cuts')
        return {**result, 'files': [*result['files'], scan_ref]}
    except Pending as pending:
        with obs.clock(rt.attempt, 'cut_evidence_seconds'):
            with obs.external_work(rt.run, 'evidence', script='fine_cut_evidence.py'):
                pending.items = build_cut_evidence(rt, snapshot, handoff, items)
        raise


def _uncovered_cut_markers(snapshot):
    """Return uncovered Pink (flash short-shot) and Yellow (same-camera jump-cut) markers."""
    v3_clips = [r for r in snapshot['tracks']['video'] if r['track'] == 3]
    pinks, yellows = [], []
    for frame_str, marker in sorted((snapshot.get('markers') or {}).items(), key=lambda kv: int(kv[0])):
        color = marker.get('color')
        if color not in ('Pink', 'Yellow'):
            continue
        a = int(frame_str)
        dur = max(1, int(marker.get('duration') or 1))
        b = a + dur
        if color == 'Pink':
            covered = any(c['start'] <= a and b <= c['end'] for c in v3_clips)
            if not covered:
                pinks.append({'frame': a, 'frames': [a, b], 'name': marker.get('name', ''),
                              'note': marker.get('note', '')})
        else:
            covered = any(c['start'] < a < c['end'] for c in v3_clips)
            if not covered:
                yellows.append({'frame': a, 'frames': [max(0, a - 1), a + 1], 'name': marker.get('name', ''),
                                'note': marker.get('note', '')})
    return pinks, yellows


def _uncovered_sky_markers(snapshot):
    """Return uncovered Sky (duplicate/overlapping source-frame segment) markers."""
    v3_clips = [r for r in snapshot['tracks']['video'] if r['track'] == 3]
    skies = []
    for frame_str, marker in sorted((snapshot.get('markers') or {}).items(), key=lambda kv: int(kv[0])):
        if marker.get('color') != 'Sky':
            continue
        a = int(frame_str)
        dur = max(1, int(marker.get('duration') or 1))
        b = a + dur
        covered = any(c['start'] <= a and b <= c['end'] for c in v3_clips)
        if not covered:
            skies.append({'frame': a, 'frames': [a, b], 'name': marker.get('name', ''),
                          'note': marker.get('note', '')})
    return skies


def reviewed_cut_exceptions(pinks, yellows, after, cutaways, review, audience_available, *, skies=()):
    requested = review.get('marker_review') or {}
    legacy_yellows = review.get('uncovered_yellow_exceptions') or {}
    uncovered = {row['frame'] for marks in (*_uncovered_cut_markers(after), _uncovered_sky_markers(after)) for row in marks}
    retained = []
    for marker, color in [(row, 'Pink') for row in pinks] + [(row, 'Yellow') for row in yellows] + [(row, 'Sky') for row in skies]:
        frame = marker['frame']
        decision = requested.get(str(frame))
        reviewed = True
        if decision is None:
            if frame not in uncovered:
                continue  # Older reviews record the verified cover in cutaways.
            if color == 'Yellow' and str(frame) in legacy_yellows:
                decision = {'decision': 'keep', 'evidence': legacy_yellows[str(frame)]}
            elif not audience_available:
                reviewed = False
                decision = {'decision': 'keep', 'evidence': '交接无可用观众素材，保留剪口和标记'}
            else:
                raise ValueError(f'{frame} 缺补镜或保留原镜头的逐项复核依据')
        kind = decision.get('decision')
        evidence = decision.get('evidence')
        require(kind in ('minor-motion', 'applause', 'audience-question', 'host-speech', 'cover', 'keep')
                and isinstance(evidence, str) and evidence.strip()
                and not find_template_placeholders(evidence), f'{frame} 缺剪口实看或实听依据')
        if kind == 'cover':
            require(frame not in uncovered, f'{frame} 尚未遮住已确认需补镜的跳切')
        else:
            a, b = marker['frames']
            if kind == 'host-speech':
                require(any(a < row['frames'][1] and row['frames'][0] < b for row in review.get('host_speech', [])),
                        f'{frame} 缺经核对的主持人讲话区间')
            require(not any(a < row['frames'][1] and row['frames'][0] < b for row in cutaways),
                    f'{frame} 要求保留原镜头，补镜不应覆盖该范围')
            retained.append({**marker, 'color': color, 'decision': kind, 'evidence': evidence,
                             'reviewed': reviewed})
    return retained


def finishing_stage(rt, snapshot, handoff, restored, path):
    pinks, yellows = _uncovered_cut_markers(snapshot)
    skies = _uncovered_sky_markers(snapshot)
    if not restored['restored_audio'] and not handoff['audience'] and not (pinks or yellows or skies):
        ref = rt.snapshot('5.8-finishing', snapshot)
        return {'snapshot': ref, 'files': [ref]}
    kinds = {}
    if restored['restored_audio']:
        reference = load(bound_file(load(bound_file(restored['restore']))['source_reference']))
        kinds = {event['event_id']: event['kind'] for event in reference['restoration_required']
                 if event['event_id'] in restored['restored_audio']}
        require(kinds.keys() == restored['restored_audio'].keys(), '恢复音频缺同版事件类型')
    items = [{'id': 'finishing', 'restored_audio': restored['restored_audio'], 'event_kinds': kinds,
              'uncovered_pink_markers': pinks, 'uncovered_yellow_markers': yellows,
              'uncovered_sky_markers': skies,
              'available_audience': handoff.get('audience', []),
              'reason': '实看黄标、粉标和天蓝标（重复片段）并核听 A1，保留主持人讲话画面，连续掌声只核对外侧淡化，笑声不加淡入淡出'}]
    review = (rt.review(path, snapshot, items) if restored['restored_audio'] or handoff['audience']
              or path.is_file() else {'fades': {}, 'cutaways': []})
    try:
        after, fades, cutaways = finish(snapshot, handoff, review, restored['restored_audio'], kinds=kinds)
        retained = reviewed_cut_exceptions(pinks, yellows, after, cutaways, review, bool(handoff['audience']), skies=skies)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise Pending(path, str(exc), items, 'needs-evidence') from exc
    ref = rt.snapshot('5.8-finishing', after)
    receipt = rt.run/'finishing'/f'headless-{obs.digest([ref, review, AUDIENCE_POLICY])}.json'
    adopt(receipt, {'snapshot': ref, 'audio_fades': fades, 'fade_policy': NATIVE_FADE_POLICY, 'cutaways': cutaways, 'retained_cuts': retained,
                    'host_speech': review.get('host_speech', []), 'audience_policy': AUDIENCE_POLICY})
    return {'snapshot': ref, 'finishing': rt.ref(receipt), 'files': [ref, rt.ref(receipt)]}


def final_shot_stage(rt, snapshot, handoff, process, restored, path, *, cuts_prefilter=None,
                     retained_cuts=()):
    report, ref = short_scan(rt, snapshot, handoff, process, restored)
    cuts_by_path, end_by_path = _placement_scene_maps(process, handoff)
    rate = rate_of(snapshot)
    v3_clips = [r for r in snapshot['tracks']['video'] if r['track'] == 3]
    kept_prior = {}
    if cuts_prefilter and cuts_prefilter.get('path'):
        pf = load(bound_file(cuts_prefilter))
        kept_prior = pf.get('kept_short_shots', {})

    retained_by_frames = {tuple(row['frames']): row for row in retained_cuts if row['color'] == 'Pink'}
    auto_by_frames = {}
    flagged = []
    for row in report['short_shots']:
        a, b = row['frames']
        key_str = f'{a}:{b}'
        covers = [r for r in v3_clips if r['start'] <= a < b <= r['end']]
        if len(covers) == 1:
            c = covers[0]
            auto_by_frames[(a, b)] = {
                'frames': [a, b],
                'resolution': 'covered',
                'v3_visible_verified': True,
                'actual_playback_checked': True,
                'source': 'auto-v3-covered',
                'reason': '已由 V3 观众补镜完整覆盖',
                'evidence': f'V3 补镜 [{c["start"]}, {c["end"]}] 完整覆盖短镜 [{a}, {b}]。',
            }
            continue
        preserved = retained_by_frames.get((a, b))
        if preserved:
            if preserved['reviewed']:
                auto_by_frames[(a, b)] = {'frames': [a, b], 'resolution': 'retained-cut-exception',
                                         'actual_playback_checked': True, 'reason': preserved['decision'],
                                         'evidence': preserved['evidence']}
            else:
                flagged.append({**row, 'id': f'short-{a}', 'scan': ref, 'retained_cut': preserved})
            continue
        if is_untouched_native_short_shot(row, cuts_by_path, end_by_path, rate):
            auto_by_frames[(a, b)] = {
                'frames': [a, b],
                'resolution': 'meaningful-native-shot',
                'required_picture_verified': True,
                'actual_playback_checked': True,
                'source': 'auto-untouched-native-short',
                'reason': '原片原生完整镜头（本轮未切碎）',
                'evidence': f'原生场景 {row["scene"]}（源帧 {row["source_frames"]}），未受本轮删剪影响，自动保留。',
            }
            continue
        prior = kept_prior.get(key_str)
        if (prior and prior.get('source_frames') == row['source_frames']
                and prior.get('path') == row['path'] and str(prior.get('evidence', '')).strip()):
            auto_by_frames[(a, b)] = {
                'frames': [a, b],
                'resolution': 'meaningful-native-shot',
                'required_picture_verified': True,
                'actual_playback_checked': True,
                'source': 'carried-from-5.8-cuts',
                'reason': '已在 5.8_cuts 核对保留且 5.8_finishing 未改变该镜头',
                'evidence': prior['evidence'],
            }
            continue
        flagged.append({**row, 'id': f'short-{a}', 'scan': ref})

    review_used = False
    if report['short_shots']:
        if path.is_file():
            review = rt.review(path, snapshot, flagged or [{**r, 'id': f'short-{r["frames"][0]}', 'scan': ref}
                                                           for r in report['short_shots']])
            merged_map = dict(auto_by_frames)
            for item in review.get('short_shot_resolutions', []):
                if isinstance(item.get('frames'), list) and len(item['frames']) == 2:
                    merged_map[(item['frames'][0], item['frames'][1])] = item
            merged = [merged_map[(r['frames'][0], r['frames'][1])]
                      for r in report['short_shots'] if (r['frames'][0], r['frames'][1]) in merged_map]
            try:
                pink_spans = [
                    (int(f), int(f) + max(1, int(m.get('duration') or 1)))
                    for f, m in (snapshot.get('markers') or {}).items()
                    if m.get('color') == 'Pink'
                ]
                for item in merged:
                    ia, ib = item['frames']
                    if (item.get('resolution') == 'meaningful-native-shot'
                        and (ia, ib) not in retained_by_frames and any(
                        pa < ib and ia < pb for pa, pb in pink_spans
                    )):
                        raise ValueError(
                            f'短镜头 [{ia}, {ib}] 在 5.8_cuts 已被判为粉标闪帧，'
                            f'严禁在终扫以 meaningful-native-shot 放行，请回到 5.8_finishing 用 V3 观众补镜覆盖'
                        )
                verify_short_shots(report, merged, snapshot, retained_cuts=retained_by_frames)
            except (ValueError, KeyError, TypeError) as exc:
                raise Pending(path, str(exc), flagged or [{**r, 'id': f'short-{r["frames"][0]}', 'scan': ref}
                                                          for r in report['short_shots']], 'needs-evidence') from exc
            review_used = True
        elif flagged:
            raise Pending(path, f'5.8 终扫仍有 {len(flagged)} 处未覆盖/新增短镜头待复核', flagged, 'needs-evidence')
        else:
            merged = [auto_by_frames[(r['frames'][0], r['frames'][1])] for r in report['short_shots']]
            verify_short_shots(report, merged, snapshot, retained_cuts=retained_by_frames)

    prefilter_data = {
        'policy': 'headless-short-shots-prefilter-v1',
        'handoff_id': rt.state['binding']['handoff_id'],
        'timeline_revision': snapshot['fingerprint'],
        'total_short_shots': len(report['short_shots']),
        'auto_resolved_count': len(auto_by_frames),
        'flagged_count': len(flagged),
        'review_used': review_used,
        'auto_resolutions': list(auto_by_frames.values()),
    }
    prefilter_path = rt.run / 'shots' / f'short-prefilter-{obs.digest(prefilter_data)}.json'
    adopt(prefilter_path, prefilter_data)
    return {'scan': ref, 'prefilter': rt.ref(prefilter_path), 'files': [ref, rt.ref(prefilter_path)]}


def subtitle_timing_stage(rt, snapshot, review_path):
    items = subtitle_items(snapshot)
    auto_decisions, flagged = auto_subtitle_timing(snapshot, items)
    review_used = False
    if review_path.is_file():
        review = rt.review(review_path, snapshot, flagged or items)
        try:
            after = apply_subtitle_review(snapshot, review, items=items, auto_decisions=auto_decisions)
        except (ValueError, KeyError, TypeError) as exc:
            raise Pending(review_path, str(exc), flagged or items, 'needs-evidence') from exc
        review_used = True
    elif flagged:
        raise Pending(review_path, f'5.9 字幕边存在 {len(flagged)} 处红标/异常边缘待复核', flagged, 'needs-evidence')
    else:
        after = snapshot
    ref = rt.snapshot('5.9-subtitles', after)
    receipt_data = {
        'policy': 'headless-subtitle-timing-auto-v1',
        'handoff_id': rt.state['binding']['handoff_id'],
        'input_revision': snapshot['fingerprint'],
        'snapshot': ref,
        'total_items': len(items),
        'auto_passed_count': len(auto_decisions),
        'flagged_count': len(flagged),
        'review_used': review_used,
        'auto_decisions': auto_decisions,
    }
    receipt_path = rt.run / 'subtitle-cache' / f'subtitle-timing-{obs.digest(receipt_data)}.json'
    adopt(receipt_path, receipt_data)
    return {'snapshot': ref, 'receipt': rt.ref(receipt_path), 'files': [ref, rt.ref(receipt_path)]}


FINAL_CAPTION_POLICY = 'headless-final-gaps-v3-all-unprotected'


def final_caption_stage(rt, snapshot, restored, review_path, timing_source, handoff=None, *,
                        finishing=None, shots=None):
    require(snapshot['provenance'] == PROVENANCE and snapshot['fingerprint'] == fingerprint(snapshot),
            'Final caption review requires a bound headless timeline')
    protected = []
    plan = load(bound_file(restored['restore'])) if 'restore' in restored else {}
    audible_events = None
    for frame, marker in snapshot['markers'].items():
        if marker['color'] != 'Green':
            continue
        a, b = int(frame), int(frame) + marker['duration']
        kinds = set(marker['note'].split('；'))
        if marker.get('customData') == SILENCE_POLICY and 'insert' in kinds:
            # A preserved insert can be cutaway picture under continuing speech.
            # Merged green markers retain only the mapped non-insert event ranges.
            audible_kinds = kinds - {'insert'}
            if not audible_kinds:
                continue
            if handoff is not None and plan.get('source_reference'):
                if audible_events is None:
                    reference = load(bound_file(plan['source_reference']))
                    audible_events = return_events(snapshot, handoff, reference)
                for event in audible_events:
                    left, right = max(a, event['frames'][0]), min(b, event['frames'][1])
                    if left < right and event['reason'] in audible_kinds:
                        protected.append({**event, 'frames': [left, right]})
                continue
        protected.append({'frames': [a, b], 'reason': marker['note'] or marker['name'],
                          'evidence': restored['snapshot']})
    if 'restore' in restored:
        shift = 0
        for entry in sorted(plan['entries'], key=lambda row: row['frame']):
            start = entry['frame'] + shift
            width = entry['asset_frames'][1] - entry['asset_frames'][0]
            if 'audio' in entry.get('components', ('video', 'audio')):
                protected.append({'frames': [start, start + width], 'reason': 'Restored insert',
                                  'evidence': restored['restore']})
            shift += width - (entry['end'] - entry['frame'])

    review = rt.review(review_path,snapshot) if review_path.is_file() else {}
    review_ref = rt.ref(review_path) if review else None
    after, decisions, pending = plan_gaps(snapshot, 1, [0,snapshot['main_frames']],
        {**review,'protected':protected+review.get('protected',[]),'evidence':restored['snapshot']},
        max_gap_ms=None)
    require(not pending, '5.9 存在未核实的字幕间隙')
    ref = rt.snapshot('5.9-final-caption', after)
    actual = load(bound_file(ref))
    expected = deepcopy(snapshot)
    for row in decisions:
        if row['action'] == 'close':
            expected['tracks']['subtitle'][row['gap_index'] - 1]['end'] = row['frames'][1]
    require(actual['fingerprint'] == fingerprint(expected),
            'Final caption readback changed more than the planned caption ends')
    rows = sorted((r for r in actual['tracks']['subtitle'] if r['track'] == 1), key=lambda r: r['start'])
    remaining = [[left['end'], right['start']] for left, right in zip(rows, rows[1:])
                 if left['end'] < right['start']]
    require(remaining == [d['frames'] for d in decisions if d['action'] == 'preserve' and d['evidence']],
            '5.9 字幕回读存在无保护依据的间隙')
    checked_cutaways = []
    if finishing:
        finish_receipt = load(bound_file(finishing))
        if finish_receipt['cutaways']:
            short_shots = [row['frames'] for row in load(bound_file(shots))['short_shots']] if shots else []
            protected_picture = finish_receipt.get('retained_cuts', []) + finish_receipt.get('host_speech', [])
            aligned, checked_cutaways = realign_cutaways(actual, handoff, finish_receipt['cutaways'],
                                                        protected_picture, short_shots)
            if aligned['fingerprint'] != actual['fingerprint']:
                ref = rt.snapshot('5.9-final-caption-v3', aligned)
                require(load(bound_file(ref))['fingerprint'] == aligned['fingerprint'],
                        '5.9 最终字幕及 V3 补镜回读不符')
    receipt = {'policy': FINAL_CAPTION_POLICY, 'status': 'final-caption-readback-passed',
               'handoff_id': rt.state['binding']['handoff_id'], 'timing_source': timing_source,
               'input_revision': snapshot['fingerprint'], 'snapshot': ref,
               'decisions': decisions, 'review': review_ref, 'final_cutaway_alignment': checked_cutaways}
    path = rt.run / 'subtitle-cache' / f'final-caption-{obs.digest(receipt)}.json'
    adopt(path, receipt)
    return {'snapshot': ref, 'receipt': rt.ref(path),
            'files': [ref, rt.ref(path), *([review_ref] if review_ref else [])]}


def _title_source_candidates(rt, handoff, course):
    """Read the current approved-copy candidates in the existing precedence order."""
    candidates = []
    if isinstance(handoff.get('title_source'), dict):
        candidates.append(handoff['title_source'])
    if isinstance(course.get('title_source'), dict):
        candidates.append(course['title_source'])
    handoff_dir = Path(rt.state['binding']['handoff']).parent
    for base_dir in (handoff_dir, handoff_dir.parent, rt.run):
        for fname in ('title-source.json', 'title-source-binding.json'):
            p = base_dir / fname
            if p.is_file():
                try:
                    data = load(p)
                    if isinstance(data, dict):
                        candidates.append(data)
                except (OSError, ValueError):
                    pass
    return candidates


def _auto_assemble_titles_review(rt, handoff, course, snapshot, route, *, candidates=None):
    """Bind approved text to the final snapshot and its ending treatment."""
    if candidates is None:
        candidates = _title_source_candidates(rt, handoff, course)
    for src in candidates:
        ts = src.get('translation_source')
        text = src.get('text')
        if not (isinstance(ts, dict) and isinstance(text, dict)):
            continue
        ending = src.get('ending')
        if not isinstance(ending, dict):
            ending = closing_applause(snapshot)
            if ending is None:
                return None
        assembled_text = {'speaker': text['speaker']} if (route['category'] == 'course' and 'speaker' in text) else text
        assembled = {
            'handoff_id': rt.state['binding']['handoff_id'],
            'candidate_fingerprint': snapshot['fingerprint'],
            'content_category': route['category'],
            'translation_source': ts,
            'text': assembled_text,
            'text_evidence': src.get('text_evidence') or 'auto-assembled-from-bound-title-source',
            'caption_timing_verified': True,
            'ending': ending,
            'auto_assembled': True,
        }
        for optional_key in ('fonts', 'subtitle_style', 'subtitle_style_evidence',
                             'chinese_source', 'chinese_text_readback', 'copy_fit'):
            if optional_key in src:
                assembled[optional_key] = src[optional_key]
        return assembled
    return None


def default_title_profile(pack, category, fields):
    offline = pack['status'] in {'offline-adapted-pending-resolve', 'missing-fonts'}
    profile = load_profile(pack['locale'], require_verified=not offline)
    if pack['locale'] == 'my':
        # Both fields on the second row share a face for all date scripts and categories.
        local_qa = category == 'qa' and re.search(r'[\u1000-\u109f]', fields.get('date', ''))
        template = 'qa-my-target-course.setting' if local_qa else 'my-target-course.setting'
        profile['templates']['target_course'] = record(Path(__file__).resolve().parents[1] / 'assets' / template)
        profile['layout']['target_metadata_date_y_offset_px'] = 0
        for field in ('venue', 'date'):
            profile['styles']['target_course'][field]['font'] = 'Myanmar MN'
    return profile


def overlay_stage(rt,handoff,course,process,snapshot,review_path,profile_path,renderer,style_path=None,
                  *, title_candidates=None):
    from fine_title_pack import same_language
    route = resolve_category(handoff, course)
    items=[{'id':'titles','reason':'Approved title text, fonts, ending and final caption timing','content_route':route}]
    if route['status'] != 'ready':
        raise Pending(review_path, route['status'], items, 'needs-evidence')
    if review_path.is_file():
        review = rt.review(review_path, snapshot, items)
    else:
        review = _auto_assemble_titles_review(rt, handoff, course, snapshot, route, candidates=title_candidates)
        if review is None:
            review = rt.review(review_path, snapshot, items)
    try:
        override_cat = review.get('content_category_override')
        if override_cat:
            require(isinstance(review.get('content_category_override_evidence'), str)
                    and review['content_category_override_evidence'].strip(),
                    '飞标类别覆盖缺少人工确认依据')
            category = canonical_category(override_cat)
            require(category in ('lecture', 'qa', 'course'), f'不支持的飞标覆盖类别：{override_cat}')
        else:
            category = route['category']
        if profile_path:
            profile = load(profile_path)
        else:
            pack = match_pack(handoff['language'], locale=handoff['language_code'])
            profile = default_title_profile(pack, category, (review.get('translation_source') or {}).get('fields', {}))
        require(all(canonical_category(value)==category for value in
                    (profile.get('content_category', category), review.get('content_category', category))),
                '飞标样式、审查记录和本课的内容类别不一致')
        source = review.get('translation_source') or {}
        source_course = source.get('course', {})
        topic = re.search(r'【([^】]+)】', course['course'])
        src_title = source_course.get('chinese_title') or ''
        title_ok = bool(topic) and (
            topic[1] == src_title
            or src_title.endswith('——' + topic[1])
            or src_title.endswith('—' + topic[1])
        )
        src_cat = canonical_category(source_course.get('content'))
        src_content_ok = (src_cat == category) or (src_cat is None and route.get('category') == category)
        require(title_ok
                and src_content_ok
                and same_language(source.get('language'), handoff['language']),
                '飞标源表须匹配本课主题、类别和目标语')
        verify_source_row(source, category_override=category)
        require(not any(row.get('action') not in ('compact-whitespace', None)
                        for row in review.get('copy_fit', {}).values()),
                'RC19 只使用审定原文或独立审定短稿，排版不得删改')
        profile = {**profile, 'content_category': category,
                   'layout': {**profile.get('layout', {}), 'headless_rc19_layout': True}}
    except (ValueError,OSError,KeyError,TypeError) as exc:
        raise Pending(review_path,str(exc),items,'needs-evidence') from exc
    # Cache hits reuse the published packet. A rebuild must never overwrite a
    # packet already referenced by a preview or an export approval.
    folder=rt.run/'overlays'/rt.invocation_id
    folder.mkdir(parents=True)
    clean,burned=folder/'clean.ass',folder/'burned.ass'
    try:
        with rt.resource('render'):
            prepared=prepare_title_plan(snapshot,handoff,course,process,profile,review)
            displayed,data=wrap_caption(snapshot,handoff['language_code'])
            require(data == captions_data(displayed), 'Wrapped display text differs from the display timeline')
            plan=build_overlay(displayed,handoff,course,process,profile,review,clean,burned,
                               runtime=rt,renderer=renderer,style_path=style_path,prepared=prepared)
            plan['raster_width']=verify_raster_width(rt,plan,folder)
            plan['video_fades'] = video_fade_plan(
                rt, renderer['path'], snapshot, plan['clips'],
                has_outro=is_outro_required(category, handoff, course),
            )
    except (ValueError,OSError,KeyError) as exc:
        raise Pending(review_path,str(exc),items,'needs-evidence') from exc
    # Preserve the approved text and timing for the sidecar. The native display can reflow its lines.
    measured_reflow = {row['cue_id']:row for row in plan['caption_reflow']}
    caption_locale = plan['caption_style']['settings'].get('caption_locale')
    final_reflow = []
    for original,shown in zip(snapshot['tracks']['subtitle'],displayed['tracks']['subtitle'],strict=True):
        require(all(original[k]==shown[k] for k in ('cue_id','start','end')), 'Display wrap changed subtitle timing')
        key = original['cue_id']
        lines = measured_reflow[key]['display_lines'] if key in measured_reflow else shown['name'].splitlines()
        target_count = (measured_reflow[key]['target_line_count'] if key in measured_reflow
                        else displayed['target_line_counts'][str(key)])
        if caption_locale:
            require(caption_text_matches(original['name'].splitlines(), snapshot['target_line_counts'][str(key)],
                                         lines, target_count, caption_locale), 'Display wrap changed subtitle text or language partition')
        else:
            require(' '.join(original['name'].split())==' '.join(' '.join(lines).split()), 'Display wrap changed subtitle text')
        if original['name'].splitlines()!=lines:
            final_reflow.append({'cue_id':key,'frames':[original['start'],original['end']], 'target_line_count':target_count,
                                 'source_lines':original['name'].splitlines(),'display_lines':lines})
    plan['caption_reflow']=final_reflow
    plan['binding']['baseline_fingerprint']=snapshot['fingerprint']
    plan['display_timeline_revision']=snapshot['fingerprint']
    data=captions_data(snapshot)
    final_srt=rt.run/'subtitle-cache'/('final-'+sha256(data).hexdigest()+'.srt')
    adopt(final_srt,data)
    display={'snapshot':rt.snapshot('5.12-display-layout',snapshot),'subtitle':rt.ref(final_srt)}
    plan['data_subtitle']=display['subtitle']
    path=folder/'titles.json'
    adopt(path,plan)
    title_source = [source['source_record']] if source.get('source_record') else []
    chinese_source = [review['chinese_source']] if review.get('chinese_source') else []
    return {'plan':rt.ref(path),'clean':rt.ref(clean),'burned':rt.ref(burned),**display,
            'files':[rt.ref(path),rt.ref(clean),rt.ref(burned),*display.values(),*title_source,*chinese_source,
                     *[rt.ref(Path(p)) for p in plan['fonts']],
                     *[v['matte'] for v in plan['raster_width'].values()],
                     *[v['matte'] for v in plan.get('headless_left_fit',{}).get('layout',{}).values()]]}


def index_current_edit(rt, handoff, wrapped, overlay, volume, silence, restoration, captions,
                       shots, finishing, reference, *, dedication_outro=None):
    """Bind the already produced outputs; the choice to import creates any Resolve assets."""
    snapshot=load(bound_file(wrapped['snapshot']))
    require(bound_file(wrapped['subtitle']).read_bytes()==captions_data(snapshot),
            'Final subtitle differs from the current timeline')
    directory=review_language_dir(handoff,Path(rt.state['binding']['handoff']))
    handoff_notes = extract_handoff_review_notes(handoff, snapshot)
    extra_review = {}
    if handoff_notes['rate_review_count'] or handoff_notes['protected_audio_count']:
        report_paths = write_fine_review_report(handoff, snapshot, handoff_notes, rt.run / 'review-report')
        extra_review = {
            'rough_cut_rate_review_count': handoff_notes['rate_review_count'],
            'rough_cut_rate_review_items': handoff_notes['rate_review_items'],
            'rough_cut_protected_audio_count': handoff_notes['protected_audio_count'],
            'rough_cut_protected_audio_hints': handoff_notes['protected_audio_hints'],
            'review_summary_report': report_paths,
        }
    decision=load(bound_file(volume['volume_decision']))
    final_ref=volume['sound_level']
    measured_snapshot=load(bound_file(volume['snapshot']))
    a1=lambda edit: [row for row in edit['tracks']['audio'] if row['track']==1]
    require(snapshot['main_frames']==measured_snapshot['main_frames'] and a1(snapshot)==a1(measured_snapshot),
            '最终时间线 A1 已修改，请在当前时间线上重新测量音量')
    final_level=load(bound_file(final_ref))
    require(final_level['sample_peak_pass'] and final_level['adjusted_true_peak_pass'],
            '最终时间线 A1 峰值超限')
    audio_readback = final_a1_readback(snapshot, load(bound_file(restoration)),
                                       reference['source_audio_markers'])
    index={'delivery_owner': 'manual', 'caption_format': RESOLVE_CAPTION_FORMAT,
           'handoff_id':handoff['handoff_id'],'timeline_revision':snapshot['fingerprint'],
           'timeline':wrapped['snapshot'],'subtitle':wrapped['subtitle'],
           'overlay':overlay['plan'],'clean_ass':overlay['clean'],'burned_ass':overlay['burned'],
           'integrity_receipt':overlay['integrity_receipt'],'volume':volume['volume_decision'],
           'a1_audition_due':decision.get('a1_audition_due',False),
           'final_a1_measurement':final_ref,'final_a1_cut_joints':final_level['cut_joints'],
           'final_a1_local_candidates':final_level['local_candidates'],
           'final_a1_unresolved_quiet_clips':decision.get('unresolved_quiet_speech_clips',[]),
           'final_a1_gain_edges':decision.get('gain_edges',[]),
           'silence':silence,'restoration':restoration,'caption_gaps':captions,
           'field_audio_review':reference['field_audio_review'], 'field_audio_readback':audio_readback,
           'short_shots':shots,'finishing':finishing,
           **extra_review,
           **({'dedication_outro': dedication_outro} if dedication_outro else {}),
           'active_pointer':str(directory/'active-headless-pre-render.json')}
    path=rt.run/'pre-render.json'
    obs.atomic(path,index)
    ref=rt.ref(path)
    outro_files = [dedication_outro['media']] if (isinstance(dedication_outro, dict) and dedication_outro.get('media')) else []
    return {'index':ref,'files':[ref,final_ref,*outro_files]}


def review_language_dir(handoff, handoff_path):
    return handoff_path.parents[2] if handoff.get('intake_revision') else handoff_path.parent


def publish_review_pointer(rt,handoff,packet):
    handoff_path=Path(rt.state['binding']['handoff'])
    directory=obs.io_path(review_language_dir(handoff,handoff_path))
    # The receiver and the review publisher share this lock. A late old run
    # cannot supersede a newly adopted handoff.
    with wait_for_lock(directory/'.handoff.lock'):
        pointer=directory/'active-handoff.json'
        if pointer.is_file():
            current=load(pointer)
            require(current['handoff_id']==handoff['handoff_id']
                    and Path(bound_file(current['handoff'])).samefile(handoff_path),
                    'A new bottom plate is active; review the current handoff')
        require(handoff_binding(handoff_path)==rt.state['binding'], 'Handoff changed before review')
        obs.atomic(directory/'active-headless-pre-render.json', {'handoff_id':handoff['handoff_id'],
            'handoff':rt.state['binding']['handoff'], 'packet':packet})


def execute(rt,handoff,course,args):
    reviews=args.reviews or rt.run/'reviews'
    reviews.mkdir(parents=True,exist_ok=True)
    review=lambda name: reviews/(name+'.json')
    rt.state['content_route'] = resolve_category(handoff, course)
    handoff_file_path = Path(rt.state['binding']['handoff'])
    pref_path_arg = getattr(args, 'silence_preferences', None)
    auto_apply_prefs = bool(getattr(args, 'auto_apply_preferences', False))
    active_pref_path, active_pref_data = load_course_preferences(
        handoff, handoff_file_path, explicit_path=pref_path_arg)
    outro_file = None
    if is_outro_required(rt.state['content_route'].get('category'), handoff, course):
        outro_dir, outro_source = resolve_outro_dir(
            handoff, course,
            explicit_dir=getattr(args, 'outro_dir', None),
            handoff_path=handoff_file_path,
            preferences_data=active_pref_data,
        )
        outro_gate_item = {
            'id': 'dedication-outro-dir',
            'policy': OUTRO_POLICY,
            'language': handoff['language'],
            'language_code': handoff.get('language_code'),
            'category': rt.state['content_route'].get('category'),
            'expected_folder': '多语种莲师片尾16-9',
        }
        if outro_dir is None:
            raise Pending(
                review('dedication-outro'),
                '课程类（video_category=course）需在片尾添加对应语言的莲师回向素材（多语种莲师片尾16-9），当前尚未提供素材目录路径。'
                '请在精剪开始前询问用户本地路径，并通过 --outro-dir "<目录路径>" 传入后再开始精剪。',
                [outro_gate_item],
                kind='waiting-human',
            )
        try:
            outro_file = resolve_outro_file(outro_dir, handoff['language'], handoff.get('language_code'))
        except ValueError as exc:
            raise Pending(
                review('dedication-outro'),
                f'{exc}。请向用户确认「多语种莲师片尾16-9」目录路径并通过 --outro-dir 重新传入。',
                [{**outro_gate_item, 'provided_dir': str(outro_dir), 'error': str(exc)}],
                kind='waiting-human',
            ) from exc
        if outro_source == 'cli':
            save_course_outro_config(handoff_file_path, outro_dir)
            save_user_outro_config(outro_dir)
        elif outro_source in ('handoff', 'course', 'course-outro-config', 'silence-preferences'):
            if user_outro_config_path() is not None and not user_outro_config_path().is_file():
                save_user_outro_config(outro_dir)
        rt.state['dedication_outro_source'] = {
            'policy': OUTRO_POLICY,
            'dir': str(outro_dir.resolve()),
            'file': str(outro_file.resolve()),
            'source': outro_source,
        }
    metadata = rt.state['invocations'][-1]['runtime_metadata']
    package_signature = metadata.get('code_signature')
    signatures = metadata.get('stage_cache_signatures') or {}
    if getattr(args, 'full_package_cache_key', False):
        signatures = {}
    def key(path):
        return rt.review_key(path)
    def snap(result):
        return load(bound_file(result['snapshot']))
    schedule = iter(ordered_steps(bool(getattr(args, 'subtitle_selection', None))))
    expected = next(schedule)
    def stage(name,inputs,fn):
        nonlocal expected
        spec = expected
        require(spec is not None and spec.key == name,
                f'Unexpected workflow stage {name}, expected {getattr(spec, "key", None)}')
        def run():
            if name == '5.1_alignment':
                with rt.resource('ctc'):
                    return fn()
            result = fn()
            if 'snapshot' in result:
                receipt = require_audit(rt.run,handoff,snap(result))
                result['integrity_receipt'] = receipt
                result['files'].append(receipt)
            return result
        scope = 'overlay' if name in ('5.11_5.12_overlays', 'pre_render_index') else 'core'
        signature = signatures.get(scope) or package_signature or rt.invocation_id
        result = rt.stage(name,[rt.state['binding'],signature,inputs],run,
                          validate=lambda result: check_result(spec, result))
        expected = next(schedule, None)
        rt.active_stage = expected.key if expected else 'publish_review_pointer'
        return result
    rt.active_stage = 'handoff_check'
    tool = probe_tool()
    cache = getattr(args, 'probe_cache', None) or review_language_dir(handoff,Path(rt.state['binding']['handoff'])).parent / '.media-probe-cache'
    workers = getattr(args, 'probe_workers', 2)
    require(workers > 0, 'Probe workers must be positive')
    pre = stage('handoff_check', [handoff['handoff_id'], tool[1], str(obs.io_path(cache))],
                lambda: preflight(rt, handoff, course, tool, cache, workers))
    if args.stop_after=='check':
        rt.state['status']='checked'; return
    selected = None
    rt.active_stage = '5.1_alignment'
    config_key = None
    adapter_message = '未找到已验证的本语种拍屏配置。参照 references/alignment.md，使用 scripts/alignment_tools.py 准备并核对短样。'
    registry = None if args.config else (args.adapter_registry or
               Path.home()/'.config'/'resolve-fine'/'alignment-adapters.json')
    try:
        config = adapter_config(args.config, registry, handoff['language_code'])
        if config is not None:
            config_key = key(config)
    except PermissionError as exc:
        config = None
        adapter_message = f'Cannot read local alignment configuration: {exc.filename or args.config or registry}'

    def do_align():
        if config is None:
            raise Pending(reviews/'adapter.json', adapter_message, kind='pending-local-adapter')
        return alignment_stage(rt,handoff,config,args.sentence_review,review('alignment-review'))

    from concurrent.futures import ThreadPoolExecutor
    scene_prefetch = None
    scene_pool = None
    if config is not None and not all((rt.run/'scenes'/f'{s["ordinal"]:02d}'/'scan-receipt.json').is_file()
                                      for s in handoff['segments']):
        scene_pool = ThreadPoolExecutor(max_workers=1)
        scene_prefetch = scene_pool.submit(scan_returns, rt.run, handoff, workers=rt.workers)
    try:
        try:
            aligned=stage('5.1_alignment',[pre,config_key,key(args.sentence_review) if args.sentence_review else None,
                                           key(review('alignment-review'))],do_align)
        except Pending:
            if scene_prefetch is not None:
                try:
                    scene_prefetch.result()
                except Exception:
                    pass
            raise
        if scene_prefetch is not None:
            try:
                scene_prefetch.result()
            except ModuleNotFoundError:
                pass
    finally:
        if scene_pool is not None:
            scene_pool.shutdown(wait=True)
    if getattr(args, 'subtitle_selection', None):
        def verify_selection():
            candidate = select_subtitles(rt,handoff,args.subtitle_selection)
            for row, measured in zip(candidate['segments'],load(aligned['display'])['segments'],strict=True):
                adopted = parse(bound_file(row['display']).read_bytes()).cues
                actual = parse(bound_file(measured['display']).read_bytes()).cues
                require([(c.start,c.end,c.lines) for c in adopted] == [(c.start,c.end,c.lines) for c in actual],
                        'Selected subtitles differ from the current acoustic alignment')
            return candidate
        selected = stage('5.1_subtitle_selection',[aligned,key(args.subtitle_selection)],verify_selection)
    existing_reference = Path(rt.state['binding']['handoff']).parent/'source-reference.json'
    marker_axes = [rt.ref(path) for path in getattr(args, 'source_marker_axis', ())]
    field_review_path = review('field-audio')
    reference = stage('5.2_source_reference',
                      [pre,key(review('source-reference')),key(existing_reference),
                       marker_axes,key(field_review_path)],
                      lambda:source_reference_stage(rt,handoff,course,review('source-reference'),existing_reference,
                          field_review_path=field_review_path,marker_axes=marker_axes,
                          preferences_data=active_pref_data))
    scenes=stage('5.2_scene_scan',pre,lambda:scan_stage(rt,handoff))
    scene_reviews=[key(rt.run/'scenes'/f'{s["ordinal"]:02d}'/'review.json') for s in handoff['segments']]
    built=stage('5.2_assembly',[aligned,selected,scenes,scene_reviews,reference],
                lambda:assembly_stage(rt,handoff,course,reference['reference'],selected))
    if args.stop_after=='assemble':
        rt.state['status']='assembled'; return
    process=load(bound_file(built['process']))
    render_env = rt.render_environment
    restored_pre=stage('5.7_restore',[built,key(review('restore')),selected,process['source_reference']],
                       lambda:restore_stage(rt,handoff,course,snap(built),process,review('restore'),selected))
    def scan_input():
        report, tracks = audio_report(rt, snap(restored_pre))
        receipt = rt.ref(report)
        return {'tracks':tracks,'files':[receipt,*tracks.values()]}
    silence_input=stage('5.2_silence_audio',[restored_pre,render_env],scan_input)
    silence=stage('5.5_5.6_silence',[silence_input,restored_pre,SILENCE_POLICY,RIPPLE_MARKER_POLICY,
                                      SILENCE_GATE_POLICY,SILENCE_APPROVAL_POLICY,SILENCE_PREFERENCES_POLICY,
                                      SPEECH_CACHE_VALIDATION,'native-restore-pre-silence-v2',
                                      key(review('protection')),key(review('silence-approval')),
                                      key(active_pref_path) if active_pref_path else None,
                                      auto_apply_prefs],
                  lambda:silence_stage(rt,handoff,course,process,snap(restored_pre),silence_input['tracks'],
                                       review('protection'),review('silence-approval'),restored=restored_pre,
                                       handoff_path=handoff_file_path,preferences_path=pref_path_arg,
                                       auto_apply_preferences=auto_apply_prefs))
    if args.stop_after=='silence':
        rt.state['status']='silence-applied'; return
    restored = remap_restored_after_silence(rt, restored_pre, silence)
    repaired=stage('5.8_cuts',[silence,restored['restore'],key(review('cuts'))],
                   lambda:cut_stage(rt,snap(silence),handoff,process,restored,review('cuts')))
    finishing = stage('5.8_finishing',[repaired,restored,AUDIENCE_POLICY,NATIVE_FADE_POLICY,key(review('finishing'))],
                      lambda:finishing_stage(rt,snap(repaired),handoff,restored,review('finishing')))
    finish_ref = finishing.get('finishing')
    retained = load(bound_file(finish_ref)).get('retained_cuts', []) if finish_ref else []
    shots = stage('5.8_final_short_scan', [finishing, restored, key(review('short-shots'))],
                  lambda: final_shot_stage(rt, snap(finishing), handoff, process, restored, review('short-shots'),
                                           retained_cuts=retained))
    timed=stage('5.9_subtitle_timing',[finishing,shots,key(review('subtitles'))],
                lambda:review_stage(rt,snap(finishing),review('subtitles'),subtitle_items(snap(finishing)),
                                    apply_subtitle_review,'5.9-timing'))
    final_captions = stage('5.9_final_caption_gaps', [FINAL_CAPTION_POLICY, timed, restored, key(review('caption-gaps')), selected,
                                                     finish_ref, shots['scan'], AUDIENCE_POLICY],
                           lambda: final_caption_stage(rt, snap(timed), restored, review('caption-gaps'),
                               selected['policy'] if selected else 'acoustic', handoff=handoff,
                               finishing=finish_ref, shots=shots['scan']))
    volume=stage('5.10_a1_volume',[final_captions,restored,key(review('volume')),render_env,
                           SPEECH_CACHE_VALIDATION,LOCAL_REVIEW_POLICY,TURN_POLICY,A1_BALANCE_POLICY,JOIN_POLICY,CONTINUITY_POLICY,ENDING_POLICY,LEVELING_POLICY,FIELD_LEVEL_POLICY,reference['reference']],
                 lambda:volume_stage(rt,snap(final_captions),review('volume'),
                                     restored_audio=restored.get('restored_audio',{}),
                                     handoff=handoff,source_reference=load(bound_file(reference['reference']))))
    snapshot=snap(volume)
    renderer=render_env['ffmpeg']
    style_path = getattr(args,'subtitle_style',None)
    title_review = review('titles')
    title_review_key = key(title_review)
    title_candidates = None if title_review_key else _title_source_candidates(rt, handoff, course)
    from fine_body_headless import RC19_SUBTITLE_PROFILES, local_body_style
    body_inputs = []
    if handoff['language_code'] == 'fr':
        body_inputs.append(local_body_style(load(RC19_SUBTITLE_PROFILES)['profiles']['fr']['style']))
    overlay=stage('5.11_5.12_overlays',[VIDEO_FADE_POLICY,LEFT_FIT_POLICY,volume,title_review_key,key(args.profile) if args.profile else None,
                  *body_inputs,
                  key(style_path) if style_path else None,renderer,title_candidates],
                  lambda:overlay_stage(rt,handoff,course,process,snapshot,title_review,args.profile,renderer,style_path,
                                       title_candidates=title_candidates))
    wrapped={'snapshot':overlay['snapshot'],'subtitle':overlay['subtitle']}
    snapshot=snap(wrapped)
    if args.stop_after in ('captions','overlays'):
        rt.state['status']=args.stop_after+'-ready'
        return
    outro_meta = None
    if outro_file is not None:
        plan_data = load(bound_file(overlay['plan']))
        outro_cache = review_language_dir(handoff, handoff_file_path).parent / '.outro-cache'
        outro_meta = conform_outro_media(
            rt, outro_file,
            target_rate=rate_of(snapshot),
            target_resolution=plan_data['dimensions'],
            cache_dir=outro_cache,
            language=handoff['language'],
            language_code=handoff.get('language_code', ''),
        )
    packet=stage('pre_render_index',[RESOLVE_CAPTION_FORMAT,wrapped,overlay,volume,silence,restored,final_captions,shots,finishing,reference,outro_meta],
                 lambda:index_current_edit(rt,handoff,wrapped,overlay,volume,silence['blue_plan'],
                    restored['restore'],final_captions['receipt'],shots['scan'],finishing.get('finishing'),reference,
                    dedication_outro=outro_meta))['index']
    publish_review_pointer(rt,handoff,packet)
    if rt.state.get('pre_render_ready',{}).get('sha256')!=packet['sha256']:
        rt.state['pre_render_ready']={'sha256':packet['sha256'],'epoch':time.time()}
    rt.state['status']='pre-render-ready'


def register_local_intake(input_path, audience_manifest=None, marker_axes=(), merged_groups=None):
    from course_plan import safe
    from resolve_revision import digest
    handoff,course=read_handoff(input_path,require_canonical_path=False)
    require(handoff.get('provenance',{}).get('scope')=='user-confirmed-local-source',
            'Use a verified local intake for the user-selected media')
    original_basis(handoff,course)
    adjacent_manifest = input_path.with_name('audience-assets.json')
    if audience_manifest is None and not handoff['audience'] and adjacent_manifest.is_file():
        audience_manifest = adjacent_manifest
    if audience_manifest is not None:
        from fine_audience_handoff import attach_audience
        handoff = attach_audience(handoff, course, audience_manifest)
    for segment in handoff['segments']:
        bound_file(segment['video'])
        bound_file(segment['srt'])
    if merged_groups is not None:
        from fine_merged_groups import attach_merged_groups
        handoff = attach_merged_groups(handoff, merged_groups)
    require_merged_cue_protection(handoff)
    data={key:value for key,value in handoff.items() if key not in ('handoff_id','intake_revision')}
    if marker_axes:
        data['source_marker_axes'] = [*data.get('source_marker_axes', []), *(record(path) for path in marker_axes)]
    data['intake_revision']=digest(data)
    data['handoff_id']=digest(data)
    directory=obs.io_path(Path(course['root'])/'临时'/course['content']/'fine-edit'/safe(handoff['language']))
    path=directory/'handoffs'/data['intake_revision'][:24]/'handoff.json'
    directory.mkdir(parents=True,exist_ok=True)
    with wait_for_lock(directory/'.handoff.lock'):
        if path.is_file():
            require(load(path)==data,'Previously registered handoff differs')
        else:
            adopt(path,data)
            obs.atomic(directory/'active-handoff.json',{'handoff':record(path),'handoff_id':data['handoff_id']})
    return path


def handoff_binding(path):
    data = obs.io_path(path).read_bytes()
    return {'handoff_id': json.loads(data.decode('utf-8-sig'))['handoff_id'],
            'handoff':str(path), 'handoff_sha256':sha256(data).hexdigest()}


def main():
    p=ArgumentParser(description=__doc__)
    p.add_argument('handoff',type=Path,nargs='?')
    p.add_argument('--handoff',dest='handoff_option',type=Path)
    p.add_argument('--local-intake',type=Path)
    p.add_argument('--audience-handoff', type=Path, help='Verified axis 03 audience manifest for local intake')
    p.add_argument('--merged-groups', type=Path,
                   help='Rough-cut merged subtitle groups (receipt JSON, groups JSON, or Resolve .drp) for per-sentence local intake')
    p.add_argument('--run',type=Path)
    p.add_argument('--reviews',type=Path)
    p.add_argument('--source-marker-axis',type=Path,action='append',default=[],
                   help='Approved rough-cut or subtitle review timeline snapshot, in revision order')
    p.add_argument('--config',type=Path)
    p.add_argument('--adapter-registry',type=Path)
    p.add_argument('--sentence-review',type=Path)
    p.add_argument('--subtitle-selection',type=Path)
    p.add_argument('--profile',type=Path)
    p.add_argument('--subtitle-style',type=Path)
    p.add_argument('--silence-preferences',type=Path,
                   help='Shared course silence-preferences.json learned from a human-reviewed language (auto-discovered if present next to language fine-edit dirs)')
    p.add_argument('--auto-apply-preferences',action='store_true',
                   help='Auto-approve 5.5 silence cuts for sibling languages using a human-signed course silence-preferences.json without pausing at waiting-human')
    p.add_argument('--outro-dir',type=Path,
                   help='Course (video_category=course) per-language Lotus Master dedication outro directory (多语种莲师片尾16-9); persisted for future courses on this machine once validated')
    p.add_argument('--scene-workers',type=int,default=2)
    p.add_argument('--probe-workers',type=int,default=2)
    p.add_argument('--probe-cache',type=Path)
    p.add_argument('--queue-seconds',type=float,default=0,help='Measured batch dispatch queue delay')
    p.add_argument('--dispatch-id',help='Batch dispatch identifier for this invocation')
    p.add_argument('--resource-root',type=Path,default=default_resource_root())
    p.add_argument('--ctc-slots',type=int,default=1)
    p.add_argument('--render-slots',type=int,default=1)
    p.add_argument('--full-package-cache-key',action='store_true',
                   help='Use the full package fingerprint for all stage checkpoints')
    p.add_argument('--stop-after',choices=['check','assemble','silence','captions','overlays','pre-render','preview','delivery'],
                   default='pre-render',help='Preview and delivery are legacy aliases for pre-render.')
    args=p.parse_args()
    started = time.time()
    handoff_path=(args.handoff_option or args.handoff)
    require(bool(handoff_path)!=bool(args.local_intake),'Provide --handoff or --local-intake')
    require(args.audience_handoff is None or args.local_intake, '观众素材交接须与 --local-intake 一起使用')
    require(args.merged_groups is None or args.local_intake, '合并字幕分组须与 --local-intake 一起使用')
    intake = None
    if args.local_intake:
        intake_started = time.monotonic()
        handoff_path=register_local_intake(args.local_intake, args.audience_handoff, args.source_marker_axis,
                                           merged_groups=args.merged_groups)
        args.source_marker_axis=[]
        intake = {'epoch':time.time(), 'start_epoch':started, 'seconds':time.monotonic()-intake_started,
                  'operation':'local-intake', 'script':'fine_headless.py', 'status':'passed'}
    handoff_path=canonical_path(handoff_path)
    queued=time.monotonic()
    # Serialize default directory selection across runs of the same input slot.
    with ExitStack() as locks:
        if args.run is None:
            with wait_for_lock(obs.io_path(handoff_path.parent / '.fine-dispatch.lock')):
                binding = handoff_binding(handoff_path)
                run = obs.io_path(run_directory(handoff_path, binding))
                run.mkdir(parents=True,exist_ok=True)
                locks.enter_context(wait_for_lock(run / '.fine-headless.lock'))
                # Claim an unused directory before releasing the dispatch lock.
                state_path = run / 'state.json'
                if not state_path.is_file():
                    adopt(state_path, {'schema':1, 'binding':binding, 'received_at_epoch':started,
                                      'stages':{}, 'invocations':[], 'requests':[]})
        else:
            run = obs.io_path(args.run.resolve())
            require(run != obs.io_path(handoff_path.parent), 'Use independent headless run directory')
            run.mkdir(parents=True,exist_ok=True)
            locks.enter_context(wait_for_lock(run / '.fine-headless.lock'))
            binding = handoff_binding(handoff_path)
        acquired = time.time()
        queue_seconds = time.monotonic()-queued+args.queue_seconds
        if intake:
            obs.safe(obs.emit, run, 'external_command_end', command_id=obs.ident(), **intake)
        with obs.external_work(run, 'handoff', script='fine_headless.py'):
            handoff,course=read_handoff(handoff_path)
        require(binding==handoff_binding(handoff_path) and handoff['handoff_id']==binding['handoff_id'],
                'Handoff changed during validation; rerun with the current intake')
        require(args.scene_workers>0,'Scene workers must be positive')
        runtime=Runtime(run,binding,workers=args.scene_workers,
                        resource_root=args.resource_root,ctc_slots=args.ctc_slots,render_slots=args.render_slots)
        runtime.state['scene_workers']=args.scene_workers
        resume = None
        if args.dispatch_id is None:
            resume = {'cwd': str(Path.cwd()),
                      'argv': [sys.executable, '-X', 'utf8', str(Path(__file__).resolve()), *sys.argv[1:]]}
        with runtime.invocation(queue_seconds, start_epoch=started, active_start_epoch=acquired,
                                dispatch_id=args.dispatch_id, resume=resume):
            runtime.state['invocations'][-1]['probe_workers'] = args.probe_workers
            execute(runtime,handoff,course,args)
        stats=obs.load(run/'observability'/'performance.json',{})
        index=run/'pre-render.json' if runtime.state['status']=='pre-render-ready' else None
        output = {'status':runtime.state['status'],'run':str(run),
            'pending':runtime.state.get('pending'),'review_index':str(index) if index else None,'report':str(run/'observability'/'performance.html'),
            'program_seconds':stats.get('program_seconds'),
            'program_seconds_to_pre_render':stats.get('program_seconds_to_pre_render'),
            'elapsed_seconds_to_pre_render':stats.get('elapsed_seconds_to_pre_render'),
            'token_usage':stats.get('token_usage')}
        if index is not None:
            from scheduler_prompt import prompt
            output = prompt(output, handoff['course']['path'], 'fine_edit_pre_render',
                            workdir=Path(course['root'])/'临时'/course['content'])
        print(json.dumps(output,ensure_ascii=False))


if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8',errors='backslashreplace')
    try:
        main()
    except Exception as exc:
        import traceback
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print(json.dumps({'status':'failed','entrypoint':'fine_headless.py','script':frame.filename,
                          'function':frame.name,'line':frame.lineno,'reason':str(exc),
                          'input':getattr(exc, 'filename', None) or sys.argv[1:]},
                         ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
