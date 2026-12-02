"""
checkin_reminder.py
===================
每天在北京时间 23:30 左右运行一次，检查当天是否至少有一次成功的 GLaDOS 签到。
如果当天没有任何成功签到，则通过 WxPusher 推送提醒。

判断"当天签到成功"的标准：
    查询 GitHub Actions API，统计北京时间当天（00:00 ~ 24:00，对应 UTC 的前一天 16:00
    到当天 16:00）所有由 schedule 触发的 auto-check workflow run；只要其中存在
    conclusion == "success" 的 run，就认为当天至少签到成功了一次。

Secrets 配置（通过 workflow 中的环境变量传入）：
    GITHUB_REPO        - 形如 owner/repo；GitHub Actions 运行时自动注入
    GITHUB_TOKEN       - 具备 actions:read 权限；运行时自动注入 GITHUB_TOKEN
    WX_PUSHER_APP_TOKEN - WxPusher 应用的 AppToken（必填）
    WX_PUSHER_UIDS      - 可选，用 "&" 分隔的 UID 列表
    WX_PUSHER_TOPIC_IDS - 可选，用 "&" 分隔的 topicId 列表
"""

import os
import sys
import json
import base64
import datetime
import urllib.request
import urllib.error
from typing import List, Optional, Tuple

from logging_config import init_logger

# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
logger = init_logger()


class Emoji:
    START = "🚀"
    END = "🏁"
    OK = "✅"
    WARN = "⚠️"
    ERR = "🔴"
    INFO = "ℹ️"


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
class Config:
    BEIJING_OFFSET = datetime.timezone(datetime.timedelta(hours=8))
    UTC = datetime.timezone.utc

    ENV_REPO = "GITHUB_REPOSITORY"
    ENV_TOKEN = "GITHUB_TOKEN"
    ENV_WX_APP_TOKEN = "WX_PUSHER_APP_TOKEN"
    ENV_WX_UIDS = "WX_PUSHER_UIDS"
    ENV_WX_TOPIC_IDS = "WX_PUSHER_TOPIC_IDS"

    # 要监控的 workflow 文件名
    WORKFLOW_FILENAME = "gladosCheck.yml"
    # 要监控的 workflow 的名字（GitHub API 里 workflow.name）
    WORKFLOW_NAME = "auto check"

    def __init__(self):
        self.repo: str = ""
        self.token: str = ""
        self.wx_app_token: str = ""
        self.wx_uids: List[str] = []
        self.wx_topic_ids: List[str] = []
        self._load()

    def _split_env(self, raw: Optional[str]) -> List[str]:
        if not raw:
            return []
        return [x.strip() for x in raw.split("&") if x.strip()]

    def _load(self) -> None:
        self.repo = os.environ.get(self.ENV_REPO, "").strip()
        self.token = os.environ.get(self.ENV_TOKEN, "").strip()
        self.wx_app_token = os.environ.get(self.ENV_WX_APP_TOKEN, "").strip()
        self.wx_uids = self._split_env(os.environ.get(self.ENV_WX_UIDS))
        self.wx_topic_ids = self._split_env(os.environ.get(self.ENV_WX_TOPIC_IDS))

        logger.info(f"{Emoji.INFO} repo: {self.repo or '(未设置)'}")
        logger.info(f"{Emoji.INFO} token: {'已设置' if self.token else '未设置'}")
        logger.info(f"{Emoji.INFO} WX_PUSHER_APP_TOKEN: {'已设置' if self.wx_app_token else '未设置'}")
        logger.info(f"{Emoji.INFO} WX_PUSHER_UIDS: {len(self.wx_uids)} 个")
        logger.info(f"{Emoji.INFO} WX_PUSHER_TOPIC_IDS: {len(self.wx_topic_ids)} 个")

    def validate(self) -> Optional[str]:
        """返回第一个错误信息，全部 OK 时返回 None"""
        if not self.repo:
            return "缺少环境变量 GITHUB_REPOSITORY"
        if not self.token:
            return "缺少环境变量 GITHUB_TOKEN"
        if not self.wx_app_token:
            return "缺少 WX_PUSHER_APP_TOKEN，无法发送提醒"
        if not self.wx_uids and not self.wx_topic_ids:
            return "至少需要配置 WX_PUSHER_UIDS 或 WX_PUSHER_TOPIC_IDS 中的一个"
        return None


