"""Render RC19 caption and flying-title schedules without Fusion or Resolve."""
from pathlib import Path
from fractions import Fraction
from tempfile import TemporaryDirectory
import json
import shutil
import re
from PIL import Image, ImageFont
import numpy as np

from fine_runtime import require, obs
from fine_timeline import rate_of
from fine_caption_layout import (DEFAULT_TWO_LINE_MAX_WIDTH_PX, MIN_TARGET_FIRST_LINE_WORDS,
                                 MIN_TARGET_CHINESE_GAP_PX, NATIVE_SUBTITLE_CHARACTERS_PER_LINE,
                                 native_line_length, target_line_options)
import fine_flying_titles as titles
from fine_title_layout import requires_left_fit
from fine_portable_titles import portable_titles
from fine_title_headless import (POLICY as LEFT_FIT_POLICY, ALPHA_THRESHOLD, Line, ass_effects,
                                 fit_corner_badge, fit_course, normalize_left_title_bar, qa_shortfall_matches,
                                 render_matte, stage_fonts, visible_box)


def ass_time(frame, rate):
    # ASS uses centiseconds; choose the boundary that contains the exact target frame.
    ticks = (frame*100*rate.denominator)//rate.numerator
    seconds, cs = divmod(ticks,100)
    minutes,s = divmod(seconds,60)
    h,m = divmod(minutes,60)
    return f'{h}:{m:02d}:{s:02d}.{cs:02d}'


def escaped(text):
    require('{' not in text and '}' not in text and '\\' not in text, 'ASS control characters need explicit escaping review')
    return text.replace('\n',r'\N')


def event(a,b,rate,style,text,layer=0):
    require(a<b and ass_time(a,rate)!=ass_time(b,rate),'ASS cannot express this frame range')
    return f'Dialogue: {layer},{ass_time(a,rate)},{ass_time(b,rate)},{style},,0,0,0,,{text}\n'


def header(width,height,font,size,bottom):
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font},{size},&H00FFFFFF,&H00FFFFFF,&H00FFFFFF,&H00000000,0,0,0,0,100,100,0,0,1,1,3,2,20,20,{bottom},1
Style: Title,{font},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,1,4,0,0,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def ass_em_scale(path, index=0):
    """Match libass legacy font-height scaling so \\fs probes Resolve's full em width."""
    from fontTools.ttLib import TTFont
    with TTFont(str(path), fontNumber=index, lazy=True) as tt:
        units = tt['head'].unitsPerEm
        os2 = tt['OS/2'] if 'OS/2' in tt else None
        win_height = (os2.usWinAscent + os2.usWinDescent) if os2 is not None else 0
        height = win_height if win_height > 0 else (tt['hhea'].ascent - tt['hhea'].descent)
    return height / units if units > 0 and height > 0 else 1.0


def font_check(fonts, family, style, px, text, cache):
    ref = fonts.get(family+'|'+style)
    require(ref, f'Missing font file: {family}|{style}')
    from fine_runtime import bound_file
    size=max(1,round(px))
    key=(family,style,size)
    if key not in cache:
        from fontTools.ttLib import TTFont
        path=bound_file(ref)
        index=ref.get('index',0)
        font=ImageFont.truetype(str(path),size,index=index)
        require(font.getname()==(family,style), f'Font mismatch: {font.getname()} expected {(family,style)}')
        with TTFont(str(path),fontNumber=index,lazy=True) as tt:
            characters=set(tt.getBestCmap() or {})
            # On Windows the family plus an ASS weight can still resolve to Regular.
            face = tt['name'].getDebugName(4) or family
        cache[key]=(font,path,characters,face)
    font,path,characters,face=cache[key]
    import unicodedata
    missing={c for c in text if not c.isspace() and unicodedata.category(c)!='Cf' and ord(c) not in characters}
    require(not missing,f'{family}|{style} missing glyphs: '+''.join(sorted(missing)))
    return max(font.getlength(line) for line in text.splitlines()),path,face


def adopted_corner_spec(profile):
    pack = profile.get('locale_pack', {})
    locale = pack.get('locale')
    if locale not in ('id', 'mg', 'mn', 'my', 'ta'):
        return None
    directory = titles.ASSETS / locale
    manifest = json.loads((directory / 'pack.json').read_text(encoding='utf-8'))
    entry = manifest.get('corner_badges', {}).get('target')
    if not entry:
        return None
    # Explicit profiles with different editable templates retain their own badge.
    if any(profile['templates'][kind]['sha256'] != manifest['templates'][kind]['sha256']
           for kind in entry['embedded_in']):
        return None
    from fine_runtime import bound_file
    path = bound_file({'path': str(directory / entry['spec']), 'sha256': entry['spec_sha256']})
    spec = json.loads(path.read_text(encoding='utf-8'))
    require(spec['locale'] == locale and spec['fixed_per_language'], 'Incorrect corner badge specification')
    return spec



def horizontal_anchor(block):
    horizontal=re.search(r'HorizontalLeftCenterRight\s*=\s*Input\s*\{\s*Value\s*=\s*(-?\d+)',block)
    return {-1:4,0:5,1:6}.get(int(horizontal[1]) if horizontal else 0,5)


def template_line(line, block, values, raster, escape):
    width,height=raster
    x,y=values['center'][0]*width,(1-values['center'][1])*height
    return (line.tag(round(x),round(y)).replace(r'\an7',fr'\an{horizontal_anchor(block)}',1)
            +line.content(escape))


def render_adopted_badge(runtime, raster, reference, blocks, fonts, cache, work, layout):
    from fine_title_effects import read
    lines, files, native_tags = [], set(), []
    for block in blocks:
        values = titles.read_inputs(block)
        style = values['font'], values['style']
        size = values['size'] * raster[1]
        _, path, face = font_check(fonts, *style, size, values['text'], cache)
        files.add(path)
        weight = 700 if face == style[0] and 'bold' in style[1].lower() else 400
        line = Line(values['text'],face,size,(values['tracking']-1)*size,weight,
                    tuple(read(block).items()),(titles.word_spacing(block)-1)*size)
        lines.append(line)
        native_tags.append(template_line(line,block,values,raster,escaped))
    stage_fonts(files, work/'fonts')
    base = header(*raster, 'Arial', 30, 30)
    if reference is None:
        rows=[render_matte(runtime,work,raster,base+event(0,1,Fraction(1),'Title',tag,1),'badge-template.png')
              for tag in native_tags]
        require(all(rows) and all(a[3]<=b[1] for a,b in zip(rows,rows[1:])),
                'Corner badge template should supply visibly distinct rows')
        reference={'raster':raster,'native_row_bounds_px':rows,'version':'selected-template'}
    else:
        require([line.text for line in lines]==[row['text'] for row in reference['rows']],
                'Corner badge text differs from the adopted language pack')
    tags, boxes, adjustments = fit_corner_badge(runtime, work, raster, reference, lines, base, event, escaped, layout)
    return tags, files, {'version': reference['version'], 'raster': list(raster),
                         'visible_rows_px': boxes, 'spacing_adjustments':adjustments}


