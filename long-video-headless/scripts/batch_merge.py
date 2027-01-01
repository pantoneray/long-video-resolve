#!/usr/bin/env python3
# coding: utf-8
"""One-command parallel multi-language subtitle merger for long-video-headless.

Modeled on fine_batch.py's process pool architecture:
1. Enforces the mandatory pre-merge hard-boundary checkpoint inventory & confirmation gate.
2. Builds (or reuses) the unified ST1 Chinese master groups once.
3. Fans out all target languages in parallel worker processes via delivery_plan.team_merge().
4. Emits resolve-04-manifest.json, batch-merge-summary.json, optional HTML acceptance report,
   and optionally imports directly into DaVinci Resolve 04 timeline + .drp verification.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from fractions import Fraction
import html
import json
import re
import os
from pathlib import Path
import sys
import time

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from course_plan import load, require, safe, sha
from delivery_plan import (
    context,
    frame_ms,
    prepare_chinese_master,
    record,
    subtitle_boundaries,
    team_merge,
)
from merge_policy import REGIONAL_ALIASES, language_policy, regional_code
from subtitles import count_units, parse, serialize

# Canonical aliases for auto-discovering language SRT files inside --srt-dir
EXTRA_ALIASES = {
    **REGIONAL_ALIASES,
    'es': ['西语', '西班牙文', 'spanish', 'español'],
    'sv': ['瑞典文', 'swedish', 'svenska'],
    'hi': ['印地文', 'hindi', 'हिन्दी'],
    'ja': ['日文', '日本語', 'japanese'],
    'ar': ['阿语', '阿拉伯文', 'arabic'],
    'yue': ['广东话', '粵語', 'cantonese'],
    'uk': ['乌克兰语', '乌克兰', 'ukrainian', 'uk'],
    'it': ['意大利语', '意大利', 'italian', 'it'],
    'mg': ['马达加斯加语', '马达加斯加', '马尔加什语', 'malagasy', 'mg'],
    'he': ['希伯来语', '希伯来', 'hebrew', 'he', 'iw'],
    'fr': ['法语', '法文', 'french', 'fr'],
    'my': ['缅甸语', '缅甸', '缅语', 'burmese', 'myanmar', 'my'],
    'tr': ['土耳其语', '土耳其', 'turkish', 'tr'],
    'de': ['德语', '德文', 'german', 'de'],
    'ta': ['泰米尔语', '泰米尔', 'tamil', 'ta'],
    'mn': ['蒙古语', '蒙语', '蒙古', 'mongolian', 'mn'],
    'id': ['印尼语', '印度尼西亚语', '印尼', 'indonesian', 'id'],
}


def _load_language_catalog() -> dict[str, dict]:
    rates_path = SKILL_ROOT / 'assets' / 'language-rates.json'
    data = json.loads(rates_path.read_text(encoding='utf-8'))
    return data.get('languages') or {}


def _fmt_ms(ms: int) -> str:
    ms = max(0, int(ms))
    s, rem = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f'{h:02d}:{m:02d}:{s:02d}.{rem:03d}'


def _normalize_line(text: str) -> str:
    return ' '.join(text.replace('\u3000', ' ').split()).strip()


def extract_target_only_srt(srt_path: Path, source_cues, out_path: Path) -> tuple[Path, bool]:
    """If srt_path is bilingual (target lines followed by exact Chinese source lines), strip the trailing
    Chinese lines cleanly; otherwise return the original path unchanged.
    """
    raw = srt_path.read_bytes()
    cues = parse(raw).cues
    require(len(cues) == len(source_cues), f'{srt_path.name} 条数 ({len(cues)}) 与中文源稿 ({len(source_cues)}) 不符')

    bilingual_hits = 0
    for src, tgt in zip(source_cues, cues):
        n_zh = len(src.lines)
        if len(tgt.lines) > n_zh:
            tail = [_normalize_line(x) for x in tgt.lines[-n_zh:]]
            zh_norm = [_normalize_line(x) for x in src.lines]
            if tail == zh_norm:
                bilingual_hits += 1

    # Treat as bilingual when >=90% of cues end with the exact Chinese source lines
    if cues and bilingual_hits >= max(1, int(len(cues) * 0.9)):
        stripped = []
        for src, tgt in zip(source_cues, cues):
            n_zh = len(src.lines)
            if len(tgt.lines) > n_zh and [_normalize_line(x) for x in tgt.lines[-n_zh:]] == [_normalize_line(x) for x in src.lines]:
                kept_lines = list(tgt.lines[:-n_zh])
            elif len(tgt.lines) > 1 and any('\u4e00' <= ch <= '\u9fff' for ch in tgt.lines[-1]):
                kept_lines = list(tgt.lines[:-1])
            else:
                kept_lines = list(tgt.lines)
            require(kept_lines, f'{srt_path.name} 第 {tgt.id} 条剥离中文后无译文行')
            stripped.append(type(tgt)(id=src.id, start=src.start, end=src.end, lines=kept_lines))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(serialize(stripped))
        return out_path, True
    return srt_path, False


def discover_languages_from_dir(
    srt_dir: Path,
    *,
    only_codes: list[str] | None = None,
    team_version: str = 'v1',
) -> list[dict]:
    """Discover language SRTs inside srt_dir using canonical names and ISO codes."""
    catalog = _load_language_catalog()
    target_codes = list(dict.fromkeys(regional_code(c) for c in (only_codes or catalog)))
    srt_files = sorted(p for p in srt_dir.glob('*.srt') if p.is_file() and not p.name.startswith('.'))

    found = []
    used_paths = set()
    for code in target_codes:
        meta = catalog.get(code)
        if not meta:
            continue
        aliases = [meta['name'], code, *EXTRA_ALIASES.get(code, [])]
        matched = None
        # 1) Exact stem match
        for p in srt_files:
            if p in used_paths:
                continue
            stem_l = p.stem.lower()
            if any(stem_l == a.lower() for a in aliases):
                matched = p
                break
        # 2) Token/substring match (e.g. "课程名_德语.srt" or "de_proofread.srt")
        if matched is None:
            for p in srt_files:
                if p in used_paths:
                    continue
                stem_l = p.stem.lower()
                region = {'ur': 'pk', 'bn': 'bd', 'pl': 'pl'}.get(code)
                if region and re.search(
                    rf'(?<![a-z]){code}[-_](?!{region}(?![a-z]))[a-z]{{2}}(?![a-z])', stem_l):
                    continue
                if any((re.search(r'(?<![a-z])' + re.escape(a.lower()) + r'(?![a-z])', stem_l)
                        if a.isascii() else a.lower() in stem_l) for a in aliases):
                    matched = p
                    break
        if matched is not None:
            used_paths.add(matched)
            found.append({
                'code': code,
                'name': meta['name'],
                'srt_path': str(matched.resolve()),
                'team_version': team_version,
            })
    return found


def build_checkpoint_inventory(course_path: Path, run_dir: Path, *, timing_mode: str = 'no-black-escalate') -> dict:
    """Build the mandatory 6-category hard-boundary checkpoint inventory before formal merge."""
    manifest, rough, edit, snapshot, chinese, binding = context(course_path, run_dir)
    fps = Fraction(manifest['source']['rate'])
    fixed, details = subtitle_boundaries(
        run_dir, edit, snapshot, rough.get('insert_boundaries', []),
        ignore_pre_speech_gaps=(timing_mode == 'no-black-escalate'),
    )
    categories = {
        'qa_section_starts': [],
        'speaker_switches': [],
        'protected_audio_spans': [],
        'physical_displays': [],
        'stage3_red_alerts': [],
        'inserts': [],
    }
    for frame_str, m in sorted((snapshot.get('markers') or {}).items(), key=lambda kv: int(kv[0])):
        f = int(frame_str)
        dur = max(1, int(m.get('duration') or 1))
        color = str(m.get('color') or '')
        name = str(m.get('name') or '')
        note = str(m.get('note') or '')
        entry = {
            'frame': f,
            'duration_frames': dur,
            'timecode': _fmt_ms(frame_ms(f, fps)),
            'color': color,
            'name': name,
            'note': note[:160],
        }
        if color == 'Yellow':
            categories['qa_section_starts'].append(entry)
        elif color == 'Blue':
            categories['speaker_switches'].append(entry)
        elif color == 'Cyan' and '开口前空档' not in f'{name} {note}':
            categories['protected_audio_spans'].append(entry)
        elif color == 'Purple':
            categories['physical_displays'].append(entry)
        elif color == 'Red':
            categories['stage3_red_alerts'].append(entry)
    for ins in rough.get('insert_boundaries') or []:
        categories['inserts'].append({
            'event_id': ins.get('event_id'),
            'protected_audio_kind': ins.get('protected_audio_kind'),
            'frames': ins.get('axis02_frames') or [
                (ins.get('before') or {}).get('frame'),
                (ins.get('after') or {}).get('frame'),
            ],
        })
    return {
        'course': manifest.get('course'),
        'binding_timeline': binding.get('timeline_id'),
        'timing_mode': timing_mode,
        'fixed_boundary_count': len(fixed),
        'category_counts': {k: len(v) for k, v in categories.items()},
        'categories': categories,
    }


def _merge_one_worker(job: dict) -> dict:
    """Worker entrypoint executed in a child process via ProcessPoolExecutor."""
    t0 = time.monotonic()
    code = job['code']
    name = job['name']
    try:
        res = team_merge(
            Path(job['course_path']),
            Path(job['run_dir']),
            Path(job['team_json']),
            Path(job['review_json']),
            timing_mode=job['timing_mode'],
            moderate_max_ratio=job['moderate_max_ratio'],
            master_groups_path=Path(job['master_groups_path']) if job.get('master_groups_path') else None,
        )
        elapsed = round(time.monotonic() - t0, 3)
        if isinstance(res, dict) and res.get('status') != 'ready':
            return {
                'code': code,
                'name': name,
                'status': res.get('status', 'failed'),
                'elapsed_seconds': elapsed,
                'result': res,
            }
        merge_path = Path(res['path'] if isinstance(res, dict) else res)
        receipt = load(merge_path)
        srt_path = Path((receipt.get('srt') or {}).get('path') or '')
        rate_adjs = receipt.get('rate_adjustments') or []
        summary = receipt.get('rate_adjustment_summary') or {}
        apricot = sum(1 for a in rate_adjs if a.get('resolve_clip_color') == 'Apricot')
        chocolate = sum(1 for a in rate_adjs if a.get('resolve_clip_color') == 'Chocolate')
        max_ratio = max((float(a.get('actual_speedup_ratio', a.get('speedup_ratio', 1.0))) for a in rate_adjs), default=1.0)
        pol = language_policy(code)
        cues = parse(srt_path.read_bytes()).cues if srt_path.is_file() else []
        eff_chars = 0
        total_ms = 0
        tlc = receipt.get('target_line_counts') or {}
        for c in cues:
            n_tgt = int(tlc.get(c.id, max(1, len(c.lines) - 1)))
            eff_chars += count_units(c.lines[:n_tgt], pol['counter'])
            total_ms += max(0, c.end - c.start)
        eff_cpm = round(eff_chars / (total_ms / 60000.0), 1) if total_ms > 0 else 0.0
        return {
            'code': code,
            'name': name,
            'status': 'ready',
            'elapsed_seconds': elapsed,
            'merge_path': str(merge_path),
            'srt_path': str(srt_path),
            'xlsx_path': str((receipt.get('xlsx') or {}).get('path') or ''),
            'blocks': len(cues),
            'rate_unit': pol['rate_unit'], 'counter': pol['counter'], 'units': eff_chars,
            'effective_chars': eff_chars,
            'effective_cpm': eff_cpm,
            'limit_cpm': pol['rate'],
            'apricot_count': apricot,
            'chocolate_count': chocolate,
            'max_speedup_ratio': round(max_ratio, 3),
            'rate_adjustment_summary': summary,
            'fine_edit_review_blocks': [
                {
                    'group': a.get('group'),
                    'start_ms': a.get('start_ms'),
                    'end_ms': a.get('end_ms'),
                    'speedup_ratio': round(float(a.get('actual_speedup_ratio', a.get('speedup_ratio', 1.0))), 3),
                }
                for a in rate_adjs if a.get('needs_fine_edit_review')
            ],
        }
    except Exception as exc:
        return {
            'code': code,
            'name': name,
            'status': 'error',
            'elapsed_seconds': round(time.monotonic() - t0, 3),
            'error': f'{type(exc).__name__}: {exc}',
        }


def render_batch_merge_html(summary: dict, out_path: Path) -> Path:
    """Render a crisp 1-page HTML acceptance report for all merged languages."""
    rows_html = []
    for r in summary.get('languages') or []:
        ok = r.get('status') == 'ready'
        badge = '<span class="ok">READY</span>' if ok else f'<span class="err">{html.escape(str(r.get("status")))}</span>'
        label = {'hiragana':'假名', 'hindi_syllables':'音节', 'letters_digits_spaces':'字符含空格',
                 'whitespace_words':'词'}.get(r.get('counter'), '有效字符')
        rows_html.append(
            f'<tr>'
            f'<td><strong>{html.escape(r.get("name",""))}</strong> ({html.escape(r.get("code",""))})</td>'
            f'<td>{badge}</td>'
            f'<td>{r.get("blocks", "-")}</td>'
            f'<td>{r.get("effective_cpm", "-")} / {r.get("limit_cpm", "-")} {label}/分</td>'
            f'<td class="apricot">{r.get("apricot_count", 0)}</td>'
            f'<td class="choc">{r.get("chocolate_count", 0)}</td>'
            f'<td>{r.get("max_speedup_ratio", "-")}x</td>'
            f'<td>{r.get("elapsed_seconds", "-")}s</td>'
            f'</tr>'
        )
    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>{html.escape(str(summary.get('course', '多语种合并字幕报告')))} · 合并字幕验收报告</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;max-width:1040px;margin:28px auto;padding:0 18px;color:#1f2328;line-height:1.55}}
h1{{font-size:22px;margin-bottom:6px}}
.meta{{color:#57606a;font-size:13px;margin-bottom:18px}}
.cards{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:18px}}
.card{{border:1px solid #d0d7de;border-radius:10px;padding:12px 14px;background:#f6f8fa}}
.card .k{{font-size:12px;color:#57606a}}.card .v{{font-size:20px;font-weight:700;margin-top:2px}}
table{{width:100%;border-collapse:collapse;font-size:14px}}
th,td{{border:1px solid #d0d7de;padding:8px 10px;text-align:left}}
th{{background:#f6f8fa}}
.ok{{background:#dafbe1;color:#116329;padding:2px 7px;border-radius:99px;font-size:12px;font-weight:600}}
.err{{background:#ffebe9;color:#cf222e;padding:2px 7px;border-radius:99px;font-size:12px;font-weight:600}}
.apricot{{color:#9a6700;font-weight:600}}.choc{{color:#a40e26;font-weight:700}}
</style></head><body>
<h1>{html.escape(str(summary.get('course', '多语种合并字幕')))} · 并发合并字幕验收报告</h1>
<div class="meta">模式：{html.escape(str(summary.get('timing_mode')))} ｜ 并发进程：{summary.get('workers')} ｜ 总墙钟耗时：<strong>{summary.get('total_wall_seconds')}s</strong> ｜ 状态：{html.escape(str(summary.get('status')))}</div>
<div class="cards">
  <div class="card"><div class="k">语种成功数</div><div class="v">{summary.get('ready_count')} / {summary.get('language_count')}</div></div>
  <div class="card"><div class="k">总字幕块数（含 ST1）</div><div class="v">{summary.get('total_blocks_with_st1')}</div></div>
  <div class="card"><div class="k">Apricot 轻加速 (≤1.25x)</div><div class="v">{summary.get('total_apricot')}</div></div>
  <div class="card"><div class="k">Chocolate 精剪必查 (&gt;1.25x)</div><div class="v">{summary.get('total_chocolate')}</div></div>
</div>
<table><thead><tr>
  <th>语种</th><th>状态</th><th>块数</th><th>实际语速 / 基准语速</th><th>Apricot</th><th>Chocolate</th><th>最大倍速</th><th>单语耗时</th>
</tr></thead><tbody>{''.join(rows_html)}</tbody></table>
</body></html>"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding='utf-8')
    return out_path


def run_batch_merge(
    course_path: Path,
    run_dir: Path,
    review_path: Path,
    *,
    srt_dir: Path | None = None,
    teams_manifest: Path | None = None,
    only_languages: list[str] | None = None,
    team_version: str = 'v1',
    master_groups_path: Path | None = None,
    timing_mode: str = 'no-black-escalate',
    moderate_max_ratio: float = 1.25,
    workers: int | None = None,
    output_dir: Path | None = None,
    checkpoints_confirmed: bool = False,
    html_report: Path | None = None,
    import_resolve: bool = False,
    resolve_project: str | None = None,
    resolve_timeline_name: str | None = None,
    export_drp: Path | None = None,
) -> dict:
    wall_start = time.monotonic()
    course_path = Path(course_path).resolve()
    run_dir = Path(run_dir).resolve()
    review_path = Path(review_path).resolve()
    out_dir = (Path(output_dir) if output_dir else (run_dir / 'batch-merge')).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest, _, _, _, chinese_path, binding = context(course_path, run_dir)
    base_review = load(review_path)

    # 1. Mandatory pre-merge hard-boundary checkpoint confirmation gate
    confirmed = bool(checkpoints_confirmed or base_review.get('checkpoints_confirmed') is True)
    inventory = build_checkpoint_inventory(course_path, run_dir, timing_mode=timing_mode)
    inv_path = out_dir / 'checkpoint-inventory.json'
    inv_path.write_text(json.dumps(inventory, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if not confirmed:
        return {
            'status': 'awaiting-checkpoint-confirmation',
            'checkpoint': 'pre-subtitle-merge',
            'must_notify_user': True,
            'message': '正式合并前须先向人工展示粗剪交付结果与以下 6 类硬边界卡点清单并获得签字确认（确认后传 --checkpoints-confirmed 或在 review 中写 checkpoints_confirmed: true）。',
            'human_review_prompt': {
                'checkpoint': 'pre-subtitle-merge',
                'must_notify_user': True,
                'message': '【合并前主动提示】粗剪已就绪，请在执行正式字幕合并前，先邀请人工查看粗剪交付结果并核对以下 6 类卡点清单（确认无误后带 --checkpoints-confirmed 重跑）。',
                'category_counts': inventory['category_counts'],
            },
            'checkpoint_inventory_path': str(inv_path),
            'category_counts': inventory['category_counts'],
            'fixed_boundary_count': inventory['fixed_boundary_count'],
        }

    # 2. Build or verify Chinese ST1 master groups once
    t_master = time.monotonic()
    if master_groups_path is None:
        master_res = prepare_chinese_master(course_path, run_dir, review_path, out_dir / 'chinese-master-groups.json')
        master_groups_path = Path(master_res['path'])
        st1_srt = Path(master_res['st1_srt'])
        st1_blocks = int(master_res['groups_count'])
    else:
        master_groups_path = Path(master_groups_path).resolve()
        mg_doc = load(master_groups_path)
        st1_srt = Path((mg_doc.get('st1_chinese_srt') or {}).get('path') or master_groups_path.with_name('ST1_中文合并源稿.srt'))
        st1_blocks = len(mg_doc.get('groups') or [])
    master_seconds = round(time.monotonic() - t_master, 3)

    # 3. Discover & prepare per-language team + review files
    if teams_manifest is not None:
        raw_list = load(Path(teams_manifest))
        lang_entries = raw_list.get('languages') if isinstance(raw_list, dict) else raw_list
        require(isinstance(lang_entries, list) and lang_entries, 'teams_manifest 缺少有效的 languages 列表')
    else:
        require(srt_dir is not None and Path(srt_dir).is_dir(), '须提供 --srt-dir 或 --teams-manifest')
        lang_entries = discover_languages_from_dir(Path(srt_dir), only_codes=only_languages, team_version=team_version)
        require(lang_entries, f'在 {srt_dir} 中未找到匹配语种的 .srt 文件')

    if only_languages:
        want = {regional_code(c) for c in only_languages}
        lang_entries = [e for e in lang_entries if regional_code(str(e['code'])) in want]
        require(lang_entries, f'过滤语种 {sorted(want)} 后无匹配条目')

    source_cues = parse(chinese_path.read_bytes()).cues
    prep_dir = out_dir / 'prep'
    prep_dir.mkdir(parents=True, exist_ok=True)
    jobs = []
    for entry in lang_entries:
        code = regional_code(str(entry['code']))
        name = str(entry.get('name') or _load_language_catalog().get(code, {}).get('name') or code)
        ver = str(entry.get('team_version') or team_version)
        src_srt = Path(entry['srt_path']).resolve()
        require(src_srt.is_file(), f'语种字幕文件不存在：{src_srt}')
        target_srt, was_bilingual = extract_target_only_srt(
            src_srt, source_cues, prep_dir / f'{code}-target-only.srt'
        )
        team_doc = {
            'schema': 1,
            'binding': binding,
            'status': 'approved-final',
            'language': name,
            'language_code': code,
            'version': ver,
            'srt': record(target_srt),
            'original_input_srt': str(src_srt),
            'stripped_from_bilingual': was_bilingual,
        }
        team_json = prep_dir / f'team-{code}.json'
        team_json.write_text(json.dumps(team_doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        team_sha = sha(team_json)

        lang_review = dict(base_review)
        lang_review['binding'] = binding
        lang_review['team_manifest_sha256'] = team_sha
        lang_review['language_code'] = code
        lang_review['timing_mode'] = timing_mode
        lang_review.setdefault('evidence', 'batch-merge parallel run with confirmed checkpoints')
        review_json = prep_dir / f'review-{code}.json'
        review_json.write_text(json.dumps(lang_review, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

        jobs.append({
            'code': code,
            'name': name,
            'course_path': str(course_path),
            'run_dir': str(run_dir),
            'team_json': str(team_json),
            'review_json': str(review_json),
            'timing_mode': timing_mode,
            'moderate_max_ratio': float(moderate_max_ratio),
            'master_groups_path': str(master_groups_path),
        })

    # 4. Execute all target languages in parallel worker processes
    n_workers = max(1, min(int(workers or min(6, os.cpu_count() or 4)), len(jobs)))
    results_by_code = {}
    if n_workers == 1:
        for j in jobs:
            r = _merge_one_worker(j)
            results_by_code[r['code']] = r
    else:
        with ProcessPoolExecutor(max_workers=n_workers) as pool:
            futs = {pool.submit(_merge_one_worker, j): j['code'] for j in jobs}
            for fut in as_completed(futs):
                r = fut.result()
                results_by_code[r['code']] = r

    ordered_results = [results_by_code[j['code']] for j in jobs]
    ready_results = [r for r in ordered_results if r.get('status') == 'ready']
    failed_results = [r for r in ordered_results if r.get('status') != 'ready']

    # 5. Write Resolve 04 manifest
    resolve_manifest = {
        'schema': 1,
        'course': manifest.get('course'),
        'st1_chinese_srt': str(st1_srt),
        'master_groups_path': str(master_groups_path),
        'languages': [
            {
                'code': r['code'],
                'name': r['name'],
                'srt_path': r['srt_path'],
                'merge_path': r['merge_path'],
            }
            for r in ready_results
        ],
    }
    manifest_path = out_dir / 'resolve-04-manifest.json'
    manifest_path.write_text(json.dumps(resolve_manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    total_wall = round(time.monotonic() - wall_start, 3)
    summary = {
        'status': 'ready' if not failed_results else 'partial-failure',
        'course': manifest.get('course'),
        'timing_mode': timing_mode,
        'moderate_max_ratio': moderate_max_ratio,
        'workers': n_workers,
        'master_seconds': master_seconds,
        'total_wall_seconds': total_wall,
        'language_count': len(ordered_results),
        'ready_count': len(ready_results),
        'failed_count': len(failed_results),
        'st1_blocks': st1_blocks,
        'total_blocks_with_st1': st1_blocks + sum(r.get('blocks', 0) for r in ready_results),
        'total_apricot': sum(r.get('apricot_count', 0) for r in ready_results),
        'total_chocolate': sum(r.get('chocolate_count', 0) for r in ready_results),
        'resolve_manifest_path': str(manifest_path),
        'checkpoint_inventory_path': str(inv_path),
        'languages': ordered_results,
    }

    if html_report is not None:
        report_file = render_batch_merge_html(summary, Path(html_report))
        summary['html_report_path'] = str(report_file)

    if import_resolve and not failed_results:
        from headless_timeline import import_merged_subtitles_to_resolve
        summary['resolve_import'] = import_merged_subtitles_to_resolve(
            run_dir,
            manifest_path,
            project_name=resolve_project,
            timeline_name=resolve_timeline_name,
            export_drp=export_drp,
        )

    resolve_done = bool(import_resolve and not failed_results and summary.get('resolve_import'))
    if not failed_results:
        summary['human_review_prompt'] = {
            'checkpoint': 'post-subtitle-merge',
            'must_notify_user': True,
            'resolve_imported': resolve_done,
            'timeline': (summary.get('resolve_import') or {}).get('timeline'),
            'total_apricot': summary['total_apricot'],
            'total_chocolate': summary['total_chocolate'],
            'html_report_path': summary.get('html_report_path'),
            'resolve_manifest_path': str(manifest_path),
            'message': (
                f'【合并后主动提示】多语种合并字幕已导入达芬奇 04 轴（{summary["resolve_import"].get("timeline")}），'
                f'共 {summary["total_blocks_with_st1"]} 块（Apricot {summary["total_apricot"]} / Chocolate {summary["total_chocolate"]}），请先请人工在达芬奇看一眼 04 轴与验收报告再决定导出/上传。'
                if resolve_done else
                f'【合并后主动提示】多语种合并字幕已完成（共 {summary["total_blocks_with_st1"]} 块，Apricot {summary["total_apricot"]} / Chocolate {summary["total_chocolate"]}）。'
                '下一步请用 resolve-04-manifest.json 导入达芬奇 04 轴，并在导入后立即主动提示人工查看 04 轴与验收报告再导出/上传。'
            ),
        }

    summary_path = out_dir / 'batch-merge-summary.json'
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    summary['summary_path'] = str(summary_path)
    return summary


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course', type=Path, required=True)
    p.add_argument('--run', type=Path, required=True)
    p.add_argument('--review', type=Path, required=True, help='Base review JSON (with speakers_by_cue / groups / max_duration_ms)')
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument('--srt-dir', type=Path, help='Directory containing proofread language .srt files (target-only or bilingual)')
    src.add_argument('--teams-manifest', type=Path, help='Explicit JSON listing languages=[{code,name,srt_path,team_version}]')
    p.add_argument('--languages', nargs='+', default=None, help='Optional language codes to include (e.g. de fr mn my ta)')
    p.add_argument('--team-version', default='v1')
    p.add_argument('--master-groups', type=Path, default=None, help='Optional pre-built chinese-master-groups.json')
    p.add_argument('--timing-mode', choices=('no-black-escalate', 'shared-padding'), default='no-black-escalate')
    p.add_argument('--moderate-max-ratio', type=float, default=1.25)
    p.add_argument('--workers', type=int, default=None, help='Parallel worker processes (default: min(6, cpu_count))')
    p.add_argument('--output-dir', type=Path, default=None)
    p.add_argument('--checkpoints-confirmed', action='store_true',
                   help='Confirm the 6-category hard-boundary checkpoint inventory has been reviewed by human')
    p.add_argument('--html-report', type=Path, default=None, help='Optional path to write 1-page HTML acceptance report')
    p.add_argument('--import-resolve', action='store_true', help='Also import all merged tracks into DaVinci Resolve 04 timeline')
    p.add_argument('--project', default=None, help='Resolve project name for --import-resolve')
    p.add_argument('--timeline-name', default=None, help='Resolve 04 timeline name for --import-resolve')
    p.add_argument('--export-drp', type=Path, default=None, help='Optional .drp export & color verification path')
    a = p.parse_args(argv)

    res = run_batch_merge(
        a.course,
        a.run,
        a.review,
        srt_dir=a.srt_dir,
        teams_manifest=a.teams_manifest,
        only_languages=a.languages,
        team_version=a.team_version,
        master_groups_path=a.master_groups,
        timing_mode=a.timing_mode,
        moderate_max_ratio=a.moderate_max_ratio,
        workers=a.workers,
        output_dir=a.output_dir,
        checkpoints_confirmed=a.checkpoints_confirmed,
        html_report=a.html_report,
        import_resolve=a.import_resolve,
        resolve_project=a.project,
        resolve_timeline_name=a.timeline_name,
        export_drp=a.export_drp,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get('status') in ('ready', 'awaiting-checkpoint-confirmation') else 1


if __name__ == '__main__':
    raise SystemExit(main())
