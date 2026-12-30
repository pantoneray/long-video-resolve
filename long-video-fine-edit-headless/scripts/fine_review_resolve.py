"""Open the current Headless edit with Resolve-native bilingual subtitles for manual review."""
from argparse import ArgumentParser
from collections import defaultdict
from contextlib import ExitStack
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile
import json
import os
import re
import subprocess
import sys

from PIL import Image

from fine_overlay import ass_time, stage_fonts
from fine_body_headless import RC19_SUBTITLE_PROFILES, verified_font_paths, include_medium_faces, local_body_style
from fine_caption_layout import (MIN_TARGET_CHINESE_GAP_PX, MIN_TARGET_FIRST_LINE_WORDS, native_line_length,
                                 NATIVE_SUBTITLE_CHARACTERS_PER_LINE)
from fine_runtime import Runtime, bound_file, fingerprint, load, obs, record, require, wait_for_lock
from fine_timeline import captions_data, rate_of
from fine_video_fades import POLICY as VIDEO_FADE_POLICY, resolve_fades, title_fades
from fine_silence_comparison import (APPROVAL_POLICY as SILENCE_APPROVAL_POLICY,
                                     CLIP_COLOR, GATE_POLICY as SILENCE_GATE_POLICY,
                                     comparison_inputs, pre_ripple_comparison_inputs,
                                     read_approved_cuts_from_timeline, validate_human_silence_approval)
from fine_silence_preferences import (PREFERENCES_POLICY, build_preferences_from_approval,
                                      load_course_preferences, save_preferences)
from fine_timeline_review_prefs import apply_timeline_review_edits
from fine_dedication_outro import append_outro_to_snapshot
from fine_title_headless import visible_box
from fine_resolve_subtitle_regions import (FORMAT, LAYOUT, display_cues, inspect_fonts, native_bindings, region_styles, require_line_length,
                                           verify_fonts, verify_regions, write_regions)
from fine_resolve_a1_curves import A1CurveError, clip_curves, native_curve_effects, use_baked_a1, verify_curve_archive
from fine_resolve_bins import ensure_language_bins, ensure_media_pool_hierarchy
from fine_subtitle_preview import record_subtitle_editor_checks, subtitle_preview_checks
from fine_subtitle_preview import subtitle_rewrap_focus as subtitle_rewrap_focus

def packet_inputs(packet_path):
    packet=load(packet_path)
    timeline=load(bound_file(packet['timeline']))
    plan=load(bound_file(packet['overlay']))
    subtitle=bound_file(packet['subtitle'])
    require(packet['timeline_revision']==timeline['fingerprint']==fingerprint(timeline)
            and packet['handoff_id']==plan['binding']['handoff_id']
            and timeline['timeline_id']==plan['binding']['timeline_id']
            and subtitle.read_bytes()==captions_data(timeline), '审阅包的时间线、字幕或飞标版本不符')
    for path in (packet['clean_ass'],packet['burned_ass']):
        bound_file(path)
    return packet,timeline,plan,subtitle


