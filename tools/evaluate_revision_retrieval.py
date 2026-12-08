"""Run both novel-context selectors on the same labeled, generated Chinese corpus."""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.generation.revision_chat import chapter_number, make_quote, source_catalog
from core.generation.revision_index import search_index, update_index


def chapter(number):
    return f"story/content/chapters/chapter_{number:03d}.md"


def scenes(number):
    return f"story/planning/detailed_scene_plans/scenes_ch{number}.md"


CASES = (
    ("人物别名", chapter(4), "阿照", [(chapter(18), "沈砚是旧报社最后的夜班记者")]),
    ("地点旧称", chapter(7), "旧总站", [(chapter(29), "北河客运站的钟楼只剩半边表盘")]),
    ("敲门与回应", chapter(12), "梁浩抬手敲了三下铁门。", [
        (chapter(13), "隔着生锈的门，里头回了三声"), (scenes(12), "用敲击的数量和节奏向同伴表明身份")]),
    ("代词与身份", chapter(20), "他连夜把药送进了营地。", [(chapter(22), "许衡冒雨把退烧药交到了守夜人手里")]),
    ("前一章结尾", chapter(24), "她接住那只湿透的信封。", [(chapter(23), "交接前，河水已浸透信封")]),
    ("后一章开头", chapter(24), "她把信封塞进大衣，头也不回地走了。", [(chapter(25), "天一亮，信封就在车站的炉子里烧掉了")]),
    ("跨章伏笔回收", chapter(15), "父亲在收据背面写下每月寄钱的数目。", [
        (chapter(38), "账簿终于解释了那串汇款金额：它们其实是保险柜的密码")]),
    ("没有专名的语义改写", chapter(30), "她故意把车票放进外套的左袋，好让搜身的人摸错。", [
        (chapter(42), "检查人误以为左边口袋里的纸片就是她唯一的通行凭证")]),
)

EXCERPTS = {
    4: "阿照走进编辑部，摘下被风吹歪的帽子。",
    7: "旅客说得回旧总站去取寄存的行李。",
    12: "梁浩抬手敲了三下铁门。",
    13: "隔着生锈的门，里头回了三声。听见约好的暗号，他松开攥紧的手。",
    15: "父亲在收据背面写下每月寄钱的数目。",
    18: "沈砚是旧报社最后的夜班记者。他记得印刷机停转的那一夜。",
    20: "许衡把药包抱在胸前。他连夜把药送进了营地。",
    22: "许衡冒雨把退烧药交到了守夜人手里。",
    23: "交接前，河水已浸透信封。",
    24: "她接住那只湿透的信封。她把信封塞进大衣，头也不回地走了。",
    25: "天一亮，信封就在车站的炉子里烧掉了。",
    29: "北河客运站的钟楼只剩半边表盘。柜台旁贴着寄存手续。",
    30: "她故意把车票放进外套的左袋，好让搜身的人摸错。",
    38: "账簿终于解释了那串汇款金额：它们其实是保险柜的密码。",
    42: "检查人误以为左边口袋里的纸片就是她唯一的通行凭证。",
}

FILLER = (
    "清晨的菜市场还没热闹起来，摊主把带着泥的青菜一束束摆在案板上。"
    "橘子从木筐边滚下来，落到扫地的人脚边。他抬头问今天会不会下雪。",
    "图书馆上午不开门，读者把借来的画册放进还书箱。"
    "管理员正在登记缺失的卷号，窗边的旧日历还停在上个月。",
    "施工队把桥面隔成两条窄道，测量员沿栏杆做了一排记号。"
    "泥浆顺着水渠淌下去，围观的人顺着石阶绕到了对岸。",
    "后厨没有盐了，学徒拿着瓷碗去隔壁借。"
    "炉火边的蒸笼还没上汽，老板在门外和送货员争论账单。",
    "摄影师蹲在墙角调光，模特把换下来的皮鞋放进盒子。"
    "布景上的树影随着灯架移动，越来越像真实的树林。",
    "山坡上有人在巡羊。两只小羊掉了队，牧人一路吹哨，把它们赶回柵栏内。"
    "旁边的河沟在涨水，碎叶浮过石头，向村口漂去。",
)