def caption_style(locale, raster, review, style_path=None, *, rc19=False):
    if rc19:
        from fine_body_headless import RC19_SUBTITLE_PROFILES, local_body_style
        source = RC19_SUBTITLE_PROFILES
        standard = json.loads(source.read_text(encoding='utf-8'))
        entry = standard['profiles'].get(locale)
        if not entry:
            entry = standard.get('additional_profiles',{}).get(locale)
        if entry and tuple(entry['raster']) == raster:
            settings = local_body_style(entry['style'])
            if style_path:
                selected = json.loads(style_path.read_text(encoding='utf8'))
                require(selected.get('locale')==locale and selected.get('raster')==list(raster)
                        and selected.get('status') in ('reference-approved','resolve-verified'),
                        'Explicit subtitle style must match the approved language and raster')
                native = selected.get('settings',{})
                expected = {'font':settings['target_font']['font'],'style':settings['target_font']['style'],
                            'size':settings['target_font']['size'],'line_spacing':settings['line_spacing'],
                            'position_y':settings['bottom'],'outline_size':settings['outline'],
                            'shadow_blur':settings['shadow_blur']}
                require(all(native.get(k)==v for k,v in expected.items()),
                        'Explicit subtitle profile conflicts with the RC19 template')
            override = review.get('subtitle_style')
            require(override is None or all(settings.get(k)==v for k,v in override.items()),
                    '字幕审查参数与同语种 RC19 规范冲突')
            return settings, {'source':'rc19-headless-mapped-profile','native_status':entry['status'],
                              'upstream':standard['upstream'],'profile_sha256':titles.sha(source)}
    profile_path = style_path or titles.ASSETS.parent / 'subtitle-styles' / locale / 'profile.json'
    profile = json.loads(profile_path.read_text(encoding='utf-8')) if profile_path.is_file() else {}
    style = review.get('subtitle_style')
    if isinstance(style,dict):
        style=dict(style)
        for legacy in ('tamil_font','turkish_font'):
            if legacy in style:
                target=style.pop(legacy)
                require('target_font' not in style or style['target_font']==target,
                        'Conflicting target-language subtitle fonts')
                style['target_font']=target
    if style_path or profile:
        require(profile.get('locale')==locale, 'Subtitle style language differs from this handoff')
    if (profile.get('locale') == locale and profile.get('status') == 'reference-approved'
            and profile.get('raster') == list(raster)):
        settings = profile['settings']
        approved = {key: settings[key] for key in ('font','style','size','line_spacing')}
        approved.update(bottom=settings['position_y'], outline=settings['outline_size'],
                        shadow_x=settings['shadow_offset_x'], shadow_y=-settings['shadow_offset_y'],
                        shadow_blur=settings['shadow_blur'])
        approved.update({key:settings[key] for key in ('chinese_font','target_font','max_raise',
                         'minimum_clearance','max_lines','minimum_wrapped_words') if key in settings})
        require(style is None or all(key in approved and approved[key] == value for key, value in style.items()),
                'Subtitle review conflicts with the approved language style')
        return approved, {'source': 'approved-language-reference', 'profile': str(profile_path),
                          'profile_sha256': titles.sha(profile_path), 'raster': list(raster)}
    require(style_path is None, 'Explicit subtitle style must be approved for the current raster')
    require(isinstance(style, dict) and {'font','style','size','bottom','line_spacing'} <= style.keys(),
            f'{locale} has no approved subtitle style for this raster; supply a course-specific style')
    require(review.get('subtitle_style_evidence'),
            f'{locale} subtitle style needs course-specific reference evidence')
    return style, {'source': 'course-review', 'raster': list(raster),
                   'language_reference_status': profile.get('status'),
                   'evidence': review.get('subtitle_style_evidence')}


def qa_display_review(review):
    from fine_content_category import qa_target_venue, qa_venue_name

    from fine_title_source import chinese_fields
    original = review['text']
    target, chinese = original['target_course'], original['chinese_course']
    source = review['translation_source']
    fields = source['fields']
    zh, missing = chinese_fields(source, review)
    require(not missing, '问答飞标缺中文审定字段')
    venue = qa_target_venue(fields, zh, source.get('language'))
    aliases = {venue, fields['venue'], qa_venue_name(fields['venue'])}
    # Migrate only the approved row's previous field order or short name.
    if target['topic'] == fields['title'] and target['venue'] in aliases:
        target = {**target, 'topic': venue, 'venue': fields['title']}
    elif target['topic'] in aliases:
        target = {**target, 'topic': venue}
    return {**review, 'text': {**original,
              'target_course': target,
              'chinese_course': {**chinese, 'topic': qa_venue_name(chinese['topic'])}}}


def prepare_title_plan(snapshot, handoff, course, process, profile, review):
    from fine_content_category import profile_category, policy, validate_category_source
    category = profile_category(profile)
    rules = policy()['categories'][category]
    if category == 'qa':
        review = qa_display_review(review)
    if category == 'lecture':
        titles.validate_translation_source(handoff,course,review)
    else:
        require(review.get('translation_source'), '问答及课程需同课审定飞标来源')
        validate_category_source(category, review['translation_source'], review, require_complete=True)
    require(review.get('translation_source') is not None or review.get('text_evidence'),
            'Approved course-specific title text is required')
    copy={**snapshot,'active_captions':{'frames':[[r['start'],r['end']] for r in snapshot['tracks']['subtitle']]}}
    from fine_runtime import fingerprint
    copy['fingerprint']=fingerprint(copy)
    layout = profile.get('layout', {})
    local_fit = layout.get('headless_rc19_layout') or (
        (category != 'lecture' or requires_left_fit(profile)) and not layout.get('native_left_fit'))
    require(profile.get('templates'), 'Provide the three editable templates for the current language')
    originals = titles.templates_for(handoff,profile)
    if category=='course' and profile.get('locale_pack'):
        from fine_content_category import checked_variants
        checked_variants(originals,profile)
    plan,comps=titles.make_plan(handoff,process,copy,profile,
        {**review,'timeline_fingerprint':copy['fingerprint'],'main_frames':[0,snapshot['main_frames']]},
        originals=originals, require_native_fit=not local_fit)
    for kind, comp in comps.items():
        raw = titles.kind_blocks(originals[kind])
        for index, (_, _, block) in titles.kind_blocks(comp).items():
            original = titles.read_inputs(raw[index][2])
            adopted = titles.read_inputs(block)
            require(all(adopted[key]==original[key] for key in ('font','style','size')),
                    f'{kind}/{index}: font, weight and size must match the selected template')
    require(plan['profile_check']=='profile-reviewed','RTL title layout needs reviewed language profile')
    return plan, comps, rules, local_fit


def static_title_sources(locale, category, kinds):
    root = Path(__file__).resolve().parents[1] / 'assets' / 'static-titles'
    index = json.loads((root/'static-overlays-index.json').read_text(encoding='utf-8'))
    language = index['languages'][locale]
    require(titles.sha(titles.ASSETS/locale/'pack.json') == language['base_pack_sha256'],
            f'{locale}: static title index belongs to a different template pack')
    sources, dynamic = {}, set()
    for kind in kinds:
        if kind == 'speaker':
            key = 'course_speaker_chinese_badge' if category == 'course' else 'speaker_target_badge'
        elif category == 'course' and kind == 'target_course':
            key = 'course_corner_only'
        else:
            key = 'corner_chinese' if kind == 'chinese_course' or category == 'course' else 'corner_target'
            dynamic.add(kind)
        entry = language['overlays'][key]
        path = root/entry['path']
        require(titles.sha(path) == entry['sha256'], f'{locale}/{key}: static overlay hash mismatch')
        sources[kind] = path
    return sources, dynamic


