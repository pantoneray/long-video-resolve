"""Shared language profile and declared boundary checks for subtitle grouping."""
from fractions import Fraction
from bisect import bisect_right
from pathlib import Path
from functools import lru_cache
import json
import re


ACOUSTIC_ANCHOR_RELATIONS = {'exact', 'early_onset', 'late_onset_preroll', 'prev_tail_overlap'}
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')


def resolve_acoustic_anchor_bindings(source_cues, bindings=(), frame_rate=None):
    """Validate and index explicit proof-bound acoustic anchor bindings (Protocol B).

    Each binding ties an adopted-axis acoustic event (`event_id`, `source_frame`,
    `axis02_frame`, `onset_ms`, `relation`, `evidence_ref`, `evidence_sha256`) to a
    source cue without mutating the frozen rough-cut `edited.srt`.
    """
    result = {'errors': [], 'by_cue': {}, 'onset_by_cue': {}, 'tail_clamps': {}, 'replaced_starts': set()}
    if not bindings:
        return result
    if not isinstance(bindings, (list, tuple)):
        result['errors'].append('invalid_acoustic_anchor_bindings')
        return result
    lookup = {cue.id: cue for cue in source_cues}
    index_of = {cue.id: i for i, cue in enumerate(source_cues)}
    fps = None
    if frame_rate is not None:
        try:
            fps = Fraction(frame_rate)
            if fps <= 0:
                raise ValueError('nonpositive frame rate')
        except (TypeError, ValueError, ZeroDivisionError):
            result['errors'].append('invalid_anchor_frame_rate')
            return result
    seen_events = set()
    for row in bindings:
        if not isinstance(row, dict):
            result['errors'].append('invalid_acoustic_anchor_binding')
            continue
        cid = row.get('cue_id')
        event_id = row.get('event_id')
        source_frame = row.get('source_frame')
        axis02_frame = row.get('axis02_frame')
        onset_ms = row.get('onset_ms')
        relation = row.get('relation')
        evidence_ref = row.get('evidence_ref')
        evidence_sha = row.get('evidence_sha256')
        if cid not in lookup:
            result['errors'].append(f'anchor_unknown_source_cue:{cid}')
            continue
        if cid in result['by_cue']:
            result['errors'].append(f'acoustic_anchor_duplicate_cue:{cid}')
            continue
        if not isinstance(event_id, str) or not event_id.strip():
            result['errors'].append(f'invalid_anchor_event_id:{cid}')
            continue
        if event_id in seen_events:
            result['errors'].append(f'anchor_event_rebound:{event_id}')
            continue
        if (type(source_frame) is not int or source_frame < 0 or
                type(axis02_frame) is not int or axis02_frame < 0 or
                type(onset_ms) is not int or onset_ms < 0):
            result['errors'].append(f'invalid_acoustic_anchor_coordinates:{cid}')
            continue
        if relation not in ACOUSTIC_ANCHOR_RELATIONS:
            result['errors'].append(f'invalid_acoustic_anchor_relation:{cid}')
            continue
        if (not isinstance(evidence_ref, str) or not evidence_ref.strip() or
                not isinstance(evidence_sha, str) or not _SHA256_RE.match(evidence_sha)):
            result['errors'].append(f'acoustic_anchor_missing_evidence:{cid}')
            continue
        if fps is not None:
            expected_ms = round(Fraction(axis02_frame * 1000) / fps)
            if expected_ms != onset_ms:
                result['errors'].append(f'acoustic_anchor_frame_ms_mismatch:{cid}')
                continue
        cue = lookup[cid]
        idx = index_of[cid]
        prev_cue = source_cues[idx - 1] if idx > 0 else None
        if onset_ms >= cue.end:
            result['errors'].append(f'anchor_outside_bound_cue:{cid}')
            continue
        if relation == 'exact':
            if onset_ms != cue.start:
                result['errors'].append(f'acoustic_anchor_relation_mismatch:{cid}')
                continue
        elif relation == 'early_onset':
            if prev_cue is not None and onset_ms < prev_cue.end:
                result['errors'].append(f'acoustic_anchor_requires_prev_tail_overlap:{cid}')
                continue
            if not (onset_ms < cue.start):
                result['errors'].append(f'acoustic_anchor_relation_mismatch:{cid}')
                continue
        elif relation == 'late_onset_preroll':
            if not (cue.start < onset_ms < cue.end):
                result['errors'].append(f'acoustic_anchor_relation_mismatch:{cid}')
                continue
        elif relation == 'prev_tail_overlap':
            if prev_cue is None or not (prev_cue.start < onset_ms < prev_cue.end):
                result['errors'].append(f'anchor_overlap_invalid_window:{cid}')
                continue
            ov_ref = row.get('display_overlap_evidence_ref')
            if not isinstance(ov_ref, str) or not ov_ref.strip():
                result['errors'].append(f'anchor_overlap_requires_review:{cid}')
                continue
            result['tail_clamps'][prev_cue.id] = onset_ms
        seen_events.add(event_id)
        result['by_cue'][cid] = row
        result['onset_by_cue'][cid] = onset_ms
        if onset_ms != cue.start:
            result['replaced_starts'].add(cue.start)
    result['errors'] = list(dict.fromkeys(result['errors']))
    return result


