"""Compile data-only title packages, preview them locally and verify reproducible PR evidence."""
import argparse,copy,hashlib,json,shutil,sys,tempfile
from fractions import Fraction
from pathlib import Path
from PIL import Image
from template_schema import BASE,ROOT,require,validate,proof
from verify import DEFAULT,render,sheet
from font_resources import font_folder
from title_fonts import MissingFonts, register, stage

def load(p):return json.loads(p.read_bytes())
def save(p,obj):
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_bytes((json.dumps(obj,ensure_ascii=False,indent=2)+'\n').encode())
def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()

def line_images(d,work):
    import fine_body_headless as fonts, fine_overlay as overlay
    from fine_portable_titles import Raster,preflight
    from fine_runtime import Runtime
    from fine_title_headless import Line
    specs=[d['speaker'],*d['badge']]
    if 'course_badge_text' in d:
        specs.extend(dict(row,text=value) for row,value in zip(d['badge'],d['course_badge_text'],strict=True))
    kwargs={}
    if d.get('font_dependencies'):
        kwargs['title_locale']=d['locale']
    faces,receipts=fonts.prepare_render_faces(specs,{},work/'fonts',Runtime(work,{}),
                                    ' '.join(v['text'] for v in specs),'Title',**kwargs)
    require(all(x['match_kind']=='exact-sha256' for x in receipts.values()),'字体不匹配')
    raster=Raster(preflight())
    try:
        result=[]
        for n,row in enumerate(specs):
            face=faces[row['font']+'|'+row['style']][0]
            line=Line(row['text'],face,row['px'],row['spacing'],400,(),row['space'])
            tag=line.tag(60,60)
            if d['locale']=='ru' and n in (1,2,3) and row['font']=='PT Serif Caption':
                # Match the heavier first line in the reference using the shared face.
                tag=tag[:-1]+r'\3c&HFFFFFF&\bord%.2f}' % (1.05 if n==1 else .32)
            if d['locale'] in ('ja','pl') and 'ink_weight' in row:
                tag=tag[:-1]+r'\shad0\3c&HFFFFFF&\bord%.3f}'%row['ink_weight']
            ass=overlay.header(1920,1080,'Arial',30,30)+overlay.event(0,1,Fraction(1),'Title',
                     tag+line.content(overlay.escaped),1)
            file=f'row-{n}.png'
            bounds=raster.render(None,work,[1920,1080],ass,file)
            require(bounds and min(bounds)>0 and bounds[2]<1920 and bounds[3]<1080,'固定文案溢出')
            with Image.open(work/file) as im:
                result.append(im.crop(im.getbbox()))
        return result
    finally:
        raster.close()

def plates(d,work,static,base):
    def blank():return Image.new('RGBA',(1920,1080))
    def master(role):
        p=static/base['overlays'][role]['path']
        require(digest(p)==base['overlays'][role]['sha256'],'公共模板损坏')
        with Image.open(p) as im:return im.copy()
    if d['locale']=='es':
        from fine_oxford import fixed_plates
        return fixed_plates(d,work)
    if d['locale']=='ja':
        from ja_plates import plates as japanese_plates
        return japanese_plates(d,work,line_images,master,static.parent/'ja-source.json')
    if d['locale']=='pl':
        from pl_plates import polish_plate
        speaker,badge=polish_plate(d,work,line_images)
    else:
        speaker,*lines=line_images(d,work)
    require(speaker.width<=588 and speaker.height<=31,'讲者超限。请核对原字号、字距和短译。')
    left=master('speaker_target_badge')
    left.paste((0,0,0,0),(44,0,1920,773))
    left.paste((0,0,0,0),(650,0,1920,1080))
    left.alpha_composite(speaker,(50,739))
    zh=master('corner_chinese')
    def corner(rows):
        badge=blank()
        y=1067
        for im in reversed(rows):
            y-=im.height
            require(y>=920 and im.width<=312,'角标超限，请核对字号和译文')
            badge.alpha_composite(im,(1904-im.width,y))
            y-=d['gap']
        return badge
    count=len(d['badge'])
    if d['locale']!='pl':badge=corner(lines[:count])
    if d['locale']=='ar':
        from arabic_badge import justified
        badge=justified(badge,d['badge'])
    course=corner(lines[count:]) if 'course_badge_text' in d else badge
    return dict(corner_target=badge,corner_chinese=zh,course_corner_only=course,
        speaker_target_badge=Image.alpha_composite(left,badge),
        course_speaker_chinese_badge=Image.alpha_composite(left,zh))

