"""Portable, offline SRT operations with explicit language layout. Python standard library."""
from __future__ import annotations

import argparse
from bisect import bisect_left
from dataclasses import dataclass, replace
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import re
import sys
import unicodedata


def require(condition, message):
    if not condition:
        raise ValueError(message)


def integer(value, name, minimum=0):
    require(type(value) is int and value >= minimum, f'{name}须为整数且不小于{minimum}')
    return value


def sha(data):
    return hashlib.sha256(data).hexdigest()


def stamp(value):
    seconds, ms = divmod(value, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}'


def milliseconds(value):
    h, m, s, ms = map(int, re.split('[:,]', value))
    require(m < 60 and s < 60, '时间分秒超界')
    return ((h * 60 + m) * 60 + s) * 1000 + ms


@dataclass(frozen=True)
class Cue:
    id: str
    start: int
    end: int
    lines: tuple[str, ...]
    raw: str = ''
    header: str = ''
    separator: str = ''


@dataclass(frozen=True)
class Document:
    cues: tuple[Cue, ...]
    eol: str
    bom: bytes
    raw: bytes


def parse(data, allow_overlap=False):
    bom = b'\xef\xbb\xbf' if data.startswith(b'\xef\xbb\xbf') else b''
    text = data[len(bom):].decode('utf-8', errors='strict')
    require('\x00' not in text, 'SRT包含NUL')
    rest = text.replace('\r\n', '')
    require('\r' not in rest and not ('\r\n' in text and '\n' in rest), '行尾混用或无效')
    eol = '\r\n' if '\r\n' in text else '\n'
    pattern = r'^(\d+)\r?\n(\d{2,}:\d{2}:\d{2},\d{3})[ \t]+-->[ \t]+(\d{2,}:\d{2}:\d{2},\d{3})\r?\n'
    matches = list(re.finditer(pattern, text, re.MULTILINE))
    require(matches and matches[0].start() == 0, '非标准UTF-8 SRT')
    cues, ids = [], set()
    for n, match in enumerate(matches):
        raw = text[match.start():matches[n + 1].start() if n + 1 < len(matches) else len(text)]
        payload = raw[len(match[0]):]
        separator = re.search(r'(?:\r?\n)*$', payload)[0]
        body = payload[:-len(separator)] if separator else payload
        lines = tuple(body.split(eol))
        cue = Cue(match[1], milliseconds(match[2]), milliseconds(match[3]), lines,
                  raw, match[0], separator)
        require(cue.id not in ids, '字幕编号重复')
        require(cue.end > cue.start and all(line.strip() for line in lines), '空正文或无效时间')
        require(not cues or cue.start >= cues[-1].start, '字幕倒序')
        require(allow_overlap or not cues or cue.start >= cues[-1].end, '字幕重叠')
        require(n == len(matches) - 1 or separator.count(eol) >= 2, '字幕块缺少空行')
        ids.add(cue.id)
        cues.append(cue)
    return Document(tuple(cues), eol, bom, data)


def serialize(cues):
    return ''.join(f'{c.id}\n{stamp(c.start)} --> {stamp(c.end)}\n' + '\n'.join(c.lines) + '\n\n'
                   for c in cues).encode('utf-8')


def check_source(document, plan):
    require(plan.get('source_sha256') == sha(document.raw), '输入哈希与计划不一致')


def partition(cue, layout):
    require(isinstance(layout, dict), '须提供明确语言布局')
    if layout.get('mode') == 'mono':
        return cue.lines, ()
    require(layout.get('mode') == 'bilingual', 'layout.mode须为mono或bilingual')
    counts = layout.get('target_line_counts', {})
    count = counts.get(cue.id, layout.get('target_line_count'))
    integer(count, f'字幕{cue.id}目标语行数', 1)
    require(count < len(cue.lines), '双语必须有独立源语言行')
    return cue.lines[:count], cue.lines[count:]


def audit(operation, document, outputs, **extra):
    return {'operation': operation, 'source_sha256': sha(document.raw),
            'output_sha256': {name: sha(data) for name, data in outputs.items()},
            'resolve_verified': False, 'semantic_review_verified': False, **extra}


