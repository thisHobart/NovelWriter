"""Incremental, project-local passage retrieval for the novel revision conversation."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

import numpy as np

from core.common.cancellation import raise_if_cancelled
from core.generation.helper_fns import SCENE_HEADING_PATTERN, scene_number_from_plan
from core.generation.story_ledger import source_hash

MODEL_NAME = "BAAI/bge-small-zh-v1.5"
INDEX_VERSION = "3:" + MODEL_NAME
REGISTRY = "story/lore/lore_contract.json"
INDEX_PATH = "system/revision_chat/context.sqlite3"
logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS documents (
    file TEXT PRIMARY KEY, stage TEXT NOT NULL, chapter INTEGER NOT NULL,
    stamp TEXT NOT NULL, version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS passages (
    id INTEGER PRIMARY KEY, file TEXT NOT NULL REFERENCES documents(file) ON DELETE CASCADE,
    field TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL, scene INTEGER NOT NULL,
    excerpt TEXT NOT NULL, vector BLOB
);
CREATE INDEX IF NOT EXISTS passage_file ON passages(file, field, start);
CREATE TABLE IF NOT EXISTS aliases (name TEXT PRIMARY KEY, entity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mentions (
    entity TEXT NOT NULL, passage INTEGER NOT NULL REFERENCES passages(id) ON DELETE CASCADE,
    PRIMARY KEY (entity, passage)
);
CREATE INDEX IF NOT EXISTS mention_passage ON mentions(passage);
CREATE TABLE IF NOT EXISTS contracts (file TEXT PRIMARY KEY, stamp TEXT NOT NULL, excerpt TEXT NOT NULL);
"""


@dataclass
class SearchResult:
    passages: list[dict]
    contract: str
    status: str


_model = None
_model_lock = Lock()


def _load_encoder():
    global _model
    with _model_lock:
        if _model is None:
            from fastembed import TextEmbedding

            location = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".cache"))
            _model = TextEmbedding(MODEL_NAME, cache_dir=str(location / "NovelWriter" / "embeddings"), threads=2)
    return _model


def _connect(path, readonly=False):
    if readonly:
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=3)
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(SCHEMA)
    db.row_factory = sqlite3.Row
    return db


def _stamp(path):
    stat = path.stat()
    return f"{stat.st_mtime_ns}:{stat.st_size}"


