"""Resolve the selected RC19 body face and place its measured glyphs."""
import json
import os
from pathlib import Path
import tempfile
from hashlib import sha256
from fontTools import subset

from fontTools.ttLib import TTFont
from fontTools.varLib.instancer import instantiateVariableFont

from fine_runtime import PACKAGE, bound_file, require, obs


RC19_SUBTITLE_PROFILES = PACKAGE / 'assets' / 'rc19-subtitle-styles.json'


def pingfang_medium():
    """Use a local licensed face only. Never add the system TTC to the package."""
    from fine_font_parser import parse_font_file
    roots = [Path('/System/Library/Fonts'), Path('/System/Library/Fonts/Supplemental'),
             Path('/Library/Fonts'), Path.home()/'Library/Fonts']
    if os.name == 'nt':
        roots = [Path(os.environ['SystemRoot'])/'Fonts',
                 Path(os.environ.get('LOCALAPPDATA', Path.home()/'AppData/Local'))/'Microsoft/Windows/Fonts']
    for root in roots:
        for path in sorted(root.glob('PingFang*')):
            if path.suffix.lower() not in ('.ttc', '.ttf', '.otf'):
                continue
            for face in parse_font_file(path):
                if (face['family'], face['style']) == ('PingFang SC', 'Medium'):
                    return face
    return None


def local_body_style(style):
    chinese = style.get('chinese_font', {})
    if chinese.get('fallback_font'):
        face = dict(chinese)
        fallback = face.pop('fallback_font')
        if not pingfang_medium():
            face['font'] = fallback
        return {**style, 'chinese_font': face}
    return style


def include_medium_faces(manifest, pairs):
    """Share the same face selection between layout and Resolve preflight."""
    pairs = set(pairs)
    if ('Noto Sans SC', 'Medium') in pairs:
        regular = next(f for f in manifest['faces']
                       if (f['family'], f['style']) == ('Noto Sans SC', 'Regular'))
        # Same pinned variable font, named wght=500 instance. select_face verifies it.
        manifest['faces'].append({**regular, 'style': 'Medium', 'postscript': 'NotoSansSC-Medium',
                                  'variation_values': {'2003265652': 500}, 'languages': ['fr']})
    if ('PingFang SC', 'Medium') in pairs:
        face = pingfang_medium()
        require(face, '未找到苹方中黑，请在当前系统重新执行 5.12')
        path = Path(face['path'])
        digest = obs.sha(path)
        manifest['files'].append({'id': digest, 'path': str(path), 'sha256': digest})
        manifest['faces'].append({**face, 'file_id': digest, 'languages': ['fr']})


def select_face(path, expected):
    from fine_font_parser import parse_font_file
    from fine_fonts import _variations_equal
    for face in parse_font_file(path):
        if (all(face[k]==expected[k] for k in ('family','style','postscript'))
                and _variations_equal(expected['variation_values'],face['variation_values'])):
            axes = {int(k).to_bytes(4,'big').decode('ascii'):v for k,v in expected['variation_values'].items()}
            return face['face_index'],axes
    raise ValueError(f"Incorrect font face or axes for {expected['postscript']}: {path}")


# Optional, loaded exclusively for visible Tibetan in the Chinese region.
HIMALAYA_SHA = '5c9b5c16ea7f9de3730d716581cc065e153e8f335efb3213b7f8ebc218ee0f24'
HIMALAYA = {'font':'Microsoft Himalaya', 'style':'Regular',
            'binding':{'family':'Microsoft Himalaya','style':'Regular','face_index':0,
                       'variation_values':{},'postscript':'MicrosoftHimalaya','sha256':HIMALAYA_SHA}}


def himalaya_source():
    candidates = [PACKAGE/'assets/body-fonts'/(HIMALAYA_SHA+'.ttf')]
    if os.getenv('LVR_HIMALAYA_FONT'):
        candidates.append(Path(os.environ['LVR_HIMALAYA_FONT']).expanduser())
    for folder in (Path.home()/'Library/Fonts', Path('/Library/Fonts'),
                   Path(os.environ.get('SystemRoot', 'C:/Windows'))/'Fonts',
                   Path.home()/'AppData/Local/Microsoft/Windows/Fonts',
                   Path.home()/'.local/share/fonts', Path.home()/'.config/long-video/fonts'):
        candidates.extend(folder/name for name in ('himalaya.ttf','Microsoft Himalaya.ttf'))
    for path in candidates:
        if path.is_file() and obs.sha(path)==HIMALAYA_SHA:
            return path.resolve()
    raise ValueError('中文字幕含藏文，需要 Microsoft Himalaya Regular 5.00（himalaya.ttf）。'
                     '请用配套字体包，或将 LVR_HIMALAYA_FONT 指向核定字体文件。不能用 Himalaya-SN。')


