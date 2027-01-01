"""Fit RC19 left blocks using the same libass pixels used for delivery."""
from dataclasses import dataclass, replace
import math
from fractions import Fraction
from pathlib import Path
import shutil
import re

from PIL import Image

from fine_runtime import require
import fine_flying_titles as titles


from fine_portable_titles import ENGINE

POLICY = 'libass-fixed-left-title-bar-v19-uk-ref-badges-wasm-' + ENGINE
MYANMAR_TARGET_TEXT_DROP_1080_PX = 8
SHARED_METADATA_BASELINE = frozenset({'de', 'fr', 'it', 'tr', 'id', 'mg', 'mn'})
ALPHA_THRESHOLD = 32
QA_TARGET_METADATA_1080_PX = {'mg': 21.991, 'my': 26.347, 'uk': 18.850, 'ta': 21.991, 'mn': 22.0}


_community=titles.ASSETS/'community.json'
if _community.is_file():
    import json
    SHARED_METADATA_BASELINE=SHARED_METADATA_BASELINE.union(json.loads(_community.read_bytes()))

def ass_effects(values, size):
    """Map explicit Text+ outline and shadow settings to libass pixels."""
    tags = ''
    for layer, channel in ((2, 3), (3, 4)):
        if not values.get(f'Enabled{layer}'):
            continue
        rgb = [round(255 * values.get(f'{c}{layer}', 0)) for c in 'BGR']
        opacity = values.get(f'Opacity{layer}', 1) * values.get(f'Alpha{layer}', 1)
        tags += chr(92) + f'{channel}c&H' + ''.join(f'{c:02X}' for c in rgb) + '&'
        tags += chr(92) + f'{channel}a&H{round(255*(1-opacity)):02X}&'
        if layer == 2:
            tags += chr(92) + f"bord{size * values.get('Thickness2', 0):.3f}"
        else:
            x, y = values.get('Offset3', (0, 0))
            tags += chr(92) + f'xshad{x*size:.3f}' + chr(92) + f'yshad{-y*size:.3f}'
    return tags


@dataclass(frozen=True)
class Line:
    text: str
    face: str
    size: float
    spacing: float
    weight: int
    effects: tuple = ()
    word_spacing: float = 0
    tracking_parts: tuple = ()

    def tag(self, x, y):
        return (r'{\an7\pos(%d,%d)\fn%s\fs%.3f\b%d\fsp%.3f\bord0'
                % (x, y, self.face, self.size, self.weight, self.spacing)
                + ass_effects(dict(self.effects), self.size) + "}")

    def content(self, escaped):
        if self.tracking_parts and self.spacing:
            # Apply the advance to an invisible separator. Nonzero tracking on
            # Myanmar glyphs themselves would disable libass complex shaping.
            separator = r'{\fsp%.3f}' % self.spacing + '\u200b' + r'{\fsp0}'
            return r'{\fsp0}' + separator.join(escaped(part) for part in self.tracking_parts)
        text = escaped(self.text)
        if self.word_spacing:
            extra = r"{\fsp%.3f}" % (self.spacing+self.word_spacing)
            reset = r"{\fsp%.3f}" % self.spacing
            return re.sub(r' +', lambda match: extra+match[0]+reset, text)
        return text


@dataclass(frozen=True)
class ArabicHeading(Line):
    width_percent: float = 100.0

    def tag(self, x, y):
        return super().tag(x, y)[:-1] + r'\fscx%.4f}' % self.width_percent


def fit_arabic_heading(line, natural, target, measure, rules):
    # Keep a single shaped run. Measure the actual raster, respecting the existing cap.
    limit = min(target, math.floor(natural * rules['max_width_expansion']))
    best, width = line, natural
    lo, hi = 100., 100. * rules['max_width_expansion']
    for _ in range(14):
        pct = min(hi, 100. * limit / natural) if _ == 0 else (lo + hi) / 2
        trial = ArabicHeading(**vars(line), width_percent=pct)
        visible = dimension(measure(trial))
        if visible <= limit:
            if visible > width:
                best, width = trial, visible
            if width == limit:
                break
            lo = pct
        else:
            hi = pct
    return best


def stage_fonts(paths, folder):
    folder.mkdir(exist_ok=True)
    for path in sorted(set(paths)):
        path = Path(path)
        target = folder/path.name
        require(not target.exists(), f'Conflicting render font filename: {path.name}')
        shutil.copyfile(path, target)


