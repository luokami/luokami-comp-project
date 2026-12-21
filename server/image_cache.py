"""本地截图的缩略图和预览。缓存可以随时删除，原图始终只读。"""
from email.utils import formatdate
from hashlib import sha256
from io import BytesIO
from itertools import count
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from threading import BoundedSemaphore, Lock

from fastapi import HTTPException
from fastapi.responses import FileResponse, Response
from PIL import Image, ImageOps


_SIZES = {"thumb": (240, 160), "preview": (1280, 960)}
_CACHE_BYTES = 256 * 1024 * 1024
_writes = count(1)
_locks = [Lock() for _ in range(64)]
_encoders = BoundedSemaphore(4)  # 一次只解码少量大图，避免展开记录时内存突增


def _render(source: Path, variant: str) -> bytes:
    with _encoders, Image.open(source) as image:
        size = _SIZES[variant]
        if image.getexif().get(274) in (5, 6, 7, 8):
            size = size[::-1]
        image.thumbnail(size, Image.Resampling.LANCZOS)
        image = ImageOps.exif_transpose(image)
        if "A" in image.getbands() or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
        data = BytesIO()
        image.convert("RGB").save(data, "JPEG", quality=78 if variant == "thumb" else 85)
        return data.getvalue()


def _trim_cache(directory: Path) -> None:
    entries = []
    total = 0
    for path in directory.glob("*.jpg"):
        if len(path.stem) != 64 or any(c not in "0123456789abcdef" for c in path.stem):
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        entries.append((info.st_mtime_ns, path, info.st_size))
        total += info.st_size
    if total > _CACHE_BYTES:
        for _, path, size in sorted(entries):
            try:
                path.unlink()
            except OSError:
                continue
            total -= size
            if total <= _CACHE_BYTES:
                break


def _cached(source: Path, directory: Path, key: str, variant: str) -> bytes:
    target = directory / f"{key}.jpg"
    # 同图并发请求共用第一次生成结果。分组锁数量固定，不随历史记录增长。
    with _locks[int(key[:2], 16) % len(_locks)]:
        try:
            return target.read_bytes()
        except OSError:
            pass
        try:
            data = _render(source, variant)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise HTTPException(415, "截图损坏或格式不支持") from exc
        try:
            directory.mkdir(parents=True, exist_ok=True)
            tmp = NamedTemporaryFile(dir=directory, delete=False)
            try:
                with tmp:
                    tmp.write(data)
                Path(tmp.name).replace(target)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
            written = next(_writes)
            if written == 1 or written % 128 == 0:
                _trim_cache(directory)
        except OSError:
            # 缓存目录只读、磁盘已满等情况仍可返回已生成的图片。
            pass
        return data


def screenshot_response(path: str, shots: Path, cache_dir: Path, variant: str = "original",
                        if_none_match: str = "") -> Response:
    try:
        source = Path(path).resolve()
        if not source.is_relative_to(shots):
            raise HTTPException(404, "截图不存在")
        info = source.stat()
        if not S_ISREG(info.st_mode):
            raise HTTPException(404, "截图不存在")
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(404, "截图不存在") from exc

    stamp = f"v1:{variant}:{info.st_mtime_ns}:{info.st_size}:{source}"
    key = sha256(stamp.encode()).hexdigest()
    etag = f'"{key}"'
    headers = {"ETag": etag, "Cache-Control": "private, max-age=0, must-revalidate",
               "Last-Modified": formatdate(info.st_mtime, usegmt=True)}
    if any(tag.strip().removeprefix("W/") in ("*", etag) for tag in if_none_match.split(",")):
        return Response(status_code=304, headers=headers)
    if variant == "original":
        return FileResponse(source, headers=headers, stat_result=info)
    return Response(_cached(source, cache_dir, key, variant), media_type="image/jpeg", headers=headers)