def verify_qa_title_rows(fitted, review, *, scheduled_roles=None, locale=None, standard_layout=False):
    from fine_content_category import qa_target_venue, qa_venue_name
    from fine_title_source import chinese_date, chinese_fields

    source = review['translation_source']
    fields = source['fields']
    chinese, missing = chinese_fields(source, review)
    require(not missing, '问答飞标缺中文审定字段')
    expected = {
        'target_course': (qa_target_venue(fields, chinese, source.get('language')), fields['title'], fields['date']),
        'chinese_course': (qa_venue_name(chinese['venue']), '现场互动', chinese_date(chinese['date'])),
    }
    for role, (first_line, second_line, date) in expected.items():
        if scheduled_roles is not None and role not in scheduled_roles:
            continue
        card = fitted.get(role, {})
        rows = card.get('rows', [])
        require(len(rows) == 2, f'{role}: 问答飞标须有两行可见文字')
        visible = [
            [field for field in sorted(card['fields'], key=lambda item: item['visible_px'][0])
             if field['visible_px'][1] >= top - 1 and field['visible_px'][3] <= bottom + 1]
            for _, top, _, bottom in rows
        ]
        rtl_ar = bool(standard_layout) and role == 'target_course' and locale in ('ar', 'ur')
        bottom_row = [date, second_line] if rtl_ar else [second_line, date]
        require([[field['text'] for field in row] for row in visible] == [[first_line], bottom_row],
                f'{role}: 问答飞标行序须为「{first_line}」／「{bottom_row[0]}＋{bottom_row[1]}」')
        edges = [(row[0]['visible_px'][0], max(field['visible_px'][2] for field in row))
                 for row in visible]
        left, right = zip(*edges, strict=True)
        require(abs(left[0] - left[1]) <= 1 and
                (abs(right[0] - right[1]) <= 1 or qa_shortfall_matches(rows, right)),
                f'{role}: 问答飞标实际字形与排版位置不符')
    return 'source-and-visible-rows-verified'


