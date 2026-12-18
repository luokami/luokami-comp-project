"""DeepSeek 视觉模型客户端：街景 vs 房源照片 外观对比。

OpenAI 兼容 chat 接口，多图输入，要求返回 JSON：
{conclusion: pass|reject|suspect, confidence: 0-1, reason: str, key_differences: [str]}
"""
import base64
import json
import os
import re
import threading
import time
from pathlib import Path

import httpx

from . import config, proxy_runtime

# 全局并发闸门：同一时刻最多几个 AI 请求在飞。
# 默认 4 = 当前 4 个工人各一路（预筛/外观对比），不改变现有速度；
# 作用是把上限钉死——将来若把外观对比挪出工人线程（并发会变 8 路），
# DeepSeek 按账号限流就会连环 429（每次退避 3-20s，比排队还慢）。
# 需要调高/调低：环境变量 DEEPSEEK_CONCURRENCY。
_AI_SEM = threading.Semaphore(max(1, int(os.getenv("DEEPSEEK_CONCURRENCY", "4"))))

_PROMPT = """你是商业地产核查专家。前面几张图是【同一地址】的 Google 街景（多个不同朝向视角，
可能有树木遮挡、只拍到局部墙面、或拍摄年代不同），之后几张是房源详情页（LoopNet/Crexi）的建筑照片。
请判断街景中是否出现房源照片里的同一栋建筑。
街景从地址方向开始顺时针拍摄，第一张是预计的目标方向，其他方向可能包含路面、对街楼房和相邻建筑。只比较可能属于目标的建筑，
不得因其他朝向出现不同建筑而拒绝。best_view 填最清楚展示目标外立面的街景编号（从1开始），
优先能看到门头、窗户和建筑主体的正面图。只有道路、室内、模糊或目标不明时填0并判 suspect。

严格按以下步骤执行：

第一步·分别描述：简要描述每张街景可见内容（建筑结构/材质/遮挡），以及房源照片主建筑特征。
房源照片可能是室内、门厅、侧面、背面、局部或被树木/车辆遮挡；街景通常是建筑外部。
不得因为一张是室内、一张是室外就直接判为不同建筑。

第二步·特征矩阵：逐项对比"可见"特征——楼体结构与轮廓、层数、外墙材质与颜色、
屋顶形状、入口/台阶/栏杆、门窗布局、柱网/幕墙分格、建筑转角、相邻建筑与道路关系。
优先比较建筑轮廓、体量、层数、物理框架和设计语言；室内照片则参考其门厅、玻璃幕墙、柱网、
入口标识与外部建筑是否能形成合理对应。只对比双方都可见的特征，被遮挡的特征标注"不可见"。

第三步·分级裁决（严格执行）：
- 强一致：≥2 个核心特征（结构/层数/材质/屋顶）明确吻合 → pass
- 中度一致：可见局部特征吻合（如被树遮挡但砖墙材质、台阶、栏杆、门窗细节吻合）
  且【无任何矛盾特征】→ pass，并在 reason 说明遮挡情况
- 明确矛盾：出现无法解释的矛盾（结构不同/层数不同/材质明显不同/完全是另一栋建筑）→ reject
- 街景完全无有效内容（全遮挡/室内/空地，没有任何可比对建筑）→ suspect

关键原则：
1. 宁可放行中度一致，不可因局部遮挡错杀正确地址——只有"明确矛盾"才允许 reject。
2. 拍摄时间差（树木生长、招牌更换、外墙翻新、车辆变化）属正常差异，不构成矛盾。
3. 街景与照片取景角度不同很正常，重点看建筑本体特征而非构图。

只输出 JSON（不要多余文本）：
{"conclusion": "pass|reject|suspect",
 "best_view": 1,
 "confidence": 0.0到1.0,
 "reason": "一句话中文结论",
 "matched_features": ["吻合的特征1", "吻合的特征2"],
 "key_differences": ["差异或存疑点"]}"""


_MAGIC = ((b"\xff\xd8\xff", "image/jpeg"),
          (b"\x89PNG\r\n\x1a\n", "image/png"),
          (b"GIF87a", "image/gif"),
          (b"GIF89a", "image/gif"))


def image_mime(data: bytes) -> str:
    """按文件魔数判断真实格式（扩展名完全不可信：站点 CDN 会把 webp/svg
    的字节存成 xxx.jpg）。返回 mime；不是位图（SVG/HTML 错误页等）返回空串。"""
    for magic, mime in _MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    return ""


