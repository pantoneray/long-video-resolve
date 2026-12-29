#!/usr/bin/env python3
"""Poll existing HeyGen translation tasks and publish a versioned fine-edit handoff."""
import argparse
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from aux_media import media_info
from course_plan import course_run_directory, load, require, safe, safe_link_or_copy, sha, delivery_name, language_label
from course_runner import run_lock
from course_workflow import write
from deliver_settings import MOV, MOV_MIME
from delivery_plan import adopt, bound_file, context, mov_plan_path, record, segment_receipt
from resolve_revision import digest
from scene_detection import identity
from subtitles import parse


class HttpsRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require(urlsplit(newurl).scheme=='https' and not req.has_header('X-api-key'),
                '拒绝降级下载或转发状态查询凭据')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(request, reader, *, timeout, attempts=3):
    require(urlsplit(request.full_url).scheme=='https', '下载地址须为 HTTPS')
    opener = build_opener(HttpsRedirect())
    for i in range(attempts):
        try:
            with opener.open(request,timeout=timeout) as response:
                return reader(response)
        except HTTPError as exc:
            retry = exc.code in (408,429,500,502,503,504)
            if not retry or i+1==attempts:
                raise ValueError(f'HTTP {exc.code}') from None
        except (URLError,TimeoutError,ConnectionError):
            if i+1==attempts:
                raise ValueError('网络查询或下载超时') from None
        time.sleep(2**i)


def api_status(task_id):
    key = (os.environ.get('HEYGEN_API_KEY') or '').strip()
    if not key:
        cfg_key = Path.home() / '.config' / 'long-video-headless' / 'heygen.key'
        if cfg_key.is_file():
            key = cfg_key.read_text(encoding='utf-8').strip()
    require(key, '缺少明确选用工作区的 HEYGEN_API_KEY（可设环境变量或运行 setup_env.py configure-heygen）')
    path = quote(task_id,safe='')
    return fetch(Request(f'https://api.heygen.com/v3/video-translations/{path}',headers={'X-API-Key':key}),
                 json.load,timeout=20)


def status_record(raw, task_id, language):
    data = raw.get('data',raw)
    require(isinstance(data,dict) and (data.get('id') or data.get('video_translation_id') or data.get('video_id'))==task_id,
            'HeyGen 回执的任务 ID 不符')
    status = str(data.get('status','')).lower()
    if status != 'completed':
        return status or 'unknown',None,False
    require(str(data.get('output_language','')).casefold()==language.casefold(), 'HeyGen 回片语种不符')
    url = data.get('video_url')
    require(isinstance(url,str) and urlsplit(url).scheme=='https', '完成任务缺少有效视频地址')
    return status,url,bool(data.get('srt_caption_url') or data.get('vtt_caption_url'))