def build(skill,d,work):
    import fine_headless, fine_flying_titles as t, fine_title_pack as packs
    import fine_title_geometry as geo, fine_title_headless as title, fine_content_category as cats
    import re
    code=d['locale']
    root=t.ASSETS
    registry=root/'community.json'
    registry_data=load(registry) if registry.exists() else {}
    require(not (root/code).exists() or code in registry_data,'目录与已有语言冲突')
    if code in registry_data:
        packs.LOCALES.pop(code,None)
    names={v.casefold() for k,n in packs.LOCALES.items() for v in (k,*n)}
    require(d['language'].casefold() not in names|{'中文','chinese','zh','id-id'} and code not in names,'名称或代号和内置模板冲突')
    registry_data[code]=dict(language=d['language'],topic_px=d['topic']['px'],metadata_px=d['metadata']['px'])
    if d.get('font_dependencies'):
        registry_data[code]['font_dependencies']=d['font_dependencies']
    save(registry,registry_data)
    # Keep the local registry pinned even during the first plate render.
    pkg=load(skill/'PACKAGE.json')
    pkg['files'][registry.relative_to(skill).as_posix()]=digest(registry)
    save(skill/'PACKAGE.json',pkg)
    packs.LOCALES[code]=(d['language'],)
    geo.SIZES[code]=(d['topic']['px'],d['metadata']['px'],1)
    title.SHARED_METADATA_BASELINE=title.SHARED_METADATA_BASELINE.union({code})
    source=root/'de'
    target=root/code
    target.mkdir(exist_ok=True)
    src=load(source/'pack.json')
    pack={k:src[k] for k in ('schema','raster','styles','layout','templates','left_block_policy')}
    pack.update(locale=code,language=d['language'],version='community-1-'+hashlib.sha256(
        json.dumps(d,ensure_ascii=False,sort_keys=True).encode()).hexdigest()[:16],
        evidence='template.json',status='offline-adapted-pending-resolve',text_direction=d['direction'])
    save(target/'template.json',d)
    originals={}
    def fields(row):
        return dict(font=row['font'],style=row['style'],size=row['px']/1350,
                    tracking=1+row['spacing']/row['px'],word_spacing=1+row['space']/row['px'])
    for kind,item in pack['templates'].items():
        raw=(source/item['path']).read_text(encoding='utf8').replace('德语',d['language'])
        if kind!='chinese_course':
            labels=t.KINDS[kind][2]
            for i,(a,b,block) in sorted(t.kind_blocks(raw).items(),reverse=True):
                if i<=len(labels):
                    key=labels[i-1]
                    if key=='chinese_name': continue
                    row=d[{'target_name':'speaker','topic':'topic'}.get(key,'metadata')]
                    changes=fields(row)
                    pack['styles'][kind][key].update(changes)
                else:
                    index=i-len(labels)-1
                    if code=='yue' and len(d['badge'])==2 and index==2:
                        # Preserve the fixed Text+ node graph with an unused third slot.
                        changes=dict(text='')
                    else:
                        row=d['badge'][index]
                        changes=dict(fields(row),text=row['text'])
                for attr,value in changes.items():
                    prop,pat=('WordSpacing',t.NUM) if attr=='word_spacing' else t.FIELDS[attr]
                    block,n=re.subn(r'(\b'+prop+r'\s*=\s*Input\s*\{\s*Value\s*=\s*)('+pat+')',
                         lambda m:m[1]+json.dumps(value,ensure_ascii=False),block)
                    if not n and attr=='word_spacing':
                        block=block.replace('Inputs = {','Inputs = { WordSpacing = Input { Value = '+str(value)+' },',1)
                    else:require(n==1,'未找到模板字段 '+attr)
                raw=raw[:a]+block+raw[b:]
        originals[kind]=raw
        file=target/item['path']
        file.write_bytes(raw.encode())
        item['sha256']=digest(file)
    save(target/'pack.json',pack)
    ph=digest(target/'pack.json')
    index=root.parent/'category-template-index.json'
    data=load(index)
    entry=copy.deepcopy(data['languages']['de'])
    entry['base_pack_sha256']=ph
    variants=cats.variants(originals,'course')
    for k,rec in entry['course'].items():
        rec['path']=rec['path'].replace('/de/','/'+code+'/')
        path=root.parent/rec['path']
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(variants[k].encode())
        rec['sha256']=digest(path)
    data['languages'][code]=entry
    save(index,data)
    static=skill/'assets/static-titles'
    idx=static/'static-overlays-index.json'
    data=load(idx)
    base=data['languages']['de']
    output=plates(d,work,static,base)
    entry=dict(language=d['language'],base_pack_sha256=ph,
       default_speaker=dict(target_name=d['speaker']['text'],chinese_name='索达吉堪布宣讲'),overlays={})
    for k,im in output.items():
        relative=base['overlays'][k]['path'].replace('de/',code+'/',1)
        file=static/relative
        file.parent.mkdir(parents=True,exist_ok=True)
        im.save(file)
        entry['overlays'][k]=dict(path=relative,sha256=digest(file),raster=[1920,1080],mode='RGBA',
            size=file.stat().st_size,bbox=im.getbbox(),source_template_sha256=digest(target/'template.json'))
    data['languages'][code]=entry
    save(idx,data)
    pkg=load(skill/'PACKAGE.json')
    for path in [registry,idx,index,*target.rglob('*'),*(static/code).rglob('*')]:
        if path.is_file():pkg['files'][path.relative_to(skill).as_posix()]=digest(path)
    save(skill/'PACKAGE.json',pkg)

