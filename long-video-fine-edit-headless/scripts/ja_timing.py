"""Japanese pre-read estimates from full hiragana readings and original intervals."""
import argparse
import json
import math
import unicodedata
from pathlib import Path

def estimate(rows):
    result=[]
    for row in rows:
        kind=row.get('kind','speech')
        if kind in ('藏文传承','饮水'):
            a,b=row['start_seconds'],row['end_seconds']
            if not (math.isfinite(a) and math.isfinite(b) and 0<=a<b):
                raise ValueError('原声区间需满足 0 ≤ 起点 < 终点')
            result.append(dict(kind=kind,start_seconds=a,end_seconds=b,seconds=b-a))
            continue
        if kind!='speech':
            raise ValueError('未知段落类型')
        reading=unicodedata.normalize('NFC',row['hiragana'])
        chars=''.join(ch for ch in reading if not ch.isspace() and not unicodedata.category(ch).startswith('P'))
        if not chars or any(not ('ぁ'<=ch<='ゖ' or ch in 'ゝゞー') for ch in chars):
            raise ValueError('请提供整段平假名读音，汉字、数字、片假名须先转写并核对读音')
        result.append(dict(kind=kind,count=len(chars),seconds=len(chars)/7))
    return dict(segments=result,total_seconds=math.fsum(x['seconds'] for x in result),
                status='待整段自然试读，核对手势、笑点和低头看书处的关键语义。')
if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input',type=Path)
    args=parser.parse_args()
    print(json.dumps(estimate(json.loads(args.input.read_text(encoding='utf-8-sig'))),ensure_ascii=False,indent=2))
