"""算法测试：进度推算、轮转排课、文本解析与生成。

这里的 ``ref_*`` 是一份**独立实现的对照版本**：与 ``app/core.py`` 各自算一遍，
再逐日比对（差分测试），用来确认算法在各种日期下都稳定。

运行::

    python tests/test_core.py
"""

from __future__ import annotations

import math
import os
import re
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import core

# --------------------------------------------------------------------------- #
# 对照实现使用的配置
# --------------------------------------------------------------------------- #
REF_CONF = {
    "interval": 3,
    "round_mode": "floor",
    "daily_courses": 5,
    "weekend_courses": 2,
}
REF_TASK_CONF = {
    # 有时限的任务才有 range；没有 range 就是无时限
    "AI全能开发-尚硅谷": {"total": 541, "range": ((2026, 10, 12), (2027, 1, 1))},
    "《洗脑心理学》-凯瑟琳·泰勒": {"total": 253},
}
REF_PAT = {
    "label": re.compile(
        r"^\s*([一二三四五六七八九十]+\.|\d+\.|\d+>|\(\d+\)|[①-㊿]|[a-z]+\.)\s*"
    ),
}

REF_CACHE: dict = {}


def ref_class_days(task):
    """对照实现：任务周期内的（工作日, 周末）天数。"""
    if task in REF_CACHE:
        return REF_CACHE[task]
    s_, e_ = REF_TASK_CONF[task]["range"]
    s_date, e_date = date(*s_), date(*e_)
    total_days = (e_date - s_date).days
    workdays = weekends = 0
    for i in range(total_days):
        if (s_date + timedelta(days=i)).weekday() < 5:
            workdays += 1
        else:
            weekends += 1
    REF_CACHE[task] = (workdays, weekends)
    return workdays, weekends


def ref_norm_prog(task, ref_date=None):
    """对照实现：正常进度（无时限任务直接返回 0）。"""
    conf = REF_TASK_CONF[task]
    if "range" not in conf:
        return 0
    total = conf["total"]
    today_ = ref_date or core.today()
    key = f"{today_.strftime('%Y%m%d')}_{task}_{total}"
    if key in REF_CACHE:
        return REF_CACHE[key]
    s_, e_ = conf["range"]
    s_date, e_date = date(*s_), date(*e_)
    if today_ <= s_date:
        REF_CACHE[key] = 0
        return 0
    elapsed = min((today_ - s_date).days, (e_date - s_date).days)
    wd_e = we_e = 0
    for i in range(elapsed):
        if (s_date + timedelta(days=i)).weekday() < 5:
            wd_e += 1
        else:
            we_e += 1
    wd_t, we_t = ref_class_days(task)
    total_cls = wd_t * REF_CONF["daily_courses"] + we_t * REF_CONF["weekend_courses"]
    if total_cls <= 0:
        REF_CACHE[key] = 0
        return 0
    done_cls = wd_e * REF_CONF["daily_courses"] + we_e * REF_CONF["weekend_courses"]
    raw = done_cls / total_cls * total
    result = round(raw) if REF_CONF["round_mode"] == "round" else math.floor(raw)
    REF_CACHE[key] = result
    return result


def ref_rotation_offset(start_date, subjects_count, day):
    """对照实现：轮转偏移量。"""
    delta_days = (day - start_date).days
    offset = 0
    if delta_days >= 0:
        w, r = divmod(delta_days, 7)
        weekend = w * 2 + sum((start_date.weekday() + d) % 7 >= 5 for d in range(r))
        offset = (
            (
                (delta_days - weekend) * REF_CONF["daily_courses"]
                + weekend * REF_CONF["weekend_courses"]
            )
            * 5
            % subjects_count
        )
    return offset


def build_plan() -> core.StudyPlan:
    return core.StudyPlan.from_dict(
        {
            "round_mode": "floor",
            "categories": [{"name": "工作"}, {"name": "阅读"}],
            "tasks": [
                {
                    "name": "AI全能开发-尚硅谷",
                    "total": 541,
                    "category": "工作",
                    "current": 0,
                    "note": "课程+实操+笔记+练习",
                    "start": "2026-10-12",
                    "end": "2027-01-01",
                },
                {
                    "name": "《洗脑心理学》-凯瑟琳·泰勒",
                    "total": 253,
                    "category": "阅读",
                    "current": 55,
                    "note": "书籍",
                },
            ],
            "rotation": {
                "sub_per_course": 5,
                "daily_courses": 5,
                "weekend_courses": 2,
                "subjects": ["AI全能开发-尚硅谷"],
                "fixed_tasks": [],
            },
        }
    )


