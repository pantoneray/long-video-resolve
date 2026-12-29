"""Render offline reference captions only in a named, empty Resolve test project."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import hashlib
import json
import time
from PIL import Image
from fine_review_resolve import load_sdk_runtime, comparison_styles
from fine_resolve_subtitle_regions import native_bindings, verify_fonts, write_regions, verify_regions
from fine_runtime import require


def run(project_name, out):
    from resolve_course import sdk, sdk_lock, sdk_uncertainty_path
    root = Path(__file__).resolve().parents[1]
    sample = 'assets/native-19.json'
    raw = (root/sample).read_bytes()
    package = json.loads((root/'PACKAGE.json').read_bytes())
    require(hashlib.sha256(raw).hexdigest() == package['files'][sample], '原生样本文件不符')
    inputs = json.loads(raw)
    styles = {code:comparison_styles(code)[0] for code in inputs}
    faces = [s for rows in styles.values() for s in rows]
    with ExitStack() as stack, sdk_lock():
        require(not sdk_uncertainty_path().exists(),'Resolve SDK 状态待核对')
        load_sdk_runtime(stack)
        resolve = sdk()
        version = resolve.GetVersionString()
        manager = resolve.GetProjectManager()
        project = manager.GetCurrentProject()
        require(project_name.startswith('Native-19-QA-') and project and project.GetName()==project_name,
                '只允许在当前打开的 Native-19-QA- 开头的独立空白测试工程中校验')
        uid = project.GetUniqueId()
        pool = project.GetMediaPool()
        folder = pool.GetRootFolder()
        require(not project.GetTimelineCount() and not project.GetRenderJobList()
                and not folder.GetClipList() and not folder.GetSubFolderList(), '工程不为空')
        require([project.GetSetting(k) for k in ('timelineResolutionWidth','timelineResolutionHeight')]
                == ['1920','1080'], '请用 1920×1080 的独立空白工程')
        verify_fonts(resolve, faces, native_bindings(faces))

        def idle():
            require(manager.GetCurrentProject().GetUniqueId()==uid and not project.IsRenderingInProgress(),
                    '工程切换或已有渲染任务')

        out.mkdir(parents=True, exist_ok=False)
        idle()
        require(project.SetSetting('timelineFrameRate','25') and project.SetSetting('limitSubtitleCPL','100'),
                '测试工程无法设置帧率和字幕行长')
        Image.new('RGB',(1920,1080),'#202631').save(out/'blank.png')
        base = pool.CreateTimelineFromClips('Native-19',pool.ImportMedia([str(out/'blank.png')]))
        require(base and base.SetStartTimecode('00:00:00:00') and base.GetEndFrame()>=12, '底板无效')
        if not base.GetTrackCount('subtitle'):
            require(base.AddTrack('subtitle'), '无法添加 ST1')
        source = out/'base.drt'
        require(base.Export(str(source),resolve.EXPORT_DRT), '无法导出空白轨')
        result = {'version':version,'frames':{}}
        for code, row in inputs.items():
            idle()
            target = out/(code+'.drt')
            cues = [dict(cue_id='1',start=0,end=12,lines=row['lines'])]
            write_regions(source,target,cues,styles[code],(1920,1080),resolve_version=version)
            tl = pool.ImportTimelineFromFile(str(target))
            require(tl and tl.GetIsTrackEnabled('subtitle',1), '未加载原生轨 '+code)
            if project.GetCurrentTimeline().GetUniqueId()!=tl.GetUniqueId():
                require(project.SetCurrentTimeline(tl),'未能定位测试时间线')
            readback = out/(code+'-readback.drt')
            require(tl.Export(str(readback),resolve.EXPORT_DRT),'无法回读字幕轨')
            verify_regions(readback,cues,styles[code],(1920,1080),resolve_version=version)
            idle()
            dest = out/code
            dest.mkdir()
            require(project.SetCurrentRenderFormatAndCodec('png','RGB8') and project.SetRenderSettings(
                dict(TargetDir=str(dest),CustomName='sample',SelectAllFrames=False,MarkIn=0,MarkOut=0,
                     FormatWidth=1920,FormatHeight=1080,ExportAudio=False,ExportVideo=True,
                     ExportSubtitle=True,SubtitleFormat='BurnIn')), 'PNG 设置失败')
            job = project.AddRenderJob()
            require(job and project.StartRendering(job), '无法开始测试渲染')
            for _ in range(300):
                time.sleep(.2)
                if not project.IsRenderingInProgress():
                    break
            frames = list(dest.glob('*.png'))
            require(project.GetRenderJobStatus(job)['JobStatus']=='Complete' and len(frames)==1,
                    '请检查测试渲染任务 '+code)
            with Image.open(frames[0]) as image:
                require(image.size==(1920,1080),'画幅不符')
                digest=hashlib.sha256(image.convert('RGB').tobytes()).hexdigest()
            match=digest==row['rgb_sha256']
            result['frames'][code]=dict(rgb_sha256=digest,match=match)
            print(code, 'OK' if match else 'DIFFERENT',flush=True)
            (out/'report.json').write_text(json.dumps(result,indent=2),encoding='utf8')
        require(all(r['match'] for r in result['frames'].values()), '存在跨机像素差异，查看 report.json 及原帧')


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project',required=True)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    run(args.project,args.out.resolve())
