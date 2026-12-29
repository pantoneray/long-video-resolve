"""Spanish Oxford B. Shape complete words with pinned fonts and the shared WASM renderer."""
from fractions import Fraction
from PIL import Image
from fine_runtime import Runtime, require

RAIL = ('Impact', 'Regular', 130, 20, '|')
TW = ('Tw Cen MT', 'Regular')
ZH = ('Microsoft YaHei', 'Light')


def canvas():
    return Image.new('RGBA', (1920,1080))


def tiles(specs, work, runtime, *, fixed=False):
    import fine_overlay as overlay
    import fine_title_headless as title
    from fine_body_headless import prepare_render_faces
    from fine_portable_titles import Raster, preflight
    req = [dict(font=f,style=s,text=t) for f,s,_,_,t in specs.values()]
    extra = {'title_locale':'es'} if fixed else {}
    refs, proof = prepare_render_faces(req, {}, work/'fonts', runtime,
        ' '.join(row['text'] for row in req), 'Title', **extra)
    require(all(x['match_kind']=='exact-sha256' for x in proof.values()), '牛津飞标字体不符')
    raster = Raster(preflight()) if fixed else None
    output = {}
    try:
        for n,(key,(font,style,size,tracking,text)) in enumerate(specs.items()):
            alias, src = refs[font+'|'+style]
            nominal = size if key in ('a','b','c','cn1','cn2') else size*.88
            line = title.Line(text,alias,nominal*overlay.ass_em_scale(src['path']),nominal*tracking/1000,400)
            ass = overlay.header(1920,1080,alias,30,30)+overlay.event(
                0,1,Fraction(1),'Title',line.tag(80,100)+line.content(overlay.escaped),1)
            name = f'oxford-{n}.png'
            (raster.render if fixed else title.render_matte)(runtime,work,[1920,1080],ass,name)
            with Image.open(work/name) as im:
                box = im.getbbox()
                require(box and min(box)>0 and box[2]<1920 and box[3]<1080, '牛津飞标裁切')
                output[key] = im.crop(box)
    finally:
        if raster:
            raster.close()
    return output, proof


def fixed_plates(template,work):
    specs = dict(rail=RAIL, speaker=('Poppins','Medium',34,-5,template['speaker']['text']),
                 teacher=(*ZH,29,0,'索达吉堪布宣讲'),cn1=(*ZH,19,0,'翻译与口型由AI生成'),
                 cn2=(*ZH,19,0,'内容及场景均为真实'))
    for k,row,tracking in zip('abc',template['badge'],(-35,72,-25),strict=True):
        specs[k]=(row['font'],row['style'],row['px'],tracking,row['text'])
    parts,_=tiles(specs,work,Runtime(work,{}),fixed=True)
    def corner(keys):
        image=canvas()
        y=1066
        for k in reversed(keys):
            im=parts[k]
            y-=im.height
            require(y>=920 and im.width<=312,'西语角标超出边界')
            image.alpha_composite(im,(1903-im.width,y))
            y-=template['gap']
        return image
    left=canvas()
    for k,x,y in [('rail',20,718),('speaker',53,732),('teacher',53,782)]:
        require(x+parts[k].width<=640 and (k!='speaker' or parts[k].height<50),'讲者牌溢出')
        left.alpha_composite(parts[k],(x,y))
    es,zh=corner('abc'),corner(['cn1','cn2'])
    return dict(corner_target=es,corner_chinese=zh,course_corner_only=es,
                speaker_target_badge=Image.alpha_composite(left,es),
                course_speaker_chinese_badge=Image.alpha_composite(left,zh))


def heading_lines(text):
    lines=text.splitlines()
    if len(lines)==1 and len(text)>38:
        # Prefer an existing break before a conjunction, otherwise balance at a space.
        spaces=[i for i,c in enumerate(text) if c==' ' and 0<i<len(text)-1]
        require(spaces,'西语标题缺可用断点')
        i=min(spaces,key=lambda j:(not (text[j:].startswith(' y ') and .35<j/len(text)<.65),abs(2*j-len(text))))
        lines=[text[:i],text[i+1:]]
    require(1<=len(lines)<=2,'西语标题最多两行')
    return lines


def course_cards(comps,roles,category,work,runtime):
    import fine_flying_titles as titles
    qa=category=='qa'
    specs={'rail':RAIL}
    cards={}
    for kind in sorted(roles):
        blocks=titles.kind_blocks(comps[kind])
        fields={key:titles.read_inputs(blocks[i][2])['text'] for i,key in enumerate(titles.KINDS[kind][2],1)}
        zh=kind=='chinese_course'
        lines=[fields['topic']] if zh or qa else heading_lines(fields['topic'])
        card={}
        for i,t in enumerate(lines):
            card[str(i)]=('Microsoft YaHei','Regular',35,92 if qa else 27,t) if zh else (
                'Impact','Regular',40 if qa else 32,72 if qa else (17,6)[i],t)
        card['venue']=(*ZH,20,200 if qa else 92,fields['venue']) if zh else (
            *TW,32 if qa else 30,-75 if qa else 4,fields['venue'])
        card['date']=(*ZH,15,-5,fields['date']) if zh else (
            *TW,17 if qa else 30,-100 if qa else -30,fields['date'])
        specs.update({kind+k:v for k,v in card.items()})
        cards[kind]=card
    parts,proof=tiles(specs,work,runtime)
    fitted,images={},{}
    for kind,card in cards.items():
        image=canvas()
        image.alpha_composite(parts['rail'],(20,718))
        fields=[]
        def place(k,x,y):
            im=parts[kind+k]
            b=[x,y,x+im.width,y+im.height]
            require(b[2]<=640 and b[3]<=825,'牛津飞标超宽，请核对审定短稿')
            for f in fields:
                a=f['visible_px']
                require(x>=a[2] or y>=a[3] or b[2]<=a[0] or b[3]<=a[1],'牛津飞标行间重叠')
            image.alpha_composite(im,(x,y))
            fields.append(dict(text=card[k][-1],visible_px=b))
            return b
        top=[k for k in card if k.isdigit()]
        rows=[place(k,53,724+i*31 if len(top)>1 else 733) for i,k in enumerate(top)]
        venue=place('venue',53,812-parts[kind+'venue'].height)
        date=parts[kind+'date']
        edge=max(max(r[2] for r in rows),venue[2]+20+date.width)
        dt=place('date',edge-date.width,(812 if kind=='target_course' and not qa else 808)-date.height)
        rows.append([53,min(venue[1],dt[1]),edge,max(venue[3],dt[3])])
        fitted[kind]=dict(text=[],rows=rows,fields=fields,bar_px=[20,718,34,825])
        images[kind]=image
    return fitted,images,proof