def translate(data, plan):
    doc = parse(data)
    check_source(doc, plan)
    require(plan.get('source_language') == 'zh', '首版翻译源语言须明确为zh')
    require(isinstance(plan.get('target_language'), str) and plan['target_language'].strip(), '缺少目标语言')
    rows = plan.get('translations')
    require(isinstance(rows, dict) and set(rows) == {c.id for c in doc.cues}, '译文必须与源编号一一对应')
    bilingual, target, counts = [], [], {}
    for cue in doc.cues:
        lines = rows[cue.id]
        if isinstance(lines, str):
            lines = lines.splitlines()
        require(isinstance(lines, list) and lines and all(isinstance(s, str) and s.strip() and '\n' not in s and '\r' not in s for s in lines), '译文须为非空逻辑行')
        counts[cue.id] = len(lines)
        bilingual.append(replace(cue, lines=tuple(lines) + cue.lines))
        target.append(replace(cue, lines=tuple(lines)))
    outputs = {'bilingual': serialize(bilingual), 'target': serialize(target)}
    result = audit('translate', doc, outputs, cue_count=len(doc.cues), target_language=plan['target_language'],
                   layout={'mode': 'bilingual', 'target_line_counts': counts})
    return outputs, result


def count_units(lines, counter):
    if counter == 'unicode_letters_digits':
        return sum(unicodedata.category(ch).startswith('L') or unicodedata.category(ch) == 'Nd'
                   for line in lines for ch in line)
    if counter == 'whitespace_words':
        return len(' '.join(lines).split())
    if counter == 'letters_digits_spaces':
        return sum(unicodedata.category(c)[0]=='L' or unicodedata.category(c) in ('Nd','Zs')
                   for line in lines for c in line)
    if counter in ('hiragana', 'hindi_syllables'):
        from speech_units import hiragana_reading, hindi_syllables
        if counter == 'hiragana':
            return sum(len(hiragana_reading(line)) for line in lines)
        return sum(hindi_syllables(line) for line in lines)
    raise ValueError('未适配计数器')


def recitation_windows(cues, trims, frame_rate, fixed_points):
    """Apply frame-bound display trims to a working copy, keeping the adopted SRT intact."""
    if not trims:
        return cues
    fps = Fraction(frame_rate)
    points = set(fixed_points)
    result = list(cues)

    def start_frame(cue):
        return round(cue.start * fps / 1000)

    for a, b, lo, hi in trims:
        idx = bisect_left(cues, a, key=start_frame)
        require(idx < len(cues) and start_frame(cues[idx]) == a and round(cues[idx].end * fps / 1000) == b,
                '念诵相邻字幕帧位与本版字幕不符')
        cue = cues[idx]
        require(a <= lo < hi <= b and 2 * max(lo - a, b - hi) < min(fps, b - a),
                '念诵相邻字幕裁边超出有效范围')
        start = round(lo * 1000 / fps) if lo != a else cue.start
        end = round(hi * 1000 / fps) if hi != b else cue.end
        require((lo == a or start in points) and (hi == b or end in points),
                '念诵相邻字幕裁边未绑定保护区端点')
        result[idx] = replace(cue, start=start, end=end)
    return tuple(result)


