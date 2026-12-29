"""Render real 1080p RGBA overlays using public sample text. No footage, accounts or remote calls."""
import argparse, hashlib, json, sys, tempfile
from pathlib import Path
from PIL import Image,ImageDraw

ROOT=Path(__file__).resolve().parents[1]
DEFAULT=Path.home()/'.codex/skills/long-video-fine-edit-headless'
def render(skill,case,dest,custom=False):
    sys.path.insert(0,str(skill.resolve()/'scripts'))
    import fine_headless as fine, fine_flying_titles as titles
    from fine_runtime import Runtime
    from fine_content_category import policy, checked_variants
    from fine_title_pack import match_pack
    job,text=case['job'],case['text']
    code,category=job['locale'],job['category']
    fields=job.get('target',{})
    pack=match_pack(code,locale=code)
    profile=fine.default_title_profile(pack,category,fields)
    profile['content_category']=category
    profile['layout']={**profile.get('layout',{}),'headless_rc19_layout':True}
    handoff={'language':pack['language'],'language_code':code}
    original=titles.templates_for(handoff,profile)
    if custom:
        checked_variants(original,profile)
    comps=titles.editable_compositions(profile,text,original)
    rules=policy()['categories'][category]
    clips=[{'frames':[j*25,(j+1)*25],'kind':k} for j,k in enumerate(rules['badge_languages'])]
    plan={'dimensions':[1920,1080],'clips':clips,'binding':{}}
    review={'text':text,'translation_source':{'fields':fields,'language':code,
        'chinese_fields':dict(job.get('chinese',{}),speaker='索达吉堪布宣讲'),
        'course':{'content':'问答' if category=='qa' else category}}}
    profiles=json.loads((skill/'assets/rc19-subtitle-styles.json').read_bytes())
    if custom and code not in profiles.get('additional_profiles',{}):
        # Only an empty test track. Never write a subtitle profile to a skill.
        review.update(subtitle_style=dict(font='Arial',style='Regular',size=32,bottom=40,line_spacing=1),
                      subtitle_style_evidence='empty synthetic preview track only')
    snapshot={'tracks':{'subtitle':[]},'settings':{'timelineFrameRate':'25'},
              'main_frames':25*len(clips),'fingerprint':'synthetic'}
    dest.mkdir(parents=True)
    out=fine.build_overlay(snapshot,handoff,{},None,profile,review,dest/'clean.ass',dest/'burned.ass',
        runtime=Runtime(dest,{}),renderer='synthetic',prepared=(plan,comps,rules,True))
    if out['flying_titles_engine']['version']!='1.1.0':
        raise ValueError('飞标引擎版本不符')
    images={}
    for k in out['role_images']:
        with Image.open(dest/(k+'-layout.png')) as im:
            if im.mode!='RGBA' or im.size!=(1920,1080):
                raise ValueError('飞标图像格式错误')
            images[k]=hashlib.sha256(im.tobytes()).hexdigest()
    return images

def sheet(rows,path):
    canvas=Image.new('RGB',(2310,150*len(rows)),(24,30,37))
    draw=ImageDraw.Draw(canvas)
    for i,(label,d) in enumerate(rows):
        y=150*i
        draw.line((0,y,2310,y),fill=(73,92,112))
        draw.text((10,y+6),label,fill=(255,209,121),font_size=16)
        for role,x in [('target_course',0),('speaker',660),('chinese_course',1320)]:
            file=d/(role+'-layout.png')
            if not file.exists(): continue
            with Image.open(file) as im:
                crop=im.crop((0,716,650,822))
                canvas.paste(crop,(x,y+25),crop)
                if role=='target_course':
                    crop=im.crop((1590,900,1920,1080))
                    crop.thumbnail((270,146))
                    canvas.paste(crop,(2025,y+2),crop)
    canvas.save(path)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--skill',type=Path,default=DEFAULT)
    p.add_argument('--out',type=Path,required=True)
    a=p.parse_args()
    out=a.out.resolve()
    out.mkdir(parents=True,exist_ok=False)
    cases=json.loads((ROOT/'tools/baseline.json').read_bytes())
    rows=[];fail=[];total=0
    for n,c in enumerate(cases):
        code,kind=c['job']['locale'],c['job']['category']
        label=code+'-'+kind
        d=out/label
        result=render(a.skill,c,d)
        if result!=c['expected']:
            fail.append(label)
        if kind=='qa': rows.append((code.upper(),d))
        total+=len(result)
        print(label,len(result),flush=True)
    sheet(rows,out/'overview.png')
    report=dict(frames=total,cases=len(cases),mismatched=fail)
    (out/'result.json').write_text(json.dumps(report,indent=2))
    print(report)
    if fail or len(cases)!=33 or total!=88:
        raise SystemExit('跨机校验未通过，请保留报告并停止制作。')
if __name__=='__main__':
    main()