def download(url, path, receipt_path, basis, platform_caption):
    """Park bytes and their checksum before making the final name visible."""
    path.parent.mkdir(parents=True,exist_ok=True)
    receipt_path.parent.mkdir(parents=True,exist_ok=True)
    temporary = path.with_name('.'+path.name+'.download')
    previous = load(receipt_path) if receipt_path.is_file() else {}
    if previous:
        require(previous['basis']==basis, '回片收据属于另一任务或字幕版本')
        if path.exists():
            require(identity(path)==previous['identity'] or sha(path)==previous['video']['sha256'], '已归位的回片发生变化')
            return previous
        staged=Path(previous.get('staged_path',str(temporary)))
        require(staged.parent==path.parent and staged.name.startswith('.'), '下载暂存路径不在素材目录')
        if staged.exists() and sha(staged)==previous['video']['sha256']:
            safe_link_or_copy(staged,path,move=True)
            staged.unlink(missing_ok=True)
            return previous
    require(not path.exists(), '同名视频缺少任务版本收据，须先核对来源')

    def _parse_content_range(header_val):
        if not header_val:
            return None
        m = re.fullmatch(r'bytes\s+(\d+)-(\d+)/(\d+|\*)', str(header_val).strip())
        if not m:
            return None
        start_b, end_b = int(m.group(1)), int(m.group(2))
        total_b = None if m.group(3) == '*' else int(m.group(3))
        return start_b, end_b, total_b

    checksum = None
    max_attempts = 3
    last_exc = None
    for attempt in range(max_attempts):
        existing = temporary.stat().st_size if temporary.is_file() else 0
        req_headers = {'Range': f'bytes={existing}-'} if existing > 0 else {}

        def transfer(response, _existing=existing):
            status = getattr(response, 'status', None)
            if status is None:
                status = getattr(response, 'code', None)
            if status is None:
                status = 200
            headers = getattr(response, 'headers', {}) or {}
            content_length = headers.get('Content-Length') if hasattr(headers, 'get') else None
            content_range = headers.get('Content-Range') if hasattr(headers, 'get') else None
            resuming = _existing > 0 and status == 206
            expected_total = None
            if resuming:
                parsed_cr = _parse_content_range(content_range)
                if parsed_cr is not None:
                    cr_start, cr_end, cr_total = parsed_cr
                    require(cr_start == _existing, f'回片续传偏移不匹配：{cr_start} != {_existing}')
                    expected_total = cr_total if cr_total is not None else (cr_end + 1)
                elif content_length is not None:
                    expected_total = _existing + int(content_length)
            else:
                if content_length is not None:
                    expected_total = int(content_length)

            digest_bytes = hashlib.sha256()
            if resuming:
                with temporary.open('rb') as prev_fh:
                    while prev_blk := prev_fh.read(1024 * 1024):
                        digest_bytes.update(prev_blk)

            received = 0
            start = time.monotonic()
            mode = 'ab' if resuming else 'wb'
            with temporary.open(mode) as stream:
                while block := response.read(1024 * 1024):
                    require(time.monotonic() - start < 900, '单段下载超过时限')
                    received += len(block)
                    stream.write(block)
                    digest_bytes.update(block)
                stream.flush()
                try:
                    os.fsync(stream.fileno())
                except OSError:
                    pass
            total = (_existing if resuming else 0) + received
            require(total > 0 and (expected_total is None or total == expected_total), '回片下载不完整')
            return digest_bytes.hexdigest()

        try:
            checksum = fetch(Request(url, headers=req_headers), transfer, timeout=45, attempts=1)
            break
        except (ValueError, HTTPError) as exc:
            last_exc = exc
            msg = f'HTTP {exc.code}' if isinstance(exc, HTTPError) else str(exc)
            if 'HTTP 416' in msg and temporary.is_file():
                temporary.unlink(missing_ok=True)
                if attempt + 1 < max_attempts:
                    continue
                raise
            retryable = (
                '超时' in msg
                or '不完整' in msg
                or any(f'HTTP {code}' in msg for code in (408, 429, 500, 502, 503, 504))
            )
            if not retryable or attempt + 1 == max_attempts:
                raise
            time.sleep(2 ** attempt)
    require(checksum is not None, str(last_exc or '回片下载失败'))
    info = media_info(temporary)
    video, = [s for s in info['streams'] if s['codec_type']=='video']
    require(any(s['codec_type']=='audio' for s in info['streams']), '回片缺少实际发声音轨')
    seconds = Fraction(info['format']['duration'])
    require(seconds > 0 and int(video['nb_frames']) > 0, '回片实际时长或帧数无效')
    # Detect the actual container; a URL suffix or platform title is not authoritative.
    brand=str(info['format'].get('tags',{}).get('major_brand','')).strip()
    extension='.mov' if brand=='qt' else '.mp4'
    require('mov' in info['format'].get('format_name','').split(','), '回片容器不是受支持的 MOV/MP4')
    path=path.with_suffix(extension)
    require(not path.exists(), '正式回片名已被其他任务占用，保留现有文件')
    observed_identity = identity(temporary)
    media = {'path':str(path.resolve()),'sha256':checksum,'identity':observed_identity}
    ready = {'basis':basis,'video':media,'identity':observed_identity,'duration_seconds':str(seconds),
             'video_frames':int(video['nb_frames']),'video_rate':video['avg_frame_rate'],
             'platform_caption_available':platform_caption,'staged_path':str(temporary)}
    write(receipt_path,ready)
    safe_link_or_copy(temporary,path,move=True)
    temporary.unlink(missing_ok=True)
    return ready


HANDOFF_INSERT_CONTRACT = 'v10-inserts-category-v1'


def ready_assets(run, rough, binding):
    path = run/'aux-assets.json'
    axis = load(run/'03.receipt.json')
    if axis['status']=='no-audience-or-inserts' and not rough.get('insert_boundaries'):
        return {'binding':binding,'axis03':axis,'inserts':[],'audience':[]}
    assets = load(path)
    expected = load(run/'aux-plan.json')
    require(assets['binding']==binding==expected['binding']
            and assets['axis03']==expected['axis03']==axis, '缺少本轮三号素材回执')
    for kind,key in [('insert','inserts'),('audience','audience')]:
        want = [(r['event_id'],r['source_frames']) for r in expected['assets'] if (r['kind'] in ('insert','protected_audio') if kind=='insert' else r['kind']==kind)]
        require([(r['event_id'],r['source_frames']) for r in assets[key]]==want, '三号素材未配齐')
        for row in assets[key]:
            bound_file(row['media'])
    def boundary(r):
        return {**{k:r[k] for k in ('event_id','source_frames','before','after')},
                'asset_frames':r.get('asset_frames',[0,r['source_frames'][1]-r['source_frames'][0]])}
    require([boundary(r) for r in assets['inserts']]==
            [boundary(r) for r in rough.get('insert_boundaries',[])], '中插与双边界关联变化')
    return assets