def merge(data, plan):
    from merge_policy import frame_fitted_end, language_policy, expected_duration, production_duration, fixed_boundaries, boundary_errors, interaction_segment_errors, validate_sentence_groups, anchor_binding_errors, resolve_acoustic_anchor_bindings
    doc = parse(data)
    check_source(doc, plan)
    if plan.get('recitation_trims'):
        doc = replace(doc, cues=recitation_windows(doc.cues, plan['recitation_trims'],
                                                   plan['frame_rate'], plan['fixed_anchor_points_ms']))
    source_only = plan.get('mode') == 'source-inherit'
    require(source_only or bool(plan.get('target_language')), '合并计划须明确target_language；旧计划需补充语言和边界信息后重新校验')
    groups = plan.get('groups')
    require(isinstance(groups, list) and groups, '缺少语义分组')
    require([cid for group in groups for cid in group.get('cue_ids', [])] == [c.id for c in doc.cues], '分组必须按原顺序覆盖每条字幕恰好一次')
    require(all(group.get('sentence_reviewed') is True and group.get('cue_ids') for group in groups), '每组须已有语义句尾复核')
    lookup = {c.id: c for c in doc.cues}
    layout = plan.get('layout')
    parts = {c.id: partition(c, layout) for c in doc.cues}
    acoustic_bindings = plan.get('acoustic_anchor_bindings', [])
    acoustic = resolve_acoustic_anchor_bindings(doc.cues, acoustic_bindings, plan.get('frame_rate'))
    require(not acoustic['errors'], '声学锚点绑定检查失败：' + ';'.join(acoustic['errors']))
    onset_by_cue = acoustic['onset_by_cue']
    tail_clamps = acoustic['tail_clamps']
    anchors = plan.get('anchors_ms', {})
    require(isinstance(anchors, dict) and set(anchors) <= {g['cue_ids'][0] for g in groups}, '锚点必须对应分组首条')
    for value in anchors.values():
        integer(value, '锚点毫秒')
    group_heads = {g['cue_ids'][0] for g in groups}
    require(set(onset_by_cue) <= group_heads, '声学锚点绑定必须对应分组首条')
    starts = [anchors.get(g['cue_ids'][0], onset_by_cue.get(g['cue_ids'][0], g.get('start_ms', lookup[g['cue_ids'][0]].start))) for g in groups]
    for value in starts:
        integer(value, '分组开始毫秒')
    require(all(a < b for a, b in zip(starts, starts[1:])), '段首须严格递增')
    mode = plan.get('mode')
    require(mode in {'inherit', 'rate', 'source-inherit'}, '须明确合并模式')
    policy = None
    if source_only:
        require(layout == {'mode': 'mono'} and not anchors and
                all('start_ms' not in g for g in groups), '中文粗剪分组只继承逐条字幕原时窗')
        policy = {'check_duration_ms': integer(plan.get('max_duration_ms'), '单段检查时长', 1)}
    elif plan.get('target_language') or plan.get('merge_constraints'):
        policy = language_policy(plan.get('target_language'), plan.get('language_policy'))
    if policy:
        constraints = plan.get('merge_constraints', {})
        speakers = constraints.get('speakers_by_cue', {})
        require(set(speakers) == set(lookup) and all(speakers.values()), '缺少逐条实际说话人身份')
        require('protected_ranges_ms' in constraints, '须明确保留区间；无保留区间时使用空列表')
        protected = constraints['protected_ranges_ms']
        for a, b in protected:
            integer(a, '保留区间起点'); integer(b, '保留区间终点')
            require(a < b, '保留区间无效')
        anchor_points = plan.get('fixed_anchor_points_ms', [])
        for point in anchor_points:
            integer(point, '固定锚点毫秒')
        fixed = fixed_boundaries(doc.cues, speakers, list(anchors.values()), protected, acoustic=acoustic)
        if not source_only:
            for point in fixed:
                require(point in starts, f'固定边界必须为组首且原时码不变：{point}')
        if not source_only:
            validate_sentence_groups(groups, lookup, constraints.get('single_sentence_cue_ids', []),
                                     constraints.get('sentence_ids_by_cue', {}))
        fixed.update(anchor_points)
        require(plan.get('max_duration_ms', policy['check_duration_ms']) == policy['check_duration_ms'], '单段检查时长与语言配置不符')
    limit = integer(plan.get('max_duration_ms', policy['check_duration_ms'] if policy else 120000), '单段上限', 1)
    rate = None
    if mode == 'rate':
        integer(plan.get('end_limit_ms'), '结束上限', 1)
        from speech_units import UNITS
        require(plan.get('counter') in UNITS, '缺少计数口径')
        require(plan.get('rate_unit') == UNITS[plan['counter']], '语速单位与计数口径不符')
        require(type(plan.get('rate')) in {int, float, str}, '缺少参考语速')
        rate = Fraction(str(plan['rate']))
        require(rate > 0, '参考语速须大于零')
        if policy:
            require(all(plan.get(k) == policy[k] for k in ('counter', 'rate_unit', 'rate')), '语速参数必须与目标语言配置一致')
    output, details, line_counts = [], [], {}
    for i, group in enumerate(groups):
        ids = group['cue_ids']
        targets = tuple(s for cid in ids for s in parts[cid][0])
        sources = tuple(s for cid in ids for s in parts[cid][1])
        start = starts[i]
        count = count_units(targets, policy['counter']) if policy and not source_only else None
        if policy and not source_only:
            require(len(ids) <= policy.get('max_group_cues', len(ids)), '超出该语种每组字幕条数上限')
            require(count <= policy.get('max_group_units', count), '超出该语种每组计数上限')
        end = tail_clamps.get(ids[-1], lookup[ids[-1]].end)
        if rate:
            require(count > 0, '组内没有可计数目标语')
            group_rate_raw = group.get('effective_rate')
            if group_rate_raw is not None:
                require(type(group_rate_raw) in {int, float, str}, '组级有效语速须为数字')
                group_rate = Fraction(str(group_rate_raw))
                require(group_rate >= rate, '组级有效语速只能高于或等于基准语速，禁止降速')
            else:
                group_rate = rate
            duration = Fraction(count * 60000, 1) / group_rate
            if policy:
                end = start + production_duration(count, group_rate)
                if plan.get("frame_rate"):
                    eff_policy = {**policy, 'rate': group_rate}
                    end = frame_fitted_end(start, end, count, eff_policy, plan["frame_rate"])
                required_end = start + expected_duration(count, group_rate)
                ceiling = min(starts[i+1] if i+1 < len(starts) else plan['end_limit_ms'], plan['end_limit_ms'])
                require(required_end <= ceiling, '按语言语速计算超窗：需重新分组或处理可借空白，禁止截短配音窗口冒充达标')
            else:
                end = min(start + duration.numerator // duration.denominator, start + limit,
                          starts[i + 1] if i + 1 < len(starts) else plan['end_limit_ms'], plan['end_limit_ms'])
        exception = bool(policy and group.get('duration_exception_reason'))
        require(start < end and (end - start <= limit or exception), '组内时间无效或超过单段检查标准且无例外说明')
        if policy:
            errors = boundary_errors(ids, start, end, lookup, speakers, fixed, protected, acoustic=acoustic)
            identities = {speakers[cid] for cid in ids}
            if len(identities) == 1:
                role = next(iter(identities))
                if group.get('role', role) != role:
                    errors.append('declared_role_differs_from_source_speaker')
                errors.extend(interaction_segment_errors(role, start, end, group.get('voice_track'),
                                                       group.get('lip_sync_subject'), constraints))
            require(not errors, '合并边界检查失败：' + ';'.join(errors))
            eff_source_start = onset_by_cue.get(ids[0], lookup[ids[0]].start)
            eff_source_end = tail_clamps.get(ids[-1], lookup[ids[-1]].end)
            require(eff_source_end - eff_source_start <= limit or exception, '原分组跨度超过检查标准，须完整语义/固定边界依据及听审说明')
        require(i + 1 == len(starts) or end <= starts[i + 1], '组间重叠')
        output.append(Cue(str(i + 1), start, end, targets + sources))
        line_counts[str(i + 1)] = len(targets)
        details.append({'cue_ids': ids, 'start_ms': start, 'end_ms': end, 'units': count,
                        'actual_rate': count * 60000 / (end - start) if rate else None,
                        'gap_to_next_ms': starts[i+1]-end if i+1<len(starts) else (plan.get('end_limit_ms',end)-end),
                        'role': group.get('role'), 'voice_track': group.get('voice_track'),
                        'lip_sync_subject': group.get('lip_sync_subject'),
                        'duration_exception_reason': group.get('duration_exception_reason'),
                        **({'effective_rate': group['effective_rate'], 'rate_tier': group.get('rate_tier')}
                           if group.get('effective_rate') is not None else {})})
    result_bytes = serialize(output)
    parse(result_bytes)
    if policy:
        require(not (anchor_errors := anchor_binding_errors(doc.cues, groups, output, anchors, fixed,
                    plan.get('frame_rate'), plan.get('anchor_bindings', []), acoustic_bindings)),
                '固定锚点绑定检查失败：' + ';'.join(anchor_errors))
    # Preserve the complete ordered language line streams, including whitespace and punctuation.
    for language in (0, 1):
        before = tuple(line for cue in doc.cues for line in parts[cue.id][language])
        after = tuple(line for cue in output for line in (cue.lines[:line_counts[cue.id]] if language == 0 else cue.lines[line_counts[cue.id]:]))
        require(before == after, '合并正文保真失败')
    result = audit('merge-source' if source_only else 'merge', doc, {'output': result_bytes}, cue_count=len(output), groups=details,
                   layout={'mode': layout['mode'], 'target_line_counts': line_counts})
    return result_bytes, result