def build_assets(packet, timeline, plan, directory):
    """Use the existing flight-title stills, or rasterize legacy title events only."""
    schedule = {row['kind']: row['frames'] for row in reversed(plan['clips'])}
    if plan.get('role_images'):
        require(set(schedule) == set(plan['role_images']), 'Review title schedule mismatch')
        return {'titles': {kind: record(bound_file(plan['role_images'][kind])) for kind in schedule}}
    if not schedule:
        return {'titles': {}}
    directory.mkdir(parents=True, exist_ok=True)
    result = {}
    renderer = Runtime(directory, {}).render_environment['ffmpeg']['path']
    lines = bound_file(packet['clean_ass']).read_text(encoding='utf-8-sig').splitlines()
    transitions = defaultdict(list)
    for line in lines:
        if line.startswith('Dialogue: '):
            fields = line.split(',', 9)
            transitions[tuple(fields[1:3])].append(fields)
    rate = rate_of(timeline)
    header = [row for row in lines if not row.startswith('Dialogue: ')]
    events = []
    for i, (start, end) in enumerate(schedule.values()):
        fields_at_time = transitions.get((ass_time(start, rate), ass_time(end, rate)))
        require(fields_at_time, '飞标缺少同版画面 ASS 条目')
        for fields in fields_at_time:
            events.append(','.join([fields[0], ass_time(i, Fraction(1)), ass_time(i + 1, Fraction(1)), *fields[3:]]))
    width, height = plan['dimensions']
    with TemporaryDirectory(dir=directory) as tmp:
        work = Path(tmp)
        stage_fonts(verified_font_paths(plan), work/'fonts')
        (work/'review.ass').write_text('\n'.join(header + events) + '\n', encoding='utf-8-sig')
        subprocess.run([renderer, '-nostdin', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                        f'color=c=black@0.0:s={width}x{height}:r=1,format=rgba', '-vf',
                        'ass=review.ass:fontsdir=fonts:alpha=1', '-frames:v', str(len(schedule)),
                        '-pix_fmt', 'rgba', '-threads', '1', '-start_number', '0', 'still-%05d.png'],
                       cwd=work, check=True)
        for i, key in enumerate(schedule):
            source = work/f'still-{i:05}.png'
            with Image.open(source) as image:
                box = visible_box(image)
                require(box and 0 < box[0] < box[2] < width and 0 < box[1] < box[3] < height,
                        f'飞标 {key} 无可见像素或超出画面')
            tag = ''.join(chr(97 + (i//26**power) % 26) for power in (2, 1, 0))
            target = directory/f'title-{tag}-still.png'
            if target.is_file():
                require(record(target)['sha256'] == record(source)['sha256'], '飞标缓存存在其他渲染版本')
            else:
                source.replace(target)
            result[key] = record(target)
    return {'titles': result}


def path_key(path):
    return os.path.normcase(str(Path(path).resolve(strict=True)))


def track_items(timeline,kind,index):
    return sorted(timeline.GetItemListInTrack(kind,index) or [],key=lambda clip:clip.GetStart())


def item_path(item):
    media=item.GetMediaPoolItem()
    require(media,'片段缺少媒体池项目')
    return path_key(media.GetClipProperty('File Path'))


def media_span(item):
    return item_path(item),item.GetStart(),item.GetEnd(),item.GetLeftOffset()


def planned_span(row):
    return path_key(row['path']),row['start'],row['end'],row['src']


def fades(row):
    return {'FadeIn':row.get('fade_in_frames',0),'FadeOut':row.get('fade_out_frames',0)}


def marker_rows(rows):
    return {str(round(float(frame))):{k:row.get(k,'') for k in ('color','name','note','duration','customData')}
            for frame,row in rows.items()}


ENABLED={('video',1),('video',3),('video',4),('audio',1),('subtitle',1)}
TRACKS={'video':4,'audio':2,'subtitle':1}


def restore_audio_properties(timeline, snapshot):
    """DRT import can drop fades on disabled audio tracks, so reapply the bound edit."""
    for index in (1, 2):
        items = track_items(timeline, 'audio', index)
        rows = [row for row in snapshot['tracks']['audio'] if row['track'] == index]
        require([media_span(item) for item in items] == [planned_span(row) for row in rows],
                f'A{index} 导入后片段内容变动，不能应用增益或淡化')
        for item, row in zip(items, rows, strict=True):
            gain = row.get('gain_db', 0)
            if not row.get('gain_keyframes') and abs(float(item.GetProperty('AudioVolume')) - gain) >= .011:
                require(item.SetProperty('AudioVolume', gain), f'不能恢复 A{index} 增益')
            if item.GetFades() != fades(row):
                require(item.SetFades(fades(row)), f'不能恢复 A{index} 淡化')


def comparison_tracks(timeline, snapshot, *, apply=False):
    """Use timeline-item color only. Never color the shared media pool master."""
    for kind, names in snapshot['comparison_tracks'].items():
        for index, name in enumerate(names, 1):
            if apply:
                require(timeline.SetTrackName(kind, index, name), f'不能命名 {kind}{index}')
            require(timeline.GetTrackName(kind, index) == name, f'对照轴 {kind}{index} 轨道名称不符')
        rows = [r for r in snapshot['tracks'][kind] if r['track'] == 1]
        items = track_items(timeline, kind, 1)
        require([media_span(i) for i in items] == [planned_span(r) for r in rows],
                f'对照轴 {kind}1 素材或源帧不符')
        for item, row in zip(items, rows, strict=True):
            orange = row.get('clip_color') == CLIP_COLOR
            if apply and orange:
                require(item.SetClipColor(CLIP_COLOR), f"不能设置橘黄色片段 {kind}1 帧 {row['start']}")
            require((item.GetClipColor() == CLIP_COLOR) == orange,
                    f"对照轴 {kind}1 帧 {row['start']} 橘黄色范围不符")


def named_timeline(project, name):
    matches = [t for i in range(1, project.GetTimelineCount()+1)
               if (t := project.GetTimelineByIndex(i)).GetName() == name]
    require(len(matches) <= 1, f'有重名的时间线 {name}')
    return matches[0] if matches else None


def planned_audio_links(row, audio_spans):
    """Return exact contained audio clip spans to link for a video row.

    Legacy snapshots created before the cross-cut fix recorded clipped intersection spans
    when a restored continuous audio clip crossed a V1 camera cut. Skip only those
    strictly-clipped cross-cut fragments while failing loudly on any other mismatch.
    """
    exact = set(audio_spans)
    resolved = []
    for span in row.get('audio_links', []):
        key = tuple(span)
        if key in exact:
            if row['start'] <= key[0] < key[1] <= row['end']:
                resolved.append([key[0], key[1]])
            continue
        covering = [a for a in audio_spans if a[0] <= key[0] < key[1] <= a[1]
                    and (a[0] < row['start'] or a[1] > row['end'])]
        require(len(covering) == 1, f'音画链接区间 {key} 缺少对应的完整音频片段')
    return sorted(resolved)


def review_tracks(overlays):
    if not overlays.get(5):
        return TRACKS, ENABLED
    return {**TRACKS, 'video': 5}, ENABLED | {('video', 5)}


def tibetan_stills(plan, cues, directory, runtime=None):
    """R2 has one font per caption. Composite just affected rows above V4."""
    from fine_overlay import TIBETAN, header, render_matte
    from hashlib import sha256
    selected = [cue for cue in cues if len(cue['lines']) > 1 and
                any(TIBETAN.search(line) for line in cue['lines'][1])]
    if not selected:
        return []
    metrics = {str(row['cue_id']):row for row in plan['caption_style']['glyph_readback']}
    style = plan['caption_style']['settings']
    w,h = plan['dimensions']
    base = header(w, h, style['font'], style['size'], style['bottom'])
    directory.mkdir(parents=True, exist_ok=True)
    runtime = runtime or Runtime(directory, {})
    result = []
    with TemporaryDirectory(dir=directory) as tmp:
        work = Path(tmp)
        stage_fonts(verified_font_paths(plan), work/'fonts')
        for cue in selected:
            item = metrics.get(str(cue['cue_id']), {})
            events = item.get('tibetan_ass')
            require(events and cue['lines'][1] == [item.get('tibetan_line')],
                    '藏文所在中文行与本版排版不符，请重新运行字幕排版')
            tag = sha256((base+events).encode()).hexdigest()[:24]
            path = directory/f'zh-{tag}-still.png'
            box = render_matte(runtime, work, (w,h), base+events, 'zh.png')
            require(box and 0 < box[0] < box[2] < w and 0 < box[1] < box[3] < h,
                    '藏文字幕无可见像素或超出画面')
            if path.exists():
                require(obs.sha(path) == obs.sha(work/'zh.png'), '藏文字幕画面与本版不符')
            else:
                (work/'zh.png').replace(path)
            cue['zh_still'] = record(path)
            result.append((cue['start'],cue['end'],path))
    return result


def verify_timeline(timeline,snapshot,overlays,cues):
    for key,value in snapshot['settings'].items():
        require(Fraction(str(timeline.GetSetting(key)))==Fraction(value), f'达芬奇时间线设置不符 {key}')
    require((timeline.GetStartFrame(),timeline.GetEndFrame())==(snapshot['start'],snapshot['end']),
            '达芬奇时间线范围不符')
    tracks, enabled = review_tracks(overlays)
    for kind,count in tracks.items():
        require(timeline.GetTrackCount(kind)==count,f'{kind} 轨道数不同')
        for index in range(1,count+1):
            require(timeline.GetIsTrackEnabled(kind,index)==((kind,index) in enabled),
                    f'{kind}{index} 轨道启用状态不同')
    for kind,count in (('video',3),('audio',2)):
        for index in range(1,count+1):
            expected=[r for r in snapshot['tracks'][kind] if r['track']==index]
            items=track_items(timeline,kind,index)
            require([media_span(x) for x in items]==[planned_span(r) for r in expected],
                    f'{kind}{index} 素材和源帧回读不符')
            if kind=='audio':
                for item,row in zip(items,expected,strict=True):
                    gain, applied_fades = float(item.GetProperty('AudioVolume')), item.GetFades()
                    require((row.get('gain_keyframes') or abs(gain-row.get('gain_db',0))<.011) and applied_fades==fades(row),
                            f'A{index} 帧 {row["start"]} 增益或淡化回读不符：'
                            f'{gain}/{applied_fades}，应为 {row.get("gain_db",0)}/{fades(row)}')
            else:
                audio_spans = [(r['start'], r['end']) for r in snapshot['tracks']['audio'] if r['track'] == index]
                for item,row in zip(items,expected,strict=True):
                    linked=sorted([[clip.GetStart(),clip.GetEnd()] for clip in item.GetLinkedItems() or []
                                   if clip.GetTrackTypeAndIndex()[0]=='audio'])
                    require(linked==planned_audio_links(row, audio_spans),f'V{index} 音画链接回读不符')
    actual=[(x.GetStart(),x.GetEnd(),x.GetName().replace('\u2028','\n').replace('\r\n','\n'))
            for x in track_items(timeline,'subtitle',1)]
    require(actual == [(r['start'], r['end'], '\n'.join(r['lines'][0])) for r in cues],
            'S1 目标语区域正文和帧位回读不符')
    for index,rows in overlays.items():
        items=track_items(timeline,'video',index)
        actual=[(x.GetStart(),x.GetEnd(),item_path(x)) for x in items]
        require(actual==[(a,b,path_key(path)) for a,b,path in rows],f'V{index} 同版画面回读不符')
    require(marker_rows(timeline.GetMarkers() or {})==marker_rows(snapshot['markers']),'时间线标记回读不符')


def insert_items(project,pool,timeline,folder,snapshot,overlays):
    from fine_edit import append_media
    from resolve_course import get_media
    require(project.SetCurrentTimeline(timeline) and timeline.SetStartTimecode('00:00:00:00'),
            '不能打开新时间线或设置起始时码')
    tracks, enabled = review_tracks(overlays)
    for kind,count in tracks.items():
        for index in range(1,count+1):
            if timeline.GetTrackCount(kind)<index:
                added=timeline.AddTrack(kind,'stereo') if kind=='audio' else timeline.AddTrack(kind)
                require(added,f'不能创建 {kind}{index}')
    media={}
    def find_media(path):
        key=path_key(path)
        if key not in media:
            media[key]=get_media(pool,folder,Path(path))
        return media[key]
    for kind,media_type in (('video',1),('audio',2)):
        groups=defaultdict(list)
        for row in snapshot['tracks'][kind]:
            groups[(row['track'],row['path'])].append(row)
        for (index,path),rows in groups.items():
            spans=[(r['src'],r['src']+r['end']-r['start'],r['start']) for r in rows]
            actual=append_media(pool,find_media(path),spans,media_type,index)
            require([media_span(x) for x in actual]==[planned_span(r) for r in rows],f'{kind}{index} 导入差异')
    for index in (1,2):
        rows=[r for r in snapshot['tracks']['audio'] if r['track']==index]
        for item,row in zip(track_items(timeline,'audio',index),rows,strict=True):
            if row.get('gain_keyframes'):
                continue
            gain=row.get('gain_db',0)
            if gain:
                require(item.SetProperty('AudioVolume',gain),f'不能写入 A{index} 增益')
            if any(fades(row).values()):
                require(item.SetFades(fades(row)),f'不能写入 A{index} 淡化')
        audio={(item.GetStart(),item.GetEnd()):item for item in track_items(timeline,'audio',index)}
        audio_spans=sorted(audio)
        video=[r for r in snapshot['tracks']['video'] if r['track']==index]
        for item,row in zip(track_items(timeline,'video',index),video,strict=True):
            links=planned_audio_links(row, audio_spans)
            if links:
                require(timeline.SetClipsLinked([item,*(audio[tuple(span)] for span in links)],True),
                        f'不能链接 V{index} 音画')
    for frame,row in marker_rows(snapshot['markers']).items():
        require(timeline.AddMarker(int(frame),row['color'],row['name'],row['note'],row['duration'],row['customData']),
                f'不能写入标记 {frame}')
    require(pool.SetCurrentFolder(folder),'不能选择透明样式素材箱')
    paths=list(dict.fromkeys(path_key(path) for rows in overlays.values() for _,_,path in rows))
    inventory={path_key(path):item for item in folder.GetClipList() or []
               if (path:=item.GetClipProperty('File Path')) and Path(path).is_file()}
    media.update({path:inventory[path] for path in paths if path in inventory})
    missing=[path for path in paths if path not in media]
    for offset in range(0,len(missing),40):
        group=missing[offset:offset+40]
        imported={}
        for item in pool.ImportMedia(group) or []:
            imported[path_key(item.GetClipProperty('File Path'))]=item
        require(set(imported)==set(group),'不能导入透明样式素材')
        media.update(imported)
    for index,rows in overlays.items():
        for a,b,path in rows:
            source=media[path_key(path)]
            clips=pool.AppendToTimeline([{'mediaPoolItem':source,'mediaType':1,'trackIndex':index,
                                         'startFrame':0,'endFrame':b-a-1,'recordFrame':a}])
            require(clips and len(clips)==1 and clips[0].GetStart()==a,f'V{index} 不能放入 {a}')
            item=clips[0]
            if item.GetEnd()!=b:
                require(item.SetRightOffset(item.GetRightOffset()+item.GetEnd()-b,False,False),f'V{index} 不能修齐 {a}')
    tracks, enabled = review_tracks(overlays)
    for kind,count in tracks.items():
        for index in range(1,count+1):
            active=(kind,index) in enabled
            if timeline.GetIsTrackEnabled(kind,index)!=active:
                require(timeline.SetTrackEnable(kind,index,active),f'不能设置 {kind}{index} 启用状态')


def check_active_review(packet,packet_path,packet_sha):
    pointer=Path(packet['active_pointer'])
    ref=load(pointer)['packet']
    require(ref['sha256']==packet_sha and Path(bound_file(ref)).samefile(packet_path),
            '只能打开当前采用的渲染前审阅包')
    intake=pointer.with_name('active-handoff.json')
    if intake.is_file():
        require(load(intake)['handoff_id']==packet['handoff_id'],'已选用更新的底板交接')



def registered_resolve_library():
    import winreg

    # The .drp association identifies installations away from Program Files
    # even when this command cannot read Resolve.exe's process path.
    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Resolve.exe'),
        (winreg.HKEY_CLASSES_ROOT, r'ResolveDrpFile\shell\open\command'),
    ]
    for root, key in keys:
        try:
            command = winreg.QueryValue(root, key)
        except OSError:
            continue
        executable = re.match(r'^\s*(?:"([^"]+)"|(.+?\.exe))(?:\s|$)', command, re.IGNORECASE)
        if executable:
            path = Path(os.path.expandvars(executable[1] or executable[2]))
            library = path.with_name('fusionscript.dll')
            if path.name.casefold() == 'resolve.exe' and path.is_file() and library.is_file():
                return library
    program_files = Path(os.environ.get('ProgramFiles', r'C:\Program Files'))
    standard = program_files / 'Blackmagic Design' / 'DaVinci Resolve' / 'fusionscript.dll'
    return standard if standard.is_file() else None


def windows_resolve_library():
    library = registered_resolve_library()
    if library is None:
        locate = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                                 '[Console]::OutputEncoding=[Text.Encoding]::UTF8; '
                                 'Get-Process -Name Resolve -ErrorAction SilentlyContinue | '
                                 'Where-Object Path | Select-Object -First 1 -ExpandProperty Path'],
                                capture_output=True, encoding='utf-8', timeout=10)
        if locate.returncode == 0 and locate.stdout.strip():
            candidate = Path(locate.stdout.strip()).with_name('fusionscript.dll')
            if candidate.is_file():
                library = candidate
    return library