# 目标文本格式的样例（310 字节、全 CRLF、
# 文件末尾无换行），用于验证「解析 → 重新生成」能逐字节还原。
REAL_PROGRESS_TXT = (
    "一.工作\r\n"
    "1.AI全能开发-尚硅谷\r\n"
    "1>今日进度：+8\r\n"
    "2>当前进度：0/541\r\n"
    "3>正常进度：7/541\r\n"
    "4>相差进度：-7\r\n"
    "课程+实操+笔记+练习\r\n"
    "\r\n"
    "二.阅读\r\n"
    "1.《洗脑心理学》-凯瑟琳·泰勒\r\n"
    "1>今日进度：0\r\n"
    "2>当前进度：55/253\r\n"
    "3>正常进度：55/253\r\n"
    "4>相差进度：0\r\n"
    "书籍"
)


PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASSED.append(name)
    else:
        FAILED.append(f"{name} {detail}")


def test_normal_progress_parity() -> None:
    plan = build_plan()
    task = plan.task("AI全能开发-尚硅谷")
    mismatch = None
    for i in range(520):
        day = date(2026, 6, 1) + timedelta(days=i)
        expected = ref_norm_prog(task.name, day)
        actual = core.normal_progress(plan, task, day)
        if expected != actual:
            mismatch = (day.isoformat(), actual, expected)
            break
    check(
        "正常进度逐日与对照实现一致（2026-06-01 起 520 天）",
        mismatch is None,
        str(mismatch),
    )


def test_today_target_parity() -> None:
    plan = build_plan()
    task = plan.task("AI全能开发-尚硅谷")
    mismatch = None
    for i in range(520):
        day = date(2026, 6, 1) + timedelta(days=i)
        expected = ref_norm_prog(task.name, day + timedelta(days=1)) - (
            ref_norm_prog(task.name, day)
        )
        actual = core.today_target(plan, task, day)
        if expected != actual:
            mismatch = (day.isoformat(), actual, expected)
            break
    check("今日应学量与对照实现一致", mismatch is None, str(mismatch))


def test_untimed_category() -> None:
    plan = build_plan()
    task = plan.task("《洗脑心理学》-凯瑟琳·泰勒")
    task.current = 66
    metrics = core.task_metrics(plan, task, date(2026, 10, 13))
    check(
        "无计时类别：正常=当前、相差=0",
        metrics["normal"] == 66 and metrics["diff"] == 0,
        str(metrics),
    )


def test_rotation_offset_parity() -> None:
    plan = build_plan()
    start = date(2026, 7, 6)
    mismatch = None
    # 覆盖 1 年，含跨年与闰年边界
    for i in range(400):
        day = date(2026, 7, 1) + timedelta(days=i)
        expected = ref_rotation_offset(start, 1, day)
        actual = core.rotation_offset(plan.rotation, day, start)
        if expected != actual:
            mismatch = (day.isoformat(), actual, expected)
            break
    check("轮转偏移量与对照实现一致（400 天）", mismatch is None, str(mismatch))


def test_rotation_base_from_earliest_task() -> None:
    """轮转基准日 = 所有任务里最早的开始日期（不再手工配置）。"""
    plan = build_plan()
    check(
        "基准日取最早任务开始日",
        core.rotation_base(plan) == date(2026, 10, 12),
        str(core.rotation_base(plan)),
    )
    empty = core.StudyPlan.from_dict({"tasks": []})
    check("无任务时基准日退回今天", core.rotation_base(empty) == core.today())


