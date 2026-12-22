"""单元测试使用真实串行解析路径，硬超时进程边界另行验证。"""
from server.steps import streetview


def inline_capture(address, tag, photos, *, max_views=3, progress=None):
    if max_views == 1:
        return streetview._capture_address_main_serial(address, tag)
    return streetview._read_maps_serial(address, tag, photos)