def load_sdk_runtime(stack):
    windows = sys.platform == 'win32'
    if sys.platform == 'darwin':
        default_api = Path('/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting')
        default_library = Path('/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so')
    elif windows:
        installation = Path(os.environ.get('ProgramData', r'C:\ProgramData'))/'Blackmagic Design'/'DaVinci Resolve'
        default_api = installation/'Support'/'Developer'/'Scripting'
        default_library = None
    else:
        return
    api = Path(os.environ.get('RESOLVE_SCRIPT_API') or default_api).expanduser()
    directory = api/'Modules'
    if directory.is_dir() and str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
    configured = os.environ.get('RESOLVE_SCRIPT_LIB')
    library = Path(configured).expanduser() if configured else default_library
    if not configured and windows:
        library = windows_resolve_library()
    require(library and library.is_file(),
            '找不到达芬奇脚本库。请将 RESOLVE_SCRIPT_LIB 设为本机 fusionscript.dll 或 fusionscript.so 的完整路径')
    if configured != str(library):
        os.environ['RESOLVE_SCRIPT_LIB'] = str(library)
        if configured is None:
            stack.callback(os.environ.pop, 'RESOLVE_SCRIPT_LIB', None)
        else:
            stack.callback(os.environ.__setitem__, 'RESOLVE_SCRIPT_LIB', configured)
    if windows:
        stack.enter_context(os.add_dll_directory(str(library.parent)))


def check_font_installation(locale):
    from resolve_course import sdk, sdk_lock

    registry = load(RC19_SUBTITLE_PROFILES)
    profiles = {**registry['profiles'], **registry.get('additional_profiles',{})}
    require(locale == 'all' or locale in profiles, f'未知的字幕语种代码：{locale}')
    codes = list(profiles) if locale == 'all' else [locale]
    per_language = {code: region_styles({'caption_style': {'settings': local_body_style(profiles[code]['style'])}})
                    for code in codes}
    styles = [style for regions in per_language.values() for style in regions]
    bindings = native_bindings(styles)
    with ExitStack() as stack, sdk_lock():
        load_sdk_runtime(stack)
        resolve = sdk()
        active = inspect_fonts(resolve, styles, bindings)
        version = resolve.GetVersionString()
    for row in active:
        pair = (row['family'], row['face'])
        row['approved_file'] = row.get('path') if row['status']=='exact' else None
        row['locales'] = [code for code, styles in per_language.items()
                          if any((s['family'], s['face']) == pair for s in styles)]
    ready = all(row['status']=='exact' for row in active)
    return {'status': 'fusion-preflight-passed' if ready else 'blocked', 'resolve_version': version,
            'font_probe': 'Fusion.FontManager', 'editor_font_status': 'pending-editor-confirmation',
            'editor_check_hint': '剪辑页核对原生字幕字体和实际画面，粤语仅 R1，其余 R1／R2',
            'fonts': active}


def native_inputs(packet_path):
    packet, snapshot, plan, _ = packet_inputs(packet_path)
    packet_sha = record(packet_path)['sha256']
    check_active_review(packet, packet_path, packet_sha)
    require(packet.get('caption_format') == FORMAT, '请用新版 Headless 刷新渲染前索引以生成达芬奇双语分区')
    caption_style = plan['caption_style']
    settings = caption_style['settings']
    approved_profile = caption_style.get('source') == 'rc19-headless-mapped-profile'
    native_layout = None
    if approved_profile:
        layout = settings['layout']
        line_limit = settings.get('native_characters_per_line')
        french = settings.get('caption_locale') == 'fr'
        abugida = settings.get('caption_locale') in ('my', 'ta')
        valid_limit = (line_limit is None if french else
                       (line_limit is None or (type(line_limit) is int and 1 <= line_limit <= NATIVE_SUBTITLE_CHARACTERS_PER_LINE))
                       if abugida else
                       type(line_limit) is int and 1 <= line_limit <= NATIVE_SUBTITLE_CHARACTERS_PER_LINE)
        require(settings.get('minimum_target_first_line_words') == MIN_TARGET_FIRST_LINE_WORDS
                and (layout.get('minimum_target_chinese_gap_px') == MIN_TARGET_CHINESE_GAP_PX or (layout.get('gap_basis')=='fill' and layout.get('enforce_gaps')))
                and valid_limit,
                '此审阅包缺少第一行词数、双语可见间距或原生行长校验，请重跑 5.12')
        registry = load(RC19_SUBTITLE_PROFILES)
        profiles = {**registry['profiles'], **registry.get('additional_profiles',{})}
        profile = profiles.get(settings.get('caption_locale'))
        if profile:
            # Older 5.12 results still supply their approved text and fonts.
            # Apply the currently packaged region placement during import.
            calibrated = local_body_style(profile['style'])
            native_layout = calibrated['layout']
            if french:
                require(all(settings.get(k) == calibrated[k] for k in (
                    'target_font','chinese_font','outline','outline_rgb','shadow_x','shadow_y','shadow_blur'))
                    and all(layout.get(k) == native_layout[k] for k in ('native_width_mode','max_width_px')),
                    '法语字体、描边、阴影或像素宽度与当前模板不符，请重跑 5.12')
            if 'native_single_line_drop_px' in native_layout:
                require(all(settings['target_font'].get(key) == calibrated['target_font'].get(key)
                            for key in ('font', 'style', 'size'))
                        and settings['line_spacing'] == calibrated['line_spacing'],
                        '目标语字体、字号或行距与末行校准参数不符，请重跑 5.12')
    styles = region_styles(plan, native_layout=native_layout)
    if approved_profile:
        bindings = caption_style.get('font_bindings') or {}
        require(all(f"{style['family']}|{style['face']}" in bindings for style in styles),
                '原生双语分区缺少核定字体文件记录，请重跑 5.12')
        if settings.get('caption_locale')=='my' and layout.get('enforce_gaps'):
            require(styles[0]['size'] == profiles['my']['style']['target_font']['size'],
                    '缅语字号已更新，请重跑 5.12 重算字形和位置')
    return packet, snapshot, plan, packet_sha, display_cues(snapshot, plan), styles


def read_project_line_limit(project):
    setting = str(project.GetSetting('limitSubtitleCPL'))
    require(re.fullmatch(r'[1-9][0-9]*', setting), '无法读取达芬奇项目的字幕每行字符上限')
    return int(setting)


