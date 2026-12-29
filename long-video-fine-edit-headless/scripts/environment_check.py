"""Report actual headless dependencies without opening Resolve."""
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
_FONT_PAYLOAD_PREFIX = 'vendor/long-video-resolve-fine-edit/assets/fonts/payload/'
_FONT_PAYLOAD_EXTS = {'.ttf', '.ttc', '.otf'}


def _check_font_payload():
    pkg_path = _PACKAGE_ROOT / 'PACKAGE.json'
    if not pkg_path.is_file():
        return {'required': 0, 'installed': 0, 'missing': 0, 'ready': False}
    try:
        files = json.loads(pkg_path.read_text(encoding='utf-8')).get('files') or {}
    except (OSError, ValueError):
        return {'required': 0, 'installed': 0, 'missing': 0, 'ready': False}
    font_rels = [
        rel for rel in files
        if rel.startswith(_FONT_PAYLOAD_PREFIX) and PurePosixPath(rel).suffix.lower() in _FONT_PAYLOAD_EXTS
    ]
    missing = [rel for rel in font_rels if not (_PACKAGE_ROOT / rel).is_file()]
    info = {
        'required': len(font_rels),
        'installed': len(font_rels) - len(missing),
        'missing': len(missing),
        'ready': len(missing) == 0,
    }
    if missing:
        info['hint'] = (
            '当前为 Core 版（不含系统版权字体载荷），请使用独立字体包执行：'
            'python3 scripts/install.py --font-resources <解压后的字体资源目录>'
        )
    return info


def title_languages():
    """Missing supplemental fonts never invalidate the base editor."""
    from fine_portable_titles import locale_dependencies
    status = _PACKAGE_ROOT/'assets/title-status.json'
    if not status.is_file():
        return {}
    result = json.loads(status.read_bytes())
    for code,row in result.items():
        if row.get('status') == 'verified':
            try:
                locale_dependencies(code)
            except (OSError, ValueError) as exc:
                result[code] = dict(status='missing-fonts', reason=str(exc))
    return result


def subtitle_languages():
    import hashlib
    assets = _PACKAGE_ROOT/'assets'
    profiles = json.loads((assets/'rc19-subtitle-styles.json').read_bytes())
    result = {}
    for code, profile in profiles.get('additional_profiles', {}).items():
        missing = {}
        for role in ('target_font', 'chinese_font'):
            binding = profile['style'][role].get('binding')
            if not binding:
                continue
            digest = binding['sha256']
            paths = list((assets/'body-fonts').glob(digest+'.*'))
            if len(paths)!=1 or hashlib.sha256(paths[0].read_bytes()).hexdigest()!=digest:
                missing[role] = binding['postscript']+' '+digest[:12]
        result[code] = dict(status='missing-fonts', missing=missing) if missing else dict(status='fonts-ready')
    return result


def check():
    modules={name:importlib.util.find_spec(name) is not None for name in ('numpy','PIL','fontTools','scenedetect','cv2','faster_whisper','onnxruntime','zstandard')}
    binaries={}
    dylib_fallback_dirs=[]
    dylib_env_var=None
    healed=False
    try:
        from fine_runtime import media_resolution_info, media_subprocess_env, resolve_media_binary
        for name in ('ffmpeg', 'ffprobe'):
            try:
                binaries[name] = resolve_media_binary(name)
            except Exception:
                binaries[name] = shutil.which(name)
        info = media_resolution_info('ffmpeg')
        dylib_fallback_dirs = list(info.get('dylib_fallback_dirs') or [])
        dylib_env_var = info.get('dylib_env_var')
        healed = bool(info.get('healed_by_dylib_fallback'))
        run_env = media_subprocess_env(bin_path=binaries.get('ffmpeg')) if binaries.get('ffmpeg') else None
    except Exception:
        binaries={name:shutil.which(name) for name in ('ffmpeg','ffprobe')}
        run_env = None
    encoders={}
    filters={}
    if binaries.get('ffmpeg'):
        for switch,names,result in [('-encoders',('libx264','ffv1','aac'),encoders),
                                     ('-filters',('ass','silencedetect','aresample'),filters)]:
            text=subprocess.run([binaries['ffmpeg'],'-hide_banner',switch],
                capture_output=True,text=True,check=True,timeout=15,env=run_env).stdout
            result.update({name:any(len(line.split())>1 and line.split()[1]==name for line in text.splitlines())
                           for name in names})
    from fine_portable_titles import preflight
    try:
        binaries['node'] = preflight()
        titles = {'version': '1.1.0', 'ready': True}
    except (OSError, ValueError, KeyError, ImportError, subprocess.SubprocessError) as exc:
        binaries['node'] = None
        titles = {'ready': False, 'error': str(exc)}
    font_payload = _check_font_payload()
    recommended_env = {dylib_env_var: os.pathsep.join(dylib_fallback_dirs)} if (dylib_env_var and dylib_fallback_dirs) else {}
    core_ready = (all(modules.values()) and all(binaries.values()) and bool(encoders)
                  and all(encoders.values()) and all(filters.values()) and titles['ready'])
    return {'subtitle_languages':subtitle_languages(),'title_languages':title_languages(),'flying_titles':titles,'font_payload':font_payload,'python':sys.version.split()[0],
            'modules':modules,'binaries':binaries,'encoders':encoders,'filters':filters,
            'dylib_fallback_dirs':dylib_fallback_dirs,'dylib_env_var':dylib_env_var,
            'healed_by_dylib_fallback':healed,'recommended_env':recommended_env,
            'ready':core_ready,'ready_for_render':core_ready and font_payload['ready']}


if __name__=='__main__':
    result=check()
    print(json.dumps(result,ensure_ascii=False,indent=2))
    sys.exit(0 if result['ready'] else 1)