def wrap(data, plan):
    doc = parse(data)
    check_source(doc, plan)
    profile = plan.get('profile', {})
    if profile.get('mode') == 'preserve':
        return data, audit('wrap', doc, {'output': data}, changed=0, policy='preserve')
    require(profile.get('tokenization') == 'whitespace', '未适配断词方式；请显式使用preserve模式')
    maximum = integer(profile.get('max_units'), '每行字符上限', 1)
    require(profile.get('max_lines') == 2, '当前换行器只支持最多两行')
    minimum_words = integer(profile.get('second_line_min_words'), '第二行最少词数', 1)
    unit = profile.get('length_unit')
    require(unit in {'utf16', 'codepoints'}, '缺少字符计数单位')
    length = lambda s: len(s.encode('utf-16-le')) // 2 if unit == 'utf16' else len(s)
    changed, preserved, blocks = 0, 0, []
    for cue in doc.cues:
        target, source = partition(cue, plan.get('layout'))
        words = ' '.join(target).split()
        joined = ' '.join(words)
        lines = (joined,) if length(joined) <= maximum else None
        if lines is None:
            for point in range(len(words) - minimum_words, 0, -1):
                first, second = ' '.join(words[:point]), ' '.join(words[point:])
                if length(first) <= maximum and length(second) <= maximum:
                    lines = (first, second)
                    break
        if lines is None:
            preserved += 1
            blocks.append(cue.raw)
            continue
        require(' '.join(lines).split() == words, '换行词序不一致')
        new_lines = lines + source
        changed += new_lines != cue.lines
        blocks.append(cue.header + doc.eol.join(new_lines) + cue.separator)
    result_bytes = doc.bom + ''.join(blocks).encode('utf-8')
    checked = parse(result_bytes)
    require([(c.id, c.start, c.end) for c in checked.cues] == [(c.id, c.start, c.end) for c in doc.cues], '换行改变时间或编号')
    return result_bytes, audit('wrap', doc, {'output': result_bytes}, changed=changed, unwrapped_preserved=preserved)


