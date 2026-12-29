"""Select and record Resolve Edit viewer checks for native bilingual subtitles."""
from datetime import datetime, timezone

from fine_caption_layout import native_line_length, word_count
from fine_resolve_subtitle_regions import LABELS
from fine_runtime import require


def subtitle_rewrap_focus(plan, cues, project_limit):
    """Prioritize subtitle lines close to width and character-count limits."""
    caption_style = plan['caption_style']
    settings = caption_style['settings']
    layout = settings.get('layout', {})
    prelayout_limit = settings.get('native_characters_per_line')
    limits = [limit for limit in (prelayout_limit, project_limit) if limit is not None]
    character_limit = min(limits, default=None)
    width_limit = layout.get('max_width_px', plan['dimensions'][0] - 40)
    target_width_limit = layout.get('target_max_width_px', width_limit)
    advances = {str(row['cue_id']): row['native_widths_px'] for row in caption_style.get('glyph_readback', [])
                if 'native_widths_px' in row}
    glyphs = {str(row['cue_id']): row['glyph_boxes'] for row in caption_style.get('glyph_readback', [])
              if 'glyph_boxes' in row}
    candidates = []
    for cue in cues:
        target, chinese = cue['lines']
        boxes = glyphs.get(str(cue['cue_id']), [])
        for index, line in enumerate([*target, *chinese]):
            is_target = index < len(target)
            limit = target_width_limit if is_target else width_limit
            width = boxes[index][2] - boxes[index][0] if index < len(boxes) else None
            if str(cue['cue_id']) in advances:
                width = advances[str(cue['cue_id'])][index]
            characters = native_line_length(line)
            width_near = width is not None and width * 10 >= limit * 9
            characters_near = character_limit is not None and characters >= character_limit - 5
            reasons = [reason for reason, applies in [('near_width', width_near),
                                                       ('near_character_limit', characters_near)] if applies]
            if reasons:
                group = f'target_{len(target)}_line' if is_target else 'chinese'
                candidates.append({
                    'cue_id': str(cue['cue_id']), 'frames': [cue['start'], cue['end']], 'group': group,
                    'region_line': index + 1 if is_target else index - len(target) + 1,
                    'reference_width_px': width, 'reference_width_limit_px': limit,
                    'characters': characters, 'project_character_limit': project_limit or prelayout_limit,
                    'effective_character_limit': character_limit,
                    'reasons': reasons,
                })
    candidates.sort(key=lambda row: (row['frames'][0], row['group'], row['region_line']))
    focus = {}
    for group in ('target_1_line', 'target_2_line', 'chinese'):
        rows = [row for row in candidates if row['group'] == group]
        for reason, primary, secondary in (('near_width', 'reference_width_px', 'characters'),
                                           ('near_character_limit', 'characters', 'reference_width_px')):
            nearest = max((row for row in rows if reason in row['reasons']),
                          key=lambda row: (row[primary] or 0, row[secondary] or 0), default=None)
            if nearest:
                focus[f'rewrap_{group}_{reason}'] = nearest
    return candidates, focus


