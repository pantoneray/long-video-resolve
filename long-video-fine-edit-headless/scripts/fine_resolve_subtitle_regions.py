"""Write and read Resolve 21.2 native subtitle regions through a timeline archive.

The public API creates S1 but exposes only its base region. Use a DRT exported
by Resolve for the current edit so video, audio and markers remain native.
"""
from copy import deepcopy
from pathlib import Path
from struct import pack, unpack
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile
import os
import re

from fine_runtime import obs, require
from fine_caption_layout import caption_text_matches, native_line_length, word_count


FORMAT = 'resolve-native-subtitle-regions-v1'
LAYOUT = 'native-region-last-line-v3'
LABELS = ('R1 · 目标语', 'R2 · 中文')
ARCHIVE_TRACK = './SubtitleTrackVec/Element/Sm2TiTrack'
ARCHIVE_ITEMS = './Items/Element/Sm2TiGenerator'
ARCHIVE_LAYERS = './LayersVec/Element/Sm2TiTrack'
ZSTD = b'\x28\xb5\x2f\xfd'
DB_APP_VER_RE = re.compile(rb'<!--\s*DbAppVer="([^"]+)"[^>]*-->')
STROKE_OUTSIDE_V21_2_0_6 = (21, 2, 0, 6)


def parse_resolve_version(value):
    if not value:
        return None
    parts = re.findall(r'\d+', str(value))
    if len(parts) < 2:
        return None
    nums = [int(p) for p in parts[:4]]
    while len(nums) < 4:
        nums.append(0)
    return tuple(nums)


def stroke_outside_control(resolve_version=None):
    """Resolve 21.2.0.5 uses control 173 for Stroke 'Outside Only'; 21.2.0.6+ uses 172."""
    parsed = parse_resolve_version(resolve_version)
    return 172 if parsed is not None and parsed >= STROKE_OUTSIDE_V21_2_0_6 else 173


def archive_version_header(raw):
    match = DB_APP_VER_RE.search(raw[:512])
    if not match:
        return None, None
    return match.group(1).decode('ascii', errors='ignore'), match.group(0)


def require_line_length(lines, limit, cue_id, start, end, *, hint=''):
    length = max(map(native_line_length, lines))
    require(length <= limit,
            f'字幕 {cue_id}（{start}–{end} 帧）原生行长 {length} 超过每行 {limit} 个 UTF-16 代码单元'
            + (f'。{hint}' if hint else '，达芬奇会再折行'))


def validate_glyph_boxes(cue_id, measurement, line_count, layout, raster):
    width, height = raster
    boxes = measurement['glyph_boxes']

    def valid(bounds):
        return len(bounds) == line_count and all(
            0 <= left < right <= width and 0 <= top < bottom <= height
            for left, top, right, bottom in bounds)

    require(valid(boxes), f'字幕 {cue_id} 的字形边界与双语分区不符')
    if not layout:
        return
    scale = height / 1080
    require(boxes[-1][3] == round(layout['bottom_px'] * scale),
            f'字幕 {cue_id} 的中文参考底缘不符合排版要求')
    minimum = layout.get('minimum_target_chinese_gap_px')
    if layout.get('native_sample_1080', {}).get('regions') == 1:
        require(line_count == 1, '粤语只显示单行，请按语义拆分长句')
        return
    if layout.get('enforce_gaps'):
        gaps = [next_box[1] - box[3] for box, next_box in zip(boxes, boxes[1:])]
        expected = [round(layout['foreign_gap_px'] * scale)] * (line_count - 2)
        if minimum:
            gaps = gaps[:-1]
        else:
            expected.append(round(layout['chinese_gap_px'] * scale))
        require(gaps == expected, f'字幕 {cue_id} 的参考字形间距不符：{gaps}，应为 {expected}')
    if minimum:
        styled = measurement.get('styled_boxes', [])
        require(valid(styled), f'字幕 {cue_id} 缺少双语字幕可见边缘测量，请重跑 5.12')
        gap = styled[-1][1] - max(box[3] for box in styled[:-1])
        require(gap >= round(minimum * scale) and gap == measurement.get('styled_target_chinese_gap_px'),
                f'字幕 {cue_id} 的目标语与中文字幕间距不足或测量记录不符（{gap} px）')