def visible_box(image, threshold=ALPHA_THRESHOLD):
    return image.getchannel('A').point(lambda n: 255 if n>threshold else 0).getbbox()


def left_bar_vertical_bounds(height, geometry):
    top = geometry['bar_top_px']
    bottom = top + geometry['bar_height_px']
    return round(top * height / 1080), round(bottom * height / 1080)


def normalize_left_title_bar(image, geometry):
    """Adjust only the height and vertical position of the isolated white bar."""
    width, height = image.size
    strip = (0, 0, round(43 * width / 1920), height)
    alpha = image.getchannel('A')
    bounds = alpha.crop(strip).getbbox()
    require(bounds and 0 < bounds[0] < bounds[2] < strip[2],
            f'Left title bar is missing or not isolated: {bounds}')
    left, old_top, right, old_bottom = bounds
    top, bottom = left_bar_vertical_bounds(height, geometry)
    if (old_top, old_bottom) == (top, bottom):
        return False
    bar = image.crop(bounds).resize((right - left, bottom - top), Image.Resampling.NEAREST)
    image.paste((0, 0, 0, 0), bounds)
    image.paste(bar, (left, top))
    require(image.getchannel('A').crop(strip).getbbox() == (left, top, right, bottom),
            'Rendered left title bar does not match the required vertical bounds')
    return True


def render_matte(runtime, directory, raster, ass, output):
    width, height = raster
    (directory/'sample.ass').write_text(ass, encoding='utf-8-sig')
    runtime.command([runtime.render_environment['ffmpeg']['path'],'-nostdin','-v','error','-y','-f','lavfi','-i',
                     f'color=c=black@0.0:s={width}x{height},format=rgba',
                     '-vf','ass=sample.ass:fontsdir=fonts:alpha=1','-frames:v','1',
                     '-threads','1','-pix_fmt','rgba',output], cwd=directory)
    with Image.open(directory/output) as image:
        return visible_box(image)


def dimension(box, axis=0):
    return box[axis+2]-box[axis]


def fit_width(line, target, low, high, change, measure, label):
    """Search actual glyph widths, allowing a two-pixel rasterization tolerance."""
    # libass shaping can change abruptly at zero tracking. Sample both
    # sides before bisecting a locally bracketed visible ink width.
    def trial(value):
        candidate=change(line,value)
        return value,candidate,dimension(measure(candidate))
    samples=[trial(low+(high-low)*i/8) for i in range(9)]
    _,best,width=min(samples,key=lambda row:abs(row[2]-target))
    error=abs(width-target)
    for first,last in zip(samples,samples[1:]):
        if error<=1:
            break
        if not min(first[2],last[2])<=target<=max(first[2],last[2]):
            continue
        lo,hi=first[0],last[0]
        increasing=first[2]<=last[2]
        for _ in range(9):
            value,candidate,width=trial((lo+hi)/2)
            if abs(width-target)<error:
                best,error=candidate,abs(width-target)
            if error<=1:
                break
            if (width<target)==increasing:
                lo=value
            else:
                hi=value
    require(error<=2, f'{label}: visible width cannot reach {target}px within template spacing limits ({error}px)')
    return best


def qa_geometry(layout, kind, heading):
    """Use the same narrow-face limit in the fitter and the raster verifier."""
    rules = layout['rc19_left']
    if (kind == 'target_course' and layout.get('locale') == 'id'
            and layout.get('content_category') == 'qa' and len(heading.split()) > 1):
        # Multiword Impact venues need more tracking than short acronyms.
        # Retain the one-em gap ceiling and the one-third-frame limit.
        return dict(rules, max_width_expansion=2.0, match_date_edge=True)
    return rules


def _with_myanmar_tracking(line):
    if re.search(r'[\u1000-\u109f]', line.text) and not line.tracking_parts:
        # Keep marks, stacked consonants and syllable-final consonants together.
        parts = re.split(r'(?<!\u1039)(?=[\u1000-\u102a](?![\u1039\u103a]))', line.text)
        line = replace(line, tracking_parts=tuple(filter(None, parts)))
    return line


