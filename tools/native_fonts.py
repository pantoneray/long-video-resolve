"""Extract the pinned native font files without installing them."""
import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from font_resources import font_folder

ROOT = Path(__file__).resolve().parents[1]/'long-video-fine-edit-headless'


def extract(kit, destination):
    key = 'assets/resolve-native-fonts.json'
    spec = (ROOT/key).read_bytes()
    manifest = json.loads((ROOT/'PACKAGE.json').read_bytes())
    if hashlib.sha256(spec).hexdigest() != manifest['files'][key]:
        raise ValueError('原生字体清单不符')
    pins = json.loads(spec)['faces']
    with TemporaryDirectory() as temp:
        source = font_folder(kit, Path(temp)/'fonts', set(pins.values()))
        files = {}
        for p in source.rglob('*'):
            if (p.is_symlink() or not p.is_file() or p.stat().st_size>128*1024**2
                    or not p.resolve().is_relative_to(source.resolve())):
                continue
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            if digest in pins.values():
                files[digest]=p
        absent = [k for k,v in pins.items() if v not in files]
        if absent:
            raise ValueError('缺少核定文件 ' + ', '.join(absent))
        destination.mkdir(parents=True,exist_ok=False)
        for digest,p in files.items():
            data=p.read_bytes()
            if hashlib.sha256(data).hexdigest()!=digest:
                raise ValueError('字体文件在核对时发生变化')
            suffix={b'ttcf':'.ttc',b'OTTO':'.otf'}.get(data[:4],'.ttf')
            label=next(k for k,v in pins.items() if v==digest).replace('|','-')
            (destination/(label+'-'+digest[:10]+suffix)).write_bytes(data)
    return {'files':len(files),'faces':len(pins),'output':str(destination)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kit',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    args = parser.parse_args()
    print(json.dumps(extract(args.kit,args.out),ensure_ascii=False))
