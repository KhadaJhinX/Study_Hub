"""端到端接口测试：把全部 JSON 接口与鉴权链路跑一遍。

先启动服务，再执行::

    python run.py &                     # 或另开一个终端
    python tests/test_api.py            # 默认打 http://127.0.0.1:18001
    python tests/test_api.py http://127.0.0.1:8001
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
# 对端已有账号时，把「用户名 密码」作为第二、三个参数传入，脚本会先登录。
CURRENT_USER = sys.argv[2] if len(sys.argv) > 2 else ""
CURRENT_PASSWORD = sys.argv[3] if len(sys.argv) > 3 else ""
CST = timezone(timedelta(hours=8), "CST")
DAY = datetime.now(tz=CST).date().isoformat()
# 与"今天是不是周末"解耦：轮转/时段类断言固定用可控日期，
# 否则周末（默认周末只排 2 节课 / 10 时段）会让回归门禁误报。
WORKDAY = "2026-10-13"  # 周二：5 节课 / 25 时段
WEEKEND = "2026-10-17"  # 周六：2 节课 / 10 时段
WEEK_ANCHOR = "2026-10-14"  # 任意一天，用于验证"起始日归一为周一"

_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASSED if condition else FAILED).append(
        name if condition else f"{name} → {detail}"
    )


def call(
    method: str, path: str, body: dict | None = None, opener=None
) -> tuple[int, dict]:
    # 任务名可能含中文，统一做一次百分号编码（保留已有分隔符与转义）
    path = urllib.parse.quote(path, safe="/?=&%")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method)
    if data:
        request.add_header("Content-Type", "application/json")
    try:
        with (opener or _opener).open(request, timeout=10) as response:
            raw = response.read().decode("utf-8", "replace")
            return response.status, _safe_json(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        return exc.code, _safe_json(raw)
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": repr(exc)}


def _safe_json(raw: str) -> dict:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"data": parsed}
    except ValueError:
        return {"raw": raw[:200]}


def main() -> int:
    if CURRENT_USER:
        status, data = call(
            "POST",
            "/api/auth/login",
            {"username": CURRENT_USER, "password": CURRENT_PASSWORD},
        )
        if status != 200:
            print(f"登录失败（HTTP {status}），请确认第二个参数是当前口令")
            return 2

    # 1. 健康检查
    status, data = call("GET", "/api/health")
    check("健康检查返回 200", status == 200, str(status))
    check("健康检查含版本号", bool(data.get("version")), str(data))
    if status != 200:
        # 这是「客户端测试」，不会自启服务。以前这里硬跑下去只会在第 154 行
        # 抛 KeyError: 'tasks'，让人误以为是应用 bug（实为没连上服务）。
        print()
        print(f"无法访问 {BASE}/api/health（HTTP {status}）。")
        print("test_api.py 针对「已启动的服务」运行，不会自行拉起服务。")
        print("请先启动服务，再带账号运行：")
        print("    python run.py --port 8765 &")
        print("    python tests/test_api.py http://127.0.0.1:8765 <用户名> <口令>")
        print("注意：站点必须已完成首次初始化（POST /api/auth/setup），"
              "否则 /api/plan、/api/state 会被鉴权守卫挡下。")
        return 2

    # 1b. 配置计划（新用户默认无任务，先写入一份带任务的计划）
    status, _ = call(
        "PUT",
        "/api/plan",
        {
            "plan": {
                "round_mode": "floor",
                "categories": [{"name": "工作"}, {"name": "阅读"}],
                "tasks": [
                    {
                        "name": "AI全能开发-尚硅谷",
                        "total": 541,
                        "category": "工作",
                        "note": "课程+实操+笔记+练习",
                        "start": "2026-10-12",
                        "end": "2027-01-01",
                    },
                    {
                        "name": "《洗脑心理学》-凯瑟琳·泰勒",
                        "total": 253,
                        "category": "阅读",
                        "note": "书籍",
                    },
                ],
                "rotation": {"subjects": ["AI全能开发-尚硅谷"]},
            }
        },
    )
    check("配置计划返回 200", status == 200, str(status))

    # 2. 初始状态
    status, data = call("GET", f"/api/state?date={DAY}")
    check("状态接口返回 200", status == 200, str(status))
    plan = data.get("plan", {})
    if not plan.get("tasks"):
        # 拿不到任务通常不是应用 bug，而是站点未初始化 / 未登录 / 计划为空。
        print()
        print("/api/state 返回的计划里没有任务（plan=" + str(plan)[:120] + "）。")
        print("一般是站点未完成首次初始化，或当前会话未登录。")
        print("请用「用户名 口令」两个参数运行，并先完成 POST /api/auth/setup。")
        return 2
    names = [t["name"] for t in plan.get("tasks", [])]
    check("配置计划含两个任务", len(names) == 2, str(names))
    check("配置计划含工作/阅读类别", len(plan.get("categories", [])) == 2)

    # 3. 进度更新
    status, data = call(
        "POST",
        "/api/progress",
        {"task": "AI全能开发-尚硅谷", "current": 137, "date": DAY},
    )
    check("更新进度返回 200", status == 200, str(status))
    tasks = {
        t["name"]: t for t in data.get("state", {}).get("overview", {}).get("tasks", [])
    }
    check(
        "进度已写入",
        tasks.get("AI全能开发-尚硅谷", {}).get("current") == 137,
        str(tasks),
    )

    # 4. 进度历史
    query = urllib.parse.quote("AI全能开发-尚硅谷")
    status, data = call("GET", f"/api/series?task={query}&days=10")
    points = data.get("points", [])
    check("趋势序列长度为 10", len(points) == 10, str(len(points)))
    check(
        "趋势序列末点为最新进度",
        points and points[-1]["actual"] == 137,
        str(points[-1:] if points else []),
    )

    # 5. 保存配置（任务总量改为 600）
    plan["tasks"][0]["total"] = 600
    status, data = call("PUT", "/api/plan", {"plan": plan})
    check("保存配置返回 200", status == 200, str(status))
    check(
        "配置已持久化",
        data.get("plan", {}).get("tasks", [{}])[0].get("total") == 600,
        str(data.get("plan", {}).get("tasks")),
    )

    # 5b. 日期范围钳制：超范围 / 超跨度必须 400（防止 0001→9999 拖垮单次请求）
    def plan_with_range(start: str, end: str) -> dict:
        return {
            "plan": {
                "round_mode": "floor",
                "categories": [{"name": "工作"}],
                "tasks": [
                    {
                        "name": "范围校验",
                        "total": 10,
                        "category": "工作",
                        "start": start,
                        "end": end,
                    }
                ],
                "rotation": {"subjects": ["范围校验"]},
            }
        }

    for bad_start, bad_end in [
        ("0001-01-01", "9999-12-31"),
        ("1999-12-31", "2026-01-01"),
        ("2026-01-01", "2101-01-01"),
        ("2026-01-01", "2029-01-01"),  # 1096 天，超出 1095 天上限
        ("2026-06-01", "2026-01-01"),  # 结束早于开始
    ]:
        status, data = call("PUT", "/api/plan", plan_with_range(bad_start, bad_end))
        check(
            f"日期越界被拒 400（{bad_start}→{bad_end}）",
            status == 400,
            f"{status} {str(data)[:80]}",
        )
    status, data = call("PUT", "/api/plan", plan_with_range("2026-01-01", "2028-12-31"))
    check("1095 天跨度可保存", status == 200, str(status))
    status, data = call("GET", "/api/state?date=9999-12-31")
    check(
        "越界 date 被钳制为 2100-12-31 且 200",
        status == 200 and data.get("meta", {}).get("ref_date") == "2100-12-31",
        str(data.get("meta")),
    )
    status, data = call("GET", "/api/state?date=0001-01-01")
    check(
        "过早 date 被钳制为 2000-01-01 且 200",
        status == 200 and data.get("meta", {}).get("ref_date") == "2000-01-01",
        str(data.get("meta")),
    )
    # 还原成后续用例依赖的两任务计划
    status, data = call("PUT", "/api/plan", {"plan": plan})
    check("还原带任务的计划", status == 200, str(status))

    # 6. 进度文本解析与导入
    text = (
        "一.工作\n1.AI全能开发-尚硅谷\n当前进度：200/600\n"
        "正常进度：0/600\n相差进度：0\n今日进度：0\n"
    )
    status, data = call("POST", "/api/progress/parse", {"text": text})
    check("解析接口识别 1 个任务", data.get("matched") == 1, str(data))
    status, data = call("POST", "/api/progress/import", {"text": text, "apply": True})
    applied = {a["task"]: a["current"] for a in data.get("applied", [])}
    check("导入后进度为 200", applied.get("AI全能开发-尚硅谷") == 200, str(applied))

    # 7. 轮转（固定日期：断言与运行当天是星期几无关）
    status, data = call("POST", "/api/rotation", {"date": WORKDAY})
    rotation = data.get("rotation", {})
    check(
        "轮转工作日 5 节课", rotation.get("courses") == 5, str(rotation.get("courses"))
    )
    check("轮转文本非空", bool((rotation.get("text") or "").strip()))
    status, data = call("POST", "/api/rotation", {"date": WEEKEND})
    check(
        "轮转周末 2 节课",
        data.get("rotation", {}).get("courses") == 2,
        str(data.get("rotation", {}).get("courses")),
    )

    # 7.5 时间段记录：写下内容即视为完成（没有独立的完成开关）
    status, data = call(
        "POST",
        "/api/rotation/log",
        {"date": WORKDAY, "lesson": 0, "slot": 0, "note": "看了 3 个视频"},
    )
    check("写入记录返回 200", status == 200, str(status))
    record = data.get("record", {})
    check("记录内容已保存", record.get("note") == "看了 3 个视频", str(record))
    check("有记录即视为完成", record.get("done") is True, str(record))
    check(
        "课表回填完成数",
        data.get("rotation", {}).get("done_slots") == 1,
        str(data.get("rotation", {}).get("done_slots")),
    )
    check(
        "课表回填记录文本",
        data["rotation"]["lessons"][0]["slots"][0]["note"] == "看了 3 个视频",
        str(data["rotation"]["lessons"][0]["slots"][0]),
    )

    status, data = call(
        "POST",
        "/api/rotation/log",
        {"date": WORKDAY, "lesson": 0, "slot": 1, "note": "第二段也记了"},
    )
    check(
        "再记一条完成数累加",
        data.get("rotation", {}).get("done_slots") == 2,
        str(data.get("rotation", {}).get("done_slots")),
    )

    status, data = call(
        "POST",
        "/api/rotation/log",
        {"date": WORKDAY, "lesson": 0, "slot": 1, "note": ""},
    )
    check(
        "清空记录即取消完成",
        data.get("rotation", {}).get("done_slots") == 1,
        str(data.get("rotation", {}).get("done_slots")),
    )

    status, data = call("GET", f"/api/state?date={WORKDAY}")
    check(
        "状态接口带回记录",
        data["rotation"]["lessons"][0]["slots"][0]["note"] == "看了 3 个视频",
        str(data["rotation"]["lessons"][0]["slots"][0]),
    )
    check(
        "工作日共 25 个时段",
        data["rotation"]["total_slots"] == 25,
        str(data["rotation"]["total_slots"]),
    )
    check(
        "时段时长按总时长推导",
        data["rotation"]["lesson_minutes"] == 100
        and data["rotation"]["slot_minutes"] == 20,
        f"{data['rotation']['lesson_minutes']}/{data['rotation']['slot_minutes']}",
    )

    # 7.6 周视图接口（固定锚点日，断言不随运行日漂移）
    status, data = call("GET", f"/api/week?start={WEEK_ANCHOR}")
    check("周接口返回 200", status == 200, str(status))
    check("起始日归一为周一", data.get("start") == "2026-10-12", str(data.get("start")))
    check("返回 7 天", len(data.get("days", [])) == 7, str(len(data.get("days", []))))
    check(
        "每节课都带 5 个时间段",
        all(len(lesson["slots"]) == 5 for lesson in data["days"][0]["lessons"]),
        "",
    )
    check(
        "趋势为近 14 天",
        len(data.get("trend", [])) == 14,
        str(len(data.get("trend", []))),
    )
    check(
        "热力为 12 周 84 格",
        len(data.get("heatmap", [])) == 84,
        str(len(data.get("heatmap", []))),
    )
    check(
        "科目分布已汇总",
        isinstance(data.get("subjects"), list) and len(data["subjects"]) >= 1,
        str(data.get("subjects")),
    )
    check(
        "周总时段数等于各天之和",
        data["totals"]["slots"] == sum(d["slots_total"] for d in data["days"]),
        str(data["totals"]),
    )

    # 8. 文本快照
    status, data = call(
        "POST",
        "/api/txt/save",
        {"kind": "progress", "name": "接口测试", "content": "hello"},
    )
    txt_id = data.get("id")
    check("保存快照返回 id", bool(txt_id), str(data))
    status, data = call("GET", "/api/txt/list")
    check("快照列表非空", bool(data.get("items")), str(data))
    status, data = call("GET", f"/api/txt/item?id={txt_id}")
    check("快照内容正确", data.get("item", {}).get("content") == "hello", str(data))
    status, data = call("DELETE", f"/api/txt?id={txt_id}")
    check("删除快照成功", status == 200, str(status))

    # 8.5 操作日志
    status, data = call("GET", "/api/logs?limit=50")
    check(
        "日志接口可用",
        status == 200 and isinstance(data.get("items"), list),
        str(status),
    )
    check(
        "关键操作已写入日志",
        any("已保存计划" in item["message"] for item in data.get("items", [])),
        str(data.get("items"))[:120],
    )

    # 8.6 备注行导入 + 文本格式
    note_text = (
        "一.工作\r\n1.AI全能开发-尚硅谷\r\n"
        "2>当前进度：200/600\r\n4>相差进度：0\r\n自定义备注XYZ\r\n"
    )
    status, data = call(
        "POST", "/api/progress/import", {"text": note_text, "apply": True}
    )
    check(
        "备注行被识别并接管",
        (data.get("notes") or {}).get("AI全能开发-尚硅谷") == "自定义备注XYZ",
        str(data.get("notes")),
    )
    built = data.get("state", {}).get("progress_text", "")
    check("生成的进度文本为 CRLF", "\r\n" in built, repr(built[:60]))
    check("生成的进度文本含字段前缀", "2>当前进度：" in built, repr(built[:120]))
    check("生成的进度文本保留备注行", "自定义备注XYZ" in built, repr(built))

    # 9. 备份导出与导入
    status, data = call(
        "POST", "/api/backup", {"backup": {"plan": plan}, "replace": False}
    )
    check("导入备份返回 200", status == 200, str(status))

    # 10. 账号体系：改密 / 注册 / 数据隔离 / 管理员权限
    status, data = call("GET", "/api/auth/status")
    check("状态接口返回账号信息", status == 200 and "authed" in data, str(data))
    check("已登录时带回用户名", bool(data.get("user")), str(data))

    status, data = call(
        "POST",
        "/api/auth/password",
        {"old": CURRENT_PASSWORD, "new": "test123456"},
    )
    check("修改密码成功", status == 200, str(data))
    status, data = call("GET", "/api/state")
    check("改密后新会话可用", status == 200, str(status))
    status, data = call(
        "POST",
        "/api/auth/login",
        {"username": CURRENT_USER, "password": "wrong-password"},
    )
    check("错误密码被拒 401", status == 401, str(status))
    status, data = call(
        "POST",
        "/api/auth/login",
        {"username": CURRENT_USER, "password": "test123456"},
    )
    check("新密码登录成功", status == 200, str(status))

    # 注册一个新账号（用独立会话，否则会把管理员登录态顶掉）
    # 生产默认关闭公开注册（STUDY_HUB_ALLOW_REGISTER=0），此时改走管理员建号路径，
    # 两条路径都要覆盖，避免"注册关了就跑不过"的假失败。
    peer = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
    status, data = call(
        "POST",
        "/api/auth/register",
        {"username": "peertest", "password": "peer123456"},
        opener=peer,
    )
    if status == 200:
        check(
            "注册普通用户成功",
            data.get("user", {}).get("role") == "user",
            str(data),
        )
    else:
        check("公开注册默认关闭 403", status == 403, str(status))
        status, data = call(
            "POST",
            "/api/admin/user",
            {"action": "create", "username": "peertest",
             "password": "peer123456", "role": "user"},
        )
        check("管理员可创建普通账号", status == 200, str(data)[:120])
        status, data = call(
            "POST",
            "/api/auth/login",
            {"username": "peertest", "password": "peer123456"},
            opener=peer,
        )
        check(
            "新账号可登录且角色为 user",
            status == 200 and data.get("user", {}).get("role") == "user",
            str(data),
        )
    status, data = call("GET", "/api/progress/text", opener=peer)
    check(
        "新账号进度文本独立（不含他人任务）",
        status == 200 and "AI全能开发-尚硅谷" not in data.get("text", ""),
        str(status),
    )
    status, data = call("GET", "/api/admin/users", opener=peer)
    check("普通用户访问管理接口被拒 403", status == 403, str(status))

    # 管理员接口
    status, data = call("GET", "/api/admin/users")
    check(
        "管理员可列账号",
        status == 200 and len(data.get("items", [])) >= 2,
        str(data)[:120],
    )
    status, data = call(
        "POST",
        "/api/admin/user",
        {"action": "create", "username": "createdbyadmin", "password": "adm123456"},
    )
    check("管理员可新建账号", status == 200, str(data)[:120])
    status, data = call("POST", "/api/admin/user", {"action": "delete", "id": 99999})
    check("删除不存在的账号被拒", status == 400, str(status))

    # 恢复：把密码改回去，并退出登录
    status, data = call(
        "POST",
        "/api/auth/password",
        {"old": "test123456", "new": CURRENT_PASSWORD or "test123456"},
    )
    check("密码已还原", status == 200, str(data))

    # 退出登录放到最后（之后所有接口都应 401）
    status, data = call("POST", "/api/auth/logout")
    check("退出登录成功", status == 200, str(status))
    status, data = call("GET", "/api/state")
    check("退出后访问业务接口被拒 401", status == 401, str(status))
    status, data = call(
        "POST",
        "/api/auth/login",
        {"username": CURRENT_USER, "password": CURRENT_PASSWORD},
    )
    check("重新登录成功", status == 200, str(status))

    # 11. 清空历史与日志
    status, data = call("DELETE", "/api/history")
    check("清空历史返回 200", status == 200, str(status))
    status, data = call("DELETE", "/api/logs")
    check("清空日志返回 200", status == 200, str(status))
    status, data = call("GET", "/api/logs")
    check("日志已清空", data.get("items") == [], str(data.get("items")))

    # 12. 未知接口
    status, data = call("GET", "/api/nope")
    check("未知接口返回 404", status == 404, str(status))

    total = len(PASSED) + len(FAILED)
    print(f"\n共 {total} 项断言，通过 {len(PASSED)}，失败 {len(FAILED)}\n")
    for name in PASSED:
        print(f"  PASS  {name}")
    for name in FAILED:
        print(f"  FAIL  {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