def _aliases(registry):
    terms = defaultdict(set)
    for kind in ("canonical_characters", "canonical_locations"):
        for item in registry.get(kind, []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            values = item.get("aliases", [])
            for name in [item.get("name"), str(item["id"]), *(values if isinstance(values, list) else [])]:
                if isinstance(name, str) and name.strip() and name not in {"他", "她", "它", "他们", "她们"}:
                    terms[name.strip().casefold()].add(f"{kind}:{item['id']}")
    return {name: next(iter(ids)) for name, ids in terms.items() if len(ids) == 1}


def _alias_matcher(aliases):
    if not aliases:
        return lambda _: set()
    pattern = re.compile("|".join(re.escape(s) for s in sorted(aliases, key=lambda s: (-len(s), s))))
    return lambda text: {aliases[match.group()] for match in pattern.finditer(text.casefold())}


def _split(text):
    """Keep exact offsets, never cross explicit scene headings, and bound long paragraphs."""
    scene = 0
    start = 0
    offset = 0
    parts = []
    for line in text.splitlines(keepends=True):
        heading = SCENE_HEADING_PATTERN.fullmatch(line.rstrip())
        chapter_heading = re.fullmatch(r"\s*#\s*第\s*\d+\s*章(?:\s+.*)?", line.rstrip())
        if parts and (heading or not line.strip() or offset + len(line) - start > 370):
            yield from _bounded("".join(parts), start, scene)
            parts.clear()
        if heading:
            scene = scene_number_from_plan(line) or 0
        if line.strip() and not chapter_heading:
            if not parts:
                start = offset
            parts.append(line)
        offset += len(line)
    if parts:
        yield from _bounded("".join(parts), start, scene)


def _bounded(text, start, scene):
    offset = 0
    while offset < len(text):
        end = min(offset + 420, len(text))
        if end < len(text):
            boundary = max(text.rfind(mark, offset + 180, end) for mark in "。！？；\n")
            if boundary >= 0:
                end = boundary + 1
        excerpt = text[offset:end].strip()
        if excerpt:
            first = start + offset + len(text[offset:end]) - len(text[offset:end].lstrip())
            yield first, first + len(excerpt), scene, excerpt
        offset = end


def _contract_files(root):
    paths = list((root / "system/story_ledgers/chapter_contracts").glob("chapter_*.json"))
    paths.append(root / "story/structure/structure_contract.json")
    return {p.relative_to(root).as_posix(): p for p in paths
            if p.is_file() and p.resolve().is_relative_to(root)}


def update_index(root, token=None, encoder_factory=_load_encoder):
    """Read changed files, publish structural data, then embed missing passages in small batches."""
    from core.generation.revision_chat import chapter_number, fields, source_catalog

    root = Path(root).resolve()
    if not (root / "story").is_dir():
        return "暂无可索引的生成结果"
    path = root / INDEX_PATH
    with closing(_connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
        if not version or version["value"] != INDEX_VERSION:
            db.execute("DELETE FROM documents")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('schema', ?)", (INDEX_VERSION,))
        existing = {row["file"]: row["stamp"] for row in db.execute("SELECT file, stamp FROM documents")}
        catalog = source_catalog(root)
        db.executemany("DELETE FROM documents WHERE file=?", [(rel,) for rel in existing.keys() - catalog.keys()])
        registry_path = root / REGISTRY
        registry = registry_path.read_text(encoding="utf-8") if REGISTRY in catalog else "{}"
        registry_version = source_hash(registry)
        previous_registry = db.execute("SELECT value FROM meta WHERE key='registry'").fetchone()
        rebuild_mentions = not previous_registry or previous_registry["value"] != registry_version
        try:
            aliases = (_aliases(json.loads(registry)) if rebuild_mentions
                       else dict(db.execute("SELECT name, entity FROM aliases")))
        except (ValueError, AttributeError, TypeError):
            logger.debug("名称登记表更新中，保留当前人物地点索引", exc_info=True)
            aliases = dict(db.execute("SELECT name, entity FROM aliases"))
            rebuild_mentions = False
        mentions = _alias_matcher(aliases)
        if rebuild_mentions:
            db.execute("DELETE FROM aliases")
            db.executemany("INSERT INTO aliases VALUES (?, ?)", aliases.items())
            db.execute("DELETE FROM mentions")
        for relative, stage in catalog.items():
            raise_if_cancelled(token)
            target = root / relative
            try:
                stamp = _stamp(target)
                if existing.get(relative) == stamp:
                    continue
                raw = target.read_text(encoding="utf-8")
                sections = fields(json.loads(raw)) if relative.endswith(".json") else [(None, raw)]
            except (OSError, ValueError):
                logger.debug("跳过正在更新的产物 %s", relative, exc_info=True)
                continue
            cached = dict(db.execute("SELECT excerpt, vector FROM passages WHERE file=? AND vector IS NOT NULL", (relative,)))
            pieces = [(relative, json.dumps(field), start, end, scene, text, cached.get(text))
                      for field, value in sections for start, end, scene, text in _split(value)]
            db.execute("DELETE FROM documents WHERE file=?", (relative,))
            db.execute("INSERT INTO documents VALUES (?, ?, ?, ?, ?)",
                       (relative, stage, chapter_number(relative), stamp, source_hash(raw)))
            db.executemany("INSERT INTO passages(file,field,start,end,scene,excerpt,vector) VALUES (?,?,?,?,?,?,?)", pieces)
            if not rebuild_mentions:
                rows = db.execute("SELECT id, excerpt FROM passages WHERE file=?", (relative,))
                db.executemany("INSERT INTO mentions VALUES (?, ?)",
                               [(entity, row["id"]) for row in rows for entity in mentions(row["excerpt"])])
        if rebuild_mentions:
            rows = db.execute("SELECT id, excerpt FROM passages")
            db.executemany("INSERT INTO mentions VALUES (?, ?)",
                           [(entity, row["id"]) for row in rows for entity in mentions(row["excerpt"])])
            db.execute("INSERT OR REPLACE INTO meta VALUES ('registry', ?)", (registry_version,))
        contracts = _contract_files(root)
        known = dict(db.execute("SELECT file, stamp FROM contracts"))
        db.executemany("DELETE FROM contracts WHERE file=?", [(rel,) for rel in known.keys() - contracts.keys()])
        for relative, target in contracts.items():
            stamp = _stamp(target)
            if known.get(relative) != stamp:
                db.execute("INSERT OR REPLACE INTO contracts VALUES (?, ?, ?)",
                           (relative, stamp, target.read_text(encoding="utf-8")[:18000]))
        if not db.execute("SELECT 1 FROM passages LIMIT 1").fetchone():
            return "暂无可索引的生成结果"

    try:
        raise_if_cancelled(token)
        encoder = encoder_factory()
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        logger.warning("语义模型无法启动：%s", exc)
        return "人地与章节索引已就绪，语义模型尚未就绪"
    with closing(_connect(path)) as db:
        while True:
            raise_if_cancelled(token)
            rows = db.execute("SELECT id, file, start, excerpt FROM passages WHERE vector IS NULL LIMIT 16").fetchall()
            if not rows:
                return "语义索引已就绪"
            vectors = encoder.passage_embed([row["excerpt"] for row in rows], batch_size=16)
            batch = [(np.asarray(vector, dtype="<f4").tobytes(), row["id"], row["file"], row["start"], row["excerpt"])
                     for row, vector in zip(rows, vectors, strict=True)]
            with db:
                db.executemany(
                    "UPDATE passages SET vector=? WHERE id=? AND file=? AND start=? AND excerpt=? AND vector IS NULL",
                    batch)


def _column(row):
    result = {key: row[key] for key in ("file", "stage", "chapter", "scene", "start", "end", "version", "excerpt")}
    result["field"] = json.loads(row["field"])
    return result


def search_index(root, quote, limit=12, encoder_getter=None):
    from core.generation.revision_chat import chapter_number

    path = Path(root).resolve() / INDEX_PATH
    if not path.is_file():
        return SearchResult([], "", "上下文索引正在后台准备")
    relative = quote["file"]
    chapter = chapter_number(relative)
    encoded_field = json.dumps(quote["field"])
    try:
        with closing(_connect(path, readonly=True)) as db, db:
            db.execute("BEGIN")
            aliases = dict(db.execute("SELECT name, entity FROM aliases"))
            entities = _alias_matcher(aliases)(quote["original"])
            rows = db.execute("""
                SELECT p.*, d.stage, d.chapter, d.version
                FROM passages p JOIN documents d ON d.file=p.file
            """).fetchall()
            indexed_version = db.execute("SELECT version FROM documents WHERE file=?", (relative,)).fetchone()
            exact = indexed_version is not None and indexed_version["version"] == quote["version"]
            same_field = [r for r in rows if exact and r["file"] == relative and r["field"] == encoded_field]
            same_field.sort(key=lambda row: row["start"])
            before = next((r for r in reversed(same_field) if r["end"] <= quote["start"]), None)
            after = next((r for r in same_field if r["start"] >= quote["end"]), None)
            anchor = next((r for r in same_field if r["start"] < quote["end"] and r["end"] > quote["start"]), None)
            scene = anchor["scene"] if anchor else 0
            if not entities and anchor:
                entities = _alias_matcher(aliases)(anchor["excerpt"])
            matched = {
                row["passage"] for entity in entities
                for row in db.execute("SELECT passage FROM mentions WHERE entity=?", (entity,))
            }
            contract_path = ("story/structure/structure_contract.json" if quote["stage"] == "structure" else
                             f"system/story_ledgers/chapter_contracts/chapter_{chapter}.json")
            contract = db.execute("SELECT excerpt FROM contracts WHERE file=?", (contract_path,)).fetchone()
            indexing = db.execute("SELECT 1 FROM passages WHERE vector IS NULL LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError as exc:
        logger.debug("上下文索引暂不可读：%s", exc)
        return SearchResult([], "", "上下文索引正在后台准备")

    pool = [r for r in rows if r["file"] != relative or (
        exact and (r["field"] != encoded_field or r["end"] <= quote["start"] or r["start"] >= quote["end"]))]
    entity_query = quote["original"].strip().casefold() in aliases
    vector_rows = [row for row in pool if row["vector"] is not None]
    # Use only the encoder already prepared on the background indexing path.
    encoder = None
    if vector_rows and not entity_query:
        encoder = encoder_getter() if encoder_getter is not None else _model
    semantic = {}
    if encoder is not None:
        prefix = anchor["excerpt"][:max(0, quote["start"] - anchor["start"])] if anchor else ""
        suffix = anchor["excerpt"][max(0, quote["end"] - anchor["start"]):] if anchor else ""
        original_query = quote["original"][:620]
        expanded_query = "\n".join(filter(None, (
            (prefix or (before["excerpt"] if before else ""))[-150:],
            original_query,
            (suffix or (after["excerpt"] if after else ""))[:150],
        )))
        try:
            queries = [original_query] if expanded_query == original_query else [original_query, expanded_query]
            vectors = np.asarray(list(encoder.query_embed(queries)), dtype="<f4")
            # The neighboring prose helps disambiguate a short quote but must not dominate it.
            vector = vectors[0] if len(queries) == 1 else 0.85 * vectors[0] + 0.15 * vectors[1]
            matrix = np.frombuffer(b"".join(row["vector"] for row in vector_rows), dtype="<f4").reshape(-1, len(vector))
            scores = np.einsum("ij,j->i", matrix, vector)
            semantic = {row["id"]: float(score) for row, score in zip(vector_rows, scores, strict=True)}
        except (OSError, RuntimeError, ValueError):
            logger.warning("语义查询失败，沿用已索引的结构线索", exc_info=True)
    if not scene and chapter and semantic:
        scene_scores = defaultdict(float)
        for row in pool:
            if row["chapter"] == chapter and row["stage"] == "scenes" and row["scene"]:
                scene_scores[row["scene"]] = max(scene_scores[row["scene"]], semantic.get(row["id"], 0))
        ranked_scenes = sorted(scene_scores.items(), key=lambda item: item[1], reverse=True)
        if ranked_scenes and ranked_scenes[0][1] > 0.55 and (
                len(ranked_scenes) == 1 or ranked_scenes[0][1] - ranked_scenes[1][1] > 0.05):
            scene = ranked_scenes[0][0]

    def rank(row):
        same_chapter = chapter and row["chapter"] == chapter
        same_scene = same_chapter and scene and row["scene"] == scene
        occurs = row["id"] in matched
        distance = abs(chapter - row["chapter"]) if chapter and row["chapter"] else 10000
        return (semantic.get(row["id"], 0) + (0.36 if entity_query else 0.13) * occurs
                + 0.10 * bool(same_scene) + 0.055 * bool(same_chapter)
                + 0.04 * (distance == 1), -distance, -row["start"])

    ordered = sorted(
        (row for row in pool if semantic.get(row["id"], 0) > 0.40 or row["id"] in matched
         or row["file"] == relative or (chapter and abs(row["chapter"] - chapter) <= 1)),
        key=rank, reverse=True)
    selected = {}
    counts = Counter()
    excerpts = set()

    def reserve(row):
        if (row is not None and row["id"] not in selected and row["excerpt"] not in excerpts
                and len(selected) < limit and counts[row["file"]] < 2):
            selected[row["id"]] = row
            counts[row["file"]] += 1
            excerpts.add(row["excerpt"])

    for row in ordered:
        if len(selected) >= min(3, limit):
            break
        reserve(row)
    if chapter:
        for nearby, direction in ((chapter - 1, -1), (chapter + 1, 1)):
            neighbors = [row for row in pool if nearby > 0 and row["chapter"] == nearby and row["stage"] == "chapters"]
            reserve(min(neighbors, key=lambda row: direction * row["start"], default=None))
        reserve(next((row for row in ordered if row["chapter"] == chapter and row["stage"] == "scenes"), None))
    reserve(before)
    reserve(after)
    for row in ordered:
        reserve(row)
        if len(selected) == limit:
            break
    status = "" if exact and (entity_query or (semantic and not indexing)) else "部分上下文索引尚未就绪，本轮使用已索引的线索"
    return SearchResult([_column(row) for row in selected.values()], contract["excerpt"] if contract else "", status)
