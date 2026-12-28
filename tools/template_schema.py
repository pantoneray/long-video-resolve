"""Template-only pull requests. No code, paths, attachments or arbitrary settings."""
import hashlib,json,re,sys,subprocess,unicodedata
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
BASE='flying-title-templates'
BUILTIN=set('zh de fr it uk tr he id ta mn my mg'.split())
def require(ok,msg):
    if not ok:raise ValueError(msg)

def unique(pairs):
    require(len(pairs)==len(dict(pairs)),'JSON 重复键')
    return dict(pairs)

def read(p):
    require(not p.is_symlink() and p.is_file() and p.stat().st_size<32768,'只收 32KB 内的模板 JSON')
    return json.loads(p.read_bytes(),object_pairs_hook=unique)

def keys(d,s):
    require(type(d)==dict and set(d)==set(s.split()),'字段必须严格符合 '+s)

def text(v):
    require(isinstance(v,str) and 0<len(v)<=112 and v==v.strip()
        and all(unicodedata.category(c)[0]!='C' or c in '\u200c\u200d' for c in v)
        and not re.search(r'[{}\\<>@"$]|://|/Users/|/home/|/Volumes/|(?:ghp_|sk-|github_pat_)',v),'仅限公开、单行纯文本')

def num(x,lo,hi):
    require(type(x) in (float,int) and lo<=x<=hi,f'数值应在 {lo} 到 {hi} 之间')

def core_faces():
    path=ROOT/'long-video-fine-edit-headless/vendor/long-video-resolve-fine-edit/assets/fonts/manifest.json'
    return {(x['family'],x['style']) for x in json.loads(path.read_bytes())['faces']}

def style_rows(d):
    return [d['topic'],d['metadata'],d['speaker'],*d['badge']]

def font_dependencies(d):
    if 'font_dependencies' not in d:
        return set()
    rows=d['font_dependencies']
    require(type(rows)==list and 1<=len(rows)<=6,'每个模板只能声明实际使用的 1–6 个额外字形')
    core=core_faces()
    reserved={(f.casefold(),s.casefold()) for f,s in core|{('Noto Sans SC','Medium'),('PingFang SC','Medium')}}
    used={(r['font'],r['style']) for r in style_rows(d)}
    extra=set()
    for item in rows:
        keys(item,'family style postscript version sha256 face_index variation_values')
        for field in ('family','style','postscript'):
            value=item[field]
            text(value)
            require(re.fullmatch(r'[\w .()+-]{1,96}',value) and '..' not in value,'字体名称不可含路径或控制字符')
        require(re.fullmatch(r'[A-Za-z0-9_.+-]{1,96}',item['postscript']),'PostScript 名称无效')
        pair=item['family'],item['style']
        key=tuple(x.casefold() for x in pair)
        require(key not in reserved and pair in used,'不能覆盖基础字体、重复声明或添加未使用的字形')
        reserved.add(key)
        extra.add(pair)
        require(re.fullmatch('[a-f0-9]{64}',item['sha256']),'字体需要完整 SHA256')
        require(re.fullmatch(r'[0-9]{1,5}\.[0-9]{1,6}',item['version']),'需要字体 head 版本号')
        require(type(item['face_index']) is int and 0<=item['face_index']<1024,'字形索引无效')
        axes=item['variation_values']
        require(type(axes)==dict and len(axes)<=32,'可变字体轴无效')
        for tag,value in axes.items():
            require(re.fullmatch('[0-9]{1,10}',tag) and 0<int(tag)<2**32,'轴标识无效')
            num(value,-32768,32768)
    return extra

def validate(p):
    d=read(p)
    return validate_data(d,p.parent.name)