def fit_venue(line, natural, minimum, measure, geometry, *, ceiling=math.inf):
    '''Expand just the Q&A venue, keeping the date and label at natural tracking.'''
    line = _with_myanmar_tracking(line)
    gaps = len(line.tracking_parts or line.text) - 1
    if gaps <= 0:
        return line
    max_width = min(ceiling, math.floor(natural * geometry['max_width_expansion']))
    max_spacing = line.size * (geometry['max_character_spacing'] - 1)
    # Allow two pixels for rounding where possible. If the venue cannot
    # reach the date, retain the widest measured candidate within both caps.
    target = min(minimum if geometry.get('match_date_edge') else minimum + 2, max_width)
    low, high = 0, max_spacing
    spacing = min((target - natural) / gaps, high)
    best, best_width = line, natural
    for _ in range(16):
        candidate = replace(line, spacing=spacing)
        width = dimension(measure(candidate))
        if min(minimum, max_width) <= width <= target:
            return candidate
        if width > target:
            if width <= max_width and (best_width < minimum or width < best_width):
                best, best_width = candidate, width
            high = spacing
        else:
            if best_width < width:
                best, best_width = candidate, width
            low = spacing
            if low == high:
                break
            if high == max_spacing:
                spacing = high
                continue
        spacing = (low + high) / 2
    return best


def qa_shortfall_matches(rows, right):
    """Allow only the short first row produced by the bounded venue fit."""
    planned = rows[1][2] - rows[0][2]
    actual = right[1] - right[0]
    return planned > 0 and actual > 0 and abs(actual - planned) <= 2


def spacing_limits(layout):
    limits = layout.get('spacing_limits_em', {})
    char, word = limits.get('character', .06), limits.get('word', .12)
    require(0 <= char <= .10 and 0 <= word <= .20,
            'Flyer spacing limits must stay within 0.10 em per character and 0.20 em per space')
    return char, word


def adjusted_spacing(line, fraction, limits):
    char, word = limits
    return replace(line, spacing=line.spacing+line.size*char*fraction,
                   word_spacing=line.word_spacing+line.size*word*fraction)


def spacing_range(line, measure, limits):
    return [dimension(measure(adjusted_spacing(line, f, limits))) for f in (-1, 1)]


def fit_spacing(line, target, measure, limits, label):
    if abs(dimension(measure(line))-target) <= 2:
        return line
    return fit_width(line,target,-1,1,lambda row,f: adjusted_spacing(row,f,limits),measure,label)


def common_width(lines, measure, limits, preferred, label):
    ranges = [spacing_range(line, measure, limits) for line in lines]
    low = max(lo-2 for lo,_ in ranges)
    high = min(hi+2 for _,hi in ranges)
    require(low <= high, f'{label}: approved copy cannot share visible edges within template spacing limits')
    return min(max(preferred,low),high)


def fit_corner_badge(runtime, work, raster, reference, lines, base, event, escaped, layout):
    """Use the adopted right anchor and line gaps at the original template sizes."""
    width, height = raster
    ref_width, ref_height = reference['raster']
    rows = reference['native_row_bounds_px']
    require(len(rows)==len(lines) and len(rows) in (2,3), 'Corner badge rows differ from the template')
    right = round(max(row[2] for row in rows) * width / ref_width)
    bottom = round(rows[-1][3] * height / ref_height)
    tolerance = max(2, round(2 * width / ref_width))

    def measure(line, x=32, y=32):
        box = render_matte(runtime, work, raster, base + event(
            0, 1, Fraction(1), 'Title', line.tag(x,y)+line.content(escaped), 1), 'corner-row.png')
        require(box and 0 < box[0] < box[2] < width and 0 < box[1] < box[3] < height,
                'Corner badge row is empty or clipped')
        return box

    limits = spacing_limits(layout)
    target = common_width(lines,measure,limits,round((rows[0][2]-rows[0][0])*width/ref_width),'corner badge')
    left = right-target
    tags, boxes, adjustments = [], [], []
    for index in reversed(range(len(rows))):
        original = lines[index]
        line = fit_spacing(original,target,measure,limits,f'corner badge / {index+1}')
        box = measure(line)
        x,y = 32+right-box[2],32+bottom-box[3]
        actual = measure(line,x,y)
        require(max(abs(actual[0]-left), abs(actual[2]-right), abs(actual[3]-bottom)) <= tolerance,
                'Corner badge visible edges do not match the adopted geometry')
        tags.append(line.tag(x,y)+line.content(escaped))
        boxes.append(list(actual))
        adjustments.append(spacing_record(original,line))
        if index:
            gap = round((rows[index][1]-rows[index-1][3]) * height / ref_height)
            bottom = actual[1] - max(1, gap)
    return list(reversed(tags)), list(reversed(boxes)), list(reversed(adjustments))