def subtitle_preview_checks(plan, cues, styles, *, project_limit=None):
    if not cues:
        return {'status': 'no-subtitles'}
    reference = plan.get('caption_clearance', {})
    style_settings = plan['caption_style']['settings']
    words = {cue['cue_id']: word_count(cue['lines'][0][0], style_settings.get('caption_locale'))
             for cue in cues if len(cue['lines'][0]) == 2}
    line_lengths = {cue['cue_id']: max(map(native_line_length, [*cue['lines'][0], *cue['lines'][1]])) for cue in cues}
    gaps = {str(row['cue_id']): row['styled_target_chinese_gap_px']
            for row in plan['caption_style'].get('glyph_readback', []) if 'styled_target_chinese_gap_px' in row}
    if style_settings.get('layout',{}).get('gap_basis')=='fill':
        gaps={str(row['cue_id']):row['gaps_px'][-1] for row in plan['caption_style'].get('glyph_readback',[]) if row.get('gaps_px')}
    samples = {
        'first': cues[0]['cue_id'],
        'last': cues[-1]['cue_id'],
        'longest': (reference.get('longest') or {}).get('cue_id'),
        'widest': (reference.get('widest') or {}).get('cue_id'),
        'longest_native_line': max(line_lengths, key=line_lengths.get),
        'nearest_flyer': (reference.get('nearest') or {}).get('cue_id'),
        'one_target_line': next((cue['cue_id'] for cue in cues if len(cue['lines'][0]) == 1), None),
        'two_target_lines': min(words, key=words.get, default=None),
        'nearest_language_gap': min(gaps, key=gaps.get, default=None),
    }
    candidates, focus = subtitle_rewrap_focus(plan, cues, project_limit)
    focus_checks = {}
    for key, item in focus.items():
        sample = next((key for key, cue_id in samples.items() if str(cue_id) == item['cue_id']), None)
        if sample is None:
            sample = f"rewrap_cue_{item['cue_id']}"
            samples[sample] = item['cue_id']
        focus_checks[key] = {**item, 'sample': sample}
    frames = {str(cue['cue_id']): [cue['start'], cue['end']] for cue in cues}
    font_checks = {}
    for index, style in enumerate(styles, 1):
        if style.get('family') and style.get('face'):
            sample = f'font_r{index}'
            samples[sample] = cues[0]['cue_id']
            font_checks[sample] = {'region': f'R{index}', 'family': style['family'], 'face': style['face']}
    notes = [{'region': label, 'extra_white_outline_px': style['reference_fill_weight_px'],
              'status': 'not-applied-in-native-region'}
             for label, style in zip(LABELS, styles, strict=True) if style['reference_fill_weight_px']]
    layout = style_settings.get('layout', {})
    scale = plan['dimensions'][1] / 1080
    minimum_gap = layout.get('chinese_gap_px') if layout.get('gap_basis')=='fill' else layout.get('minimum_target_chinese_gap_px')
    return {
        'status': 'pending-editor-preview',
        'sample_frames': {key: frames[str(cue_id)] for key, cue_id in samples.items()
                          if cue_id is not None and str(cue_id) in frames},
        'editor_font_checks': font_checks,
        'rewrap_candidates': candidates,
        'rewrap_focus': focus_checks,
        'minimum_flyer_clearance_px': reference.get('minimum_required_px'),
        'minimum_target_first_line_words': style_settings.get('minimum_target_first_line_words'),
        'maximum_native_characters_per_line': max(line_lengths.values()),
        'reference_minimum_first_line_words': min(words.values(), default=None),
        'minimum_target_chinese_gap_px': round(minimum_gap * scale) if minimum_gap else None,
        'reference_minimum_target_chinese_gap_px': min(gaps.values(), default=None),
        'reference_glyph_gaps_px': {'between_target_lines': round(layout['foreign_gap_px'] * scale)}
                                    if layout.get('enforce_gaps') else None,
        'unapplied_styles': notes,
    }


def record_subtitle_editor_checks(preview, checks=(), previous=None, *, cues=()):
    """Record observations of actual Edit viewer frames, independently of DRT readback."""
    if preview['status'] == 'no-subtitles':
        require(not checks, '当前时间线无正文字幕')
        return preview
    prior = previous or {}
    frames = dict(preview['sample_frames'])
    extra_samples = set(prior.get('editor_checks', {})) | {sample for sample, *_ in checks}
    for cue in cues:
        sample = f"fallback_cue_{cue['cue_id']}"
        if sample in extra_samples:
            frames[sample] = [cue['start'], cue['end']]
    observations = {key: row for key, row in prior.get('editor_checks', {}).items()
                    if key in frames and prior.get('sample_frames', {}).get(key) == frames[key]}
    for sample, frame, result, note in checks:
        require(sample in frames, f'未知的字幕预览检查点 {sample}')
        frame = str(frame)
        require(frame.isdecimal() and frames[sample][0] <= int(frame) < frames[sample][1],
                f'实际查看帧不在检查点 {sample} 的字幕范围内')
        require(result in ('pass', 'fail') and note.strip(), f'检查点 {sample} 缺实际画面结论或说明')
        observations[sample] = {'frame': int(frame), 'result': result, 'note': note.strip(),
                                'recorded_at_utc': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    pending = [sample for sample in frames if sample not in observations]
    expected_fonts = preview.get('editor_font_checks', {})
    font_findings = {sample: observations.get(sample, {}).get('result') for sample in expected_fonts}
    if 'fail' in font_findings.values():
        editor_font_status = 'needs-correction'
    elif font_findings and all(result == 'pass' for result in font_findings.values()):
        editor_font_status = 'passed'
    else:
        editor_font_status = 'pending-editor-confirmation'
    if any(row['result'] == 'fail' for row in observations.values()):
        status = 'editor-preview-needs-correction'
    elif observations:
        status = 'editor-preview-partial' if pending else 'editor-preview-passed'
    else:
        status = 'pending-editor-preview'
    return {**preview, 'status': status, 'method': 'resolve-edit-viewer', 'sample_frames': frames,
            'editor_font_status': editor_font_status,
            'editor_checks': observations, 'pending_samples': pending}