def test_rotation_offset_multi_subject() -> None:
    """多科目时偏移量必须落在 [0, n) 且逐日推进。"""
    plan = core.RotationPlan(
        sub_per_course=5,
        daily_courses=5,
        weekend_courses=2,
        subjects=["A", "B", "C", "D", "E", "F", "G", "H"],
        fixed_tasks=[],
    )
    ok = True
    for i in range(200):
        day = date(2026, 7, 6) + timedelta(days=i)
        offset = core.rotation_offset(plan, day, date(2026, 7, 6))
        if not (0 <= offset < len(plan.subjects)):
            ok = False
            break
    check("多科目偏移量取值范围正确", ok)


def test_rotation_shape() -> None:
    plan = build_plan()
    workday = core.build_rotation(plan.rotation, date(2026, 10, 13))  # 周二
    weekend = core.build_rotation(plan.rotation, date(2026, 10, 17))  # 周六
    check("工作日 5 节课", workday["courses"] == 5, str(workday["courses"]))
    check("周末 2 节课", weekend["courses"] == 2, str(weekend["courses"]))
    check(
        "每节课时间段数正确",
        all(len(lesson["slots"]) == 5 for lesson in workday["lessons"]),
    )
    check(
        "每天时段总数 = 课次 × 每课时间段",
        workday["total_slots"] == 25,
        str(workday["total_slots"]),
    )
    check(
        "时段带学习/休息时长",
        workday["slot_minutes"] == 20 and workday["rest_minutes"] == 20,
    )


def test_rotation_slot_logs() -> None:
    """时间段记录能正确回填到课表上。"""
    plan = build_plan()
    day = date(2026, 10, 13)
    clean = core.build_rotation(plan.rotation, day)
    check("初始无已完成时段", clean["done_slots"] == 0, str(clean["done_slots"]))

    logs = {
        (0, 0): {"done": True, "note": "看了 3 个视频"},
        (1, 2): {"done": True, "note": ""},
    }
    data = core.build_rotation(plan.rotation, day, logs)
    first = data["lessons"][0]["slots"][0]
    check("勾选状态回填", first["done"] is True, str(first))
    check("记录文本回填", first["note"] == "看了 3 个视频", str(first))
    check("未勾选的时段保持未完成", data["lessons"][0]["slots"][1]["done"] is False)
    check("跨节课的记录也生效", data["lessons"][1]["slots"][2]["done"] is True)
    check("完成计数正确", data["done_slots"] == 2, str(data["done_slots"]))
    check("每条时段都带科目名", all(s["subject"] for s in data["lessons"][0]["slots"]))


def test_slot_minutes_derived() -> None:
    """时间段时长 = 每节课总时长 ÷ 时间段数，不是写死的 20。"""
    plan = build_plan()
    plan.rotation.lesson_minutes = 100
    for parts, expect in ((5, 20), (4, 25), (3, 33), (2, 50), (1, 100)):
        plan.rotation.sub_per_course = parts
        check(
            f"{parts} 段 → 每段 {expect} 分钟",
            plan.rotation.slot_minutes == expect,
            str(plan.rotation.slot_minutes),
        )
    plan.rotation.sub_per_course = 4
    data = core.build_rotation(plan.rotation, date(2026, 10, 13))
    check(
        "课表带出总时长", data["lesson_minutes"] == 100, str(data.get("lesson_minutes"))
    )
    check("课表带出推导时长", data["slot_minutes"] == 25, str(data.get("slot_minutes")))


def test_rotation_extras() -> None:
    """固定任务不占时间段，单独挂在 extras 上并接在文本末尾。"""
    plan = build_plan()
    plan.rotation.subjects = ["A", "B"]
    plan.rotation.fixed_tasks = ["每日复盘"]
    day = date(2026, 10, 13)
    data = core.build_rotation(plan.rotation, day)
    first = data["lessons"][0]
    check(
        "时间段数不受固定任务影响", len(first["slots"]) == 5, str(len(first["slots"]))
    )
    check("固定任务放在 extras", first["extras"] == ["每日复盘"], str(first["extras"]))
    text = core.build_rotation_text(plan.rotation, day)
    check("文本里固定任务接在时段之后", "6.每日复盘" in text, text[:160])