def sample(d,s,cat):
    code=d['locale']
    job=dict(locale=code,category=cat)
    text={'speaker':dict(target_name=d['speaker']['text'],chinese_name='索达吉堪布宣讲')}
    if cat!='course':
        qa=cat=='qa'
        zh=dict(title='如何理解幸福的意义',venue='耶鲁大学',date='2014/11/10')
        if code=='es':
            zh=dict(title='跨文化译传藏传佛教之人生感悟',venue='英国牛津大学',date='2015/10/13')
        job.update(chinese=zh,target=dict(title=s['qa'] if qa else s['title'],venue=s['venue'],date=s['date']))
        text.update(target_course=dict(topic=s['venue'] if qa else s['title'],venue=s['qa'] if qa else s['venue'],date=s['date']),
            chinese_course=dict(topic=zh['venue'] if qa else zh['title'],venue='现场互动' if qa else zh['venue'],date=zh['date']))
    return dict(job=job,text=text)

def process(skill,p,out,write,folders=(),previous=None):
    d=validate(p)
    if not write:expected=proof(p)
    if d.get('font_dependencies'):
        import fine_portable_titles
        require(hasattr(fine_portable_titles,'locale_dependencies'),'请先安装支持独立字体的 v1.0.1 或更新版精剪')
        stage(d,skill,folders,previous)
    with tempfile.TemporaryDirectory() as tmp:
        build(skill,d,Path(tmp))
    rows=[];images={}
    for size in ('short','medium','long'):
        for cat in ('lecture','qa','course'):
            tag=size+'-'+cat
            folder=out/tag
            result=render(skill,sample(d,d['examples'][size],cat),folder,True)
            images.update({tag+'/'+k:v for k,v in result.items()})
            rows.append((tag,folder))
    sheet(rows,out/'overview.png')
    record=dict(template_sha256=digest(p),images=images)
    if write:
        save(p.with_name('proof.json'),record)
        proof(p)
    else:require(record==expected,'与提交方渲染像素不符，停止整合')
    print(d['locale'],len(images),'images OK')

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('command',choices=['fonts','preview','check','integrate'])
    ap.add_argument('template',nargs='?',type=Path)
    ap.add_argument('--skill',type=Path,default=DEFAULT)
    ap.add_argument('--out',type=Path)
    ap.add_argument('--title-fonts',action='append',type=Path,default=[],help='本机飞标原字体 ZIP 或目录，可重复')
    ap.add_argument('--previous-skill',type=Path,help=argparse.SUPPRESS)
    a=ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        # The versioned release ZIP supplies only the two OFL title families.
        bundled = ROOT / 'release-fonts'
        if bundled.is_dir() and a.command != 'fonts':
            a.title_fonts.append(bundled)
        a.title_fonts=[font_folder(p,Path(tmp)/str(i)) for i,p in enumerate(a.title_fonts)]
        execute(a)

def execute(a):
    if a.command=='fonts':
        require(a.template and a.template.name=='template.json','需要本语种 template.json')
        register(a.template,a.title_fonts)
        return
    original=a.skill.resolve()
    with tempfile.TemporaryDirectory() as tmp:
        if a.command=='integrate':
            require((original.parent.parent/'.staged-pair').is_file() and original.parent.name=='skills','只允许在安装器的临时副本中整合')
            skill=original
            from body_fonts import stage_body_fonts
            for missing in stage_body_fonts(skill,a.title_fonts,a.previous_skill):
                print('缺少补充正文字体 '+missing[:12]+'，请用 --title-fonts 提供合并包',file=sys.stderr)
            jobs=sorted((ROOT/BASE).glob('*/template.json'))
        else:
            require(a.template and a.out and not a.out.exists(),'需要模板路径与全新的 --out 目录')
            validate(a.template)
            skill=Path(tmp).resolve()/original.name
            shutil.copytree(original,skill,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
            jobs=[a.template]
        sys.path.insert(0,str(skill/'scripts'))
        status={}
        for p in jobs:
            code=p.parent.name
            try:
                process(skill,p,a.out or Path(tmp)/code,a.command=='preview',a.title_fonts,a.previous_skill)
            except MissingFonts as exc:
                if a.command!='integrate':
                    raise
                status[code]=dict(status='missing-fonts',language=load(p)['language'],reason=str(exc))
                print(str(exc),file=sys.stderr)
                continue
            status[code]=dict(status='verified',images=24)
        if a.command=='integrate':
            licenses = []
            for code in ('ur', 'bn'):
                notice = ROOT / 'release-fonts' / code / 'OFL.txt'
                if status.get(code, {}).get('status') == 'verified' and notice.is_file():
                    dest = skill / 'assets/title-fonts' / code / 'OFL.txt'
                    shutil.copyfile(notice, dest)
                    licenses.append(dest)
            save(skill/'assets/title-status.json',status)
            package=load(skill/'PACKAGE.json')
            for path in [skill/'assets/title-status.json',*licenses,*(skill/'assets/title-fonts').rglob('*.ttf'),
                         *(skill/'assets/body-fonts').glob('*')]:
                if path.is_file():
                    package['files'][path.relative_to(skill).as_posix()]=digest(path)
            save(skill/'PACKAGE.json',package)
if __name__=='__main__':main()