def planned_line_limit(project, settings, cues, *, importing):
    """A project CPL lower than the widest shaped line rewraps even an imported DRT."""
    if not cues:
        return None, None
    locale = settings.get('caption_locale')
    if (locale == 'fr' and settings.get('layout', {}).get('native_width_mode') == 'font-advance') or (
        locale in ('my', 'ta') and settings.get('native_characters_per_line') is None
    ):
        current = read_project_line_limit(project)
        needed = max(native_line_length(line) for cue in cues for region in cue['lines'] for line in region)
        if needed > current:
            label = {'fr': '法语', 'my': '缅语', 'ta': '泰米尔语'}.get(locale, locale)
            require(importing, f'当前项目每行上限 {current} 会导致{label}再次折行，请重新导入以调整至 {needed}')
            return needed, current
        return current, None
    return (verify_project_subtitle_limit(project, cues) if settings.get('native_characters_per_line') else None), None


def set_project_line_limit(project, limit):
    require(project.SetSetting('limitSubtitleCPL', str(limit)) and read_project_line_limit(project) == limit,
            f'达芬奇未能设置每行上限 {limit}，请检查工程设置')


def verify_project_subtitle_limit(project, cues):
    limit = read_project_line_limit(project)
    for cue in cues:
        require_line_length([text for region in cue['lines'] for text in region], limit, cue['cue_id'], cue['start'], cue['end'],
                            hint='请在 titles.json 填入实际的 resolve_subtitle_line_limit，重跑 5.12 后再导入')
    return limit


def verify_native_timeline(resolve, timeline, snapshot, overlays, cues, styles, raster, work):
    verify_timeline(timeline, snapshot, overlays, cues)
    with TemporaryDirectory(dir=work) as tmp:
        path = Path(tmp)/'subtitle-readback.drt'
        require(timeline.Export(str(path), resolve.EXPORT_DRT) and path.is_file(), '不能回读达芬奇原生双语分区')
        verify_regions(path, cues, styles, raster, resolve_version=resolve.GetVersionString())
        try:
            verify_curve_archive(path, snapshot)
        except (ValueError, RuntimeError, OSError, ParseError, BadZipFile, KeyError) as exc:
            raise A1CurveError(str(exc)) from exc


def measured_a1(packet, snapshot):
    report = load(bound_file(packet['final_a1_measurement']))
    require(report['sample_peak_pass'] and report['adjusted_true_peak_pass'], '已测 A1 不满足峰值标准')
    require(report.get('adjusted_audio') is True and report.get('pcm'), '缺少同版无损 A1 回退素材')
    import wave
    from fine_media import SAMPLE_RATE, sample
    wav = bound_file(report['pcm'])
    with wave.open(str(wav), 'rb') as f:
        require((f.getnchannels(), f.getsampwidth(), f.getframerate(), f.getnframes())
                == (2, 4, SAMPLE_RATE, sample(snapshot['main_frames'], rate_of(snapshot))),
                'A1 回退素材规格或长度与当前时间线不符')
    return wav


def verify_a1_output(packet, snapshot, wav, directory):
    """Measure the editor-exported A1 PCM on exactly the accepted speech windows."""
    from fine_media import SAMPLE_RATE, probe, sample, stream
    from fine_sound_level import analyze_pcm

    expected = load(bound_file(packet['final_a1_measurement']))
    reference = {tuple(row['frames']): row['lufs'] for row in expected['speech_400ms_windows']}
    runtime = Runtime(directory / 'a1-output-check', {'handoff_id':packet['handoff_id']})
    ffmpeg = runtime.render_environment['ffmpeg']['path']
    with TemporaryDirectory(dir=directory) as tmp:
        normalized = Path(tmp) / 'A1.wav'
        runtime.command([ffmpeg, '-nostdin', '-v', 'error', '-i', wav, '-map', '0:a:0',
                         '-vn', '-c:a', 'pcm_s32le', normalized])
        audio = stream(probe(runtime, normalized), 'audio')
        observed_samples = int(audio['duration_ts']) * Fraction(audio['time_base']) * SAMPLE_RATE
        require((audio['channels'], int(audio['sample_rate']), observed_samples)
                == (2, SAMPLE_RATE, sample(snapshot['main_frames'], rate_of(snapshot))),
                '请导出从时间线起点到正文结束的 48 kHz 立体声 A1，核对同步和范围')
        got = analyze_pcm(Path(tmp), snapshot, [0, snapshot['main_frames']], normalized,
                          [row['frames'] for row in expected['speech_segments']], adjusted=True,
                          comparison_frames=reference, config={'ffmpeg':ffmpeg})
    matches = {tuple(row['frames']): row['lufs'] for row in got.get('comparison_400ms_windows', ())}
    require(matches.keys() == reference.keys(), '达芬奇实际输出的有声窗口与已验版本不齐')
    require(all(value is not None for value in matches.values()), '达芬奇实际输出有已确认的讲话窗变为静音')
    worst = max((abs(matches[key] - value) for key, value in reference.items()), default=0)
    require(worst <= .35, f'达芬奇实际输出与通过验收的 A1 窗口最多相差 {worst:.2f} LU')
    metrics = got['metrics']
    require(all(metrics[key] is None or metrics[key] <= -3 for key in ('sample_peak_dbfs', 'true_peak_dbtp')),
            '达芬奇实际 A1 输出峰值超过 −3 dB')
    return {'status':'passed', 'pcm':record(wav), 'matched_windows':len(matches),
            'max_window_difference_lu':round(worst, 3), 'metrics':metrics}


def import_regions(resolve, project, pool, base, model, output, tag, cues, styles, raster):
    with TemporaryDirectory(dir=output) as tmp:
        source = Path(tmp)/'base.drt'
        target = Path(tmp)/f'Headless R1 R2 {tag}.drt'
        try:
            effects = native_curve_effects(resolve, project, pool, base, model, Path(tmp))
        except (ValueError, RuntimeError, OSError, ParseError, BadZipFile, KeyError) as exc:
            raise A1CurveError(str(exc)) from exc
        require(base.Export(str(source), resolve.EXPORT_DRT), '不能导出当前达芬奇时间线作字幕组装')
        write_regions(source, target, cues, styles, raster, a1_effects=effects,
                      resolve_version=resolve.GetVersionString())
        created = pool.ImportTimelineFromFile(str(target))
    if not (created and created.GetUniqueId() != base.GetUniqueId()):
        if effects:
            raise A1CurveError('不能导入原生双语分区时间线')
        raise ValueError('不能导入原生双语分区时间线')
    return created


HEADLESS_PROJECT_ID = re.compile(r'^[0-9a-f]{64}$')


def verify_project_settings(project, snapshot):
    """Verify Resolve project frame rate and resolution before binding a headless package."""
    from frame_rates import resolve_rate
    settings = snapshot.get('settings') or {}
    for key in ('timelineFrameRate', 'timelineResolutionWidth', 'timelineResolutionHeight'):
        expected = settings.get(key)
        if expected is None:
            continue
        actual = project.GetSetting(key)
        require(actual not in (None, ''), f'无法读取当前达芬奇工程设置 {key}')
        if key == 'timelineFrameRate':
            actual_val = resolve_rate(actual)
            expected_val = resolve_rate(expected)
        else:
            actual_val = Fraction(str(actual))
            expected_val = Fraction(str(expected))
        require(actual_val == expected_val,
                f'当前达芬奇工程设置 {key} 与审阅包不符：{actual} != {expected}')


def verify_resolve_project(project, snapshot, *, target_project=None, target_current_project=False, prior=None):
    """Allow exact Resolve UUID matches, or safely bind a 64-char headless project_id to a Resolve project."""
    require(project is not None, '当前未打开达芬奇项目')
    actual_id = project.GetUniqueId()
    expected_id = snapshot.get('project_id')
    if actual_id == expected_id:
        return {'mode': 'resolve-project-id'}
    if not (isinstance(expected_id, str) and HEADLESS_PROJECT_ID.fullmatch(expected_id)):
        raise ValueError('当前达芬奇项目与审阅包不同')
    verify_project_settings(project, snapshot)
    actual_name = project.GetName()
    actual_label = actual_name.strip() if isinstance(actual_name, str) else ''
    if target_project is not None:
        expected_name = str(target_project).strip()
        require(expected_name and actual_label == expected_name,
                f'当前达芬奇项目（{actual_label or "未知"}）与指定的目标工程（{expected_name or "空"}）不符')
        return {'mode': 'headless-explicit-target-project', 'project_name': actual_label,
                'headless_project_id': expected_id}
    if target_current_project:
        return {'mode': 'headless-current-project', 'project_name': actual_label,
                'headless_project_id': expected_id}
    if prior and prior.get('project_id') == actual_id and prior.get('headless_project_id') == expected_id:
        return {'mode': prior.get('project_binding_mode') or 'headless-receipt-bound',
                'project_name': actual_label, 'headless_project_id': expected_id}
    expected_name = str(snapshot.get('project_name') or '').strip()
    require(expected_name and actual_label == expected_name,
            f'当前达芬奇项目（{actual_label or "未知"}）与无头审阅包工程名（{expected_name or "未记录"}）不同；'
            '请打开同名达芬奇工程，或通过 --target-current-project / --target-project 明确绑定当前达芬奇工程')
    return {'mode': 'headless-project-name', 'project_name': actual_label,
            'headless_project_id': expected_id}