@portable_titles
def build_overlay(snapshot, handoff, course, process, profile, review, clean, burned, *, runtime=None, renderer=None, style_path=None, prepared=None):
    from fine_content_category import profile_category
    category = profile_category(profile)
    if category == 'qa':
        review = qa_display_review(review)
    plan, comps, rules, local_fit = prepared or prepare_title_plan(snapshot,handoff,course,process,profile,review)
    scheduled_roles = {clip['kind'] for clip in plan['clips']}
    layout = profile.get('layout', {})
    width,height=plan['dimensions']
    rate=rate_of(snapshot)
    from fine_title_pack import canonical_locale
    locale = canonical_locale(handoff.get('language_code') or handoff['language'])
    style, caption_style_receipt = caption_style(locale, (width,height), review, style_path,
                                                 rc19=layout.get('headless_rc19_layout', False))
    if layout.get('headless_rc19_layout'):
        contract = json.loads((titles.ASSETS.parent/'layout-constraints.json').read_text(encoding='utf-8'))
        layout = {**layout, 'rc19_left': contract['left']}
        body = contract['body']
        project_limit = review.get('resolve_subtitle_line_limit', NATIVE_SUBTITLE_CHARACTERS_PER_LINE)
        require(type(project_limit) is int and project_limit > 0,
                'resolve_subtitle_line_limit 须为已核对的达芬奇项目每行上限（正整数）')
        style = {**style, 'max_lines': body['max_total_lines'], 'max_target_lines': body['max_target_lines'],
                 'max_chinese_lines': body['max_chinese_lines'], 'bottom': 1080-body['bottom_px'],
                 'minimum_clearance': body['title_clearance_px'], 'caption_locale': locale,
                 'minimum_target_first_line_words': MIN_TARGET_FIRST_LINE_WORDS,
                 'native_characters_per_line': (
                     None if (style.get('layout', {}).get('native_width_mode') == 'font-advance' or locale in ('my', 'ta'))
                     else min(project_limit, NATIVE_SUBTITLE_CHARACTERS_PER_LINE))}
        if 'layout' in style and style['layout'].get('gap_basis')!='fill':
            style['layout'] = {**style['layout'], 'minimum_target_chinese_gap_px': MIN_TARGET_CHINESE_GAP_PX}
    size=round(style['size']*height/1080)
    bottom=round(style['bottom']*height/1080)
    fonts=review.get('fonts', {})
    used=set()
    cache={}
    title_lines=[]
    measurements=[]
    title_samples={}
    fitted = {}
    static = {}
    dynamic = set(rules['visible_left_roles'])
    if layout.get('headless_rc19_layout'):
        static, dynamic = static_title_sources(locale, profile['content_category'], scheduled_roles)
    title_bindings = {}
    title_check = font_check
    oxford = bool(static and locale == 'es')
    es_layers = {}
    if oxford and dynamic:
        from fine_oxford import course_cards
        require((width, height) == (1920, 1080), '牛津飞标仅支持 1080p')
        with TemporaryDirectory(dir=clean.parent) as tmp:
            fitted, es_layers, title_bindings = course_cards(
                comps, dynamic, category, Path(tmp), runtime)
    if static and dynamic and not oxford:
        from fine_body_headless import prepare_render_faces
        title_fields = [titles.read_inputs(titles.kind_blocks(comps[kind])[index][2])
                        for kind in sorted(dynamic) for index in range(1, len(titles.KINDS[kind][2])+1)]
        title_faces, title_bindings = prepare_render_faces(
            title_fields, fonts, clean.parent/'title-fonts', runtime,
            ' '.join(field['text'] for field in title_fields), 'Title')
        def title_check(fonts, family, style, px, text, cache):
            alias, ref = title_faces[family+'|'+style]
            return font_check({alias+'|Regular':ref},alias,'Regular',px,text,cache)
    layout = {**layout, 'content_category': category, 'locale': locale}
    corner_reference = None if static else adopted_corner_spec(profile)
    corner_evidence = {}
    if local_fit and not oxford:
        require(runtime and renderer, 'Headless title fitting needs the delivery renderer')
        with TemporaryDirectory(dir=clean.parent) as tmp:
            left_comps = {kind: comps[kind] for kind in dynamic}
            fitted, files = fit_course(runtime,left_comps,(width,height),fonts,title_check,cache,
                                       header,event,escaped,Path(tmp),layout)
            used.update(files)
    if category == 'qa':
        plan['qa_title_row_check'] = verify_qa_title_rows(
            fitted, review, scheduled_roles=scheduled_roles, locale=locale,
            standard_layout=bool(layout.get('headless_rc19_layout')))
        plan['qa_title_verified_roles'] = sorted(scheduled_roles & {'target_course', 'chinese_course'})
    groups = {}
    first_frames = {}
    for clip in plan['clips']:
        first_frames.setdefault(clip['kind'],clip['frames'][0])
    for kind,comp in comps.items():
        if kind not in first_frames and kind not in fitted:
            continue
        blocks=titles.kind_blocks(comp)
        fit = fitted.get(kind)
        group = [(1,tag) for tag in fit['text']] if fit else []
        left_slots = len(titles.KINDS[kind][2])
        if kind not in rules['badge_languages']:
            continue
        chinese_badge = rules['badge_languages'][kind] == 'zh'
        badge_owner = 'chinese_course' if chinese_badge else kind
        badge_slots = len(titles.KINDS[badge_owner][2])
        badge_blocks = [block for index, (_, _, block) in sorted(titles.kind_blocks(comps[badge_owner]).items())
                        if index > badge_slots]
        reference = None if chinese_badge else corner_reference
        use_corner = len(badge_blocks) in (2,3) and bool(
            reference or layout.get('justify_corner_badges',bool(profile.get('locale_pack'))))

        if static:
            use_corner = True
        elif use_corner:
            require(runtime and renderer, 'Corner badge fitting needs the delivery renderer')
            with TemporaryDirectory(dir=clean.parent) as tmp:
                tags, files, corner_evidence[kind] = render_adopted_badge(
                    runtime, (width,height), reference, badge_blocks, fonts, cache, Path(tmp), layout)
            used.update(files)
            group.extend((1, tag) for tag in tags)
        # The template stores Text+ positions in normalized bottom-left coordinates.
        left_blocks = [(index, block) for index, (_, _, block) in sorted(blocks.items())
                       if index <= left_slots and not fit and kind in dynamic]
        right_blocks = [] if use_corner else list(enumerate(badge_blocks, left_slots + 1))
        for index, block in left_blocks + right_blocks:
            values=titles.read_inputs(block)
            text=values['text']
            if not text:
                continue
            px=values['size']*height
            length,path,face=font_check(fonts,values['font'],values['style'],px,text,cache)
            used.add(path)
            if index==1 and kind in ('target_course','chinese_course'):
                require(length <= width/3, f'{kind} heading exceeds one third of frame width')
            measurements.append({'kind':kind,'text_slot':index,'measured_px':round(length,2),
                                 'font':str(path)})
            x,y=values['center'][0]*width,(1-values['center'][1])*height
            horizontal=re.search(r'HorizontalLeftCenterRight\s*=\s*Input\s*\{\s*Value\s*=\s*(-?\d+)',block)
            align={-1:4,0:5,1:6}.get(int(horizontal[1]) if horizontal else 0,5)
            bold=700 if face==values['font'] and 'bold' in values['style'].lower() else 400
            tag=(r'{\an%d\pos(%.2f,%.2f)\fn%s\fs%.2f\b%d\fsp%.2f}' %
                (align,x,y,face,px,bold,(values['tracking']-1)*px))
            from fine_title_effects import read
            tag = tag[:-1] + ass_effects(read(block), px) + "}"
            content = Line(text,face,px,(values['tracking']-1)*px,bold,
                           word_spacing=(titles.word_spacing(block)-1)*px).content(escaped)
            group.append((1,tag+content))
            if index==1 and kind in ('target_course','chinese_course') and kind not in title_samples:
                title_samples[kind]={'text':tag+content,'lines':len(text.splitlines()),'frame':first_frames[kind]}
        # Supported vertical white bar from the original RectangleMask geometry.
        rectangle=re.search(r'\b\w+\s*=\s*RectangleMask\s*\{(.*?)\n\s*\},',comp,re.S)
        if rectangle and kind in dynamic and not oxford:
            region=rectangle[1]
            center=re.search(r'Center\s*=\s*Input\s*\{\s*Value\s*=\s*\{\s*([\d.]+),\s*([\d.]+)',region)
            w=re.search(r'Width\s*=\s*Input\s*\{\s*Value\s*=\s*([\d.]+)',region)
            h=re.search(r'Height\s*=\s*Input\s*\{\s*Value\s*=\s*([\d.]+)',region)
            if center and w and h:
                x,y=float(center[1])*width,(1-float(center[2]))*height
                rw,rh=float(w[1])*width,float(h[1])*height
                if fit:
                    x,top,bottom_edge = fit['bar_center_and_edges']
                    if layout.get('headless_rc19_layout'):
                        rw=12*width/1920
                    fit['bar_px'] = [round(x-rw/2),top,round(x+rw/2),bottom_edge]
                    l,_,r,_ = fit['bar_px']
                    require(0<l<r<fit['rows'][0][0], f'{kind}: invalid vertical bar geometry')
                    y,rh = (top+bottom_edge)/2,bottom_edge-top
                tag=r'{\an7\pos(0,0)\p1\bord0\shad0}'
                shape=f'm {round(x-rw/2)} {round(y-rh/2)} l {round(x+rw/2)} {round(y-rh/2)} {round(x+rw/2)} {round(y+rh/2)} {round(x-rw/2)} {round(y+rh/2)}'
                group.append((0,tag+shape+r'{\p0}'))
        if fit:
            require('bar_px' in fit, f'{kind}: approved vertical bar template is missing')
        groups[kind] = group
    for clip in plan['clips']:
        a,b = clip['frames']
        if not static:
            title_lines.extend(event(a,b,rate,'Title',tag,layer) for layer,tag in groups[clip['kind']])
    caption_reflow=[]
    body_readback=[]
    body_faces={}
    if style.get("layout"):
        from fine_body_headless import prepare_body_fonts
        body_faces, bindings = prepare_body_fonts(style,fonts,clean.parent/"body-fonts",runtime,
                    "".join(row["name"] for row in snapshot["tracks"]["subtitle"]),
                    tibetan=has_tibetan_chinese(snapshot, style))
        caption_style_receipt = {**caption_style_receipt,"font_bindings":bindings}
    base=header(width,height,style['font'],size,bottom)
    fit_evidence = {}
    if fitted or static:
        with TemporaryDirectory(dir=clean.parent) as tmp:
            work = Path(tmp)
            stage_fonts(used,work/'fonts')
            for kind,group in groups.items():
                path = clean.parent/f'{kind}-layout.png'
                ass = base+''.join(event(0,1,Fraction(1),'Title',tag,layer) for layer,tag in group)
                if group:
                    bounds = render_matte(runtime,work,(width,height),ass,path)
                if static:
                    with Image.open(static[kind]) as original:
                        require(original.mode == 'RGBA' and original.size == (1920,1080),
                                'Invalid RC19 static title raster')
                        layer = original.copy()
                    if layer.size != (width,height):
                        layer = layer.resize((width,height), Image.Resampling.LANCZOS)
                    if group:
                        with Image.open(path) as left:
                            layer.alpha_composite(left)
                    if kind in es_layers:
                        layer.alpha_composite(es_layers[kind])
                    adjusted_bar = (not oxford and kind in rules['visible_left_roles'] and
                                    normalize_left_title_bar(layer, layout['rc19_left']))
                    if kind not in es_layers and not group and not adjusted_bar and layer.size == (1920,1080):
                        shutil.copyfile(static[kind], path)
                    else:
                        layer.save(path)
                    bounds = visible_box(layer)

                require(bounds and 0<bounds[0]<bounds[2]<width and 0<bounds[1]<bounds[3]<height,
                        f'{kind}: assembled overlay bounds {bounds} are empty or clipped at {width}x{height}')
                if kind not in rules['visible_left_roles']:
                    require(bounds[0] >= width // 2, f'{kind}: course-only badge must leave the left side empty')
                fit_evidence[kind] = {**fitted.get(kind, {}),'matte':runtime.ref(path),'visible_px':list(bounds)}
        plan['headless_left_fit'] = {'policy':LEFT_FIT_POLICY,'renderer':renderer,
            'alpha_threshold':ALPHA_THRESHOLD,'text':review['text'],'profile_sha256':obs.digest(profile),
            'fonts':[runtime.ref(path) for path in sorted(used)],'raster':[width,height],
            'layout':fit_evidence}
    role_images = {kind: row['matte'] for kind,row in fit_evidence.items()} if static else {}
    if static:
        plan['role_images'] = role_images
        plan['title_font_bindings'] = title_bindings
        plan['static_sources'] = {kind: runtime.ref(path) for kind,path in static.items()}
    with TemporaryDirectory(dir=clean.parent) as tmp:
        work=Path(tmp)
        flyer_work = work/'flyers'
        flyer_work.mkdir()
        if not role_images:
            stage_fonts(used,flyer_work/'audit-fonts')
        regions = measure_flyer_regions(runtime, flyer_work, (width,height), base, groups, role_images)
        caption_lines, cues=caption_events(snapshot,style,fonts,cache,used,rate,(width,height),
                                           bottom,runtime,work,caption_reflow,body_faces,body_readback,
                                           flyer_regions=regions, flyer_clips=plan['clips'])
        stage_fonts(used,work/'audit-fonts')
        audit,caption_lines=check_caption_clearance(runtime,work,(width,height),base,groups,
                                                     plan['clips'],cues,caption_lines,style,
                                                     flyer_regions=regions, body_readback=body_readback)
    clean.write_text(base+''.join(title_lines),encoding='utf-8-sig')
    burned.write_text(base+''.join(title_lines)+caption_lines,encoding='utf-8-sig')
    for kind,sample in title_samples.items():
        path=clean.parent/(kind+'-matte.ass')
        path.write_text(base+event(0,round(rate),rate,'Title',sample['text'],1),encoding='utf-8-sig')
        sample['ass']=str(path)
    return {**plan,'binding':{**plan['binding'],'baseline_fingerprint':snapshot['fingerprint']},
            'measurements':measurements,'caption_reflow':caption_reflow,'caption_clearance':audit,
            'caption_style':{**caption_style_receipt, 'settings':style, 'glyph_readback':body_readback},
            'fonts':[str(p) for p in sorted(used)],
            'title_samples':title_samples,'headless_corner_badge':corner_evidence,
            'renderer':'libass-text-and-bar','visual_equivalence':'pending-actual-frame-review'}



TIBETAN = re.compile(r'[\u0f00-\u0fff]+')


def has_tibetan_chinese(snapshot, style):
    if (style.get('layout') or {}).get('native_sample_1080', {}).get('regions') == 1:
        return False
    counts = snapshot.get('target_line_counts', {})
    for row in snapshot['tracks']['subtitle']:
        n = counts.get(str(row['cue_id']))
        if n and any(TIBETAN.search(line) for line in row['name'].splitlines()[n:]):
            return True
    return False


def caption_events(snapshot, style, fonts, cache, used, rate, raster, bottom, runtime, work, reflow,
                   body_faces=None, readback=None, *, flyer_regions=None, flyer_clips=()):
    width,height = raster
    spacing = round(style['size']*height/1080)+round(style.get('line_spacing',-5)*height/1080)
    # Render potentially over-wide lines on a wider canvas to measure unclipped ink.
    wide = width*2
    base = header(wide,height,style['font'],style['size'],bottom)
    probed,staged = {},set()
    # Optional glyph fallback for non-Chinese target lines (e.g. Latin guillemets «»
    # absent from script-specific Noto Sans Myanmar, covered by bound Noto Sans SC).
    target_cmap, fallback_info = None, None
    # A title-only preview has no caption glyphs to probe in the subset fonts.
    if snapshot['tracks']['subtitle'] and body_faces and style.get('target_font') and style.get('chinese_font'):
        tf = style['target_font']
        cf = style['chinese_font']
        tk = tf['font'] + '|' + tf['style']
        ck = cf['font'] + '|' + cf['style']
        if tk in body_faces and ck in body_faces and tk != ck:
            t_alias, t_ref = body_faces[tk]
            c_alias, c_ref = body_faces[ck]
            t_size = max(1, round(tf.get('size', style['size']) * height / 1080))
            font_check({t_alias + '|Regular': t_ref}, t_alias, 'Regular', t_size, ' ', cache)
            font_check({c_alias + '|Regular': c_ref}, c_alias, 'Regular', t_size, ' ', cache)
            target_cmap = cache[(t_alias, 'Regular', t_size)][2]
            c_font, c_path, c_chars, c_face = cache[(c_alias, 'Regular', t_size)]
            fallback_info = (c_font, c_path, c_chars, c_face)

    zh_pair = None
    if body_faces and 'zh_missing_glyphs' in style:
        def read_face(spec):
            alias,ref=body_faces[spec['font']+'|'+spec['style']]
            size=round(spec['size']*height/1080)
            font_check({alias+'|Regular':ref},alias,'Regular',size,' ',cache)
            return cache[(alias,'Regular',size)]
        zh_pair = tuple(read_face(style[k]) for k in ('chinese_font','zh_missing_glyphs'))
    tibetan = (body_faces or {}).get('Microsoft Himalaya|Regular')

    def tibetan_metrics(text, size):
        alias, ref = tibetan
        return font_check({alias+'|Regular':ref},alias,'Regular',size,text,cache)

    def render_text(text, face, chinese):
        if chinese and tibetan and TIBETAN.search(text):
            # A whole stack must be shaped as a run, never one glyph at a time.
            chunks, end = [], 0
            for match in TIBETAN.finditer(text):
                chunks.append(render_text(text[end:match.start()], face, True))
                chunks.append(r'{\fn%s}%s{\fn%s}' % (tibetan[0], escaped(match[0]), face))
                end = match.end()
            return ''.join(chunks) + render_text(text[end:], face, True)
        if chinese and zh_pair:
            primary, fallback=zh_pair
            return ''.join(escaped(c) if ord(c) in primary[2] or c.isspace() else
                (r'{\fn%s}%s{\fn%s}' % (fallback[3],escaped(c),face)) for c in text)
        if chinese or target_cmap is None or fallback_info is None:
            return escaped(text)
        _, _, fb_chars, fb_face = fallback_info
        import unicodedata
        if not any(not c.isspace() and unicodedata.category(c) != 'Cf'
                   and ord(c) not in target_cmap and ord(c) in fb_chars for c in text):
            return escaped(text)
        out, buf, in_fb = [], [], False
        for ch in text:
            use_fb = (not ch.isspace() and unicodedata.category(ch) != 'Cf'
                      and ord(ch) not in target_cmap and ord(ch) in fb_chars)
            if use_fb != in_fb and buf:
                chunk = escaped(''.join(buf))
                out.append((r'{\fn%s}%s{\fn%s}' % (fb_face, chunk, face)) if in_fb else chunk)
                buf = []
            in_fb = use_fb
            buf.append(ch)
        if buf:
            chunk = escaped(''.join(buf))
            out.append((r'{\fn%s}%s{\fn%s}' % (fb_face, chunk, face)) if in_fb else chunk)
        return ''.join(out)

    def line_events(text, face, size, x, y, a, b, frame_rate, scale=1, weight=0, chinese=False):
        content = render_text(text, face, chinese)
        tracking = style.get('chinese_font' if chinese else 'target_font',{}).get('tracking',0)
        if tracking and (chinese or style["target_font"]["font"]!="Noto Naskh Arabic"):
            content = (r'{\fsp%.4f}' % (size*tracking/1000)) + content
        if 'shadow_blur' not in style:
            tag = r'{\an2\pos(%d,%d)\xshad3\yshad3\blur1\fn%s\fs%g}' % (x,y,face,size)
            return event(a,b,frame_rate,'Caption',tag+content,2)
        # Render the blurred shadow underneath an unblurred white glyph and outline.
        shadow = r'{\an2\pos(%g,%g)\bord0\shad0\blur%g\1c&H000000&\fn%s\fs%g}' % (
            x+style['shadow_x'],y+style['shadow_y'],style['shadow_blur'],face,size)
        appearance = style.get('chinese_font', {}) if chinese else {}
        outline = appearance.get('outline',style['outline'])
        color=''.join(f'{value:02X}' for value in reversed(appearance.get('outline_rgb',style.get('outline_rgb',[0,0,0]))))
        shadow=shadow[:-1]+r'\fscx%g}' % (scale*100)
        front = r'{\an2\pos(%d,%d)\bord%g\3c&H%s&\shad0\fn%s\fs%g\fscx%g}' % (
            x,y,outline,color,face,size,scale*100)
        extra = (event(a,b,frame_rate,'Caption',front[:-1]+r'\bord%g\3c&HFFFFFF&}' % weight+content,4)
                 if weight else '')
        return (event(a,b,frame_rate,'Caption',shadow+content,2)
                + event(a,b,frame_rate,'Caption',front+content,3) + extra)
    layout = style.get('layout', {})
    width_limit = layout.get('max_width_px', width-40)
    two_line_limit = (None if layout.get('native_width_mode') == 'font-advance'
                      else max(width_limit, min(width - 220, layout.get(
                          'two_line_max_width_px', round(DEFAULT_TWO_LINE_MAX_WIDTH_PX * width / 1920)))))
    native_limit = style.get('native_characters_per_line')
    em_scales = {}

    def fits(line, face, size, path, font_index, advance_px, scale, weight, chinese, *, limit_override=None):
        if native_limit and native_line_length(line) > native_limit:
            return False
        limit = limit_override if limit_override is not None else (
            width_limit if chinese else layout.get('target_max_width_px', width_limit))
        # Pillow measures the bound face at the native size. ASS uses different
        # em metrics, so its smaller ink box cannot waive the native width limit.
        if layout.get('native_width_mode') == 'font-advance':
            return advance_px * scale <= limit
        if advance_px * scale < min(limit - 40, limit * 0.95):
            return True
        require(runtime, 'Subtitle width requires measurement with the delivery renderer')
        if path not in staged:
            stage_fonts([path],work/'fonts')
            staged.add(path)
        if not chinese and fallback_info is not None and fallback_info[1] not in staged:
            stage_fonts([fallback_info[1]], work/'fonts')
            staged.add(fallback_info[1])
        if chinese and zh_pair and zh_pair[1][1] not in staged:
            stage_fonts([zh_pair[1][1]],work/'fonts')
            staged.add(zh_pair[1][1])
        scale_key = (path, font_index)
        if scale_key not in em_scales:
            em_scales[scale_key] = ass_em_scale(path, font_index)
        probe_size = round(size * em_scales[scale_key], 2)
        key = line,face,probe_size,path,scale,weight,chinese
        if key not in probed:
            ass = base+line_events(line,face,probe_size,wide//2,height//2,0,1,Fraction(1),scale,weight,chinese)
            box = render_matte(runtime,work,(wide,height),ass,'caption.png')
            require(box, 'No visible subtitle pixels')
            probed[key] = box
        box = probed[key]
        margin = (wide-limit)//2
        return margin<=box[0] and box[2]<=wide-margin

    def metrics(line, chinese):
        face = (style.get('chinese_font') if chinese else style.get('target_font')) or style
        size = round(face.get('size',style['size'])*height/1080)
        scale,weight = face.get('scale_x',1), face.get('weight_px',0)*height/1080
        if chinese and tibetan and TIBETAN.search(line):
            # Retain the original Chinese font metrics for the baseline.
            alias,ref = body_faces[face['font']+'|'+face['style']]
            length = 0
            for part in re.split(r'([\u0f00-\u0fff]+)', line):
                if not part:
                    continue
                if TIBETAN.fullmatch(part):
                    advance, path, _ = tibetan_metrics(part, size)
                    used.add(path)
                    if path not in staged:
                        stage_fonts([path],work/'fonts')
                        staged.add(path)
                else:
                    advance = metrics(part, True)[2]
                length += advance
            _, path, ass_face = font_check({alias+'|Regular':ref},alias,'Regular',size,' ',cache)
            return (line, ass_face, size, scale, weight),path,length,ref.get('index',0)
        if chinese and zh_pair:
            primary,fallback=zh_pair
            missing={c for c in line if not c.isspace() and ord(c) not in primary[2]}
            require(all(ord(c) in fallback[2] for c in missing),'日中字幕存在未覆盖字形')
            used.add(fallback[1])
            length=sum((fallback if c in missing else primary)[0].getlength(c) for c in line)
            return (line,primary[3],size,scale,weight),primary[1],length,0
        if body_faces:
            alias,ref = body_faces[face['font']+'|'+face['style']]
            if not chinese and target_cmap is not None and fallback_info is not None:
                import unicodedata
                fb_font, fb_path, fb_chars, _ = fallback_info
                missing = {c for c in line if not c.isspace() and unicodedata.category(c) != 'Cf'
                           and ord(c) not in target_cmap}
                if missing and all(ord(c) in fb_chars for c in missing):
                    p_font, path, _, ass_face = cache[(alias, 'Regular', max(1, round(size)))]
                    length = sum((fb_font if ch in missing else p_font).getlength(ch) for ch in line)
                    used.add(fb_path)
                    font_index = ref.get('index', 0)
                    return (line, ass_face, size, scale, weight), path, length, font_index
            length,path,ass_face = font_check({alias+'|Regular':ref},alias,'Regular',size,line,cache)
            font_index = ref.get('index',0)
        else:
            ref = fonts.get(face['font']+'|'+face['style']) or {}
            length,path,ass_face = font_check(fonts,face['font'],face['style'],size,line,cache)
            font_index = ref.get('index',0)
        return (line,ass_face,size,scale,weight), path, length, font_index

    def checked(line, chinese, *, limit_override=None):
        row, path, length, font_index = metrics(line, chinese)
        text, face, size, scale, weight = row
        fits_here = fits(text,face,size,path,font_index,length,scale,weight,chinese,
                         limit_override=limit_override)
        return display_metrics(row, path, font_index), path, fits_here

    def display_metrics(row, path, font_index):
        # Match the native em probe on display, including collision reflows.
        # Leave the size written to Resolve and the current width checks intact.
        if not layout.get('ass_match_native_em'):
            return row
        key = (path, font_index)
        if key not in em_scales:
            em_scales[key] = ass_em_scale(path, font_index)
        text, face, size, scale, weight = row
        return text, face, round(size * em_scales[key]), scale, weight

    def alternative_row(line):
        row, path, _, index = metrics(line, False)
        return display_metrics(row, path, index)

    result, cues, prepared = [], [], []
    remaining_layouts = {}
    minimum_words = style.get('minimum_target_first_line_words')
    for row in snapshot['tracks']['subtitle']:
        lines = []
        display_target_count=0
        original = row['name'].splitlines()
        target_count = snapshot.get('target_line_counts', {}).get(str(row['cue_id']))
        if style.get('target_font') or style.get('chinese_font') or 'max_target_lines' in style:
            require(type(target_count) is int and 0<target_count<len(original),
                    f'Subtitle {row["cue_id"]} is missing the target/Chinese line partition')
        chosen = original
        if minimum_words:
            options = target_line_options(
                original[:target_count], style['caption_locale'], minimum_words,
                lambda text: metrics(text, False)[2], lambda text: checked(text, False)[2],
                two_line_fits=(None if two_line_limit is None
                               else lambda text: checked(text, False, limit_override=two_line_limit)[2]))
            target = next(options, None)
            if flyer_regions:
                remaining_layouts[str(row['cue_id'])] = options
            require(target, f'字幕 {row["cue_id"]}（{row["start"]}–{row["end"]} 帧）无法排成单行或首行至少 {minimum_words} 词的两行')
            chosen = [*target, *original[target_count:]]
            target_count = len(target)
        for line_index, line in enumerate(chosen):
            if (layout or {}).get('native_sample_1080', {}).get('regions') == 1 and line_index>=target_count:
                continue
            chinese = target_count is not None and line_index>=target_count
            override = two_line_limit if (not chinese and target_count == 2) else None
            fitted, path, fits_here = checked(line, chinese, limit_override=override)
            used.add(path)
            if not chinese:
                display_target_count += 1
            if fits_here:
                lines.append(fitted)
                continue
            require(not minimum_words, f'字幕 {row["cue_id"]}（{row["start"]}–{row["end"]} 帧）中文单行超出排版宽度或原生行长')
            splits = [(line[:m.start()],line[m.end():]) for m in re.finditer(r' +',line)
                      if m.start() and m.end()<len(line)
                      and len(line[m.end():].split())>=style.get('minimum_wrapped_words',1)]
            # Prefer balanced lines, keeping the original wording and punctuation.
            options = sorted(splits,key=lambda pair: max(metrics(text,chinese)[2] for text in pair))
            for pair in options:
                fitted = [checked(text, chinese) for text in pair]
                if all(fits_here for _, _, fits_here in fitted):
                    lines.extend(part for part, _, _ in fitted)
                    used.update(path for _, path, _ in fitted)
                    if not chinese:
                        display_target_count += 1
                    break
            else:
                raise ValueError(f'Subtitle {row["cue_id"]} cannot fit at a natural break')
        require(len(lines)<=style.get('max_lines',3), f'Subtitle {row["cue_id"]} exceeds the language line limit')
        if 'max_target_lines' in style:
            require(display_target_count<=style['max_target_lines']
                    and len(lines)-display_target_count<=style['max_chinese_lines'],
                    f'Subtitle {row["cue_id"]} exceeds the RC19 language line limit')
        if (layout or {}).get('native_sample_1080', {}).get('regions') == 1:
            require(display_target_count==1, '粤语要求单行，当前字幕过长，请按语义拆句')
            lines=lines[:1]
        prepared.append((row,lines,display_target_count))
    glyphs, ink = {}, {}
    staged_geometry_fonts = set()
    def measure_geometry(rows):
        geometry_dir = work/'body-geometry'
        geometry_dir.mkdir(exist_ok=True)
        stage_fonts(used-staged_geometry_fonts,geometry_dir/'audit-fonts')
        staged_geometry_fonts.update(used)
        if tibetan or style.get('zh_missing_glyphs') or any(style.get(k,{}).get('tracking') for k in ('target_font','chinese_font')):
            keys=list(dict.fromkeys((*line,i>=count) for _,lines,count in rows
                                    for i,line in enumerate(lines) if (*line,i>=count) not in ink))
            events=[]
            for text,face,size,scale,weight,is_zh in keys:
                styled_event=line_events(text,face,size,width//2,height//2,0,1,Fraction(1),scale,weight,is_zh)
                front=next(x for x in styled_event.splitlines() if x.startswith('Dialogue: 3,'))
                events.extend((re.sub(r'\\bord[0-9.]+',r'\\bord0',front),styled_event))
            sheet=header(width,height,style['font'],style['size'],0)
            for j,mask in enumerate(matte_boxes(runtime,geometry_dir,raster,sheet,events)):
                box=ink_box(mask)
                require(box,'正文样张无可见字形')
                dest,k=(ink,keys[j//2]) if j%2 else (glyphs,keys[j//2][:4])
                dest[k]=[v-(width//2 if i%2==0 else height//2) for i,v in enumerate(box)]
            return
        keys = list(dict.fromkeys(line[:4] for _, lines, _ in rows for line in lines if line[:4] not in glyphs))
        samples = [event(0,1,Fraction(1),'Caption',
                   r'{\an2\pos(%d,%d)\bord0\shad0\fn%s\fs%d\fscx%g}' %
                   (width//2,height//2,face,size,scale*100)
                   + render_text(text, face, fallback_info is not None and face == fallback_info[3]))
                   for text,face,size,scale in keys]
        sheet = header(width,height,style['font'],style['size'],0)
        for key,mask in zip(keys,matte_boxes(runtime,geometry_dir,raster,sheet,samples),strict=True):
            bounds = ink_box(mask)
            require(bounds, 'Body glyph readback is empty')
            glyphs[key] = [v-(width//2 if i%2==0 else height//2) for i,v in enumerate(bounds)]
        if layout.get('minimum_target_chinese_gap_px') or layout.get('gap_basis')=='fill':
            styled = list(dict.fromkeys((*line, i >= count) for _, lines, count in rows
                                       for i, line in enumerate(lines) if (*line, i >= count) not in ink))
            samples = [line_events(text, face, size, width//2, height//2, 0, 1, Fraction(1), scale, weight, chinese)
                       for text, face, size, scale, weight, chinese in styled]
            for key, mask in zip(styled, matte_boxes(runtime,geometry_dir,raster,sheet,samples),strict=True):
                bounds = ink_box(mask)
                require(bounds, '字幕描边和阴影测量为空')
                ink[key] = [v-(width//2 if i%2==0 else height//2) for i,v in enumerate(bounds)]
    if layout:
        from fine_body_headless import body_positions
        measure_geometry(prepared)

        def measure_positions(lines, count):
            visible = [ink[(*line, i >= count)] for i,line in enumerate(lines)] if ink else None
            return body_positions(layout, [glyphs[line[:4]] for line in lines], raster, visible=visible)

    minimum_flyer_gap = style.get('minimum_clearance', 2)*height/1080
    for row,lines,display_target_count in prepared:
        if glyphs:
            positions, measured = measure_positions(lines, display_target_count)
            if flyer_regions and minimum_words and len(lines)>1:
                active = active_flyer_regions(row, flyer_clips, flyer_regions)
                def clearance(evidence):
                    boxes = evidence.get('styled_boxes', evidence['glyph_boxes'])
                    return min((box_gap(box, flyer) for box in boxes for flyer in active), default=float('inf'))
                if clearance(measured) < minimum_flyer_gap:
                    chinese = lines[display_target_count:]
                    options = remaining_layouts[str(row['cue_id'])]
                    alternatives = [(row, [*(alternative_row(line) for line in target), *chinese], len(target))
                                    for target in options]
                    measure_geometry(alternatives)
                    for _, alternative, count in alternatives:
                        candidate_positions, candidate = measure_positions(alternative, count)
                        if clearance(candidate) >= minimum_flyer_gap:
                            lines, display_target_count = alternative, count
                            positions, measured = candidate_positions, candidate
                            break
            if readback is not None:
                if layout.get('native_width_mode') == 'font-advance':
                    measured['native_widths_px'] = [metrics(line[0], i >= display_target_count)[2] * line[3]
                                                    for i, line in enumerate(lines)]
                readback.append({'cue_id':row['cue_id'],**measured})
        else:
            positions = [(width//2,height-bottom-(len(lines)-1-i)*spacing) for i in range(len(lines))]
        original = row['name'].splitlines()
        display = [line[0] for line in lines]
        # The source still contains Chinese for audit, the screen shows only Cantonese.
        if (layout or {}).get('native_sample_1080', {}).get('regions') == 1:
            display = display + original[snapshot['target_line_counts'][str(row['cue_id'])]:]
        if display != original:
            reflow.append({'cue_id':row['cue_id'],'frames':[row['start'],row['end']],
                           'source_lines':original,'display_lines':display,
                           'target_line_count':display_target_count})
        synthetic = []
        for i,(line,ass_face,size,scale,weight) in enumerate(lines):
            x,y = positions[i]
            result.append(line_events(line,ass_face,size,x,y,row['start'],row['end'],rate,scale,weight,i>=display_target_count))
            sample = line_events(line,ass_face,size,x,y,0,1,Fraction(1),scale,weight,i>=display_target_count)
            synthetic.append(sample)
            if tibetan and i>=display_target_count and TIBETAN.search(line):
                require(readback and i == len(lines)-1, '藏文只支持中文单行')
                readback[-1].update(tibetan_ass=sample, tibetan_line=line)
        cues.append((row, ''.join(synthetic)))
    return ''.join(result), cues


def matte_boxes(runtime, work, raster, base, events):
    # Measure the same libass pixels as delivery, in bounded parallel batches.
    from concurrent.futures import ThreadPoolExecutor
    import os
    width,height = raster
    rate = Fraction(1)
    batches = [(idx, events[start:start+16]) for idx, start in enumerate(range(0, len(events), 16))]
    if not batches:
        return

    def render_batch(item):
        idx, batch = item
        scheduled = []
        for index, lines in enumerate(batch):
            for line in lines.splitlines():
                lead, _, _, remainder = line.split(',', 3)
                scheduled.append(f'{lead},{ass_time(index,rate)},{ass_time(index+1,rate)},{remainder}\n')
        ass_name = f'audit-{idx:04d}.ass'
        (work / ass_name).write_text(base + ''.join(scheduled), encoding='utf-8-sig')
        payload = runtime.command([runtime.render_environment['ffmpeg']['path'],'-nostdin','-v','error',
            '-f','lavfi','-i',f'color=c=black@0.0:s={width}x{height}:r=1,format=rgba',
            '-vf',f'ass={ass_name}:fontsdir=audit-fonts:alpha=1,alphaextract',
            '-frames:v',str(len(batch)),'-threads','1','-pix_fmt','gray','-f','rawvideo','pipe:1'],
            cwd=work,capture=True)
        masks = np.frombuffer(payload, dtype=np.uint8).reshape(len(batch), height, width)
        return [mask > ALPHA_THRESHOLD for mask in masks]

    workers = min(4, max(1, (os.cpu_count() or 2) // 2), len(batches))
    if workers > 1:
        from collections import deque
        with ThreadPoolExecutor(max_workers=workers) as pool:
            it = iter(batches)
            pending = deque(pool.submit(render_batch, item) for _, item in zip(range(workers * 2), it))
            while pending:
                fut = pending.popleft()
                nxt = next(it, None)
                if nxt is not None:
                    pending.append(pool.submit(render_batch, nxt))
                yield from fut.result()
    else:
        for item in batches:
            yield from render_batch(item)


def ink_box(mask, offset=0):
    ys=np.flatnonzero(mask.any(axis=1))
    xs=np.flatnonzero(mask.any(axis=0))
    return (int(xs[0])+offset,int(ys[0]),int(xs[-1])+1+offset,int(ys[-1])+1) if ys.size else None


def box_gap(a,b):
    dx=max(b[0]-a[2],a[0]-b[2],0)
    dy=max(b[1]-a[3],a[1]-b[3],0)
    return (dx*dx+dy*dy)**.5


def measure_flyer_regions(runtime, work, raster, base, groups, role_images):
    width,height=raster
    title_events=[''.join(event(0,1,Fraction(1),'Title',tag,layer) for layer,tag in group)
                  for group in groups.values()]
    if role_images:
        title_masks = []
        for kind in groups:
            with Image.open(role_images[kind]['path']) as image:
                title_masks.append(np.asarray(image.getchannel('A')) > ALPHA_THRESHOLD)
    else:
        title_masks=matte_boxes(runtime,work,raster,base,title_events)
    half=width//2
    regions={}
    for kind,mask in zip(groups,title_masks,strict=True):
        regions[kind]=[box for box in (ink_box(mask[:,:half]),ink_box(mask[:,half:],half)) if box]
    require(all(boxes and all(0<x1<x2<width and 0<y1<y2<height for x1,y1,x2,y2 in boxes)
                for boxes in regions.values()), 'A selected title template produced empty or clipped ink')
    return regions


def active_flyer_regions(row, clips, regions):
    kinds = {clip['kind'] for clip in clips if clip['frames'][0]<row['end'] and row['start']<clip['frames'][1]}
    return [region for kind in kinds for region in regions[kind]]


def check_caption_clearance(runtime, work, raster, base, groups, clips, cues, caption_lines, style, *,
                            role_images=None, flyer_regions=None, body_readback=()):
    width,height=raster
    regions = flyer_regions if flyer_regions is not None else measure_flyer_regions(runtime, work, raster, base, groups, role_images)
    line_boxes = {row['cue_id']:row['styled_boxes'] for row in body_readback if 'styled_boxes' in row}
    minimum=style.get('minimum_clearance',2)*height/1080
    require(minimum>0,'Invalid subtitle safe-area settings')
    caption_masks=matte_boxes(runtime,work,raster,base,[text for _,text in cues])
    pairs=[]
    widest=None
    longest=None
    for (row,_), mask in zip(cues,caption_masks,strict=True):
        box=ink_box(mask)
        require(box and 0<box[0]<box[2]<width and 0<box[1]<box[3]<height,
                f'Subtitle {row["cue_id"]} has empty or clipped ink')
        info={'cue_id':row['cue_id'],'frames':[row['start'],row['end']]}
        pixels=box[2]-box[0]
        chars=sum(not c.isspace() for c in row['name'])
        if widest is None or pixels>widest['width_px']:
            widest={**info,'width_px':pixels}
        if longest is None or chars>longest['nonspace_codepoints']:
            longest={**info,'nonspace_codepoints':chars}
        kinds={clip['kind'] for clip in clips if clip['frames'][0]<row['end'] and row['start']<clip['frames'][1]}
        pairs.append((info,line_boxes.get(row['cue_id'], [box]),kinds))
    nearest=None
    for info,boxes,kinds in pairs:
        for kind in sorted(kinds):
            distance=min(box_gap(box,region) for box in boxes for region in regions[kind])
            if distance<minimum:
                raise ValueError(f'字幕 {info["cue_id"]}（{info["frames"][0]}–{info["frames"][1]} 帧）'
                                 f'距飞标 {distance:.1f} px。请在原字号、字宽和基线下重新断行。')
            if nearest is None or distance<nearest['lower_bound_px']:
                nearest={**info,'title_kind':kind,'lower_bound_px':distance}
    return ({'cues_checked':len(cues), 'cooccurrences':sum(len(kinds) for _,_,kinds in pairs),
             'subtitle_offset_up_px':0,'nearest':nearest,'longest':longest,'widest':widest,
             'minimum_required_px':minimum},caption_lines)


def verify_raster_width(runtime, plan, directory):
    """Render the real libass heading to an alpha matte and count visible pixels."""
    from PIL import Image
    from tempfile import TemporaryDirectory
    import shutil
    import numpy as np
    width,height=plan['dimensions']
    results={}
    with TemporaryDirectory(dir=directory) as tmp:
        work=Path(tmp)
        (work/'fonts').mkdir()
        for path in plan['fonts']:
            shutil.copyfile(path,work/'fonts'/Path(path).name)
        for kind,sample in plan['title_samples'].items():
            shutil.copyfile(sample['ass'],work/'matte.ass')
            out=directory/(kind+'-matte.png')
            runtime.command([runtime.render_environment['ffmpeg']['path'],'-nostdin','-v','error','-y','-f','lavfi','-i',
                             f'color=c=black@0.0:s={width}x{height},format=rgba',
                             '-vf','ass=matte.ass:fontsdir=fonts:alpha=1','-frames:v','1','-threads','1',
                             '-pix_fmt','rgba',out],cwd=work)
            alpha=np.asarray(Image.open(out).convert('RGBA'))[:,:,3]
            y=np.flatnonzero(alpha.any(axis=1))
            require(y.size>0 and len(y)<height,'Heading matte is empty or opaque')
            bands=np.split(y,np.flatnonzero(np.diff(y)>1)+1)
            if sample['lines']==1:
                bands=[y]
            else:
                # Select the largest inter-line gap, preserving detached marks.
                separators=np.diff(y)
                split=int(np.argmax(separators))
                require(separators[split]>1,'Two-line title lacks a verifiable transparent separator')
                bands=[y[:split+1],y[split+1:]]
            widths=[]
            for band in bands:
                x=np.flatnonzero(alpha[band,:].any(axis=0))
                require(x.size and x[0]>0 and x[-1]<width-1,'Title clipped by frame edge')
                span=int(x[-1]-x[0]+1)
                require(3*span<=width,'Rendered title exceeds one third of frame width')
                widths.append(span)
            results[kind]={'widths_px':widths,'limit_px':width//3,'matte':runtime.ref(out)}
    return results
