"""KJ云学习 —— 纯算法层。

进度推算、轮转排课、文本解析与生成全部做成纯函数：传入配置对象与日期，
返回结果，既不碰数据库也不碰文件，方便复用与单测。

文本识别规则见 ``LABEL_RE``（行首编号）与 ``PROGRESS_FIELDS``（四个进度字段）。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

# 北京时间（全系统统一用它，避免服务器时区不一致）
CST = timezone(timedelta(hours=8), "CST")

# 中文数字，用于生成「第X节课」标题；超出范围时回退为阿拉伯数字。
CN_NUMERALS = "一二三四五六七八九十"

# 星期名，周一为 0（与 ``date.weekday()`` 对齐）。
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

# 轮转参数上限：防止异常配置在请求处理时构造超大列表（DoS）
MAX_DAILY_COURSES = 20
MAX_WEEKEND_COURSES = 20
MAX_SUB_PER_COURSE = 12

# 换行风格：本地两个 txt 实测为全 CRLF（Windows 记事本编辑），默认跟随。
# 导出文本固定用 Windows 换行（CRLF），不做成配置项

# 进度字段的固定顺序与编号前缀（形如 ``2>当前进度：0/541``）。
PROGRESS_FIELDS = (
    ("today", "今日进度"),
    ("current", "当前进度"),
    ("normal", "正常进度"),
    ("diff", "相差进度"),
)
# 用于识别「这一行是不是进度字段行」的中文标记
FIELD_MARKERS = tuple(f"{label}：" for _, label in PROGRESS_FIELDS)

# 行首标签，例如 "一." / "12." / "3>" / "(4)" / "①" / "a."。
# 统一先剥掉行首编号，再做关键词匹配。
LABEL_RE = re.compile(
    r"^\s*([一二三四五六七八九十]+\.|\d+\.|\d+>|\(\d+\)|[①-㊿]|[a-z]+\.)\s*"
)

# 进度字段正则，用于从进度文本里抽取数值。
FIELD_RES = {
    "today": re.compile(r"今日进度：[+-]?\d+"),
    "current": re.compile(r"当前进度：[+-]?\d+/\d+"),
    "normal": re.compile(r"正常进度：\d+/\d+"),
    "diff": re.compile(r"相差进度：[+-]?\d+"),
}

ONE_DAY = timedelta(days=1)

# 默认计划：首次启动即为一组可用配置，后续都能在「配置中心」里改。
DEFAULT_PLAN: dict = {
    "round_mode": "floor",
    # 大类只是文本里的分组标题，时限挂在任务上
    "categories": [],
    "tasks": [],
    "rotation": {
        "sub_per_course": 5,
        "daily_courses": 5,
        "weekend_courses": 2,
        "lesson_minutes": 100,
        "rest_minutes": 20,
        "subjects": [],
        "fixed_tasks": [],
    },
}


def eol_of(_line_ending: str | None = None) -> str:
    """导出文本的换行符：固定 CRLF（与 Windows 记事本一致）。"""
    return "\r\n"


def now() -> datetime:
    """当前北京时间（带时区）。"""
    return datetime.now(tz=CST)


def today() -> date:
    """北京时间当天日期。"""
    return datetime.now(tz=CST).date()


def parse_iso(value: str, fallback: date | None = None) -> date:
    """把 ``YYYY-MM-DD`` 解析为 :class:`date`；空值或非法值返回兜底日期。"""
    if value:
        try:
            return date.fromisoformat(str(value).strip())
        except ValueError:
            pass
    return fallback or today()


# 任务时间范围上限：超出即拒绝，防止「0001→9999」这类输入把单次请求放大成 CPU 炸弹。
PLAN_MIN_DATE = date(2000, 1, 1)
PLAN_MAX_DATE = date(2100, 12, 31)
PLAN_MAX_SPAN_DAYS = 1095  # 单个任务最长跨度 3 年


def clamp_day(value: date) -> date:
    """把任意日期钳制到允许的 2000–2100 区间内。"""
    if value < PLAN_MIN_DATE:
        return PLAN_MIN_DATE
    if value > PLAN_MAX_DATE:
        return PLAN_MAX_DATE
    return value


def check_task_dates(start: str, end: str) -> str | None:
    """校验任务的起止日期，返回错误信息（合法时返回 None）。

    规则：可解析为 ``YYYY-MM-DD``、位于 2000–2100、``end >= start``、
    且跨度不超过 :data:`PLAN_MAX_SPAN_DAYS` 天。
    ``start`` / ``end`` 任一为空时只校验非空的那一侧（兼容未排期的任务）。
    """
    parsed: dict[str, date] = {}
    for label, raw in (("开始日期", start), ("结束日期", end)):
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            day = date.fromisoformat(text)
        except ValueError:
            return f"{label}格式不正确（应为 YYYY-MM-DD）"
        if not PLAN_MIN_DATE <= day <= PLAN_MAX_DATE:
            return f"{label}必须在 2000-01-01 至 2100-12-31 之间"
        parsed[label] = day
    if "开始日期" in parsed and "结束日期" in parsed:
        begin, finish = parsed["开始日期"], parsed["结束日期"]
        if finish < begin:
            return "结束日期不能早于开始日期"
        if (finish - begin).days > PLAN_MAX_SPAN_DAYS:
            return f"时间跨度过长（最多 {PLAN_MAX_SPAN_DAYS} 天）"
    return None


def cn_number(index: int) -> str:
    """1 → 一，10 → 十，11 → 十一；超出十回退为阿拉伯数字。"""
    if 1 <= index <= len(CN_NUMERALS):
        return CN_NUMERALS[index - 1]
    return str(index)


def _to_int(value: object, default: int = 0) -> int:
    """尽量把任意值转成整数，失败时返回默认值。"""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


@dataclass
class Category:
    """大类：**只是文本里的分组标题**，本身不带时间概念。

    时限挂在每个任务上（见 :class:`Task`），所以同一大类下的任务
    可以各有各的起止日期，也可以有的有时限、有的没有。
    """

    name: str

    def to_dict(self) -> dict:
        return {"name": self.name}

    @classmethod
    def from_dict(cls, raw: dict) -> Category:
        return cls(name=str(raw.get("name", "")).strip())


@dataclass
class Task:
    """学习任务：``total`` 为任务点总量，``current`` 为已完成量。

    **填了开始日期和结束日期即自动计时**：按起止区间推算正常进度；
    否则视为无时限 —— 正常进度等于当前进度、相差为 0、今日应学为 0。
    ``category`` 只决定它归到文本里哪个分组标题下，留空就单独成块，
    大类与时限互不绑定。

    ``note`` 对应进度文本里任务块末尾的备注行（如「课程+实操+笔记+练习」），
    生成文本时原样写回，导入时自动接管，不会丢。
    """

    name: str
    total: int = 0
    category: str = ""
    current: int = 0
    note: str = ""
    start: str = ""
    end: str = ""

    @property
    def start_date(self) -> date:
        return parse_iso(self.start)

    @property
    def end_date(self) -> date:
        return parse_iso(self.end)

    @property
    def scheduled(self) -> bool:
        """有开始日期和结束日期即视为计时，按天推算正常进度。"""
        return bool(self.start and self.end)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "total": self.total,
            "category": self.category,
            "current": self.current,
            "note": self.note,
            "start": self.start,
            "end": self.end,
        }

    @classmethod
    def from_dict(cls, raw: dict, fallback: dict | None = None) -> Task:
        """``fallback`` 兼容旧数据：老版本把起止日期记在大类上。"""
        start = str(raw.get("start", "") or "")
        end = str(raw.get("end", "") or "")
        if not start and fallback:
            start = start or str(fallback.get("start", ""))
            end = end or str(fallback.get("end", ""))
        return cls(
            name=str(raw.get("name", "")).strip(),
            total=max(_to_int(raw.get("total")), 0),
            category=str(raw.get("category", "")),
            current=max(_to_int(raw.get("current")), 0),
            note=str(raw.get("note", "") or ""),
            start=start,
            end=end,
        )


@dataclass
class RotationPlan:
    """轮转排课配置。

    一节课 = ``sub_per_course`` 个时间段，每个时间段安排一个科目。
    **单个时间段的时长不是固定值**，而是由「每节课总时长 ÷ 时间段数」推导：
    100 分钟分 5 段是 20 分钟，分 4 段就是 25 分钟。
    """

    # 工作日 / 周末每天上几节课：进度推算与排课共用这一份，只配一次
    daily_courses: int = 5
    weekend_courses: int = 2
    # 一节课拆成几个时间段（独立配置）
    sub_per_course: int = 5
    lesson_minutes: int = 100
    rest_minutes: int = 20
    subjects: list[str] = field(default_factory=list)
    fixed_tasks: list[str] = field(default_factory=list)
    # 轮转基准日（YYYY-MM-DD）：手填就用它，留空则自动取最早任务的开始日期
    base_date: str = ""

    @property
    def slot_minutes(self) -> int:
        """单个时间段的时长：每节课总时长均分到各时间段。"""
        if self.sub_per_course <= 0:
            return max(self.lesson_minutes, 1)
        return max(round(self.lesson_minutes / self.sub_per_course), 1)

    def to_dict(self) -> dict:
        return {
            "sub_per_course": self.sub_per_course,
            "daily_courses": self.daily_courses,
            "weekend_courses": self.weekend_courses,
            "lesson_minutes": self.lesson_minutes,
            "rest_minutes": self.rest_minutes,
            "subjects": list(self.subjects),
            "fixed_tasks": list(self.fixed_tasks),
            "base_date": self.base_date,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> RotationPlan:
        # 上限用于限制单日排课/分段规模，避免异常配置在请求处理时构造超大列表
        sub_per_course = min(
            max(_to_int(raw.get("sub_per_course"), 5), 0), MAX_SUB_PER_COURSE
        )
        daily_courses = min(
            max(_to_int(raw.get("daily_courses"), 5), 0), MAX_DAILY_COURSES
        )
        weekend_courses = min(
            max(_to_int(raw.get("weekend_courses"), 2), 0), MAX_WEEKEND_COURSES
        )
        return cls(
            sub_per_course=sub_per_course,
            daily_courses=daily_courses,
            weekend_courses=weekend_courses,
            lesson_minutes=max(_to_int(raw.get("lesson_minutes"), 0), 0)
            or _to_int(raw.get("slot_minutes"), 20) * max(sub_per_course, 1),
            rest_minutes=max(_to_int(raw.get("rest_minutes"), 20), 0),
            subjects=[str(s) for s in raw.get("subjects", []) if str(s).strip()],
            fixed_tasks=[str(s) for s in raw.get("fixed_tasks", []) if str(s).strip()],
            base_date=str(raw.get("base_date", "") or "").strip(),
        )


@dataclass
class StudyPlan:
    """整体学习计划：进度推算规则 + 类别 + 任务 + 轮转。"""

    round_mode: str = "floor"
    categories: list[Category] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)
    rotation: RotationPlan = field(default_factory=RotationPlan)

    def category(self, name: str) -> Category | None:
        return next((c for c in self.categories if c.name == name), None)

    def task(self, name: str) -> Task | None:
        return next((t for t in self.tasks if t.name == name), None)

    @property
    def eol(self) -> str:
        """当前配置对应的换行符。"""
        return eol_of()

    def to_dict(self) -> dict:
        return {
            "round_mode": self.round_mode,
            "categories": [c.to_dict() for c in self.categories],
            "tasks": [t.to_dict() for t in self.tasks],
            "rotation": self.rotation.to_dict(),
        }

    @classmethod
    def from_dict(cls, raw: dict) -> StudyPlan:
        raw = raw or {}
        mode = str(raw.get("round_mode", "floor"))
        # 旧版本把起止日期记在大类上，这里取出来迁到任务上
        legacy = {
            str(c.get("name", "")): {
                "start": str(c.get("start", "")),
                "end": str(c.get("end", "")),
            }
            for c in (raw.get("categories") or [])
        }
        return cls(
            round_mode=mode if mode in ("floor", "round") else "floor",
            categories=[Category.from_dict(c) for c in raw.get("categories", []) or []],
            tasks=[
                Task.from_dict(t, legacy.get(str(t.get("category", ""))))
                for t in raw.get("tasks", []) or []
            ],
            rotation=_rotation_with_legacy_courses(raw),
        )


def _rotation_with_legacy_courses(raw: dict) -> RotationPlan:
    """把旧版放在顶层的 daily_courses / weekend_courses 并进 rotation。

    新版这两项只有一份（进度推算与排课共用），这里保证老数据不丢。
    """
    rotation_raw = dict(raw.get("rotation") or {})
    if "daily_courses" not in rotation_raw and "daily_courses" in raw:
        rotation_raw["daily_courses"] = raw["daily_courses"]
    if "weekend_courses" not in rotation_raw and "weekend_courses" in raw:
        rotation_raw["weekend_courses"] = raw["weekend_courses"]
    return RotationPlan.from_dict(rotation_raw)


def default_plan() -> StudyPlan:
    """返回内置默认计划。"""
    return StudyPlan.from_dict(DEFAULT_PLAN)


# --------------------------------------------------------------------------- #
# 进度推算
# --------------------------------------------------------------------------- #
def workday_weekend_counts(start: date, end: date) -> tuple[int, int]:
    """统计 ``[start, end)`` 区间内的工作日与周末天数。

    用整周（任意连续 7 天必含 5 个工作日 + 2 个周末）做整除，
    剩余不足一周的零头再逐日数。复杂度 O(1)，避免 start/end 跨度极大时
    逐日循环把单次请求拖成数秒 CPU（日期范围 DoS 的根因）。
    """
    if end <= start:
        return 0, 0
    total = (end - start).days
    weeks, rest = divmod(total, 7)
    workdays = weeks * 5
    weekends = weeks * 2
    start_weekday = start.weekday()
    for offset in range(rest):
        if (start_weekday + offset) % 7 < 5:
            workdays += 1
        else:
            weekends += 1
    return workdays, weekends


def total_classes(plan: StudyPlan, start: date, end: date) -> int:
    """某个周期内的总课时数（工作日与周末采用不同日课量）。"""
    workdays, weekends = workday_weekend_counts(start, end)
    return (
        workdays * plan.rotation.daily_courses
        + weekends * plan.rotation.weekend_courses
    )


def normal_progress(plan: StudyPlan, task: Task, ref: date) -> int:
    """截至 ``ref`` 当天（不含当天）应完成的任务点。

    看的是**任务自己的时限**：无时限就用当前进度充当正常进度。
    """
    if not task.scheduled:
        return task.current
    start, end = task.start_date, task.end_date
    if ref <= start:
        return 0
    span = total_classes(plan, start, end)
    if span <= 0:
        return 0
    workdays, weekends = workday_weekend_counts(start, min(ref, end))
    done = (
        workdays * plan.rotation.daily_courses
        + weekends * plan.rotation.weekend_courses
    )
    raw = done / span * task.total
    return round(raw) if plan.round_mode == "round" else math.floor(raw)


def today_target(plan: StudyPlan, task: Task, ref: date) -> int:
    """``ref`` 当天应完成的任务点，即正常进度的一日增量；无时限则为 0。"""
    if not task.scheduled:
        return 0
    delta = normal_progress(plan, task, ref + ONE_DAY) - normal_progress(
        plan, task, ref
    )
    return max(delta, 0)


def task_metrics(plan: StudyPlan, task: Task, ref: date | None = None) -> dict:
    """汇总单个任务的全部展示指标。"""
    ref = ref or today()
    timed = task.scheduled
    normal = normal_progress(plan, task, ref)
    diff = task.current - normal if timed else 0
    total = task.total
    current = task.current
    remaining = max(total - current, 0)
    percent = round(current / total * 100, 1) if total > 0 else 0.0

    days_left = None
    avg_needed = None
    if timed:
        days_left = max((task.end_date - ref).days, 0)
        if days_left > 0:
            avg_needed = round(remaining / days_left, 2)

    if remaining <= 0:
        status = "done"
    elif not timed:
        status = "untimed"
    elif diff > 0:
        status = "ahead"
    elif diff == 0:
        status = "ontrack"
    else:
        status = "behind"

    return {
        "name": task.name,
        "category": task.category,
        "total": total,
        "current": current,
        "note": task.note,
        "start": task.start,
        "end": task.end,
        "normal": normal,
        "diff": diff,
        "today_target": today_target(plan, task, ref),
        "timed": timed,
        "remaining": remaining,
        "percent": percent,
        "days_left": days_left,
        "avg_needed": avg_needed,
        "status": status,
    }


def derive_categories(plan: StudyPlan) -> list[str]:
    """从任务里按出现顺序推导大类名（去重、跳过空值）。

    大类不再单独配置，直接写在每个任务的 ``category`` 字段上；
    留空（或全空白）的任务归入「未分类」。
    """
    seen: list[str] = []
    for task in plan.tasks:
        name = (task.category or "").strip()
        if name and name not in seen:
            seen.append(name)
    return seen


def category_metrics(plan: StudyPlan, name: str, ref: date | None = None) -> dict:
    """某个大类下的汇总：只做分组统计，不含时间推算（时限在任务上）。"""
    ref = ref or today()
    items = [t for t in plan.tasks if (t.category or "").strip() == name]
    metrics = [task_metrics(plan, t, ref) for t in items]
    total = sum(m["total"] for m in metrics)
    current = sum(m["current"] for m in metrics)
    return {
        "name": name,
        "task_count": len(items),
        "total": total,
        "current": current,
        "timed_count": sum(1 for m in metrics if m["timed"]),
        "percent": round(current / total * 100, 1) if total > 0 else 0.0,
    }


def overview(plan: StudyPlan, ref: date | None = None) -> dict:
    """生成整个计划的概览数据，供仪表盘直接渲染。"""
    ref = ref or today()
    tasks = [task_metrics(plan, t, ref) for t in plan.tasks]
    categories = [category_metrics(plan, n, ref) for n in derive_categories(plan)]

    total = sum(item["total"] for item in tasks)
    current = sum(item["current"] for item in tasks)
    today_total = sum(item["today_target"] for item in tasks)

    return {
        "ref_date": ref.isoformat(),
        "tasks": tasks,
        "categories": categories,
        "summary": {
            "task_count": len(tasks),
            "total": total,
            "current": current,
            "remaining": max(total - current, 0),
            "percent": round(current / total * 100, 1) if total > 0 else 0.0,
            "today_target": today_total,
            "ahead": sum(1 for i in tasks if i["status"] == "ahead"),
            "behind": sum(1 for i in tasks if i["status"] == "behind"),
            "ontrack": sum(1 for i in tasks if i["status"] == "ontrack"),
        },
    }


# --------------------------------------------------------------------------- #
# 进度文本：解析 / 生成
#
# 输出为固定格式，包括 ``N>`` 字段前缀、每类内重新编号、CRLF 换行，
# 任务块末尾的备注行，以及 CRLF 换行且文件末尾不带换行。
# --------------------------------------------------------------------------- #
def _is_field_line(clean: str) -> bool:
    """剥离编号后的行是否是四个进度字段之一。"""
    return any(marker in clean for marker in FIELD_MARKERS)


def parse_progress_text(text: str, plan: StudyPlan) -> dict:
    """解析进度文本，抽出每个任务的当前进度与备注行。

    备注行 = 任务块里既不是字段、也不是类别/任务标题的非空行（形如
    形如「课程+实操+笔记+练习」「书籍」），原样收集以便回写时不丢。
    """
    task_names = [t.name for t in plan.tasks]
    cate_names = derive_categories(plan)
    progress: dict[str, int] = {}
    notes: dict[str, str] = {}
    current: str | None = None
    buffer: list[str] = []

    def flush() -> None:
        """把缓冲的备注行落给当前任务。"""
        if current and buffer:
            notes[current] = "\n".join(buffer)

    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        clean = LABEL_RE.sub("", stripped)
        has_label = bool(LABEL_RE.match(stripped))
        field_line = _is_field_line(clean)

        if current and field_line:
            if "当前进度：" in clean:
                task = plan.task(current)
                if task is not None:
                    head = clean.split("当前进度：", 1)[1].split("/", 1)[0]
                    try:
                        value = int(head)
                    except ValueError:
                        value = task.current
                    progress[current] = max(0, min(value, task.total))
            continue

        matched = next((n for n in task_names if n in clean), None)
        if matched and not field_line and (has_label or clean == matched):
            flush()
            current, buffer = matched, []
            continue

        # 类别标题（「一.工作」）不参与备注收集
        if has_label and any(name in clean for name in cate_names):
            continue

        if current:
            buffer.append(stripped)

    flush()
    return {
        "progress": progress,
        "notes": notes,
        "matched": len(progress),
        "missing": [t.name for t in plan.tasks if t.name not in progress],
    }


def _progress_block(title: str, tasks: list[Task], plan: StudyPlan, ref: date) -> str:
    """渲染单个类别块（任务编号在该块内从 1 开始）。"""
    lines = [title]
    for index, task in enumerate(tasks, 1):
        metrics = task_metrics(plan, task, ref)
        diff = metrics["diff"]
        target = metrics["today_target"]
        lines.append(f"{index}.{task.name}")
        lines.append(f"1>今日进度：{'+' + str(target) if target > 0 else '0'}")
        lines.append(f"2>当前进度：{task.current}/{task.total}")
        lines.append(f"3>正常进度：{metrics['normal']}/{task.total}")
        lines.append(f"4>相差进度：{'+' if diff > 0 else ''}{diff}")
        if task.note:
            note_lines = task.note.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            while note_lines and not note_lines[-1].strip():
                note_lines.pop()
            lines.extend(note_lines)
    return "\n".join(lines)


def build_progress_text(plan: StudyPlan, ref: date | None = None) -> str:
    """按当前配置生成进度文本，可直接覆盖回本地的进度 txt。"""
    ref = ref or today()
    names = derive_categories(plan)
    grouped: dict[str, list[Task]] = {n: [] for n in names}
    loose: list[Task] = []
    for task in plan.tasks:
        name = (task.category or "").strip()
        if name in grouped:
            grouped[name].append(task)
        else:
            loose.append(task)

    blocks: list[str] = []
    for index, name in enumerate(names, 1):
        members = grouped.get(name, [])
        if not members:
            continue
        blocks.append(_progress_block(f"{cn_number(index)}.{name}", members, plan, ref))
    if loose:
        blocks.append(
            _progress_block(f"{cn_number(len(blocks) + 1)}.未分类", loose, plan, ref)
        )

    if not blocks:
        return ""
    return "\n\n".join(blocks).replace("\n", plan.eol)


# --------------------------------------------------------------------------- #
# 轮转排课
# --------------------------------------------------------------------------- #
def rotation_base(plan: StudyPlan) -> date:
    """轮转的基准日：**优先用配置里手填的「轮转基准日」**。

    没填则取所有任务里最早的开始日期（自动）；都没有则退回今天。
    """
    configured = (plan.rotation.base_date or "").strip()
    if configured:
        return parse_iso(configured, today())
    starts = [t.start_date for t in plan.tasks if t.scheduled and t.start]
    return min(starts) if starts else today()


def rotation_offset(plan: RotationPlan, day: date, base: date | None = None) -> int:
    """计算 ``day`` 当天轮转起点在整个科目序列里的偏移量。

    只统计 ``day`` 之前已排的课程：工作日按 ``daily_courses``、周末按
    ``weekend_courses`` 累计，再乘以每节课的科目数，最后对科目总数取模。
    """
    count = len(plan.subjects)
    if count <= 0:
        return 0
    start = base or today()
    delta = (day - start).days
    if delta < 0:
        return 0
    weeks, rest = divmod(delta, 7)
    start_weekday = start.weekday()
    weekends = weeks * 2 + sum(1 for d in range(rest) if (start_weekday + d) % 7 >= 5)
    courses = (delta - weekends) * plan.daily_courses + weekends * (
        plan.weekend_courses
    )
    return courses * plan.sub_per_course % count


def build_rotation(
    plan: RotationPlan,
    day: date,
    logs: dict | None = None,
    base: date | None = None,
) -> dict:
    """生成 ``day`` 当天的轮转课表。

    一节课拆成 ``sub_per_course`` 个时间段，每个时间段安排一个科目并可单独
    记录完成情况。``logs`` 形如 ``{(课次下标, 时段下标): {"done": bool, "note": str}}``
    （下标从 0 开始），用来把「这个时段实际做了什么」贴回课表。
    """
    count = len(plan.subjects)
    is_weekend = day.weekday() >= 5
    courses = plan.weekend_courses if is_weekend else plan.daily_courses
    offset = rotation_offset(plan, day, base)
    logs = logs or {}

    lessons: list[dict] = []
    cursor = offset
    for index in range(courses):
        slots: list[dict] = []
        for step in range(plan.sub_per_course):
            record = logs.get((index, step)) or {}
            slots.append(
                {
                    "index": step + 1,
                    "subject": plan.subjects[(cursor + step) % count] if count else "",
                    "done": bool(record.get("done")),
                    "note": str(record.get("note", "") or ""),
                }
            )
        lessons.append(
            {
                "index": index + 1,
                "title": f"第{cn_number(index + 1)}节课",
                "slots": slots,
                "extras": list(plan.fixed_tasks),
            }
        )
        cursor += plan.sub_per_course

    total_slots = sum(len(lesson["slots"]) for lesson in lessons)
    done_slots = sum(
        1 for lesson in lessons for slot in lesson["slots"] if slot["done"]
    )
    return {
        "date": day.isoformat(),
        "is_weekend": is_weekend,
        "courses": courses,
        "offset": offset,
        "subjects": count,
        "lesson_minutes": plan.lesson_minutes,
        "slot_minutes": plan.slot_minutes,
        "rest_minutes": plan.rest_minutes,
        "total_slots": total_slots,
        "done_slots": done_slots,
        "lessons": lessons,
    }


def build_rotation_text(plan: RotationPlan, day: date, base: date | None = None) -> str:
    """把轮转课表渲染成固定格式的文本。"""
    data = build_rotation(plan, day, base=base)
    chunks: list[str] = []
    for lesson in data["lessons"]:
        lines = [f"{lesson['title']}："]
        names = [slot["subject"] for slot in lesson["slots"]]
        names.extend(lesson["extras"])
        lines.extend(f"{index}.{name}" for index, name in enumerate(names, 1))
        chunks.append("\n".join(lines))
    if not chunks:
        return ""
    return "\n\n".join(chunks).replace("\n", "\r\n")


# --------------------------------------------------------------------------- #
# 趋势序列
# --------------------------------------------------------------------------- #
def build_series(
    plan: StudyPlan,
    task: Task,
    points: list[dict],
    days: int = 60,
    ref: date | None = None,
) -> list[dict]:
    """生成 ``tasks`` 最近若干天的「正常进度 vs 实际进度」序列。

    正常进度由计划推算；实际进度取历史打点并向后顺延，打点之前的日期
    留空（返回 ``None``），避免图表把「没有数据」误画成「进度为 0」。
    """
    ref = ref or today()
    days = max(min(days, 730), 2)
    start = ref - timedelta(days=days - 1)
    lookup = {str(p["day"]): int(p["value"]) for p in points}
    known = sorted(lookup)

    series: list[dict] = []
    last: int | None = None
    for index in range(days):
        day = start + timedelta(days=index)
        key = day.isoformat()
        if key in lookup:
            last = lookup[key]
        elif last is None and known and known[0] <= key:
            last = 0
        series.append(
            {
                "day": key,
                "normal": normal_progress(plan, task, day),
                "actual": last,
            }
        )
    return series