def display_cues(snapshot, plan):
    """Split approved text by its recorded language boundary, retaining exact frames."""
    reflows = {str(row['cue_id']): row for row in plan.get('caption_reflow', [])}
    glyphs = {str(row['cue_id']): row for row in plan['caption_style'].get('glyph_readback', [])}
    width, height = plan['dimensions']
    style = plan['caption_style']['settings']
    layout = style.get('layout')
    minimum_words = style.get('minimum_target_first_line_words')
    native_limit = style.get('native_characters_per_line')
    locale = style.get('caption_locale')
    require(plan.get('caption_clearance', {}).get('subtitle_offset_up_px', 0) == 0,
            '旧版字幕为避让飞标整体上移，请按原基线重跑 5.12 并通过换行避让')
    cues = []
    previous = snapshot['start']
    for row in snapshot['tracks']['subtitle']:
        key = str(row['cue_id'])
        reflow = reflows.get(key, {})
        source = row['name'].splitlines()
        source_count = snapshot.get('target_line_counts', {}).get(key)
        lines = reflow.get('display_lines', source)
        count = reflow.get('target_line_count', source_count)
        require(type(count) is int and 1 <= count <= 2 and len(lines) == count + 1,
                f'字幕 {key} 缺合法的目标语 1–2 行和中文 1 行分区')
        if minimum_words:
            require(type(source_count) is int and 0 < source_count < len(source)
                    and caption_text_matches(source, source_count, lines, count, locale),
                    f'字幕 {key} 的分区文案错位或变更')
            require(count == 1 or (word_count(lines[0], locale) >= minimum_words
                                   and word_count(lines[1], locale) > 0),
                    f'字幕 {key} 的目标语第一行少于 {minimum_words} 词或第二行没有词')
        else:
            require(' '.join(' '.join(lines).split()) == ' '.join(row['name'].split()),
                    f'字幕 {key} 正文与审定版本不符')
        require(previous <= row['start'] < row['end'] <= snapshot['main_frames'],
                f'字幕 {key} 帧位与审定版本不符')
        if (layout or {}).get('native_sample_1080', {}).get('regions') == 1:
            require(count == 1, '粤语只显示单行，请按语义拆分长句')
            lines = lines[:count]
        if native_limit:
            require_line_length(lines, native_limit, key, row['start'], row['end'])
        grouped = [lines[:count], lines[count:]]
        measurement = glyphs.get(key, {})
        if layout and layout.get('native_width_mode') == 'font-advance':
            widths = measurement.get('native_widths_px', [])
            require(len(widths) == len(lines) and all(0 < w <= layout['max_width_px'] for w in widths),
                    f'字幕 {key} 缺少合格的字体像素宽度测量，请重跑 5.12')
        boxes = measurement.get('glyph_boxes')
        require(boxes or not layout, f'字幕 {key} 缺少当前版字形测量，请重跑 5.12')
        if boxes:
            validate_glyph_boxes(key, measurement, len(lines), layout, (width, height))
        cues.append({'cue_id': key, 'start': row['start'], 'end': row['end'], 'lines': grouped})
        previous = row['end']
    return cues


def region_styles(plan, *, native_layout=None):
    source = plan['caption_style']['settings']
    faces = (source.get('target_font') or source, source.get('chinese_font') or source)
    # Resolve centers the text block. R1 leaves room for two lines, and both
    # regions follow the language's approved 1080p baseline offset.
    layout = source.get('layout') or {}
    bottom = layout['bottom_px'] if 'bottom_px' in layout else 1080 - source['bottom']
    lift = 1040 - bottom
    placement = layout if native_layout is None else native_layout
    target_center = 178 + lift + placement.get('native_target_raise_px', 0)
    chinese_center = 64 + lift
    require(0 < chinese_center < target_center < 1080, '原生字幕区位置超出画面')
    styles = [{
        'family': face['font'], 'face': face['style'], 'size': face['size'],
        'position': (.5, center / 1080),
        'horizontal_scale': face.get('scale_x', 1),
        'line_spacing': source['line_spacing'] if i == 0 else 0,
        'outline': face.get('outline', source.get('outline', 1)),
        'outline_rgb': face.get('outline_rgb', source.get('outline_rgb', [0, 0, 0])),
        'shadow': [source.get('shadow_x', 3), -source.get('shadow_y', 3), source.get('shadow_blur', 4)],
        'reference_fill_weight_px': face.get('weight_px', 0),
    } for i, (face, center) in enumerate(zip(faces, (target_center, chinese_center), strict=True))]
    # Resolve centers R1. Offsets are measured with identical last-line text,
    # using each locale's native font, font size and line spacing at 1080p.
    drop = placement.get('native_single_line_drop_px', 0)
    if drop:
        require(0 < drop < target_center - chinese_center, '单行目标语位置须高于中文')
        styles[0]['single_line_position'] = (.5, (target_center - drop) / 1080)
    sample = placement.get('native_sample_1080')
    if sample:
        styles[0]['position'] = (.5, sample['top']/1080)
        styles[0]['line_spacing'] = sample['spacing']
        if sample['regions'] == 1:
            styles[0].pop('single_line_position', None)
            styles = styles[:1]
        elif sample['single']:
            styles[0]['single_line_position'] = (.5, sample['single']/1080)
    return styles