@lru_cache(maxsize=1)
def confirmed_profiles():
    return json.loads((Path(__file__).resolve().parents[1]/'assets/language-rates.json').read_text())


REGIONAL_ALIASES = {
    'pl': ('pl-pl', 'pl_pl', '波兰语', '波兰文', 'polish', 'polski', 'język polski'),
    'ur': ('ur-pk', 'ur_pk', 'urdu', 'urdu (pakistan)', '乌尔都语', '乌尔都语（巴基斯坦）', '乌尔都语(巴基斯坦)', 'اردو'),
    'bn': ('bn-bd', 'bn_bd', 'bangla', 'bengali', 'bangla (bangladesh)', 'bengali (bangladesh)',
           '孟加拉语', '孟加拉语（孟加拉国）', '孟加拉语(孟加拉国)', 'বাংলা'),
}


def regional_code(language):
    value = (language or '').strip().lower()
    return next((k for k, names in REGIONAL_ALIASES.items() if value in names), value)


def language_policy(language, configured=None):
    language = regional_code(language).replace('_','-')
    primary = language.split('-')[0]
    if primary not in REGIONAL_ALIASES:
        language = primary
    language = {'iw':'he','in':'id'}.get(language,language)
    configured = configured or {}
    if not isinstance(configured, dict):
        raise ValueError('语种配置须是对象')
    required = {'rate', 'counter', 'rate_unit', 'check_duration_ms'}
    extras = {'max_group_units', 'max_group_cues'}
    profiles=confirmed_profiles()
    if language in profiles['languages']:
        entry=profiles['languages'][language]
        result={k:entry.get(k,profiles[k]) for k in required-{'rate'}}
        result['rate']=entry['rate']
        result['check_duration_ms']=entry.get('check_duration_ms',profiles['check_duration_ms'])
        if any(configured.get(k,v)!=v for k,v in result.items()):
            raise ValueError(f"{entry['name']}固定使用已确认语速和{result['check_duration_ms']/1000:g}秒检查标准；旧项目参数冲突须更新，不静默采用")
    else:
        if not language or not required <= configured.keys():
            raise ValueError('该语种缺少明确语速、计数口径、单位或检查时长，不套用其他语言')
        result = {k: configured[k] for k in required}
    for key in extras & configured.keys():
        if type(configured[key]) is not int or configured[key] <= 0:
            raise ValueError(f'{key} 须为正整数')
        result[key] = configured[key]
    if type(result['rate']) not in (int, float, str) or Fraction(str(result['rate'])) <= 0:
        raise ValueError('语速须大于零')
    if type(result['check_duration_ms']) is not int or result['check_duration_ms'] <= 0:
        raise ValueError('检查时长须为正整数毫秒')
    from speech_units import UNITS as units
    if units.get(result['counter']) != result['rate_unit']:
        raise ValueError('未适配的计数口径或语速单位')
    return result


