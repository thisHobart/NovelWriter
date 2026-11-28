"""Small visible-shot summary and on-demand facts for the shared chat."""

from __future__ import annotations

from .contracts import JsonObject
from .models import WorkspaceError, fingerprint, reference_text, require
from .repository import ProjectRepository
from .video_prompt import snapshot_video_inputs, video_prompt_messages

SHOT_CHAT_PARTS = ('draft', 'storyboard', 'previous', 'next', 'inputs', 'images', 'rules')

SHOT_CHAT_WRITING_RULES = (
    '给出可直接粘贴的完整正文。开头集中说明实际参考图的用途，首尾帧单列。'
    '按动作分段，覆盖工作流实际时长。局部修改保留用户未要求改动的文字。'
    '按用户当前要求决定是沿用分镜、改稿还是独立起稿。'
)


def video_prompt_draft_target(snapshot: JsonObject) -> JsonObject:
    """Bind an offered draft to the visible editor and the inputs it was written for."""
    return {
        'shot_number': snapshot['shot_number'],
        'shot_id': snapshot['shot_id'],
        'storyboard_version_id': snapshot['storyboard_version_id'],
        'workflow_id': snapshot['workflow_id'],
        'inputs_hash': fingerprint({
            name: snapshot.get(name) for name in (
                'workflow_hash', 'images', 'image_slots', 'parameters', 'parameter_error',
                'driving_video_id',
            )
        }),
        'prompt_hash': fingerprint(snapshot['visible']['prompt']),
    }


def shot_chat_summary(shot_number: int, workflow_name: str, visible: JsonObject) -> JsonObject:
    """Keep the location and available inputs without their actual content."""
    duration = next(
        (setting['value'] for setting in visible['settings'] if setting.get('role') == 'duration'),
        None,
    )
    return {
        'shot': shot_number,
        'workflow': workflow_name,
        'duration_seconds': duration,
        'draft_exists': bool(visible['prompt'].strip()),
        'reference_count': len(visible['pictures']),
        'frames': {frame['label']: bool(frame['name']) for frame in visible['frames']},
    }


def read_shot_chat_context(
    repository: ProjectRepository, snapshot: JsonObject, parts: list[str]
) -> tuple[JsonObject, list[JsonObject]]:
    """Read just the requested parts of the shot that was visible when the user sent the message."""
    require(
        isinstance(parts, list) and bool(parts)
        and all(part in SHOT_CHAT_PARTS for part in parts),
        'INVALID_INPUT', '请选择有效的镜头资料',
    )
    visible = snapshot['visible']
    facts: JsonObject = {}
    if 'draft' in parts:
        facts['draft'] = visible['prompt']
    if 'inputs' in parts:
        facts['inputs'] = {
            'workflow': snapshot['workflow_name'],
            **{name: value for name, value in visible.items() if name != 'prompt'},
        }
    if 'rules' in parts:
        facts['rules'] = SHOT_CHAT_WRITING_RULES
    if {'storyboard', 'previous', 'next'}.intersection(parts):
        read_storyboard_parts(repository, snapshot, parts, facts)

    images = []
    if 'images' in parts:
        if not any(snapshot['images'].values()):
            facts['images'] = []
        elif snapshot.get('parameter_error'):
            facts['image_error'] = snapshot['parameter_error']
        else:
            try:
                binding = snapshot_video_inputs(
                    repository.output_dir, snapshot['images'], snapshot['workflow_id'],
                    snapshot['parameters'],
                )
                images = video_prompt_messages(
                    repository.output_dir, '当前镜头的实际选图，按图片前的角色标识读取。', binding
                )
                facts['images'] = [row['reference'] for row in binding['images']]
            except (OSError, WorkspaceError) as exc:
                facts['image_error'] = str(exc)
    return facts, images


def read_storyboard_parts(
    repository: ProjectRepository, snapshot: JsonObject, parts: list[str], facts: JsonObject
) -> None:
    board = repository.record(snapshot['storyboard_version_id'])
    shots = board['content']['shots']
    index = next((i for i, shot in enumerate(shots) if shot['shot_id'] == snapshot['shot_id']), None)
    require(index is not None, 'STALE_INPUT', '该镜头已不在所关联的分镜中')
    if 'storyboard' in parts:
        facts['storyboard'] = reference_text({k: v for k, v in shots[index].items() if k != 'source_refs'})
    for name, offset in (('previous', -1), ('next', 1)):
        if name in parts:
            related = index + offset
            facts[name] = (
                reference_text({k: shots[related][k] for k in ('action', 'scene_ref', 'characters', 'props')
                                if k in shots[related]})
                if 0 <= related < len(shots) else None
            )