def prepare_body_fonts(style, supplied, directory, runtime, text, *, tibetan=False):
    required = [style[role] for role in ('target_font','chinese_font')]
    if tibetan:
        required.append(HIMALAYA)
    if 'zh_missing_glyphs' in style:
        required.append(style['zh_missing_glyphs'])
    return prepare_render_faces(required, supplied, directory, runtime, text, 'Body')


def normalize_myanmar_date_metrics(font, family):
    # Myanmar MN encodes its negative typo descender in unsigned usWinDescent.
    # Only repair this specific wraparound in the temporary libass face.
    if family == 'Myanmar MN' and 'OS/2' in font:
        metrics = font['OS/2']
        if metrics.sTypoDescender < 0 and metrics.usWinDescent == 65536 + metrics.sTypoDescender:
            metrics.usWinDescent = -metrics.sTypoDescender


def prepare_render_faces(required, supplied, directory, runtime, text, scope, *, title_locale=None):
    """Bind native sources and give libass an unambiguous static face for each run."""
    from fine_fonts import _is_system_font_path
    root = PACKAGE/'vendor/long-video-resolve-fine-edit/assets/fonts'
    manifest = json.loads((root/'manifest.json').read_text(encoding='utf8'))
    include_medium_faces(manifest, [(face['font'], face['style']) for face in required])
    files = {item['id']:item for item in manifest['files']}
    faces = {(item['family'],item['style']):item for item in manifest['faces']}
    if title_locale:
        from fine_portable_titles import locale_dependencies
        require(scope == 'Title' and not supplied, '独立字体只用于本语种飞标')
        for item in locale_dependencies(title_locale):
            pair = item['family'],item['style']
            require(pair not in faces, '不能覆盖基础字体')
            digest = item['sha256']
            origin = PACKAGE/'assets/title-fonts'/title_locale/(digest+'.ttf')
            faces[pair] = dict(item, file_id=digest)
            files[digest] = dict(path=str(origin), sha256=digest)
    refs, receipts = {}, {}
    directory.mkdir(parents=True, exist_ok=True)
    for face in required:
        key = face['font']+'|'+face['style']
        if key in refs:
            continue
        binding = face.get('binding') if scope == 'Body' else None
        if binding:
            digest = binding['sha256']
            require(len(digest)==64 and set(digest)<=set('0123456789abcdef')
                    and (face['font'],face['style'])==(binding['family'],binding['style']), '正文配字不匹配')
            matches=([himalaya_source()] if digest == HIMALAYA_SHA else
                     list((PACKAGE/'assets/body-fonts').glob(digest+'.*')))
            require(len(matches)==1, '正文缺少配套字体 '+key+' '+digest[:12])
            files[digest]=dict(path=str(matches[0]), sha256=digest)
            expected=dict(binding,file_id=digest)
        else:
            expected = faces.get((face['font'],face['style']))
        require(expected, f'{scope}: font face missing from RC19 manifest: {key}')
        native = files[expected['file_id']]
        provided = None if binding else supplied.get(key)
        source = Path(provided['path']).resolve() if provided else None
        os_path = str(source).removeprefix('\\\\?\\') if source else None
        compatible = source and _is_system_font_path(os_path)
        if not provided or (provided['sha256'] != native['sha256'] and not compatible):
            provided = {'path':str(root/native['path']), 'sha256':native['sha256']}
        if str(native['path']).startswith('payload/') and not Path(provided['path']).is_file():
            raise ValueError(
                f"缺少精剪字体文件 {native['path']}（本仓库为 Core 版，不含系统版权字体载荷）。"
                '请先使用独立字体包执行：python3 long-video-fine-edit-headless/scripts/install.py --font-resources <解压后的字体资源目录>'
            )
        source = bound_file(provided)
        index, axes = select_face(source, expected)
        # Alias is stable and unique even when an installed font shares the native family.
        if 'face_index' in expected and (title_locale or binding):
            require(index==expected['face_index'], '飞标字形索引不符')
        alias = f"RC19{scope}{provided['sha256'][:12]}F{index}{face['style'].replace(' ','')}"
        characters = ''.join(sorted(set(text)))
        if title_locale == 'bn' and scope == 'Title':
            # Preserve both parts of split vowels during Bengali shaping.
            import unicodedata
            characters = ''.join(sorted(set(text + unicodedata.normalize('NFD', text))))
        glyph_key = sha256(characters.encode('utf8')).hexdigest()[:12]
        derived = directory/(alias+'-'+glyph_key+'.ttf')
        with TTFont(source,fontNumber=index,recalcTimestamp=False) as font:
            if title_locale and scope == 'Title':
                needed = {ch for row in required if row['font']+'|'+row['style']==key
                          for ch in row.get('text','') if not ch.isspace() and ch not in '\u200c\u200d'}
                cmap = font.getBestCmap() or {}
                missing = sorted(ch for ch in needed if ord(ch) not in cmap)
                require(not missing, f"{title_locale} {key} 缺字 " + ''.join(missing))
            if scope == 'Title':
                normalize_myanmar_date_metrics(font, face['font'])
            # Subset before instancing large CJK variable fonts while retaining shaping.
            # fontTools cannot subset AAT shaping tables without losing mappings.
            if 'morx' not in font and 'mort' not in font:
                options = subset.Options()
                options.layout_features = ['*']
                options.name_IDs = ['*']
                options.name_languages = ['*']
                subsetter = subset.Subsetter(options=options)
                subsetter.populate(text=characters)
                subsetter.subset(font)
            if axes:
                coordinates = {axis.axisTag:axes.get(axis.axisTag,axis.defaultValue)
                               for axis in font['fvar'].axes}
                instantiateVariableFont(font,coordinates,inplace=True)
            if 'CFF ' in font:
                cff = font['CFF '].cff
                cff.fontNames[0] = alias
                cff.topDictIndex[0].FamilyName = alias
                cff.topDictIndex[0].FullName = alias
            names = font['name']
            for name in names.names:
                if name.nameID in (1,2,3,4,6,16,17,21,22):
                    name.string = ('Regular' if name.nameID in (2,17,22) else alias).encode(name.getEncoding())
            # Some native Mac fonts ship only legacy names. Expose the exact
            # selected face to Windows FreeType/DirectWrite in Unicode as well.
            for name_id in (1,2,3,4,6,16,17):
                names.setName('Regular' if name_id in (2,17) else alias,name_id,3,1,0x409)
            with tempfile.NamedTemporaryFile(dir=directory,delete=False,suffix='.tmp') as tmp:
                temporary = Path(tmp.name)
            try:
                font.save(temporary)
                os.replace(temporary,derived)
            finally:
                temporary.unlink(missing_ok=True)
        refs[key] = (alias,runtime.ref(derived))
        receipts[key] = {'source':runtime.ref(source),'face_index':index,'axes':axes,
                         'match_kind':'exact-sha256' if provided['sha256']==native['sha256'] else 'system-compatible',
                         'postscript':expected['postscript'],'render_face':runtime.ref(derived)}
    return refs,receipts


