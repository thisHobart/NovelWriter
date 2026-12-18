"""作者可改写的参数预设和旧作品幕名的读取规则。"""

GENRE_OPTIONS = ["悬疑推理", "恐怖", "科幻", "爱情"]

# 主题、基调按题材给预设；题材不属于任何预设时用空串这一组（通用）。
THEME_OPTIONS = {
    "悬疑推理": ("真相的代价", "正义与程序的冲突", "每个人都有不可告人的秘密", "记忆与谎言", "罪与罚"),
    "恐怖": ("无法摆脱的过去", "恐惧源自人心", "被遗忘的禁忌", "家族的诅咒", "理智的崩塌"),
    "科幻": ("技术进步的代价", "何以为人", "记忆与身份", "个体与集体的抉择", "文明的存续"),
    "爱情": ("成长与和解", "爱与自我实现", "错过与重逢", "治愈与陪伴", "门第与真心"),
    "": ("成长与代价", "选择与后果", "身份认同", "理想与现实"),
}
TONE_OPTIONS = {
    "悬疑推理": ("冷静克制、步步紧逼", "冷峻写实", "阴郁压抑", "紧张悬疑、反转不断"),
    "恐怖": ("阴森压抑", "不安渐强、慢热惊悚", "诡谲克制", "绝望窒息"),
    "科幻": ("冷峻理性", "克制而有张力", "宏大史诗", "荒凉孤寂"),
    "爱情": ("温暖治愈", "轻松甜蜜", "细腻克制", "虐心深情"),
    "": ("克制而有张力", "沉重写实", "轻松幽默", "温暖治愈"),
}

# 仅供旧稿导入时按章节原有顺序排列材料。
STRUCTURE_SECTIONS_MAP = {
    "3-Act Structure": ("Act 1: Setup", "Act 2: Confrontation", "Act 3: Resolution"),
    "6-Act Structure": ("Beginning", "Rising Action", "First Climax", "Solution Finding", "Second Climax", "Resolution"),
    "Fichtean Curve": ("Inciting Incident", "Rising Action", "Climax", "Falling Action", "Denouement"),
    "Seven-Point Structure": ("Hook", "Plot Point 1", "Pinch Point 1", "Midpoint", "Pinch Point 2", "Plot Point 2", "Resolution"),
    "Hero's Journey": (
        "The Ordinary World", "The Call to Adventure", "Refusal of the Call", "Meeting the Mentor",
        "Crossing the Threshold", "Tests, Allies, and Enemies", "Approach to the Inmost Cave",
        "The Ordeal", "Reward (Seizing the Sword)", "The Road Back", "The Resurrection", "Return with the Elixir"
    ),
    "Hero's Journey (Simplified)": ("Departure", "Initiation", "Return"),
    "Save the Cat!": (
        "Opening Image", "Theme Stated", "Set-up", "Catalyst", "Debate", "Break into Two", "B Story",
        "Fun and Games", "Midpoint", "Bad Guys Close In", "All Is Lost", "Dark Night of the Soul",
        "Break into Three", "Finale", "Final Image"
    ),
    "Episodic Structure": (
        "Episode 1: Introduction", "Episode 2: Rising Action", "Episode 3: Midpoint/Turning Point",
        "Episode 4: Climax Actions", "Episode 5: Resolution/Lead to Next"
    ),
}


def act_file_stem(structure: str, section: str) -> str:
    """旧作品某一幕的文件名（不含扩展名），例如 6-act_structure_first_climax。"""
    part = section.lower().replace(" ", "_").replace(":", "").replace("/", "_")
    return f"{structure.lower().replace(' ', '_')}_{part}"


def act_for_file(stem: str) -> tuple[int, str] | None:
    """文件名认得出是哪一幕时，返回（在结构里的序号, 幕名）。"""
    stem = stem.lower()
    for structure, names in STRUCTURE_SECTIONS_MAP.items():
        for order, name in enumerate(names):
            if act_file_stem(structure, name) == stem:
                return order, name
    return None
