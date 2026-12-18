"""Windows 部署自检。仅使用临时数据库及浏览器目录，不调用付费服务。"""
import argparse
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile


def _excel(folder):
    from PIL import Image
    from openpyxl import load_workbook
    from server import excel_export

    names = ["r1_photo0.webp", "r1_photo1.jpg", "r1_photo_sv_ok_1.png", "r1_maps_review_1.png"]
    files = [folder / name for name in names]
    for color, dest in zip(("red", "blue", "green", "orange"), files):
        Image.new("RGB", (400, 280), color).save(dest)
    out = folder / "跨设备自检.xlsx"
    excel_export.export_records([dict(id=1, address="本机自检", screenshots=list(map(str, files)))],
                                out_path=str(out))
    workbook = load_workbook(out)
    try:
        cells = {(img.anchor._from.row, img.anchor._from.col) for img in workbook.active._images}
        with ZipFile(out) as archive:
            media = [item for item in archive.namelist() if item.startswith("xl/media/")]
        if len(cells) != 3 or len(media) != 3:
            raise ValueError("Excel image count or placement")
    finally:
        workbook.close()
    print("[OK] WebP、JPEG、PNG 分列嵌入，复核图未导出")


def _online(mode):
    from server import browser, config, proxy_runtime

    if mode != "configured":
        config.PROXY_MODE = mode
    if not proxy_runtime.check_once():
        print("[FAIL] " + proxy_runtime.status()["message"])
        return False
    route = proxy_runtime.status()
    print(f"[OK] HTTPS 通过，网络模式 {route['mode']}，来源 {route['source']}")
    ok = True
    try:
        for label, open_page in (("主浏览器", browser.new_page), ("挂牌浏览器", browser.new_listing_page)):
            page = None
            try:
                page = open_page()
                response = page.goto("https://www.google.com/robots.txt", wait_until="domcontentloaded",
                                     timeout=30000)
                if not response or response.status != 200 or "user-agent:" not in page.inner_text("body").lower():
                    raise ValueError("public HTTPS check")
                print(f"[OK] {label} HTTPS 200")
            except Exception as exc:
                ok = False
                print(f"[FAIL] {label} {type(exc).__name__}，请检查 Chrome、Edge 和网络")
            finally:
                if page is not None:
                    browser.safe_close(page)
    finally:
        browser.close_current()
    return ok


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--online", action="store_true", help="通过项目代理及浏览器访问公共 HTTPS 测试页")
    parser.add_argument("--mode", choices=("configured", "auto", "tun"), default="configured",
                        help="仅影响本次自检，不修改配置或 Windows 网络")
    options = parser.parse_args()
    print(f"Python {sys.version.split()[0]} · 六站街景逐图核查版")
    try:
        from server import config
        with tempfile.TemporaryDirectory(prefix="device-check-", ignore_cleanup_errors=True) as tmp:
            folder = Path(tmp) / "本机 测试"
            folder.mkdir()
            config.DB_PATH = folder / "check.db"
            config.DATA_DIR = config.SHOTS_DIR = folder
            config.CHROME_PROFILE_DIR = folder / "profile"
            from server.steps import streetview  # 验证采图模块和依赖能在当前环境加载
            if not callable(streetview.check_street_view):
                return 1
            _excel(folder)
            if not config.DEEPSEEK_API_KEY:
                print("[WARN] 本机未配置识图密钥，自动识图暂不可用")
            else:
                print("[OK] 识图密钥已配置，未检查余额、权限或模型服务")
            if options.online and not _online(options.mode):
                return 1
    except ImportError as exc:
        print(f"[FAIL] 无法加载 {exc.name}，请检查项目完整性并安装 requirements.txt")
        return 1
    except Exception as exc:
        print(f"[FAIL] {type(exc).__name__}，请检查安装依赖、临时目录和写入权限")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