def inspect_fonts(resolve, styles, bindings=None):
    """Read the active font files from Resolve and report every requested face."""
    from fine_font_parser import parse_font_file
    from fine_fonts import _is_system_font_path, _postscript_system_compatible, _variations_equal

    fonts = resolve.Fusion().FontManager.GetFontList()
    require(isinstance(fonts, dict), '无法读取达芬奇当前可用字体')
    results = []
    for family, face in dict.fromkeys((style['family'], style['face']) for style in styles):
        key = f'{family}|{face}'
        names = {name.casefold(): path for name, path in fonts.get(family, {}).items()}
        expected = (bindings or {}).get(key)
        path = names.get(face.casefold())
        row = {'family': family, 'face': face, 'path': path,
               'expected_sha256': expected['source']['sha256'] if expected else None}
        results.append(row)
        if face.casefold() not in names:
            row['status'] = 'missing'
            continue
        if not expected:
            row['status'] = 'name-only'
            continue
        if not path or not Path(path).is_file():
            row['status'] = 'unreadable'
            continue
        row['actual_sha256'] = obs.sha(Path(path))
        if row['actual_sha256'] == row['expected_sha256']:
            row['status'] = 'exact'
            continue
        if expected.get('strict_native'):
            row['status'] = 'different-version-or-face'
            continue
        expected_axes = {str(int.from_bytes(name.encode('ascii'), 'big')): value
                         for name, value in expected['axes'].items()}
        compatible = _is_system_font_path(path) and any(
            actual['family'] == family and actual['style'].casefold() == face.casefold()
            and _postscript_system_compatible(expected['postscript'], actual['postscript'])
            and _variations_equal(expected_axes, actual['variation_values']) for actual in parse_font_file(path))
        row['status'] = 'system-compatible' if compatible else 'different-version-or-face'
    return results


def native_bindings(styles):
    # Host files may be TTCs even when an offline shaping face is a standalone TTF.
    import json
    root = Path(__file__).resolve().parents[1]
    key = 'assets/resolve-native-fonts.json'
    path = root/key
    require(obs.sha(path) == json.loads((root/'PACKAGE.json').read_bytes())['files'][key],
            '达芬奇正文字体清单已变更，请重装同版 Skill')
    pins = json.loads(path.read_bytes())['faces']
    pairs = {s['family']+'|'+s['face'] for s in styles}
    require(pairs <= pins.keys(), '原生字幕字形未登记，请检查正式样式版本')
    return {pair: {'source': {'sha256': pins[pair]}, 'strict_native': True} for pair in pairs}


def verify_fonts(resolve, styles, bindings=None):
    results = inspect_fonts(resolve, styles, bindings)
    problems = {'missing': '本机缺少或达芬奇未加载模板要求的字幕字体', 'unreadable': '无法读取达芬奇加载的字体文件',
                'different-version-or-face': '达芬奇所用字幕字体与核定文件不同'}
    failures = [f"{problems[row['status']]} {row['family']} / {row['face']}"
                for row in results if row['status'] in problems]
    require(not failures, '。'.join([*failures, '请用 --check-fonts 核对本机字库，补齐核定字体并重新打开达芬奇后再导入']))
    return results


# Resolve serializes native effects as compact typed fields inside a byte array.
def varint(value):
    result = bytearray()
    while value > 127:
        result.append(128 | (value & 127))
        value >>= 7
    result.append(value)
    return bytes(result)


def scalar(field, value):
    return varint(field << 3) + varint(value)


def data(field, payload):
    return varint(field << 3 | 2) + varint(len(payload)) + payload


def signed(value):
    return scalar(1, 2 * value if value >= 0 else -2 * value - 1)


def flag(value):
    return scalar(5, int(value))