def verified_font_paths(plan):
    paths = plan['fonts']
    for item in plan.get('caption_style',{}).get('font_bindings',{}).values():
        face = bound_file(item['render_face'])
        require(str(face) in paths, 'Bound body face is missing from the renderer font list')
    return paths


def body_positions(layout, boxes, raster, *, visible=None):
    """Place measured fill-only glyphs in native template order, in top-left pixels."""
    width,height = raster
    centers = layout['centers'][-len(boxes):]
    positions = [[round(x*width),round((1-y)*height-(box[1]+box[3])/2)]
                 for (x,y),box in zip(centers,boxes)]
    positions[-1][1] = round(layout['bottom_px']*height/1080) - boxes[-1][3]
    def edges(i, offsets=boxes):
        x,y = positions[i]
        a,b,c,d = offsets[i]
        return [x+a,y+b,x+c,y+d]
    def gaps():
        return [edges(i+1)[1]-edges(i)[3] for i in range(len(boxes)-1)]
    # Anchor the last target line to Chinese first. A tall top line must
    # never change the bottom pair's gap when the text wraps.
    for i in range(len(boxes)-2,-1,-1):
        if layout.get('enforce_gaps') or edges(i+1)[1]-edges(i)[3] < 4*height/1080:
            gap = layout['chinese_gap_px'] if i==len(boxes)-2 else layout['foreign_gap_px']
            positions[i][1] = edges(i+1)[1]-round(gap*height/1080)-boxes[i][3]
    proof = {}
    if minimum := layout.get('minimum_target_chinese_gap_px'):
        require(visible and len(visible) == len(boxes) and len(boxes) > 1, '缺少双语字幕的可见边缘测量')
        gap = edges(len(boxes)-1, visible)[1] - max(edges(i, visible)[3] for i in range(len(boxes)-1))
        raise_target = max(0, round(minimum*height/1080) - gap)
        for position in positions[:-1]:
            position[1] -= raise_target
        proof = {'styled_boxes': [edges(i, visible) for i in range(len(boxes))],
                 'styled_target_chinese_gap_px': gap + raise_target}
    if visible and not minimum:
        proof['styled_boxes'] = [edges(i,visible) for i in range(len(boxes))]
    actual = [edges(i) for i in range(len(boxes))]
    max_box_width = (layout['max_width_px'] if layout.get('native_width_mode') == 'font-advance'
                     else max(layout['max_width_px'], layout.get('two_line_max_width_px', 1700)))
    require(all(8*width/1920<=a<c<=width-8*width/1920
                and layout['min_top_px']*height/1080<=b<d<=height-8*height/1080
                and c-a<=max_box_width*width/1920 for a,b,c,d in actual),
            'Body glyphs exceed the selected RC19 profile bounds')
    return positions, {'glyph_boxes':actual,'gaps_px':gaps(),'bottom_px':actual[-1][3], **proof}
