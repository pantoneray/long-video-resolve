"""Install the two checked skills together. Always stage before replacing a working version."""
import argparse, hashlib, io, json, os, shutil, subprocess, sys, tarfile, time, tempfile, urllib.request
from pathlib import Path
from uuid import uuid4
from font_resources import base_kit

ROOT = Path(__file__).resolve().parents[1]
F, R = 'long-video-fine-edit-headless', 'long-video-headless'
URL = 'https://registry.npmjs.org/@ffmpeg/core/-/core-0.12.10.tgz'
TGZ = 'd00089ce82e1bdf637ddbe42e0c3d41a1ba8cf4c9e825e7fa4d0bb970e844bd4'

def engine(offline):
    for i in range(3):
        try:
            if offline:
                data = offline.read_bytes()
            else:
                with urllib.request.urlopen(URL, timeout=75) as r:
                    data = r.read(40_000_000)
            if hashlib.sha256(data).hexdigest() != TGZ:
                raise ValueError('渲染器版本不匹配')
            return data
        except Exception as exc:
            print(json.dumps(dict(stage='engine',attempt=i+1,error=str(exc))),file=sys.stderr)
            if offline or i==2:
                raise
            time.sleep(2**i)

def assemble(a, scratch):
    inputs = scratch/'source'
    for skill in (F,R):
        origin = ROOT/skill
        pkg = json.loads((origin/'PACKAGE.json').read_bytes())
        if pkg['name'] != skill:
            raise ValueError(skill)
        dest = inputs/skill
        dest.mkdir(parents=True)
        shutil.copyfile(origin/'PACKAGE.json',dest/'PACKAGE.json')
        for k,h in pkg['files'].items():
            if '/fonts/payload/' in k or k.startswith('assets/core/ffmpeg-core.'):
                continue
            if not (origin/k).resolve().is_relative_to(origin) or not (dest/k).resolve().is_relative_to(dest):
                raise ValueError(k)
            data = (origin/k).read_bytes()
            if hashlib.sha256(data).hexdigest()!=h:
                raise ValueError('文件校验失败 '+k)
            (dest/k).parent.mkdir(parents=True,exist_ok=True)
            (dest/k).write_bytes(data)
    old=a.skill_root/F/'vendor/long-video-resolve-fine-edit/assets/fonts/payload'
    kit=base_kit(json.loads((inputs/F/'PACKAGE.json').read_bytes()),a.font_resources,old,scratch)
    with tarfile.open(fileobj=io.BytesIO(engine(a.engine)), mode='r:gz') as z:
        for name in ['ffmpeg-core.js','ffmpeg-core.wasm']:
            (inputs/F/'assets/core'/name).write_bytes(z.extractfile('package/dist/umd/'+name).read())
    staged=scratch/'skills'
    staged.mkdir()
    shutil.move(inputs/R,staged/R)
    args=[sys.executable,'-B',str(inputs/F/'scripts/install.py'),'--skill-root',str(staged),'--backup-root',str(scratch/'backup')]
    args+=['--font-resources',str(kit)]
    subprocess.run(args,check=True,stdout=subprocess.DEVNULL)
    def verify(script,*options):
        cmd=[sys.executable,'-B',str(staged/F/'scripts'/script),*options]
        result=subprocess.run(cmd,capture_output=True,encoding='utf8',env=dict(os.environ,PYTHONUTF8='1'))
        if result.returncode or not json.loads(result.stdout).get('ok' if options else 'ready'):
            raise ValueError(result.stdout[-1600:]+result.stderr[-800:])
    verify('sync_vendor.py','--check')
    verify('environment_check.py')
    if list((ROOT/'flying-title-templates').glob('*/template.json')):
        (scratch/".staged-pair").touch()
        subprocess.run([sys.executable,'-B',str(ROOT/'tools/titles.py'),'integrate',
                        '--skill',str(staged/F),'--previous-skill',str(a.skill_root/F),
                        *[arg for path in a.title_fonts for arg in ('--title-fonts',str(path.resolve()))]],
                       stdout=sys.stderr,check=True)
        verify('sync_vendor.py','--check')
        verify('environment_check.py')
    return staged

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--font-resources',type=Path,help='授权基础字体 ZIP 或目录，省略时核验并复用旧版字体')
    ap.add_argument('--title-fonts',action='append',type=Path,default=[],help='额外飞标字体 ZIP 或目录，可重复')
    ap.add_argument('--engine',type=Path,help='offline core-0.12.10.tgz')
    ap.add_argument('--skill-root',type=Path,default=Path.home()/'.codex/skills')
    a=ap.parse_args()
    if sys.version_info[:2]!=(3,12):
        raise SystemExit('使用 Python 3.12')
    root=a.skill_root=a.skill_root.expanduser().resolve()
    if root.is_relative_to(ROOT) or any(ROOT.is_relative_to(root/k) for k in (F,R)):
        raise SystemExit('安装目录和源码目录必须分开')
    root.mkdir(parents=True,exist_ok=True)
    sys.path.insert(0,str(ROOT/F/'vendor/long-video-resolve-fine-edit/scripts'))
    from fine_platform import file_lock
    with file_lock(root/'.long-video-pair.lock'), tempfile.TemporaryDirectory(dir=root.parent,prefix='lvr-') as tmp:
        try:
            staged=assemble(a,Path(tmp))
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        backup=root.parent/'long-video-backups'/(time.strftime('%Y%m%d-%H%M%S')+'-'+uuid4().hex[:6])
        report=staged/F/'assets/title-status.json'
        status=json.loads(report.read_bytes()) if report.exists() else {}
        check = subprocess.run([sys.executable,'-B',str(staged/F/'scripts/environment_check.py')],
                               capture_output=True,encoding='utf8',check=True)
        subtitle_status=json.loads(check.stdout)['subtitle_languages']
        old=[]; new=[]
        try:
            for k in (F,R):
                d=root/k
                if d.is_symlink() or d.is_junction() or (d.exists() and not d.is_dir()):
                    raise ValueError('安装位置异常 '+str(d))
                if d.exists():
                    backup.mkdir(parents=True,exist_ok=True)
                    d.rename(backup/k)
                    old.append(k)
                (staged/k).rename(d)
                new.append(k)
        except BaseException:
            for k in new:
                (root/k).rename(staged/k)
            for k in old:
                (backup/k).rename(root/k)
            raise
        print(json.dumps(dict(subtitle_languages=subtitle_status,title_languages=status,installed=[str(root/k) for k in new],backup=str(backup) if old else None,
                         next='执行粗剪环境检查、精剪 smoke 和 tools/verify.py'),ensure_ascii=False))

if __name__=='__main__':
    main()