def _apply_course_timeline_review_preferences(packet, packet_path, snapshot, overlays, cues, video_fades, output):
    """Auto-discover course silence-preferences.json and apply shared_timeline_review_edits if present."""
    handoff_path = None
    active_ptr = packet.get('active_pointer')
    if active_ptr and Path(active_ptr).is_file():
        ptr_data = load(active_ptr)
        h_ref = ptr_data.get('handoff')
        if isinstance(h_ref, dict) and h_ref.get('path'):
            handoff_path = Path(h_ref['path'])
        elif isinstance(h_ref, str):
            handoff_path = Path(h_ref)
    if handoff_path is None or not handoff_path.is_file():
        candidate = Path(packet_path).resolve().parent.parent / 'handoff.json'
        if candidate.is_file():
            handoff_path = candidate
    if handoff_path is None or not handoff_path.is_file():
        return snapshot, overlays, cues, video_fades, None
    handoff = load(handoff_path)
    pref_file, pref_data = load_course_preferences(handoff, handoff_path)
    edits = (pref_data or {}).get('shared_timeline_review_edits') if pref_data else None
    if not (pref_file and pref_data and pref_data.get('approved_by_human') is True
            and isinstance(edits, dict) and edits.get('approved_by_human') is True):
        return snapshot, overlays, cues, video_fades, None
    sr_path = Path(packet_path).resolve().parent / 'source-reference.json'
    if not sr_path.is_file():
        return snapshot, overlays, cues, video_fades, None
    source_reference = load(sr_path)
    model, new_overlays, new_cues, new_fades, applied = apply_timeline_review_edits(
        snapshot, overlays, cues, video_fades,
        handoff=handoff, source_reference=source_reference, preferences=pref_data,
    )
    if not applied:
        return snapshot, overlays, cues, video_fades, None
    synced_srt = output / f'review-synced-{model["fingerprint"][:12]}.srt'
    synced_srt.write_bytes(captions_data(model))
    pref_ref = record(pref_file)
    meta = {
        'preferences_path': str(pref_file),
        'preferences_sha256': pref_ref['sha256'],
        'source_language': pref_data.get('source_language'),
        'applied': applied,
        'synced_subtitle': record(synced_srt),
        'main_frames': model['main_frames'],
    }
    return model, new_overlays, new_cues, new_fades, meta


