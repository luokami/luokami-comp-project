"""同一房源内的相片去重。只读取文件，不删除原图，也不跨套间共享状态。"""
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re

import numpy as np
from PIL import Image, ImageOps


def _axis(length, samples):
    # 缩略图通常裁掉左右或上下边缘。成对比较时反转比例轴，
    # 使一边保留全幅，另一边取对应的中心区域，不平移寻找局部相似物。
    scales = np.minimum(1, np.geomspace(.70, 1 / .70, 21, dtype=np.float32))
    pos = (length - 1) * (.5 + scales[:, None] * np.linspace(-.49, .49, samples, dtype=np.float32))
    return pos.astype(np.int32), pos % 1


_X, _U = _axis(48, 30)
_Y, _V = _axis(36, 22)


def _views(gray):
    """双线性采样，得到各纵横裁切比例的亮度指纹，形状为 (21, 22, 21, 30)。"""
    a = np.asarray(gray.resize((48, 36)), dtype=np.float32)
    cols = (1 - _U) * a[:, _X] + _U * a[:, _X + 1]
    weight = _V[:, :, None, None]
    views = (1 - weight) * cols[_Y] + weight * cols[_Y + 1]
    views -= views.mean(axis=(1, 3), keepdims=True)
    norm = np.sqrt(np.sum(views ** 2, axis=(1, 3), keepdims=True))
    # 近乎纯色时只接受完全相同的图，避免把不同空白模板并在一起。
    views /= np.maximum(norm, 4 * (22 * 30) ** .5)
    return views


def _quality(gray):
    # 在相同显示尺寸上比较高频细节与局部反差，防止纯放大的模糊图
    # 仅凭像素数胜出。清晰度接近时，额外奖励原生分辨率，奖励有上限。
    a = np.asarray(gray.resize((320, 240)), dtype=np.float32)
    detail = np.mean(np.abs(np.diff(a, n=2, axis=0))) + np.mean(np.abs(np.diff(a, n=2, axis=1)))
    sharpness = detail / (a.std() + 1)
    pixels = gray.width * gray.height
    return float(sharpness * (1 + min(1.0, (pixels / 1_000_000) ** .5))), pixels


def _thumbnail(gray):
    # 取相近像素面积，保留构图比例。用于识别同一张原片的偏心裁切。
    scale = (60 * 44 / (gray.width * gray.height)) ** .5
    size = tuple(max(1, min(98, round(length * scale))) for length in gray.size)
    return np.asarray(gray.resize(size), dtype=np.float32)


def _shifted_copy(a, b, *, panorama=False):
    """互相关只估计整体平移，重叠区须覆盖双方大部分画面并高度一致。"""
    shape = tuple(x + y for x, y in zip(a.shape, b.shape))
    if panorama and min(a.shape[1], b.shape[1]) > 1:
        # 水平方向移动镜头时，用竖边缘对齐。大片天空和路面容易导致亮度峰值错位。
        first, second = np.gradient(a, axis=1), np.gradient(b, axis=1)
    else:
        first, second = a - a.mean(), b - b.mean()
    spectrum = np.fft.rfft2(first, s=shape, axes=(0, 1))
    spectrum *= np.fft.rfft2(second[::-1, ::-1], s=shape, axes=(0, 1))
    y, x = np.unravel_index(np.fft.irfft2(spectrum, s=shape, axes=(0, 1)).argmax(), shape)
    dy, dx = y - b.shape[0] + 1, x - b.shape[1] + 1
    ax, bx = max(dx, 0), max(-dx, 0)
    ay, by = max(dy, 0), max(-dy, 0)
    h, w = min(a.shape[0] - ay, b.shape[0] - by), min(a.shape[1] - ax, b.shape[1] - bx)
    if h * w < (.62 if panorama else .69) * max(a.size, b.size):
        return False
    left, right = a[ay:ay+h, ax:ax+w], b[by:by+h, bx:bx+w]
    similarity = .68 if panorama else .965
    return min(left.std(), right.std()) >= 12 and np.corrcoef(left.ravel(), right.ravel())[0, 1] >= similarity


@dataclass
class _Photo:
    path: str
    digest: bytes
    color: np.ndarray
    views: np.ndarray
    quality: tuple
    thumbnail: np.ndarray

    def matches(self, other):
        if self.digest == other.digest:
            return True
        if np.max(np.abs(self.color - other.color)) > 24:
            return False
        scores = np.sum(self.views * other.views[::-1, :, ::-1, :], axis=(1, 3))
        return scores.max() >= .97 or _shifted_copy(self.thumbnail, other.thumbnail)


def _read(path):
    with Image.open(path) as source:
        im = ImageOps.exif_transpose(source).convert("RGB")
    gray = im.convert("L")
    digest = hashlib.sha256(str(im.size).encode())
    digest.update(im.tobytes())
    color = np.asarray(im.resize((1, 1)), dtype=np.float32)
    return _Photo(path, digest.digest(), color, _views(gray), _quality(gray), _thumbnail(gray))


_PANORAMA = re.compile(
    r"^(r\d+)_(?:maps_review|photo_sv_ok)_-?[\d.]+_-?[\d.]+_(\d+)_(?P<pano>[\w-]{22})_\d+\.png$", re.I)


def _same_panorama(a, b):
    # 同一全景左右微调最多各 18°。角度只用于提名，须再验证实际画面重叠。
    one, two = (_PANORAMA.fullmatch(Path(p).name) for p in (a, b))
    return bool(one and two and one[1] == two[1] and one["pano"] == two["pano"]
                and abs((int(one[2]) - int(two[2]) + 180) % 360 - 180) <= 36)


def dedupe_photos(paths: list, *, collapse_pans=False, exact_only=False) -> list:
    """各组占据首次出现的位置，同组只留清晰度最高的一张，读图失败交给上层处理。"""
    unique = list(dict.fromkeys(paths))
    if len(unique) < 2:
        return unique
    if exact_only:
        # 已逐张认可的街景不能再按相似构图或同机位合并，只删除相同像素副本。
        seen, result = set(), []
        for path in unique:
            try:
                with Image.open(path) as source:
                    image = ImageOps.exif_transpose(source).convert("RGB")
                digest = hashlib.sha256(str(image.size).encode())
                digest.update(image.tobytes())
                key = digest.digest()
            except (OSError, ValueError, TypeError, SyntaxError, Image.DecompressionBombError, KeyError, IndexError):
                result.append(path)
                continue
            if key not in seen:
                seen.add(key)
                result.append(path)
        return result
    result = []
    groups = {}
    for path in unique:
        try:
            photo = _read(path)
        except (OSError, ValueError, TypeError, SyntaxError, Image.DecompressionBombError, KeyError, IndexError):
            result.append(path)
            continue
        for index, kept in groups.items():
            same_pano = (collapse_pans and _same_panorama(path, kept.path)
                         and _shifted_copy(photo.thumbnail, kept.thumbnail, panorama=True))
            if same_pano or photo.matches(kept):
                # 同一机位轻微偏移导致树木、路标纹理差异；清晰度相近时优先 AI 排首的构图。
                if (photo.quality[0] > kept.quality[0] * 1.15 if same_pano else photo.quality > kept.quality):
                    groups[index] = photo
                    result[index] = path
                break
        else:
            groups[len(result)] = photo
            result.append(path)
    return result
