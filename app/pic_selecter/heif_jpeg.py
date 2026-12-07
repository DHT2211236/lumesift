"""Decode the primary JPEG item through libheif's public item/property API."""
import ctypes as c
import io
import os
from functools import lru_cache
from pathlib import Path

from PIL import Image


class Error(c.Structure):
    _fields_ = [('code', c.c_int), ('subcode', c.c_int), ('message', c.c_char_p)]


@lru_cache(maxsize=1)
def _library():
    import pillow_heif
    package = Path(pillow_heif.__file__).parent
    libraries = list((package / '.dylibs').glob('libheif*.dylib'))
    libraries += list((package.parent / 'pillow_heif.libs').glob('libheif*.so*'))
    libraries += list(package.glob('*heif*.dll'))
    if not libraries:
        raise ValueError('当前安装未提供可访问的 libheif 主图读取接口')
    lib = c.CDLL(str(libraries[0]))
    ptr, item, integer = c.c_void_p, c.c_uint32, c.c_int
    signatures = {
        'context_alloc': (ptr, []),
        'context_free': (None, [ptr]),
        'context_read_from_file': (Error, [ptr, c.c_char_p, ptr]),
        'context_get_primary_image_ID': (Error, [ptr, c.POINTER(item)]),
        'item_get_item_type': (item, [ptr, item]),
        'item_get_item_data': (Error, [ptr, item, ptr, c.POINTER(ptr), c.POINTER(c.c_size_t)]),
        'release_item_data': (None, [ptr, c.POINTER(ptr)]),
        'item_get_transformation_properties': (integer, [ptr, item, c.POINTER(item), integer]),
        'item_get_property_type': (item, [ptr, item, item]),
        'item_get_property_transform_rotation_ccw': (integer, [ptr, item, item]),
        'item_get_property_transform_mirror': (integer, [ptr, item, item]),
        'item_get_property_transform_crop_borders': (None, [ptr, item, item, integer, integer,
                                                           *[c.POINTER(integer)] * 4]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(lib, 'heif_' + name)
        function.restype, function.argtypes = result, arguments
    return lib


def _check(error):
    if error.code:
        raise ValueError((error.message or b'HEIF item error').decode('utf-8', 'replace'))


def decode(path, max_side):
    from .image_io import _normalise
    lib = _library()
    context = lib.heif_context_alloc()
    if not context:
        raise MemoryError('无法分配 HEIF 解码上下文')
    payload, image = c.c_void_p(), None
    try:
        _check(lib.heif_context_read_from_file(context, os.fsencode(path), None))
        primary = c.c_uint32()
        _check(lib.heif_context_get_primary_image_ID(context, c.byref(primary)))
        if lib.heif_item_get_item_type(context, primary) != int.from_bytes(b'jpeg', 'big'):
            raise ValueError('HEIF 主图不是 JPEG，保持原解码流程')
        size = c.c_size_t()
        _check(lib.heif_item_get_item_data(context, primary, None, c.byref(payload), c.byref(size)))
        if not payload or not 0 < size.value <= 128 * 1024 ** 2:
            raise ValueError('HEIF 主图数据无效或超过读取上限')
        with Image.open(io.BytesIO(c.string_at(payload, size.value))) as source:
            if source.format != 'JPEG':
                raise ValueError('HEIF 主图内容不是 JPEG')
            source.load()
            image = source.copy()
        # Container transformations define display orientation, not JPEG EXIF orientation.
        image.getexif().pop(274, None)
        count = lib.heif_item_get_transformation_properties(context, primary, None, 0)
        if not 0 <= count <= 32:
            raise ValueError('HEIF 主图变换信息无效')
        properties = (c.c_uint32 * count)()
        lib.heif_item_get_transformation_properties(context, primary, properties, count)
        for prop in properties:
            kind = lib.heif_item_get_property_type(context, primary, prop).to_bytes(4, 'big')
            if kind == b'irot':
                angle = lib.heif_item_get_property_transform_rotation_ccw(context, primary, prop)
                if angle not in (0, 90, 180, 270):
                    raise ValueError('HEIF 主图旋转信息无效')
                transformed = image.rotate(angle, expand=True)
            elif kind == b'imir':
                direction = lib.heif_item_get_property_transform_mirror(context, primary, prop)
                if direction not in (0, 1):
                    raise ValueError('HEIF 主图镜像信息无效')
                transformed = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM if direction == 0
                                              else Image.Transpose.FLIP_LEFT_RIGHT)
            elif kind == b'clap':
                borders = [c.c_int() for _ in range(4)]
                lib.heif_item_get_property_transform_crop_borders(context, primary, prop,
                    image.width, image.height, *[c.byref(value) for value in borders])
                left, top, right, bottom = [value.value for value in borders]
                if min(left, top, right, bottom) < 0 or left + right >= image.width or top + bottom >= image.height:
                    raise ValueError('HEIF 主图裁切信息无效')
                transformed = image.crop((left, top, image.width - right, image.height - bottom))
            else:
                raise ValueError('HEIF 主图包含未支持的变换')
            image.close()
            image = transformed
        result = _normalise(image, max_side)
        result.info['decoder'] = 'libheif-jpeg-pillow'
        return result
    finally:
        if image is not None:
            image.close()
        if payload:
            lib.heif_release_item_data(context, c.byref(payload))
        lib.heif_context_free(context)