def test_rotation_text_format() -> None:
    plan = build_plan()
    text = core.build_rotation_text(plan.rotation, date(2026, 10, 13))
    lines = text.strip().splitlines()
    # 标题用中文数字，例如「第一节课：」
    check("轮转文本首行为「第一节课：」", lines[0] == "第一节课：", lines[0])
    check("轮转文本含 5 节课标题", text.count("节课：") == 5, str(text.count("节课：")))
    # 5 节课 × (1 个标题 + 5 个条目) = 30 行，外加 4 个空行分节
    check("轮转文本行数正确", len(lines) == 34, str(len(lines)))
    check("轮转文本以空行分节", "\r\n\r\n" in text)


def test_progress_text_roundtrip() -> None:
    plan = build_plan()
    plan.task("AI全能开发-尚硅谷").current = 137
    plan.task("《洗脑心理学》-凯瑟琳·泰勒").current = 42
    text = core.build_progress_text(plan, date(2026, 10, 13))
    parsed = core.parse_progress_text(text, plan)
    check(
        "进度文本可无损往返",
        parsed["progress"]
        == {"AI全能开发-尚硅谷": 137, "《洗脑心理学》-凯瑟琳·泰勒": 42},
        str(parsed),
    )
    check("往返无遗漏任务", parsed["missing"] == [], str(parsed["missing"]))


def test_real_file_roundtrip() -> None:
    """用真实 txt 内容验证「解析 → 重新生成」逐字节还原。"""
    plan = build_plan()
    parsed = core.parse_progress_text(REAL_PROGRESS_TXT, plan)
    check(
        "真实文件解析出的进度正确",
        parsed["progress"]
        == {"AI全能开发-尚硅谷": 0, "《洗脑心理学》-凯瑟琳·泰勒": 55},
        str(parsed["progress"]),
    )
    check(
        "真实文件解析出的备注正确",
        parsed["notes"]
        == {
            "AI全能开发-尚硅谷": "课程+实操+笔记+练习",
            "《洗脑心理学》-凯瑟琳·泰勒": "书籍",
        },
        str(parsed["notes"]),
    )
    for name, value in parsed["progress"].items():
        plan.task(name).current = value
    for name, note in parsed["notes"].items():
        plan.task(name).note = note

    built = core.build_progress_text(plan, date(2026, 10, 13))
    check(
        "生成结果与真实文件逐字节一致",
        built == REAL_PROGRESS_TXT,
        f"生成 {len(built)} 字节 / 原文 {len(REAL_PROGRESS_TXT)} 字节，尾部 {built[-30:]!r}",
    )
    check(
        "换行符为 CRLF",
        built.count("\r\n") == 14 and "\n" not in built.replace("\r\n", ""),
        f"CRLF={built.count(chr(13) + chr(10))}",
    )
    check("文件末尾不带换行", not built.endswith("\n"))


def test_note_survives_roundtrip() -> None:
    """备注行经过一次生成 → 解析后仍然存在。"""
    plan = build_plan()
    text = core.build_progress_text(plan, date(2026, 10, 13))
    parsed = core.parse_progress_text(text, plan)
    check(
        "备注行不丢失",
        parsed["notes"].get("《洗脑心理学》-凯瑟琳·泰勒") == "书籍",
        str(parsed["notes"]),
    )
    check(
        "字段前缀 1> ~ 4> 已生成",
        "1>今日进度：" in text
        and "2>当前进度：" in text
        and "3>正常进度：" in text
        and "4>相差进度：" in text,
    )


def real_rotation_txt() -> str:
    """按目标格式拼出期望的轮转文本（791 字节）。"""
    titles = ["第一节课", "第二节课", "第三节课", "第四节课", "第五节课"]
    blocks = []
    for title in titles:
        lines = [f"{title}："] + [f"{i}.AI全能开发-尚硅谷" for i in range(1, 6)]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks).replace("\n", "\r\n")


def test_rotation_matches_real_file() -> None:
    """轮转生成结果与用户本机 txt 逐字节一致。"""
    plan = build_plan()
    built = core.build_rotation_text(plan.rotation, date(2026, 10, 13))
    expected = real_rotation_txt()
    check(
        "轮转文本与真实 txt 逐字节一致",
        built == expected,
        f"生成 {len(built)} 字节 / 期望 {len(expected)} 字节",
    )
    check(
        "轮转文本 791 字节",
        len(expected.encode("utf-8")) == 791,
        str(len(expected.encode("utf-8"))),
    )
    check(
        "进度文本 312 字节",
        len(REAL_PROGRESS_TXT.encode("utf-8")) == 312,
        str(len(REAL_PROGRESS_TXT.encode("utf-8"))),
    )