# ---------------------------------------------------------------------------
# 时间工具
# ---------------------------------------------------------------------------
def beijing_today_range() -> Tuple[datetime.datetime, datetime.datetime]:
    """
    返回北京时间今天的 [start, end)，转成 UTC datetime。
    例如北京时间 2026-12-02 的监控区间：
        2026-12-01 16:00 UTC ~ 2026-12-02 16:00 UTC
    """
    bj_now = datetime.datetime.now(Config.BEIJING_OFFSET)
    bj_start = bj_now.replace(hour=0, minute=0, second=0, microsecond=0)
    bj_end = bj_start + datetime.timedelta(days=1)
    return bj_start.astimezone(Config.UTC), bj_end.astimezone(Config.UTC)


def gh_date_str(dt: datetime.datetime) -> str:
    """ISO 8601 字符串，符合 GitHub Actions API created 参数的格式"""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# GitHub API
# ---------------------------------------------------------------------------
class GitHubClient:
    API_BASE = "https://api.github.com"

    def __init__(self, repo: str, token: str):
        self.repo = repo
        self.token = token

    def _request(self, path: str) -> dict:
        url = f"{self.API_BASE}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "glados-checkin-reminder",
        }
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GitHub API {path} HTTP {e.code}: {detail}") from e

    def get_workflow_id(self) -> Optional[int]:
        """找到目标 workflow 的 ID"""
        data = self._request(f"/repos/{self.repo}/actions/workflows")
        for wf in data.get("workflows", []):
            if wf.get("path", "").endswith(Config.WORKFLOW_FILENAME) or \
               wf.get("name") == Config.WORKFLOW_NAME:
                return wf["id"]
        return None

    def list_scheduled_runs(self, created_start: datetime.datetime,
                            created_end: datetime.datetime) -> List[dict]:
        """
        返回给定时间窗内所有由 schedule 触发的 workflow run（包含未完结的）。
        时间窗使用 GitHub created 参数：YYYY-MM-DDTHH:MM:SSZ..YYYY-MM-DDTHH:MM:SSZ
        """
        workflow_id = self.get_workflow_id()
        if workflow_id is None:
            logger.warning(f"{Emoji.WARN} 未找到 workflow '{Config.WORKFLOW_FILENAME}'")
            return []

        # 使用 created 时间窗 + event=schedule 过滤
        url = (
            f"/repos/{self.repo}/actions/workflows/{workflow_id}/runs"
            f"?event=schedule&created={gh_date_str(created_start)}..{gh_date_str(created_end)}"
            f"&per_page=100"
        )
        data = self._request(url)
        return data.get("workflow_runs", [])


# ---------------------------------------------------------------------------
# 签到状态判断
# ---------------------------------------------------------------------------
def evaluate_today_checkin(runs: List[dict]) -> Tuple[bool, List[dict]]:
    """
    检查今天的 schedule run 中是否存在至少一次 success。

    返回: (已签到, run 摘要列表)
        - 已签到  True  : 存在 conclusion == "success" 的 run
        - 已签到  False : 所有 run 均失败，或根本没有 run（漏调度）
    """
    summary = []
    any_success = False
    for run in runs:
        item = {
            "id": run.get("id"),
            "created_at": run.get("created_at"),
            "status": run.get("status"),
            "conclusion": run.get("conclusion"),
            "url": run.get("html_url"),
        }
        summary.append(item)
        if run.get("conclusion") == "success":
            any_success = True
    return any_success, summary