def open_review(packet_path, output, *, editor_checks=(), a1_readback=None, target_project=None,
                target_current_project=False, apply_review_preferences=True):
    from resolve_course import box, sdk, sdk_lock
    output.mkdir(parents=True, exist_ok=True)
    receipt_path = output/'resolve-review-ready.json'
    with wait_for_lock(output/'.resolve-review.lock'):
        packet, snapshot, plan, packet_sha, cues, styles = native_inputs(packet_path)
        require(plan.get('video_fades', {}).get('policy') == VIDEO_FADE_POLICY,
                '请用当前版本续跑精剪，生成包含 5.9 字幕收尾和画面淡化计划的审阅包')
        with ExitStack() as stack, sdk_lock(wait=True):
            load_sdk_runtime(stack)
            check_active_review(packet, packet_path, packet_sha)
            resolve = sdk()
            manager = resolve.GetProjectManager()
            project = manager.GetCurrentProject()
            prior = load(receipt_path) if receipt_path.is_file() else {}
            project_binding = verify_resolve_project(
                project, snapshot, target_project=target_project,
                target_current_project=target_current_project, prior=prior)
            settings = plan['caption_style']['settings']
            project_limit, prior_limit = planned_line_limit(
                project, settings, cues, importing=not (editor_checks or a1_readback))
            bindings = plan['caption_style'].get('font_bindings')
            if cues and plan['caption_style'].get('source') == 'rc19-headless-mapped-profile':
                bindings = native_bindings(styles)
            font_readback = verify_fonts(resolve, styles, bindings) if cues else []
            assets = build_assets(packet, snapshot, plan, output/packet_sha[:20]/'titles')
            overlays = {4: [(*row['frames'], bound_file(assets['titles'][row['kind']]))
                            for row in plan['clips']]}
            planned_video_fades = plan['video_fades']['items']
            review_prefs_meta = None
            model = snapshot
            if apply_review_preferences:
                model, overlays, cues, planned_video_fades, review_prefs_meta = (
                    _apply_course_timeline_review_preferences(
                        packet, packet_path, snapshot, overlays, cues, planned_video_fades, output,
                    )
                )
            tibetan_rows = tibetan_stills(plan, cues, output/packet_sha[:20]/'zh-tibetan')
            if tibetan_rows:
                overlays[5] = tibetan_rows
            outro_meta = packet.get('dedication_outro')
            if isinstance(outro_meta, dict) and outro_meta.get('media'):
                model = append_outro_to_snapshot(model, outro_meta)
            outro_sha = (outro_meta.get('media') or {}).get('sha256') if isinstance(outro_meta, dict) else None
            pref_sha = review_prefs_meta['preferences_sha256'] if review_prefs_meta else None
            pool = project.GetMediaPool()
            previous, original_bin = project.GetCurrentTimeline(), pool.GetCurrentFolder()
            name = snapshot['name']
            review_lang = (plan.get('binding') or {}).get('language') or packet.get('language')
            review_lang_code = settings.get('caption_locale') or packet.get('language_code')
            media_pool_hierarchy = {'checked': False, 'adjusted': False}
            old = named_timeline(project, name)
            same_layout = (prior.get('caption_layout') == LAYOUT and
                           prior.get('region_styles') == json.loads(json.dumps(styles)))
            same_prefs = ((prior.get('timeline_review_preferences') or {}).get('preferences_sha256') == pref_sha)
            same_outro = (((prior.get('dedication_outro') or {}).get('media') or {}).get('sha256') == outro_sha)
            reused = (old and prior.get('review_packet_sha256') == packet_sha
                      and prior.get('project_id', project.GetUniqueId()) == project.GetUniqueId()
                      and prior.get('timeline_id') == old.GetUniqueId() and prior.get('caption_format') == FORMAT
                      and same_layout and same_prefs and same_outro)
            if editor_checks or a1_readback:
                require(reused and previous and previous.GetUniqueId() == old.GetUniqueId(),
                        '请在达芬奇打开本次审阅回执对应的时间线，再记录剪辑页实际检查')
            readback = {'status': 'passed', 'resolve_version': resolve.GetVersionString()}
            preview = {**subtitle_preview_checks(plan, cues, styles, project_limit=project_limit),
                       'resolve_project_characters_per_line': project_limit}
            prior_preview = prior.get('subtitle_preview', {})
            if prior_limit is not None:
                preview['previous_project_characters_per_line'] = prior_limit
            elif reused and 'previous_project_characters_per_line' in prior_preview:
                preview['previous_project_characters_per_line'] = prior_preview['previous_project_characters_per_line']
            same_preview = (reused and prior.get('engineering_readback') == readback
                            and prior.get('font_readback') == font_readback
                            and prior_preview.get('editor_font_checks') == preview.get('editor_font_checks')
                            and prior_preview.get('resolve_project_characters_per_line') == project_limit)
            preview = record_subtitle_editor_checks(preview, editor_checks, prior_preview if same_preview else None, cues=cues)
            # Recording an editor check must never create or switch to another timeline.
            comparison = prior.get('silence_comparison') if reused else None
            compare = not (editor_checks or a1_readback)
            if compare:
                axis, titles, aligned, cuts = comparison_inputs(packet, snapshot, plan, cues, assets)
                axis_name = axis['name']
                old_axis = named_timeline(project, axis_name)
                reuse_axis = (same_layout and old_axis and comparison and
                              comparison.get('timeline_id') == old_axis.GetUniqueId() and
                              comparison.get('revision') == axis['fingerprint'])
            axis_base, axis_created, axis_archived = None, None, False
            base, created, archived = None, None, False
            curve_count = len(clip_curves(model))
            a1 = {'mode':'native-keyframes' if curve_count else 'clip-gains', 'keyframed_clips':curve_count}
            def baked_fallback_model(wav):
                baked = use_baked_a1(snapshot, wav)
                if apply_review_preferences and review_prefs_meta:
                    baked, _, _, _, _ = _apply_course_timeline_review_preferences(
                        packet, packet_path, baked,
                        {4: [(*row['frames'], bound_file(assets['titles'][row['kind']])) for row in plan['clips']]},
                        cues, plan['video_fades']['items'], output,
                    )
                if isinstance(outro_meta, dict) and outro_meta.get('media'):
                    baked = append_outro_to_snapshot(baked, outro_meta)
                return baked

            try:
                if prior_limit is not None:
                    set_project_line_limit(project, project_limit)
                if reused:
                    timeline = old
                    if curve_count and prior.get('a1', {}).get('mode') == 'measured-pcm':
                        model = baked_fallback_model(measured_a1(packet, snapshot))
                        a1 = prior['a1']
                    if not editor_checks:
                        require(project.SetCurrentTimeline(timeline), '不能打开本轮已有的过程时间线')
                else:
                    _, _, lang_asset_folder = ensure_language_bins(
                        pool, review_lang, language_code=review_lang_code,
                        asset_bin_name=f'Headless {packet_sha[:12]}')
                    folder = lang_asset_folder or box(pool, pool.GetRootFolder(), f'Headless {packet_sha[:12]}')
                    require(pool.SetCurrentFolder(folder), '不能打开本轮审阅素材箱')
                    for attempt in range(2 if curve_count else 1):
                        base = pool.CreateEmptyTimeline(f'{name}（组装 {packet_sha[:8]}）')
                        require(base, '不能新建审阅时间线')
                        insert_items(project, pool, base, folder, model, overlays)
                        try:
                            created = import_regions(resolve, project, pool, base, model, output,
                                                     packet_sha[:12], cues, styles, plan['dimensions'])
                            timeline = created
                            require(project.SetCurrentTimeline(timeline), '不能打开原生双语分区时间线')
                            restore_audio_properties(timeline, model)
                            verify_native_timeline(resolve, timeline, model, overlays, cues, styles,
                                                   plan['dimensions'], output)
                            break
                        except A1CurveError as exc:
                            if attempt or not curve_count:
                                raise
                            wav = measured_a1(packet, snapshot)
                            require(project.SetCurrentTimeline(base), '不能恢复本轮临时时间线')
                            require(pool.DeleteTimelines([t for t in (created, base) if t]),
                                    '不能清理关键帧导入测试时间线')
                            base = created = None
                            model = baked_fallback_model(wav)
                            a1 = {'mode':'measured-pcm', 'keyframed_clips':0, 'planned_curves':curve_count,
                                  'reason':str(exc), 'pcm':record(wav)}
                if reused:
                    verify_native_timeline(resolve, timeline, model, overlays, cues, styles, plan['dimensions'], output)
                    if prior.get('a1', {}).get('actual_output'):
                        a1['actual_output'] = prior['a1']['actual_output']
                video_fades = resolve_fades(timeline, planned_video_fades, apply=bool(created))
                if a1_readback:
                    a1['actual_output'] = verify_a1_output(packet, snapshot, a1_readback, output)
                if compare:
                    if reuse_axis:
                        review_axis = old_axis
                    else:
                        _, _, lang_asset_folder = ensure_language_bins(
                            pool, review_lang, language_code=review_lang_code,
                            asset_bin_name=f'Headless {packet_sha[:12]}')
                        folder = lang_asset_folder or box(pool, pool.GetRootFolder(), f'Headless {packet_sha[:12]}')
                        require(pool.SetCurrentFolder(folder), '不能打开对照轴素材箱')
                        axis_base = pool.CreateEmptyTimeline(f'{axis_name}（组装 {packet_sha[:8]}）')
                        require(axis_base, '不能新建静音刀口对照轴')
                        insert_items(project, pool, axis_base, folder, axis, titles)
                        axis_created = import_regions(resolve, project, pool, axis_base, axis, output,
                                                      'cuts-' + packet_sha[:12], aligned, styles, plan['dimensions'])
                        review_axis = axis_created
                    require(project.SetCurrentTimeline(review_axis), '不能打开静音刀口对照轴')
                    if axis_created:
                        restore_audio_properties(review_axis, axis)
                    comparison_tracks(review_axis, axis, apply=bool(axis_created))
                    verify_native_timeline(resolve, review_axis, axis, titles, aligned, styles, plan['dimensions'], output)
                    switches = title_fades(titles[4], rate_of(axis))
                    axis_fades = resolve_fades(review_axis, switches, apply=bool(axis_created))
                    comparison = {'title_fades': axis_fades, 'timeline_id': review_axis.GetUniqueId(), 'timeline_name': axis_name,
                                  'revision': axis['fingerprint'], 'source': packet['silence'],
                                  'main_frames': axis['main_frames'], 'subtitle_count': len(aligned),
                                  'cut_count': len(cuts), 'cut_frames': sum(b-a for a, b in cuts),
                                  'clip_color': CLIP_COLOR, 'readback': 'passed'}
                with wait_for_lock(Path(packet['active_pointer']).with_name('.handoff.lock')):
                    check_active_review(packet, packet_path, packet_sha)
                    bound_file(packet['subtitle'])
                    if axis_created:
                        require(pool.DeleteTimelines([axis_base]), '不能清理临时对照时间线')
                        axis_base = None
                        if old_axis:
                            axis_archived = old_axis.SetName(f'{axis_name}（旧版 {old_axis.GetUniqueId()[:8]}）')
                            require(axis_archived, '不能归档旧静音对照轴')
                        require(axis_created.SetName(axis_name) and axis_created.GetName() == axis_name,
                                '不能设置静音对照轴名称')
                    if created:
                        require(pool.DeleteTimelines([base]), '不能清理临时组装时间线')
                        base = None
                        if old:
                            archived = old.SetName(f'{name}（旧版 {old.GetUniqueId()[:8]}）')
                            require(archived, '不能归档旧过程时间线')
                        require(timeline.SetName(name), '不能恢复约定的过程时间线名称')
                    if not editor_checks:
                        if not a1_readback:
                            media_pool_hierarchy = ensure_media_pool_hierarchy(
                                project, pool,
                                current_language=review_lang,
                                current_language_code=review_lang_code,
                                current_timeline_names=tuple(t for t in (name, axis_name if compare else None) if t),
                            )
                        require(project.SetCurrentTimeline(timeline) and resolve.OpenPage('edit')
                                and project.GetCurrentTimeline().GetUniqueId() == timeline.GetUniqueId(),
                                '不能打开本轮过程时间线')
                        require(manager.SaveProject(), '不能保存已核对的双语分区时间线')
                        if a1['mode'] == 'native-keyframes':
                            with TemporaryDirectory(dir=output) as tmp:
                                audit = Path(tmp)/'saved-a1.drt'
                                require(project.GetCurrentTimeline().Export(str(audit),resolve.EXPORT_DRT),
                                        '不能回读保存后的 A1 音量关键帧')
                                verify_curve_archive(audit,model)
            except BaseException:
                if prior_limit is not None and read_project_line_limit(project) != prior_limit:
                    set_project_line_limit(project, prior_limit)
                if previous:
                    project.SetCurrentTimeline(previous)
                temporary = [t for t in (axis_created, axis_base, created, base) if t]
                if temporary:
                    pool.DeleteTimelines(temporary)
                if axis_archived:
                    old_axis.SetName(axis_name)
                if archived:
                    old.SetName(name)
                raise
            finally:
                if original_bin:
                    try:
                        pool.SetCurrentFolder(original_bin)
                    except Exception:
                        pass
            receipt = {'handoff_id': packet['handoff_id'], 'review_packet_sha256': packet_sha,
                       'timeline_id': timeline.GetUniqueId(), 'timeline_name': name,
                       'project_id': project.GetUniqueId(),
                       **({'project_name': project_binding['project_name'],
                           'headless_project_id': project_binding['headless_project_id'],
                           'project_binding_mode': project_binding['mode']}
                          if project_binding.get('headless_project_id') else {}),
                       'subtitle_count': len(cues),
                       'region_counts': {'target': len(cues), 'chinese': len(cues)},
                       'title_count': len(overlays[4]), 'caption_format': FORMAT, 'caption_layout': LAYOUT,
                       'caption_locale': plan['caption_style']['settings'].get('caption_locale'),
                       'region_styles': styles, 'silence_comparison': comparison,
                       'subtitle': (review_prefs_meta['synced_subtitle'] if review_prefs_meta else packet['subtitle']),
                       **({'zh_tibetan_stills': [c['zh_still'] for c in cues if c.get('zh_still')]}
                          if tibetan_rows else {}),
                       'font_readback': font_readback,
                       'engineering_readback': readback, 'subtitle_preview': preview, 'a1':a1,
                       'video_fades': video_fades,
                       **({'media_pool_hierarchy': media_pool_hierarchy} if media_pool_hierarchy.get('checked') else {}),
                       **({'dedication_outro': model['dedication_outro']} if model.get('dedication_outro') else {}),
                       **({'timeline_review_preferences': review_prefs_meta} if review_prefs_meta else {})}
            with wait_for_lock(Path(packet['active_pointer']).with_name('.handoff.lock')):
                check_active_review(packet, packet_path, packet_sha)
                obs.atomic(receipt_path, receipt)
            return record(receipt_path)


def comparison_styles(language_code):
    registry = load(RC19_SUBTITLE_PROFILES)
    profiles = {**registry['profiles'], **registry.get('additional_profiles',{})}
    profile = profiles.get(language_code) or profiles['en']
    style_settings = local_body_style(profile['style'])
    return region_styles({'caption_style': {'settings': style_settings}}), style_settings