def accept_alignment(source, aligned, duration_ms):
    original, result = parse(source, allow_overlap=True), parse(aligned)
    integer(duration_ms, '视频时长', 1)
    require([(c.id, c.lines) for c in original.cues] == [(c.id, c.lines) for c in result.cues], '对齐结果改变编号、正文或顺序')
    require(result.cues[-1].end <= duration_ms, '对齐字幕越过视频末尾')
    return aligned, audit('accept_alignment', original, {'output': aligned}, cue_count=len(result.cues),
                          aligned_input_sha256=sha(aligned), duration_ms=duration_ms,
                          listening_verified=False)


def concatenate(manifest):
    rows = manifest.get('segments')
    require(isinstance(rows, list) and len(rows) >= 2, '合并至少需要两段字幕')
    require(all(type(r.get('ordinal')) is int for r in rows) and [r.get('ordinal') for r in rows] == list(range(1, len(rows) + 1)), '段序须明确为1至N，不能按文件名猜测')
    output, audits, paths = [], [], set()
    last_video_end = 0
    for row in rows:
        start, duration = integer(row.get('start_ms'), '视频起点'), integer(row.get('duration_ms'), '视频时长', 1)
        require(start >= last_video_end, '视频范围重叠或倒序')
        require(isinstance(row.get('placement_evidence'), str) and row['placement_evidence'].strip(), '缺少视频起点/时长依据')
        path = Path(row['srt']).resolve(strict=True)
        require(str(path).casefold() not in paths, '分段字幕路径重复')
        paths.add(str(path).casefold())
        data = path.read_bytes()
        require(row.get('sha256') == sha(data), '分段字幕已变化')
        doc = parse(data)
        require(doc.cues[-1].end <= duration, '字幕超出对应视频时长')
        for cue in doc.cues:
            output.append(Cue(str(len(output) + 1), cue.start + start, cue.end + start, cue.lines))
        audits.append({'ordinal': row['ordinal'], 'source_sha256': sha(data), 'start_ms': start,
                       'duration_ms': duration, 'cue_count': len(doc.cues), 'placement_evidence': row['placement_evidence']})
        last_video_end = start + duration
    data = serialize(output)
    parse(data)
    return data, {'operation': 'concat', 'segments': audits, 'cue_count': len(output), 'output_sha256': sha(data), 'resolve_verified': False}