# ---------------------------------------------------------------------------
# WxPusher
# ---------------------------------------------------------------------------
class WxPusherClient:
    SEND_URL = "https://wxpusher.zjiecode.com/api/send/message"

    def __init__(self, app_token: str, uids: List[str], topic_ids: List[str]):
        self.app_token = app_token
        self.uids = uids
        self.topic_ids = topic_ids

    def send(self, title: str, content: str) -> Tuple[bool, str]:
        payload = {
            "appToken": self.app_token,
            "content": content,
            "contentType": 1,  # 1=文字
            "title": title,
        }
        if self.uids:
            payload["uids"] = self.uids
        if self.topic_ids:
            payload["topicIds"] = [int(x) for x in self.topic_ids if x.isdigit()]

        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "glados-checkin-reminder",
        }
        req = urllib.request.Request(self.SEND_URL, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                data = json.loads(raw)
        except urllib.error.URLError as e:
            return False, f"网络错误: {e}"

        code = data.get("code")
        msg = data.get("msg", "")
        if code == 1000:
            return True, "ok"
        return False, f"code={code}, msg={msg}"


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    logger.info(f"{Emoji.START} ===== GLaDOS 每日签到提醒 =====\n")

    cfg = Config()
    err = cfg.validate()
    if err:
        logger.error(f"{Emoji.ERR} 配置错误: {err}")
        return 2

    start_utc, end_utc = beijing_today_range()
    bj_today = start_utc.astimezone(Config.BEIJING_OFFSET)
    logger.info(
        f"{Emoji.INFO} 监控区间: 北京时间 {bj_today.strftime('%Y-%m-%d')}"
        f" (UTC {start_utc.isoformat()} ~ {end_utc.isoformat()})"
    )

    # 1. 拉今天的 schedule runs
    gh = GitHubClient(cfg.repo, cfg.token)
    try:
        runs = gh.list_scheduled_runs(start_utc, end_utc)
    except Exception as e:
        logger.error(f"{Emoji.ERR} 拉取 workflow runs 失败: {e}")
        return 3

    logger.info(f"{Emoji.INFO} 找到 {len(runs)} 个 schedule run")
    for r in runs:
        bj = datetime.datetime.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ") \
            .replace(tzinfo=Config.UTC).astimezone(Config.BEIJING_OFFSET)
        logger.info(
            f"  - {bj.strftime('%H:%M')} {r['conclusion'] or r['status']:8s}  "
            f"id={r['id']}  url={r['html_url']}"
        )

    # 2. 判断是否已签到
    checked_in, summary = evaluate_today_checkin(runs)

    if checked_in:
        logger.info(f"\n{Emoji.OK} 今天已有成功签到，无需提醒。")
        return 0

    # 3. 需要提醒
    title = f"⚠️ GLaDOS 今天还没签到 ({bj_today.strftime('%Y-%m-%d')})"
    if not summary:
        detail = "今天没有任何 schedule run（GitHub 可能漏调度了），快去手动点一下 workflow_dispatch。"
    else:
        failed = [r for r in summary if r.get("conclusion") != "success"]
        detail = (
            f"今天共有 {len(summary)} 个 schedule run，全部未达 success：\n"
            + "\n".join(
                f"  - id={r['id']}  status={r['status']}  conclusion={r['conclusion']}"
                for r in failed
            )
            + "\n\n请手动跑一下 workflow_dispatch，或稍后等下一个定时触发。"
        )

    logger.warning(f"\n{Emoji.WARN} 触发提醒:\n{detail}")

    wx = WxPusherClient(cfg.wx_app_token, cfg.wx_uids, cfg.wx_topic_ids)
    ok, msg = wx.send(title, detail)
    if ok:
        logger.info(f"{Emoji.OK} WxPusher 推送成功 ({msg})")
        return 0
    else:
        logger.error(f"{Emoji.ERR} WxPusher 推送失败: {msg}")
        return 4


if __name__ == "__main__":
    sys.exit(main())