def spacing_record(before, after):
    return {'text':after.text, 'font':after.face, 'size_px':round(after.size,3),
            'character_spacing_px':[round(before.spacing,3),round(after.spacing,3)],
            'word_spacing_px':[round(before.word_spacing,3),round(after.word_spacing,3)]}


def fit_block(kind, fields, width, height, measure, layout=None):
    scale = width/1920
    layout = layout or {}
    standard = layout.get('headless_rc19_layout')
    geometry = layout.get('rc19_left', {})
    fixed_myanmar = kind == 'target_course' and layout.get('locale') == 'my'
    qa_card = standard and kind in ('target_course', 'chinese_course') and layout.get('content_category') == 'qa'
    left = round((geometry['left_px'] if standard else 48)*scale)
    ceiling = width//3 - (left if standard else 0)
    limits = spacing_limits(layout)
    if standard:
        fields = {key:[replace(line,spacing=0,word_spacing=0) for line in lines]
                  for key,lines in fields.items()}
    gap = 0
    if kind=='speaker':
        names = fields['target_name']+fields['chinese_name']
        if standard:
            require(len(names)==2 and all(len(fields[key])==1 for key in ('target_name', 'chinese_name')),
                    '讲者飞标必须是目标语一行、中文一行')
        require(all(dimension(measure(line)) <= ceiling for line in names),
                'Speaker lines exceed one third of the frame at template size')
        rows = [[line] for line in names]
        distance = round((geometry['speaker_gap_px'] if standard else 12)*scale)
        target = max(dimension(measure(line)) for line in names)
    else:
        heading = fields['topic']
        require(len(heading)==1, f'{kind}: use the approved single-line short title above the metadata')
        metadata = fields['venue']+fields['date']
        arabic = standard and kind == 'target_course' and layout.get('locale') in ('ar', 'ur')
        if arabic:
            metadata = fields['date'] + fields['venue']
        widths = [dimension(measure(line)) for line in metadata]
        if standard:
            require(len(metadata)==2 and math.isclose(metadata[0].size, metadata[1].size),
                    f'{kind}: 第二行左侧文字和日期须为同字号单行')
        gap = round((geometry['metadata_min_gap_px'] if standard else
                     12 if kind=='chinese_course' else 24)*scale) if len(metadata)==2 else 0
        preferred = max(dimension(measure(heading[0])),sum(widths)+gap)
        if standard:
            original = heading[0]
            line = original
            natural = dimension(measure(line))
            if natural>ceiling and not fixed_myanmar and geometry.get('allow_overflow_topic_size_fit'):
                for _ in range(6):
                    size=max(original.size*geometry['min_topic_size_ratio'],line.size*(ceiling-1)/natural)
                    if size>=line.size:
                        break
                    line=replace(line,size=size)
                    natural=dimension(measure(line))
                    if natural<=ceiling:
                        break
            target=max(natural,sum(widths)+gap)
            require(target<=ceiling, f'{kind}: title or natural metadata exceeds approved bounds')
            # Preserve the original tracking and date position for cards that already fit.
            if qa_card and target > math.floor(natural * geometry["max_width_expansion"]):
                geometry = qa_geometry(layout, kind, original.text)
            bounded_shortfall = qa_card or (target > natural * geometry['max_width_expansion'] + 1)
            if arabic and target > natural:
                line = fit_arabic_heading(line, natural, target, measure, geometry)
                bounded_shortfall = dimension(measure(line)) < target
            elif bounded_shortfall and target > natural:
                line = fit_venue(line, natural, target, measure, geometry, ceiling=ceiling)
            elif target > natural + 1:
                require(target <= natural * geometry['max_width_expansion'] + 1,
                        f'{kind}: title exceeds permitted width expansion')
                line = _with_myanmar_tracking(line)
                line = fit_width(line, target, 0, line.size*(geometry['max_character_spacing']-1),
                                 lambda row,value: replace(row,spacing=value), measure, kind)
            # A heading stopping within 1 px tolerance must never squeeze the venue/date gap below metadata_min_gap_px.
            heading_width = dimension(measure(line))
            target = max(target, heading_width)
            lower=[(row,row) for row in metadata]
        elif len(metadata)==1:
            target = common_width(heading+metadata,measure,limits,preferred,kind)
            lower = [fit_spacing(metadata[0],target,measure,limits,f'{kind}/venue-date')]
            lower = [(metadata[0],lower[0])]
        else:
            title_low,title_high=spacing_range(heading[0],measure,limits)
            meta_min=[spacing_range(line,measure,limits)[0] for line in metadata]
            lower_bound=max(title_low-2,sum(meta_min)+gap)
            upper_bound=min(title_high+2,ceiling)
            require(lower_bound<=upper_bound,
                    f'{kind}: shorten the adopted venue/date or title to fit at template size')
            target=min(max(preferred,lower_bound),upper_bound)
            available=target-gap
            if sum(widths)>available:
                first=max(meta_min[0],available-widths[1],
                          min(widths[0],available-meta_min[1],round(available*widths[0]/sum(widths))))
                widths=[first,available-first]
            lower=[(row,fit_spacing(row,w,measure,limits,f'{kind}/venue-date'))
                   for row,w in zip(metadata,widths,strict=True)]
        if not standard:
            line = fit_spacing(heading[0],target,measure,limits,f'{kind}/topic')
        rows = [[(heading[0],line)],lower]
        distance = round((geometry['course_gap_px'] if standard else 12)*scale)
    if kind=='speaker':
        rows = [[(line,line)] for line in names]

    placements, row_boxes = [], []
    # Offset only the text block. The white bar uses its own fixed geometry.
    bottom_limit = round(geometry['max_bottom_px']*height/1080) if standard else round(.725*height)
    if standard and fixed_myanmar:
        bottom_limit += round(MYANMAR_TARGET_TEXT_DROP_1080_PX * height / 1080)
    bottom = bottom_limit
    for row in reversed(rows):
        boxes = [measure(line) for _,line in row]
        widths = [dimension(box) for box in boxes]
        require(len(row)==1 or target-sum(widths)>=gap-4, f'{kind}: venue and date are too close')
        # With identical font metrics, sharing the ASS origin aligns baselines.
        # The deepest descender sets the safe bottom for the entire row.
        shared_baseline = len(row) == 2 and (fixed_myanmar or (
            standard and kind == 'target_course'
            and layout.get('locale') in SHARED_METADATA_BASELINE
            and layout.get('content_category') in ('lecture', 'qa')))
        if shared_baseline:
            require(row[0][1].face == row[1][1].face and math.isclose(row[0][1].size, row[1][1].size),
                    '共用基线的飞标第二行须使用相同字体和字号')
            lowest = max(box[3] for box in boxes)
        for index,((original,line),box) in enumerate(zip(row,boxes,strict=True)):
            x = left if index==0 else left+target-widths[index]
            offset = 0
            if shared_baseline:
                offset = box[3] - lowest
            elif standard and kind == 'target_course' and index == 1:
                offset = round(layout.get('target_metadata_date_y_offset_px', 0) * scale)
            y = bottom + offset - dimension(box, 1)
            placements.append((original,line,x-(box[0]-32),y-(box[1]-32),[x,y,x+widths[index],bottom+offset]))
        row_boxes.append([left,min(p[4][1] for p in placements[-len(row):]),left+(target if len(row)>1 else widths[0]),max(p[4][3] for p in placements[-len(row):])])
        bottom = row_boxes[-1][1]-max(4,distance)

    row_boxes.reverse()
    if kind!='speaker' and not (standard and bounded_shortfall):
        require(abs(row_boxes[0][2] - row_boxes[1][2]) <= 1,
                f'{kind}: visible right edges do not align')
    require(max(dimension(b) for b in row_boxes)<=ceiling and row_boxes[0][1]>0,
            f'{kind}: text exceeds the available raster')
    if standard:
        require(row_boxes[0][1] >= round(geometry['min_top_px']*height/1080)
                and row_boxes[-1][3] <= bottom_limit,
                f'{kind}: left title is outside the vertical safe area')
        for original, line, _, _, box in placements:
            require(dimension(box) <= geometry['max_width_expansion']*dimension(measure(original))
                    and line.spacing <= original.size*(geometry['max_character_spacing']-1),
                    f'{kind}: title exceeds permitted character spacing or width expansion')
    bar = [left-round(16*scale),row_boxes[0][1]-round(4*scale),row_boxes[-1][3]+round(4*scale)]
    if standard:
        bar = [left - round(23 * scale), *left_bar_vertical_bounds(height, geometry)]
    return placements,row_boxes,bar