def open_silence_comparison(packet_path, output, *, target_project=None, target_current_project=False):
    """Import the pre-5.6 Resolve silence comparison timeline for mandatory human review."""
    from resolve_course import box, sdk, sdk_lock
    output.mkdir(parents=True, exist_ok=True)
    receipt_path = output / 'silence-comparison-ready.json'
    with wait_for_lock(output / '.resolve-review.lock'):
        packet = load(packet_path)
        packet_sha = record(packet_path)['sha256']
        axis, overlays, cues, cuts = pre_ripple_comparison_inputs(packet)
        styles, _ = comparison_styles(packet.get('language_code'))
        raster = packet.get('dimensions') or [1920, 1080]
        with ExitStack() as stack, sdk_lock(wait=True):
            load_sdk_runtime(stack)
            resolve = sdk()
            manager = resolve.GetProjectManager()
            project = manager.GetCurrentProject()
            prior = load(receipt_path) if receipt_path.is_file() else {}
            project_binding = verify_resolve_project(
                project, axis, target_project=target_project,
                target_current_project=target_current_project, prior=prior)
            pool = project.GetMediaPool()
            previous, original_bin = project.GetCurrentTimeline(), pool.GetCurrentFolder()
            axis_name = axis['name']
            comp_lang = packet.get('language') or packet.get('language_name')
            comp_lang_code = packet.get('language_code')
            media_pool_hierarchy = {'checked': False, 'adjusted': False}
            old_axis = named_timeline(project, axis_name)
            reused = (
                old_axis
                and prior.get('policy') == SILENCE_GATE_POLICY
                and prior.get('comparison_packet_sha256') == packet_sha
                and prior.get('marked_fingerprint') == packet['marked_fingerprint']
                and prior.get('project_id', project.GetUniqueId()) == project.GetUniqueId()
                and prior.get('timeline_id') == old_axis.GetUniqueId()
                and prior.get('revision') == axis['fingerprint']
                and prior.get('caption_format') == FORMAT
                and prior.get('caption_layout') == LAYOUT
            )
            axis_base, axis_created, axis_archived = None, None, False
            try:
                if reused:
                    review_axis = old_axis
                else:
                    _, _, lang_asset_folder = ensure_language_bins(
                        pool, comp_lang, language_code=comp_lang_code,
                        asset_bin_name=f'Headless Silence {packet_sha[:12]}')
                    folder = lang_asset_folder or box(pool, pool.GetRootFolder(), f'Headless Silence {packet_sha[:12]}')
                    require(pool.SetCurrentFolder(folder), '不能打开对照轴素材箱')
                    axis_base = pool.CreateEmptyTimeline(f'{axis_name}（组装 {packet_sha[:8]}）')
                    require(axis_base, '不能新建静音刀口对照轴')
                    insert_items(project, pool, axis_base, folder, axis, overlays)
                    axis_created = import_regions(resolve, project, pool, axis_base, axis, output,
                                                  'pre56-' + packet_sha[:12], cues, styles, raster)
                    review_axis = axis_created
                require(project.SetCurrentTimeline(review_axis), '不能打开静音刀口对照轴')
                if axis_created:
                    restore_audio_properties(review_axis, axis)
                comparison_tracks(review_axis, axis, apply=bool(axis_created))
                verify_native_timeline(resolve, review_axis, axis, overlays, cues, styles, raster, output)
                if axis_created:
                    require(pool.DeleteTimelines([axis_base]), '不能清理临时对照时间线')
                    axis_base = None
                    if old_axis:
                        axis_archived = old_axis.SetName(f'{axis_name}（旧版 {old_axis.GetUniqueId()[:8]}）')
                        require(axis_archived, '不能归档旧静音对照轴')
                    require(axis_created.SetName(axis_name) and axis_created.GetName() == axis_name,
                            '不能设置静音对照轴名称')
                media_pool_hierarchy = ensure_media_pool_hierarchy(
                    project, pool,
                    current_language=comp_lang,
                    current_language_code=comp_lang_code,
                    current_timeline_names=(axis_name,),
                )
                require(project.SetCurrentTimeline(review_axis) and resolve.OpenPage('edit')
                        and project.GetCurrentTimeline().GetUniqueId() == review_axis.GetUniqueId(),
                        '不能打开静音刀口对照轴')
                require(manager.SaveProject(), '不能保存静音刀口对照轴')
            except BaseException:
                if previous:
                    project.SetCurrentTimeline(previous)
                temporary = [t for t in (axis_created, axis_base) if t]
                if temporary:
                    pool.DeleteTimelines(temporary)
                if axis_archived and old_axis:
                    old_axis.SetName(axis_name)
                raise
            finally:
                if original_bin:
                    try:
                        pool.SetCurrentFolder(original_bin)
                    except Exception:
                        pass
            receipt = {
                'policy': SILENCE_GATE_POLICY,
                'handoff_id': packet['handoff_id'],
                'comparison_packet': record(packet_path),
                'comparison_packet_sha256': packet_sha,
                'marked_fingerprint': packet['marked_fingerprint'],
                'timeline_id': review_axis.GetUniqueId(),
                'timeline_name': axis_name,
                'project_id': project.GetUniqueId(),
                **({'project_name': project_binding['project_name'],
                    'headless_project_id': project_binding['headless_project_id'],
                    'project_binding_mode': project_binding['mode']}
                   if project_binding.get('headless_project_id') else {}),
                'revision': axis['fingerprint'],
                'main_frames': axis['main_frames'],
                'subtitle_count': len(cues),
                'proposed_cuts': cuts,
                'cut_count': len(cuts),
                'cut_frames': sum(b - a for a, b in cuts),
                'clip_color': CLIP_COLOR,
                'caption_format': FORMAT,
                'caption_layout': LAYOUT,
                'readback': 'passed',
                **({'media_pool_hierarchy': media_pool_hierarchy} if media_pool_hierarchy.get('checked') else {}),
            }
            obs.atomic(receipt_path, receipt)
            return record(receipt_path)


def approve_silence_comparison(packet_path, output, *, exclude_cuts=(), restore_cuts=(),
                               reviewer='human-editor', note='已人工审阅达芬奇静音刀口对照轴',
                               target_project=None, target_current_project=False,
                               save_preferences_path=None, auto_save_preferences=True):
    """Read back the human-reviewed comparison timeline in Resolve, write silence-approval.json, and persist preferences."""
    from resolve_course import sdk, sdk_lock
    output.mkdir(parents=True, exist_ok=True)
    receipt_path = output / 'silence-comparison-ready.json'
    with wait_for_lock(output / '.resolve-review.lock'):
        packet = load(packet_path)
        require(isinstance(packet, dict) and packet.get('policy') == SILENCE_GATE_POLICY,
                '缺少有效的 5.5 静音刀口对照包')
        packet_sha = record(packet_path)['sha256']
        require(receipt_path.is_file(),
                '请先运行 --silence-comparison 在达芬奇生成【对齐与静音刀口对照】时间线，再执行人工批准')
        comp = load(receipt_path)
        require(isinstance(comp, dict)
                and comp.get('policy') == SILENCE_GATE_POLICY
                and comp.get('comparison_packet_sha256') == packet_sha
                and comp.get('marked_fingerprint') == packet['marked_fingerprint']
                and comp.get('readback') == 'passed',
                '达芬奇静音刀口对照轴回执已过期或与当前 5.5 对照包不符，请先重新运行 --silence-comparison')
        marked = load(bound_file(packet['marked_snapshot']))
        with ExitStack() as stack, sdk_lock(wait=True):
            load_sdk_runtime(stack)
            resolve = sdk()
            manager = resolve.GetProjectManager()
            project = manager.GetCurrentProject()
            verify_resolve_project(
                project, marked, target_project=target_project,
                target_current_project=target_current_project, prior=comp)
            timeline = None
            for index in range(1, project.GetTimelineCount() + 1):
                candidate = project.GetTimelineByIndex(index)
                if candidate and candidate.GetUniqueId() == comp.get('timeline_id'):
                    timeline = candidate
                    break
            if timeline is None:
                timeline = named_timeline(project, comp['timeline_name'])
            require(timeline is not None,
                    f"当前达芬奇工程找不到静音刀口对照轴 {comp['timeline_name']}，请确认已打开对应工程")
            approved_cuts, excluded_cuts, details = read_approved_cuts_from_timeline(
                timeline, packet, exclude_numbers=exclude_cuts, restore_cuts=restore_cuts, return_details=True)
            approval_path = Path(packet['approval_path'])
            approval_path.parent.mkdir(parents=True, exist_ok=True)
            approval = {
                'policy': SILENCE_APPROVAL_POLICY,
                'handoff_id': packet['handoff_id'],
                'marked_fingerprint': packet['marked_fingerprint'],
                'comparison_packet': record(packet_path),
                'comparison_packet_sha256': packet_sha,
                'comparison_receipt': record(receipt_path),
                'timeline_id': timeline.GetUniqueId(),
                'timeline_name': timeline.GetName(),
                'project_id': project.GetUniqueId(),
                'approved_by_human': True,
                'reviewed_by': str(reviewer or '').strip(),
                'review_note': str(note or '').strip(),
                'source': 'resolve-comparison-readback',
                'proposed_cut_count': len(packet['proposed_cuts']),
                'approved_cut_count': len(approved_cuts),
                'approved_cuts': approved_cuts,
                'excluded_cuts': excluded_cuts,
                'trimmed_cuts': details['trimmed'],
                'detected_restore_events': details['restore_events'],
            }
            validate_human_silence_approval(
                approval,
                handoff_id=packet['handoff_id'],
                marked_fingerprint=packet['marked_fingerprint'],
                packet_ref=record(packet_path),
                proposed_cuts=packet['proposed_cuts'],
                course_binding=packet.get('course_binding'),
            )
            pref_target = None
            if save_preferences_path is not None:
                pref_target = Path(save_preferences_path)
            elif auto_save_preferences and packet.get('default_preferences_path') and packet.get('course_binding'):
                pref_target = Path(packet['default_preferences_path'])
            if pref_target is not None and packet.get('course_binding'):
                existing_pref = None
                if pref_target.is_file():
                    cand = load(pref_target)
                    if (isinstance(cand, dict) and cand.get('policy') == PREFERENCES_POLICY
                            and cand.get('course_binding') == packet['course_binding']):
                        existing_pref = cand
                prefs = build_preferences_from_approval(
                    packet, approval, existing=existing_pref, restore_events=details['restore_events'])
                approval['preferences_saved'] = save_preferences(pref_target, prefs)
            obs.atomic(approval_path, approval)
            return record(approval_path)


