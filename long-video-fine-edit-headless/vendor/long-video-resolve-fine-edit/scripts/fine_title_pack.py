#!/usr/bin/env python3
"""Discover and bind portable language title packs; does not write Resolve."""
from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
import re
import sys

import fine_flying_titles as f

LOCALES={'mn':('蒙语','蒙古语','Mongolian'),'my':('缅甸语','缅语','Burmese','Myanmar'),
         'de':('德语','German'),'ta':('泰米尔语','泰米尔','Tamil'),'tr':('土耳其语','Turkish'),
         'uk':('乌克兰语','Ukrainian'),'it':('意大利语','Italian'),
         'id':('印尼语','印尼','印度尼西亚语','Indonesian'),
         'he':('希伯来语','Hebrew'),'fr':('法语','French'),'mg':('马达加斯加语','马达加斯加','马尔加什语','Malagasy')}


# Public contributions only extend the template registry. Built-ins stay authoritative.
_registry=f.ASSETS/'community.json'
if _registry.is_file():
    for _code, _item in json.loads(_registry.read_bytes()).items():
        if not re.fullmatch('[a-z]{2,3}',_code) or _code in LOCALES or _code=='zh':
            raise ValueError('模板注册冲突')
        LOCALES[_code]=(_item['language'],)

def canonical_locale(value):
    f.require(isinstance(value,str) and value.strip(),'缺目标语种')
    value=value.strip().casefold()
    if value=='id-id':return 'id'
    if 'bn' in LOCALES and value in {'bn-bd','bn_bd','孟加拉语(孟加拉国)','bangla','bengali','bangla (bangladesh)','bengali (bangladesh)','孟加拉语','বাংলা'}:
        return 'bn'
    if 'ur' in LOCALES and value in {'ur-pk','ur_pk','urdu','urdu (pakistan)','乌尔都语（巴基斯坦）','乌尔都语(巴基斯坦)','اردو'}:
        return 'ur'
    for code,names in LOCALES.items():
        if value==code or value in {x.casefold() for x in names}:return code
    status = f.ASSETS.parents[3]/'assets/title-status.json'
    if status.is_file():
        for code,row in json.loads(status.read_bytes()).items():
            if row['status']=='missing-fonts' and value in (code,row['language'].casefold()):
                raise ValueError(row['reason'])
    raise ValueError('未登记的精确语种：'+value+'；不回退其它语种')


def same_language(actual, expected):
    if actual==expected:return True
    try:return canonical_locale(actual)==canonical_locale(expected)
    except ValueError:return False


def load_profile(locale, *, require_verified=True, assets=None):
    root=Path(assets or f.ASSETS).resolve()
    f.require(isinstance(locale,str) and re.fullmatch(r'[a-z]{2,3}(?:-[A-Za-z0-9]+)*',locale),
              '无效语种代码')
    directory=(root/locale).resolve()
    f.require(directory.parent==root,'语种目录越界')
    path=directory/'pack.json'
    f.require(path.is_file(),f'{locale} 缺 pack.json；不回退其它语种')
    manifest=json.loads(path.read_text(encoding='utf-8'))
    f.require(manifest.get('schema')==1 and manifest.get('locale')==locale,'语言包身份不符')
    if require_verified:
        f.require(manifest.get('status')=='resolve-tested',f'{locale} 语言包尚未通过 Resolve 测试')
    refs=manifest.get('templates',{})
    f.require(set(refs)==set(f.KINDS),'语言包须有三种模板')
    resolved={}
    for kind,entry in refs.items():
        relative=Path(entry['path'])
        f.require(not relative.is_absolute() and '..' not in relative.parts,'模板须为包内相对路径')
        template=(directory/relative).resolve()
        f.require(template.parent==directory and template.suffix=='.setting' and template.is_file(),
                  f'{kind} 模板缺失或越界')
        f.require(f.sha(template)==entry['sha256'],f'{kind} 模板哈希不符')
        resolved[kind]={'path':str(template),'sha256':entry['sha256']}
    profile={k:manifest[k] for k in ('schema','language','version','raster','text_direction','styles','evidence')}
    profile['templates']=resolved
    profile['locale_pack']={'locale':locale,'sha256':f.sha(path)}
    for key in ('layout','rtl_verified','rtl_layout_evidence'):
        if key in manifest:profile[key]=manifest[key]
    if manifest.get('layout',{}).get('fixed_chinese'):
        from fine_chinese_style import spec_sha
        profile['fixed_chinese_style_sha256']=spec_sha()
    f.validate_profile(profile,profile['language'],profile['raster'])
    f.templates_for({'language':profile['language'],'language_code':locale},profile)
    return profile