def title_size_px(template_size, height, kind, key, settings):
    size = template_size * height
    if kind != 'target_course':
        return size
    locale = settings.get('locale')
    if settings.get('content_category') == 'qa' and key in ('venue', 'date'):
        if locale in QA_TARGET_METADATA_1080_PX:
            size = QA_TARGET_METADATA_1080_PX[locale] * height / 1080
    # Scale the actual displayed size once, after per-language overrides.
    return size * 1.2 if locale == 'my' else size


def fit_course(runtime, comps, raster, fonts, font_check, font_cache, header, event, escaped, work, layout=None):
    """Return the ASS text placements and check every line on the delivery raster."""
    width,height = raster
    settings = layout or {}
    fields = {}
    used = set()
    for kind, comp in comps.items():
        fields[kind] = {}
        for index,key in enumerate(titles.KINDS[kind][2],1):
            block = titles.kind_blocks(comp)[index][2]
            style = titles.read_inputs(block)
            from fine_title_effects import read
            effects = tuple((k, tuple(v) if isinstance(v, list) else v) for k, v in read(block).items())
            fields[kind][key] = []
            for text in style['text'].splitlines():
                size = title_size_px(style['size'], height, kind, key, settings)
                _,path,face = font_check(fonts,style['font'],style['style'],size,text,font_cache)
                used.add(path)
                weight = 700 if face==style['font'] and 'bold' in style['style'].lower() else 400
                fields[kind][key].append(Line(text,face,size,(style['tracking']-1)*size,weight,effects,
                                              (titles.word_spacing(block)-1)*size))
    stage_fonts(used,work/'fonts')
    base = header(width,height,'Arial',30,30)
    bounds = {}
    def line_event(line,x,y):
        return event(0,1,Fraction(1),'Title',line.tag(x,y)+line.content(escaped),1)
    def measure(line):
        if line not in bounds:
            box = render_matte(runtime,work,raster,base+line_event(line,32,32),'measure.png')
            require(box and 0<box[0]<box[2]<width and 0<box[1]<box[3]<height,
                    f'Could not measure visible title without clipping: {line.text}')
            bounds[line] = box
        return bounds[line]

    result = {}
    for kind, slots in fields.items():
        placements,rows,bar = fit_block(kind,slots,width,height,measure,layout)
        measured = []
        for original,line,x,y,expected in placements:
            box = render_matte(runtime,work,raster,base+line_event(line,x,y),'measure.png')
            require(box and max(abs(a-b) for a,b in zip(box,expected))<=1,
                    f'{kind}: placed text differs from measured layout: {line.text}')
            measured.append({**spacing_record(original,line),'visible_px':list(box)})
        standard = layout and layout.get('headless_rc19_layout')
        if standard or kind != 'speaker':
            row_fields = [[data['visible_px'] for data, placement in zip(measured,placements,strict=True)
                           if top <= placement[4][1] and placement[4][3] <= bottom]
                          for _,top,_,bottom in rows]
            require(len(row_fields) == 2 and all(row_fields), f'{kind}: missing visible title row')
            left = [min(box[0] for box in group) for group in row_fields]
            right = [max(box[2] for box in group) for group in row_fields]
            capped = (standard and kind != 'speaker' and qa_shortfall_matches(rows, right))
            require(abs(left[0]-left[1]) <= 1 and (kind == 'speaker' or capped or abs(right[0]-right[1]) <= 1),
                    f'{kind}: 飞标实际字形未按规定对齐')
            if standard:
                require(max(right) <= width//3, f'{kind}: rendered left title exceeds safe area')
            if standard and kind != 'speaker':
                venue, date = sorted(row_fields[-1])
                gap = date[0]-venue[2]
                rule = layout['rc19_left']
                if capped or layout.get('content_category') == 'qa':
                    heading = replace(slots['topic'][0], spacing=0, word_spacing=0)
                    rule = qa_geometry(layout, kind, heading.text)
                    require(right[0] - left[0] <= rule['max_width_expansion'] * dimension(measure(heading)),
                            f'{kind}: 飞标首行实际宽度超过扩展上限，请核对审定文案「{heading.text}」')
                require(round(rule['metadata_min_gap_px']*width/1920)<=gap<=round(rule['metadata_max_gap_px']*width/1920),
                        f'{kind}: rendered venue/date gap outside the RC19 range')
        result[kind] = {'text': [line.tag(x,y)+line.content(escaped) for _,line,x,y,_ in placements],
                        'rows':rows,'fields':measured,'bar_center_and_edges':bar}
    return result,used
