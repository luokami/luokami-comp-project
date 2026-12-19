"""受限读取公开宣传册的文本。独立进程超时退出，不运行文档脚本或提取附件。"""
import io
import json
from pathlib import Path
import subprocess
import sys

MAX_BYTES = 2_000_000
MAX_PAGES = 8
MAX_TEXT = 60_000


def extract_pages(data):
    if not data.startswith(b"%PDF-") or len(data) > MAX_BYTES:
        return []
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve())],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return json.loads(result.stdout)
    except (subprocess.SubprocessError, OSError, ValueError):
        return []


def _extract(data):
    from pypdf import PdfReader
    import pypdf
    # 限制每条压缩流的展开，避免照片或异常文本流抢占主任务资源。
    if hasattr(pypdf, "overwrite_configuration"):
        pypdf.overwrite_configuration(zlib_maximum_output_length=4_000_000)
    else:
        pypdf.filters.ZLIB_MAX_OUTPUT_LENGTH = 4_000_000
    reader = PdfReader(io.BytesIO(data), strict=True)
    if reader.is_encrypted or not 1 <= len(reader.pages) <= MAX_PAGES:
        return []
    pages = []
    for page in reader.pages:
        text = page.extract_text() or ""
        if len(text) > MAX_TEXT or any(len(line) > 2000 for line in text.splitlines()):
            return []
        pages.append(text)
    return pages


if __name__ == "__main__":
    payload = sys.stdin.buffer.read(MAX_BYTES + 1)
    if len(payload) <= MAX_BYTES:
        print(json.dumps(_extract(payload), ensure_ascii=True))
