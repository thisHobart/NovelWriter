import json

import numpy as np

from core.generation import revision_chat as chat
from core.generation import revision_index as index


class Encoder:
    def __init__(self):
        self.embedded = []
        self.queries = []

    def passage_embed(self, values, **_):
        self.embedded.extend(values)
        return map(self.vector, values)

    def query_embed(self, queries):
        self.queries.append(queries)
        yield from map(self.vector, queries)

    @staticmethod
    def vector(text):
        thematic = any(word in text for word in ("三下", "叩门", "回了三声"))
        return np.array([1, 0] if thematic else [0, 1], dtype="float32")


def _write(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _quote(root, relative, text):
    raw = (root / relative).read_text(encoding="utf-8")
    start = raw.index(text)
    return chat.make_quote(root, relative, None, start, start + len(text))


def test_index_finds_aliases_and_uses_embeddings_only_for_prose(tmp_path, monkeypatch):
    registry = {"canonical_characters": [{"id": "CHAR1", "name": "沈砚", "aliases": ["阿照"]}],
                "canonical_locations": [{"id": "LOC1", "name": "北河客运站", "aliases": ["旧总站"]}]}
    _write(tmp_path, index.REGISTRY, json.dumps(registry, ensure_ascii=False))
    source = "story/content/chapters/chapter_4.md"
    same_person = "story/content/chapters/chapter_18.md"
    same_location = "story/content/chapters/chapter_29.md"
    related = "story/content/chapters/chapter_38.md"
    _write(tmp_path, source, "阿照躲在旧总站后面。\n\n他抬手敲了三下门。")
    _write(tmp_path, same_person, "沈砚是编辑。")
    _write(tmp_path, same_location, "北河客运站关闭了。")
    _write(tmp_path, related, "屋里有人回了三声。")
    encoder = Encoder()
    index.update_index(tmp_path, encoder_factory=lambda: encoder)
    person_quote = _quote(tmp_path, source, "阿照")
    place_quote = _quote(tmp_path, source, "旧总站")
    prose_quote = _quote(tmp_path, source, "他抬手敲了三下门。")
    monkeypatch.setattr(chat, "source_catalog", lambda *_: (_ for _ in ()).throw(AssertionError("rescanned")))

    for quote, target in ((person_quote, same_person), (place_quote, same_location)):
        result = index.search_index(tmp_path, quote, encoder_getter=lambda: encoder)
        assert any(row["file"] == target for row in result.passages)
    assert not encoder.queries
    result = index.search_index(tmp_path, prose_quote, encoder_getter=lambda: encoder)
    assert result.passages[0]["file"] == related
    assert len(encoder.queries) == 1


def test_incremental_update_reuses_unchanged_passages_and_removes_deleted_files(tmp_path):
    source = "story/content/chapters/chapter_4.md"
    other = "story/content/chapters/chapter_5.md"
    _write(tmp_path, source, "开头保留。\n\n这里会被改。")
    _write(tmp_path, other, "隔章的原稿。")
    encoder = Encoder()
    index.update_index(tmp_path, encoder_factory=lambda: encoder)
    encoder.embedded.clear()
    index.update_index(tmp_path, encoder_factory=lambda: encoder)
    assert not encoder.embedded
    _write(tmp_path, source, "开头保留。\n\n这里已经改过。")
    (tmp_path / other).unlink()
    index.update_index(tmp_path, encoder_factory=lambda: encoder)
    assert encoder.embedded == ["这里已经改过。"]
    result = index.search_index(tmp_path, _quote(tmp_path, source, "开头保留。"), encoder_getter=lambda: encoder)
    assert all(row["file"] != other for row in result.passages)
    assert (tmp_path / index.INDEX_PATH).is_file()


def test_scene_heading_and_offsets_are_preserved():
    text = "## 场景一：码头\n他们见面。\n\n### 场景二：哨所\n她交出一封信。\n"
    slices = list(index._split(text))
    assert [scene for _, _, scene, _ in slices] == [1, 2]
    assert all(text[start:end] == value for start, end, _, value in slices)
