"""识别旧版 Smarty 结果卡，只返回原图正文的无损裁剪范围。"""

from PIL import Image, ImageChops


_FRAMES = {(10, 122, 77), (179, 38, 30)}


def legacy_body_box(image: Image.Image) -> tuple[int, int, int, int] | None:
    """返回 Pillow 裁剪框。紧凑版、网页截图或无法确认的旧图一律跳过。"""
    try:
        if image.mode == "RGBA" and image.getchannel("A").getextrema() == (255, 255):
            image = image.convert("RGB")
        if image.mode != "RGB":
            return None
        frame = ImageChops.invert(image).getbbox()
        if not frame:
            return None
        x, y, right, bottom = frame
        # 旧模板 body 默认 8px + 外层 28px，内容 680px，左右边框各 2px。
        s, remainder = divmod(right - x, 684)
        if (remainder or s not in (1, 2) or (x, y) != (36*s, 36*s)
                or bottom - y < 160*s or right >= image.width or bottom >= image.height):
            return None
        card = image.crop(frame)
    except (OSError, ValueError):
        # Pillow 可能到解码像素时才发现 PNG 损坏。
        return None

    w, h = card.size
    color = card.getpixel((w // 2, 20*s))
    if color not in _FRAMES:
        return None
    # 圆角区以外的两侧框线必须连续，底边可能有亚像素抗锯齿。
    solid = tuple((v, v) for v in color)
    for rect in ((0, 12*s, 2*s, h-12*s), (w-2*s, 12*s, w, h-12*s),
                 (12*s, 0, w-12*s, 2*s), (12*s, h-2*s, w-12*s, h-2*s+1)):
        if card.crop(rect).getextrema() != solid:
            return None

    # 标题右侧是纯色背景，从这一列定位正文起点，再检查整条标题及白字。
    stripe = card.crop((w-20*s, 0, w-19*s, 80*s))
    change = ImageChops.difference(stripe, Image.new("RGB", stripe.size, color)).getbbox()
    if not change or not 48*s <= change[1] <= 72*s:
        return None
    top = change[1]
    header = card.crop((12*s, 12*s, w-12*s, top))
    title = ImageChops.difference(header, Image.new("RGB", header.size, color)).getbbox()
    if (not title or not 7*s <= title[0] <= 13*s or not 175*s <= title[2] <= 300*s
            or title[3] > header.height - 5*s or any(hi != 255 for _, hi in header.getextrema())):
        return None

    # 忽略框线和圆角。末尾独立的文字带必须符合灰色来源行，不能误删换行正文。
    interior = card.crop((12*s, top, w-12*s, h-5*s))
    ink = ImageChops.invert(interior)
    rows = ink.getprojection()[1]
    end = len(rows)
    while end and not rows[end-1]:
        end -= 1
    start = end
    while start and rows[start-1]:
        start -= 1
    if not 7*s <= end-start <= 17*s or not 9*s <= h-top-end <= 19*s:
        return None
    footer = interior.crop((0, start, interior.width, end))
    tail = ImageChops.invert(footer).getbbox()
    if (not tail or not 7*s <= tail[0] <= 13*s or not 155*s <= tail[2] <= 500*s
            or any(lo != 136 for lo, _ in footer.getextrema())):
        return None

    body = ink.crop((0, 0, ink.width, start)).getbbox()
    if (not body or not 10*s <= body[1] <= 24*s or body[3] - body[1] < 44*s
            or not 16*s <= start - body[3] <= 42*s):
        return None
    # 模板还应包含左缩进 20px 的 #333 查询地址，以及图标和黑色结果标签。
    query = card.crop((2*s, top, w-2*s, top+35*s))
    address = ImageChops.invert(query).getbbox()
    if (not address or not 17*s <= address[0] <= 23*s
            or any(lo != 51 for lo, _ in query.getextrema())):
        return None
    icons = card.crop((18*s, top+46*s, 49*s, top+body[3]))
    labels = card.crop((62*s, top+46*s, 202*s, top+body[3]))
    if not ImageChops.invert(icons).getbbox() or any(lo != 0 for lo, _ in labels.getextrema()):
        return None
    # 只在最后一行正文和页脚间的全白间隔中间切开，保留所有警告和明细。
    cut = top + (body[3] + start) // 2
    if ImageChops.invert(card.crop((2*s, top+body[3], w-2*s, top+start))).getbbox():
        return None
    return x + 2*s, y + top, right - 2*s, y + cut