def registered_tasks(run, directory, request, base, language_segments, binding, base_path=None):
    base_path = base_path or run/'shared-segments.json'
    rows = request['segments']
    require(request['binding']==binding==base['binding']==language_segments['binding']
            and request['language']==language_segments['language'] and request['team_version']==language_segments['team_version']
            and request['generation']=='human-clicked' and request['account'] and request['platform_language'],
            '任务登记缺少人工生成及同版语种、账户和字幕绑定')
    require(len(rows)==len(base['segments'])==len(language_segments['segments'])
            and len({row['task_id'] for row in rows})==len(rows), '任务 ID 重复或有漏段')
    with run_lock(run/'.return-tasks.lock',wait=True):
        registry_path = run/'return-tasks.json'
        registry = load(registry_path) if registry_path.is_file() else {}
        tasks = []
        for row, segment, caption in zip(rows,base['segments'],language_segments['segments'],strict=True):
            number = segment['ordinal']
            task = row['task_id']
            require(isinstance(task,str) and re.fullmatch(r'[\w-]{1,128}',task)
                    and row.get('proofread_project_id') and row.get('evidence')
                    and row['ordinal']==number==caption['ordinal'] and caption['frames']==segment['frames'],
                    '任务 ID 或段序与采用分段不符')
            exported = load(segment_receipt(run/'verified-exports',f'{number:02d}',base_path))
            require(exported['status']=='file-checks-passed' and exported['binding']==binding
                    and exported['ordinal']==number and exported['frames']==segment['frames']
                    and exported['video']['path']==segment['video']
                    and row['base_sha256']==exported['video']['sha256']
                    and row['final_srt_sha256']==caption['srt']['sha256'], '任务登记与实际采用底板或定稿字幕不符')
            if Path(segment['video']).suffix.lower()==MOV:
                require(request.get('shared_plan_sha256')==language_segments['shared_plan']['sha256']
                        and exported.get('plan_sha256')==request['shared_plan_sha256']
                        and exported.get('media',{}).get('mime_type')==MOV_MIME
                        and exported['media']['video']['codec']=='hevc',
                        'MOV 任务缺少同版上传交接的计划哈希或底板编码核验')
            srt = bound_file(caption['srt'])
            cues = parse(srt.read_bytes()).cues
            require(set(caption['source_ids_by_cue'])==set(caption['target_line_counts'])=={c.id for c in cues},
                    '回片配对字幕缺少完整发言映射')
            match = {'binding':binding,'account':request['account'],'language':request['language'],
                     'team_version':request['team_version'],'ordinal':number,'frames':segment['frames'],
                     'task_id':task,'proofread_project_id':row['proofread_project_id'],
                     'base_sha256':row['base_sha256'],'final_srt_sha256':row['final_srt_sha256']}
            registry_key = digest([request['account'],task])
            require(registry.get(registry_key,match)==match,'此任务已登记给另一版本、分段或语种')
            registry[registry_key]=match
            tasks.append((segment,caption,match))
        adopt(directory/'request.json',request)
        write(registry_path,registry)
    return tasks


def _classify_marker_protected_audio(marker):
    """Classify a 02-axis Cyan/protected marker into (fine_kind, protected_audio_kind) or None."""
    if not isinstance(marker, dict):
        return None
    color = str(marker.get('color') or '')
    name = str(marker.get('name') or '')
    note = str(marker.get('note') or '')
    raw_cd = marker.get('customData') or ''
    cd = {}
    if isinstance(raw_cd, dict):
        cd = raw_cd
    elif isinstance(raw_cd, str) and raw_cd.strip().startswith('{'):
        try:
            parsed = json.loads(raw_cd)
            if isinstance(parsed, dict):
                cd = parsed
        except ValueError:
            cd = {}
    pak = str(cd.get('protected_audio_kind') or marker.get('protected_audio_kind') or '').strip()
    if pak in ('applause', 'laughter', 'tibetan-in-chinese-lecture', 'mantra'):
        fine_kind = 'chanting' if pak in ('tibetan-in-chinese-lecture', 'mantra') else pak
        return fine_kind, pak
    combined = f'{name} {note}'.strip()
    if any(k in combined for k in ('开口前空档', 'pre_speech_gap', '技术留白')):
        return None
    if color != 'Cyan':
        return None
    low = combined.lower()
    if any(k in combined for k in ('念诵', '念咒', '诵经', '藏语', '藏文', '唱诵')) or any(k in low for k in ('mantra', 'chant', 'tibetan')):
        pak_guess = 'mantra' if ('念咒' in combined or 'mantra' in low) else 'tibetan-in-chinese-lecture'
        return 'chanting', pak_guess
    if '掌声' in combined or '鼓掌' in combined or 'applause' in low:
        return 'applause', 'applause'
    if '笑声' in combined or '大笑' in combined or 'laughter' in low:
        return 'laughter', 'laughter'
    return None


