"""离线构造旧截图，正文用独立像素图比对，不读取本机记录。"""

import unittest

from PIL import Image, ImageDraw

import tests
from server.smarty_images import legacy_body_box


def _legacy_card(*, failed=False, header=59, rows=3, wrapped=False, tag_width=190):
    color = "#b3261e" if failed else "#0a7a4d"
    first_row = 62 + (21 if wrapped else 0)
    # 正文与页脚各留 13px 空白，长地址和警告允许换行。
    body = Image.new("RGB", (680, first_row + (rows-1)*46 + 33), "white")
    draw = ImageDraw.Draw(body)
    draw.rectangle((20, 17, 520, 30), "#333333")
    if wrapped:
        draw.rectangle((20, 38, 590, 51), "#333333")
    for i in range(rows):
        y = first_row + i*46
        icon = "orange" if i >= 3 else "red" if failed else "green"
        draw.rectangle((22, y, 41, y+19), icon)
        draw.rectangle((75, y+3, 190, y+16), "black")
        draw.rectangle((220, y+3, 662, y+16), "#555555")
        if wrapped:
            draw.rectangle((220, y+17, 444, y+19), "#555555")

    image = Image.new("RGB", (1440, 900), "white")
    draw = ImageDraw.Draw(image)
    top = 36 + header
    footer = top + body.height + 13
    draw.rounded_rectangle((36, 36, 719, footer+23), radius=12, fill="white",
                           outline=color, width=2)
    draw.rounded_rectangle((36, 36, 719, top-1), radius=12, fill=color)
    draw.rectangle((36, 48, 719, top-1), color)
    draw.rectangle((58, 56, 267, top-13), "white")
    image.paste(body, (38, top))
    draw.rectangle((58, footer, 57+tag_width, footer+11), "#888888")
    return image, body


class LegacyBodyTests(unittest.TestCase):
    def test_original_pixels_and_idempotence(self):
        for args in (dict(), dict(failed=True, rows=1), dict(rows=2, header=54),
                     dict(rows=5, header=65, wrapped=True, tag_width=415)):
            with self.subTest(args=args):
                image, expected = _legacy_card(**args)
                before = image.tobytes()
                box = legacy_body_box(image)
                self.assertIsNotNone(box)
                result = image.crop(box)
                self.assertEqual(expected.size, result.size)
                self.assertEqual(expected.tobytes(), result.tobytes())
                self.assertEqual(before, image.tobytes())
                self.assertIsNone(legacy_body_box(result))

    def test_integer_dpi_and_opaque_alpha(self):
        image, body = _legacy_card(failed=True, rows=2)
        image = image.convert("RGBA").resize((2880, 1800), Image.Resampling.NEAREST)
        self.assertEqual((76, 190, 1436, 190 + 2*body.height), legacy_body_box(image))
        image.putpixel((99, 99), (0, 0, 0, 0))
        self.assertIsNone(legacy_body_box(image))

    def test_skip_non_template_and_incomplete_images(self):
        image, body = _legacy_card()
        blank = Image.new("RGB", image.size, "white")
        page = blank.copy()
        ImageDraw.Draw(page).rectangle((36, 36, 719, 318), fill="#0a7a4d")
        for other in (blank, page, body, image.crop((0, 0, 1440, 310)),
                      image.crop((0, 0, 714, 900)), image.convert("L")):
            self.assertIsNone(legacy_body_box(other))
        image.close()
        self.assertIsNone(legacy_body_box(image))

    def test_skip_damaged_frame_or_ambiguous_content(self):
        for rect, fill in (
            ((36, 132, 37, 140), "white"),       # 断开的侧边
            ((48, 48, 707, 94), "#0a7a4d"),     # 没有标题字
            ((38, 95, 717, 144), "white"),      # 缺查询地址
            ((58, 112, 558, 125), "#555555"),   # 地址区颜色不符
            ((54, 142, 85, 280), "white"),      # 缺结果图标
            ((98, 142, 238, 280), "white"),     # 缺结果标签
            ((58, 295, 250, 306), "white"),     # 缺来源行
            ((58, 295, 250, 306), "#555555"),   # 最后一行可能是正文
            ((58, 280, 120, 295), "#888888"),   # 与来源行粘连
            ((39, 275, 40, 285), "red"),        # 白色切口有异常像素
        ):
            with self.subTest(rect=rect, fill=fill):
                image, _ = _legacy_card()
                ImageDraw.Draw(image).rectangle(rect, fill)
                self.assertIsNone(legacy_body_box(image))