def validate_data(d,folder):
    keys(d,'schema locale language direction topic metadata speaker badge gap examples'+
         (' course_badge_text' if folder=='yue' and 'course_badge_text' in d else '')+
         (' font_dependencies' if 'font_dependencies' in d else ''))
    code=d['locale']
    require(d['schema']=='title-v1' and re.fullmatch('[a-z]{2,3}',code) and folder==code and code not in BUILTIN and code not in ('aux','con','nul','prn','cn','zho','chi'),'语种目录或代号无效，内置语言需维护者单独复核')
    text(d['language'])
    require(re.fullmatch(r'[\w \-·（）()]{1,38}',d['language']), '语言名称只写语种名')
    require(d['direction'] in ('ltr','rtl'),'文字方向必须填写 ltr 或 rtl')
    two_lines = code=='yue' and isinstance(d['badge'],list) and len(d['badge'])==2
    if not two_lines:
        require(isinstance(d['badge'],list) and len(d['badge'])==3,'角标必须三行，粤语也可用两行')
    if 'course_badge_text' in d:
        lines=d['course_badge_text']
        require(two_lines and isinstance(lines,list) and len(lines)==2,'粤语课程角标需对应两行')
        for line in lines:text(line)
    num(d['gap'],3,22)
    allowed=core_faces()|font_dependencies(d)
    for i,row in enumerate(style_rows(d)):
        keys(row,'font style px spacing space'+(' text' if i>=2 else ''))
        if i>=2:text(row['text'])
        require((row['font'],row['style']) in allowed,'未登记字形，请用 tools/titles.py fonts 和原字体目录生成依赖清单。')
        num(row['px'],10,65)
        num(row['spacing'],-1,12)
        num(row['space'],0,55)
        if i==1:require(row['spacing']==row['space']==0,'第二行保持自然间距')
    keys(d['examples'],'short medium long')
    for sample in d['examples'].values():
        keys(sample,'title venue date qa')
        for x in sample.values():text(x)
    for k in ('title','venue'):
        require(len({x[k] for x in d['examples'].values()})==3,'请提供不同长度的标题和地点')
    return d

def proof(p):
    d=validate(p)
    record=read(p.with_name('proof.json'))
    keys(record,'template_sha256 images')
    require(record['template_sha256']==hashlib.sha256(p.read_bytes()).hexdigest(),'请重新生成验收报告')
    names={s+'-'+category+'/'+role for s in d['examples'] for category in ('lecture','qa','course')
        for role in (['speaker','target_course'] if category=='course' else ['speaker','target_course','chinese_course'])}
    require(set(record['images'])==names and all(re.fullmatch('[a-f0-9]{64}',v) for v in record['images'].values()),'需 24 张实测图片的摘要')
    return record

def check_pr(base,head):
    # Only trusted base code runs. Inspect Git blobs without checking out a contributor's files.
    import tempfile
    def git(*args):
        return subprocess.check_output(['git',*args],timeout=40)
    require(all(re.fullmatch('[a-f0-9]{40}',v) for v in (base,head)),'SHA')
    changes=git('diff','--no-renames','--name-only','-z',base+'...'+head).decode().rstrip('\0').split('\0')
    require(len(changes)==2,'一个 PR 只交一个语种的 template.json 和 proof.json')
    m=re.fullmatch(BASE+r'/([a-z]{2,3})/(proof|template)\.json',changes[0])
    require(m,'路径越界')
    code=m[1]
    require(set(changes)=={f'{BASE}/{code}/{name}.json' for name in ('template','proof')},'请勿修改其他文件')
    with tempfile.TemporaryDirectory() as tmp:
        folder=Path(tmp)/code
        folder.mkdir()
        for path in changes:
            require(git('ls-tree',head,'--',path).startswith(b'100644 blob '),'不允许链接或可执行文件')
            require(int(git('cat-file','-s',head+':'+path))<32768,'数据过大')
            (folder/Path(path).name).write_bytes(git('show',head+':'+path))
        proof(folder/'template.json')
    print('模板范围、参数与报告格式通过。合并前仍须本机重渲染并核对 24 张图。')

if __name__=='__main__':check_pr(*sys.argv[1:])