def prepare(root):
    def write(relative, text):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    registry = {
        "canonical_characters": [
            {"id": "CHAR001", "name": "沈砚", "aliases": ["阿照"]},
            {"id": "CHAR002", "name": "许衡", "aliases": []},
            {"id": "CHAR003", "name": "梁浩", "aliases": []},
        ],
        "canonical_locations": [{"id": "LOC001", "name": "北河客运站", "aliases": ["旧总站"]}],
    }
    write("story/lore/lore_contract.json", json.dumps(registry, ensure_ascii=False))
    for number in range(1, 53):
        body = [FILLER[(number + i) % len(FILLER)] for i in range(4)]
        if number in EXCERPTS:
            body.insert(0 if number == 25 else len(body), EXCERPTS[number])
        write(chapter(number), f"# 第 {number} 章\n\n" + "\n\n".join(body))
        write(scenes(number), "### 场景一：日常\n" + FILLER[number % len(FILLER)])
    write(scenes(12), "### 场景一：相认\n用敲击的数量和节奏向同伴表明身份。")


def literal_context(root, quote, limit):
    """The pre-index implementation with the same result limit for scoring."""
    catalog = source_catalog(root)
    files = {relative: (root / relative).read_text(encoding="utf-8") for relative in catalog}
    keywords = set(re.findall(r"[\w\u4e00-\u9fff]{2,12}", quote["original"])[:36])
    relative = quote["file"]
    chapter_id = chapter_number(relative)
    ordered = sorted(catalog, key=lambda rel: (
        rel != relative, not (chapter_id and chapter_id == chapter_number(rel)),
        -sum(word in files[rel] for word in keywords), rel))
    remaining = 78000
    output = []
    for rel in ordered[:limit]:
        content = files[rel]
        hit = next((content.find(word) for word in sorted(keywords) if word in content), 0)
        start = max(0, hit - 550)
        excerpt = content[start:start + min(3300, remaining)]
        remaining -= len(excerpt)
        output.append({"file": rel, "excerpt": excerpt})
    return output


def evaluate(root, repeats):
    prepare(root)
    start = perf_counter()
    status = update_index(root)
    if status != "语义索引已就绪":
        raise RuntimeError(status)
    print(f"Index build: {perf_counter() - start:.2f}s")
    methods = {"literal": literal_context, "hybrid": lambda root, q, n: search_index(root, q, n).passages}
    metrics = {key: {"hits": 0, "recall": 0, "times": []} for key in methods}
    for name, relative, text, expected in CASES:
        original = (root / relative).read_text(encoding="utf-8")
        start = original.index(text)
        quote = make_quote(root, relative, None, start, start + len(text))
        print(name, end="  ")
        for key, method in methods.items():
            result = method(root, quote, 10)  # Warm-up for both paths.
            hit_count = sum(any(p["file"] == path and snippet in p["excerpt"] for p in result)
                            for path, snippet in expected)
            metrics[key]["hits"] += bool(hit_count)
            metrics[key]["recall"] += hit_count
            for _ in range(repeats):
                start = perf_counter()
                method(root, quote, 10)
                metrics[key]["times"].append((perf_counter() - start) * 1000)
            print(f"{key}={hit_count}/{len(expected)}", end="  ")
        print()
    expected_count = sum(len(case[3]) for case in CASES)
    for key, result in metrics.items():
        times = sorted(result["times"])
        p95 = times[(95 * len(times) + 99) // 100 - 1]
        print(f"{key}: Hit@10={result['hits']}/{len(CASES)}, Recall@10={result['recall']}/{expected_count}; "
              f"p50={statistics.median(times):.2f}ms, p95={p95:.2f}ms ({len(times)} queries)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=8)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    with TemporaryDirectory(prefix="novel-retrieval-eval-") as directory:
        evaluate(Path(directory), args.repeats)
