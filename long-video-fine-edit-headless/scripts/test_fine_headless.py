"""End-to-end fixture with decoded AV, known synthetic timings, and real FFmpeg renders."""
from pathlib import Path
from contextlib import nullcontext
from tempfile import TemporaryDirectory, gettempdir
from types import SimpleNamespace
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from importlib.util import find_spec

from fine_runtime import Pending, Runtime, obs, load, record, adopt, bound_file
from fine_edit import read_handoff
from resolve_revision import digest, fingerprint
from fine_headless import execute, final_caption_stage, source_reference_stage
from fine_title_pack import load_profile


def make_fixture(root):
    (root/'成品目录').mkdir(parents=True, exist_ok=True)
    course_root=root/'course'
    handoff_dir=course_root/'临时'/'演讲'/'fine-edit'/'蒙语'
    handoff_dir.mkdir(parents=True)
    source=root/'return.mov'
    asset=root/'insert.mov'
    audience=root/'audience.mov'
    def video(out,duration,expression):
        subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i',f'testsrc2=size=320x180:rate=25:duration={duration}',
            '-f','lavfi','-i',f'aevalsrc={expression}:s=48000:d={duration}',
            '-c:v','libx264','-pix_fmt','yuv420p','-c:a','pcm_s32le','-ac','2',str(out)],check=True)
    video(source,6,"if(lt(t,1)+gt(t,5),0.1*sin(2*PI*440*t),if(between(t,2.6,3.4),0.001*sin(2*PI*440*t),0))".replace(',','\\,'))
    video(asset,1,'0.1*sin(2*PI*220*t)')
    subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=red:s=320x180:r=25:d=2',
                    '-c:v','libx264','-pix_fmt','yuv420p',str(audience)],check=True)
    original=root/'rough.mov'
    shutil.copyfile(source,original)
    srt=root/'approved.srt'
    srt.write_text('1\n00:00:00,200 --> 00:00:00,800\nFirst\nSource one\n\n2\n00:00:05,200 --> 00:00:05,800\nLast\nSource two\n\n',encoding='utf-8')
    anchor={'schema':2,'timeline_id':'02','project_id':'fixture','start':0,'end':150,'markers':{}}
    anchor['fingerprint']=fingerprint(anchor)
    anchor_path=root/'anchors.json'; obs.atomic(anchor_path,anchor)
    course={'root':str(course_root),'course':'Test【Fixture】','date':'2017.12.18','content':'演讲','project':'fixture',
            'source':{'rate':'25'},'resolution':[320,180]}
    course_path=root/'course.json';obs.atomic(course_path,course)
    binding={'project':'fixture','content':'演讲','timeline_id':'02','project_id':'fixture'}
    shared=root/'shared.json';obs.atomic(shared,{'binding':binding,'rate':'25','frames':150,
        'segments':[{'ordinal':1,'frames':[0,150],'video':str(original)}]})
    obs.atomic(root/'verified-exports'/'01.json',{'status':'file-checks-passed','binding':binding,
        'ordinal':1,'frames':[0,150],'video':record(original)})
    obs.atomic(root/'return-tasks.json',{'task':{'binding':binding,'ordinal':1,'language':'蒙语','task_id':'a',
        'base_sha256':obs.sha(original),'proofread_project_id':'fixture'}})
    handoff={'schema':2,'status':'ready','binding':binding,'course':record(course_path),'shared_plan':record(shared),
             'anchors':record(anchor_path),'language':'蒙语','language_code':'mn',
             'axis03':{'status':'structural-pass','project_id':'fixture'},
             'audience':[{'media':record(audience),'source_frames':[100,150],'source_rate':'25'}],
             'segments':[{'ordinal':1,'frames':[0,150],'task_id':'a','video':record(source),'srt':record(srt),
                          'video_rate':'25','video_frames':150,'target_line_counts':{'1':1,'2':1},
                          'source_ids_by_cue':{'1':['10'],'2':['20']}}],
             'inserts':[{'event_id':'i','ordinal':1,'before':{'cue_id':'10','frame':75},'after':{'cue_id':'20'},
                         'source_frames':[0,25],'asset_frames':[0,25],'source_rate':'25','media':record(asset),
                         'mode':'insert','components':['video','audio']}]}
    handoff['handoff_id']=digest(handoff)
    handoff_path=handoff_dir/'handoff.json';obs.atomic(handoff_path,handoff)
    from fine_source_reference import original_basis
    from fine_field_audio import scan_items
    original_basis_data = original_basis(handoff,course)
    def mapping(name, kind, source_frames, return_frames, *, event=False):
        a,b=source_frames
        x,y=return_frames
        rough=[75,75] if event else source_frames
        row={'id':name,'kind':kind,'ordinal':1,'source_frames':source_frames,'rough_frames':rough,
             'return_frames':return_frames,'anchors':[{'source_frame':u,'rough_frame':v,'return_frame':w}
                for u,v,w in zip((a,b),rough,(x,y))]}
        if event:
            row.update(event_id=name,return_preserved=False,restore_components=['video','audio'],
                       audio_source_frames=source_frames)
        else:
            row['frame_sync']=True
        proof=root/f'{name}-source-proof.json'
        obs.atomic(proof,{**row,'handoff_id':handoff['handoff_id'],'language':handoff['language'],
            'original':original_basis_data,'video':handoff['segments'][0]['video'],
            'method':'local_source_return_review','evidence':'Synthetic known media only',
            'original_picture_checked':True,'original_audio_checked':True,'return_picture_checked':True,
            'return_audio_checked':True,'frame_sync_verified':not event,
            'source_audio_content_checked':event,'unrelated_source_speech_excluded':event,
            'audio_boundary_evidence':'Fixture event tone only'})
        return {**row,'evidence':record(proof)}
    obs.atomic(handoff_dir/'headless-rc19'/'reviews'/'source-reference.json',
        {'original':original_basis_data,'handoff_id':handoff['handoff_id'],'language':handoff['language'],
         'pieces':[mapping('head','speech',[0,25],[0,25]), mapping('wait','waiting',[25,125],[25,125]),
                   mapping('tail','speech',[125,150],[125,150])],
         'events':[mapping('i','insert',[0,25],[75,75],event=True)]})
    field_items = scan_items(handoff, {'original': original_basis_data})
    obs.atomic(handoff_dir/'headless-rc19'/'reviews'/'field-audio.json',
        {'handoff_id': handoff['handoff_id'], 'marker_axes': [handoff['anchors']],
         'scans': {row['id']: {'media': row['media'], 'frames': row['frames'],
                              'method': 'full_audition', 'includes_overlapping_speech': True,
                              'evidence': 'Known synthetic fixture only', 'candidates': []}
                   for row in field_items}})
    adapter=root/'fixture_adapter.py'
    adapter.write_text("""import sys,json,hashlib,shutil
from pathlib import Path
a,t,o,r=map(Path,sys.argv[1:])
shutil.copyfile(t,o)
sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
report={'method':'acoustic','language_code':'mn','audio_sha256':sha(a),'target_sha256':sha(t),
 'checkpoints':{k:{'cue_id':v,'matched':True,'evidence':'synthetic generated tone fixture only'} for k,v in [('head','1'),('middle','2'),('tail','2')]}}
report.update(output_timing='raw-acoustic',display_policy_applied=False,aligned_sha256=sha(o),
 raw_intervals=[{'cue_id':'1','start_ms':200,'end_ms':800},{'cue_id':'2','start_ms':5200,'end_ms':5800}],
 raw_timing_provenance={'fields':['raw_start','raw_end']},team_audit={'fixture':True})
r.write_text(json.dumps(report),encoding='utf-8')
""",encoding='utf-8')
    config=root/'fixture-config.json';obs.atomic(config,{'language_code':'mn','method':'acoustic','version':'test-fixture-only','output_timing':'raw-acoustic',
        'argv':[sys.executable,str(adapter),'{audio}','{target}','{aligned}','{report}']})
    profile=load_profile('mn')
    profile['language']='蒙语';profile['raster']=[320,180]
    profile['layout'].pop('metadata_alignment',None)
    profile['layout'].pop('left_block_required',None)
    profile.pop('locale_pack',None)
    # Use the same checked font bytes on every smoke-test host.
    from fine_fonts import load_manifest
    manifest_path, manifest = load_manifest()
    face = next(row for row in manifest['faces'] if row['postscript'] == 'ArialMT')
    entry = next(row for row in manifest['files'] if row['id'] == face['file_id'])
    font = bound_file({'path': str(manifest_path.parent / entry['path']), 'sha256': entry['sha256']})
    from PIL import ImageFont
    family,style=ImageFont.truetype(str(font),12).getname()
    for kind,ref in profile['templates'].items():
        raw=Path(ref['path']).read_text(encoding='utf-8')
        raw=re.sub(r'Font = Input \{ Value = "[^"]+"',f'Font = Input {{ Value = "{family}"',raw)
        raw=re.sub(r'Style = Input \{ Value = "[^"]+"',f'Style = Input {{ Value = "{style}"',raw)
        if kind=='chinese_course':
            raw=re.sub(r'StyledText = Input \{ Value = "[^"\n]*[\u4e00-\u9fff][^"\n]*"',
                       'StyledText = Input { Value = "Fixture badge"',
                       raw)
        path=root/(kind+'.setting');path.write_text(raw,encoding='utf-8')
        profile['templates'][kind]=record(path)
        for row in profile['styles'][kind].values():
            row.update(font=family,style=style)
    profile_path=root/'profile.json';obs.atomic(profile_path,profile)
    return handoff_path,config,profile_path,font,family,style