def publish(files, inputs=()):
    resolved = [Path(p).resolve() for p in files]
    keys = [str(p).casefold() for p in resolved]
    require(len(keys) == len(set(keys)), '输出路径重复')
    require(not set(keys) & {str(Path(p).resolve()).casefold() for p in inputs}, '输出不得替换输入')
    require(all(not p.exists() for p in resolved), '输出已存在，拒绝覆盖')
    for path, data in zip(resolved, files.values()):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('xb') as stream:
            stream.write(data)
        require(path.read_bytes() == data, '输出回读不一致')


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['inspect', 'translate', 'merge', 'wrap', 'accept-alignment', 'concat'])
    parser.add_argument('--input'); parser.add_argument('--plan'); parser.add_argument('--aligned')
    parser.add_argument('--duration-ms', type=int); parser.add_argument('--output'); parser.add_argument('--target-output')
    parser.add_argument('--report', required=True)
    args = parser.parse_args(argv)
    plan = json.loads(Path(args.plan).read_text(encoding='utf-8-sig')) if args.plan else None
    data = Path(args.input).read_bytes() if args.input else None
    inputs = [p for p in (args.input, args.plan, args.aligned) if p]
    files = {}
    if args.command == 'inspect':
        doc = parse(data)
        result = {'source_sha256': sha(data), 'cues': [{'id': c.id, 'start_ms': c.start, 'end_ms': c.end, 'lines': c.lines} for c in doc.cues]}
    elif args.command == 'translate':
        require(args.output and args.target_output, '翻译输出须指定双语和纯目标语路径')
        require(args.output != args.target_output, '双语与纯目标语输出须不同')
        outputs, result = translate(data, plan)
        files.update({args.output: outputs['bilingual'], args.target_output: outputs['target']})
    else:
        require(args.output, '缺少输出路径')
        if args.command == 'merge':
            output, result = merge(data, plan)
        elif args.command == 'wrap':
            output, result = wrap(data, plan)
        elif args.command == 'accept-alignment':
            output, result = accept_alignment(data, Path(args.aligned).read_bytes(), args.duration_ms)
        else:
            output, result = concatenate(plan)
            inputs.extend(row['srt'] for row in plan['segments'])
        files[args.output] = output
    if plan is not None:
        result['plan_sha256'] = sha(Path(args.plan).read_bytes())
    require(args.report not in files, '报告不能与字幕输出相同')
    files[args.report] = json_bytes(result)
    publish(files, inputs)
    print(json.dumps({'command': args.command, 'output': args.output, 'report': args.report}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(f'未完成：{error}', file=sys.stderr)
        sys.exit(2)
