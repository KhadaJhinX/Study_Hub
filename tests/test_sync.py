"""本地 ↔ 云端同步的端到端测试。

脚本会自行拉起**两个独立实例**（不同端口、不同数据库），模拟"本地一份 + 云端一份"，
然后互相推拉整份数据并校验结果。

运行::

    python tests/test_sync.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLOUD_PORT = 18765
LOCAL_PORT = 18766
CLOUD_USER = "clouduser"
CLOUD_PWD = "cloud-pwd-1234"
# 时段记录固定写在可控的工作日，并显式带 date 读取状态：
# 默认周末只排 2 节课（lesson 0/1），若用"今天"且当天是周末，
# 写 lesson 2 会越界、用例在周末必崩。固定日期让回归与星期无关。
WORKDAY = "2026-10-13"  # 周二：5 节课 / 25 时段，lesson 2 slot 4 必然存在

# 本机环境变量里带 HTTP 代理，打 127.0.0.1 会被拦；子进程也必须清掉，
# 否则本地实例发起同步时会走代理。
PROXY_KEYS = (
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
)

# --------------------------------------------------------------------------- #
# 测试专用启动垫片
# --------------------------------------------------------------------------- #
# 安全整改后 `_validate_sync_url()` 会拒绝 loopback/内网地址（防 SSRF），
# 而本用例必须在 127.0.0.1 上拉起两个实例互相同步。生产代码不做任何放宽，
# 只在**测试子进程**里用这个垫片：先走原校验，仅在"解析结果全是回环地址"
# 时放行；file:// 、私网、保留地址仍然照旧被拒。
LAUNCHER_SRC = r'''
"""测试用启动器：仅放宽回环地址，随后按原样运行 run.py。"""
import ipaddress
import os
import runpy
import socket
import sys
from urllib.parse import urlparse

ROOT = os.environ["STUDY_HUB_TEST_ROOT"]
sys.path.insert(0, ROOT)

from app import webapp  # noqa: E402

_original_validate = webapp._validate_sync_url


def validate_for_test(base):
    try:
        return _original_validate(base)
    except ValueError:
        raw = str(base or "").strip()
        parsed = urlparse(raw)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise
        infos = socket.getaddrinfo(
            parsed.hostname, parsed.port or 80, type=socket.SOCK_STREAM
        )
        for info in infos:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
            if not ip.is_loopback:
                raise
        return raw.rstrip("/")


webapp._validate_sync_url = validate_for_test
print("[test] sync URL guard relaxed for loopback (test process only)", flush=True)
runpy.run_path(os.path.join(ROOT, "run.py"), run_name="__main__")
'''


def write_launcher(workdir: str) -> str:
    path = os.path.join(workdir, "sync_test_launcher.py")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(LAUNCHER_SRC)
    return path


def clean_env() -> dict:
    env = dict(os.environ)
    for key in PROXY_KEYS:
        env.pop(key, None)
    return env


for _key in PROXY_KEYS:
    os.environ.pop(_key, None)

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASSED if condition else FAILED).append(
        name if condition else f"{name} → {detail}"
    )


OPENERS: dict = {}


def opener_for(base: str):
    """每个实例一个会话，登录态互不影响。"""
    if base not in OPENERS:
        OPENERS[base] = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(CookieJar())
        )
    return OPENERS[base]


def call(base: str, method: str, path: str, body=None, opener=None):
    """带会话的调用，返回 (status, json)；opener 可指定独立会话。"""
    path = urllib.parse.quote(path, safe="/?=&%")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method)
    if data:
        request.add_header("Content-Type", "application/json")
    try:
        with (opener or opener_for(base)).open(request, timeout=20) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"raw": raw[:200]}


def start_server(
    port: int, db_path: str, log_path: str, launcher: str
) -> subprocess.Popen:
    env = clean_env()
    env.update(
        {
            "STUDY_HUB_HOST": "127.0.0.1",
            "STUDY_HUB_PORT": str(port),
            "STUDY_HUB_DB": db_path,
            "STUDY_HUB_ALLOW_REGISTER": "1",
            "STUDY_HUB_TEST_ROOT": str(ROOT),
            "PYTHONUNBUFFERED": "1",
        }
    )
    handle = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 - 子进程存活期持有
    proc = subprocess.Popen(
        [sys.executable, launcher],
        cwd=str(ROOT),
        env=env,
        stdout=handle,
        stderr=subprocess.STDOUT,
        text=True,
    )
    for _ in range(80):
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/health", timeout=1
            ) as response:
                if response.status == 200:
                    return proc
        except Exception:  # noqa: BLE001 - 启动期探测，失败就重试
            time.sleep(0.25)
    proc.terminate()
    raise RuntimeError(f"实例 {port} 启动超时，日志见 {log_path}")


def state_of(base: str, day: str | None = None) -> dict:
    path = "/api/state" + (f"?date={day}" if day else "")
    _status, data = call(base, "GET", path)
    return data


def authed_state(
    base: str, username: str, password: str, day: str | None = None
) -> dict:
    """先登录再读状态，用于对端已启用口令的情况。"""
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar())
    )
    payload = json.dumps({"username": username, "password": password}).encode("utf-8")
    request = urllib.request.Request(
        base + "/api/auth/login", data=payload, method="POST"
    )
    request.add_header("Content-Type", "application/json")
    state_path = base + "/api/state" + (f"?date={day}" if day else "")
    try:
        opener.open(request, timeout=20).read()
        with opener.open(state_path, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError):
        return {}


def tasks_from(state: dict) -> dict:
    return {
        item["name"]: (item["current"], item["note"])
        for item in state.get("overview", {}).get("tasks", [])
    }


def tasks_of(base: str) -> dict:
    return tasks_from(state_of(base))


def main() -> int:
    cloud_base = f"http://127.0.0.1:{CLOUD_PORT}"
    local_base = f"http://127.0.0.1:{LOCAL_PORT}"
    workdir = tempfile.mkdtemp(prefix="study_hub_sync_")
    launcher = write_launcher(workdir)
    cloud_proc = local_proc = None
    try:
        cloud_proc = start_server(
            CLOUD_PORT,
            str(Path(workdir) / "cloud.db"),
            str(Path(workdir) / "cloud.log"),
            launcher,
        )
        local_proc = start_server(
            LOCAL_PORT,
            str(Path(workdir) / "local.db"),
            str(Path(workdir) / "local.log"),
            launcher,
        )
        check("两个独立实例均已启动", True)

        # 云端先写入一份带备注的真实数据，并启用口令
        cloud_text = (
            "一.工作\r\n1.AI全能开发-尚硅谷\r\n2>当前进度：123/541\r\n"
            "4>相差进度：0\r\n课程+实操+笔记+练习\r\n\r\n"
            "二.阅读\r\n1.《洗脑心理学》-凯瑟琳·泰勒\r\n2>当前进度：55/253\r\n"
            "4>相差进度：0\r\n书籍"
        )
        # 账号要先建好 —— 云端所有业务接口都需要登录
        # 注意：云端是全新库，站点未初始化，必须走 /api/auth/setup（首个用户=管理员）；
        # /api/auth/register 会被「站点尚未初始化」守卫拒绝（403，见 app/webapp.py:846-852）。
        status, _ = call(
            cloud_base,
            "POST",
            "/api/auth/setup",
            {"username": CLOUD_USER, "password": CLOUD_PWD},
        )
        check("云端建立账号", status == 200, str(status))
        # 新用户默认无任务，先配置一份带任务的计划，再导入进度
        status, _ = call(
            cloud_base,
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
        check("云端配置任务", status == 200, str(status))
        status, _ = call(
            local_base,
            "POST",
            "/api/auth/setup",
            {"username": "localuser", "password": "local-pwd-1234"},
        )
        check("本地建立账号", status == 200, str(status))

        status, _ = call(
            cloud_base, "POST", "/api/progress/import", {"text": cloud_text}
        )
        check("云端导入初始数据", status == 200, str(status))
        status, _ = call(
            cloud_base,
            "POST",
            "/api/rotation/log",
            {"date": WORKDAY, "lesson": 0, "slot": 0, "note": "云端记录的时段"},
        )
        check("云端写入时间段记录", status == 200, str(status))
        check("本地登录后可读状态", call(local_base, "GET", "/api/state")[0] == 200)
        # 用一个全新会话验证「未登录会被拒」
        stranger = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(CookieJar())
        )
        check(
            "未登录访问云端被拒 401",
            call(cloud_base, "GET", "/api/state", opener=stranger)[0] == 401,
        )

        # 拉取：云端 → 本地
        status, data = call(
            local_base,
            "POST",
            "/api/sync",
            {
                "direction": "pull",
                "base_url": cloud_base,
                "username": CLOUD_USER,
                "password": CLOUD_PWD,
            },
        )
        check("从云端拉取成功", status == 200, str(data)[:160])
        local_tasks = tasks_of(local_base)
        check(
            "拉取后本地进度与云端一致",
            local_tasks.get("AI全能开发-尚硅谷", (None,))[0] == 123
            and local_tasks.get("《洗脑心理学》-凯瑟琳·泰勒", (None,))[0] == 55,
            str(local_tasks),
        )
        check(
            "拉取后备注一并同步",
            local_tasks.get("AI全能开发-尚硅谷", (None, ""))[1]
            == "课程+实操+笔记+练习",
            str(local_tasks),
        )
        local_rot = state_of(local_base, WORKDAY)["rotation"]
        check(
            "拉取后时间段记录一并同步",
            local_rot["lessons"][0]["slots"][0]["note"] == "云端记录的时段"
            and local_rot["done_slots"] == 1,
            str(local_rot["lessons"][0]["slots"][0]),
        )

        # 本地改动后推送回云端
        status, _ = call(
            local_base,
            "POST",
            "/api/progress",
            {"items": {"AI全能开发-尚硅谷": 200}},
        )
        check("本地修改进度", status == 200, str(status))
        call(
            local_base,
            "POST",
            "/api/rotation/log",
            {"date": WORKDAY, "lesson": 2, "slot": 4, "note": "本地补记的时段"},
        )
        status, data = call(local_base, "POST", "/api/sync", {"direction": "push"})
        check("推送到云端成功（复用已保存配置）", status == 200, str(data)[:160])
        cloud_state = authed_state(cloud_base, CLOUD_USER, CLOUD_PWD, WORKDAY)
        cloud_tasks = tasks_from(cloud_state)
        check(
            "推送后云端进度被更新",
            cloud_tasks.get("AI全能开发-尚硅谷", (None,))[0] == 200,
            str(cloud_tasks),
        )
        cloud_rot = cloud_state.get("rotation", {})
        check(
            "推送后云端含本地补记的时段",
            cloud_rot.get("lessons", [{}, {}, {"slots": []}])[2]["slots"][4]["note"]
            == "本地补记的时段",
            str(cloud_rot.get("done_slots")),
        )
        check(
            "推送后云端时段完成数正确",
            cloud_rot.get("done_slots") == 2,
            str(cloud_rot.get("done_slots")),
        )
        check(
            "推送后云端备注保持完整",
            cloud_tasks.get("《洗脑心理学》-凯瑟琳·泰勒", (None, ""))[1] == "书籍",
            str(cloud_tasks),
        )

        # 同步状态探针
        status, data = call(local_base, "GET", "/api/sync")
        check("同步状态可探测云端", data.get("cloud_ok") is True, str(data)[:200])
        check(
            "能看到云端最后更新时间",
            bool(data.get("cloud_updated_at")),
            str(data.get("cloud_updated_at")),
        )
        check(
            "本地最后更新时间已记录",
            bool(data.get("local_updated_at")),
            str(data.get("local_updated_at")),
        )

        # 错误口令应当失败且有明确提示
        status, data = call(
            local_base,
            "POST",
            "/api/sync",
            {
                "direction": "pull",
                "base_url": cloud_base,
                "username": CLOUD_USER,
                "password": "wrong-pwd",
            },
        )
        check("错误口令同步被拒", status == 502, str(status))
        check(
            "错误提示可读",
            "口令" in str(data.get("error", "")) or "401" in str(data.get("error", "")),
            str(data.get("error"))[:160],
        )

        # 数据未被错误同步破坏
        check(
            "失败后本地数据保持原样",
            tasks_of(local_base).get("AI全能开发-尚硅谷", (None,))[0] == 200,
            str(tasks_of(local_base)),
        )
    finally:
        for proc in (local_proc, cloud_proc):
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        shutil.rmtree(workdir, ignore_errors=True)

    total = len(PASSED) + len(FAILED)
    print(f"\n共 {total} 项断言，通过 {len(PASSED)}，失败 {len(FAILED)}\n")
    for name in PASSED:
        print(f"  PASS  {name}")
    for name in FAILED:
        print(f"  FAIL  {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