def _data_url(path: str) -> str:
    """转 data URL。以前直接拿扩展名当 mime，站点把 webp/svg 存成 .jpg 时
    会发出 data:image/jpeg,<webp 字节>，DeepSeek 直接 400
    "You have uploaded an unsupported image"（实测 r177_photo1 是 SVG）。"""
    b = Path(path).read_bytes()
    mime = image_mime(b)
    if mime == "image/avif":        # API 只收 webp/png/jpeg/gif，AVIF 转 PNG
        try:
            from io import BytesIO

            from PIL import Image
            out = BytesIO()
            Image.open(BytesIO(b)).convert("RGB").save(out, "PNG")
            b, mime = out.getvalue(), "image/png"
        except Exception:
            mime = ""
    if not mime:
        raise ValueError(f"不是模型可用的图片格式（疑似 SVG/HTML 占位图）：{Path(path).name}")
    return f"data:{mime};base64,{base64.b64encode(b).decode()}"


def _extract_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"模型未返回 JSON: {text[:200]}")
    return json.loads(m.group(0))


_OFFICE_PROMPT = """你是美国商业地产审核专家。以下是一组 LoopNet 待租房源照片。
请判断该房源是否属于【可注册办公地址的商业/产业物业】。

判断标准（逐条核对）：
【接受，判 office】—— 以下全部算合格：
- 写字楼/办公楼：玻璃幕墙、大堂、办公室内景（工位/会议室/隔间）
- **工业厂房/仓库/配送中心：卷帘门、装卸码头、高棚顶、钢结构——同样接受**
- 灵活空间（Flex）：办公+仓储混合、研发/车间+办公
- 零售/临街商铺/商务园区/医疗诊所等商业物业
- 带商业招牌、Suite 指示牌、楼层导视的建筑

【不接受，判 not_office】—— 仅限以下：
- 住宅：独栋民宅、公寓、卧室/厨房/客厅等家居内景
- 空地/停车场主体/无明显建筑物
- 在建工地（只有施工没有建筑）

照片模糊、仅局部特写、无法确认 → uncertain。
只输出 JSON（不要多余文本）：
{"conclusion": "office|not_office|uncertain",
 "confidence": 0.0到1.0,
 "reason": "一句话中文结论",
 "which_photos_office": [1, 2]}"""


def check_office_photos(image_paths: list) -> dict:
    """LoopNet 房源照片办公适用性预筛（SOP：明显非办公房源直接不用）。"""
    if not config.DEEPSEEK_API_KEY:
        raise RuntimeError("未配置 DEEPSEEK_API_KEY，无法进行办公房源预筛")
    content = [{"type": "text", "text": _OFFICE_PROMPT}]
    n = 0
    for p in image_paths:
        try:                     # 单张脏图（SVG/占位）不该拖垮整次调用
            url = _data_url(p)
        except Exception:
            continue
        n += 1
        content.append({"type": "text", "text": f"（第 {n} 张照片）"})
        content.append({"type": "image_url", "image_url": {"url": url}})
    if n == 0:
        raise ValueError("没有可用于预筛的有效房源照片")
    text = _chat_content(content, 1500)
    if not text.strip():
        raise ValueError("模型返回空内容（推理 token 耗尽限额，已重试仍失败）")
    result = _extract_json(text)
    result.setdefault("conclusion", "uncertain")
    result.setdefault("confidence", 0)
    result.setdefault("reason", "")
    result.setdefault("which_photos_office", [])
    return result


_PICK_VIEW_PROMPT = """你是商业地产照片筛选员。以下街景从路边同一点环顾四周，按地址方向开始顺时针排列。
优先第一个朝向的目标楼面，挑出主体居中、清晰、能看见门窗或门头的建筑外观。
排除室内、路面、空地、停车位和对街无关建筑。若无法确认目标或都不合适，返回空数组。
只输出 JSON，不要多余文字：
{"best": [1, 2], "reason": "一句话中文理由"}
其中 best 是照片序号（从 1 开始），按质量从好到差排序，数量不超过要求数量。"""


def pick_best_streetviews(image_paths: list, limit: int = 1) -> list:
    """从多朝向街景里挑建筑占比最高、最清晰的一张或几张（1-based 序号）。

    无房源原图时用于选展示图。无合适视角时返回空列表。"""
    if not image_paths:
        return []
    if not config.DEEPSEEK_API_KEY:
        raise RuntimeError("未配置 DEEPSEEK_API_KEY")
    content = [{"type": "text", "text": _PICK_VIEW_PROMPT}]
    valid = set()
    for i, p in enumerate(image_paths[:4], 1):
        try:
            url = _data_url(p)
        except Exception:
            continue
        valid.add(i)
        content.append({"type": "text", "text": f"（第 {i} 张街景）"})
        content.append({"type": "image_url", "image_url": {"url": url}})
    if len(content) == 1:
        return []
    try:
        text = _chat_content(content, 800)
        result = _extract_json(text)
        picked = []
        for raw in result.get("best") or []:
            try:
                idx = int(raw)
            except Exception:
                continue
            if idx in valid and idx not in picked:
                picked.append(idx)
            if len(picked) >= limit:
                break
        return picked
    except Exception as exc:
        raise RuntimeError(f"街景选图失败（{type(exc).__name__}）") from exc