def organize_media_pool(*, language=None, language_code=None):
    """Detect and auto-adjust the currently open Resolve project's Media Pool hierarchy."""
    from resolve_course import sdk, sdk_lock
    with ExitStack() as stack, sdk_lock(wait=True):
        load_sdk_runtime(stack)
        resolve = sdk()
        manager = resolve.GetProjectManager()
        project = manager.GetCurrentProject()
        require(project is not None, '当前未打开达芬奇项目')
        pool = project.GetMediaPool()
        report = ensure_media_pool_hierarchy(
            project, pool, current_language=language, current_language_code=language_code)
        if report.get('adjusted'):
            require(manager.SaveProject(), '不能保存整理后的达芬奇项目')
        return {'project_name': project.GetName(), 'project_id': project.GetUniqueId(), **report}


def main():
    p=ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--index','--packet',dest='index',type=Path)
    mode.add_argument('--silence-comparison', dest='silence_comparison', type=Path, metavar='PACKET',
                      help='Import the pre-5.6 Resolve silence comparison timeline for mandatory human review.')
    mode.add_argument('--approve-silence', dest='approve_silence', type=Path, metavar='PACKET',
                      help='Read back the human-reviewed comparison timeline in Resolve and write silence-approval.json.')
    mode.add_argument('--check-fonts', nargs='?', const='all', metavar='LOCALE',
                       help='Read the Fusion font list, then verify the Edit-page fonts on the imported timeline.')
    mode.add_argument('--organize-media-pool', action='store_true',
                      help='Detect and normalize the current Resolve project Media Pool into 口型翻译前 / 口型翻译后/<语种>/素材.')
    p.add_argument('--editor-check', nargs=4, action='append', default=[], metavar=('SAMPLE', 'FRAME', 'RESULT', 'NOTE'),
                   help='Record an observed Edit viewer sample in the current review receipt. Use pass or fail.')
    p.add_argument('--a1-readback', type=Path, metavar='WAV',
                   help='Remeasure a matching 48 kHz stereo A1 WAV exported by the editor.')
    p.add_argument('--exclude-cut', type=int, action='append', default=[], metavar='NUMBER',
                   help='With --approve-silence: 1-based proposed cut number to reject (keep audio/video).')
    p.add_argument('--restore-cut', action='append', default=[], metavar='NUMBER[:KIND]',
                   help='With --approve-silence: 1-based proposed cut number to mark as shared original V1+A1 restore (e.g. 40:chanting).')
    p.add_argument('--save-preferences', type=Path, metavar='PATH',
                   help='With --approve-silence: save cross-language silence/restore preferences to this path (defaults to course-level silence-preferences.json).')
    p.add_argument('--no-save-preferences', action='store_true',
                   help='With --approve-silence: do not update the shared course silence-preferences.json.')
    p.add_argument('--reviewer', default='human-editor',
                   help='With --approve-silence: name/identifier of the human reviewer.')
    p.add_argument('--note', default='已人工审阅达芬奇静音刀口对照轴',
                   help='With --approve-silence: human review note.')
    p.add_argument('--target-project',
                   help='Explicitly bind a headless 64-char project_id review packet to the currently open Resolve project of this exact name.')
    p.add_argument('--target-current-project', action='store_true',
                   help='Explicitly bind a headless 64-char project_id review packet to the currently open Resolve project after checking project settings.')
    p.add_argument('--no-review-preferences', action='store_true',
                   help='With --index: ignore shared_timeline_review_edits in course silence-preferences.json.')
    a=p.parse_args()
    if (a.editor_check or a.a1_readback) and not a.index:
        p.error('--editor-check and --a1-readback require --index')
    if (a.exclude_cut or a.restore_cut or a.save_preferences or a.no_save_preferences) and not a.approve_silence:
        p.error('--exclude-cut, --restore-cut, --save-preferences, and --no-save-preferences require --approve-silence')
    if a.save_preferences and a.no_save_preferences:
        p.error('--save-preferences and --no-save-preferences cannot be used together')
    if (a.target_project or a.target_current_project) and not (a.index or a.silence_comparison or a.approve_silence):
        p.error('--target-project and --target-current-project require --index, --silence-comparison, or --approve-silence')
    if a.target_project and a.target_current_project:
        p.error('--target-project and --target-current-project cannot be used together')
    if a.check_fonts:
        result = check_font_installation(a.check_fonts)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['status'] == 'fusion-preflight-passed' else 1
    if a.organize_media_pool:
        result = organize_media_pool()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if a.silence_comparison:
        run_root = a.silence_comparison.resolve().parents[1]
        with obs.external_work(run_root, 'resolve-silence-comparison', script=Path(__file__).name):
            receipt = open_silence_comparison(
                a.silence_comparison, run_root / 'resolve-review',
                target_project=a.target_project,
                target_current_project=a.target_current_project,
            )
        comp = load(bound_file(receipt))
        print(json.dumps({
            **receipt,
            'timeline_name': comp['timeline_name'],
            'timeline_id': comp['timeline_id'],
            'cut_count': comp['cut_count'],
            'cut_frames': comp['cut_frames'],
            'readback': comp['readback'],
            'next_step': f'请在达芬奇人工审阅 {comp["timeline_name"]}，确认后运行 --approve-silence',
        }, ensure_ascii=False))
        return 0
    if a.approve_silence:
        run_root = a.approve_silence.resolve().parents[1]
        with obs.external_work(run_root, 'resolve-silence-approval', script=Path(__file__).name):
            receipt = approve_silence_comparison(
                a.approve_silence, run_root / 'resolve-review',
                exclude_cuts=a.exclude_cut,
                restore_cuts=a.restore_cut,
                reviewer=a.reviewer,
                note=a.note,
                target_project=a.target_project,
                target_current_project=a.target_current_project,
                save_preferences_path=a.save_preferences,
                auto_save_preferences=not a.no_save_preferences,
            )
        approval = load(bound_file(receipt))
        print(json.dumps({
            **receipt,
            'timeline_name': approval['timeline_name'],
            'proposed_cut_count': approval['proposed_cut_count'],
            'approved_cut_count': approval['approved_cut_count'],
            'excluded_cuts': approval['excluded_cuts'],
            'trimmed_cuts': approval.get('trimmed_cuts', []),
            'detected_restore_events': approval.get('detected_restore_events', []),
            'preferences_saved': approval.get('preferences_saved'),
            'approved_by_human': approval['approved_by_human'],
            'next_step': '已写入人工静音刀口审核回执并同步跨语种偏好，请续跑 fine_headless.py 执行 5.6 删静音及后续步骤',
        }, ensure_ascii=False))
        return 0
    with obs.external_work(a.index.parent,'resolve-review',script=Path(__file__).name):
        receipt=open_review(a.index,a.index.parent/'resolve-review',editor_checks=a.editor_check,
                            a1_readback=a.a1_readback,target_project=a.target_project,
                            target_current_project=a.target_current_project,
                            apply_review_preferences=not a.no_review_preferences)
    review = load(bound_file(receipt))
    print(json.dumps({**receipt, 'subtitle': review['subtitle']['path'],
                      'silence_comparison': review['silence_comparison'],
                      'engineering_readback': review['engineering_readback'],
                      'subtitle_preview': review['subtitle_preview'], 'a1':review['a1'],
                      **({'timeline_review_preferences': review['timeline_review_preferences']}
                         if review.get('timeline_review_preferences') else {})}, ensure_ascii=False))
    return 0


if __name__=='__main__':
    sys.exit(main())
