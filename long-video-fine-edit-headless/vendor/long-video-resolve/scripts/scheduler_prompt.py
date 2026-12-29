"""Decorate CLI output only. No producer import, credential check, queue or network."""
import json
from pathlib import Path

_MESSAGES = {
    'rough_cut_ready': '仅在人工听审验收通过后，主动询问是否同步「公共粗剪完成」。禁止静默回写。',
    'heygen_returned': '核对本次回片的课程和语种，主动询问是否同步该语种为「待精剪」。禁止静默回写。',
    'fine_edit_pre_render': '当前为达芬奇待渲染态，不得提议或同步精剪完成。待用户明确告知已在达芬奇正式渲染并验收成品后，再主动询问是否同步精剪完成。',
}


def prompt(result, course, stage, *, workdir=None, run=None):
    """Look only in the specific clip workspace and its course manifest directory."""
    try:
        course = Path(course)
        for directory in (workdir, course.parent):
            if directory is None:
                continue
            marker = Path(directory) / '.lvs-task.json'
            if marker.is_symlink() or not marker.is_file():
                continue
            if marker.stat().st_size > 1024 * 1024:
                return result
            key = json.loads(marker.read_bytes()).get('lecture_key')
            if not isinstance(key, str) or not key.strip() or not key.isprintable():
                return result
            if stage == 'rough_cut_ready':
                state = json.loads((Path(run) / 'state.json').read_bytes())
                if (state.get('status') != 'delivered' or state.get('completion_state') != 'autonomous-pass'
                        or state.get('final_pass') is not True or Path(state['course_path']).resolve() != course.resolve()):
                    return result
            return {**result, 'scheduler_sync_prompt': {
                'action': 'ask_user_before_sync', 'lecture_key': key,
                'stage': stage, 'message': _MESSAGES[stage]}}
    except (OSError, ValueError, AttributeError, TypeError, KeyError, RuntimeError):
        # An unreadable optional binding must never change the local exit status.
        pass
    return result


def rough_output(row):
    if row.get('status') == 'delivered' and row.get('completion_state') == 'autonomous-pass':
        run = Path(row['run'])
        return prompt(row, row['course'], 'rough_cut_ready', workdir=run.parent, run=run)
    return row
