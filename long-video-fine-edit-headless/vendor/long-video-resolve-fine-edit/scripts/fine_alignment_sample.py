"""Exercise the unified align adapter on local samples without a course or Resolve."""
from datetime import datetime,timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import wave

from course_plan import load,require,sha
from course_runner import run_lock
from course_workflow import write
from delivery_plan import bound_file,record
from subtitles import accept_alignment,parse
from fine_subtitle_display import POLICY, POLICY_RULE, time_display
from fine_subtitle_pauses import detect_pauses


def validate_raw_contract(config,report,aligned):
    if config.get('output_timing')!='raw-acoustic':return
    require(report.get('output_timing')=='raw-acoustic' and report.get('display_policy_applied') is False
            and report.get('aligned_sha256')==hashlib.sha256(aligned).hexdigest(),
            '团队适配器未提供绑定本版的原始声学时间，禁止对显示版重复留缝')
    rows=parse(aligned).cues;proof=report.get('raw_intervals',[])
    require(len(rows)==len(proof) and all(p.get('cue_id')==c.id and p.get('start_ms')==c.start
            and p.get('end_ms')==c.end for p,c in zip(proof,rows,strict=True)),
            '适配器声学审计与输出逐条编号或时间不一致')
    origin=report.get('raw_timing_provenance',{})
    require(origin.get('fields')==['raw_start','raw_end'] and isinstance(report.get('team_audit'),dict),
            '缺少原始声学区间的团队审计来源')


def sample_alignment(manifest_path,output,registry_path,explicit_config=None):
    manifest=load(manifest_path);code=manifest['language_code']
    require(manifest.get('schema')==1 and code in ('my','tr','ta','he','uk','it','id','mg','mn','de','fr','sv','ar','hi','yue','pl','ja','ru','es','pt'),
            '无效的同语种测试清单')
    media=bound_file(manifest['media']);target=bound_file(manifest['srt'])
    if explicit_config:
        config_path=explicit_config
    else:
        registry=load(registry_path)
        entry=registry['languages'][code]
        config_path=bound_file(entry['config'])
    config=load(config_path)
    require(config['language_code']==code and config['method']=='acoustic','样例与配置语种不符')
    output=output.resolve();output.mkdir(parents=True,exist_ok=True)
    require(not (media.is_relative_to(output) or target.is_relative_to(output)),
            '测试输出目录须独立于输入文件')
    with run_lock(output/'.sample-align.lock',wait=False):
        require(not (output/'result.json').exists(),'测试目录已有回执；使用新的测试运行目录')
        audio=output/'sample-16k.wav';aligned=output/'raw-acoustic.srt';report_path=output/'acoustic-evidence.json'
        log=output/'adapter.log'
        from fine_edit import run_alignment_tool
        run_alignment_tool(['ffmpeg','-nostdin','-v','error','-i',str(media),'-map','0:a:0','-vn','-ac','1',
                            '-ar','16000','-c:a','pcm_s16le',str(audio)],log,'样例音频解码',600)
        variables={'{audio}':str(audio),'{target}':str(target),'{aligned}':str(aligned),'{report}':str(report_path),'{language_code}':code}
        command=[]
        for arg in config['argv']:
            for key,value in variables.items():arg=arg.replace(key,value)
            command.append(arg)
        result={'schema':1,'language_code':code,'media':record(media),'srt':record(target),
                'config':record(config_path),'manifest':record(manifest_path),'status':'pending',
                'dependencies_loaded':True,'model_loaded':False,'unified_entry_ran':False,
                'unified_entry_test_passed':False,'accuracy_verified':False,
                'no_course_write':True,'no_resolve_connection':True}
        try:
            run_alignment_tool(command,log,'团队 CTC 样例',config.get('timeout',14400))
            evidence=load(report_path);raw=aligned.read_bytes()
            with wave.open(str(audio),'rb') as pcm:duration_ms=pcm.getnframes()*1000//pcm.getframerate()
            accept_alignment(target.read_bytes(),raw,duration_ms)
            validate_raw_contract(config,evidence,raw)
            require(evidence['audio_sha256']==sha(audio) and evidence['target_sha256']==sha(target),'测试核验报告串输入')
            points=evidence.get('checkpoints',{})
            require(set(points)=={'head','middle','tail'},'缺首中尾实音检查')
            rows=parse(raw).cues
            require([points[k]['cue_id'] for k in ('head','middle','tail')]==[rows[i].id for i in (0,len(rows)//2,-1)],
                    '首中尾检查未对应当前字幕')
            display=output/'display-once.srt'
            pauses=detect_pauses(audio,output/'subtitle-pauses.log')
            pause_path=output/'subtitle-pauses.json'
            write(pause_path,pauses)
            decisions=[]
            display.write_bytes(time_display(raw,duration_ms,'1000',duration_ms,
                                pause_evidence=pauses,decisions=decisions))
            result.update(model_loaded=True,unified_entry_ran=True,raw=record(aligned),report=record(report_path),
                          display=record(display),display_passes=1,checkpoints=points,
                          display_policy=POLICY,display_rule=POLICY_RULE,pause_evidence=record(pause_path),
                          display_decisions=decisions,
                          acoustic_checkpoints_passed=all(x['matched'] for x in points.values()),cue_count=len(rows))
            if manifest.get('reference'):
                reference=bound_file(manifest['reference'])
                require(not reference.samefile(target) and not reference.is_relative_to(output) and manifest.get('reference_timing')=='raw-acoustic'
                        and manifest.get('reference_evidence'),'需要独立、同版的实际声学参考，不能用显示版比较开口')
                wanted=parse(reference.read_bytes()).cues
                require(all(c.end<=duration_ms for c in wanted),'声学参考超出本版样例音频范围')
                require([(c.id,c.lines) for c in rows]==[(c.id,c.lines) for c in wanted],'参考与样例正文、编号或顺序不同')
                errors=[{'cue_id':a.id,'start_delta_ms':a.start-b.start,'end_delta_ms':a.end-b.end} for a,b in zip(rows,wanted,strict=True)]
                accurate=all(abs(row[key])<500 for row in errors for key in ('start_delta_ms','end_delta_ms'))
                result.update(reference=record(reference),endpoint_errors=errors,accuracy_verified=accurate,
                    unified_entry_test_passed=accurate and result['acoustic_checkpoints_passed'])
                result['status']='verified-local' if result['unified_entry_test_passed'] else 'pending-failed-sample'
                result['missing']=[] if result['unified_entry_test_passed'] else ['same-version raw acoustic boundary check failed']
            else:
                missing=['independently checked raw acoustic boundary reference']
                if not result['acoustic_checkpoints_passed']:
                    missing.append('machine acoustic checkpoint needs review: '+','.join(k for k,v in points.items() if not v['matched']))
                result.update(status='pending-no-independent-reference',missing=missing)
        except (ValueError,OSError,subprocess.SubprocessError) as exc:
            result.update(status='pending-sample-failed',error=str(exc))
        result['time']=datetime.now(timezone.utc).isoformat();write(output/'result.json',result)
        # A machine run or score alone cannot promote a local registration.
        if result['unified_entry_test_passed'] and not explicit_config:
            require(load(registry_path)==registry,'测试期间本机登记已改变，不覆盖')
            entry.update(status='verified-local',evidence=str(output/'result.json'),validation=record(output/'result.json'))
            entry['installation'].update(unified_entry_test_passed=True,accuracy_verified=True,missing=[])
            write(registry_path,registry)
        return result