def extract_protected_audio_events(anchors_snap, inserts, base, *, padding=None):
    """Build segment-mapped protected audio events (chanting/applause/laughter) for fine-edit handoff."""
    from shared_padding import map_frame
    fps = Fraction(base['rate'])
    segments = base.get('segments') or []
    events = []
    seen_spans = []

    def add_event(event_id, fine_kind, pak, a, b, *, source, label='', note=''):
        if b <= a:
            return
        for seg in segments:
            s0, s1 = seg['frames']
            lo, hi = max(a, s0), min(b, s1)
            if hi <= lo:
                continue
            from resolve_course import _subtract_ranges
            blockers = sorted((e0,e1) for o,fk,e0,e1 in seen_spans if o==seg['ordinal'] and fk==fine_kind)
            for lo,hi in _subtract_ranges((lo,hi),blockers):
                seen_spans.append((seg['ordinal'],fine_kind,lo,hi))
                events.append({
                    'event_id': event_id,
                    'ordinal': seg['ordinal'],
                    'kind': fine_kind,
                    'protected_audio_kind': pak,
                    'axis02_frames': [lo, hi],
                    'segment_frames': [lo - s0, hi - s0],
                    'segment_start_ms': round(Fraction((lo - s0) * 1000, fps)),
                    'segment_end_ms': round(Fraction((hi - s0) * 1000, fps)),
                    'source': source,
                    **({'name': label} if label else {}),
                    **({'note': note} if note else {}),
                })

    for item in inserts or []:
        pak = item.get('protected_audio_kind')
        if pak not in ('applause', 'laughter', 'tibetan-in-chinese-lecture', 'mantra'):
            continue
        fine_kind = 'chanting' if pak in ('tibetan-in-chinese-lecture', 'mantra') else pak
        span = item.get('axis02_frames')
        if not (isinstance(span, list) and len(span) == 2):
            b0 = (item.get('before') or {}).get('frame')
            b1 = (item.get('after') or {}).get('frame')
            if isinstance(b0, int) and isinstance(b1, int):
                span = [b0, b1]
        if isinstance(span, list) and len(span) == 2:
            add_event(
                item.get('event_id') or f'insert-{pak}-{span[0]}',
                fine_kind,
                pak,
                int(span[0]),
                int(span[1]),
                source='handoff-insert',
                note=str(item.get('reason') or ''),
            )

    for frame_str, marker in sorted(((anchors_snap or {}).get('markers') or {}).items(), key=lambda kv: int(kv[0])):
        classified = _classify_marker_protected_audio(marker)
        if not classified:
            continue
        fine_kind, pak = classified
        orig_a = int(frame_str)
        orig_b = orig_a + max(1, int(marker.get('duration') or 1))
        a = map_frame(padding, orig_a) if padding is not None else orig_a
        b = map_frame(padding, orig_b, side='before') if padding is not None else orig_b
        add_event(
            f'axis02-{pak}-{orig_a}',
            fine_kind,
            pak,
            a,
            b,
            source='axis02-cyan-marker',
            label=str(marker.get('name') or ''),
            note=str(marker.get('note') or ''),
        )

    events.sort(key=lambda r: (r['ordinal'], r['segment_frames'][0], r['segment_frames'][1]))
    return events