def validate_sentence_groups(groups, lookup, mandatory_ids, sentence_by_cue):
    """Verified special speech never shares a group with another sentence."""
    if not isinstance(sentence_by_cue, dict) or set(sentence_by_cue) - set(lookup):
        raise ValueError('逐句登记引用了未知字幕')
    if not set(mandatory_ids) <= set(sentence_by_cue) or any(
            not isinstance(v, str) or not v.strip() for v in sentence_by_cue.values()):
        raise ValueError('有效互动/演示补充发言缺少经审核的逐句编号')
    for group in groups:
        ids = group['cue_ids']
        relevant = set(ids) & set(mandatory_ids)
        if not relevant:
            continue
        code = sentence_by_cue[ids[0]] if ids[0] in sentence_by_cue else None
        exact = [k for k in lookup if sentence_by_cue.get(k) == code]
        if not code or list(ids) != exact or len(relevant) != len(ids):
            raise ValueError('有效互动或演示补充发言须每个实质句独立成组，不能跨句或拆半句')


def expected_duration(units, rate):
    value = Fraction(units * 60000, 1) / Fraction(str(rate))
    # Reserve the full rational requirement, rounding UP for feasibility checks.
    return (value.numerator + value.denominator - 1) // value.denominator


def fixed_boundaries(cues, speakers, anchors, protected, acoustic=None):
    onset_by_cue = (acoustic or {}).get('onset_by_cue', {})
    tail_clamps = (acoustic or {}).get('tail_clamps', {})
    fixed = set(anchors) | set(onset_by_cue.values())
    for i, cue in enumerate(cues):
        eff_start = onset_by_cue.get(cue.id, cue.start)
        prev_end = tail_clamps.get(cues[i-1].id, cues[i-1].end) if i else 0
        if i == 0 or speakers.get(cue.id) != speakers.get(cues[i-1].id):
            fixed.add(eff_start)
        if i and any(prev_end <= a < b <= eff_start for a, b in protected):
            fixed.add(eff_start)
    return fixed


def boundary_errors(ids, start, end, lookup, speakers, fixed, protected, acoustic=None):
    errors = []
    identities = {speakers.get(cid) for cid in ids}
    if None in identities or '' in identities or len(identities) != 1:
        errors.append('speaker_boundary_or_missing_identity')
    onset_by_cue = (acoustic or {}).get('onset_by_cue', {})
    tail_clamps = (acoustic or {}).get('tail_clamps', {})
    source_start = onset_by_cue.get(ids[0], lookup[ids[0]].start)
    source_end = tail_clamps.get(ids[-1], lookup[ids[-1]].end)
    points = sorted(fixed)
    if bisect_right(points, source_start) != bisect_right(points, start):
        errors.append('start_moved_across_fixed_boundary')
    for point in fixed:
        if source_start < point < source_end or start < point < end:
            errors.append(f'crosses_fixed_boundary:{point}')
        if source_start == point and start != point:
            errors.append(f'fixed_start_moved:{point}')
    for a, b in protected:
        if max(source_start, a) < min(source_end, b) or max(start, a) < min(end, b):
            errors.append(f'overlaps_protected:{a}:{b}')
    return errors