def point(x, y):
    return data(7, pack('>dd', x, y))


def color(rgb):
    return data(6, pack('>BHHHHH', 1, 65535, *(c * 257 for c in rgb), 0))


def control(number, value, *, alternate=None, shadow=False):
    body = scalar(1, number) + data(3, data(1, value))
    if alternate is not None:
        body += data(4, data(1, alternate))
    if shadow:
        body += scalar(9, 0)
    return data(9, body)


def effect(number, controls, *, primary=False):
    prefix = scalar(1, number) + (scalar(3, 0) if primary else b'')
    return data(1, prefix + b''.join(controls))


def effect_array(payload):
    payload = b'\x80' + payload
    return pack('>II', 2, len(payload)) + payload


def effect_payload(array):
    version, size = unpack('>II', array[:8])
    encoding, payload = array[8], array[9:]
    require(version == 2 and size == len(payload) + 1, '达芬奇字幕样式存档结构不同')
    if encoding == 129:
        require(payload.startswith(ZSTD), '不支持此达芬奇字幕样式压缩格式')
        try:
            import zstandard
        except ImportError as exc:
            raise ValueError('读取达芬奇字幕样式需要安装技能 requirements.txt 中的 zstandard') from exc
        return zstandard.ZstdDecompressor().decompress(payload)
    require(encoding == 128, '不支持此达芬奇字幕样式编码')
    return payload


def qt_font(family, face):
    weights = {'regular': 50, 'semibold': 63, 'bold': 75, 'medium': 57, 'light': 25, 'black': 87}
    if (family, face) == ('Hiragino Kaku Gothic Pro', 'W3'):
        return data(3, f'{family},9,-1,5,25,0,0,0,0,0,W3'.encode('utf-8'))
    name = face.casefold()
    require(',' not in family and ',' not in face and name in weights, f'不支持的原生字幕字体样式 {family}/{face}')
    if os.name == 'nt' and name not in ('regular', 'bold'):
        # Windows exposes named faces such as Noto Sans SemiBold as separate Qt families.
        family, face = f'{family} {face}', 'Regular'
    return data(3, f'{family},9,-1,5,{weights[name]},0,0,0,0,0,{face}'.encode('utf-8'))


def track_effects(style, raster, *, outside_control=173):
    width, height = raster
    sx, sy, blur = style['shadow']
    stroke = style['outline']
    require(type(stroke) is int and stroke >= 0, '字幕样式的描边宽度超出原生字幕区域可用精度')
    blank = data(9, b'')
    return b''.join((
        effect(136, [control(18, qt_font(style['family'], style['face'])), blank,
                     control(19, signed(style['size'])), control(142, signed(style['line_spacing'])),
                     blank, blank, blank, control(17, point(*style['position'])),
                     control(42, b'\x11' + pack('<d', style['horizontal_scale'])), blank,
                     control(44, flag(False)), blank, blank], primary=True),
        effect(16, [blank, control(38, point(sx / width, sy / height), shadow=True),
                    control(36, signed(blur), shadow=True), control(39, signed(100), shadow=True)]),
        effect(56, [control(23, color(style['outline_rgb'])),
                    control(24, signed(stroke), alternate=signed(1), shadow=True),
                    control(outside_control, flag(True))]),
    ))


def qt_field(key, kind, payload):
    key_bytes = key.encode('utf-16-be')
    return pack('>I', len(key_bytes)) + key_bytes + pack('>IB', kind, 0) + payload


def track_fields(layers, payload):
    array = effect_array(payload)
    return (pack('>II', 1, 3) + qt_field('NumLayers', 2, pack('>I', layers))
            + qt_field('ExcludeTrackFromSequenceCaching', 1, b'\x01')
            + qt_field('EffectFiltersBA', 12, pack('>I', len(array)) + array)).hex()


def caption_effects(cue, region, style, raster, *, outside_control=173):
    # A per-caption position detaches the text from its track defaults in Resolve.
    # Repeat the full R1 style so its typeface, size and shadow survive the move.
    position = style.get('single_line_position')
    if region == 0 and position and len(cue['lines'][0]) == 1:
        return track_effects({**style, 'position': position}, raster, outside_control=outside_control)
    return None


