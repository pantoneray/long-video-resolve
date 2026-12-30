#!/usr/bin/env python3
"""Bridge pinned local team CTC tools to raw acoustic SRT and bound evidence."""
from argparse import ArgumentParser
from datetime import timedelta
from decimal import Decimal,ROUND_FLOOR
from difflib import SequenceMatcher
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import wave

from fine_platform import file_lock

TIMING=re.compile(r'(?m)^(\d{2,}:\d{2}:\d{2},\d{3})([ \t]*-->[ \t]*)(\d{2,}:\d{2}:\d{2},\d{3})')

def sha(path):
 with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()

def write(path,data):
 path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
 raw=(json.dumps(data,ensure_ascii=False,indent=2)+'\n').encode('utf-8')
 with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as out:out.write(raw);temp=Path(out.name)
 os.replace(temp,path)

def milliseconds(value):
 if isinstance(value,bool):raise ValueError('Invalid raw acoustic timestamp')
 number=Decimal(str(value))
 if not number.is_finite() or number<0:raise ValueError('Invalid raw acoustic timestamp')
 return int((number*1000).to_integral_value(rounding=ROUND_FLOOR))

def raw_srt(original,display,audit):
 """Discard the team's midpoint display timing while retaining original UTF-8 text/IDs."""
 import srt
 source=original.decode('utf-8-sig');cues=list(srt.parse(source,ignore_errors=False))
 shown=list(srt.parse(display.decode('utf-8-sig'),ignore_errors=False))
 signature=lambda rows:[(x.index,x.content,x.proprietary) for x in rows]
 if signature(cues)!=signature(shown):raise ValueError('Team tool changed subtitle IDs, order or text')
 if audit.get('input_timestamps_used') is not False or audit.get('reference_used') is not False:
  raise ValueError('Team audit does not establish acoustic-only generation')
 policy=audit.get('display_policy',{})
 if policy.get('strategy') not in ('gap-midpoint','hold-to-next-start'):raise ValueError('Unrecognized team display policy')
 rows=audit.get('cues');matches=list(TIMING.finditer(source))
 identifiers=re.findall(r'(?m)^([0-9]+)[ \t]*\r?\n(?=\d{2,}:\d{2}:\d{2},\d{3}[ \t]*-->)',source)
 if not isinstance(rows,list) or len(rows)!=len(cues) or len(matches)!=len(cues) or len(identifiers)!=len(cues):raise ValueError('Missing per-cue acoustic audit')
 duration=milliseconds(audit['audio_seconds']);previous=0;pieces=[];cursor=0;raw=[]
 for cue,shown_cue,row,match,ident in zip(cues,shown,rows,matches,identifiers,strict=True):
  if str(row.get('index'))!=str(cue.index) or 'raw_start' not in row or 'raw_end' not in row:
   raise ValueError('Audit cue identity/raw acoustic timestamps missing')
  start,end=milliseconds(row['raw_start']),milliseconds(row['raw_end'])
  if not 0<=previous<=start<end<=duration:raise ValueError('Raw acoustic intervals invalid, overlapping or outside audio')
  # Confirm the audit really describes the display file from this invocation.
  if abs(milliseconds(row['start'])-shown_cue.start//timedelta(milliseconds=1))>1 or abs(milliseconds(row['end'])-shown_cue.end//timedelta(milliseconds=1))>1:
   raise ValueError('Team display SRT and audit timing disagree')
  pieces.extend([source[cursor:match.start()],srt.timedelta_to_srt_timestamp(timedelta(milliseconds=start)),
                 match[2],srt.timedelta_to_srt_timestamp(timedelta(milliseconds=end))])
  cursor=match.end();previous=end;raw.append({'cue_id':ident,'start_ms':start,'end_ms':end})
 pieces.append(source[cursor:]);result=''.join(pieces)
 if signature(list(srt.parse(result)))!=signature(cues):raise ValueError('Adapter changed subtitle structure')
 return result.encode('utf-8'),raw

def energy_near(samples,rate,start,end):
 import numpy as np
 audio=np.frombuffer(samples,dtype='<i2')
 left=max(0,int((start-.25)*rate));right=min(len(audio),int((end+.25)*rate))
 peak=float(np.max(np.abs(audio[left:right].astype(np.float64))))/32768 if right>left else 0
 threshold=max(10**(-55/20),peak*10**(-32/20))
 def active(t):
  a=max(0,int((t-.12)*rate));b=min(len(audio),int((t+.12)*rate))
  window=audio[a:b].astype(np.float64)/32768
  rms=float(np.sqrt(np.mean(window**2))) if b>a else 0
  return {'nearby_rms_dbfs':20*math.log10(max(rms,1e-12)), 'above_local_threshold':rms>=threshold}
 return {'start':active(start),'end':active(end)}

def checkpoints(audit,observations,raw,audio):
 with wave.open(str(audio),'rb') as pcm:
  if (pcm.getnchannels(),pcm.getsampwidth(),pcm.getframerate())!=(1,2,16000):raise ValueError('Expected 16k mono PCM WAV')
  samples=pcm.readframes(pcm.getnframes());rate=pcm.getframerate()
 observed={str(r['index']):r for r in observations.get('cues',[])};result={}
 for name,i in [('head',0),('middle',len(raw)//2),('tail',len(raw)-1)]:
  row=audit['cues'][i];interval=raw[i];energy=energy_near(samples,rate,interval['start_ms']/1000,interval['end_ms']/1000)
  if observed:
   lexical=observed.get(str(row['index']),{});ratio=lexical.get('greedy_text_match_ratio',0)
  else:
   expected=row.get('normalized_'+audit.get('language','indonesian'),'').replace(' ','')
   decoded=audit.get('greedy_diagnostic_text','').replace(' ','')
   if expected and expected in decoded:ratio=1.0
   elif expected and decoded:
    m=SequenceMatcher(None,expected,decoded,autojunk=False).find_longest_match()
    ratio=m.size/len(expected)
   else:ratio=0.0
   lexical={'method':'unconstrained-greedy-transcript-overlap','ratio':ratio}
  score=row.get('mean_token_log_probability',float('-inf'));flags=row.get('review_flags',[])
  matched=ratio>=.8 and score>=-2 and not flags and all(v['above_local_threshold'] for v in energy.values())
  result[name]={'cue_id':interval['cue_id'],'matched':matched,
   'evidence':f'raw audit; unconstrained greedy match={ratio:.3f}; token score={score:.3f}; local PCM energy checked; machine checkpoint, not human review',
   'greedy':lexical,'energy':energy,'review_flags':flags,'mean_token_log_probability':score,
   'raw_interval_ms':[interval['start_ms'],interval['end_ms']]}
 return result

def run(args):
 cfg=json.loads(args.runtime.read_text(encoding='utf-8'));root=Path(cfg['source_root'])
 for relative,expected in cfg['source_files'].items():
  if sha(root/relative)!=expected:raise ValueError('Pinned team source changed: '+relative)
 if cfg['language_code']!=args.language_code:raise ValueError('Adapter language mismatch')
 args.aligned.parent.mkdir(parents=True,exist_ok=True)
 if len({x.resolve() for x in [args.audio,args.target,args.aligned,args.report]})!=4:raise ValueError('Inputs/outputs must be distinct paths')
 env=os.environ.copy();env.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_DATASETS_OFFLINE='1',
    HF_HUB_DISABLE_XET='1',TOKENIZERS_PARALLELISM='false',PYTHONUTF8='1',PYTHONDONTWRITEBYTECODE='1')
 if not cfg.get('bundled') or cfg['model_group'] in ('omni','swedish'):
  env['HF_HUB_CACHE']=str(Path(cfg['model_folder']).parents[2])
 with file_lock(cfg['inference_lock'],wait=bool(cfg.get('bundled')),timeout=14400,error_cls=BlockingIOError):
  with tempfile.TemporaryDirectory(prefix='.team-ctc-',dir=args.aligned.parent) as temp:
   temp=Path(temp);shown=temp/'team-display.srt';audit_path=temp/'team-audit.json';observed=temp/'observations.json'
   command=[sys.executable,str(Path(__file__).with_name('team_ctc_worker.py')),'--runtime',str(args.runtime),
    '--media',str(args.audio),'--srt',str(args.target),'--output',str(shown),'--audit',str(audit_path),'--observations',str(observed)]
   subprocess.run(command,env=env,stdin=subprocess.DEVNULL,check=True,timeout=cfg.get('timeout',14400))
   audit=json.loads(audit_path.read_text(encoding='utf-8'));obs=json.loads(observed.read_text(encoding='utf-8'))
   if audit.get('model_id')!=cfg['model']['repo'] or audit.get('model_revision')!=cfg['model']['revision']:
    raise ValueError('Team audit/model revision mismatch')
   aligned,raw=raw_srt(args.target.read_bytes(),shown.read_bytes(),audit)
   checks=checkpoints(audit,obs,raw,args.audio)
   report={'schema':1,'method':'acoustic','language_code':args.language_code,
    'audio_sha256':sha(args.audio),'target_sha256':sha(args.target),'aligned_sha256':hashlib.sha256(aligned).hexdigest(),
    'output_timing':'raw-acoustic','display_policy_applied':False,'checkpoints':checks,
    'status':'acoustic-checkpoints-pass' if all(x['matched'] for x in checks.values()) else 'needs-acoustic-review',
    'raw_intervals':raw,'team_audit':audit,'greedy_observations':obs,
    **({'bundled_source_sha256':cfg['bundled_source_sha256']} if cfg.get('bundled') else {'source_zip_sha256':cfg['source_zip_sha256']}),'runtime_sha256':sha(args.runtime),
    'adapter_sha256':sha(__file__),'worker_sha256':sha(Path(__file__).with_name('team_ctc_worker.py')),
    'human_reviewed':False,'sample_accuracy_verified':False,
    'raw_timing_provenance':{'fields':['raw_start','raw_end'],'team_display_policy':audit['display_policy'],
                             'discarded_display_sha256':sha(shown),'team_audit_sha256':sha(audit_path)}}
   args.aligned.write_bytes(aligned);write(args.report,report)
   print(json.dumps({'status':report['status'],'raw_aligned':str(args.aligned),'report':str(args.report)}))

def main():
 p=ArgumentParser(description=__doc__)
 for key in ['runtime','audio','target','aligned','report']:p.add_argument('--'+key,type=Path,required=True)
 p.add_argument('--language-code',required=True);a=p.parse_args()
 try:run(a)
 except Exception as exc:
  write(a.report,{'schema':1,'status':'adapter-failed','language_code':a.language_code,
                  'error_type':type(exc).__name__,'error':str(exc),'output_timing':'not-adopted'})
  raise

if __name__=='__main__':main()