def receive(course, run, request_path, status_path=None, account=None, polls=1, *, versioned=False):
    manifest,rough,_,_,_,binding = context(course,run)
    request = load(request_path)
    language = safe(request['language'])  # Existing handoff directories remain stable.
    version = safe(request['team_version'])
    directory = Path(manifest['root'])/'临时'/manifest['content']/'fine-edit'/language
    directory.mkdir(parents=True,exist_ok=True)
    language_dir = directory
    legacy_path = run/'shared-segments.json'
    current_path = mov_plan_path(run,language=language)
    caption_directory = run/'languages'/safe(request['language'])/version
    base_path = legacy_path
    if request.get('shared_plan_sha256'):
        # Active common-base changes must not orphan already generated tasks.
        # Select by the exact registered hash, never by newest filename/date.
        candidates=dict.fromkeys(p.resolve() for p in
                                (current_path,legacy_path,*sorted(run.glob('shared-segments*.json'))))
        matching = [p for p in candidates
                    if p.is_file() and sha(p)==request['shared_plan_sha256']]
        require(len(matching)==1, '任务的底板计划哈希无法对应本课程的 MOV 或历史底板')
        base_path = matching[0]
    base = load(base_path)
    captions = load(segment_receipt(caption_directory,'segments',base_path))
    require(bound_file(captions['shared_plan'])==base_path.resolve(), '字幕分段没有绑定采用的共用底板')
    from content_contract import resolve_content_route
    route = resolve_content_route(manifest, required=False)
    expected_content_category = ({'speech':'lecture', 'qa':'qa', 'course':'course'}[route['video_category']] if route else None)
    prot_sha = sha(run/'protected-inserts.json') if (run/'protected-inserts.json').is_file() else None
    aux_sha = sha(run/'aux-assets.json') if (run/'aux-assets.json').is_file() else None
    from aux_media import protected_insert_rows
    protected = protected_insert_rows(run, load(rough['anchor_snapshot'])) if (run/'protected-inserts.json').is_file() else []
    with run_lock(directory/'.handoff.lock',wait=True):
        revision = None
        if versioned:
            require(request.get('shared_plan_sha256') == sha(base_path),
                    '新版交接须指定当前上传底板计划的 SHA-256')
            # Request copies, download receipts and media names belong to one
            # request and one plan, even when the team version label is reused.
            revision = digest({'request': request, 'shared_plan': captions['shared_plan'],
                'handoff_contract': HANDOFF_INSERT_CONTRACT, 'protected_inserts_sha256':prot_sha,
                'aux_assets_sha256':aux_sha, 'content_category':expected_content_category})
            directory = directory/'handoffs'/revision[:24]
        handoff = directory/'handoff.json'
        tasks = registered_tasks(run,directory,request,base,captions,binding,base_path)
        if handoff.exists():
            existing = load(handoff)
            require(existing['handoff_id']==digest({k:v for k,v in existing.items() if k!='handoff_id'})
                    and existing['binding']==binding and existing['language']==language
                    and existing['team_version']==version
                    and [r['task_id'] for r in existing['segments']]==[b['task_id'] for _,_,b in tasks],
                    '已有不同交接版本，须按定点流程处理')
            require(existing.get('protected_inserts_sha256')==prot_sha
                    and existing.get('aux_assets_sha256')==aux_sha
                    and (not route or existing.get('content_category')==expected_content_category)
                    and existing.get('handoff_insert_contract')==HANDOFF_INSERT_CONTRACT
                    and (not versioned or existing.get('intake_revision')==revision),
                    '已有交接契约或输入摘要陈旧，请用 --new-base 生成新交接版本')
            if versioned:
                write(language_dir/'active-handoff.json', {'handoff':record(handoff), 'handoff_id':existing['handoff_id']})
            return {'status':'already-handed-off','handoff':str(handoff)}
        local = {}
        if status_path:
            packet = load(status_path)
            require(packet['account']==request['account'], '状态回执账户与任务登记不符')
            local = packet['responses_by_task']
        else:
            require(account==request['account'], '须明确指定已核实的 API key 所属账户，或提供 OAuth 查询回执')
        ready, pending = {}, {}
        for i in range(polls):
            for segment,caption,basis in tasks:
                n, task = basis['ordinal'],basis['task_id']
                if n in ready:
                    continue
                path = Path(manifest['root'])/'xx视频素材'/(delivery_name(manifest,ordinal=n,language=language,extension='.mp4')
                       if base.get('naming_policy') else segment['stem']+'_'+language+'-HeyGen-'+digest(task)[:12]+'.mp4')
                if versioned:
                    media_dir = path.parent / '.fine-returns' / revision[:24]
                    media_dir.mkdir(parents=True, exist_ok=True)
                    path = media_dir / path.name
                receipt = directory/'returns'/f'{n:02d}.json'
                try:
                    if receipt.is_file():
                        saved_path=Path(load(receipt)['video']['path'])
                        require(saved_path.parent==path.parent and saved_path.stem==path.stem and saved_path.suffix in ('.mp4','.mov'), '回片归位名称与任务不符')
                        path=saved_path
                    if receipt.is_file() and path.is_file():
                        video = load(receipt)
                        require(video['basis']==basis and video['video']['path']==str(path.resolve())
                                and (video['identity']==identity(path) or video['video']['sha256']==sha(path)),
                                '已完成回片的本地版本或任务发生变化')
                    else:
                        if status_path and task not in local:
                            pending[n]={'status':'needs-status','task_id':task}
                            continue
                        raw = local[task] if status_path else api_status(task)
                        status,url,platform_caption = status_record(raw,task,request['platform_language'])
                        if status != 'completed':
                            pending[n]={'status':status,'task_id':task}
                            continue
                        video = download(url,path,receipt,basis,platform_caption)
                    ready[n] = {**caption,'task_id':task,'video':video['video'],'video_rate':video['video_rate'],
                                'video_frames':video['video_frames'],'duration_seconds':video['duration_seconds'],
                                'platform_caption_available':video.get('platform_caption_available')}
                    pending.pop(n,None)
                except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as exc:
                    pending[n]={'status':'blocked','task_id':task,'reason':str(exc)}
            if not pending or status_path or not any(v['status'] in ('queued','pending','processing','running','translating')
                                                     for v in pending.values()):
                break
            if i+1<polls:
                time.sleep(2**i)
        if pending:
            return {'status':'waiting-for-segments','ready':sorted(ready),'remaining':pending}
        # Do not hold up independent downloads just because the auxiliary assets are not ready yet.
        try:
            assets = ready_assets(run,rough,binding)
        except (OSError,ValueError,KeyError) as exc:
            return {'status':'waiting-for-aux-assets','ready':sorted(ready),'reason':str(exc)}
        anchor_path = Path(rough['anchor_snapshot'])
        result = {'schema':2,'status':'ready','binding':binding,'course':record(course),
                  'handoff_insert_contract':HANDOFF_INSERT_CONTRACT,
                  'protected_inserts_sha256':prot_sha,'aux_assets_sha256':aux_sha,
                  'language':language,'language_code':captions['language_code'],'team_version':version,
                  'shared_plan':captions['shared_plan'],'axis03':assets['axis03'],
                  'anchors':record(anchor_path),
                  'segments':[ready[n] for n in sorted(ready)],'inserts':[],'audience':assets['audience']}
        from content_contract import resolve_content_route
        route = resolve_content_route(manifest, required=False)
        if route:
            require(not binding.get('content_route') or binding['content_route'] == route, 'Handoff content_route mismatch')
            result.update(content_category=expected_content_category, content_route=route, video_category=route['video_category'],
                          video_subprofile=route['video_subprofile'], policy_digest=route['policy_digest'])
        if captions.get('timing_policy') or captions.get('rate_adjustments'):
            rate_adjs = captions.get('rate_adjustments') or []
            fine_review_items = [r for r in rate_adjs if r.get('needs_fine_edit_review')]
            result['timing_policy'] = captions.get('timing_policy')
            result['rate_adjustments'] = rate_adjs
            result['rate_adjustment_summary'] = captions.get('rate_adjustment_summary')
            result['fine_edit_rate_review_items'] = fine_review_items
            result['fine_edit_rate_review_count'] = len(fine_review_items)
        padding=None
        if base.get('padding_plan'):
            from shared_padding import validate_plan,map_frame
            padding=validate_plan(load(bound_file(base['padding_plan'])),binding)
            result['padding_plan']=base['padding_plan']
        fps = Fraction(base['rate'])
        combined = list(assets['inserts'])
        for row in protected:
            same = [q for q in combined if q['event_id']==row['event_id']]
            require(not same or same[0]==row, '保护中插 event_id 冲突')
            if not same and not any(q['media']==row['media'] and q['source_frames']==row['source_frames']
                                    and q['before']==row['before'] and q['after']==row['after'] for q in combined):
                combined.append(row)
        for item in combined:
            frame = map_frame(padding,item['before']['frame']) if padding is not None else item['before']['frame']
            stop = map_frame(padding,item['after']['frame'],side='before') if padding is not None else item['after']['frame']
            segment, = [s for s in base['segments'] if s['frames'][0]<=frame<s['frames'][1]]
            require(stop<=segment['frames'][1], '中插跨越上传段界，须采用同版共同段界')
            offset = round(Fraction(frame-segment['frames'][0],fps)*1000)
            mapped_item={**item,'ordinal':segment['ordinal'],'bottom_plate_offset_ms':offset}
            if padding is not None:
                mapped_item.update(original_axis02={'before':item['before'],'after':item['after']},
                    before={**item['before'],'frame':frame},after={**item['after'],'frame':stop})
                if 'axis02_frames' in item:mapped_item['axis02_frames']=[frame,stop]
            result['inserts'].append(mapped_item)
        anchors_snap = load(anchor_path) if anchor_path.is_file() else {}
        protected_audio_events = extract_protected_audio_events(anchors_snap, result['inserts'], base, padding=padding)
        if protected_audio_events:
            result['protected_audio_events'] = protected_audio_events
        result['rough_cut_reuse'] = build_rough_cut_reuse(run, manifest, rough, base, padding=padding)
        if versioned:
            result['intake_revision'] = revision
        handoff_id = digest(result)
        adopt(handoff,{**result,'handoff_id':handoff_id})
        if versioned:
            write(language_dir/'active-handoff.json', {'handoff':record(handoff), 'handoff_id':handoff_id})
        return {'status':'handoff-ready','handoff':str(handoff)}


