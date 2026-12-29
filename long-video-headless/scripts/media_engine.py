"""Frame-mapped FFmpeg previews and common H.265 bottom plates."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from fractions import Fraction
from frame_rates import ntsc_mov_timescale_args, cfr_copy_grid_args
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import re
import subprocess
import sys
import threading

import numpy as np

from course_plan import load, require, safe_link_or_copy, safe_replace, sha, merge_ranges
from course_workflow import write
from delivery_plan import authorized, bottom_plate, context, mov_plan_path, record, segment_receipt
from ffmpeg_env import (
    ffmpeg_bin as _env_ffmpeg_bin,
    ffprobe_bin as _env_ffprobe_bin,
    filter_complex_script_flag as _env_filter_complex_script_flag,
    has_encoder as _env_has_encoder,
    probe_media as _env_probe_media,
    record_hw_fallback,
    run_ffmpeg as _env_run_ffmpeg,
)
from resolve_revision import read_live
from scene_detection import identity


_FILTER_SCRIPT_FLAG_CACHE = None
_FILTER_SCRIPT_FLAG_LOCK = threading.Lock()


def _ffmpeg_bin() -> str:
    return _env_ffmpeg_bin()


def _ffprobe_bin() -> str:
    return _env_ffprobe_bin()


def filter_complex_script_flag() -> str:
    """Return '-/filter_complex' on FFmpeg 9+ (where -filter_complex_script was removed), else '-filter_complex_script'."""
    global _FILTER_SCRIPT_FLAG_CACHE
    with _FILTER_SCRIPT_FLAG_LOCK:
        if _FILTER_SCRIPT_FLAG_CACHE is not None:
            return _FILTER_SCRIPT_FLAG_CACHE
        flag = '-filter_complex_script'
        exe = _ffmpeg_bin()
        try:
            first = subprocess.check_output([exe, '-version'], text=True, stderr=subprocess.DEVNULL, timeout=10).splitlines()[0]
            m = re.search(r'ffmpeg version\s+n?(\d+)\.', first)
            if m and int(m.group(1)) >= 9:
                flag = '-/filter_complex'
            else:
                help_out = subprocess.check_output([exe, '-hide_banner', '-h'], text=True, stderr=subprocess.STDOUT, timeout=10)
                if '-filter_complex_script' not in help_out and '/filter_complex' in help_out:
                    flag = '-/filter_complex'
        except (subprocess.SubprocessError, OSError, IndexError):
            pass
        _FILTER_SCRIPT_FLAG_CACHE = flag
        return flag


def ffmpeg(args, **kw):
    timeout = kw.pop('timeout', 600)
    return _env_run_ffmpeg(args, timeout=timeout, **kw)


def probe(path, *, timeout=60):
    return _env_probe_media(path, timeout=timeout)


def _exact_frame_select(spans, rate, v_stream):
    """Exact integer PTS frame selection on -copyts CFR streams; falls back to timestamp rounding if non-integral."""
    v_start = _stream_start(v_stream)
    v_tb = Fraction(v_stream['time_base'])
    stride_q = Fraction(1, 1) / (rate * v_tb)
    raw_pts = v_stream.get('start_pts')
    if stride_q.denominator == 1 and raw_pts not in (None, '', 'N/A'):
        pts_start = int(raw_pts)
        pts_stride = int(stride_q)
        return '+'.join(
            f'between(pts,{pts_start + a * pts_stride},{pts_start + (b - 1) * pts_stride})'
            for a, b in spans
        )
    return '+'.join(
        f'between(floor((t-({float(v_start):.9f}))*{float(rate):.9f}+0.5),{a},{b - 1})'
        for a, b in spans
    )


def spans_for(snapshot,start,end):
    require(0<=start<end<=snapshot['end'],'Media range outside timeline')
    rows=[];cursor=start
    for r in snapshot['tracks']['video']:
        a,b=max(start,r['start']),min(end,r['end'])
        if a>=b:continue
        require(a==cursor,'Output video has a gap')
        src=r['src']+a-r['start'];rows.append((src,src+b-a));cursor=b
    require(cursor==end,'Incomplete media map')
    return merge_ranges(rows)


def samples(frame,rate,sample_rate):
    return round(Fraction(frame*sample_rate,rate))


def _source_streams(info,*,allow_missing_audio=False,allow_missing_video=False):
    """Select actual picture and one deterministic audio stream, never a cover image."""
    def pick(kind,required=True):
        rows=[s for s in info['streams'] if s.get('codec_type')==kind
              and not (s.get('disposition') or {}).get('attached_pic')]
        if not rows:
            require(not required,f'Missing {kind} stream')
            return {}
        defaults=[s for s in rows if (s.get('disposition') or {}).get('default')]
        return (defaults or rows)[0]
    return pick('video',not allow_missing_video),pick('audio',not allow_missing_audio)


def _stream_ref(input_index,stream,kind):
    index=stream.get('index')
    return f'{input_index}:{index}' if index is not None else f'{input_index}:{kind}:0'


@lru_cache(maxsize=64)
def _cached_stream_refs(path,size,mtime_ns):
    video,audio=_source_streams(probe(path),allow_missing_audio=True,allow_missing_video=True)
    return _stream_ref(0,video,'v'),_stream_ref(0,audio,'a')


def _media_stream_refs(path):
    p=Path(path)
    if not p.is_file():
        video,audio=_source_streams(probe(path),allow_missing_audio=True,allow_missing_video=True)
        return _stream_ref(0,video,'v'),_stream_ref(0,audio,'a')
    st=p.stat()
    return _cached_stream_refs(str(p.resolve()),st.st_size,st.st_mtime_ns)


def _bounded_input(source,absolute_start,absolute_end,info,*,decode_args=()):
    """FFmpeg input -ss is relative to format.start_time; selected PTS remain global."""
    video,audio=_source_streams(info)
    raw=(info.get('format') or {}).get('start_time')
    origin=Fraction(raw) if raw not in (None,'','N/A') else min(_stream_start(video),_stream_start(audio))
    seek=max(Fraction(0),absolute_start-origin)
    duration=absolute_end-(origin+seek)
    require(duration>0,'Invalid bounded input duration')
    args=list(decode_args)
    if '-threads' not in args:args+=['-threads','2']
    if seek>0:args+=['-ss',f'{float(seek):.9f}']
    return [*args,'-t',f'{float(duration):.9f}','-i',source]


def _bounded_inputs_graph(source,spans,rate,info,*,preview=False,decode_args=()):
    """Bound input work while retaining source PTS and exact per-span sample counts."""
    video,audio=_source_streams(info)
    sr=int(audio['sample_rate']);require(audio['channels']==2,'Original stereo required')
    require(spans and all(0<=a<b for a,b in spans),'Invalid source spans')
    require(all(a>=spans[i-1][1] for i,(a,b) in enumerate(spans) if i),'Source spans must be ordered')
    groups=[]
    for a,b in spans:
        if groups and a-groups[-1][-1][1]<=int(rate*5):groups[-1].append((a,b))
        else:groups.append([(a,b)])
    # A heavily cut timeline still gets bounded origin/end without opening hundreds of decoders.
    if len(groups)>8:groups=[list(spans)]
    vs,aus=_stream_start(video),_stream_start(audio);atb=Fraction(audio['time_base'])
    inputs=[];graph=[];vp=[];ap=[]
    for i,group in enumerate(groups):
        first=min(vs,aus)+Fraction(group[0][0],rate)-2
        last=max(vs,aus)+Fraction(group[-1][1],rate)+2
        inputs+=_bounded_input(source,first,last,info,decode_args=decode_args)
        vref=_stream_ref(i,video,'v');aref=_stream_ref(i,audio,'a')
        graph.append(f"[{vref}]select='{_exact_frame_select(group,rate,video)}',setpts=N/({rate}*TB)[vg{i}]")
        vp.append(f'[vg{i}]')
        if len(group)>1:
            graph.append(f'[{aref}]asplit={len(group)}'+''.join(f'[ag{i}_{j}]' for j in range(len(group))))
        for j,(a,b) in enumerate(group):
            s0,s1=samples(a,rate,sr),samples(b,rate,sr)
            pts0=round((aus+Fraction(s0,sr))/atb)
            pts1=round((aus+Fraction(s1,sr))/atb)+max(1,round(Fraction(1,sr)/atb))
            ain=f'[ag{i}_{j}]' if len(group)>1 else f'[{aref}]'
            label=f'ac{i}_{j}'
            graph.append(f'{ain}atrim=start_pts={pts0}:end_pts={pts1},asetpts=PTS-STARTPTS,'
                         f'atrim=end_sample={s1-s0},asetpts=N/SR/TB[{label}]')
            ap.append(f'[{label}]')
    graph.append(''.join(vp)+(f'concat=n={len(vp)}:v=1:a=0,' if len(vp)>1 else '')
                 +f'setpts=N/({rate}*TB)'+(',scale=-2:540' if preview else '')+'[v]')
    graph.append(''.join(ap)+(f'concat=n={len(ap)}:v=0:a=1,' if len(ap)>1 else '')+'asetpts=N/SR/TB[a]')
    return inputs,graph,len(groups)


@lru_cache(maxsize=64)
def _probe_vt_decode(path,size,mtime_ns,video_ref):
    try:
        ffmpeg(['-hwaccel','videotoolbox','-i',path,'-map',video_ref,'-frames:v','5',
                '-an','-sn','-f','null','-'],capture_output=True,timeout=30)
        return True
    except (subprocess.SubprocessError,OSError) as exc:
        record_hw_fallback('vt_decode_probe',f'{type(exc).__name__}: {exc}')
        return False


def _decode_options(source,info):
    video,_=_source_streams(info)
    if (sys.platform!='darwin' or os.environ.get('LV_DISABLE_HW_DECODE')=='1'
            or video.get('codec_name') not in ('h264','hevc')
            or video.get('pix_fmt') not in ('yuv420p','yuv420p10le','nv12','p010le')):
        return []
    st=Path(source).stat()
    if _probe_vt_decode(str(source),st.st_size,st.st_mtime_ns,_stream_ref(0,video,'v')):
        return ['-hwaccel','videotoolbox']
    return []


def encode(source,spans,rate,dest,*,caption=None,preview=False,hardware_preview=False,encoder='auto'):
    """Seek only required source intervals, retaining exact source frame/sample mapping."""
    rate=Fraction(rate);info=probe(source)
    decode_args=_decode_options(source,info)
    inputs,graph,input_count=_bounded_inputs_graph(source,spans,rate,info,preview=preview,decode_args=decode_args)
    # Store filter graph in a file to avoid Windows command line length limits.
    with TemporaryDirectory(dir=Path(dest).parent) as tmp:
        script=Path(tmp)/'graph.txt';script.write_text(';'.join(graph),encoding='utf-8')
        args=['-copyts',*inputs];args+=['-i',caption] if caption else []
        args+=['-filter_complex_threads','2',filter_complex_script_flag(),script,'-map','[v]','-map','[a]','-map_metadata','-1','-map_chapters','-1',
               '-r',str(rate),*ntsc_mov_timescale_args(rate),'-fps_mode','cfr','-c:a','aac','-b:a','128k' if preview else '150k','-ac','2']
        if caption:args+=['-map',f'{input_count}:s:0','-c:s','mov_text','-metadata:s:s:0','language=zho','-disposition:s:0','default']
        def invoke(tail,**kw):
            nonlocal args,decode_args
            try:return ffmpeg([*args,*tail],**kw)
            except (subprocess.SubprocessError,OSError) as exc:
                if not decode_args:raise
                record_hw_fallback('vt_decode_encode',f'{type(exc).__name__}: {exc}')
                # Retry software decode with the same bounded PTS/sample contract.
                args=[x for i,x in enumerate(args) if x!='-hwaccel' and not (i and args[i-1]=='-hwaccel')]
                decode_args=[];Path(dest).unlink(missing_ok=True)
                return ffmpeg([*args,*tail],**kw)
        if preview:
            if hardware_preview and sys.platform=='darwin' and os.environ.get('LV_DISABLE_HW_PREVIEW')!='1':
                args+=['-c:v','h264_videotoolbox','-bf','0','-b:v','2000k','-pix_fmt','yuv420p']
            else:
                args+=['-c:v','libx264','-threads:v','3','-preset','ultrafast','-crf','27','-pix_fmt','yuv420p']
            invoke(['-movflags','+faststart',dest],timeout=7200)
            return 'h264_videotoolbox' if (hardware_preview and sys.platform=='darwin' and os.environ.get('LV_DISABLE_HW_PREVIEW')!='1') else 'libx264'
        else:
            import headless_shared_base as hsb
            chosen_encoder=hsb.resolve_hevc_encoder(encoder)
            def _run_libx265():
                params=['-c:v','libx265','-preset','fast','-profile:v','main','-pix_fmt','yuv420p','-b:v','10240k','-tag:v','hvc1']
                invoke([*params,'-x265-params','pass=1:stats=x265.stats:pools=4','-f','null','-'],timeout=14400,cwd=tmp)
                invoke([*params,'-x265-params','pass=2:stats=x265.stats:pools=4','-movflags','+faststart',dest],timeout=14400,cwd=tmp)
            if chosen_encoder in ('hevc_videotoolbox','hevc_nvenc'):
                hw_args=(['-c:v','hevc_videotoolbox','-allow_sw','0','-profile:v','main']
                         if chosen_encoder=='hevc_videotoolbox'
                         else ['-c:v','hevc_nvenc','-preset','p5','-profile:v','main'])
                try:
                    invoke([*hw_args,'-pix_fmt','yuv420p','-b:v','10240k','-tag:v','hvc1','-movflags','+faststart',dest],timeout=14400,cwd=tmp)
                    return chosen_encoder
                except (subprocess.SubprocessError,OSError) as exc:
                    if (encoder or 'auto').strip().lower()!='auto':
                        raise
                    record_hw_fallback(f'hevc_original_base:{chosen_encoder}',f'{type(exc).__name__}: {exc}')
                    Path(dest).unlink(missing_ok=True)
                    _run_libx265()
                    return 'libx265'
            _run_libx265()
            return 'libx265'


def image_at(path,frame,rate):
    seek=f'{float(Fraction(frame,rate)):.9f}'
    video_ref,_=_media_stream_refs(path)
    if sys.platform=='darwin' and os.environ.get('LV_DISABLE_HW_DECODE')!='1' and frame>=500:
        try:
            data=ffmpeg(['-hwaccel','videotoolbox','-ss',seek,'-i',path,'-map',video_ref,'-frames:v','1',
                         '-vf','scale=160:90,format=gray','-f','rawvideo','pipe:1'],capture_output=True,timeout=60).stdout
            if len(data)==14400:
                return np.frombuffer(data,dtype=np.uint8).astype(np.int16)
            record_hw_fallback('vt_decode_image_at',f'short read {len(data)}/14400 at frame {frame}')
        except (subprocess.SubprocessError,OSError) as exc:
            record_hw_fallback('vt_decode_image_at',f'{type(exc).__name__}: {exc}')
    data=ffmpeg(['-ss',seek,'-i',path,'-map',video_ref,'-frames:v','1',
                 '-vf','scale=160:90,format=gray','-threads:v','1','-f','rawvideo','pipe:1'],capture_output=True,timeout=60).stdout
    require(len(data)==14400,'Decoded boundary image missing')
    return np.frombuffer(data,dtype=np.uint8).astype(np.int16)


def audio_at(path,frame,duration,rate):
    _,audio_ref=_media_stream_refs(path)
    data=ffmpeg(['-ss',f'{float(Fraction(frame,rate)):.9f}','-i',path,'-map',audio_ref,'-t',f'{float(Fraction(duration,rate)):.9f}',
                 '-c:a','pcm_f32le','-f','f32le','pipe:1'],capture_output=True,timeout=60).stdout
    return np.frombuffer(data,dtype='<f4').reshape(-1,2)


def _decode_full_pcm(path):
    _,audio_ref=_media_stream_refs(path)
    data=ffmpeg(['-i',path,'-map',audio_ref,'-c:a','pcm_f32le','-f','f32le','pipe:1'],capture_output=True,timeout=600).stdout
    return np.frombuffer(data,dtype='<f4').reshape(-1,2)


def _verify_caption(dest,caption):
    from subtitles import parse
    actual=ffmpeg(['-i',dest,'-map','0:s:0','-f','srt','pipe:1'],capture_output=True,timeout=120).stdout
    # mov_text strips trailing ASCII whitespace; comparison only, source bytes never change.
    sig=lambda b:[(c.start,c.end,tuple(line.rstrip(' \t') for line in c.lines)) for c in parse(b).cues]
    require(sig(actual)==sig(Path(caption).read_bytes()),'Embedded subtitle differs')


def _caption_preflight(caption,directory):
    target=Path(directory)/'caption-preflight.mp4'
    ffmpeg(['-i',caption,'-map','0:s:0','-c:s','mov_text',target],timeout=120)
    _verify_caption(target,caption)


def verify(source,dest,spans,rate,*,caption=None):
    rate=Fraction(rate);info=probe(dest);v,a=_source_streams(info)
    frames=sum(b-a for a,b in spans);sample_rate=int(a['sample_rate'])
    require(int(v['nb_frames'])==frames and Fraction(v['avg_frame_rate'])==rate and Fraction(v['start_time'])==0,
            'Output frame count, origin or rate differs')
    require(Fraction(v['duration_ts'])*Fraction(v['time_base'])==Fraction(frames,rate) and a['channels']==2
            and abs(Fraction(a['duration_ts'])*Fraction(a['time_base'])-Fraction(frames,rate))<=1/rate,
            'Output A/V duration differs')
    s=[s for s in info['streams'] if s['codec_type']=='subtitle'];require(len(s)==bool(caption),'Subtitle track mismatch')
    if caption:
        _verify_caption(dest,caption)
    tasks=[];cursor=0
    for a,b in spans:
        n=b-a;tasks.append((a,b,cursor,n));cursor+=n
    # Lazy full-PCM fallback cache for FFmpeg 9 AAC fast-seek (-ss/-t) short-window priming drift.
    pcm_cache={};pcm_lock=threading.Lock()
    def _audio_exact(path,frame,duration):
        key=str(path)
        with pcm_lock:
            buf=pcm_cache.get(key)
            if buf is None:
                buf=_decode_full_pcm(path)
                pcm_cache[key]=buf
        s0=samples(frame,rate,sample_rate);s1=samples(frame+duration,rate,sample_rate)
        return buf[s0:s1]
    def _check_span(item):
        a,b,cur,n=item;pic=[];aud=[]
        for delta in sorted({0,n-1}):
            pic.append(float(np.abs(image_at(source,a+delta,rate)-image_at(dest,cur+delta,rate)).mean()))
        window=min(n,max(1,int(rate/5)))
        for delta in sorted({0,n-window}):
            first=audio_at(source,a+delta,window,rate);second=audio_at(dest,cur+delta,window,rate)
            if abs(len(first)-len(second))>1 or min(len(first),len(second))==0:
                first=_audio_exact(source,a+delta,window);second=_audio_exact(dest,cur+delta,window)
            require(abs(len(first)-len(second))<=1 and min(len(first),len(second))>0,'Decoded boundary audio length differs')
            length=min(len(first),len(second));first,second=first[:length],second[:length]
            error=np.sqrt(np.mean((first-second)**2,axis=0))/np.maximum(np.sqrt(np.mean(first**2,axis=0)),.01)
            aud.extend(error.tolist())
        return pic,aud
    picture=[];audio=[]
    if len(tasks)>1:
        with ThreadPoolExecutor(max_workers=min(3,len(tasks))) as pool:
            for pic,aud in pool.map(_check_span,tasks):
                picture.extend(pic);audio.extend(aud)
    else:
        for item in tasks:
            pic,aud=_check_span(item);picture.extend(pic);audio.extend(aud)
    require(max(picture)<8 and max(audio)<.55,'Decoded picture or audio mismatch at a cut')
    return {'frames':frames,'boundary_frames':len(picture),'audio_windows':len(audio)//2,
            'max_luma_error':max(picture),'max_audio_relative_rms':max(audio),'sha256':sha(dest)}


def _has_aac_at():
    return _env_has_encoder('aac_at')


def _preview_spans(spans,rate,max_part_seconds=90):
    max_f=max(1,int(Fraction(rate)*max_part_seconds));parts=[]
    for a,b in spans:
        while a<b:
            end=min(b,a+max_f);parts.append((a,end));a=end
    return parts


def _encode_preview_parallel(source,spans,rate,dest,*,caption=None,max_part_seconds=90,workers=3):
    """Parallel per-span VideoToolbox preview skipping deleted ranges; verified by full verify()."""
    rate=Fraction(rate);info=probe(source)
    v_stream,a_stream=_source_streams(info)
    sr=int(a_stream['sample_rate']);require(a_stream['channels']==2,'Original stereo required')
    v_start=_stream_start(v_stream);a_start=_stream_start(a_stream);a_tb=Fraction(a_stream['time_base'])
    sub_spans=_preview_spans(spans,rate,max_part_seconds)
    require(sub_spans,'Empty preview spans')
    use_vt_dec=bool(_decode_options(source,info))
    with TemporaryDirectory(dir=Path(dest).parent) as tmp:
        def _enc_part(item):
            idx,(a,b)=item;out=Path(tmp)/f'p{idx:04d}.mov'
            seek_s=min(v_start,a_start)+Fraction(a,rate)-2
            end_s=max(v_start,a_start)+Fraction(b,rate)+1
            s0,s1=samples(a,rate,sr),samples(b,rate,sr)
            t0_a=a_start+Fraction(s0,sr);t1_a=a_start+Fraction(s1,sr)
            pts0=round(t0_a/a_tb);pts1=round(t1_a/a_tb)+max(1,round(Fraction(1,sr)/a_tb))
            sel=_exact_frame_select([(a,b)],rate,v_stream)
            vf=(f"[{_stream_ref(0,v_stream,'v')}]select='{sel}',setpts=N/({rate}*TB),scale=-2:540[v];"
                f"[{_stream_ref(0,a_stream,'a')}]atrim=start_pts={pts0}:end_pts={pts1},asetpts=PTS-STARTPTS,"
                f"atrim=start_sample=0:end_sample={s1-s0},asetpts=PTS-STARTPTS[a]")
            tail=_bounded_input(source,seek_s,end_s,info)
            tail+=['-filter_complex',vf,'-map','[v]','-map','[a]','-map_metadata','-1','-map_chapters','-1',
                   '-r',str(rate),*ntsc_mov_timescale_args(rate),'-fps_mode','cfr','-c:v','h264_videotoolbox','-bf','0','-b:v','2000k','-pix_fmt','yuv420p',
                   '-c:a','pcm_s16le','-ac','2',out]
            if use_vt_dec:
                try:
                    ffmpeg(['-copyts','-hwaccel','videotoolbox',*tail],timeout=600)
                    _verify_preview_part(out,b-a,rate)
                    return out
                except (subprocess.SubprocessError,OSError) as exc:
                    record_hw_fallback('vt_decode_preview_part',f'{type(exc).__name__}: {exc}')
                    out.unlink(missing_ok=True)
            ffmpeg(['-copyts','-threads','2',*tail],timeout=600)
            _verify_preview_part(out,b-a,rate)
            return out
        n_workers=min(max(1,workers),len(sub_spans))
        if n_workers>1:
            with ThreadPoolExecutor(max_workers=n_workers) as pool:
                parts=list(pool.map(_enc_part,enumerate(sub_spans)))
        else:
            parts=[_enc_part(item) for item in enumerate(sub_spans)]
        lst=Path(tmp)/'concat.txt'
        lst.write_text('\n'.join(f"file '{str(p).replace(chr(39), chr(39)+chr(92)+chr(39)+chr(39))}'" for p in parts)+'\n',encoding='utf-8')
        audio_enc='aac_at' if _has_aac_at() else 'aac'
        mux=['-f','concat','-safe','0','-i',lst]
        if caption:mux+=['-i',caption]
        mux+=['-map','0:v:0','-map','0:a:0','-map_metadata','-1','-map_chapters','-1',
              '-c:v','copy',*cfr_copy_grid_args(rate),*ntsc_mov_timescale_args(rate),
              '-af','asetpts=N/SR/TB','-c:a',audio_enc,'-b:a','128k','-ac','2']
        if caption:mux+=['-map','1:s:0','-c:s','mov_text','-metadata:s:s:0','language=zho','-disposition:s:0','default']
        ffmpeg([*mux,'-movflags','+faststart',dest],timeout=3600)


def _verify_preview_part(path,frames,rate):
    video,audio=_source_streams(probe(path))
    require(int(video.get('nb_frames',-1))==frames and Fraction(video['avg_frame_rate'])==rate
            and Fraction(video['start_time'])==0
            and Fraction(video['duration_ts'])*Fraction(video['time_base'])==Fraction(frames,rate),
            'Preview part frame count, origin or rate differs')
    require(audio['channels']==2,'Original stereo required')


def _capture_resolve_review(project_name,timeline_name):
    """Read the named, already-open native timeline; never import, save or modify it."""
    from headless_timeline import _load_resolve_app
    from resolve_course import sdk_lock
    from resolve_revision import collect
    with sdk_lock():
        app=_load_resolve_app();require(app is not None,'Resolve is unavailable for review readback')
        project=app.GetProjectManager().GetCurrentProject()
        require(project and project.GetName()==project_name,'Open the reviewed Resolve project first')
        timelines=[project.GetTimelineByIndex(i) for i in range(1,int(project.GetTimelineCount())+1)]
        matches=[t for t in timelines if t and t.GetName()==timeline_name]
        require(len(matches)==1,'Reviewed Resolve timeline is missing or ambiguous')
        return collect(project,matches[0])


def _verify_resolve_review(snapshot,native):
    """Bind native review to the same source ranges, stereo mapping and caption text."""
    from frame_rates import resolve_rate
    from resolve_revision import fingerprint
    require(native.get('provenance')=='resolve-sdk-live' and native['fingerprint']==fingerprint(native),
            'Resolve review must be a current SDK snapshot')
    require(native['end']-native['start']==snapshot['end']-snapshot['start'],'Resolve review duration differs')
    for field in ('timelineFrameRate','timelineResolutionWidth','timelineResolutionHeight'):
        got,want=native['settings'][field],snapshot['settings'][field]
        require((resolve_rate(got)==resolve_rate(want) if field=='timelineFrameRate' else str(got)==str(want)),
                f'Resolve review setting differs: {field}')
    def media_rows(doc,kind):
        rows=[]
        for r in doc['tracks'][kind]:
            value={'track':r['track'],'start':r['start']-doc['start'],'end':r['end']-doc['start'],
                   'src':r['src'],'path':str(Path(r['path']).resolve())}
            if kind=='audio':value['channel_mapping']=r.get('channel_mapping')
            if (rows and all(rows[-1].get(k)==value.get(k) for k in ('track','path','channel_mapping'))
                    and rows[-1]['end']==value['start']
                    and rows[-1]['src']+rows[-1]['end']-rows[-1]['start']==value['src']):
                rows[-1]['end']=value['end']
            else:rows.append(value)
        return rows
    for kind in ('video','audio'):
        require(media_rows(native,kind)==media_rows(snapshot,kind),f'Resolve review {kind} source mapping differs')
    def captions(doc):
        return [(r['track'],r['start']-doc['start'],r['end']-doc['start'],r['name'])
                for r in doc['tracks']['subtitle']]
    require(captions(native)==captions(snapshot),'Resolve review subtitles differ')


def accept_resolve(course,run,evidence,project_name,timeline_name):
    require(isinstance(evidence,str) and evidence.strip(),'Human review evidence required')
    require(project_name and timeline_name,'Resolve review requires --project and --timeline')
    manifest,rough,edit,snapshot,chinese,binding=context(course,run)
    actual=read_live(binding['project_id'],binding['timeline_id'])
    require(actual['fingerprint']==binding['fingerprint'],'Final timeline changed')
    native=_capture_resolve_review(project_name,timeline_name)
    _verify_resolve_review(actual,native)
    native_path=run/'resolve-review-snapshot.json';write(native_path,native)
    review={'binding':binding,'method':'resolve-live','timeline':str(run/'02.otio'),
            'subtitle':record(chinese),'resolve_project':project_name,'resolve_timeline':timeline_name,
            'native_snapshot':record(native_path),'native_fingerprint':native['fingerprint']}
    write(run/'review-ready.json',review)
    accepted={'binding':binding,'review_sha256':sha(run/'review-ready.json'),'approved':True,
              'evidence':evidence,'review_method':'resolve-live'}
    write(run/'human-acceptance.json',accepted)
    return accepted


def _verify_review_acceptance(run,binding,actual):
    from delivery_plan import bound_file
    accepted=load(run/'human-acceptance.json');review=load(run/'review-ready.json')
    require(accepted['binding']==binding and review.get('binding')==binding
            and accepted['review_sha256']==sha(run/'review-ready.json') and accepted['approved'] is True,
            'Current review acceptance required')
    if review.get('method')=='resolve-live':
        bound_file(review['subtitle']);saved=load(bound_file(review['native_snapshot']))
        native=_capture_resolve_review(review['resolve_project'],review['resolve_timeline'])
        _verify_resolve_review(actual,native)
        require(native['fingerprint']==saved['fingerprint']==review['native_fingerprint'],
                'Resolve timeline changed after acceptance')
    else:
        require(sha(Path(review['preview']))==review['media']['sha256'],'Current review acceptance required')


def preview(course,run):
    manifest,rough,edit,snapshot,chinese,binding=context(course,run)
    actual=read_live(binding['project_id'],binding['timeline_id'])
    require(actual['fingerprint']==binding['fingerprint'],'Final timeline changed')
    source=manifest['source']['path'];rate=Fraction(manifest['source']['rate']);spans=spans_for(actual,0,actual['end'])
    path=run/'02-review.mp4';receipt=run/'review-ready.json';base={'binding':binding,'timeline':str(run/'02.otio'),'subtitle':record(chinese),'preview':str(path)}
    if receipt.is_file() and path.is_file():
        old=load(receipt)
        current_sha=sha(path)
        if all(old.get(k)==v for k,v in base.items()) and old.get('media',{}).get('sha256')==current_sha:return old
        require(old.get('media',{}).get('sha256')==current_sha,'Preview changed externally')
        versions=run/'timeline-versions';versions.mkdir(exist_ok=True);backup=versions/('review-'+old['media']['sha256']+'.mp4')
        if not backup.exists():safe_link_or_copy(path,backup,move=False)
    elif path.exists():raise ValueError('Unregistered preview exists; inspect before replacing')
    with TemporaryDirectory(dir=run) as tmp:
        candidate=Path(tmp)/path.name
        _source_streams(probe(source))
        _caption_preflight(chinese,tmp)
        verified=None
        if sys.platform=='darwin' and os.environ.get('LV_DISABLE_HW_PREVIEW')!='1':
            if sum(b-a for a,b in spans)>=int(rate*60):
                try:
                    _encode_preview_parallel(source,spans,rate,candidate,caption=chinese)
                except (subprocess.SubprocessError,OSError) as exc:
                    record_hw_fallback('vt_preview_parallel',f'{type(exc).__name__}: {exc}')
                    candidate.unlink(missing_ok=True)
                    verified=None
                else:
                    verified=verify(source,candidate,_preview_spans(spans,rate),rate,caption=chinese)
            if verified is None:
                try:
                    encode(source,spans,rate,candidate,caption=chinese,preview=True,hardware_preview=True)
                except (subprocess.SubprocessError,OSError) as exc:
                    record_hw_fallback('vt_preview_single',f'{type(exc).__name__}: {exc}')
                    candidate.unlink(missing_ok=True)
                    verified=None
                else:
                    verified=verify(source,candidate,spans,rate,caption=chinese)
        if verified is None:
            encode(source,spans,rate,candidate,caption=chinese,preview=True,hardware_preview=False)
            verified=verify(source,candidate,spans,rate,caption=chinese)
        safe_replace(candidate,path)
    result={**base,'media':verified,'human_review_status':'pending'};write(receipt,result);return result


def export(course,run,approval,ordinal,picture_evidence=None,*,base=None,encoder='auto'):
    from deliver_settings import probe_mov
    from delivery_plan import bound_file
    import headless_shared_base as hsb
    manifest,rough,edit,snapshot,chinese,binding=context(course,run)
    plan_path=mov_plan_path(run,base=base);plan=load(plan_path)
    auth=authorized(approval,binding,'shared-base-export',plan_path)
    require(ordinal in auth['segments'] and plan['binding']==binding,'Wrong segment or plan')
    actual=read_live(binding['project_id'],binding['timeline_id']);require(actual['fingerprint']==binding['fingerprint'],'Timeline changed after acceptance')
    _verify_review_acceptance(run,binding,actual)
    segment,=[r for r in plan['segments'] if r['ordinal']==ordinal];path=bottom_plate(manifest,segment)
    if segment.get('naming_policy'):
        from workspace_guard import verify_export_and_upload_names
        verify_export_and_upload_names(manifest, ordinal=ordinal, video_path=path)
    start,end=segment['frames'];rate=Fraction(manifest['source']['rate'])
    padding_ref=plan.get('padding_plan')
    selected_encoder=hsb.resolve_hevc_encoder(encoder)
    basis={'binding':binding,'ordinal':ordinal,'frames':[start,end],'plan_sha256':sha(plan_path),'encoder':selected_encoder,'profile':'Main','multipass':selected_encoder=='libx265','video_kbps':10240,'audio_kbps':150}
    shared_base_meta=None
    black_master_mkv=None
    path.parent.mkdir(parents=True,exist_ok=True)
    pending=segment_receipt(run/'headless-exports',f'{ordinal:02d}',plan_path)
    if padding_ref:
        padding_path=bound_file(padding_ref)
        padding=hsb.validate_headless_padding(load(padding_path),manifest,actual,binding)
        require(padding['frames']==plan['frames'] and Fraction(padding['rate'])==Fraction(plan['rate']),
                '共用补时底板总帧或帧率与分段计划不符')
        derived=hsb.ensure_derived_otio(run,manifest,actual,padding,padding_path)
        shared_base_meta=record(derived['receipt_path'])
        ba=(derived['receipt'] or {}).get('black_asset')
        if ba and ba.get('path'):
            black_master_mkv=Path(ba['path'])
        basis.update(padding_plan=padding_ref,shared_base=shared_base_meta,
                     original_timeline_id=binding['timeline_id'],original_fingerprint=binding['fingerprint'])
    pending.parent.mkdir(parents=True,exist_ok=True)
    if pending.is_file():
        result=load(pending);require(result['basis']==basis and result['video']['sha256']==sha(path),'Export differs from receipt')
    else:
        require(not path.exists(),'Unregistered common bottom plate exists')
        if padding_ref:
            exported=hsb.export_segment(manifest,actual,padding,start,end,path,binding=binding,encoder=selected_encoder,black_master_mkv=black_master_mkv)
            actual_enc=exported['stage_b_verification']['encoder']
            basis['encoder']=actual_enc;basis['multipass']=(actual_enc=='libx265')
            result={'basis':basis,'video':exported['video'],'decoded_verification':exported['decoded_verification'],
                    'stage_a_verification':exported['stage_a_verification'],'stage_b_verification':exported['stage_b_verification'],
                    'media':exported['media']}
            write(pending,result)
        else:
            spans=spans_for(actual,start,end)
            with TemporaryDirectory(dir=path.parent) as tmp:
                candidate=Path(tmp)/path.name
                actual_enc=encode(manifest['source']['path'],spans,rate,candidate,encoder=encoder)
                basis['encoder']=actual_enc;basis['multipass']=(actual_enc=='libx265')
                checks=verify(manifest['source']['path'],candidate,spans,rate)
                media=probe_mov(candidate,end-start,rate,manifest['resolution'],'Main')
                require(candidate.stat().st_size<2_000_000_000,'Rendered file exceeds 2 GB')
                safe_replace(candidate,path)
            result={'basis':basis,'video':record(path),'decoded_verification':checks,'media':media};write(pending,result)
    if picture_evidence:
        evidence=load(picture_evidence);require(evidence.get('video_sha256')==result['video']['sha256'] and evidence.get('picture_without_subtitles') is True and evidence.get('evidence'),'Actual picture review required')
        dest=segment_receipt(run/'verified-exports',f'{ordinal:02d}',plan_path);dest.parent.mkdir(exist_ok=True)
        receipt={**basis,'status':'file-checks-passed','video':{**result['video'],'identity':identity(path)},'bytes':path.stat().st_size,
                 'codec':'hevc','media':result['media'],'picture_without_subtitles':True,'picture_evidence':record(picture_evidence),
                 'decoded_verification':result['decoded_verification']}
        if 'stage_a_verification' in result:
            receipt['stage_a_verification']=result['stage_a_verification']
            receipt['stage_b_verification']=result['stage_b_verification']
        write(dest,receipt)
        return receipt
    return {**result,'status':'needs-picture-review','path':str(path)}


def accept(course,run,evidence):
    _,_,_,_,_,binding=context(course,run);review=load(run/'review-ready.json')
    require(review['binding']==binding and sha(Path(review['preview']))==review['media']['sha256'] and evidence.strip(),'Review version changed or human evidence missing')
    value={'binding':binding,'review_sha256':sha(run/'review-ready.json'),'approved':True,'evidence':evidence}
    write(run/'human-acceptance.json',value);return value


def _wav_sample_frames(path,channels=2,sample_bytes=4):
    """Read exact PCM sample frame count from RIFF/WAV data chunk without extra subprocesses."""
    with Path(path).open('rb') as f:
        header=f.read(12)
        if len(header)<12 or header[:4]!=b'RIFF' or header[8:12]!=b'WAVE':return None
        while True:
            chunk=f.read(8)
            if len(chunk)<8:return None
            cid=chunk[:4];size=int.from_bytes(chunk[4:8],'little')
            if cid==b'data':return size//(channels*sample_bytes) if size%(channels*sample_bytes)==0 else None
            f.seek(size+(size&1),os.SEEK_CUR)


def _stream_start(stream):
    raw=stream.get('start_time')
    return Fraction(raw) if raw not in (None,'','N/A') else Fraction(0)


def _fast_extract_evidence(source,spans,rate,out_mp4,out_wav,tmp,*,source_info=None):
    """Fast-seek bounded A/V extraction preserving exact source frame & sample alignment."""
    rate=Fraction(rate);info=source_info or probe(source)
    v_stream,a_stream=_source_streams(info)
    sr=int(a_stream['sample_rate']);require(a_stream['channels']==2,'Original stereo required')
    v_start=_stream_start(v_stream);a_start=_stream_start(a_stream);a_tb=Fraction(a_stream['time_base'])

    # Coalesce nearby spans (gap <= 5s) into a single fast-seek input handle.
    gap_limit=int(rate*5);groups=[]
    for a,b in spans:
        if groups and a-groups[-1][-1][1]<=gap_limit:groups[-1].append((a,b))
        else:groups.append([(a,b)])
    if len(groups)>8:return False

    inputs=[];graph=[];v_parts=[];a_parts=[];idx=0
    for gi,grp in enumerate(groups):
        g_start,g_end=grp[0][0],grp[-1][1]
        seek_sec=min(v_start,a_start)+Fraction(g_start,rate)-2
        end_sec=max(v_start,a_start)+Fraction(g_end,rate)+2
        inputs+=_bounded_input(source,seek_sec,end_sec,info)

        sel=_exact_frame_select(grp,rate,v_stream)
        graph.append(f"[{_stream_ref(gi,v_stream,'v')}]select='{sel}',setpts=N/({rate}*TB)[vg{gi}]")
        v_parts.append(f'[vg{gi}]')

        if len(grp)>1:
            alabels=''.join(f'[ag{gi}_{j}]' for j in range(len(grp)))
            graph.append(f'[{_stream_ref(gi,a_stream,"a")}]asplit={len(grp)}{alabels}')
        for j,(a,b) in enumerate(grp):
            ain=f'[ag{gi}_{j}]' if len(grp)>1 else f'[{_stream_ref(gi,a_stream,"a")}]'
            s0,s1=samples(a,rate,sr),samples(b,rate,sr);expected_n=s1-s0
            t0=a_start+Fraction(s0,sr);t1=a_start+Fraction(s1,sr)
            pts0=round(t0/a_tb);pts1=round(t1/a_tb)+max(1,round(Fraction(1,sr)/a_tb))
            graph.append(f'{ain}atrim=start_pts={pts0}:end_pts={pts1},asetpts=PTS-STARTPTS,'
                         f'atrim=start_sample=0:end_sample={expected_n},asetpts=PTS-STARTPTS[ac{idx}]')
            a_parts.append(f'[ac{idx}]');idx+=1

    if len(v_parts)>1:graph.append(''.join(v_parts)+f'concat=n={len(v_parts)}:v=1:a=0,scale=-2:540,setpts=N/({rate}*TB)[v]')
    else:graph.append(f'{v_parts[0]}scale=-2:540,setpts=N/({rate}*TB)[v]')
    if len(a_parts)>1:graph.append(''.join(a_parts)+f'concat=n={len(a_parts)}:v=0:a=1[a_all]')
    else:graph.append(f'{a_parts[0]}anull[a_all]')
    graph.append('[a_all]asplit=2[a_mp4][a_wav]')

    script=Path(tmp)/'fast-evidence.txt';script.write_text(';'.join(graph),encoding='utf-8')
    args=['-copyts',*inputs,'-filter_complex_threads','2',filter_complex_script_flag(),script,
          '-map','[v]','-map','[a_mp4]','-map_metadata','-1','-map_chapters','-1',
          '-r',str(rate),*ntsc_mov_timescale_args(rate),'-fps_mode','cfr','-c:v','libx264','-threads:v','3','-preset','ultrafast',
          '-crf','27','-pix_fmt','yuv420p','-c:a','aac','-b:a','128k','-ac','2','-movflags','+faststart',out_mp4,
          '-map','[a_wav]','-c:a','pcm_f32le',out_wav]
    ffmpeg(args,timeout=300)

    expected_frames=sum(b-a for a,b in spans)
    expected_samples=sum(samples(b,rate,sr)-samples(a,rate,sr) for a,b in spans)
    out_info=probe(out_mp4);v_out,=[s for s in out_info['streams'] if s['codec_type']=='video']
    wav_frames=_wav_sample_frames(out_wav,channels=2,sample_bytes=4)
    return (int(v_out.get('nb_frames',-1))==expected_frames
            and Fraction(v_out['avg_frame_rate'])==rate
            and wav_frames==expected_samples)


def local_evidence(course,run,snapshot,start,end,*,manifest=None,course_hash=None,source_info=None):
    """Prepare continuous picture and decoded original stereo for a bounded review."""
    manifest=manifest or load(course);rate=Fraction(manifest['source']['rate']);source=manifest['source']['path']
    require(0<=start<end<=snapshot['end'] and end-start<=120*rate,'Review window must be at most 120 seconds')
    spans=spans_for(snapshot,start,end)
    from resolve_revision import digest
    key=digest([manifest['source'],spans]);directory=run/'continuous-evidence';directory.mkdir(exist_ok=True)
    path=directory/(key+'.json');video=directory/(key+'.mp4');audio=directory/(key+'.wav')
    course_hash=course_hash or sha(course)
    if path.is_file():
        saved=load(path)
        if all(Path(saved[k]['path']).is_file() and sha(Path(saved[k]['path']))==saved[k]['sha256'] for k in ('video','audio')):
            return {**saved,'course_sha256':saved.get('course_sha256',course_hash),'timeline_frames':[start,end],'receipt_path':str(path.resolve())}
    with TemporaryDirectory(dir=directory) as tmp:
        temp=Path(tmp);v=temp/'window.mp4';a=temp/'window.wav'
        fast_ok=False
        fallback_reason=None
        try:
            fast_ok=_fast_extract_evidence(source,spans,rate,v,a,temp,source_info=source_info)
            if not fast_ok:
                fallback_reason='verification_mismatch_or_too_many_groups'
        except (subprocess.SubprocessError,OSError,ValueError,KeyError) as exc:
            fast_ok=False
            fallback_reason=f'{type(exc).__name__}: {exc}'
        if not fast_ok:
            print(f'[media_engine] fast_extract_evidence fallback to full encode ({fallback_reason})',file=sys.stderr)
            v.unlink(missing_ok=True);a.unlink(missing_ok=True)
            encode(source,spans,rate,v,preview=True)
            sr=int(next(s['sample_rate'] for s in (source_info or probe(source))['streams'] if s['codec_type']=='audio'))
            labels=''.join(f'[a{i}]' for i in range(len(spans)))
            graph=[f'[0:a:0]asplit={len(spans)}{labels}']
            for i,(first,last) in enumerate(spans):
                graph.append(f'[a{i}]atrim=start_sample={samples(first,rate,sr)}:end_sample={samples(last,rate,sr)},asetpts=PTS-STARTPTS[c{i}]')
            graph.append(''.join(f'[c{i}]' for i in range(len(spans)))+f'concat=n={len(spans)}:v=0:a=1[a]')
            script=temp/'audio.txt';script.write_text(';'.join(graph),encoding='utf-8')
            ffmpeg(['-i',source,filter_complex_script_flag(),script,'-map','[a]','-c:a','pcm_f32le',a],timeout=300)
        safe_replace(v,video);safe_replace(a,audio)
    receipt={'course_sha256':course_hash,'source_identity':manifest['source'].get('identity'),
             'source_ranges':spans,'timeline_frames':[start,end],
             'video':record(video),'audio':record(audio),'receipt_path':str(path.resolve())};write(path,receipt)
    return receipt


def finish_evidence(course,run):
    snapshot=load(run/'picture-final.sdk.json');rate=Fraction(snapshot['settings']['timelineFrameRate'])
    edit=load(run/'edit.json');cleanup=load(run/'cleanup.json');windows=[]
    margin=max(1,int(rate))
    for item in edit['finish_catalog']['joins']:
        frame=item['frame'];windows.append((max(0,frame-margin),min(snapshot['end'],frame+margin)))
    for item in cleanup['dark_entries']:
        a,b=item['range'];windows.append((max(0,a-margin),min(snapshot['end'],b+margin)))
    # Preserve bounded windows, including overlapping windows needed by different checks.
    valid=[(a,b) for a,b in sorted(set(windows)) if a<b and b-a<=120*rate]
    manifest=load(course);course_hash=sha(course)
    source_info=probe(manifest['source']['path']) if valid else None
    workers=min(3,max(1,len(valid)))
    if workers>1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            evidence=list(pool.map(lambda ab: local_evidence(course,run,snapshot,ab[0],ab[1],
                manifest=manifest,course_hash=course_hash,source_info=source_info),valid))
    else:
        evidence=[local_evidence(course,run,snapshot,a,b,manifest=manifest,course_hash=course_hash,source_info=source_info) for a,b in valid]
    result={'baseline_fingerprint':snapshot['fingerprint'],'windows':evidence};write(run/'finish-evidence.json',result);return result


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('stage',choices=('preview','accept','accept-resolve','export','evidence'))
    p.add_argument('--course',type=Path,required=True);p.add_argument('--run',type=Path,required=True)
    p.add_argument('--evidence');p.add_argument('--approval',type=Path);p.add_argument('--segment',type=int);p.add_argument('--picture-evidence',type=Path)
    p.add_argument('--project');p.add_argument('--timeline')
    p.add_argument('--base',choices=('original','padded'),default=None)
    p.add_argument('--encoder',choices=('auto','videotoolbox','nvenc','libx265'),default='auto')
    p.add_argument('--axis',choices=('01','02'),default='01');p.add_argument('--start-frame',type=int);p.add_argument('--end-frame',type=int)
    a=p.parse_args()
    if a.stage=='preview':result=preview(a.course,a.run)
    elif a.stage=='accept':result=accept(a.course,a.run,a.evidence or '')
    elif a.stage=='accept-resolve':result=accept_resolve(a.course,a.run,a.evidence or '',a.project,a.timeline)
    elif a.stage=='export':result=export(a.course,a.run,a.approval,a.segment,a.picture_evidence,base=a.base,encoder=a.encoder)
    else:result=local_evidence(a.course,a.run,load(a.run/('01.sdk.json' if a.axis=='01' else '02.sdk.json')),a.start_frame,a.end_frame)
    if a.stage in ('accept', 'accept-resolve') and result.get('approved') is True:
        from scheduler_prompt import prompt
        result = prompt(result, a.course, 'rough_cut_ready', workdir=a.run.parent, run=a.run)
    print(json.dumps(result,ensure_ascii=False))


if __name__ == '__main__':
    # LV_OBSERVABILITY_V1
    from observability import traced_cli
    traced_cli(main, 'media_engine.py')
