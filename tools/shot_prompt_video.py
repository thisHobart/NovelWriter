"""Render a recorded chat draft with its original shot-page video inputs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from core.short_video.v2.media_service import MediaService, MediaWork


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path, help='Directory created by shot_prompt_experiment')
    parser.add_argument('case')
    args = parser.parse_args()
    inputs = json.loads((args.run / 'inputs.json').read_text(encoding='utf-8'))
    result = json.loads((args.run / f'{args.case}.json').read_text(encoding='utf-8'))
    prompt = result['prompt'] if args.case == 'button' else result['turns'][-1]['reply']
    project = args.run / 'project'
    command = MediaService(project).prepare_video(
        inputs['images'], prompt,
        workflow_id=inputs['workflow_id'], parameters=inputs['parameters'],
        target={'shot_number': inputs['shot_number']},
    )
    job = MediaWork(project, command)(lambda message, _: print(message, flush=True))
    summary = {k: job[k] for k in ('job_id', 'remote_job_id', 'status', 'outputs')}
    (args.run / f'{args.case}-video.json').write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8',
    )
    print(summary['status'], summary['job_id'], flush=True)


if __name__ == '__main__':
    main()
