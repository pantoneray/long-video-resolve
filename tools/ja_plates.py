"""Japanese card using the shared RC19 plate geometry, with Premiere run sizes."""
import json
from PIL import Image, ImageFilter

def plates(d, work, render, master, source):
    spec = json.loads(source.read_bytes())
    def row(group, n, font, style, *, part=None):
        value = spec[group]
        text, _, size, tracking = value['lines'][n]
        if part is not None:
            text = text[:2] if part == 0 else text[2:]
            size = size[part]
        size *= value['scale'] / 100
        return dict(text=text, px=size, font=font, style=style,
                    spacing=size*tracking/1000, space=0)
    design=spec['badge_layout']
    factor=design['supersample']
    def badge_run(i, text, family, style):
        run=design['runs'][i]
        return dict(text=text, font=family, style=style, px=run['px']*factor,
                    space=0, spacing=run['spacing']*factor, ink_weight=run['edge']*factor)
    jp = ('Hiragino Kaku Gothic Pro', 'W3')
    zh = ('Microsoft YaHei', 'Light')
    if (d['speaker']['text'] != spec['speaker']['lines'][0][0] or
        [r['text'] for r in d['badge']] != [r[0] for r in spec['ja']['lines']]):
        raise ValueError('日语固定飞标文字与原始参数不一致')
    rows=[row('speaker',0,*jp),row('speaker',1,*zh),
          badge_run(0,d['badge'][0]['text'][:2],'Tw Cen MT','Regular'),
          badge_run(1,d['badge'][0]['text'][2:],*jp),
          badge_run(2,d['badge'][1]['text'],*jp),badge_run(3,d['badge'][2]['text'],*jp),row('zh',0,*zh),row('zh',1,*zh)]
    first,last,ai,rest,b,c,cn1,cn2=render(dict(d,speaker=rows[0],badge=rows[1:]),work)
    def blank():return Image.new('RGBA',(1920,1080))
    # Use the actual master rail. Retain both original point sizes and tracking
    # instead of scaling the Chinese row to the width of the Japanese row.
    ref=master('speaker_target_badge')
    left=blank()
    left.paste(ref.crop((0,0,43,1080)),(0,0))
    y=ref.crop((44,0,650,773)).getbbox()[1]
    bottom=ref.crop((44,773,650,1080)).getbbox()[3]+773
    if bottom-last.height-y-first.height<5 or max(first.width,last.width)>588:
        raise ValueError('日语讲者牌过宽或两行过近')
    left.alpha_composite(first,(50,y))
    left.alpha_composite(last,(50,bottom-last.height))
    # Four runs share the same left guide. Keep the raised, lighter AI cap height.
    # Render with antialiasing at 4x, then composite the transparent layer at 1080p.
    w,h=220,96
    ink=Image.new('L',(w*factor,h*factor))
    for item,run in zip((ai,rest,b,c),design['runs'],strict=True):
        x,y=run['x4']+factor*3,run['y4']+factor*3
        if x+item.width>ink.width or y+item.height>ink.height:
            raise ValueError('日语角标超出参考边界')
        ink.paste(item.getchannel('A'),(x,y))
    ox,oy=design['origin']
    alpha=ink.resize((w,h),Image.Resampling.LANCZOS)
    text=Image.new('RGBA',(w,h),'white')
    text.putalpha(alpha)
    shadow=Image.new('RGBA',(w,h),'black')
    shadow.putalpha(alpha.filter(ImageFilter.GaussianBlur(.75)).point(lambda v:round(.65*v)))
    badge=blank()
    badge.alpha_composite(shadow,(ox-3,oy-2))
    badge.alpha_composite(text,(ox-3,oy-3))
    def corner(parts, right, y, gap):
        layer=blank()
        for item in reversed(parts):
            y-=item.height
            if y<920 or item.width>312:
                raise ValueError('日语角标超出范围')
            layer.alpha_composite(item,(right-item.width,y))
            y-=gap
        return layer
    # Align the Chinese card to the same right and bottom edges as other locales.
    x0,y0,x1,y1=master('corner_chinese').getbbox()
    cn=corner([cn1,cn2],x1,y1,round((y1-y0)*.23))
    return dict(corner_target=badge,corner_chinese=cn,course_corner_only=badge,
                speaker_target_badge=Image.alpha_composite(left,badge),
                course_speaker_chinese_badge=Image.alpha_composite(left,cn))