def match_pack(language, *, locale=None, assets=None):
    code=canonical_locale(language)
    f.require(locale is None or canonical_locale(locale)==code,'指定模板语种与回片不符')
    root=Path(assets or f.ASSETS)
    path=root/code/'pack.json'
    f.require(path.is_file(),f'{code} 缺对应语言包，不能使用其它语种')
    data=json.loads(path.read_text(encoding='utf-8'))
    f.require(data.get('locale')==code and canonical_locale(data.get('language'))==code,'包内语种身份冲突')
    profile=load_profile(code,require_verified=False,assets=root)
    return {'locale':code,'language':data['language'],'version':data['version'],'status':data['status'],
            'pack':str(path.resolve()),'templates':profile['templates'],
            'missing_fonts':data.get('missing_fonts',[]),
            'automatic_apply_ready':data['status']=='resolve-tested'}


def style_reference(language):
    code=canonical_locale(language)
    path=f.ASSETS.parent/'language-styles'/code/'flying-title-style-reference.json'
    f.require(path.is_file(),code+' 缺独立字体字号参考；不借用其它语言')
    data=json.loads(path.read_text(encoding='utf-8'))
    f.require(data.get('locale')==code and data.get('purpose')=='flying-title-font-size-reference','样式参考语种或用途不符')
    return data


def materialize_profile(locale, folder):
    profile=load_profile(locale)
    data=(json.dumps(profile,ensure_ascii=False,indent=2)+'\n').encode('utf-8')
    target=Path(folder)/f'profile-{locale}-{hashlib.sha256(data).hexdigest()[:16]}.json'
    f.require(not target.exists() or target.read_bytes()==data,'绑定配置内容冲突')
    if not target.exists():target.write_bytes(data)
    return target.resolve()


def check_fonts(profile, api=None):
    # Includes fixed corner text. A declared font family alone does not prove it rendered.
    from resolve_course import sdk,sdk_lock
    if api is None:
        with sdk_lock():
            fonts=sdk().Fusion().FontManager.GetFontList()
    else:
        fonts=api.Fusion().FontManager.GetFontList()
    needed=set()
    for entry in profile['templates'].values():
        for _,_,block in f.kind_blocks(Path(entry['path']).read_text(encoding='utf-8')).values():
            values=f.read_inputs(block);needed.add((values['font'],values['style']))
    missing=[{'font':font,'style':style} for font,style in sorted(needed) if style not in fonts.get(font,{})]
    return {'status':'missing-fonts' if missing else 'fonts-visible-to-resolve','missing':missing,
            'fonts':[{'font':font,'style':style,'path':fonts.get(font,{}).get(style)} for font,style in sorted(needed)],
            'glyph_and_layout_check':'See the language pack validation receipt; discovery is not render verification.'}


def main():
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('list','check','profile','match','style'))
    parser.add_argument('--locale')
    parser.add_argument('--language')
    parser.add_argument('--allow-pending',action='store_true',help='offline inspect only; does not enable apply')
    parser.add_argument('--output',type=Path)
    parser.add_argument('--fonts',action='store_true')
    args=parser.parse_args()
    if args.action=='list':
        result=[]
        for p in sorted(f.ASSETS.glob('*/pack.json')):
            data=json.loads(p.read_text(encoding='utf-8'))
            result.append({k:data.get(k) for k in ('locale','language','version','status','raster')})
    elif args.action=='style':
        f.require(args.language or args.locale,'style 需要 --language 或 --locale')
        result=style_reference(args.language or args.locale)
    elif args.action=='match':
        f.require(args.language,'match 需要 --language')
        result=match_pack(args.language,locale=args.locale)
    else:
        f.require(args.locale,'需要 --locale')
        profile=load_profile(args.locale,require_verified=not args.allow_pending)
        if args.action=='profile':
            f.require(args.output and args.output.parent.is_dir(),'--output 的父目录必须存在')
            data=(json.dumps(profile,ensure_ascii=False,indent=2)+'\n').encode('utf-8')
            f.require(not args.output.exists() or args.output.read_bytes()==data,'不覆盖另一份配置')
            args.output.write_bytes(data)
            result={'profile':str(args.output.resolve())}
        else:
            result={'status':'pack-valid','locale':args.locale,'version':profile['version']}
        if args.fonts:result['font_check']=check_fonts(profile)
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':main()