def _map_axis02_to_base(frame, padding, *, side='after'):
    if padding is None:
        return int(frame)
    from shared_padding import map_frame
    return int(map_frame(padding, int(frame), side=side))


def build_rough_cut_reuse(run, manifest, rough, base, padding=None):
    """Package already-verified rough-cut scene/audio/category facts into handoff.json
    so fine-edit can reuse them directly without re-running PySceneDetect or re-auditioning.
    """
    from category_router import resolve_profile
    from content_contract import resolve_content_route
    from course_plan import mapped

    route = resolve_content_route(manifest, required=False)
    routed = resolve_profile(manifest)
    edit_path = run / 'edit.json'
    scenes_path = run / 'scenes.json'
    scope_path = run / 'scope.json'
    edit = load(edit_path) if edit_path.is_file() else {}
    deleted = edit.get('deleted') or []
    total_axis02 = int(edit.get('frames') or 0)

    # 1. Project rough-cut shots onto each uploaded bottom-plate segment
    seg_shots_map = {int(s['ordinal']): [] for s in base.get('segments', [])}
    if scenes_path.is_file() and edit:
        scenes_doc = load(scenes_path)
        for shot in scenes_doc.get('shots') or []:
            sa, sb = int(shot['start']), int(shot['end'])
            a02 = mapped(sa, deleted)
            b02 = mapped(sb, deleted)
            if b02 <= a02:
                continue
            ba = _map_axis02_to_base(a02, padding)
            bb = _map_axis02_to_base(b02, padding, side='before')
            for seg in base.get('segments', []):
                s0, s1 = int(seg['frames'][0]), int(seg['frames'][1])
                lo, hi = max(ba, s0), min(bb, s1)
                if hi > lo:
                    seg_shots_map[int(seg['ordinal'])].append({
                        'segment_frames': [lo - s0, hi - s0],
                        'base_frames': [lo, hi],
                        'source_frames': [sa, sb],
                        'class': shot.get('class', 'other'),
                    })

    reuse_segments = []
    for seg in base.get('segments', []):
        ord_i = int(seg['ordinal'])
        s0, s1 = int(seg['frames'][0]), int(seg['frames'][1])
        shots_list = seg_shots_map.get(ord_i, [])
        cuts = sorted({sh['segment_frames'][0] for sh in shots_list if sh['segment_frames'][0] > 0})
        reuse_segments.append({
            'ordinal': ord_i,
            'frames': s1 - s0,
            'base_frames': [s0, s1],
            'scene_cuts': cuts,
            'shots': shots_list,
        })

    # 2. Protected audio events (laughter, applause, unsubtitled & subtitled Tibetan recitation, embedded video, interaction)
    protected_events = []
    seen_protected = {}
    ending_applause = {'status': 'unknown', 'frame': None, 'evidence': ''}

    def _add_protected_event(ev):
        key = (int(ev['ordinal']), tuple(ev['segment_frames']), str(ev['kind']))
        if key in seen_protected:
            existing = seen_protected[key]
            for fk in ('source_frames', 'source_cue_ids', 'restore_mode', 'evidence_ref'):
                if not existing.get(fk) and ev.get(fk):
                    existing[fk] = ev[fk]
            if existing.get('has_subtitle') is False and ev.get('has_subtitle') is True:
                existing['has_subtitle'] = True
            return
        seen_protected[key] = ev
        protected_events.append(ev)

    for gap in (rough.get('no_dub_gaps') or []):
        tf = gap.get('timeline_frames')
        if not (isinstance(tf, list) and len(tf) == 2):
            continue
        ba = _map_axis02_to_base(tf[0], padding)
        bb = _map_axis02_to_base(tf[1], padding, side='before')
        kind = str(gap.get('kind') or gap.get('protected_audio_kind') or 'no_dub_gap')
        for seg in base.get('segments', []):
            s0, s1 = int(seg['frames'][0]), int(seg['frames'][1])
            lo, hi = max(ba, s0), min(bb, s1)
            if hi > lo:
                _add_protected_event({
                    'kind': kind,
                    'ordinal': int(seg['ordinal']),
                    'segment_frames': [lo - s0, hi - s0],
                    'axis02_frames': [int(tf[0]), int(tf[1])],
                    'has_subtitle': bool(gap.get('has_subtitle', False)),
                    'restore_mode': gap.get('restore_mode') or ('replace_av_keep_subtitle' if gap.get('has_subtitle') else 'restore_av_no_dub'),
                    'source_cue_ids': list(gap.get('source_cue_ids') or []),
                    'evidence_ref': str(gap.get('evidence_ref') or ''),
                })
        if 'applause' in kind.lower() and total_axis02 > 0 and int(tf[1]) >= total_axis02 - 600:
            ending_applause = {
                'status': 'applause',
                'frame': int(tf[0]),
                'base_frame': ba,
                'evidence': f'rough-cut verified ending applause at axis02 [{tf[0]}, {tf[1]})',
            }

    # Unsubtitled chanting / protected audio actions saved on rough delivery or anchors.json
    from resolve_course import load_protected_chanting_actions
    chanting_rows = load_protected_chanting_actions(run, mode='frozen')
    require(not rough.get('protected_audio_actions') or rough['protected_audio_actions']==chanting_rows,
            '粗剪保护动作与冻结计划不符')
    for row in chanting_rows:
        af = row.get('axis02_frames') or row.get('timeline_frames') or row.get('timeline_range')
        if not (isinstance(af, list) and len(af) == 2):
            continue
        ba = _map_axis02_to_base(af[0], padding)
        bb = _map_axis02_to_base(af[1], padding, side='before')
        has_sub = bool(row.get('has_subtitle', False))
        kind = str(row.get('protected_audio_kind') or row.get('kind') or 'mantra')
        for seg in base.get('segments', []):
            s0, s1 = int(seg['frames'][0]), int(seg['frames'][1])
            lo, hi = max(ba, s0), min(bb, s1)
            if hi > lo:
                _add_protected_event({
                    'kind': kind,
                    'ordinal': int(seg['ordinal']),
                    'segment_frames': [lo - s0, hi - s0],
                    'axis02_frames': [int(af[0]), int(af[1])],
                    'source_frames': list(row.get('source_frames') or []),
                    'has_subtitle': has_sub,
                    'restore_mode': row.get('restore_mode') or ('replace_av_keep_subtitle' if has_sub else 'restore_av_no_dub'),
                    'source_cue_ids': list(row.get('source_cue_ids') or []),
                    'evidence_ref': str(row.get('evidence_ref') or ''),
                })

    # Also include subtitled Tibetan recitation / protected inserts if registered on disk
    prot_inserts_path = run / 'protected-inserts.json'
    if prot_inserts_path.is_file():
        from aux_media import protected_insert_rows
        for row in protected_insert_rows(run, load(rough['anchor_snapshot'])):
            af = row.get('axis02_frames') or row.get('timeline_frames') or row.get('timeline_range')
            if not (isinstance(af, list) and len(af) == 2):
                continue
            ba = _map_axis02_to_base(af[0], padding)
            bb = _map_axis02_to_base(af[1], padding, side='before')
            has_sub = bool(row.get('has_subtitle', False))
            for seg in base.get('segments', []):
                s0, s1 = int(seg['frames'][0]), int(seg['frames'][1])
                lo, hi = max(ba, s0), min(bb, s1)
                if hi > lo:
                    _add_protected_event({
                        'kind': str(row.get('protected_audio_kind') or row.get('kind') or 'protected_insert'),
                        'ordinal': int(seg['ordinal']),
                        'segment_frames': [lo - s0, hi - s0],
                        'axis02_frames': [int(af[0]), int(af[1])],
                        'source_frames': list(row.get('source_frames') or []),
                        'has_subtitle': has_sub,
                        'restore_mode': row.get('restore_mode') or ('replace_av_keep_subtitle' if has_sub else 'restore_av_no_dub'),
                        'source_cue_ids': list(row.get('source_cue_ids') or []),
                        'evidence_ref': str(row.get('evidence_ref') or ''),
                    })

    # 3. Speaker change frames (for fine-edit 5.3 A1 volume checks)
    speaker_changes = []
    if scope_path.is_file() and edit:
        scope_doc = load(scope_path)
        prev_sp = None
        for turn in (scope_doc.get('turns') or []):
            if turn.get('action') == 'delete':
                continue
            sp = tuple(turn.get('actual_speakers') or [turn.get('speaker') or 'unknown'])
            if prev_sp is not None and sp != prev_sp:
                a02 = mapped(int(turn['start']), deleted)
                ba = _map_axis02_to_base(a02, padding)
                for seg in base.get('segments', []):
                    s0, s1 = int(seg['frames'][0]), int(seg['frames'][1])
                    if s0 <= ba < s1:
                        speaker_changes.append({
                            'ordinal': int(seg['ordinal']),
                            'segment_frame': ba - s0,
                            'base_frame': ba,
                            'from_speaker': list(prev_sp),
                            'to_speaker': list(sp),
                        })
                        break
            prev_sp = sp

    return {
        'schema': 'rough-cut-reuse-v1',
        **({'content_route': route, 'policy_digest': route['policy_digest']} if route else {}),
        'content_profile': {
            **({'content_route': route, 'policy_digest': route['policy_digest']} if route else {}),
            'video_category': routed['category'],
            'video_subprofile': routed['subprofile'],
            'difficulty_tier': routed['difficulty_tier'],
            'ending_applause': ending_applause,
        },
        'segments': reuse_segments,
        'protected_audio_events': protected_events,
        'speaker_change_frames': speaker_changes,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('course','run','request','status-json'):
        p.add_argument('--'+name,type=Path,required=name in ('course','request'))
    p.add_argument('--new-base', action='store_true', help='Create an immutable handoff for the registered upload plan')
    p.add_argument('--api-account',help='Explicit account for the configured HeyGen API key')
    p.add_argument('--polls',type=int,choices=range(1,4),default=1)
    a=p.parse_args()
    require(bool(a.status_json)!=bool(a.api_account),'选择 OAuth 状态回执或 API key 查询')
    run = a.run or course_run_directory(load(a.course))
    result=receive(a.course,run,a.request,a.status_json,a.api_account,a.polls,versioned=a.new_base)
    if result.get('status') == 'handoff-ready' or (a.new_base and result.get('status') == 'already-handed-off'):
        from scheduler_prompt import prompt
        result = prompt(result, a.course, 'heygen_returned', workdir=run.parent)
    print(json.dumps(result,ensure_ascii=False))


if __name__ == '__main__':
    # LV_OBSERVABILITY_V1
    from observability import traced_cli
    traced_cli(main, 'heygen_return.py')
