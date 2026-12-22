"""设备三外部 API / 代理连通性自检。

放到项目根目录运行：
  .venv\\Scripts\\python.exe verify_external_apis.py
  .venv\\Scripts\\python.exe verify_external_apis.py --smarty   # 额外真实调用一次 Smarty（会消耗 1 次额度）

只打印状态，不打印任何密钥。环境变量优先于 data/config.json，和程序运行时完全一致。
"""
import argparse
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from server import config, proxy_runtime


def client():
    if proxy_runtime.status()["state"] == "idle":
        proxy_runtime.check_once()
    if not proxy_runtime.wait_ready():
        raise RuntimeError("网络验证失败")
    return httpx.Client(timeout=30, proxy=proxy_runtime.url() or None, trust_env=False, follow_redirects=True)


def show(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'OK ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)


def check_proxy() -> None:
    try:
        r = client().get("https://ipinfo.io/json")
        d = r.json() if r.status_code == 200 else {}
        show("代理 / 出口 IP", r.status_code == 200,
             f"HTTP {r.status_code}, {d.get('ip', '?')} {d.get('org', '')}")
    except Exception as e:
        show("代理 / 出口 IP", False, type(e).__name__)


def check_deepseek() -> None:
    if not config.DEEPSEEK_API_KEY:
        show("DeepSeek", False, "未配置 DEEPSEEK_API_KEY")
        return
    try:
        r = client().post(
            f"{config.DEEPSEEK_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {config.DEEPSEEK_API_KEY}"},
            json={"model": config.DEEPSEEK_VISION_MODEL,
                  "messages": [{"role": "user", "content": "Reply with OK only."}],
                  "max_tokens": 20, "temperature": 0},
        )
        text = ""
        if r.status_code == 200:
            text = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        show("DeepSeek 中转", r.status_code == 200,
             f"HTTP {r.status_code}, model={config.DEEPSEEK_VISION_MODEL}, response={bool(text)}")
    except Exception as e:
        show("DeepSeek 中转", False, type(e).__name__)


def check_smarty() -> None:
    if not (config.SMARTY_AUTH_ID and config.SMARTY_AUTH_TOKEN):
        show("Smarty", False, "未配置 SMARTY_AUTH_ID / SMARTY_AUTH_TOKEN")
        return
    try:
        r = client().get(
            "https://us-street.api.smartystreets.com/street-address",
            params={"auth-id": config.SMARTY_AUTH_ID,
                    "auth-token": config.SMARTY_AUTH_TOKEN,
                    "street": "1600 Pennsylvania Ave NW", "city": "Washington",
                    "state": "DC", "candidates": 1},
        )
        show("Smarty US Street", r.status_code == 200,
             f"HTTP {r.status_code}")
    except Exception as e:
        show("Smarty US Street", False, type(e).__name__)


def check_site(name: str, url: str) -> None:
    try:
        r = client().get(url)
        show(name, r.status_code == 200, f"HTTP {r.status_code}")
    except Exception as e:
        show(name, False, type(e).__name__)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--smarty", action="store_true", help="真实调用一次 Smarty（消耗 1 次额度）")
    args = ap.parse_args()
    print("PROXY_URL:", "已配置" if config.PROXY_URL else "未配置")
    print("DEEPSEEK_BASE_URL:", "已配置" if config.DEEPSEEK_BASE_URL else "未配置")
    print(f"DEEPSEEK_VISION_MODEL={config.DEEPSEEK_VISION_MODEL}\n")
    check_proxy()
    check_deepseek()
    check_site("OpenCorporates", "https://opencorporates.com/")
    check_site("Google Maps", "https://www.google.com/maps")
    if args.smarty:
        check_smarty()
    else:
        print("[SKIP] Smarty（加 --smarty 才真实调用，会消耗 1 次额度）")


if __name__ == "__main__":
    main()
