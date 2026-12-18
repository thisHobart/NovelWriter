"""Mapping for the MiniMax H3 16 GB direct prompt canvas."""

from __future__ import annotations

import json
import re
from pathlib import Path

TEMPLATE = Path(__file__).with_name("minimax_h3_image.json")
RATIOS = {
    "16:9": "16:9 (Widescreen)",
    "9:16": "9:16 (Portrait Widescreen)",
    "1:1": "1:1 (Square)",
    "4:3": "4:3 (Standard)",
    "3:4": "3:4 (Portrait Standard)",
    "3:2": "3:2 (Photo)",
    "2:3": "2:3 (Portrait Photo)",
    "21:9": "21:9 (Ultrawide)",
}
MAX_IMAGES = 10
MAX_SEED = 2**64 - 1
PICTURE = re.compile(r"<Picture\s+(\d+)>", re.IGNORECASE)


def build(prompt: str, ratio: str, mp: int, seed: int, names: list[str]) -> dict:
    if not prompt.strip():
        raise ValueError("请填写画面描述或修改要求")
    if ratio not in RATIOS or mp not in (4, 16):
        raise ValueError("请选择支持的画幅和分辨率")
    if type(seed) is not int or not 0 <= seed <= MAX_SEED:
        raise ValueError(f"种子范围为 0 到 {MAX_SEED}")
    if len(names) > MAX_IMAGES or not all(names):
        raise ValueError("底图与参考图合计最多 10 张，不能有空位")
    for ref in PICTURE.finditer(prompt):
        if not 1 <= int(ref[1]) <= len(names):
            raise ValueError(f"找不到 {ref[0]}，当前输入 {len(names)} 张图片")
    graph = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    graph["61"]["inputs"]["value"] = prompt
    # Fold the canvas's two megapixel constants and switch into the selector.
    graph["24"]["inputs"].update(aspect_ratio=RATIOS[ratio], megapixels=float(mp))
    graph["35"]["inputs"]["noise_seed"] = seed
    for i, name in enumerate(names, 1):
        slot = str(40 + i)
        graph[slot] = {"class_type": "LoadImage", "inputs": {"image": name}}
        graph["30"]["inputs"][f"images.image_{i}"] = [slot, 0]
    return graph


def check_nodes(nodes: dict, graph: dict) -> None:
    missing = sorted({node["class_type"] for node in graph.values()} - nodes.keys())
    if missing:
        raise ValueError("ComfyUI 缺少节点：" + "、".join(missing))
    for node in graph.values():
        kind = node["class_type"]
        if kind == "LoadImage":
            continue  # Actual remote filenames exist only after upload.
        spec = nodes[kind]["input"]
        for key, definition in {**spec.get("optional", {}), **spec.get("required", {})}.items():
            value = node["inputs"].get(key)
            if value is None or isinstance(value, list):
                continue
            choices = definition[0]
            if choices == "COMBO":
                choices = definition[1]["options"]
            if isinstance(choices, list) and value not in choices:
                if key in ("unet_name", "clip_name", "vae_name"):
                    raise ValueError(f"ComfyUI 缺少模型：{value}")
                raise ValueError(f"{kind} 不支持 {key} = {value}")


def output(history: dict) -> dict:
    images = history["outputs"].get("34", {}).get("images", [])
    if len(images) != 1 or not images[0].get("filename") or images[0].get("type") != "output":
        raise ValueError("SaveImage 未返回本次任务的完整图片")
    return images[0]
