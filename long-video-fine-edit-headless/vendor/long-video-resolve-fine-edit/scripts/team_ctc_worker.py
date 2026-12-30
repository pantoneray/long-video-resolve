#!/usr/bin/env python3
"""Run an unchanged team language CLI, observing unconstrained greedy CTC tokens."""
from argparse import ArgumentParser
from difflib import SequenceMatcher
import json
from pathlib import Path
import subprocess
import sys
import unicodedata
import re


def main():
 p=ArgumentParser();p.add_argument('--runtime',type=Path,required=True)
 p.add_argument('--media',type=Path,required=True);p.add_argument('--srt',type=Path,required=True)
 p.add_argument('--output',type=Path,required=True);p.add_argument('--audit',type=Path,required=True)
 p.add_argument('--observations',type=Path,required=True);a=p.parse_args()
 cfg=json.loads(a.runtime.read_text(encoding='utf-8'))
 directory=Path(cfg['source_root'])/cfg['directory']
 if cfg['model_group'] in ('indonesian','polish','arabic'):
  subprocess.run([sys.executable,str(directory/'script/align_srt.py'),'--media',str(a.media),
   '--srt',str(a.srt),'--output',str(a.output),'--audit-output',str(a.audit),'--model',cfg['model_folder'],
   '--threads','8','--ffmpeg',cfg['ffmpeg']],check=True,timeout=cfg.get('timeout',14400))
  # The XLSR tool already records an unconstrained greedy transcript.
  a.observations.write_text(json.dumps({'method':'team-greedy-transcript','extra_inference':False}),encoding='utf-8')
  return
 sys.path.insert(0,cfg['source_root'] if cfg.get('bundled') else str(directory/'runtime'))
 from ctc_languages import cli
 from ctc_languages.models import AcousticModel
 import numpy as np
 captured={}
 prepare=cli.prepare_all
 def observe_prepare(*args,**kwargs):
  value=prepare(*args,**kwargs);captured['sequence'],captured['ranges']=value[:2]
  return value
 cli.prepare_all=observe_prepare
 emissions=AcousticModel.emissions
 def observe_emissions(self,*args,**kwargs):
  result=emissions(self,*args,**kwargs)
  labels=np.asarray(args[1]);greedy=result[3]
  captured['greedy']=[int(labels[int(x)]) if x>=0 else -1 for x in greedy]
  captured['times']=result[1]
  captured['decode']=self.tokenizer.decode
  captured['blank']=self.blank
  return result
 AcousticModel.emissions=observe_emissions
 extra=['--alignment-mode',cfg['alignment_mode']] if cfg.get('alignment_mode') else []
 cli.main(cfg['directory'],['--media',str(a.media),'--srt',str(a.srt),'--output',str(a.output),
  '--audit-output',str(a.audit),'--offline','--threads','8','--ffmpeg',cfg['ffmpeg'],*extra])
 audit=json.loads(a.audit.read_text(encoding='utf-8'));rows=[]
 times=captured['times'];greedy=captured['greedy']
 for cue,bounds in zip(audit['cues'],captured['ranges'],strict=True):
  want=captured['sequence'][bounds[0]:bounds[1]]
  frame_ids=np.flatnonzero((times>=cue['raw_start']-.02)&(times<=cue['raw_end']+.02))
  collapsed=[];last=None
  for i in frame_ids:
   token=greedy[i]
   if token!=last and token!=captured['blank']:collapsed.append(token)
   last=token
  ratio=SequenceMatcher(None,want,collapsed,autojunk=False).ratio()
  def decode(ids):
   chunks=[];run=[]
   for token in ids:
    if token<0:
     if run:chunks.append(captured['decode'](run,group_tokens=False) if cfg['model_group']=='swedish' else captured['decode'](run));run=[]
     chunks.append('�')
    else:run.append(token)
   if run:chunks.append(captured['decode'](run,group_tokens=False) if cfg['model_group']=='swedish' else captured['decode'](run))
   return ''.join(chunks)
  normalize=lambda text:''.join(c for c in unicodedata.normalize('NFC',text).casefold()
                              if not c.isspace() and not unicodedata.category(c).startswith('P'))
  expected_text=decode(want);greedy_text=decode(collapsed)
  text_ratio=SequenceMatcher(None,normalize(expected_text),normalize(greedy_text),autojunk=False).ratio()
  rows.append({'index':cue['index'],'greedy_token_match_ratio':ratio,
               'greedy_text_match_ratio':text_ratio,'expected_normalized_text':expected_text,'greedy_normalized_text':greedy_text,
               'expected_token_count':len(want),'greedy_token_count':len(collapsed),
               'unexpected_greedy_tokens':collapsed.count(-1)})
 a.observations.write_text(json.dumps({'method':'unconstrained-greedy-vs-forced-tokens',
   'extra_inference':False,'cues':rows},ensure_ascii=False,indent=2),encoding='utf-8')


if __name__=='__main__':main()
