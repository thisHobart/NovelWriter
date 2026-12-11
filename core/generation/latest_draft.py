"""One generation result per project item, separate from its accepted content."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


@dataclass
class LatestDraft:
    key: str
    title: str
    text: str = ""
    error: str = ""

    def remember(self, text):
        if text and text.strip():
            self.text = text
        return text


def read_drafts(root, stage):
    folder = Path(root) / "system" / "latest_drafts" / stage
    drafts = {}
    for path in sorted(folder.glob("*.json")):
        try:
            draft = LatestDraft(**json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            continue
        drafts[draft.key] = draft
    return drafts


@contextmanager
def capture_draft(root, stage, key, title):
    draft = LatestDraft(str(key), title)
    try:
        yield draft
    except Exception as error:
        draft.error = str(error)
        try:
            _save_draft(root, stage, draft)
        except OSError as storage_error:
            error.add_note(f"保存 AI 生成稿失败：{storage_error}")
        raise
    else:
        _save_draft(root, stage, draft)


def _save_draft(root, stage, draft):
    if not root:
        return
    folder = Path(root) / "system" / "latest_drafts" / stage
    folder.mkdir(parents=True, exist_ok=True)
    name = sha256(draft.key.encode("utf-8")).hexdigest()
    handle = NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            json.dump(asdict(draft), handle, ensure_ascii=False)
        temporary.replace(folder / f"{name}.json")
    finally:
        temporary.unlink(missing_ok=True)