def anchor_binding_errors(source_cues, groups, output_cues, anchors, fixed_points=(), frame_rate=None, bindings=(), acoustic_bindings=()):
    """Keep a fixed event on its original source cue and adopted-axis frame.

    Legacy point-only boundaries in subtitle gaps do not invent a subtitle start.
    Explicit `acoustic_bindings` (Protocol B) allow proof-bound early onset,
    late-onset preroll, and display-only previous-tail overlap without mutating
    `edited.srt`, while unverified `anchors` rebinding remains strictly forbidden.
    """
    errors = []
    lookup = {cue.id: cue for cue in source_cues}
    index_of = {cue.id: i for i, cue in enumerate(source_cues)}
    resolved = resolve_acoustic_anchor_bindings(source_cues, acoustic_bindings, frame_rate)
    errors.extend(resolved['errors'])
    onset_by_cue = resolved['onset_by_cue']
    by_cue = resolved['by_cue']
    owners = {}
    for group, output in zip(groups, output_cues):
        ids = group.get('cue_ids', [])
        for cid in ids:
            if cid in owners:
                errors.append(f'anchor_duplicate_source_cue:{cid}')
            owners[cid] = (ids[0] if ids else None, output)
    if isinstance(anchors, dict):
        points = list(anchors.values())
        for cid, point in anchors.items():
            if cid not in lookup:
                errors.append(f'anchor_unknown_source_cue:{cid}')
            elif point != onset_by_cue.get(cid, lookup[cid].start):
                errors.append(f'anchor_source_rebound:{cid}')
    elif isinstance(anchors, (list, tuple, set)):
        points = list(anchors)
    else:
        return errors + ['invalid_anchor_points']
    if not isinstance(fixed_points, (list, tuple, set)):
        return errors + ['invalid_fixed_anchor_points']
    points += list(fixed_points) + list(onset_by_cue.values())
    if any(type(point) is not int or point < 0 for point in points):
        return errors + ['invalid_fixed_anchor_points']
    fixed = set(points)
    fps = None
    if frame_rate is not None:
        try:
            fps = Fraction(frame_rate)
            if fps <= 0:
                raise ValueError('nonpositive frame rate')
        except (TypeError, ValueError, ZeroDivisionError):
            return errors + ['invalid_anchor_frame_rate']

    def verify(cid, point=None, frame=None):
        if cid not in lookup:
            errors.append(f'anchor_unknown_source_cue:{cid}')
            return
        owner = owners.get(cid)
        if owner is None or owner[0] != cid:
            errors.append(f'anchor_source_not_group_start:{cid}')
            return
        output = owner[1]
        expected_ms = onset_by_cue.get(cid, lookup[cid].start)
        if point is not None and output.start != point:
            errors.append(f'anchor_start_moved:{cid}:{point}')
        if frame is not None:
            expected_frame = by_cue[cid]['axis02_frame'] if cid in by_cue else round(Fraction(expected_ms) * fps / 1000)
            if expected_frame != frame:
                errors.append(f'anchor_source_frame_mismatch:{cid}:{frame}')
            if round(Fraction(output.start) * fps / 1000) != frame:
                errors.append(f'anchor_frame_moved:{cid}:{frame}')
        elif fps is not None and round(Fraction(output.start) * fps / 1000) != round(Fraction(expected_ms) * fps / 1000):
            errors.append(f'anchor_frame_moved:{cid}')

    for cue in source_cues:
        eff_start = onset_by_cue.get(cue.id, cue.start)
        if eff_start in fixed:
            verify(cue.id, point=eff_start)
    for cid, row in by_cue.items():
        verify(cid, point=row['onset_ms'], frame=row['axis02_frame'] if fps is not None else None)
        if row['relation'] == 'prev_tail_overlap':
            prev_cid = source_cues[index_of[cid] - 1].id
            prev_owner = owners.get(prev_cid)
            if prev_owner is not None and prev_owner[1].end > row['onset_ms']:
                errors.append(f'anchor_prev_tail_not_clamped:{cid}')
    if not isinstance(bindings, (list, tuple)):
        return errors + ['invalid_anchor_bindings']
    events = {}
    for binding in bindings:
        if not isinstance(binding, dict):
            errors.append('invalid_anchor_binding')
            continue
        cid, frame = binding.get('cue_id'), binding.get('frame')
        if cid not in lookup or type(frame) is not int or frame < 0:
            errors.append('invalid_anchor_binding')
            continue
        if fps is None:
            errors.append('anchor_binding_requires_frame_rate')
            continue
        event = binding.get('event_id')
        if event is not None:
            if not isinstance(event, str) or not event.strip():
                errors.append('invalid_anchor_event_id')
            elif event in events and events[event] != (cid, frame):
                errors.append(f'anchor_event_rebound:{event}')
            else:
                events[event] = (cid, frame)
        verify(cid, frame=frame)
    return list(dict.fromkeys(errors))


def checked_ranges(value, name):
    if not isinstance(value, list):
        raise ValueError(f'{name}须为起止毫秒数组列表')
    result = []
    for pair in value:
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2 or
                any(type(x) is not int for x in pair) or not 0 <= pair[0] < pair[1]):
            raise ValueError(f'{name}包含无效区间')
        result.append(tuple(pair))
    return sorted(result)


def picture_errors(role, start, end, windows):
    """Only enforce picture restrictions explicitly declared for this role."""
    entry = windows.get(role)
    if not isinstance(entry, dict):
        return ['missing_role_picture_policy']
    if not entry.get('evidence_ref'):
        return ['missing_picture_evidence_reference']
    mode = entry.get('mode')
    allowed = checked_ranges(entry.get('allowed_ranges_ms', []), '允许画面区间')
    forbidden = checked_ranges(entry.get('forbidden_ranges_ms'), '禁止画面区间')
    errors = []
    if mode == 'on_screen':
        # Several touching shots of the same role may jointly cover one group.
        cursor = start
        for a, b in allowed:
            if a > cursor:
                break
            if b > cursor:
                cursor = b
            if cursor >= end:
                break
        if cursor < end:
            errors.append('dub_not_fully_inside_allowed_picture')
    elif mode != 'off_screen':
        errors.append('invalid_picture_mode')
    if any(max(start, a) < min(end, b) for a, b in forbidden):
        errors.append('dub_overlaps_forbidden_picture')
    return errors


