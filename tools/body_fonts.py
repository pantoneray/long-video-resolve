"""Resolve supplemental subtitle faces by digest from local licensed resources."""
import hashlib
import json
import shutil
from pathlib import Path

from title_fonts import candidates


def stage_body_fonts(skill, folders, previous=None):
    registry = skill / 'assets/rc19-subtitle-styles.json'
    profiles = json.loads(registry.read_bytes()).get('additional_profiles', {})
    wanted = {face['binding']['sha256'] for profile in profiles.values()
              for role in ('target_font', 'chinese_font')
              if 'binding' in (face := profile['style'][role])}
    paths = list(folders)
    if previous and (previous / 'assets/body-fonts').is_dir():
        paths.append(previous / 'assets/body-fonts')
    dest = skill / 'assets/body-fonts'
    optional = {'5c9b5c16ea7f9de3730d716581cc065e153e8f335efb3213b7f8ebc218ee0f24'}
    for source in candidates(paths):
        if not wanted and not optional:
            break
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if digest not in wanted and digest not in optional:
            continue
        dest.mkdir(parents=True, exist_ok=True)
        with source.open('rb') as stream:
            suffix = {b'ttcf': '.ttc', b'OTTO': '.otf'}.get(stream.read(4), '.ttf')
        target = dest / (digest + suffix)
        shutil.copyfile(source, target)
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise ValueError('正文字体校验失败 ' + digest[:12])
        wanted.discard(digest)
        optional.discard(digest)
    return sorted(wanted)