def add_caption(items, cue, region, style, raster, *, outside_control=173):
    clip = ET.SubElement(ET.SubElement(items, 'Element'), 'Sm2TiGenerator', {'DbId': str(uuid4())})
    lines = cue['lines'][region]
    require(len(lines) in (1, 2) and all(lines), '原生字幕只接受一行或两行非空文本')
    # This generator stores the same start time in its compact fields and XML.
    generator = b'\x80' + data(1, scalar(21, cue['start'])) + bytes.fromhex('121100000024789c6366606420040000b20005')
    effects = caption_effects(cue, region, style, raster, outside_control=outside_control)
    properties = {'FieldsBlob': (pack('>II', 2, len(generator)) + generator).hex(),
                  'PrettyType': 'Subtitle', 'Name': '<br>'.join(lines),
                  'Start': str(cue['start']), 'Duration': str(cue['end'] - cue['start']),
                  'LinkedItemSync': None, 'WasDisbanded': 'false', 'MarkersBA': None,
                  'UiMemento': '0', 'Flags': '0', 'PriorityIndex': '0',
                  'EffectFiltersBA': effect_array(effects).hex() if effects else None,
                  'ImportExportMetadataBA': None, 'RenderTextEnabled': 'true',
                  'RenderTextGanged': 'true', 'RenderTextPrefixed': 'true', 'In': None}
    for key, value in properties.items():
        ET.SubElement(clip, key).text = value


def archive_sequence(archive):
    names = [name for name in archive.namelist()
             if name.startswith('SeqContainer/') and name.endswith('.xml')]
    require(len(names) == 1, '达芬奇审阅档案须包含一条独立时间线')
    return names[0], ET.fromstring(archive.read(names[0]))


def region_cues(cues, index):
    # Only omit R2 where a verified still carries that Chinese row on V5.
    return [c for c in cues if index != 1 or not c.get('zh_still')]


def write_regions(source, target, cues, styles, raster, *, a1_effects=None, resolve_version=None):
    with ZipFile(source) as archive:
        name, sequence = archive_sequence(archive)
        raw_xml = archive.read(name)
        db_ver, ver_comment = archive_version_header(raw_xml)
        outside_control = stroke_outside_control(db_ver or resolve_version)
        if a1_effects:
            from fine_resolve_a1_curves import insert_curve_effects
            insert_curve_effects(sequence, a1_effects)
        tracks = sequence.findall(ARCHIVE_TRACK)
        require(len(tracks) == 1 and not len(tracks[0].find('LayersVec'))
                and not len(tracks[0].find('Items')), '新达芬奇时间线的 S1 须为空白轨道')
        base = tracks[0]
        require(len(styles) in (1, 2), '原生区域数量错误')
        regions = [base]
        if len(styles) == 2:
            layer = deepcopy(base)
            layer.set('DbId', str(uuid4()))
            layer.insert(list(layer).index(layer.find('LayersVec')), ET.Element('BaseTrack'))
            layer.find('BaseTrack').text = base.get('DbId')
            ET.SubElement(base.find('LayersVec'), 'Element').append(layer)
            regions.append(layer)
        for index, track in enumerate(regions):
            track.find('SubType').text = '0'
            track.find('UserDefinedName').text = LABELS[index]
            track.find('FieldsBlob').text = track_fields(
                len(regions) - 1 - index, track_effects(styles[index], raster, outside_control=outside_control))
            for cue in region_cues(cues, index):
                add_caption(track.find('Items'), cue, index, styles[index], raster,
                            outside_control=outside_control)
        serialized = ET.tostring(sequence, encoding='utf-8', xml_declaration=True)
        if ver_comment is not None:
            nl = serialized.find(b'\n')
            if nl != -1:
                serialized = serialized[:nl + 1] + ver_comment + b'\n' + serialized[nl + 1:]
        with ZipFile(target, 'w', compression=ZIP_DEFLATED) as output:
            for member in archive.namelist():
                output.writestr(member, serialized if member == name else archive.read(member))


def read_varint(raw, offset):
    result = 0
    for shift in range(0, 70, 7):
        byte = raw[offset]
        offset += 1
        result |= (byte & 127) << shift
        if byte < 128:
            return result, offset
    raise ValueError('达芬奇字幕样式字段损坏')


def fields(raw):
    result = []
    offset = 0
    while offset < len(raw):
        tag, offset = read_varint(raw, offset)
        number, wire = tag >> 3, tag & 7
        if wire == 0:
            value, offset = read_varint(raw, offset)
        else:
            require(wire in (1, 2, 5), '达芬奇字幕样式字段类型不符')
            if wire == 2:
                length, offset = read_varint(raw, offset)
            else:
                length = 8 if wire == 1 else 4
            require(offset + length <= len(raw), '达芬奇字幕样式字段长度不符')
            value, offset = raw[offset:offset + length], offset + length
        result.append((number, value))
    return result