def interaction_segment_errors(role, start, end, voice_track, lip_sync_subject, constraints):
    """Verify declared role, voice and face separately; no identity inference."""
    if not (constraints.get('interaction') or constraints.get('picture_windows_by_role')):
        return []
    windows = constraints.get('picture_windows_by_role', {})
    errors = picture_errors(role, start, end, windows)
    binding = constraints.get('role_bindings', {}).get(role, {})
    if not all(binding.get(k) for k in ('voice_track', 'lip_sync_subject', 'evidence_ref')):
        errors.append('missing_role_voice_face_binding')
    else:
        if voice_track != binding['voice_track']:
            errors.append('voice_track_role_mismatch')
        if lip_sync_subject != binding['lip_sync_subject']:
            errors.append('lip_sync_subject_role_mismatch')
        mode = windows.get(role, {}).get('mode')
        if mode == 'off_screen' and lip_sync_subject != 'Off-screen':
            errors.append('off_screen_requires_no_face')
        if mode == 'on_screen' and lip_sync_subject == 'Off-screen':
            errors.append('on_screen_requires_selected_face')
    return errors


def production_duration(units,rate):
    """SRT uses integer ms. Floor by <1 ms so its density never drops below rate.

Feasibility must separately reserve expected_duration (ceil); this cannot make
an otherwise overfull window pass or raise the configured language speed.
"""
    value=Fraction(units*60000,1)/Fraction(str(rate))
    result=value.numerator//value.denominator
    if result<1:raise ValueError('已定语速超出毫秒分辨率，不能生成零时长字幕')
    return result


def rate_failures(cues,policy,target_line_counts,frame_rate=None,language=None):
    from subtitles import count_units,stamp
    failures=[]
    for cue in cues:
        n=target_line_counts.get(cue.id)
        if type(n) is not int or not 0<n<=len(cue.lines):raise ValueError('目标语行数映射缺失，不能核准语速')
        units=count_units(cue.lines[:n],policy['counter'])
        duration=Fraction(cue.end-cue.start,1000)
        frames=None
        if frame_rate is not None:
            fps=Fraction(frame_rate)
            if fps<=0:raise ValueError('帧率必须为正数')
            frames=[round(Fraction(cue.start)*fps/1000),round(Fraction(cue.end)*fps/1000)]
            duration=Fraction(frames[1]-frames[0],1)/fps
        actual=Fraction(units*60,1)/duration if duration>0 else Fraction(0)
        if duration<=0 or actual<Fraction(str(policy['rate'])):
            failures.append({'group':cue.id,'language':language,'start_ms':cue.start,'end_ms':cue.end,
                'timecode':stamp(cue.start),'end_timecode':stamp(cue.end),'frames':frames,
                'units':units,'actual_rate':float(actual),'minimum_rate':policy['rate'],
                'code':'below_confirmed_language_rate','reason':'最终目标语正文在实际帧时窗内低于该语种的基准语速；安全重分组或调时仍无解，禁止生成待上传表'})
    return failures


def verify_rate_floor(cues,policy,target_line_counts,frame_rate=None,language=None):
    failures=rate_failures(cues,policy,target_line_counts,frame_rate,language)
    if failures:
        row=failures[0]
        raise ValueError(f"{language or '目标语'} 第 {row['group']} 组 {row['timecode']} 至 {row['end_timecode']} "
                         f"实际 {row['actual_rate']:.3f}，低于 {row['minimum_rate']} 有效单位/分钟")
    return True


def frame_fitted_end(start,end,units,policy,frame_rate):
    fps=Fraction(frame_rate)
    first=round(Fraction(start)*fps/1000)
    count=Fraction(units*60)*fps/Fraction(str(policy['rate']))
    last=first+count.numerator//count.denominator
    # Existing start rounding stays intact; only shorten the language's end.
    return min(end,round(Fraction(last,1)*1000/fps))