def _post_chat(payload: dict, headers: dict):
    """POST chat/completions。429（每分钟请求数/token 限额）按 Retry-After 退避重试，
    最多 3 次——不加这个，限流会被上层当成"AI 判定失败"，好地址被误淘汰。"""
    def request():
        # 等待代理恢复或限流退避时释放并发名额。仅在尚未发出请求时允许网络重试。
        with _AI_SEM, httpx.Client(timeout=150, proxy=proxy_runtime.url() or None, trust_env=False) as client:
            return client.post(f"{config.DEEPSEEK_BASE_URL}/chat/completions",
                               json=payload, headers=headers)

    for attempt in range(3):
        r = proxy_runtime.run_connected(request)
        if r.status_code == 429 and attempt < 2:
            try:
                wait = float(r.headers.get("Retry-After") or 0)
            except Exception:
                wait = 0
            time.sleep(min(max(wait, 3.0 * (attempt + 1)), 20.0))
            continue
        r.raise_for_status()
        return r.json()


def _chat_content(content: list, max_tokens: int) -> str:
    """调用视觉模型并处理 reasoning token 耗尽。

    DeepSeek 的推理 token 与输出 token 共用上限，视觉输入较多时可能出现
    HTTP 200 但 content 为空。逐步扩大输出上限，并在最后一次明确要求只返回
    极短 JSON，避免把一次空回复直接变成街景判定失败。"""
    headers = {"Authorization": f"Bearer {config.DEEPSEEK_API_KEY}"}
    text = ""
    attempts = [max_tokens, max(max_tokens * 2, 4000), max(max_tokens * 3, 6000)]
    for idx, mt in enumerate(attempts):
        msg_content = content
        if idx == len(attempts) - 1:
            msg_content = list(content) + [{"type": "text", "text":
                "最后一次尝试：只输出一行完整 JSON，reason 不超过 30 字，matched_features 和 key_differences 各最多 2 项。"}]
        payload = {
            "model": config.DEEPSEEK_VISION_MODEL,
            "messages": [{"role": "user", "content": msg_content}],
            "temperature": 0.1,
            "max_tokens": mt,
        }
        # HTTP 异常文本可能包含实际中转地址。日志只保留状态码或异常类型。
        try:
            data = _post_chat(payload, headers)
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"DeepSeek 请求失败（HTTP {exc.response.status_code}）") from None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            raise RuntimeError(f"DeepSeek 请求异常（{type(exc).__name__}）") from None
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        text = message.get("content") or ""
        if text.strip():
            return text
    return text


def compare_images(street_views: list, listing_photos: list) -> dict:
    """分级对比：street_views=多朝向街景截图，listing_photos=LoopNet 房源照片。
    裁决规则（分级框架）见 _PROMPT：局部遮挡但特征吻合→pass；明确矛盾才 reject。"""
    if not config.DEEPSEEK_API_KEY:
        raise RuntimeError(
            "未配置 DEEPSEEK_API_KEY（请在环境变量或 data/config.json 中配置后重启服务）")
    content = [{"type": "text", "text": _PROMPT}]
    valid_views = set()
    for label, paths in (("街景视角{}，朝向可能不同", street_views),
                         ("房源照片{}", listing_photos)):
        n = 0
        for index, p in enumerate(paths, 1):
            try:             # 跳过脏图，避免整次对比因一张占位图 400
                url = _data_url(p)
            except Exception:
                continue
            n += 1
            if paths is street_views:
                valid_views.add(index)
            content.append({"type": "text", "text": "（" + label.format(index) + "）"})
            content.append({"type": "image_url", "image_url": {"url": url}})
        if not n:
            raise ValueError("街景和房源照片必须各有至少一张有效图片")
    text = _chat_content(content, 3000)
    if not text.strip():
        raise ValueError("模型返回空内容（推理 token 耗尽限额，已重试仍失败）")
    result = _extract_json(text)
    result.setdefault("conclusion", "suspect")
    best = result.get("best_view")
    if type(best) is not int or best not in valid_views:
        result.update(conclusion="suspect", best_view=0, reason="未选出可确认的目标建筑外观")
    result.setdefault("confidence", 0)
    result.setdefault("reason", "")
    result.setdefault("matched_features", [])
    result.setdefault("key_differences", [])
    return result