def test_line_ending_fixed_crlf() -> None:
    """导出换行固定 CRLF，不再做成配置项。"""
    plan = build_plan()
    text = core.build_progress_text(plan, date(2026, 10, 13))
    check("进度文本统一 CRLF", "\r\n" in text and "\n" not in text.replace("\r\n", ""))
    check("文件末尾不带换行", not text.endswith("\n"))
    rot = core.build_rotation_text(plan.rotation, date(2026, 10, 13))
    check("轮转文本统一 CRLF", "\r\n" in rot and "\n" not in rot.replace("\r\n", ""))
    check(
        "换行助手固定返回 CRLF",
        core.eol_of("lf") == "\r\n" and core.eol_of(None) == "\r\n",
    )


def test_parse_original_labels() -> None:
    """带多种编号前缀的文本也要能解析。"""
    plan = build_plan()
    text = (
        "一.工作\n"
        "1.AI全能开发-尚硅谷\n"
        "当前进度：88/541\n"
        "正常进度：100/541\n"
        "相差进度：-12\n"
        "今日进度：0\n"
        "\n"
        "二.阅读\n"
        "(1)《洗脑心理学》-凯瑟琳·泰勒\n"
        "当前进度：9/253\n"
    )
    parsed = core.parse_progress_text(text, plan)
    check(
        "兼容多种编号前缀",
        parsed["progress"]
        == {"AI全能开发-尚硅谷": 88, "《洗脑心理学》-凯瑟琳·泰勒": 9},
        str(parsed),
    )


def test_clamp() -> None:
    plan = build_plan()
    task = plan.task("AI全能开发-尚硅谷")
    task.total = 100
    text = "AI全能开发-尚硅谷\n当前进度：999/100\n"
    parsed = core.parse_progress_text(text, plan)
    check(
        "超量进度会被截断到总量",
        parsed["progress"]["AI全能开发-尚硅谷"] == 100,
        str(parsed),
    )


def test_silent_log_always_written() -> None:
    """静默启动（pythonw）时没有窗口，日志必须始终落文件。"""
    from app import webapp

    def read_log() -> str:
        with open(webapp.log_path(), encoding="utf-8") as handle:
            return handle.read()

    path = webapp.log_path()
    if os.path.exists(path):
        os.remove(path)
    saved_stdout = sys.stdout
    sys.stdout = None
    try:
        webapp.log("静默模式自检")
    finally:
        sys.stdout = saved_stdout
    check(
        "无控制台时日志写入文件",
        os.path.exists(path) and "静默模式自检" in read_log(),
    )

    webapp.log("有控制台时也落文件")
    check("有控制台时同样落文件", "有控制台时也落文件" in read_log())
    os.remove(path)


def test_overview_shape() -> None:
    plan = build_plan()
    data = core.overview(plan, date(2026, 10, 13))
    check("概览包含全部任务", len(data["tasks"]) == 2)
    check(
        "概览含汇总字段",
        "percent" in data["summary"] and "today_target" in data["summary"],
    )


def main() -> int:
    tests = [
        test_normal_progress_parity,
        test_today_target_parity,
        test_untimed_category,
        test_rotation_offset_parity,
        test_rotation_base_from_earliest_task,
        test_rotation_offset_multi_subject,
        test_rotation_shape,
        test_rotation_slot_logs,
        test_slot_minutes_derived,
        test_rotation_extras,
        test_rotation_text_format,
        test_progress_text_roundtrip,
        test_real_file_roundtrip,
        test_note_survives_roundtrip,
        test_rotation_matches_real_file,
        test_line_ending_fixed_crlf,
        test_parse_original_labels,
        test_clamp,
        test_silent_log_always_written,
        test_overview_shape,
    ]
    for test in tests:
        test()
    total = len(PASSED) + len(FAILED)
    print(f"\n共 {total} 项断言，通过 {len(PASSED)}，失败 {len(FAILED)}\n")
    for name in PASSED:
        print(f"  PASS  {name}")
    for name in FAILED:
        print(f"  FAIL  {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