class FineHeadlessTest(unittest.TestCase):
    def test_rc19_delivery_layout_and_approval_destination(self):
        from fine_delivery_headless import delivery_product_dir, delivery_prefix
        with TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            project = workspace/'项目目录'/'课程'
            project.mkdir(parents=True)
            course = {'root': str(project), 'course': '场地【主题】', 'date': '2017-12-18', 'content': '问答'}
            self.assertTrue(delivery_prefix(course, '蒙语').startswith('2017.12.18. 场地【主题】问答-'))
            with self.assertRaises(ValueError):
                delivery_product_dir(course)
            default = workspace/'成品目录'
            default.mkdir()
            self.assertEqual(delivery_product_dir(course), default/'课程')
            other = workspace/'外部输出'
            other.mkdir()
            self.assertEqual(delivery_product_dir(course, {'product_root':str(other)}), other/'课程')
            for invalid in [project, project.parent, project/'成品']:
                invalid.mkdir(exist_ok=True)
                with self.assertRaises(ValueError):
                    delivery_product_dir(course, {'product_root':str(invalid)})

    def test_rc19_content_categories_keep_their_own_flyer_cadence(self):
        from fine_content_category import resolve
        from fine_flying_titles import caption_aligned_schedule
        for category, roles in [('lecture',['target_course','speaker','chinese_course']),
                                ('qa',['target_course','speaker','chinese_course']),
                                ('course',['target_course','speaker','target_course'])]:
            with self.subTest(category=category):
                self.assertEqual(resolve({'binding':{'content':category}})['category'],category)
                clips,_=caption_aligned_schedule(0,480*50,50,[(14999,15100)],category)
                self.assertEqual([x['kind'] for x in clips],roles)
                self.assertEqual([x['frames'] for x in clips],[[0,14999],[14999,18000],[18000,24000]])
        self.assertEqual(resolve({'binding':{'content':'演讲'}},{'content':'问答'})['status'],'category-conflict')
        self.assertEqual(resolve({'binding':{'content':'混合'}})['status'],'needs-segment-categories')

    def test_myanmar_title_second_row_uses_myanmar_mn_for_native_and_latin_dates(self):
        from fine_headless import default_title_profile
        from fine_title_pack import match_pack
        import fine_flying_titles as titles

        pack = match_pack('缅甸语')
        for category, date in [('qa', '၁၃ နိုဝင်ဘာ ၂၀၁၅'), ('qa', '13 Nov 2015'),
                               ('lecture', '၁၃ နိုဝင်ဘာ ၂၀၁၅'), ('course', '2015/11/13')]:
            with self.subTest(category=category, date=date):
                profile = default_title_profile(pack, category, {'date': date})
                raw = titles.templates_for({'language': '缅甸语', 'language_code': 'my'}, profile)
                blocks = titles.kind_blocks(raw['target_course'])
                self.assertEqual(profile['layout']['target_metadata_date_y_offset_px'], 0)
                for i, field in enumerate(('topic', 'venue', 'date'), 1):
                    expected = ('Myanmar Sangam MN', 'Bold') if i == 1 else ('Myanmar MN', 'Regular')
                    for style in (titles.read_inputs(blocks[i][2]), profile['styles']['target_course'][field]):
                        self.assertEqual((style['font'], style['style']), expected)

    def test_myanmar_second_row_shares_baseline_even_with_different_descenders(self):
        from fine_title_headless import Line, fit_block
        import fine_flying_titles as titles
        layout = {'headless_rc19_layout': True, 'locale': 'my', 'content_category': 'qa',
                  'target_metadata_date_y_offset_px': -5,
                  'rc19_left': load(titles.ASSETS.parent / 'layout-constraints.json')['left']}
        fields = {'topic': [Line('ဝါဆေးဒါးတက္ကသိုလ်', 'Myanmar Sangam MN', 42.768, 0, 700)],
                  'venue': [Line('အမေးအဖြေကဏ္ဍ', 'Myanmar MN', 31.616, 0, 400)],
                  'date': [Line('၁၃ နိုဝင်ဘာ ၂၀၁၅', 'Myanmar MN', 31.616, 0, 400)]}
        for bottom in (54, 59, 62):
            def measure(line):
                if line.size > 40:
                    return (32, 32, 32 + 294 + layout['rc19_left']['metadata_min_gap_px'], 70)
                if line.text == fields['date'][0].text:
                    return (32, 33, 182, bottom)
                return (32, 31, 176, 59)
            placements, rows, _ = fit_block('target_course', fields, 1920, 1080, measure, layout)
            label, date = placements[:2]
            self.assertEqual(label[3], date[3])
            self.assertEqual(date[4][3] - label[4][3], bottom - 59)
            self.assertEqual(rows[0][::2], rows[1][::2])

    def test_myanmar_left_card_only_moves_text_by_eight_pixels_at_1080p(self):
        from fine_title_headless import Line, fit_block
        import fine_flying_titles as titles
        geometry = load(titles.ASSETS.parent / 'layout-constraints.json')['left']
        layout = dict(headless_rc19_layout=True, content_category='qa', rc19_left=geometry)
        for scale in (1, 2):
            def measure(line):
                return (32, 32, 32 + len(line.text)*10*scale, 32 + int(line.size))
            fields = {key: [Line(text, 'Myanmar MN', 20*scale, 0, 400)]
                      for key, text in [('topic', 'ABCDEFGHIJKL'), ('venue', 'ABCDE'), ('date', '12345')]}
            def place(locale, kind):
                return fit_block(kind, fields, 1920*scale, 1080*scale, measure, dict(layout, locale=locale))
            original, rows, bar = place('fr', 'target_course')
            moved, moved_rows, moved_bar = place('my', 'target_course')
            self.assertEqual(moved_bar, bar)
            self.assertEqual(moved_rows[-1][3], 811*scale)
            for a, b in zip(original, moved, strict=True):
                self.assertEqual(a[:3], b[:3])
                self.assertEqual(b[3]-a[3], 8*scale)
            self.assertEqual(place('fr', 'chinese_course'), place('my', 'chinese_course'))

    def test_myanmar_mn_render_face_repairs_only_wrapped_descender(self):
        from types import SimpleNamespace
        from fine_body_headless import normalize_myanmar_date_metrics
        for family, stored, expected in [('Myanmar MN', 64213, 1323),
                                         ('Myanmar MN', 900, 900),
                                         ('Myanmar Sangam MN', 64213, 64213)]:
            metrics = SimpleNamespace(usWinDescent=stored, sTypoDescender=-1323)
            for _ in range(2):
                normalize_myanmar_date_metrics({'OS/2': metrics}, family)
                self.assertEqual(metrics.usWinDescent, expected)
                self.assertEqual(metrics.sTypoDescender, -1323)

    def test_myanmar_target_card_enlarges_both_rows_after_size_overrides(self):
        from fine_title_headless import title_size_px
        for category, second in [('qa', 26.347), ('lecture', 22.14)]:
            layout = {'content_category': category, 'locale': 'my'}
            for height in (1080, 2160):
                for key, base, size in [('topic', .033, 35.64), ('venue', .0205, second), ('date', .0205, second)]:
                    self.assertAlmostEqual(title_size_px(base, height, 'target_course', key, layout),
                                           size * 1.2 * height / 1080)
                    for other in ('chinese_course', 'speaker'):
                        self.assertEqual(title_size_px(base, height, other, key, layout), base * height)
                    self.assertEqual(title_size_px(base, height, 'target_course', key, {**layout, 'locale':'fr'}),
                                     base * height)

    def test_qa_long_venue_names_are_source_bound(self):
        from fine_content_category import qa_target_venue, category_text, validate_category_source
        from fine_overlay import qa_display_review

        for short, zh, expected in [('UCLA · États-Unis', '美国加州大学洛杉矶分校（UCLA）',
                                     'Université de Californie à Los Angeles'),
                                    ('BSA · New York, États-Unis', '美国纽约 BSA', 'BSA · New York')]:
            fields = {'venue': short, 'date': '19 nov. 2017', 'title': 'Questions-réponses', 'speaker': 'Khenpo'}
            chinese = {'venue': zh, 'date': '2017/11/19', 'speaker': '索达吉堪布宣讲'}
            source = {'course': {'content':'问答'}, 'language':'法语', 'fields': fields, 'chinese_fields':chinese}
            text = category_text('qa', fields, chinese, language='法语')
            self.assertEqual(text['target_course']['topic'], expected)
            legacy = {**text, 'target_course': {**text['target_course'], 'topic': short.split(' · ')[0]}}
            display = qa_display_review({'translation_source':source, 'text':legacy})
            self.assertEqual(display['text'], text)
            self.assertEqual(qa_display_review(display), display)
            validate_category_source('qa', source, display, require_complete=False)
            self.assertEqual(fields['venue'], short)
            self.assertEqual(qa_target_venue(fields, {'venue':'其他场地'}, '法语'), short.split(' · ')[0])
            override = {**fields, 'venue_long':'Université Exemple · France'}
            self.assertEqual(qa_target_venue(override, chinese, '法语'), 'Université Exemple')

    def test_qa_venue_first_normalizes_only_bound_legacy_text(self):
        from fine_content_category import category_text, validate_category_source
        from fine_overlay import qa_display_review
        from fine_review_templates import _titles_template

        fields = {'title': 'Questions-réponses', 'venue': 'Université d’Oslo · Norvège',
                  'date': '30 nov. 2017', 'speaker': 'Khenpo Sodargye'}
        zh = {'venue': '挪威奥斯陆大学', 'speaker': '索达吉堪布宣讲', 'date': '2017/11/30'}
        source = {'course': {'content': '问答'}, 'fields': fields, 'chinese_fields': zh}
        text = category_text('qa', fields, zh)
        expected = {'topic': 'Université d’Oslo', 'venue': 'Questions-réponses', 'date': '30 nov. 2017'}
        self.assertEqual(text['target_course'], expected)
        review = {'translation_source': source, 'text': text}
        for place in (fields['venue'], expected['topic']):
            for first, second in [(place, fields['title']), (fields['title'], place)]:
                incoming = {**expected, 'topic': first, 'venue': second}
                result = qa_display_review({**review, 'text': {**text, 'target_course': incoming}})
                self.assertEqual(result, review)
                self.assertEqual(qa_display_review(result), result)
                validate_category_source('qa', source, result, require_complete=False)
        for bad in ({'topic': 'Autre lieu'}, {'venue': 'Autre titre'}, {'date': '2017/11/30'}):
            edited = {**text, 'target_course': {**expected, **bad}}
            with self.assertRaisesRegex(ValueError, '已审定来源不符'):
                validate_category_source('qa', source, qa_display_review({**review, 'text': edited}),
                                         require_complete=False)
        self.assertEqual(fields['venue'], 'Université d’Oslo · Norvège')
        template = _titles_template('id', 'fp', [{'content_route': {'category': 'qa'}}])
        self.assertEqual(template['text']['target_course']['venue'], '<APPROVED_QA_LABEL>')
        self.assertEqual(_titles_template('id', 'fp', [])['text']['target_course']['venue'], '<TARGET_VENUE>')

    def test_qa_venue_limits_and_justification_apply_to_both_cards_in_all_locales(self):
        from fine_title_headless import Line, fit_block
        import fine_flying_titles as titles

        geometry = load(titles.ASSETS.parent / 'layout-constraints.json')['left']
        self.assertEqual((geometry['max_character_spacing'], geometry['max_width_expansion']), (2, 1.65))
        locales = load(Path(__file__).resolve().parents[1] / 'assets/rc19-subtitle-styles.json')['profiles']
        self.assertEqual(len(locales), 11)

        def measure(line):
            width = round(len(line.text) * line.size / 2 + (len(line.text)-1) * line.spacing)
            return (32, 32, 32 + width, 32 + int(line.size))

        for locale in locales:
            layout = dict(headless_rc19_layout=True, locale=locale, content_category='qa', rc19_left=geometry)
            for kind in ('target_course', 'chinese_course'):
                with self.subTest(locale=locale, kind=kind):
                    fields = {'venue': [Line('现场互动', 'Test', 20, 0, 400)],
                              'date': [Line('2015/11/13', 'Test', 20, 0, 400)]}
                    for name in ('UCLA', 'BSA', '剑桥大学'):
                        fields['topic'] = [Line(name, 'Test', 30, 0, 700)]
                        placements, rows, _ = fit_block(kind, fields, 1920, 1080, measure, layout)
                        self.assertEqual(rows[0][0], rows[1][0])
                        self.assertEqual(rows[0][2]-rows[0][0], int(1.65 * (len(name) * 15)))
                        self.assertLess(rows[0][2], rows[1][2])
                        self.assertEqual(placements[1][4][0] - placements[0][4][2], 16)
                        self.assertLessEqual(placements[2][1].spacing, 30)
                        self.assertEqual([line for _, line, *_ in placements[:2]], fields['venue'] + fields['date'])
                        with self.assertRaises(ValueError):
                            fit_block(kind, fields, 1920, 1080, measure, dict(layout, content_category='lecture'))
                    for name in ('加州大学洛杉矶分校', 'Université de Cambridge'):
                        fields['topic'] = [Line(name, 'Test', 30, 0, 700)]
                        placements, rows, _ = fit_block(kind, fields, 1920, 1080, measure, layout)
                        self.assertEqual(rows[0][::2], rows[1][::2])
                        self.assertEqual([line for _, line, *_ in placements[:2]], fields['venue'] + fields['date'])
                        heading = placements[2][1]
                        self.assertEqual((heading.text, heading.size), (name, 30))
                        self.assertLessEqual(heading.spacing, heading.size)
                        self.assertLessEqual(rows[0][2]-rows[0][0], 1.65 * len(name) * 15)

    def test_qa_venue_exact_caps_and_one_pixel_over(self):
        from fine_title_headless import Line, fit_venue
        geometry = dict(max_character_spacing=2, max_width_expansion=1.65)
        for name, limit in [('AB', 130), ('ABCD', 165)]:
            def measure(row):
                self.assertLessEqual(row.spacing, row.size)
                return (0, 0, 100 + round((len(row.text)-1) * row.spacing), 32)
            line = Line(name, 'Test', 30, 0, 700)
            self.assertEqual(measure(fit_venue(line, 100, limit, measure, geometry))[2], limit)
            capped = fit_venue(line, 100, limit + 1, measure, geometry)
            self.assertEqual(measure(capped)[2], limit)

    def test_qa_venue_tracking_preserves_myanmar_stacks_and_single_glyph(self):
        from fine_title_headless import Line, fit_venue

        name = 'ဝါဆေးဒါးတက္ကသိုလ်'
        line = Line(name, 'Myanmar Sangam MN', 35, 0, 700)
        def measure(row):
            return (0, 0, 187 + (len(row.tracking_parts)-1) * row.spacing, 32)
        geometry = dict(max_character_spacing=2, max_width_expansion=1.65)
        result = fit_venue(line, 187, 263, measure, geometry)
        self.assertEqual(result.tracking_parts, ('ဝါ', 'ဆေး', 'ဒါး', 'တက္က', 'သိုလ်'))
        self.assertEqual(result.text, name)
        self.assertEqual(result.content(str).count('\u200b'), 4)
        single = Line('A', 'Arial', 30, 0, 700)
        self.assertEqual(fit_venue(single, 20, 180, measure, geometry), single)

    def test_qa_titles_reject_reversed_visible_rows_in_either_language(self):
        from fine_content_category import category_text, qa_venue_name
        from fine_overlay import verify_qa_title_rows

        target = {'title': 'Questions and answers', 'venue': 'Waseda University · Japan',
                  'date': '13 Nov 2015', 'speaker': 'Khenpo Sodargye'}
        chinese = {'topic': '现场互动', 'venue': '日本早稻田大学',
                   'date': '2015/11/13', 'speaker': '索达吉堪布宣讲'}
        review = {'translation_source': {'fields': target, 'chinese_fields': chinese,
                                         'course': {'content': '问答'}}}
        text = category_text('qa', target, chinese)
        self.assertEqual(text['target_course']['topic'], 'Waseda University')
        self.assertEqual(text['target_course']['venue'], target['title'])
        self.assertEqual(text['chinese_course']['topic'], '早稻田大学')
        self.assertEqual(text['chinese_course']['venue'], '现场互动')
        self.assertEqual(qa_venue_name('Oniversite Waseda · Japana'), 'Oniversite Waseda')
        self.assertEqual(qa_venue_name('Waseda University, Japan'), 'Waseda University')
        self.assertEqual(qa_venue_name('University of California, Los Angeles'), 'University of California, Los Angeles')
        self.assertEqual(qa_venue_name('中国人民大学'), '中国人民大学')

        def card(copy):
            return {'rows': [[48, 700, 360, 730], [48, 744, 360, 775]],
                    'fields': [{'text': copy['venue'], 'visible_px': [48, 744, 240, 775]},
                               {'text': copy['date'], 'visible_px': [262, 744, 360, 775]},
                               {'text': copy['topic'], 'visible_px': [48, 700, 360, 730]}]}

        fitted = {role: card(text[role]) for role in ('target_course', 'chinese_course')}
        self.assertEqual(verify_qa_title_rows(fitted, review), 'source-and-visible-rows-verified')
        target_only = {'target_course': fitted['target_course']}
        self.assertEqual(verify_qa_title_rows(target_only, review, scheduled_roles={'target_course'}),
                         'source-and-visible-rows-verified')
        with self.assertRaisesRegex(ValueError, 'chinese_course'):
            verify_qa_title_rows(target_only, review, scheduled_roles={'target_course', 'chinese_course'})
        with self.assertRaisesRegex(ValueError, 'target_course'):
            verify_qa_title_rows({**fitted, 'target_course': card({**text['target_course'],
                                                                 'topic': target['venue']})}, review)
        for role in fitted:
            with self.subTest(role=role):
                source = text[role]
                reversed_card = card({**source, 'topic': source['venue'], 'venue': source['topic']})
                with self.assertRaisesRegex(ValueError, role):
                    verify_qa_title_rows({**fitted, role: reversed_card}, review)
                short = card(source)
                short['rows'][0][2] = short['fields'][-1]['visible_px'][2] = 180
                self.assertEqual(verify_qa_title_rows({**fitted, role: short}, review),
                                 'source-and-visible-rows-verified')
                for edge in (0, 2):
                    uneven_card = card(source)
                    uneven_card['alignment'] = 'left-short-venue'  # legacy receipts cannot waive either edge
                    uneven_card['fields'][-1]['visible_px'][edge] -= 2
                    with self.assertRaisesRegex(ValueError, role):
                        verify_qa_title_rows({**fitted, role: uneven_card}, review)

    def test_batch_report_cannot_replace_inputs(self):
        from fine_batch import __file__ as script

        with TemporaryDirectory() as temp:
            root = Path(temp)
            handoff, config, *_ = make_fixture(root / 'fixture')
            run = root / 'run'
            state = run / 'state.json'
            review = run / 'reviews' / 'volume.json'
            obs.atomic(state, {'status': 'prior'})
            obs.atomic(review, {'evidence': 'prior'})
            manifest = root / 'batch.json'
            obs.atomic(manifest, {'runs': [{'handoff': str(handoff), 'run': str(run), 'config': str(config),
                                            'stop_after': 'check'}]})
            command = [sys.executable, '-X', 'utf8', '-B', script, '--manifest', str(manifest), '--report']
            verified = {path: obs.sha(path) for path in (manifest, handoff, config, state, review)}
            for path, label in ((manifest, '--manifest'), (handoff, '--handoff'), (config, '--config'),
                                (state, 'run directory'), (review, 'run directory')):
                relative = path.relative_to(root)
                if os.name == 'nt':
                    relative = Path(str(relative).upper())
                result = subprocess.run([*command, str(relative)], cwd=root, capture_output=True, timeout=20)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(b'--report conflicts with', result.stderr)
                self.assertIn(label.encode(), result.stderr)
                self.assertFalse((run / 'batch-logs').exists())
                self.assertEqual({p: obs.sha(p) for p in verified}, verified)

    def test_batch_protects_second_handoff_and_skips_unused_registry(self):
        from fine_batch import batch

        with TemporaryDirectory() as temp:
            root = Path(temp)
            first, *_ = make_fixture(root / 'first')
            second, *_ = make_fixture(root / 'second')
            manifest = root / 'batch.json'
            runs = [root / 'run1', root / 'run2']
            obs.atomic(manifest, {'runs': [
                {'handoff': str(path), 'run': str(run), 'stop_after': 'check'}
                for path, run in zip((first, second), runs)
            ]})
            subtitle = root / 'second' / 'approved.srt'
            registry = root / 'second' / 'return-tasks.json'
            original = {path: obs.sha(path) for path in (subtitle, registry)}
            for path, field in ((subtitle, r'runs\[2\].handoff.segments\[0\].srt'),
                                (registry, r'runs\[2\].handoff.shared_plan return-tasks.json')):
                with self.assertRaisesRegex(ValueError, field), patch('fine_batch.subprocess.run') as dispatch:
                    batch(manifest, 2, path)
                dispatch.assert_not_called()
                self.assertEqual({p: obs.sha(p) for p in original}, original)
            if os.name == 'nt' or sys.platform.startswith('linux'):
                alias = root / 'subtitle-link'
                alias.hardlink_to(subtitle)
                with self.assertRaisesRegex(ValueError, r'runs\[2\].handoff.segments\[0\].srt'):
                    batch(manifest, 2, alias)

            report = root / 'report.json'
            first_result = batch(manifest, 2, report)
            self.assertEqual([row['status'] for row in first_result['runs']], ['checked', 'checked'])
            stat = Path.stat
            resolve = Path.resolve

            def guard(fn, path, *args, **kwargs):
                if path.name == 'alignment-adapters.json':
                    raise AssertionError('Unused registry should not be examined')
                return fn(path, *args, **kwargs)

            with patch.object(Path, 'stat', lambda p, *a, **k: guard(stat, p, *a, **k)), patch.object(
                    Path, 'resolve', lambda p, *a, **k: guard(resolve, p, *a, **k)):
                result = batch(manifest, 2, report)
            self.assertEqual([row['status'] for row in result['runs']], ['checked', 'checked'])
            self.assertEqual(load(report), result)

    def test_reports_cannot_enter_a_run_directory_or_repurpose_existing_files(self):
        from fine_batch import batch, REPORT_FORMAT
        from fine_runtime import DEFAULT_RUN_DIRECTORY

        with TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / 'first' / 'handoff.json'
            second = root / 'second' / 'handoff.json'
            default_run = first.parent / DEFAULT_RUN_DIRECTORY
            explicit_run = root / 'second-run'
            process = explicit_run / 'process.json'
            new_result = explicit_run / 'future' / 'stage.json'
            obs.atomic(process, {'assembly': 'keep'})
            checksum = obs.sha(process)
            manifest = root / 'batch.json'
            entries = [{'handoff': str(first)}, {'handoff': str(second), 'run': str(explicit_run)}]
            obs.atomic(manifest, {'runs': entries})
            alias = root / 'run-alias'
            if os.name == 'nt':
                subprocess.run(['cmd.exe', '/c', 'mklink', '/J', str(alias), str(explicit_run)],
                               check=True, capture_output=True)
            else:
                alias.symlink_to(explicit_run, target_is_directory=True)

            existing = root / 'old-report.json'
            alternate_manifest = root / 'other-batch.json'
            obs.atomic(alternate_manifest, {'runs': entries})
            for document in ({'status': 'finished', 'runs': [], 'jobs': 1},
                             {'report_format': REPORT_FORMAT, 'manifest': str(obs.io_path(alternate_manifest).resolve()),
                              'status': 'finished', 'runs': [], 'jobs': 1}):
                obs.atomic(existing, document)
                with patch('fine_batch.subprocess.run') as dispatch:
                    with self.assertRaisesRegex(ValueError, 'belongs to another batch or format'):
                        batch(manifest, 2, existing)
                    dispatch.assert_not_called()
                self.assertEqual(load(existing), document)

            paths = [process, new_result, alias / 'process.json', alias / 'new-report.json',
                     default_run / 'new-report.json']
            if os.name == 'nt':
                paths.append(Path(str(process).upper()))
            with patch('fine_batch.subprocess.run') as dispatch:
                for path in paths:
                    with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'run directory'):
                        batch(manifest, 2, path)
                dispatch.assert_not_called()
            self.assertEqual(obs.sha(process), checksum)
            self.assertFalse(new_result.exists())
            self.assertFalse((alias / 'new-report.json').exists())
            self.assertFalse(default_run.exists())
            self.assertFalse((explicit_run / 'batch-logs').exists())

    def test_batch_report_lock_spans_dispatch_and_first_write_is_exclusive(self):
        from fine_batch import batch, __file__ as batch_script

        worker = """
from pathlib import Path
from types import SimpleNamespace
import sys
import time
from unittest.mock import patch
from fine_batch import batch

manifest, report, ready, release = map(Path, sys.argv[1:])

def dispatch(*args, **kwargs):
    ready.touch()
    deadline = time.monotonic() + 15
    while not release.is_file():
        if time.monotonic() > deadline:
            raise RuntimeError('Test did not release worker')
        time.sleep(0.05)
    return SimpleNamespace(returncode=1)

with patch('fine_batch.subprocess.run', side_effect=dispatch):
    batch(manifest, 1, report)
"""
        with TemporaryDirectory() as temp:
            root = Path(temp)
            manifest = root / 'batch.json'
            run = root / 'run'
            obs.atomic(manifest, {'runs': [{'handoff': str(root / 'handoff.json'), 'run': str(run)}]})
            report = root / 'reports' / 'batch.json'
            ready, release = root / 'ready', root / 'release'
            command = [sys.executable, '-B', '-X', 'utf8', '-c', worker, *map(str, (manifest, report, ready, release))]
            with subprocess.Popen(command, cwd=Path(batch_script).parent, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as process:
                try:
                    for _ in range(100):
                        if ready.exists() or process.poll() is not None:
                            break
                        time.sleep(0.05)
                    self.assertTrue(ready.exists())
                    before = obs.sha(report)
                    contender = subprocess.run([
                        sys.executable, '-B', '-X', 'utf8', batch_script, '--manifest', str(manifest),
                        '--report', str(report).upper() if os.name == 'nt' else str(report),
                    ], capture_output=True, timeout=10)
                    self.assertEqual(contender.returncode, 2, contender.stderr)
                    self.assertIn(b'already in use by another batch', contender.stderr)
                    self.assertEqual(obs.sha(report), before)
                    self.assertEqual(len(list((run / 'batch-logs').glob('*.log'))), 1)
                finally:
                    release.touch()
                    _, stderr = process.communicate(timeout=18)
                self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(load(report)['status'], 'failed')
            with patch('fine_batch.subprocess.run', return_value=SimpleNamespace(returncode=1)):
                retry = batch(manifest, 1, report)
            self.assertEqual(load(report), retry)
            self.assertEqual(retry['manifest'], str(obs.io_path(manifest).resolve()))

            contested = root / 'new-report.json'
            atomic = obs.atomic

            def external_write_then_publish(path, value, *, exclusive=False):
                self.assertTrue(exclusive)
                atomic(path, {'external': True})
                atomic(path, value, exclusive=exclusive)

            with patch('fine_batch.obs.atomic', side_effect=external_write_then_publish), patch(
                    'fine_batch.subprocess.run') as dispatch:
                with self.assertRaisesRegex(ValueError, 'appeared during batch startup'):
                    batch(manifest, 1, contested)
                dispatch.assert_not_called()
            self.assertEqual(load(contested), {'external': True})

    def test_renderer_upgrade_rebuilds_stale_audio_and_video_with_cold_run_equivalence(self):
        from fine_media import pieces, render_master, render_video
        from fine_overlay import header
        from fine_timeline import captions_data

        with TemporaryDirectory() as temp:
            root = Path(temp)
            make_fixture(root)
            source = str(root / 'return.mov')
            clip = {'path': source, 'src': 0, 'start': 0, 'end': 25, 'track': 1}
            snapshot = {'main_frames': 25, 'settings': {'timelineFrameRate': '25',
                        'timelineResolutionWidth': 320, 'timelineResolutionHeight': 180},
                        'sources': {source: record(Path(source))},
                        'tracks': {'audio': [{**clip, 'gain_db': -4, 'fade_out_frames': 8}],
                                   'video': [clip], 'subtitle': []}}
            snapshot['fingerprint'] = fingerprint(snapshot)
            ass = root / 'preview.ass'
            ass.write_text(header(320, 180, 'Arial', 20, 8), encoding='utf-8')
            def preview(runtime):
                master = render_master(runtime, snapshot)
                folder = runtime.run/'fixture-render'/obs.digest(runtime.render_environment)
                ref, _ = render_video(runtime, snapshot, master, ass, folder/'fixture.mp4')
                return {'preview': ref}

            def previous_pieces(current, kind, track=1):
                rows = pieces(current, kind, track)
                if kind == 'audio':
                    for row in rows:
                        row.pop('fade_out_frames', None)
                return rows

            def decode(path, stream):
                return subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(path), '-map', stream,
                    *(['-c:a', 'pcm_s32le', '-f', 's32le'] if stream.startswith('0:a') else ['-f', 'framemd5']), '-'])

            old = Runtime(root / 'upgrade', {})
            old.render_environment = {**old.render_environment, 'implementation': {'fine_media.py': 'fixture-old'}}
            with patch('fine_media.pieces', side_effect=previous_pieces):
                old_preview = preview(old)['preview']
                old_master = render_master(old, snapshot)
            old_path = Path(old_preview['path'])
            old_samples = decode(old_master, '0:a:0')
            old_receipt = old_master.with_suffix('.json')
            obs.atomic(old_receipt, {'master': load(old_receipt)['master']})
            warm = Runtime(old.run, {})
            cold = Runtime(root / 'cold', {})
            warm_preview, cold_preview = preview(warm), preview(cold)
            self.assertEqual(obs.sha(old_path), old_preview['sha256'])
            self.assertNotEqual(warm_preview['preview']['sha256'], old_preview['sha256'])
            warm_master, cold_master = render_master(warm, snapshot), render_master(cold, snapshot)
            self.assertNotEqual(decode(warm_master, '0:a:0'), old_samples)
            for stream in ('0:v:0', '0:a:0'):
                self.assertEqual(decode(warm_master, stream), decode(cold_master, stream))
                self.assertEqual(decode(warm_preview['preview']['path'], stream),
                                 decode(cold_preview['preview']['path'], stream))

            def encode(runtime, master):
                return render_video(runtime, snapshot, master, ass, runtime.run / 'delivery.mov', profile='Main')

            warm_export, warm_info = encode(warm, warm_master)
            cold_export, cold_info = encode(cold, cold_master)
            for stream in ('0:v:0', '0:a:0'):
                self.assertEqual(decode(warm_export['path'], stream), decode(cold_export['path'], stream))
            from fine_media import stream
            for kind, fields in (('video', ('codec_name', 'profile', 'pix_fmt', 'nb_read_frames')),
                                 ('audio', ('codec_name', 'sample_rate', 'channels'))):
                self.assertEqual([stream(warm_info, kind)[key] for key in fields],
                                 [stream(cold_info, kind)[key] for key in fields])
            with patch.object(warm, 'command', side_effect=AssertionError('Same version should reuse media')):
                self.assertEqual(preview(warm)['preview'], warm_preview['preview'])
                self.assertEqual(encode(warm, warm_master)[0], warm_export)

    def test_benchmark_registration_preserves_corrupt_suite_and_concurrent_cases(self):
        from fine_benchmark import __file__ as benchmark_script

        with TemporaryDirectory() as temp:
            root = Path(temp)
            handoff, *_ = make_fixture(root)
            suite = root / 'suite.json'
            suite.write_text('{"schema":1,"cases":{}}', encoding='utf-8-sig')
            command = [sys.executable, '-X', 'utf8', '-B', benchmark_script, 'register', '--suite', str(suite),
                       '--handoff', str(handoff), '--scenario', 'cold', '--case']
            a = subprocess.Popen([*command, 'first'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            b = subprocess.Popen([*command, 'second'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for process in (a, b):
                _, stderr = process.communicate(timeout=20)
                self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(set(load(suite)['cases']), {'first', 'second'})
            self.assertEqual(subprocess.run([*command, 'first'], capture_output=True).returncode, 0)
            changed = [arg if arg != 'cold' else 'warm' for arg in command]
            collision = subprocess.run([*changed, 'first'], capture_output=True)
            self.assertNotEqual(collision.returncode, 0)
            self.assertIn(b'Case changed', collision.stderr)
            for corrupt in (b'{', b'{"schema":1,"cases":{"first":[]}}'):
                suite.write_bytes(corrupt)
                failed = subprocess.run([*command, 'third'], capture_output=True)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn(b'suite.json', failed.stderr)
                self.assertEqual(suite.read_bytes(), corrupt)

    def test_damaged_media_receipts_rebuild_one_output_then_reuse_it(self):
        from fine_media import render_pcm, render_video
        from fine_overlay import header

        with TemporaryDirectory() as temp:
            root = Path(temp)
            make_fixture(root)
            runtime = Runtime(root / 'run', {})
            snapshot = {'fingerprint': 'fixture', 'main_frames': 150, 'tracks': {'audio': []},
                        'settings': {'timelineFrameRate': '25', 'timelineResolutionWidth': 320,
                                     'timelineResolutionHeight': 180}}
            wav, preview, ass = (root / name for name in ('a1.wav', 'preview.mp4', 'preview.ass'))
            ass.write_text(header(320, 180, 'Arial', 20, 8), encoding='utf-8')

            def pcm():
                return render_pcm(runtime, snapshot, 1, wav)

            def video():
                return render_video(runtime, snapshot, root / 'return.mov', ass, preview)[0]

            pcm_digest, video_digest = pcm()['sha256'], video()['sha256']
            wav_receipt, video_receipt = wav.with_suffix('.receipt.json'), preview.with_suffix('.render.json')
            for target, receipt, build, expected, unrelated in (
                    (wav, wav_receipt, pcm, pcm_digest, preview),
                    (preview, video_receipt, video, video_digest, wav)):
                unrelated_digest = obs.sha(unrelated)
                for damage in ('truncated receipt', 'missing fields', 'damaged output'):
                    with self.subTest(target=target.name, damage=damage):
                        if damage == 'damaged output':
                            target.write_bytes(b'invalid')
                        else:
                            receipt.write_bytes(b'{' if damage == 'truncated receipt' else b'{}')
                        with patch('fine_media.os.replace', wraps=os.replace) as replaced:
                            self.assertEqual(build()['sha256'], expected)
                            self.assertTrue(any(Path(call.args[1]) == target for call in replaced.call_args_list))
                        with patch('fine_media.os.replace', side_effect=AssertionError('Cache should be reused')):
                            self.assertEqual(build()['sha256'], expected)
                        self.assertEqual(obs.sha(unrelated), unrelated_digest)

    @unittest.skipUnless(os.name == 'nt', 'Windows system font compatibility')
    def test_rc19_title_system_font_identity_and_private_copy(self):
        from fine_body_headless import prepare_render_faces
        from fine_fonts import load_manifest
        manifest_path, manifest = load_manifest()
        key = 'Arial|Regular'
        expected = next(row for row in manifest['faces'] if row['postscript']=='ArialMT')
        system = Path(os.environ['WINDIR'])/'Fonts'/'arial.ttf'
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = Runtime(root,{})
            def bind(path):
                faces = [{'font':'Arial','style':'Regular'}]
                _, receipts = prepare_render_faces(faces,{key:record(path)}, root/'faces',rt,'Hello 2017','Title')
                return receipts[key]
            via_system = bind(system)
            self.assertEqual(Path(via_system['source']['path']).resolve(), system.resolve())
            self.assertEqual(via_system['postscript'], expected['postscript'])
            self.assertEqual(via_system['match_kind'], 'exact-sha256' if obs.sha(system)==expected['file_id'] else 'system-compatible')
            with self.assertRaisesRegex(ValueError,'Incorrect font face or axes'):
                bind(system.with_name('arialbd.ttf'))
            private = root/'private.ttf'
            shutil.copyfile(system,private)
            with private.open('ab') as stream:
                stream.write(b'fixture')
            via_private = bind(private)
            self.assertEqual(via_private['match_kind'], 'exact-sha256')
            self.assertEqual(via_private['source']['sha256'], expected['file_id'])

    def test_rc19_static_title_roles_and_rendered_switch(self):
        from PIL import Image
        from fine_overlay import static_title_sources, header
        from fine_media import render_video
        from fine_title_headless import normalize_left_title_bar
        from fine_flying_titles import ASSETS

        assets = Path(__file__).resolve().parents[1]/'assets'/'static-titles'
        index = load(assets/'static-overlays-index.json')
        geometry = load(ASSETS.parent/'layout-constraints.json')['left']
        base = set('de fr he id it mg mn my ta tr uk'.split())
        status = assets.parent/'title-status.json'
        extra = load(status) if status.is_file() else {}
        verified = {code for code, row in extra.items() if row.get('status')=='verified'}
        self.assertEqual(set(index['languages']), base | verified)
        for locale, language in index['languages'].items():
            for category in ('lecture','qa','course'):
                kinds = ('target_course','speaker') if category == 'course' else ('target_course','speaker','chinese_course')
                roles,dynamic = static_title_sources(locale, category, kinds)
                self.assertEqual(dynamic, set() if category == 'course' else {'target_course','chinese_course'})
                for source in roles.values():
                    with Image.open(source) as src:
                        self.assertEqual((src.mode,src.size), ('RGBA',(1920,1080)))
                speaker_key = 'course_speaker_chinese_badge' if category == 'course' else 'speaker_target_badge'
                self.assertEqual(roles['speaker'], assets / language['overlays'][speaker_key]['path'])
                with Image.open(roles['speaker']) as source:
                    speaker = source.copy()
                    if locale != 'es':
                        normalize_left_title_bar(speaker, geometry)
                    bar = (20,718,34,825) if locale=='es' else (21,733,33,809)
                    self.assertEqual(speaker.getchannel('A').crop((0,0,43,1080)).getbbox(), bar)
                    self.assertEqual(speaker.crop((43,0,1920,1080)).tobytes(),
                                     source.crop((43,0,1920,1080)).tobytes())

        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            master=root/'master.mov'
            subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=black:s=320x180:r=25:d=0.24',
                '-f','lavfi','-i','anullsrc=r=48000:cl=stereo','-t','0.24','-c:v','libx264','-c:a','pcm_s16le',master],check=True)
            rt=Runtime(root,{})
            settings={'timelineFrameRate':'25','timelineResolutionWidth':'320','timelineResolutionHeight':'180'}
            timeline={'settings':settings,'main_frames':6,'fingerprint':'synthetic-switch'}
            ass=root/'burned.ass'
            ass.write_text(header(320,180,'Arial',22,8),encoding='utf-8-sig')
            plan={'role_images':{},'clips':[]}
            for i,color in enumerate(('red','blue')):
                path=root/(color+'.png')
                Image.new('RGBA',(320,180),color).save(path)
                plan['role_images'][color]=rt.ref(path)
                plan['clips'].append({'kind':color,'frames':[3*i,3*i+3]})
            output=root/'test.mp4'
            render_video(rt,timeline,master,ass,output,title_plan=plan)
            raw=subprocess.check_output(['ffmpeg','-v','error','-i',output,'-vf','scale=1:1','-f','rawvideo','-pix_fmt','rgb24','pipe:1'])
            self.assertEqual([r>b for r,g,b in zip(raw[::3],raw[1::3],raw[2::3])],[True]*3+[False]*3)

    def test_resolve_archive_requires_both_editable_subtitle_regions(self):
        from xml.etree import ElementTree as ET
        from zipfile import ZipFile
        from fine_resolve_subtitle_regions import (ARCHIVE_ITEMS, ARCHIVE_TRACK, control, display_cues,
                                                   effect, effect_array, point, region_styles,
                                                   verify_regions, write_regions)

        snapshot = {'start':0, 'main_frames':100, 'target_line_counts':{'1':2}, 'tracks':{'subtitle':[
            {'cue_id':'1', 'start':12, 'end':58, 'name':'First target\nSecond target & <text>\n中文'}]}}
        plan = {'dimensions':[1920,1080], 'caption_style':{'settings':{
            'font':'Arial', 'style':'Regular', 'size':48, 'line_spacing':0, 'bottom':40,
            'chinese_font':{'font':'Noto Sans SC', 'style':'Regular', 'size':45}}}}
        styles = region_styles(plan)
        cues = display_cues(snapshot, plan)
        self.assertEqual(cues[0]['lines'], [['First target','Second target & <text>'],['中文']])
        with TemporaryDirectory() as tmp:
            blank = Path(tmp)/'source.drt'
            native = Path(tmp)/'bilingual.drt'
            member = 'SeqContainer/timeline.xml'
            with ZipFile(blank, 'w') as z:
                z.writestr(member, '<Sm2SequenceContainer><SubtitleTrackVec><Element>'
                           '<Sm2TiTrack DbId="a"><FieldsBlob/><Type>2</Type><SubType>0</SubType>'
                           '<Sequence>b</Sequence><Items/><UserDefinedName/><LayersVec/></Sm2TiTrack>'
                           '</Element></SubtitleTrackVec></Sm2SequenceContainer>')
            write_regions(blank, native, cues, styles, plan['dimensions'])
            verify_regions(native, cues, styles, plan['dimensions'])
            with ZipFile(native) as z:
                content = z.read(member)
            changed = Path(tmp)/'changed.drt'
            with ZipFile(changed, 'w') as z:
                z.writestr(member, content.replace('中文</Name>'.encode(), '改过</Name>'.encode()))
            with self.assertRaisesRegex(ValueError, 'R2.*字幕 1'):
                verify_regions(changed, cues, styles, plan['dimensions'])
            archive = ET.fromstring(content)
            clip = archive.find(ARCHIVE_TRACK).find(ARCHIVE_ITEMS)
            self.assertEqual(clip.findtext('EffectFiltersBA'), '')
            clip.find('EffectFiltersBA').text = effect_array(effect(138, [control(17, point(.5, .1))])).hex()
            with ZipFile(changed, 'w') as z:
                z.writestr(member, ET.tostring(archive, encoding='utf-8'))
            with self.assertRaisesRegex(ValueError, 'R1.*单条样式覆盖'):
                verify_regions(changed, cues, styles, plan['dimensions'])

    def test_verify_regions_adapts_stroke_outside_control_between_21_2_0_5_and_21_2_0_6(self):
        from xml.etree import ElementTree as ET
        from zipfile import ZipFile
        import fine_resolve_subtitle_regions as sr

        self.assertEqual(sr.stroke_outside_control('21.2.0.5'), 173)
        self.assertEqual(sr.stroke_outside_control('21.2.0.0005'), 173)
        self.assertEqual(sr.stroke_outside_control('21.2.0.6'), 172)
        self.assertEqual(sr.stroke_outside_control('21.2.0.0006'), 172)
        self.assertEqual(sr.stroke_outside_control('21.3.0.1'), 172)
        self.assertEqual(sr.stroke_outside_control(None), 173)

        plan = {'dimensions': [1920, 1080], 'caption_style': {'settings': {
            'font': 'Arial', 'style': 'Regular', 'size': 48, 'line_spacing': 0, 'bottom': 40,
            'outline': 2, 'outline_rgb': [0, 0, 0],
            'layout': {'bottom_px': 1040, 'native_single_line_drop_px': 30},
            'chinese_font': {'font': 'Noto Sans SC', 'style': 'Regular', 'size': 45, 'outline': 1, 'outline_rgb': [255, 255, 255]}}}}
        styles = sr.region_styles(plan)
        cues = [{'cue_id': '1', 'start': 12, 'end': 58, 'lines': [['Single line'], ['中文']]}]
        raster = plan['dimensions']

        def rewrite_outside_ctrl(payload, ctrl_num, mode):
            out = []
            for _, group in sr.fields(payload):
                entries = sr.fields(group)
                gid = dict(entries).get(1)
                if gid != 56:
                    out.append(sr.data(1, group))
                    continue
                rebuilt = []
                for k, v in entries:
                    if k == 9 and v and dict(sr.fields(v)).get(1) == ctrl_num:
                        if mode == 'omit':
                            continue
                        rebuilt.append(sr.control(ctrl_num, sr.flag(False)))
                    elif k == 9:
                        rebuilt.append(sr.data(9, v))
                    else:
                        rebuilt.append(sr.scalar(k, v))
                out.append(sr.data(1, b''.join(rebuilt)))
            return b''.join(out)

        member = 'SeqContainer/timeline.xml'
        for db_ver, expected_ctrl in (('21.2.0.0005', 173), ('21.2.0.0006', 172)):
            with self.subTest(db_ver=db_ver, expected_ctrl=expected_ctrl), TemporaryDirectory() as tmp:
                blank, native, omitted, falsed = [Path(tmp)/n for n in ('b.drt', 'n.drt', 'o.drt', 'f.drt')]
                xml_src = (
                    f'<?xml version="1.0" encoding="UTF-8"?>\n<!--DbAppVer="{db_ver}" DbPrjVer="17"-->\n'
                    '<Sm2SequenceContainer><SubtitleTrackVec><Element>'
                    '<Sm2TiTrack DbId="a"><FieldsBlob/><Type>2</Type><SubType>0</SubType>'
                    '<Sequence>b</Sequence><Items/><UserDefinedName/><LayersVec/></Sm2TiTrack>'
                    '</Element></SubtitleTrackVec></Sm2SequenceContainer>'
                )
                with ZipFile(blank, 'w') as z:
                    z.writestr(member, xml_src)
                sr.write_regions(blank, native, cues, styles, raster)
                # Verify written control number matches Resolve version on both track and single-line clip
                with ZipFile(native) as z:
                    raw_out = z.read(member)
                    self.assertIn(f'DbAppVer="{db_ver}"'.encode(), raw_out[:200])
                    tree = ET.fromstring(raw_out)
                base_track = tree.find(sr.ARCHIVE_TRACK)
                ctrls = sr.meaningful_controls(sr.effect_payload(sr.track_effect_array(base_track)))
                self.assertIn((56, expected_ctrl), ctrls)
                self.assertNotIn((56, 172 if expected_ctrl == 173 else 173), ctrls)
                clip = base_track.find(sr.ARCHIVE_ITEMS)
                clip_ctrls = sr.meaningful_controls(sr.effect_payload(bytes.fromhex(clip.findtext('EffectFiltersBA'))))
                self.assertIn((56, expected_ctrl), clip_ctrls)

                sr.verify_regions(native, cues, styles, raster)

                # Both omitted (<blank>, unchecked Outside Only) and explicit False MUST be strictly rejected
                for out_path, mode in ((omitted, 'omit'), (falsed, 'false')):
                    tree_copy = ET.fromstring(raw_out)
                    tr_base = tree_copy.find(sr.ARCHIVE_TRACK)
                    tr_layer = tr_base.find(sr.ARCHIVE_LAYERS)
                    for idx, tr in enumerate((tr_base, tr_layer)):
                        payload = sr.effect_payload(sr.track_effect_array(tr))
                        tr.find('FieldsBlob').text = sr.track_fields(1 - idx, rewrite_outside_ctrl(payload, expected_ctrl, mode))
                    serialized = ET.tostring(tree_copy, encoding='utf-8', xml_declaration=True)
                    nl = serialized.find(b'\n')
                    serialized = serialized[:nl + 1] + f'<!--DbAppVer="{db_ver}" DbPrjVer="17"-->\n'.encode() + serialized[nl + 1:]
                    with ZipFile(out_path, 'w') as z:
                        z.writestr(member, serialized)

                with self.assertRaisesRegex(ValueError, rf'样式参数 {expected_ctrl}.*actual=<omitted>.*expected='):
                    sr.verify_regions(omitted, cues, styles, raster)
                with self.assertRaisesRegex(ValueError, rf'样式参数 {expected_ctrl}.*actual=.*expected='):
                    sr.verify_regions(falsed, cues, styles, raster)

    def test_all_native_locales_align_one_line_with_last_of_two(self):
        from fine_overlay import caption_style
        import fine_resolve_subtitle_regions as sr
        raster = (1920, 1080)
        drops = dict(de=26, fr=26, he=25, id=25, it=26, mg=25, mn=26, my=41, ta=27, tr=26, uk=26)
        for locale, drop in drops.items():
            with self.subTest(locale=locale):
                settings, _ = caption_style(locale, raster, {}, rc19=True)
                target, zh = sr.region_styles({'caption_style': {'settings': settings}})
                center = {'ta':166,'my':164,'he':140,'id':140,'mg':140}.get(locale,142)
                self.assertEqual(target['position'], (.5, center/1080))
                self.assertEqual(zh['position'], (.5, (88 if locale == 'ta' else 64)/1080))
                single = {'lines': [['B'], ['中文']]}
                double = {'lines': [['A', 'B'], ['中文']]}
                expected = sr.track_effects({**target, 'position': (.5, (center-drop)/1080)}, raster)
                self.assertEqual(sr.caption_effects(single, 0, target, raster), expected)
                self.assertIsNone(sr.caption_effects(double, 0, target, raster))
                for cue in [single, double]:
                    self.assertIsNone(sr.caption_effects(cue, 1, zh, raster))

    def test_preview_tall_first_line_does_not_move_last_line(self):
        from fine_body_headless import body_positions
        from fine_overlay import caption_style
        raster = (1920, 1080)
        settings, _ = caption_style('fr', raster, {}, rc19=True)
        boxes = [[0, 0, 100, 42], [0, 0, 120, 42]]
        one, _ = body_positions(settings['layout'], boxes, raster)
        two, proof = body_positions(settings['layout'], [[0, 0, 80, 86]] + boxes, raster)
        self.assertEqual(two[1:], one)
        self.assertGreaterEqual(proof['gaps_px'][0], 4)

    def test_native_myanmar_single_line_position_and_readback(self):
        from xml.etree import ElementTree as ET
        from zipfile import ZipFile
        from fine_overlay import caption_style
        import fine_resolve_subtitle_regions as sr
        style, _ = caption_style('my', (1920, 1080), {}, rc19=True)
        styles = sr.region_styles({'caption_style': {'settings': style}})
        cues = [{'cue_id': i, 'start': 50*i, 'end': 50*i+40, 'lines': [lines, ['中文']]}
                for i, lines in enumerate([['ပထမ'], ['ပထမ', 'ဒုတိယ']])]
        raster = [1920,1080]
        self.assertEqual(styles[0]['single_line_position'], (.5, 123/1080))
        self.assertNotIn('single_line_position', styles[1])
        with TemporaryDirectory() as tmp:
            blank, native = Path(tmp)/'blank.drt', Path(tmp)/'native.drt'
            member = 'SeqContainer/timeline.xml'
            with ZipFile(blank, 'w') as z:
                z.writestr(member, '<Sm2SequenceContainer><SubtitleTrackVec><Element>'
                           '<Sm2TiTrack DbId="a"><FieldsBlob/><SubType/><Items/><UserDefinedName/>'
                           '<LayersVec/></Sm2TiTrack></Element></SubtitleTrackVec></Sm2SequenceContainer>')
            sr.write_regions(blank, native, cues, styles, raster)
            sr.verify_regions(native, cues, styles, raster)
            with ZipFile(native) as z:
                base = ET.fromstring(z.read(member))
            track = base.find(sr.ARCHIVE_TRACK)
            one, two = track.findall(sr.ARCHIVE_ITEMS)
            wanted = sr.track_effects({**styles[0], 'position': (.5, 123/1080)}, raster)
            self.assertEqual(one.findtext('EffectFiltersBA'), sr.effect_array(wanted).hex())
            self.assertFalse(two.findtext('EffectFiltersBA'))
            self.assertFalse(any(c.findtext('EffectFiltersBA') for c in
                                 track.find(sr.ARCHIVE_LAYERS).findall(sr.ARCHIVE_ITEMS)))
            one.find('EffectFiltersBA').text = ''
            with ZipFile(native, 'w') as z:
                z.writestr(member, ET.tostring(base, encoding='utf-8'))
            with self.assertRaisesRegex(ValueError, 'R1.*单条样式覆盖'):
                sr.verify_regions(native, cues, styles, raster)

    def test_resolve_myanmar_requires_measured_gaps_and_uses_47(self):
        from fine_overlay import caption_style
        from fine_resolve_subtitle_regions import display_cues, region_styles

        style, _ = caption_style('my', (1920, 1080), {}, rc19=True)
        snapshot = {'start': 0, 'main_frames': 100, 'target_line_counts': {'1': 2},
                    'tracks': {'subtitle': [{'cue_id': 1, 'start': 12, 'end': 58,
                                            'name': 'ပထမစာကြောင်း\nဒုတိယစာကြောင်း\n中文'}]}}
        boxes = [[820, 901, 1100, 947], [812, 959, 1108, 1003], [920, 1008, 1000, 1040]]
        plan = {'dimensions': [1920, 1080], 'caption_style': {'settings': style,
                'glyph_readback': [{'cue_id': 1, 'glyph_boxes': boxes}]}}
        target, chinese = region_styles(plan)
        self.assertEqual((target['size'], chinese['size']), (47, 45))
        cue, = display_cues(snapshot, plan)
        self.assertEqual([cue['start'], cue['end']], [12, 58])
        self.assertNotIn('positions', cue)
        self.assertEqual(target['position'], (.5, 164/1080))
        self.assertEqual(chinese['position'], (.5, 64/1080))
        old_style = {**style, 'layout': {k: v for k, v in style['layout'].items() if k != 'native_target_raise_px'}}
        old_plan = {'caption_style': {'settings': old_style}}
        self.assertEqual(region_styles(old_plan, native_layout=style['layout']), [target, chinese])
        tamil, _ = caption_style('ta', (1920, 1080), {}, rc19=True)
        self.assertEqual([row['position'] for row in region_styles({'caption_style': {'settings': tamil}})],
                         [(.5, 166/1080), (.5, 88/1080)])
        boxes[1][1] += 1
        with self.assertRaisesRegex(ValueError, '参考字形间距不符'):
            display_cues(snapshot, plan)
        plan['caption_style']['glyph_readback'].clear()
        with self.assertRaisesRegex(ValueError, '缺少当前版字形测量'):
            display_cues(snapshot, plan)

    def test_target_wrap_prefers_single_line_and_rejects_short_first_line(self):
        from fine_caption_layout import caption_text_matches, target_lines, word_count

        source = ['Finché saremo qui, sulla Terra ci sarà probabilmente ancora', 'da mangiare.']
        font_fits = lambda line: len(line) <= 44
        fitted = target_lines(source, 'it', 3, len, font_fits)
        self.assertEqual(len(fitted), 2)
        self.assertGreaterEqual(word_count(fitted[0], 'it'), 3)
        self.assertTrue(caption_text_matches([*source, '中文'], 2, [*fitted, '中文'], 2, 'it'))
        self.assertEqual(word_count('dell’Università post-laurea / Waseda.', 'it'), 3)
        self.assertEqual(target_lines(['uno', 'due tre quattro'], 'it', 3, len, font_fits),
                         ['uno due tre quattro'])
        self.assertEqual(target_lines(['uno', 'due tre quattro'], 'it', 3, len, lambda line: len(line) <= 14),
                         ['uno due tre', 'quattro'])
        self.assertIsNone(target_lines(['uno', 'due tre quattro'], 'it', 3, len, lambda line: len(line) < 11))
        self.assertEqual(target_lines(['a b cc dddddddd z'], 'it', 3, len, lambda line: len(line) <= 15),
                         ['a b cc', 'dddddddd z'])
        self.assertIsNone(target_lines(['uno due tre'], 'it', 3, len, lambda line: len(line) < 7))
        unbroken = 'die\u200bSonne\u200bund\u200bder\u200bMond\u200bleuchten'
        soft_wrap = target_lines([unbroken], 'de', 3, len, lambda line: len(line) <= 17)
        self.assertEqual(soft_wrap, ['die\u200bSonne\u200bund', 'der\u200bMond\u200bleuchten'])
        self.assertTrue(caption_text_matches([unbroken, '中文'], 1, [*soft_wrap, '中文'], 2, 'de'))

    def test_myanmar_wrap_preserves_unspaced_words(self):
        from fine_caption_layout import caption_text_matches, split_options, word_count

        source = 'မြန်မာနိုင်ငံတွင်နေထိုင်ကြသည်'
        options = list(split_options(source, 'my', 3))
        self.assertTrue(options)
        for left, right in options:
            self.assertGreaterEqual(word_count(left, 'my'), 3)
            self.assertTrue(caption_text_matches([source, '中文'], 1, [left, right, '中文'], 2, 'my'))

    def test_native_character_cap_rewraps_a_line_that_fits_in_pixels(self):
        from fractions import Fraction

        from fine_caption_layout import native_line_length, word_count
        from fine_overlay import caption_events
        from fine_resolve_subtitle_regions import display_cues
        from fine_review_resolve import verify_project_subtitle_limit

        italian = 'Avevo delle afflizioni e volevo trovare il modo di superarle.'
        self.assertEqual(native_line_length(italian), 61)
        self.assertEqual(native_line_length('A 题、𠀀'), 6)
        row = {'cue_id': '40', 'start': 6696, 'end': 6870, 'name': italian + '\n我是因为自己有烦恼 我想去解决烦恼'}
        snapshot = {'start': 0, 'main_frames': 8000, 'target_line_counts': {'40': 1},
                    'tracks': {'subtitle': [row]}}
        style = {'font': 'Arial', 'style': 'Regular', 'size': 48, 'bottom': 40, 'caption_locale': 'it',
                 'minimum_target_first_line_words': 3, 'native_characters_per_line': 60}
        plan = {'dimensions': [1920, 1080], 'caption_style': {'settings': style}}
        with self.assertRaisesRegex(ValueError, '字幕 40.*原生行长 61'):
            display_cues(snapshot, plan)

        reflow = []
        # Even a line measuring only 100 px must wrap at the native character cap.
        with patch('fine_overlay.font_check', return_value=(100, Path('font.ttf'), 'Arial')):
            caption_events(snapshot, style, {}, {}, set(), Fraction(50), (1920, 1080), 40, None, None, reflow)
        plan['caption_reflow'] = reflow
        cues = display_cues(snapshot, plan)
        [target, chinese] = cues[0]['lines']
        self.assertEqual(' '.join(target), italian)
        self.assertEqual(len(target), 2)
        self.assertGreaterEqual(word_count(target[0], 'it'), 3)
        self.assertEqual(chinese, [row['name'].splitlines()[1]])
        self.assertEqual(verify_project_subtitle_limit(SimpleNamespace(GetSetting=lambda key: '60'), cues), 60)
        with self.assertRaisesRegex(ValueError, '字幕 40.*超过每行 20 个 UTF-16 代码单元.*resolve_subtitle_line_limit'):
            verify_project_subtitle_limit(SimpleNamespace(GetSetting=lambda key: '20'), cues)

    def test_resolve_bilingual_clearance_checks_styled_edges(self):
        from fine_body_headless import body_positions
        from fine_overlay import caption_style
        from fine_resolve_subtitle_regions import display_cues

        style, _ = caption_style('it', (1920, 1080), {}, rc19=True)
        style.update(caption_locale='it', minimum_target_first_line_words=3)
        layout = {**style['layout'], 'minimum_target_chinese_gap_px': 8}
        style['layout'] = layout
        glyphs = [[-100, -13, 100, 13], [-88, -13, 88, 20], [-50, -15, 50, 15]]
        ink = [[-105, -16, 108, 22], [-91, -16, 94, 45], [-52, -19, 56, 20]]
        _, measured = body_positions(layout, glyphs, (1920, 1080), visible=ink)
        self.assertEqual(measured['styled_target_chinese_gap_px'], 8)
        self.assertEqual(measured['glyph_boxes'][-1][3], 1040)
        snapshot = {'start': 0, 'main_frames': 100, 'target_line_counts': {'1': 2},
                    'tracks': {'subtitle': [{'cue_id': 1, 'start': 12, 'end': 58,
                                            'name': 'Primo rigo questo\ntesto rimane\n中文'}]}}
        plan = {'dimensions': [1920, 1080], 'caption_style': {'settings': style,
                'glyph_readback': [{'cue_id': 1, **measured}]}}
        self.assertEqual(len(display_cues(snapshot, plan)), 1)
        measured['styled_boxes'][1][3] += 2
        with self.assertRaisesRegex(ValueError, '目标语与中文字幕间距不足'):
            display_cues(snapshot, plan)
        snapshot['tracks']['subtitle'][0]['name'] = 'Primo rigo\nquesto testo rimane\n中文'
        with self.assertRaisesRegex(ValueError, '第一行少于 3 词'):
            display_cues(snapshot, plan)

    def test_editor_preview_records_observed_frames_separately_from_readback(self):
        from fine_review_resolve import record_subtitle_editor_checks

        preview = {'status': 'pending-editor-preview',
                   'sample_frames': {'two_target_lines': [12, 58], 'nearest_language_gap': [80, 110]}}
        pending = record_subtitle_editor_checks(preview)
        self.assertEqual(pending['pending_samples'], ['two_target_lines', 'nearest_language_gap'])
        with self.assertRaisesRegex(ValueError, '实际查看帧不在'):
            record_subtitle_editor_checks(preview, [('two_target_lines', 58, 'pass', '双语分开显示')])
        partial = record_subtitle_editor_checks(preview, [('two_target_lines', '30', 'pass', '第二行 5 个词')])
        self.assertEqual(partial['status'], 'editor-preview-partial')
        self.assertEqual(partial['editor_checks']['two_target_lines']['frame'], 30)
        failed = record_subtitle_editor_checks(preview, [('nearest_language_gap', 85, 'fail', '实际折行压到中文')], partial)
        self.assertEqual(failed['status'], 'editor-preview-needs-correction')
        corrected = record_subtitle_editor_checks(preview, [('nearest_language_gap', 85, 'pass', '复看两区分开')], failed)
        self.assertEqual(corrected['status'], 'editor-preview-passed')
        self.assertEqual(corrected['pending_samples'], [])
        self.assertEqual(record_subtitle_editor_checks(preview, previous=corrected), corrected)
        self.assertEqual(record_subtitle_editor_checks(preview)['status'], 'pending-editor-preview')
        expanded = {**preview, 'sample_frames': {**preview['sample_frames'], 'rewrap_cue_2': [66, 74]}}
        updated = record_subtitle_editor_checks(expanded, previous=corrected)
        self.assertEqual(updated['status'], 'editor-preview-partial')
        self.assertEqual(updated['pending_samples'], ['rewrap_cue_2'])

        cues = [{'cue_id': '6', 'start': 110, 'end': 130}]
        check = ('fallback_cue_6', 119, 'fail', '无缺字，相邻字符叠压')
        variants = record_subtitle_editor_checks(preview, [check], corrected, cues=cues)
        self.assertEqual(variants['sample_frames']['fallback_cue_6'], [110, 130])
        self.assertEqual(variants['status'], 'editor-preview-needs-correction')
        self.assertEqual(record_subtitle_editor_checks(preview, previous=variants, cues=cues), variants)
        with self.assertRaisesRegex(ValueError, '未知的字幕预览检查点 fallback_cue_7'):
            record_subtitle_editor_checks(preview, [('fallback_cue_7', 119, 'pass', '画面通过')], cues=cues)

    def test_native_rewrap_focus_checks_width_and_character_limits_per_region(self):
        from fine_review_resolve import subtitle_preview_checks

        cues = [
            {'cue_id': '1', 'start': 0, 'end': 30, 'lines': [['a' * 59], ['中文']]},
            {'cue_id': '2', 'start': 30, 'end': 60, 'lines': [['b' * 59], ['中文']]},
            {'cue_id': '3', 'start': 60, 'end': 90, 'lines': [['first row', 'one two three'], ['中文']]},
            {'cue_id': '4', 'start': 90, 'end': 120, 'lines': [['short'], ['中文']]},
        ]
        widths = [[970, 80], [1020, 80], [350, 1002, 80], [350, 1370]]
        plan = {'dimensions': [1920, 1080], 'caption_clearance': {'widest': {'cue_id': '4'}},
                'caption_style': {'settings': {'native_characters_per_line': 60,
                                               'layout': {'max_width_px': 1500, 'target_max_width_px': 1100}},
                                  'glyph_readback': [
                                      {'cue_id': cue['cue_id'], 'glyph_boxes': [[0, 0, w, 40] for w in row]}
                                      for cue, row in zip(cues, widths, strict=True)]}}
        styles = [{'reference_fill_weight_px': 0, 'family': name, 'face': 'Regular'}
                  for name in ('Arial Unicode MS', 'Noto Sans SC')]
        preview = subtitle_preview_checks(plan, cues, styles, project_limit=62)
        self.assertEqual(preview['sample_frames']['one_target_line'], [0, 30])
        self.assertEqual(preview['sample_frames']['two_target_lines'], [60, 90])
        from fine_subtitle_preview import record_subtitle_editor_checks
        waiting = record_subtitle_editor_checks(preview, [('first', 0, 'pass', 'Actual lines checked')])
        self.assertEqual(waiting['editor_font_status'], 'pending-editor-confirmation')
        fallback = record_subtitle_editor_checks(preview, [
            ('font_r1', 0, 'fail', 'Edit page shows Open Sans'),
            ('font_r2', 0, 'pass', 'Edit page shows Noto Sans SC Regular'),
        ])
        self.assertEqual(fallback['editor_font_status'], 'needs-correction')
        corrected = record_subtitle_editor_checks(preview, [
            ('font_r1', 0, 'pass', 'Edit page shows Arial Unicode MS Regular'),
        ], previous=fallback)
        self.assertEqual(corrected['editor_font_status'], 'passed')
        focus = preview['rewrap_focus']
        character_focus = focus['rewrap_target_1_line_near_character_limit']
        self.assertEqual(character_focus['cue_id'], '2')
        self.assertEqual(character_focus['project_character_limit'], 62)
        self.assertEqual(character_focus['effective_character_limit'], 60)
        self.assertEqual(focus['rewrap_target_1_line_near_width']['sample'], 'rewrap_cue_2')
        self.assertEqual(preview['sample_frames']['rewrap_cue_2'], [30, 60])
        self.assertEqual(focus['rewrap_target_2_line_near_width']['region_line'], 2)
        self.assertEqual(focus['rewrap_chinese_near_width']['sample'], 'last')
        self.assertEqual(len(preview['rewrap_candidates']), 4)

    def test_resolve_font_report_distinguishes_conflict_and_missing(self):
        from fine_resolve_subtitle_regions import inspect_fonts, verify_fonts

        with TemporaryDirectory() as tmp:
            present_font = Path(tmp) / 'actual.ttf'
            present_font.write_bytes(b'test content')
            resolve = SimpleNamespace(Fusion=lambda: SimpleNamespace(FontManager=SimpleNamespace(
                GetFontList=lambda: {'Noto Sans SC': {'Regular': str(present_font)}})))
            styles = [{'family': family, 'face': 'Regular'} for family in ('Noto Sans SC', 'Heebo')]
            bindings = {f"{style['family']}|Regular": {'source': {'sha256': 'a'*64},
                        'postscript': 'ExpectedName', 'axes': {}} for style in styles}
            rows = inspect_fonts(resolve, styles, bindings)
            self.assertEqual([row['status'] for row in rows], ['different-version-or-face', 'missing'])
            with self.assertRaisesRegex(ValueError, 'Noto Sans SC.*Heebo.*--check-fonts'):
                verify_fonts(resolve, styles, bindings)

    def test_headless_title_fit_matches_rendered_edges_and_preserves_chinese_size(self):
        from fine_overlay import escaped, event, font_check, header
        from fine_title_headless import fit_course
        from fine_flying_titles import editable_compositions

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _,_,profile_path,font,family,style = make_fixture(root)
            profile = load(profile_path)
            text = {'target_course':{'topic':'An excellent university lecture',
                                     'venue':'Hall','date':'2015'},
                    'speaker':{'target_name':'Speaker','chinese_name':'Speaker'},
                    'chinese_course':{'topic':'The university teaching','venue':'Hall','date':'2015/11/13'}}
            templates = {k:Path(v['path']).read_text(encoding='utf-8') for k,v in profile['templates'].items()}
            comps = editable_compositions(profile,text,templates)
            work = root/'fit'
            work.mkdir()
            results,_ = fit_course(Runtime(root/'run',{}),comps,(1920,1080),{family+'|'+style:record(font)},
                                   font_check,{},header,event,escaped,work)
            self.assertEqual(set(results),set(text))
            self.assertEqual(len(results['target_course']['rows']),2)
            for block in results.values():
                rows = block['rows']
                self.assertTrue(all(box[0]==48 and box[2]-box[0]<=640 for box in rows))
                if block is not results['speaker']:
                    self.assertLessEqual(max(box[2] for box in rows)-min(box[2] for box in rows),4)
                self.assertLessEqual(rows[-1][3],853)
            chinese = next(x for x in results['chinese_course']['fields'] if x['text']==text['chinese_course']['topic'])
            self.assertAlmostEqual(chinese['size_px'],profile['styles']['chinese_course']['topic']['size']*1080,3)

            qa_work = root/'qa-fit'
            qa_work.mkdir()
            qa, _ = fit_course(Runtime(root/'run-qa', {}), comps, (1920,1080), {family+'|'+style:record(font)},
                               font_check, {}, header, event, escaped, qa_work,
                               {'content_category': 'qa', 'locale': 'mn'})
            qa_sizes = {field['text']: field['size_px'] for field in qa['target_course']['fields']}
            self.assertEqual((qa_sizes['Hall'], qa_sizes['2015']), (22, 22))
            self.assertEqual(qa_sizes[text['target_course']['topic']],
                             next(field['size_px'] for field in results['target_course']['fields']
                                  if field['text'] == text['target_course']['topic']))
            self.assertEqual(qa['chinese_course'], results['chinese_course'])

    def test_caption_readback_closes_all_unprotected_gaps(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = Runtime(root, {'handoff_id': 'fixture'})
            spans = [(0, 10), (15, 25), (30, 40), (50, 60), (110, 120), (250, 260)]
            rows = [{'track': 1, 'start': a, 'end': b, 'name': str(i), 'cue_id': str(i)}
                    for i, (a, b) in enumerate(spans, 1)]
            snapshot = {'main_frames': 260, 'settings': {'timelineFrameRate': '25'},
                        'provenance': 'headless-file-readback',
                        'tracks': {'subtitle': rows},
                        'markers': {'26': {'duration': 3, 'color': 'Green', 'note': 'Applause'}}}
            source = runtime.snapshot('timing', snapshot)
            snapshot = load(source['path'])
            restore = root / 'restore.json'
            adopt(restore, {'entries': [{'frame': 42, 'end': 42, 'asset_frames': [0, 6]}]})
            restored = {'snapshot': source, 'restore': record(restore)}
            review = root / 'caption-gaps.json'
            auto=final_caption_stage(runtime,snapshot,restored,review,'acoustic')
            self.assertEqual(load(auto['receipt']['path'])['decisions'][0]['close_mode'],'default-non-protected')
            self.assertEqual(load(auto['snapshot']['path'])['tracks']['subtitle'][3]['end'], 110)
            adopt(review, {'handoff_id': 'fixture', 'candidate_fingerprint': snapshot['fingerprint'],
                           'continuous': [{'frames': [0, 260], 'reason': 'Fixture speech',
                                           'evidence': 'Synthetic test'}],
                           'protected':[{'frames':[60,110],'reason':'event','evidence':'fixture'}]})
            result = final_caption_stage(runtime, snapshot, restored, review, 'acoustic')
            actual = load(result['snapshot']['path'])
            self.assertEqual([row['start'] for row in actual['tracks']['subtitle']], [0, 15, 30, 50, 110, 250])
            self.assertEqual([row['end'] for row in actual['tracks']['subtitle']], [15, 25, 40, 60, 250, 260])
            receipt = load(result['receipt']['path'])
            self.assertEqual([row['action'] for row in receipt['decisions']], ['close', 'preserve', 'preserve', 'preserve', 'close'])
            self.assertEqual(receipt['status'], 'final-caption-readback-passed')

    def test_caption_gaps_distinguish_picture_and_audio_protection(self):
        from fine_speech_silence import POLICY
        with TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = Runtime(root, {'handoff_id': 'fixture'})
            media = str(root / 'return.mp4')
            spans = [(0, 10), (15, 25), (30, 40), (45, 55), (60, 70), (75, 85), (90, 100), (106, 115)]
            rows = [{'track': 1, 'start': a, 'end': b, 'name': str(i), 'cue_id': str(i)}
                    for i, (a, b) in enumerate(spans, 1)]
            markers = {
                '8': {'duration': 25, 'color': 'Green', 'note': 'insert', 'customData': POLICY},
                '39': {'duration': 22, 'color': 'Green', 'note': 'insert；applause', 'customData': POLICY},
            }
            snap = {'main_frames': 115, 'settings': {'timelineFrameRate': '50'},
                    'provenance': 'headless-file-readback', 'markers': markers,
                    'tracks': {'subtitle': rows, 'video': [{'track': 1, 'start': 0, 'end': 115,
                                                           'src': 0, 'path': media}]}}
            source = runtime.snapshot('timing', snap)
            snapshot = load(source['path'])
            reference = root / 'source-reference.json'
            adopt(reference, {'events': [{'event_id': 'applause', 'kind': 'applause', 'ordinal': 1,
                                          'return_frames': [43, 45], 'return_preserved': True,
                                          'evidence': 'verified audible applause'}]})
            restore = root / 'restore.json'
            adopt(restore, {'source_reference': record(reference), 'entries': [
                {'frame': 56, 'end': 59, 'asset_frames': [0, 3], 'components': ['video']},
                {'frame': 72, 'end': 74, 'asset_frames': [0, 2], 'components': ['audio']},
            ]})
            review = root / 'caption-gaps.json'
            adopt(review, {'handoff_id': 'fixture', 'candidate_fingerprint': snapshot['fingerprint'],
                           'protected_events': [{'kind': 'insert', 'frames': [87, 89],
                                                 'evidence': 'verified no-caption insert'}]})
            result = final_caption_stage(runtime, snapshot, {'snapshot': source, 'restore': record(restore)},
                                         review, 'acoustic', handoff={'segments': [{'ordinal': 1, 'video': {'path': media}}]})
            actual = load(result['snapshot']['path'])
            self.assertEqual(actual['markers'], markers)
            self.assertEqual(actual['tracks']['video'], snap['tracks']['video'])
            self.assertEqual([r['end'] for r in actual['tracks']['subtitle']], [15, 30, 40, 60, 70, 85, 106, 115])

    def test_caption_gap_rechecks_applied_cutaway_against_final_edges(self):
        from fine_finishing_headless import finish
        from fine_timeline import PROVENANCE, rebind

        with TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = Runtime(root, {'handoff_id': 'fixture'})
            media = root / 'fixture.mov'
            media.write_bytes(b'fixture source identity')
            clip = {'track': 1, 'start': 0, 'end': 200, 'src': 0, 'path': str(media)}
            snap = rebind({'main_frames': 200, 'start': 0, 'end': 200, 'sources': {},
                           'settings': {'timelineFrameRate': '50'}, 'markers': {}, 'provenance': PROVENANCE,
                           'tracks': {'audio': [clip], 'video': [clip],
                                      'subtitle': [
                                          {'track': 1, 'start': 20, 'end': 70, 'name': 'a', 'cue_id': '1'},
                                          {'track': 1, 'start': 100, 'end': 170, 'name': 'b', 'cue_id': '2'},
                                      ]}})
            asset = record(media)
            handoff = {'audience': [{'media': asset, 'source_frames': [0, 180], 'source_rate': '50'}]}
            review = {'fades': {}, 'cutaways': [{
                'id': 'v3', 'media': asset, 'frames': [70, 145], 'source_frames': [30, 105],
                'safe_timeline_frames': [55, 174], 'safe_source_frames': [15, 150],
                'cover_frames': [72, 77], 'picture_verified': True, 'evidence': 'verified cover',
            }]}
            with self.assertRaisesRegex(ValueError, '保留画面'):
                finish(snap, handoff, {**review, 'host_speech': [
                    {'frames': [75, 85], 'evidence': 'moderator on microphone'},
                ]}, {})
            applied, _, cutaways = finish(snap, handoff, review, {})
            restored = {'snapshot': runtime.snapshot('finishing', applied)}
            protected = [{'frames': [150, 159], 'evidence': 'moderator on microphone'}]
            for suffix, receipt, expected in (
                    ('clear', {}, [70, 170]),
                    ('kept', {'retained_cuts': protected}, [70, 145]),
                    ('host', {'host_speech': protected}, [70, 145])):
                finishing = root / f'applied-{suffix}.json'
                adopt(finishing, {'cutaways': cutaways, **receipt})
                result = final_caption_stage(
                    runtime, applied, restored, root / 'no-review.json', 'acoustic', handoff,
                    finishing=record(finishing))
                after = load(result['snapshot']['path'])
                self.assertEqual(after['tracks']['subtitle'][0]['end'], 100)
                self.assertEqual(after['tracks']['audio'], snap['tracks']['audio'])
                v3 = next(row for row in after['tracks']['video'] if row['track'] == 3)
                self.assertEqual([v3['start'], v3['end']], expected)
                alignment = load(result['receipt']['path'])['final_cutaway_alignment'][0]
                self.assertEqual(alignment['status'], 'retained-exception' if receipt else 'realigned-final')

    def test_audience_reuse_boundary_is_measured_after_first_cutaway_ends(self):
        from fine_finishing_headless import finish, realign_cutaways
        from fine_timeline import PROVENANCE, rebind

        with TemporaryDirectory() as temp:
            media = Path(temp) / 'audience.mov'
            media.write_bytes(b'audience fixture')
            asset = record(media)
            handoff = {'audience': [{'media': asset, 'source_frames': [0, 400], 'source_rate': '50'}]}
            clip = {'track': 1, 'start': 0, 'end': 15700, 'src': 0, 'path': str(media)}
            initial = rebind({'main_frames': 15700, 'start': 0, 'end': 15700, 'sources': {},
                              'settings': {'timelineFrameRate': '50'}, 'markers': {}, 'provenance': PROVENANCE,
                              'tracks': {'audio': [clip], 'video': [clip], 'subtitle': []}})
            first = {'id': 'first', 'media': asset, 'frames': [100, 175], 'source_frames': [10, 85],
                     'safe_timeline_frames': [100, 191], 'safe_source_frames': [10, 101],
                     'cover_frames': [120, 125], 'picture_group': 'same-picture',
                     'evidence': 'visual fixture', 'picture_verified': True}
            second = {**first, 'id': 'second', 'frames': [15175, 15275], 'source_frames': [100, 200],
                      'safe_timeline_frames': [15174, 15275], 'safe_source_frames': [99, 200],
                      'cover_frames': [15200, 15205]}
            review = {'fades': {}, 'cutaways': [first, second]}
            too_short = {**first, 'frames': [100, 174], 'source_frames': [10, 84]}
            with self.assertRaisesRegex(ValueError, '1.5 秒'):
                finish(initial, handoff, {**review, 'cutaways': [too_short]}, {})
            near = {**second, 'frames': [15174, 15275], 'source_frames': [99, 200]}
            with self.assertRaisesRegex(ValueError, '不足 5 分钟'):
                finish(initial, handoff, {**review, 'cutaways': [near, first]}, {})
            applied, _, planned = finish(initial, handoff, review, {})
            self.assertEqual([row['frames'] for row in planned], [[100, 175], [15175, 15275]])
            applied['tracks']['subtitle'] = [{'track': 1, 'start': 173, 'end': 176, 'name': 'a', 'cue_id': '1'}]
            final, aligned = realign_cutaways(rebind(applied), handoff, planned, (), ())
            self.assertEqual(aligned[0]['frames'], [100, 175])
            self.assertEqual(aligned[0]['status'], 'retained-exception')
            self.assertEqual([row['start'] for row in final['tracks']['video'] if row['track'] == 3], [100, 15175])

    def test_restored_applause_and_laughter_use_reviewed_kinds(self):
        from copy import deepcopy
        from fine_finishing_headless import apply_native_fades
        clips = {key: dict(track=1, start=a, end=a+25, src=src, path=path)
                 for key, a, src, path in [('a', 0, 10, 'x'), ('b', 25, 76, 'x'),
                                           ('c', 50, 163, 'x'), ('d', 76, 210, 'x'),
                                           ('e', 101, 300, 'y'), ('f', 126, 350, 'y'),
                                           ('g', 151, 400, 'y')]}
        kinds = {key: 'applause' for key in clips}
        kinds.update(f='laughter', g='interaction')
        review = {'fades': {key: dict(safe_in=[x['start'], x['start']+8],
                                      safe_out=[x['end']-8, x['end']], evidence='checked')
                            for key, x in clips.items() if key != 'f'}}
        before = {'tracks': {'audio': [{**x, 'fade_in_frames': 8, 'fade_out_frames': 8}
                                       for x in clips.values()]}}
        after = deepcopy(before)
        receipt = apply_native_fades(before, after, review, clips, kinds)
        expected = [(8, 0), (0, 0), (0, 8), (8, 8), (8, 8), (0, 0), (8, 8)]
        for rows in (receipt, after['tracks']['audio']):
            self.assertEqual([(x['fade_in_frames'], x['fade_out_frames']) for x in rows], expected)
        self.assertEqual(receipt[1]['internal'], ['in', 'out'])
        self.assertEqual(before['tracks']['audio'][5]['fade_in_frames'], 8)
        review['continuous_native_audio'] = [{'events': ['a', 'b'], 'evidence': 'same applause'}]
        self.assertEqual(apply_native_fades(after, deepcopy(after), review, clips, kinds), receipt)

    def test_same_applause_preserves_natural_fade_and_skips_internal_cut(self):
        from fine_finishing_headless import finish
        from fine_timeline import PROVENANCE, rebind

        with TemporaryDirectory() as temp:
            media = Path(temp) / 'applause.mov'
            media.write_bytes(b'fixture source identity')
            clip = {'track': 1, 'start': 0, 'end': 120, 'src': 0, 'path': str(media)}
            events = {'a': {**clip, 'end': 60}, 'b': {**clip, 'start': 60, 'src': 60}}
            snap = rebind({'main_frames': 120, 'start': 0, 'end': 120, 'sources': {}, 'provenance': PROVENANCE,
                           'settings': {'timelineFrameRate': '50'}, 'markers': {},
                           'tracks': {'audio': list(events.values()), 'video': [clip], 'subtitle': []}})
            fades = {key: {'safe_in': [event['start'], event['start'] + 8],
                           'safe_out': [event['end'] - 8, event['end']], 'evidence': 'auditioned'}
                     for key, event in events.items()}
            fades['a']['existing_source_fades'] = ['in']
            review = {'fades': fades, 'cutaways': [],
                      'continuous_native_audio': [{'events': ['a', 'b'], 'evidence': 'one applause'}]}
            after, receipt, _ = finish(snap, {}, review, events)
            self.assertEqual([(row['fade_in_frames'], row['fade_out_frames']) for row in receipt],
                             [(0, 0), (0, 8)])
            self.assertEqual([(row['fade_in_frames'], row['fade_out_frames'])
                              for row in after['tracks']['audio']], [(0, 0), (0, 8)])
            skipped = {**events, 'b': {**events['b'], 'src': 76}}
            disjoint = rebind({**snap, 'tracks': {**snap['tracks'], 'audio': list(skipped.values())}})
            with self.assertRaisesRegex(ValueError, '源帧相接'):
                finish(disjoint, {}, review, skipped)

    def test_parallel_cli_check(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            from fine_batch import batch
            entries=[]
            for name in ('a','b'):
                handoff,config,profile,*_=make_fixture(root/name)
                entries.append({'handoff':str(handoff),'config':str(config),'profile':str(profile),
                                'stop_after':'check','scene_workers':1})
            manifest=root/'batch.json'
            obs.atomic(manifest,{'runs':entries})
            result=batch(manifest,2,root/'report.json')
            self.assertEqual([r['status'] for r in result['runs']],['checked','checked'])
            self.assertTrue(all(r['exit_code']==0 for r in result['runs']))
            self.assertTrue(all(Path(r['report']).is_file() for r in result['runs']))

    def test_batch_cli_rejects_stale_delivery_and_preserves_other_results(self):
        from fine_batch import __file__ as batch_script

        with TemporaryDirectory() as temp:
            root = Path(temp)
            good, *_ = make_fixture(root / 'good')
            stale_run = root / 'stale-run'
            obs.atomic(stale_run / 'state.json', {
                'status': 'delivered',
                'invocations': [{'dispatch_id': 'previous', 'status': 'delivered', 'end_epoch': 1}],
            })
            manifest = root / 'batch.json'
            report = root / 'report.json'
            obs.atomic(manifest, {'runs': [
                {'handoff': str(good), 'stop_after': 'check'},
                {'handoff': str(good), 'run': str(root / 'waiting'),
                 'adapter_registry': str(root / 'no-local-adapters.json')},
                {'handoff': str(root / 'missing-handoff.json'), 'run': str(stale_run)},
                {'run': str(root / 'missing-field')},
                {'handoff': str(good), 'run': str(root / 'duplicate')},
                {'handoff': str(good), 'run': str(root / 'duplicate')},
                {'handoff': str(good), 'scene_workers': True},
            ]})
            manifest.write_text(manifest.read_text(encoding='utf-8'), encoding='utf-8-sig')
            finished = subprocess.run([sys.executable, '-B', batch_script, '--manifest', str(manifest),
                                       '--report', str(report)], capture_output=True)
            self.assertEqual(finished.returncode, 1, finished.stderr)
            result = load(report)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual([row['entry'] for row in result['runs']], list(range(1, 8)))
            self.assertEqual([row['field'] for row in result['runs'][3:]], ['handoff', 'run', 'run', 'scene_workers'])
            self.assertTrue(all(row['status'] == 'failed' and row['exit_code'] is None for row in result['runs'][3:]))
            self.assertFalse((root / 'duplicate').exists())
            rows = {Path(row['run']).name: row for row in result['runs'][:3]}
            self.assertEqual(rows['headless-rc19']['status'], 'checked')
            self.assertEqual(rows['waiting']['status'], 'pending-local-adapter')
            self.assertEqual(rows['waiting']['pending']['stage'], '5.1_alignment')
            failed = rows['stale-run']
            self.assertEqual(failed['status'], 'failed')
            self.assertEqual(failed['exit_code'], 1)
            self.assertIn('missing-handoff.json', Path(failed['log']).read_text(encoding='utf-8'))
            self.assertNotIn('invocation_id', failed)
            self.assertEqual(load(stale_run / 'state.json')['status'], 'delivered')

    def test_new_base_uses_distinct_handoff_and_old_directory_stays_bound(self):
        from fine_headless import handoff_binding, register_local_intake
        from fine_runtime import run_directory

        with TemporaryDirectory() as temp:
            root=Path(temp)
            path,*_=make_fixture(root)
            handoff,_=read_handoff(path)
            previous=handoff_binding(path)
            old_run=run_directory(path)
            Runtime(old_run,previous).save()
            candidate=root/'local-new-base.json'
            shared=load(handoff['shared_plan']['path'])
            old_base=Path(shared['segments'][0]['video'])
            base=root/'new-base.mov'
            shutil.copyfile(old_base,base)
            base_ref=record(base)
            shared['segments'][0].update(video=str(base),base=base_ref)
            new_shared=root/'local-shared.json'
            obs.atomic(new_shared,shared)
            registration=root/'local-registered.json'
            receipt=root/'local-base-receipt.json'
            obs.atomic(receipt,{'status':'locally-file-verified','ordinal':1,'video':base_ref,
                                'frames':[0,150],'video_frames':150,'rate':'25'})
            row=handoff['segments'][0]
            row.update(base=base_ref,task_id='local-new')
            obs.atomic(registration,{'1':{'ordinal':1,'language':handoff['language'],
                       'record_kind':'user-confirmed-local-media','local_return_id':'local-new',
                       'original_media':base_ref,'return_media':row['video'],'export_receipt':record(receipt)}})
            handoff.update(shared_plan=record(new_shared),provenance={'scope':'user-confirmed-local-source',
                'user_instruction':'Fixture new base','local_media_registration':record(registration),
                'remote_platform_receipts':None})
            handoff['handoff_id']=digest({k:v for k,v in handoff.items() if k!='handoff_id'})
            obs.atomic(candidate,handoff)
            registered=register_local_intake(candidate)
            self.assertEqual(register_local_intake(candidate),registered)
            adopted,_=read_handoff(registered)
            self.assertNotEqual(adopted['handoff_id'],previous['handoff_id'])
            self.assertNotEqual(run_directory(registered),old_run)
            self.assertEqual(handoff_binding(path),previous)
            obs.atomic(path,{**load(path),'team_version':'replacement'})
            self.assertNotEqual(run_directory(path),old_run)
            with self.assertRaisesRegex(ValueError,'Run input binding changed'):
                Runtime(old_run,handoff_binding(path))

    def test_source_reference_requests_the_blocking_input(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            handoff_path, *_ = make_fixture(root)
            handoff, course = read_handoff(handoff_path)
            run = handoff_path.parent / 'headless-rc19'
            review = run / 'reviews' / 'source-reference.json'
            existing = handoff_path.parent / 'source-reference.json'
            registry = root / 'return-tasks.json'
            tasks = load(registry)
            review_contents = load(review)
            rt = Runtime(run, {'handoff_id': handoff['handoff_id']})

            def blocked():
                with rt.invocation():
                    rt.stage('5.2_source_reference', [], lambda: source_reference_stage(rt, handoff, course, review, existing))
                state = load(rt.state_path)
                return state['status'], Path(state['pending']['outputs_needed_from_agent'][0]).resolve()

            registry.unlink()
            self.assertEqual(blocked(), ('needs-evidence', registry.resolve()))
            review.unlink()
            self.assertEqual(blocked(), ('needs-evidence', registry.resolve()))
            for invalid in (b'{', {**tasks, 'task': {**tasks['task'], 'base_sha256': 'wrong'}}):
                with self.subTest(invalid=invalid):
                    if isinstance(invalid, bytes):
                        registry.write_bytes(invalid)
                    else:
                        obs.atomic(registry, invalid)
                    self.assertEqual(blocked(), ('needs-evidence', registry.resolve()))
            items = load(rt.run / 'request-items' / '5.2_source_reference.json')['items']
            self.assertEqual(items[0]['shared_plan'], handoff['shared_plan']['path'])
            self.assertEqual(items[0]['language'], handoff['language_code'])
            obs.atomic(registry, tasks)
            self.assertEqual(blocked(), ('needs-agent', review.resolve()))
            piece = review_contents['pieces'][0]
            proof_path = Path(piece['evidence']['path'])
            valid_proof = load(proof_path)
            obs.atomic(proof_path, {**valid_proof, 'return_audio_checked': False})
            piece['evidence'] = record(proof_path)
            obs.atomic(review, review_contents)
            self.assertEqual(blocked(), ('needs-evidence', proof_path.resolve()))
            item = load(rt.run / 'request-items' / '5.2_source_reference.json')['items'][0]
            self.assertEqual((item['piece_id'], item['ordinal'], item['fields']), ('head', 1, ['return_audio_checked']))
            self.assertEqual(Path(item['review_path']), review)
            self.assertIn('SHA-256', item['reason'])
            obs.atomic(proof_path, valid_proof)
            piece['evidence'] = record(proof_path)
            obs.atomic(review, review_contents)
            self.assertIn('reference', source_reference_stage(rt, handoff, course, review, existing))

    def test_batch_requires_a_current_record_even_after_zero_exit(self):
        from fine_batch import batch

        with TemporaryDirectory() as temp:
            root = Path(temp)
            run = root / 'run'
            obs.atomic(run / 'state.json', {'status': 'delivered',
                'invocations': [{'dispatch_id': 'previous', 'status': 'delivered', 'end_epoch': 1}]})
            manifest = root / 'batch.json'
            obs.atomic(manifest, {'runs': [{'handoff': str(root / 'handoff.json'), 'run': str(run)}]})
            with patch('fine_batch.subprocess.run', return_value=SimpleNamespace(returncode=0)):
                result = batch(manifest, 1, root / 'report.json')
            row, = result['runs']
            self.assertEqual(row['exit_code'], 0)
            self.assertEqual(row['status'], 'failed')
            self.assertIn('completed invocation record', row['error'])

    def test_a1_silence_uses_fixed_padding_and_replaces_existing_color_markers(self):
        from fine_speech_silence import LEGACY_POLICY, silence_plan
        snapshot = {'settings': {'timelineFrameRate': '50'}, 'start': 0, 'end': 110,
                    'main_frames': 100, 'track_meta': {},
                    'markers': {
                        '8': {'color': 'Yellow', 'duration': 1, 'customData': ''},
                        '43': {'color': 'Green', 'duration': 1, 'customData': LEGACY_POLICY},
                        '48': {'color': 'Blue', 'duration': 1, 'customData': LEGACY_POLICY},
                        '49': {'color': 'Red', 'duration': 1, 'customData': LEGACY_POLICY},
                    },
                    'tracks': {'video': [], 'audio': [], 'subtitle': [
                        {'start': 3, 'end': 19}, {'start': 63, 'end': 80}]}}
        speech = [{'start': a*320, 'end': b*320} for a, b in [(3, 20), (34, 39), (62, 81)]]
        event = {'frames': [43, 48], 'event_id':'laughter', 'reason': 'laughter', 'evidence': 'fixture'}
        red = {'frames': [47, 50], 'side': 'previous_tail', 'reason': '待复听', 'evidence': 'fixture'}
        review = {'protected': [event], 'uncertain': [red]}
        marked, plan = silence_plan(snapshot, speech, review, [event], rough_groups=[])
        self.assertEqual(plan['remove_frames'], [[26, 43], [48, 59], [87, 100]])
        self.assertEqual(plan['checks']['isolated_samples'], [[34*320, 39*320]])
        self.assertEqual(plan['checks']['tail_candidates'], [[87, 100]])
        self.assertEqual(marked['markers']['43']['duration'], 5)
        self.assertEqual(marked['markers']['48']['color'], 'Blue')
        self.assertEqual(marked['markers']['48']['duration'], 11)
        self.assertEqual(marked['markers']['8'], snapshot['markers']['8'])
        self.assertNotIn('49', marked['markers'])
        predicted = plan['predicted']
        self.assertEqual(predicted['markers']['26']['color'], 'Green')
        self.assertEqual(predicted['markers']['26'], marked['markers']['43'])
        self.assertEqual(predicted['markers']['8'], snapshot['markers']['8'])
        self.assertEqual(set(predicted['markers']), {'8', '26'})
        self.assertEqual(predicted['tracks']['subtitle'][-1]['end'], 52)
        self.assertEqual(predicted['end'], 69)

    def test_silence_cuts_even_one_frame_without_speaker_or_camera_review(self):
        from fine_review_templates import _protection_template
        from fine_speech_silence import POLICY, silence_plan

        template = _protection_template('handoff', 'snapshot', [{}])
        self.assertNotIn('short_speech_pauses', template)
        self.assertEqual(template['policy'], POLICY)
        for gap in (0, 1, 24, 25, 26):
            with self.subTest(gap=gap):
                next_start = 30 + gap
                snapshot = {'settings': {'timelineFrameRate': '50'}, 'start': 0, 'end': 100,
                            'main_frames': 100, 'track_meta': {}, 'markers': {},
                            'tracks': {'video': [], 'audio': [], 'subtitle': [
                                {'start': 3, 'end': 21}, {'start': next_start, 'end': 85}]}}
                speech = [{'start': a * 320, 'end': b * 320} for a, b in [(3, 20), (next_start, 85)]]
                legacy = {'short_speech_pauses': {
                    f'27-{27 + gap}': {'same_speaker_and_camera': True, 'evidence': 'fixture'}}}
                for fields in ({}, legacy):
                    marked, plan = silence_plan(snapshot, speech, {'protected': [], **fields}, [],
                                                rough_groups=[])
                    expected = ([[27, 27 + gap]] if gap else []) + [[91, 100]]
                    self.assertEqual(plan['remove_frames'], expected)
                    self.assertEqual('27' in marked['markers'], bool(gap))
                    self.assertNotIn('retained_short_speech_pauses', plan['checks'])

    def test_rough_cue_split_across_scenes_survives_ripple_and_one_frame_intrusion_fails(self):
        from copy import deepcopy
        from fine_headless_integrity import rough_cue_audio
        from fine_speech_silence import silence_plan
        from fine_timeline import PROVENANCE, apply_blue, media_row, rebind

        # Segment 2 begins at frame 30. Two separated sentences belong to
        # the same original cue, and a camera cut falls in its long pause.
        with TemporaryDirectory() as tmp:
            files = [Path(tmp)/name for name in ('one.mov', 'two.mov')]
            for path in files:
                path.write_bytes(path.name.encode())
            handoff = {'segments': [{'ordinal': i, 'video': record(path), 'video_rate': '25'}
                                    for i, path in enumerate(files, 1)]}
            clips = [media_row(files[0], 0, 30, 0, 1), media_row(files[1], 30, 80, 0, 1),
                     media_row(files[1], 80, 170, 50, 1)]
            rows = [(1, 1, 2, 21), (2, 1, 30, 45), (2, 1, 120, 137), (2, 2, 146, 164)]
            ledger = {'spans': [], 'caption_templates': []}
            for n, (ordinal, cue, a, b) in enumerate(rows):
                key = [ordinal, handoff['segments'][ordinal - 1]['video']['sha256']]
                base = 0 if ordinal == 1 else 30
                ledger['spans'].append({'span_id': str(n), 'ordinal': ordinal, 'key': key,
                                        'src': [a - base, b - base]})
                ledger['caption_templates'].append({'row_id': str(n),
                    'tgt_parts': [[f's{ordinal}-c{cue}', 0, 1]]})
            snapshot = rebind({'settings': {'timelineFrameRate': '25'}, 'start': 0, 'end': 170,
                'main_frames': 170, 'track_meta': {}, 'markers': {}, 'sources': {}, 'provenance': PROVENANCE,
                'tracks': {'video': clips, 'audio': deepcopy(clips), 'subtitle': [
                    {'start': a, 'end': b, 'track': 1} for _, _, a, b in rows]}})
            speech = [{'start': a*640, 'end': b*640} for _, _, a, b in rows]
            groups = rough_cue_audio(ledger, handoff, snapshot)
            self.assertEqual([g['frames'] for g in groups], [[2, 21], [30, 137], [146, 164]])
            marked, plan = silence_plan(snapshot, speech, {'protected': []}, [], rough_groups=groups)
            self.assertEqual(plan['remove_frames'], [[27, 28], [143, 144]])
            self.assertEqual(set(marked['markers']), {'27', '143'})
            after = apply_blue(marked, plan)
            actual = rough_cue_audio(ledger, handoff, after)
            self.assertEqual([g['frames'] for g in actual], [[2, 21], [29, 136], [144, 162]])
            self.assertEqual(actual[1]['src'], [0, 107])
            with self.assertRaisesRegex(ValueError, '侵入粗剪字幕 s2-c1'):
                apply_blue(marked, {**plan, 'remove_frames': [[79, 80]]})
            damaged = deepcopy(after)
            damaged['tracks']['audio'][2]['src'] += 1
            with self.assertRaisesRegex(ValueError, '粗剪字幕 s2-c1'):
                rough_cue_audio(ledger, handoff, damaged)
            _, reserved = silence_plan(snapshot, speech, {'protected': []}, [], rough_groups=groups,
                                       restore_reservations=[[27, 28]])
            self.assertEqual(reserved['remove_frames'], [[143, 144]])

    def test_pending_sound_preserves_continuous_a1_and_cuts_isolated_sound(self):
        from fine_speech_silence import silence_plan

        snapshot = {'settings': {'timelineFrameRate': '50'}, 'start': 0, 'end': 100,
                    'main_frames': 100, 'track_meta': {}, 'markers': {},
                    'tracks': {'video': [], 'audio': [], 'subtitle': [
                        {'start': 3, 'end': 19}, {'start': 63, 'end': 80}]}}
        snapshot['fingerprint'] = fingerprint(snapshot)
        speech = [{'start': a * 320, 'end': b * 320} for a, b in [(3, 20), (34, 39), (62, 81)]]
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source, audio, receipt = (root / name for name in ('snapshot.json', 'A1.wav', 'evidence.json'))
            obs.atomic(source, snapshot)
            import wave
            import numpy as np
            samples = np.tile([1000, -1000], 320 * 39 // 2).astype('<i4')
            for start, end in [(28, 30), (34, 39), (40, 53)]:
                samples[(start-22)*320:(end-22)*320] *= 100
            with wave.open(str(audio), 'wb') as wav:
                wav.setparams((1, 4, 16000, 0, 'NONE', 'not compressed'))
                wav.writeframes(samples.tobytes())
            obs.atomic(receipt, {'source_snapshot': record(source), 'timeline_frames': [22, 61],
                                 'A1': record(audio)})
            pending = {'frames': [40, 53], 'continuous': True, 'reason': '声音无法辨认', 'evidence': '复听及边界证据',
                       'a1_evidence': record(receipt)}
            isolated = {**pending, 'frames': [26, 40]}
            pending['frames'] = [39, 55]
            legacy = {**pending, 'frames': [54, 57]}
            del legacy['continuous']
            review = {'protected': [], 'pending_sounds': [isolated, pending, legacy]}
            marked, plan = silence_plan(snapshot, speech, review, [], rough_groups=[])
            self.assertEqual(plan['remove_frames'], [[26, 40], [53, 59], [87, 100]])
            self.assertNotIn('34', marked['markers'])
            self.assertEqual(marked['markers']['40']['color'], 'Red')
            self.assertEqual(plan['predicted']['markers']['26']['color'], 'Red')
            self.assertEqual(plan['predicted']['markers']['26']['duration'], 13)
            with self.assertRaisesRegex(ValueError, '当前 A1 局部取证'):
                silence_plan(snapshot, speech, {'protected': [], 'pending_sounds': [
                    {**pending, 'frames': [20, 59]}]}, [], rough_groups=[])

    def test_alignment_stage_propagates_soft_review(self):
        from fine_edit import AlignmentSoftReview
        from fine_headless import alignment_stage
        runtime = SimpleNamespace(run=Path('fixture-run'))
        flagged = AlignmentSoftReview([{'id': 'align-seg-01'}])
        with (patch('fine_headless.freeze_baseline'),
              patch('fine_headless.align', side_effect=flagged) as align,
              self.assertRaises(AlignmentSoftReview) as failure):
            alignment_stage(runtime, {}, Path('adapter.json'), None)
        self.assertIs(failure.exception, flagged)
        self.assertNotIn('review_path', align.call_args.kwargs)

    def test_full_pipeline(self):
        # Real course names and the hashed media cache can exceed MAX_PATH.
        retained = os.environ.get('LV_SINGLE_WORKFLOW_FIXTURE')
        if retained and any(Path(retained).iterdir()):
            self.fail('Retained sample requires an empty directory')
        with (nullcontext(obs.io_path(Path(retained))) if retained else
              TemporaryDirectory(prefix='rc19-headless-long-course-regression-',
                                 dir=obs.io_path(gettempdir()))) as tmp:
            root=Path(tmp)
            handoff_path,config,profile,font,family,style=make_fixture(root)
            handoff,course=read_handoff(handoff_path)
            run=handoff_path.parent/'headless-rc19'
            args=SimpleNamespace(reviews=None,stop_after='delivery',config=config,adapter_registry=None,
                                 sentence_review=None,profile=profile)
            binding={'handoff_id':handoff['handoff_id'],'handoff':str(handoff_path),'handoff_sha256':obs.sha(handoff_path)}

            def step():
                runtime=Runtime(run,binding,workers=1)
                def fixture_scan(args):
                    from dataclasses import asdict
                    from fractions import Fraction
                    from scene_detection import PROFILE, probe, blocks_for
                    source=probe(args.video)
                    blocks=blocks_for(source['frames'],Fraction(source['rate']),args.block_seconds)
                    obs.atomic(args.report,{'profile':PROFILE,'source':source,'block_seconds':args.block_seconds,
                        'coverage':[dict(asdict(b),decoded=b.read_end-b.read_start) for b in blocks],'candidates':[]})
                speech = [{'start':0,'end':16000}, {'start':16000,'end':32000}, {'start':96000,'end':108800}]
                event = {'frames':[125,130],'event_id':'e','reason':'laughter','evidence':'mapped return'}
                def measured_speech(signal, options):
                    return speech if len(signal)>=108800 else [
                        {'start':row['start'],'end':min(row['end'],len(signal))}
                        for row in [speech[0],{'start':max(18560,len(signal)-12800),'end':len(signal)}]
                        if row['start']<len(signal)]
                with (patch('faster_whisper.vad.get_speech_timestamps', side_effect=measured_speech),
                      patch('fine_headless.return_events',return_value=[event]),
                      patch('fine_headless.verify_source_row')):
                    if find_spec('scenedetect') is None:
                        with patch('fine_edit.scan_video',fixture_scan),runtime.invocation():
                            execute(runtime,handoff,course,args)
                    else:
                        with runtime.invocation():
                            execute(runtime,handoff,course,args)
                return runtime.state
            def snap(stage):
                return load(state['stages'][stage]['result']['snapshot']['path'])
            def review(name,snapshot,**fields):
                obs.atomic(run/'reviews'/(name+'.json'),{'handoff_id':handoff['handoff_id'],
                    'candidate_fingerprint':snapshot['fingerprint'],**fields})
            with patch('fine_headless.adapter_config', side_effect=PermissionError('fixture')):
                state = step()
            self.assertEqual(state['status'], 'pending-local-adapter')
            self.assertEqual(state['pending']['stage'], '5.1_alignment')
            # One failing adapter invocation must identify its configuration, segment and persistent log.
            bad = root/'failing-adapter.json'
            adapter = load(config)
            adapter['argv'] = [sys.executable, '-c', 'raise SystemExit(23)', *adapter['argv'][2:]]
            obs.atomic(bad, adapter)
            args.config = bad
            with self.assertRaises(ValueError):
                step()
            from fine_workflow import describe_run
            diagnosis = describe_run(run)
            failure = diagnosis['failure']
            self.assertEqual((diagnosis['status'], failure['stage']), ('failed', '5.1_alignment'))
            call = failure['failed_calls'][-1]
            self.assertEqual((call['operation'], call['exit_code'], call['segment']), ('ctc', 23, '01'))
            self.assertEqual(Path(call['adapter_config']), bad)
            self.assertTrue(Path(call['log']).is_file())
            args.config = config
            state=step()
            self.assertEqual(state['stages']['handoff_check']['attempts'][-1]['status'], 'cache-hit')
            initial=snap('5.2_assembly')
            # 5.7_restore now runs BEFORE 5.5_5.6_silence so restored V1+A1 inserts are visible on the comparison axis
            self.assertEqual(state['pending']['stage'],'5.7_restore',state['pending'])
            self.assertNotIn('5.10_a1_volume',state['stages'])
            self.assertEqual({Path(r['path']).name for r in initial['tracks']['video'] if r['track']==2},
                             {'rough.mov'})
            from fine_headless import with_a1_gains
            from fine_headless_integrity import require_audit
            from fine_timeline import rebind
            from copy import deepcopy
            partial, changes = with_a1_gains(initial,{},[{'frames':[3,12],'gain_db':-2}])
            self.assertEqual(changes,[{'frames':[3,12],'before_db':0,'after_db':-2}])
            self.assertEqual([(r['start'],r['end'],r.get('gain_db',0)) for r in partial['tracks']['audio']
                              if r['track']==1 and r['start']<12],[(0,3,0),(3,12,-2)])
            require_audit(run,handoff,partial)
            damaged=deepcopy(initial)
            damaged['tracks']['subtitle'].pop()
            with self.assertRaises(ValueError):
                require_audit(run,handoff,rebind(damaged))
            with self.assertRaises(ValueError):
                require_audit(run,handoff,initial,cuts=[[8,10]])
            from fine_finishing_headless import native_restoration, restoration_readback
            from fine_timeline import apply_inserts
            from timeline_delta import replacement_plan
            before = rebind({**initial, 'tracks': {**initial['tracks'], 'subtitle': []}})
            source_ref = load(run/'source-reference.json')
            event = {'event_id':'native', 'ordinal':1, 'kind':'smile', 'source_frames':[0,10],
                     'return_frames':[0,5], 'restore_components':['video']}
            proof = {'range':[0,5], 'restore_components':['video'], 'evidence':'Synthetic fixture',
                     'speech_boundaries_verified':True, 'picture_boundaries_verified':True}
            with self.assertRaisesRegex(ValueError, '等长'):
                entry = native_restoration(event,proof,before,handoff,source_ref)
                replacement_plan(before,[entry])
            event['source_frames'] = [0,5]
            entry = native_restoration(event,proof,before,handoff,source_ref)
            after = apply_inserts(before,replacement_plan(before,[entry]))
            self.assertEqual(after['tracks']['audio'],before['tracks']['audio'])
            _, receipt = restoration_readback(before,after,after,[entry],[event],{'native':proof})
            self.assertTrue(receipt['native']['target_audio_preserved'])
            with self.assertRaisesRegex(ValueError, '普通原语讲话'):
                native_restoration({**event,'kind':'speech'},proof,before,handoff,source_ref)
            # Chanting audio-only must be rejected (requires V1+A1 to avoid closed-mouth audio)
            chanting_audio_only = {**event, 'kind': 'chanting', 'source_frames': [0, 10],
                                   'restore_components': ['audio'], 'audio_source_frames': [2, 7]}
            proof.update(restore_components=['audio'],audio_source_frames=[2,7],original_av_verified=True,
                         source_audio_content_checked=True,unrelated_source_speech_excluded=True,
                         audio_boundary_evidence='Synthetic fixture')
            with self.assertRaisesRegex(ValueError, '严禁仅恢复音频'):
                native_restoration(chanting_audio_only, proof, before, handoff, source_ref)
            # Laughter audio-only requires explicit off_camera_audio_only + mouth_sync_evidence
            event.update(kind='laughter',source_frames=[0,10],restore_components=['audio'],
                         audio_source_frames=[2,7])
            with self.assertRaisesRegex(ValueError, 'off_camera_audio_only'):
                native_restoration(event, proof, before, handoff, source_ref)
            event.update(off_camera_audio_only=True, mouth_sync_evidence='Off-camera audience cutaway')
            proof.update(off_camera_audio_only=True, mouth_sync_evidence='Off-camera audience cutaway')
            entry = native_restoration(event,proof,before,handoff,source_ref)
            after = apply_inserts(before,replacement_plan(before,[entry], allow_audio_only=True))
            audio, receipt = restoration_readback(before,after,after,[entry],[event],{'native':proof})
            self.assertEqual(audio['native']['src'],2)
            self.assertEqual(receipt['native']['audio_source_frames'],[2,7])
            self.assertEqual([r['path'] for r in after['tracks']['video']],
                             [r['path'] for r in before['tracks']['video']])
            # Complete 5.7_restore BEFORE 5.5_5.6_silence
            frame=initial['tracks']['subtitle'][0]['end']
            review('restore',initial,boundaries={'i':{'range':[frame,frame],'evidence':'fixture acoustic boundary',
                'speech_boundaries_verified':True,'picture_boundaries_verified':True,'original_av_verified':True,
                 'restore_components':['video','audio'],'audio_source_frames':[0,25],
                 'source_audio_content_checked':True,'unrelated_source_speech_excluded':True}})
            state=step()
            self.assertEqual(state['pending']['stage'],'5.5_5.6_silence',state['pending'])
            restored=snap('5.7_restore')
            self.assertEqual(restored['main_frames'],175)
            restore_result=state['stages']['5.7_restore']['result']
            readback=load(restore_result['restore']['path'])
            self.assertEqual(readback['component_readback']['i']['audio_source_frames'],[0,25])
            self.assertEqual(readback['output_audio_track'],'A1')
            self.assertTrue(readback['applied_before_silence'])
            from fine_speech_silence import LEGACY_POLICY, POLICY
            scan = next((run/'silence').glob('a1-speech-*.json'))
            request = load(run/'request-items'/'5.5_5.6_silence.json')['items'][0]
            self.assertEqual(request['speech_scan']['sha256'],record(scan)['sha256'])
            self.assertEqual(request['policy'], POLICY)
            self.assertNotIn('short_speech_pause_candidates', request)
            self.assertEqual([g['cue_id'] for g in request['rough_cue_audio']], ['s1-c1', 's1-c2'])
            self.assertEqual([r['event_id'] for r in request['restored_spans']], ['i'])
            fields = dict(policy=LEGACY_POLICY, a1_speech_scan=record(scan), protection_scan_complete=True,
                          protection_evidence='Synthetic tone intervals known',green_boundaries_checked=True,
                          protected=[{'frames':[125,130],'event_id':'e','reason':'laughter','evidence':'fixture','boundary_evidence':'exact frames'}],
                          uncertain=[{'frames':[66,69],'reason':'fixture ambiguous sound','side':'previous_tail','evidence':'fixture'}])
            review('protection',restored,**fields)
            with patch('fine_speech_silence.subprocess.check_output', wraps=subprocess.check_output) as decode:
                state=step()
                self.assertFalse(any('-f' in c.args[0] and 's16le' in c.args[0] for c in decode.call_args_list))
            # Mandatory human review gate before 5.6 ripple silence deletion
            self.assertEqual(state['status'], 'waiting-human', state)
            self.assertEqual(state['pending']['stage'], '5.5_5.6_silence', state['pending'])
            gate = load(run/'request-items'/'5.5_5.6_silence.json')['items'][0]
            self.assertEqual(gate['id'], 'human-silence-comparison-review')
            comp_packet_path = run/'silence'/'comparison-packet.json'
            self.assertTrue(comp_packet_path.is_file())
            comp_packet = load(comp_packet_path)
            # Silence immediately after insert 'i' ([56, 125)) must be automatically preserved (no threshold),
            # while silence after laughter ([130, 148)) remains a proposed cut
            self.assertFalse(any(a < 125 and b > 50 for a, b in comp_packet['proposed_cuts']),
                             comp_packet['proposed_cuts'])
            self.assertIn([130, 148], comp_packet['proposed_cuts'])
            # Forging approval without a Resolve comparison receipt must remain blocked
            from fine_silence_comparison import APPROVAL_POLICY, GATE_POLICY
            obs.atomic(run/'reviews'/'silence-approval.json', {
                'policy': APPROVAL_POLICY, 'handoff_id': handoff['handoff_id'],
                'marked_fingerprint': comp_packet['marked_fingerprint'],
                'comparison_packet_sha256': record(comp_packet_path)['sha256'],
                'approved_by_human': True, 'reviewed_by': 'tester', 'review_note': 'missing receipt',
                'approved_cuts': comp_packet['proposed_cuts'],
            })
            blocked_state = step()
            self.assertEqual(blocked_state['status'], 'waiting-human')
            self.assertEqual(blocked_state['pending']['stage'], '5.5_5.6_silence')
            # Valid Resolve comparison import receipt + human approval unlocks 5.6 deletion
            comp_receipt_path = run/'resolve-review'/'silence-comparison-ready.json'
            obs.atomic(comp_receipt_path, {
                'policy': GATE_POLICY, 'handoff_id': handoff['handoff_id'],
                'comparison_packet': record(comp_packet_path),
                'comparison_packet_sha256': record(comp_packet_path)['sha256'],
                'marked_fingerprint': comp_packet['marked_fingerprint'],
                'timeline_id': 'cmp-tl-1', 'timeline_name': comp_packet['axis_name'],
                'project_id': initial['project_id'], 'readback': 'passed',
            })
            obs.atomic(run/'reviews'/'silence-approval.json', {
                'policy': APPROVAL_POLICY, 'handoff_id': handoff['handoff_id'],
                'marked_fingerprint': comp_packet['marked_fingerprint'],
                'comparison_packet': record(comp_packet_path),
                'comparison_packet_sha256': record(comp_packet_path)['sha256'],
                'comparison_receipt': record(comp_receipt_path),
                'approved_by_human': True, 'reviewed_by': 'fixture-human',
                'review_note': 'verified comparison axis in fixture',
                'approved_cuts': comp_packet['proposed_cuts'], 'excluded_cuts': [],
            })
            state=step()
            self.assertEqual(state['pending']['stage'],'5.8_cuts',state['pending'])
            silence=snap('5.5_5.6_silence')
            plan=load(state['stages']['5.5_5.6_silence']['result']['blue_plan']['path'])
            self.assertGreater(len(plan['remove_frames']),0)
            self.assertEqual(plan['policy'], POLICY)
            self.assertIn([130,148],plan['remove_frames'])
            self.assertTrue(plan['checks']['preserved_post_insert_silence'])
            self.assertEqual(plan['human_approval']['sha256'], record(run/'reviews'/'silence-approval.json')['sha256'])
            self.assertEqual(plan['checks']['rough_cue_audio'], request['rough_cue_audio'])
            self.assertEqual([g['src'] for g in plan['checks']['rough_cue_audio_after']],
                             [g['src'] for g in request['rough_cue_audio']])
            self.assertTrue(any(m['color']=='Green' and m['duration']==5 for m in silence['markers'].values()))
            self.assertFalse(any(m['color']=='Red' for m in silence['markers'].values()))
            self.assertEqual(silence['main_frames'],175-sum(b-a for a,b in plan['remove_frames']))
            from fine_timeline import cut_items,subtitle_items
            scan=load(next((run/'shots').glob('short-*.json')))
            cut_request = load(run/'request-items'/'5.8_cuts.json')['items']
            self.assertEqual([i['id'] for i in cut_request],
                             [i['id'] for i in cut_items(silence, scan['short_shots'])])
            review('cuts',silence,decisions={i['id']:{'decision':'keep','evidence':'Fixture picture'}
                                             for i in cut_request})
            state=step()
            self.assertEqual(state['pending']['stage'],'5.8_finishing')
            snap_before_finish=snap('5.8_cuts')
            audio_cut=state['stages']['5.7_restore']['result']['restored_audio']['i']
            a,b=audio_cut['start'],audio_cut['end']
            review('finishing',snap_before_finish,cutaways=[
                {'id':'audience','media':handoff['audience'][0]['media'],'frames':[a-7,b+6],
                 'source_frames':[5,5+b-a+13],'safe_timeline_frames':[a-7,b+6], 'safe_source_frames':[0,50],
                 'cover_frames':[a,b],'evidence':'Synthetic red overlay','picture_verified':True}],
                   fades={'i':{'safe_in':[a,a+8],'safe_out':[b-8,b],'evidence':'Synthetic known tone'}})
            state=step()
            self.assertEqual(state['pending']['stage'],'5.8_final_short_scan')
            wrapped=snap('5.8_finishing')
            self.assertEqual(next(r['fade_in_frames'] for r in wrapped['tracks']['audio'] if r['start']==a),8)
            scan=load(run/'shots'/f'short-{wrapped["fingerprint"]}.json')
            review('short-shots',wrapped,short_shot_resolutions=[
                {'frames':row['frames'],'reason':'Fixture content','evidence':'Fixture only',
                 'actual_playback_checked':True,
                 **({'resolution':'covered','v3_visible_verified':True} if row['frames']==[a,b] else
                    {'resolution':'meaningful-native-shot','required_picture_verified':True})}
                for row in scan['short_shots']])
            state=step()
            self.assertEqual(state['pending']['stage'],'5.9_subtitle_timing')
            repaired=snap('5.8_finishing')
            subtitle_request = load(run/'request-items'/'5.9_subtitle_timing.json')['items']
            self.assertEqual([i['id'] for i in subtitle_request],
                             [i['id'] for i in subtitle_items(repaired)])
            review('subtitles',repaired,decisions={i['id']:{'decision':'keep','evidence':'Fixture timings'}
                                                   for i in subtitle_items(repaired)})
            state=step()
            wrapped=snap('5.10_a1_volume')
            self.assertEqual(state['pending']['stage'],'5.11_5.12_overlays')
            volume=state['stages']['5.10_a1_volume']['result']
            sound_level=load(volume['sound_level']['path'])
            self.assertTrue(sound_level['sample_peak_pass'])
            self.assertTrue(sound_level['adjusted_true_peak_pass'])
            self.assertEqual(sound_level['standard']['speech_window_ms'],400)
            self.assertIn([a,b],sound_level['excluded_ambient_frames'])
            source={'status':'approved-title-row','language':handoff['language'],
                    'course':{'chinese_title':'Fixture','session':'fixture','content':course['content']},
                    'source_sha256':'a'*64,'workbook_sha256':'a'*64,
                    'fields':{'title':'Test','venue':'P','date':'26','speaker':'Test'}}
            review('titles',wrapped,text_evidence='Fixture title',caption_timing_verified=True,
                ending={'status':'no-applause','evidence':'Synthetic tone'},
                translation_source=source,
                text={'target_course':{'topic':'Test','venue':'P','date':'26'},
                      'speaker':{'target_name':'Test','chinese_name':'Test'},
                      'chinese_course':{'topic':'The Chinese title','venue':'Place','date':'2026/11/27'}},
                fonts={family+'|'+style:record(font)},subtitle_style_evidence='Fixture font and 1080p profile',subtitle_style={'font':family,'style':style,'size':45,'bottom':30,'line_spacing':-5})
            state=step()
            self.assertEqual(state['status'],'pre-render-ready',state.get('pending'))
            self.assertNotIn('pending',state)
            self.assertFalse((run/'resolve-review'/'resolve-review-ready.json').exists())
            self.assertFalse((run/'review-ready.json').exists())
            self.assertFalse((run/'pre-render-review.json').exists())
            self.assertFalse(list((run/'overlays').rglob('*-review.png')))
            packet=load(run/'pre-render.json')
            self.assertEqual(load(packet['overlay']['path'])['caption_clearance']['cues_checked'],len(wrapped['tracks']['subtitle']))
            from fine_review_resolve import build_assets, packet_inputs
            inputs=packet_inputs(run/'pre-render.json')
            fades = inputs[2]['video_fades']['items']
            self.assertTrue(any(r['track'] == 1 and 'FadeIn' in r['checks'] for r in fades))
            self.assertTrue(any(r['track'] == 1 and 'FadeOut' in r['checks'] for r in fades))
            assets=build_assets(*inputs[:3],run/'test-resolve-assets')
            from fine_resolve_subtitle_regions import FORMAT, display_cues
            cues = display_cues(inputs[1], inputs[2])
            self.assertEqual(inputs[0]['caption_format'], FORMAT)
            self.assertEqual(len(cues), len(wrapped['tracks']['subtitle']))
            self.assertEqual([(cue['start'],cue['end']) for cue in cues],
                             [(cue['start'],cue['end']) for cue in wrapped['tracks']['subtitle']])
            self.assertTrue(all(1 <= len(cue['lines'][0]) <= 2 and len(cue['lines'][1]) == 1 for cue in cues))
            self.assertEqual(set(assets), {'titles'})
            from fine_silence_comparison import comparison_inputs
            axis, titles, aligned, deleted = comparison_inputs(*inputs[:3], cues, assets)
            self.assertEqual(deleted, plan['remove_frames'])
            self.assertEqual(axis['main_frames'], restored['main_frames'])
            self.assertEqual([(c['start'], c['end']) for c in aligned],
                             [(r['start'], r['end']) for r in restored['tracks']['subtitle']])
            self.assertEqual(titles[4][-1][1], restored['main_frames'])
            self.assertEqual(axis['markers']['125']['color'], 'Green')
            for kind in ('video', 'audio'):
                self.assertEqual([r for r in axis['tracks'][kind] if r['track'] != 1],
                                 [r for r in restored['tracks'][kind] if r['track'] != 1])
                self.assertEqual([[r['start'],r['end']] for r in axis['tracks'][kind]
                                  if r.get('clip_color') == 'Orange'], deleted)
            self.assertTrue(assets['titles'])
            self.assertFalse(list((run/'test-resolve-assets').rglob('*.mov')))
            self.assertEqual(packet['delivery_owner'], 'manual')
            self.assertEqual(load(packet['caption_gaps']['path'])['status'], 'final-caption-readback-passed')
            review('export-approval',wrapped,review_packet_sha256=obs.sha(run/'pre-render.json'),
                   purpose='fine-pre-render',approved=True,human_reviewed=True,a1_reviewed=True,
                   evidence='Legacy approval fixture',profile='Main')
            state=step()
            self.assertEqual(state['status'],'pre-render-ready')
            self.assertTrue(all(x['attempts'][-1]['status']=='cache-hit' for x in state['stages'].values()))
            self.assertFalse(any(name.startswith('6.') for name in state['stages']))
            self.assertFalse((run/'delivery.json').exists())

            title_path = run/'reviews'/'titles.json'
            edited = load(title_path)
            edited['text']['target_course']['topic'] = 'Tent'
            edited['translation_source']['fields']['title'] = 'Tent'
            obs.atomic(title_path, edited)
            args.stop_after = 'preview'
            state = step()
            self.assertEqual(state['status'], 'pre-render-ready', state.get('pending'))
            self.assertEqual(state['stages']['5.11_5.12_overlays']['attempts'][-1]['status'],'passed')
            new_packet = load(run/'pre-render.json')
            self.assertNotEqual(new_packet['overlay'], packet['overlay'])
            self.assertEqual(new_packet['timeline_revision'], packet['timeline_revision'])
            self.assertEqual(new_packet['subtitle'], packet['subtitle'])
            for stage in ('5.10_a1_volume', '5.5_5.6_silence', '5.9_final_caption_gaps'):
                self.assertEqual(state['stages'][stage]['attempts'][-1]['status'], 'cache-hit')
            self.assertFalse((run/'delivery.json').exists())
            perf=load(run/'observability'/'performance.json')
            self.assertGreater(perf['measured_wall_seconds'],0)
            self.assertGreater(perf['program_seconds_to_pre_render'],0)
            self.assertIsNone(perf['token_usage']['total_tokens'])
            self.assertGreater(len(perf['agent_requests']),0)
            from fine_benchmark import register, capture, compare
            suite=root/'bench.json'
            truth=root/'reference.json'
            obs.atomic(truth,{'handoff_id':handoff['handoff_id'],'human_verified':True,
                              'coordinate_system':'assembled-return-frames','deleted':plan['remove_frames']})
            register(suite,'synthetic',handoff_path,'fixture-only',truth)
            first=capture(suite,'synthetic',run,'a','warm','fixture','local',root/'a.json')
            second=capture(suite,'synthetic',run,'b','warm','fixture','local',root/'b.json')
            comparison=compare(first,second)
            self.assertTrue(comparison['comparable_conditions'])
            self.assertEqual(first['quality_reference_result']['false_deleted_frames'],0)


if __name__=='__main__':
    unittest.main()