def meaningful_controls(payload):
    result = {}
    for _, group in fields(payload):
        entries = fields(group)
        group_id = dict(entries).get(1)
        for key, entry in entries:
            if key == 9 and entry:
                values = dict(fields(entry))
                number = values[1]
                if 3 in values:
                    result[group_id, number] = values[3]
    return result


def track_effect_array(clip):
    raw = bytes.fromhex(clip.findtext('FieldsBlob'))
    key = 'EffectFiltersBA'.encode('utf-16-be') + pack('>IB', 12, 0)
    offset = raw.index(key) + len(key)
    size, = unpack('>I', raw[offset:offset + 4])
    return raw[offset + 4:offset + 4 + size]


def verify_regions(archive_path, cues, styles, raster, *, resolve_version=None):
    with ZipFile(archive_path) as archive:
        name, sequence = archive_sequence(archive)
        db_ver, _ = archive_version_header(archive.read(name))
    outside_control = stroke_outside_control(db_ver or resolve_version)
    tracks = sequence.findall(ARCHIVE_TRACK)
    require(len(tracks) == 1, '达芬奇时间线须恰有一条原生字幕轨')
    layers = tracks[0].findall(ARCHIVE_LAYERS)
    require((len(styles) == 1 and not layers) or
            (len(styles) == 2 and len(layers) == 1 and layers[0].findtext('BaseTrack') == tracks[0].get('DbId')),
            'S1 缺少挂在同一轨道上的独立中文区域')
    for index, track in enumerate([*tracks, *layers]):
        require(track.findtext('UserDefinedName') == LABELS[index], '原生双语字幕区域名称或顺序错误')
        expected = meaningful_controls(track_effects(styles[index], raster, outside_control=outside_control))
        actual = meaningful_controls(effect_payload(track_effect_array(track)))
        defaults = {(136, 142): data(1, signed(0)), (136, 42): data(1, b'\x11' + pack('<d', 1)),
                    (56, 23): data(1, color((255, 255, 255))),
                    (56, 24): data(1, signed(0))}
        for key, value in expected.items():
            require(actual.get(key, defaults.get(key)) == value,
                    f'{LABELS[index]} 样式参数 {key[1]} 与既定样式不符'
                    f'（组 {key[0]}：actual={actual[key].hex() if key in actual else "<omitted>"}, '
                    f'expected={value.hex()}）')
        extra = sorted(actual.keys() - expected.keys())
        require(not extra, f'{LABELS[index]} 存在其他字幕样式覆盖：{extra}')
        clips = track.findall(ARCHIVE_ITEMS)
        expected_cues = region_cues(cues, index)
        require(len(clips) == len(expected_cues), f'{LABELS[index]} 字幕数量不符')
        for clip, cue in zip(clips, expected_cues, strict=True):
            text = re.sub(r'<br\s*/?>|\u2028|\n', '<br>', clip.findtext('Name', ''))
            start = int(clip.findtext('Start') or 0)
            end = start + int(clip.findtext('Duration'))
            require((start, end, text) == (cue['start'], cue['end'], '<br>'.join(cue['lines'][index]))
                    and clip.findtext('RenderTextEnabled') == 'true' and clip.findtext('Flags') == '0',
                    f'{LABELS[index]} 字幕 {cue["cue_id"]} 的文本、时间或启用状态不符')
            override = clip.findtext('EffectFiltersBA') or ''
            expected_clip = caption_effects(cue, index, styles[index], raster, outside_control=outside_control)
            actual_clip = meaningful_controls(effect_payload(bytes.fromhex(override))) if override else {}
            wanted = meaningful_controls(expected_clip) if expected_clip else {}
            extra_clip = sorted(actual_clip.keys() - wanted.keys())
            mismatched_clip = [
                f'{k[0]}/{k[1]}(actual={actual_clip[k].hex() if k in actual_clip else "<omitted>"}, expected={v.hex()})'
                for k, v in wanted.items() if actual_clip.get(k, defaults.get(k)) != v
            ]
            require(not extra_clip and not mismatched_clip,
                    f'{LABELS[index]} 字幕 {cue["cue_id"]} 单条样式覆盖与行数或核定样式不符'
                    f'（extra={extra_clip}, diff={mismatched_clip}）')
