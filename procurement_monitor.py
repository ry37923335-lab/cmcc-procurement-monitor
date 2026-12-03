"""中国移动采购公告监控 -> 企业微信机器人推送。

监控 b2b.10086.cn（中国移动采购与招标网），筛选中移互联网
微信立减金 / 支付宝红包相关公告，每小时检查一次，只推送增量。

首次运行会把当前时间写为基准时间，历史公告不推送。
之后每次运行只推送发布时间晚于基准时间的公告。

用法：
    python procurement_monitor.py              # 正常检查（仅工作时间）
    python procurement_monitor.py --ci         # 云端模式：跳过工作时间判断（cron 已控制）
    python procurement_monitor.py --no-push    # 只在对话窗口汇报，不推微信（本地备用）
    python procurement_monitor.py --test       # 测试模式：推送已有公告（不更新基准）
    python procurement_monitor.py --reset      # 重置基准时间为当前时间

webhook 来源：环境变量 WECOM_WEBHOOK（云端 Secrets）或同目录 webhook.txt（本地）。
仓库公开，切勿把 webhook 明文写进任何提交的文件。
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

# ===== 配置 =====
API_URL = "https://b2b.10086.cn/api-b2b/api-sync-es/white_list_api/b2b/publish/luceneSearchList"
KEYWORDS = ["微信立减金", "支付宝红包", "立减金", "红包"]  # 命中任一即可
MUST_CONTAIN = ["中移互联网"]  # 必须命中（标题中包含）
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor_state.json")
HEADERS = {
    "Content-Type": "application/json;charset=utf-8",
    "Referer": "https://b2b.10086.cn/",
    "Origin": "https://b2b.10086.cn",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def now_str():
    # 统一用北京时间（UTC+8），GitHub Actions 服务器是 UTC，避免时区错乱
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def in_work_hours():
    """判断当前北京时间是否为工作日 9:00-17:30。"""
    now = datetime.now(timezone(timedelta(hours=8)))
    if now.weekday() >= 5:  # 5=周六, 6=周日
        return False
    return (now.hour, now.minute) >= (9, 0) and (now.hour, now.minute) <= (17, 30)


def search(keyword, page_size=50):
    """调用搜索接口，返回公告列表。"""
    payload = json.dumps(
        {"pageNum": 1, "pageSize": page_size, "name": keyword},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(API_URL, data=payload, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 0:
        raise RuntimeError(f"搜索接口返回错误: {data.get('msg')} (code={data.get('code')})")
    return data.get("data", {}).get("content", [])


def detail_url(item):
    return (
        "https://b2b.10086.cn/#/noticeDetail"
        f"?publishId={item.get('id', '')}"
        f"&publishUuid={item.get('uuid', '')}"
        f"&publishType={item.get('publishType', '')}"
        f"&publishOneType={item.get('publishOneType', '')}"
    )


def matches(item):
    title = item.get("name", "")
    if not any(k in title for k in MUST_CONTAIN):
        return False
    return any(k in title for k in KEYWORDS)


def get_webhook():
    """优先读环境变量 WECOM_WEBHOOK（云端用），其次读本地 webhook.txt（本地用）。"""
    key = os.environ.get("WECOM_WEBHOOK", "").strip()
    if key:
        return key
    local_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webhook.txt")
    if os.path.exists(local_file):
        with open(local_file, "r", encoding="utf-8") as f:
            value = f.read().strip()
            if value:
                return value
    raise RuntimeError("未找到企业微信 webhook：请设置环境变量 WECOM_WEBHOOK 或创建 webhook.txt")


def send_wecom(text):
    payload = json.dumps(
        {"msgtype": "text", "text": {"content": text}},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        get_webhook(),
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if result.get("errcode") != 0:
        raise RuntimeError(f"企微推送失败: {result}")
    return True


def messages_for(items):
    """把公告列表组织成推送文本。每条公告单独一段，合并成一条消息。"""
    lines = ["【采购公告提醒】中移互联网 微信立减金/支付宝红包", ""]
    for item in items:
        lines.append(f"标题：{item.get('name', '')}")
        lines.append(f"时间：{item.get('publishDate', '')}")
        lines.append(f"类型：{item.get('publishOneType_dictText', '')}")
        lines.append(f"链接：{detail_url(item)}")
        lines.append("")
    lines.append("———")
    lines.append("已抓到目标公告。如需终止监控，请到 WorkBuddy 对话窗口告诉我。")
    return "\n".join(lines).rstrip()


def report_only(items):
    """没有命中时的汇报文本（只发对话窗口，不推微信）。"""
    if not items:
        return "本次检查完成，没有新公告。"
    lines = [f"本次检查完成，命中 {len(items)} 条新公告，已推送微信："]
    for item in items:
        lines.append(f"- {item.get('publishDate', '')} {item.get('name', '')}")
    return "\n".join(lines)


def main():
    args = sys.argv[1:]
    state = load_state()

    ci_mode = "--ci" in args
    no_push = "--no-push" in args

    # 本地非测试模式下，只在工作时间运行；云端 cron 已控制时间，跳过判断
    if not ci_mode and "--test" not in args and "--reset" not in args and not in_work_hours():
        print("当前不在工作日 9:00-17:30，跳过。")
        return

    if "--reset" in args:
        state["baseline"] = now_str()
        state["seen"] = []
        save_state(state)
        print(f"基准时间已重置为 {state['baseline']}")
        return

    baseline = state.get("baseline")
    if not baseline:
        baseline = now_str()
        state["baseline"] = baseline
        save_state(state)
        print(f"首次运行，基准时间设为 {baseline}，历史公告不推送。")

    seen = set(state.get("seen", []))

    # 搜多个关键词，去重
    found = {}
    for kw in KEYWORDS:
        try:
            for item in search(kw):
                if matches(item):
                    found[item["id"]] = item
        except Exception as e:
            print(f"搜索关键词 '{kw}' 失败: {e}")

    print(f"共找到 {len(found)} 条相关公告，基准时间 {baseline}")

    # 增量过滤：发布时间 > 基准时间，且未在 seen 中
    new_items = []
    for item in found.values():
        pub = item.get("publishDate", "")
        if pub <= baseline:
            continue
        if item["id"] in seen:
            continue
        new_items.append(item)

    if not new_items:
        print(report_only([]))
        return

    new_items.sort(key=lambda x: x.get("publishDate", ""), reverse=True)
    text = messages_for(new_items)

    if "--test" in args:
        print("测试模式，不更新 state。")
    else:
        if not no_push:
            send_wecom(text)
        for item in new_items:
            seen.add(item["id"])
        state["seen"] = list(seen)
        save_state(state)

    print(report_only(new_items))
    print("推送内容：")
    print(text)


if __name__ == "__main__":
    main()
