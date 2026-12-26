"""DXF → PNG/SVG 渲染核心。

基于 ``ezdxf.addons.drawing``，PNG 走 PyMuPDF 后端（圆弧渲染为真圆弧，无 GDI 毛须），
SVG 走 ezdxf SVG 后端。渲染流程：

    readfile → 选布局 → 确定页面尺寸 → Configuration → Frontend.draw_layout → 输出
"""

from __future__ import annotations

import copy
import logging
import math
import re
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Callable, Iterator, NamedTuple

import ezdxf
import fitz  # type: ignore[import-untyped]
import olefile  # type: ignore[import-untyped]
from ezdxf import bbox
from ezdxf.addons.drawing import Frontend, RenderContext, pymupdf
from ezdxf.addons.drawing import layout as layout_module
from ezdxf.addons.drawing.backend import BackendProperties, NumpyPoints2d
from ezdxf.addons.drawing.properties import Properties
from ezdxf.addons.drawing.svg import SVGBackend
from ezdxf.addons.drawing.unified_text_renderer import UnifiedTextRenderer
from ezdxf.entities import Dimension, DXFGraphic, Leader, LWPolyline, MultiLeader, OLE2Frame, Spline
from ezdxf.enums import TextEntityAlignment
from ezdxf.fonts import fonts as ezdxf_fonts
from ezdxf.layouts import BlockLayout, Layout
from ezdxf.math import BoundingBox2d, Vec2, Vec3, intersection_line_line_2d
from ezdxf.path import make_path

from cad2image.config import RenderOptions, build_drawing_configuration

_SUPPORTED_IMAGE_FORMATS = {".png"}

_LOGGER = logging.getLogger(__name__)

# 匹配 XML 声明中的 encoding 属性，用于归一化为 utf-8。
_XML_ENCODING_RE = re.compile(r"(encoding=)['\"][^'\"]*['\"]")

# 匹配 ODA 输出的多字节转义 \M+nXXXX（GBK hex）。ODA File Converter 在 Linux 上处理
# CAD2000 老版本 DWG 时，中文会以 \M+5XXXX 形式输出 GBK 字节（5 为字节数前缀，
# XXXX 是 GBK 双字节的十六进制）；ezdxf 不认识 M 转义，会原样渲染成乱码。
_M_PLUS_ESCAPE_RE = re.compile(r"\\[Mm]\+([0-9A-Fa-f]{4,5})")

# 需要解码多字节转义的文字实体类型。注意：DIMENSION 不在此列——它的渲染文本不在
# text 覆盖（组码 1）里，而在关联的匿名几何块中，需由 _remap_dimension_geometry_texts
# 单独处理（见下）。
_TEXT_ENTITIES = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}

# 匹配 MTEXT 内联字体覆盖 \fXXX; / \FXXX;（XXX 为字体名，含可选的 |flags）。
# 部分图纸用内联 \fNSimSun 覆盖样式字体，而 ezdxf 对内联字体的解析与样式字体不同
# ——内联字体名无法命中扫描目录、回退到默认字体，导致西文/直径符号等方框。移除内联
# 覆盖后文本统一回落到已 remap 到内置字体的样式字体，渲染正确。
_INLINE_FONT_RE = re.compile(r"\\[fF][^;]*;")

# 内置字体缺少字形、或字形宽度与 CAD 窄字体差异过大的符号 → 视觉等价的有字形符号。
# 直径符号的两种常见码点都落到思源宋体有字形、且宽度更接近 CAD 窄字体的 U+00D8（Ø）：
# - U+2300（⌀）：思源宋体缺字形（渲染成 .notdef 方框），必须替换。
# - U+2205（∅）：思源宋体有字形但是全宽 1.0em（约 1.36 倍字高）。而 CAD 原图里的窄字体
#   （MS PGothic 等）把直径符号画成半宽 0.5em。全宽 ∅ 会让尺寸标注文字横向膨胀 6%~43%、
#   挤压到旁边的序号圈；换成 0.767em（约 1.05 倍字高）的 Ø 可把膨胀降到 1%~22%。
_GLYPH_FALLBACKS = {chr(0x2300): chr(0x00D8), chr(0x2205): chr(0x00D8)}

# OLE 复合文档（Compound File Binary Format）魔数。DWG 里「粘贴的图片」绝大多数存成
# OLE2FRAME 实体，其二进制数据（组码 310）在偏移 128 处起是这个魔数，之后是完整的 OLE
# 复合文档，内嵌图片流（通常为 32 位 BMP）。
_OLE_CF_MAGIC = b"\xd0\xcf\x11\xe0"

# 常见图片格式魔数，用于在 OLE 复合文档的流里识别图片流（优先命中常见流名 CONTENTS，
# 否则遍历全部流按魔数判断）。
_OLE_IMAGE_STREAM_NAMES = ("CONTENTS", "Package", "Bitmap", "PBrush")


class _EmbeddedImage(NamedTuple):
    """从 OLE2FRAME 提取出的内嵌图片及其在 CAD 世界坐标中的轴对齐边界框。

    ``image_bytes`` 是可直接交给 PyMuPDF ``Page.insert_image(stream=...)`` 的图片字节；
    ``corner_min``/``corner_max`` 为 OLE2FRAME 包围盒的两个对角（世界坐标，z=0）。
    """

    image_bytes: bytes
    corner_min: Vec2
    corner_max: Vec2

# AutoCAD 控制码 %%c/%%d/%%p 及字面百分号 %%%。ezdxf 不解析这些控制码，会原样渲染成
# "%c" 之类；这里展开为内置字体实际包含的字形（%%c → Ø 而非 U+2300，因宋体缺后者）。
_AUTOCAD_CONTROL_RE = re.compile(r"%%[cCdDpP%]")
_AUTOCAD_CONTROL_MAP = {"c": chr(0x00D8), "d": chr(0x00B0), "p": chr(0x00B1)}
# AutoCAD 的 Unicode 转义 ``\U+XXXX``（XXXX 为 4 位十六进制码点），如 ``\U+00B0`` → °。
# ODA 把部分非 ASCII 字符（角度符号 ° 等）转成这种转义，ezdxf 不解析、会原样渲染成
# 字面 ``\U+00B0``。
_UNICODE_ESCAPE_RE = re.compile(r"\\U\+([0-9A-Fa-f]{4})")

# 形位公差（TOLERANCE / AcDbFcf）内容里的 GDT 符号编码。AutoCAD 用 ``{\Fgdt;X}`` 内联
# 切换到 gdt 符号字体、用单个字母 X 表示一个形位公差符号。映射依据 ObjectARX 文档
# AcDbFcf::setText 的符号表（小写字母 → 形位公差符号、材料条件修饰符等）。
# 直径符号 n 用 U+00D8 而非 U+2300，因为内置思源宋体缺 U+2300 字形（见 _GLYPH_FALLBACKS）。
_GDT_SYMBOLS = {
    "j": chr(0x2316),  # 位置度 ⌖
    "r": chr(0x25CE),  # 同轴度/同心度 ◎
    "i": chr(0x232F),  # 对称度 ⌯
    "f": chr(0x2225),  # 平行度 ∥
    "b": chr(0x22A5),  # 垂直度 ⊥
    "a": chr(0x2220),  # 倾斜度 ∠
    "g": chr(0x232D),  # 圆柱度 ⌭
    "c": chr(0x25B1),  # 平面度 ▱
    "e": chr(0x25CB),  # 圆度 ○
    "u": chr(0x2500),  # 直线度 ─
    "d": chr(0x2313),  # 面轮廓度 ⌓
    "k": chr(0x2312),  # 线轮廓度 ⌒
    "h": chr(0x2197),  # 圆跳动 ↗
    "t": chr(0x2330),  # 全跳动 ⌰
    "n": chr(0x00D8),  # 直径 Ø
    "m": chr(0x24C2),  # 最大实体 Ⓜ
    "l": chr(0x24C1),  # 最小实体 Ⓛ
    "s": chr(0x24C8),  # 独立原则 Ⓢ
    "p": chr(0x24C5),  # 投影公差带 Ⓟ
}
# 匹配 TOLERANCE 内容里的 ``\Fgdt;X`` 符号（不区分大小写）。
_GDT_FONT_RE = re.compile(r"\\[Ff]gdt;([a-zA-Z])")

# GDT 符号里内置思源宋体缺字形的 → 视觉等价的有字形符号（近似）。思源宋体缺少下面 5 个
# 形位公差符号的字形（渲染成 .notdef 方框），用形状最接近的有字形符号替代，保证符号可见。
_GDT_FALLBACKS = {
    chr(0x232F): chr(0x2261),  # 对称度 ⌯ → ≡（三条横线）
    chr(0x232D): chr(0x2298),  # 圆柱度 ⌭ → ⊘（圆 + 斜线）
    chr(0x2316): chr(0x2295),  # 位置度 ⌖ → ⊕（圆 + 十字）
    chr(0x2313): chr(0x2229),  # 面轮廓度 ⌓ → ∩（开口向下的半圆）
    chr(0x2330): chr(0x21CC),  # 全跳动 ⌰ → ⇌（弧 + 箭头近似）
}

# 用户可随包 / 通过 ``--font-dir`` 提供的 GDT 符号字体文件名（大小写不敏感）。AutoCAD 的
# 标准 GDT 字体（GDT.shx / GDT.ttf）按 ObjectARX AcDbFcf::setText 的符号表编码：小写字母
# 的字符码即形位公差符号（``r``=同心度、``i``=对称度、``n``=直径…）。若检测到这种字体，
# TOLERANCE 渲染优先用它直接渲染 ``\\Fgdt;X`` 的字母 X（得到精确矢量符号），否则回退到
# Unicode 展开 + 近似符号（见 :data:`_GDT_SYMBOLS` / :data:`_GDT_FALLBACKS`）。
_GDT_FONT_FILENAMES = ("gdt.ttf", "gdt.otf", "gdt.shx")

# 思源宋体（TrueType）的 cap_height 约 0.734em，中文字符（1.0em 全宽）渲染宽度是字高的
# 1/0.734 ≈ 1.36 倍；而原始 SHX 中文大字体（gbcbig/hztxt）中文字符宽度 = 1.0 字高。为对齐
# SHX 原图的文字宽度，对含中文的文字实体把宽度因子设为 0.734，把中文压窄回 1.0 字高。
# 代价：同一段文字里的西文/数字也会被压窄约 26%（仅影响含中文的标注，纯西文不受影响）。
_CJK_WIDTH_FACTOR = 0.734

# 输出像素总量上限（约 1 亿）。部分图纸把嵌入图片（OLE2FRAME）放大到十几米的物理尺寸，
# 默认 dpi=300 光栅化会产出几十 GB 内存的 pixmap，触发 OOM 被系统杀死（报
# ``BrokenProcessPool``）。渲染前按此上限钳制 dpi，仅对超大页面生效，普通图纸不受影响。
_MAX_OUTPUT_PIXELS = 100_000_000


class _SafeRenderBackend(pymupdf.PyMuPdfRenderBackend):
    """修复 PyMuPDF 1.24.11 的 Vec2 bug，并按页面较小边自动调整相对线宽。

    上游 ``Shape.draw_polyline`` 会把原始 ``Vec2`` 直接传给 ``updateRect``，
    而 ``pymupdf.Rect(Vec2, Vec2)`` 无法解析 ``Vec2``（报 ``float(None)``），
    导致含 SOLID 箭头（尺寸/引线标注）的图纸渲染崩溃。这里在绘制填充多边形前
    将顶点转换为普通 tuple 以规避该问题。

    相对线宽基准改用页面较小边（ezdxf 默认用较大边），避免极扁/极长图纸
    （如 2000x190mm）的线宽被放大得过粗而粘连；且不用 ``int()`` 取整，
    避免小图线宽被截断到 0。
    """

    def __init__(self, page: layout_module.Page, settings: layout_module.Settings) -> None:
        super().__init__(page, settings)
        smaller_pt = min(page.width_in_mm, page.height_in_mm) * pymupdf.MM_TO_POINTS
        self.max_stroke_width = max(self.abs_min_stroke_width, smaller_pt * settings.max_stroke_width)
        self.min_stroke_width = max(self.abs_min_stroke_width, self.max_stroke_width * settings.min_stroke_width)

    def draw_filled_polygon(self, points: NumpyPoints2d, properties: BackendProperties) -> None:
        vertices: list[Vec2] = points.vertices()
        if len(vertices) < 3:
            return
        shape = self.new_shape()  # type: ignore[no-untyped-call]
        shape.draw_polyline([(float(v.x), float(v.y)) for v in vertices])
        self.finish_filling(shape, properties)
        shape.commit()

    def get_pixmap(self, dpi: int, alpha: bool = False) -> object:
        """把 pixmap 的 DPI 元数据重置为 72 后再返回。

        PyMuPDF 1.24.11 的 ``Pixmap.tobytes("png")`` 会按 ``pixmap 的 DPI / 72`` 对像素
        降采样（如 dpi=289 时 2128px 被降成 531px），导致 ``--resolution`` 高 DPI 输出被
        静默缩小、线宽变粗（尤其小图纸在 ``--resolution`` 下换算出的 dpi 很高）。把 DPI
        元数据设回 72 后 ``tobytes`` 不再缩放，像素尺寸保持 ``get_pixmap(dpi=...)`` 的
        原始结果。
        """
        pixmap = super().get_pixmap(dpi, alpha)
        pixmap.set_dpi(72, 72)  # type: ignore[attr-defined]
        return pixmap


class _SafePyMuPdfBackend(pymupdf.PyMuPdfBackend):
    """返回使用 :class:`_SafeRenderBackend` 的 PyMuPDF 后端。"""

    @staticmethod
    def make_backend(page: layout_module.Page, settings: layout_module.Settings) -> _SafeRenderBackend:
        return _SafeRenderBackend(page, settings)


class _SafeFrontend(Frontend):
    """跳过几何数据非法的曲线实体（退化 SPLINE 等），不中断整图渲染。

    ezdxf 对 SPLINE/CIRCLE/ARC/ELLIPSE 统一走 ``make_path`` 构造路径再绘制；第三方
    工具（如 ODA File Converter）产出的退化 SPLINE（degree≤0、控制点数少于阶数、
    全零 knot、degree 超出 C 扩展上限）会让 ``BSpline``/``Basis`` 抛
    ValueError/ZeroDivisionError。上游 ``Frontend.draw_entity`` 对顶层实体无任何
    保护，一张图里有一个坏实体整次转换就失败。这里按实体捕获并跳过（仅告警），
    让其余内容照常渲染。

    可修复的 SPLINE（控制点≥2）已在 :func:`_remap_degenerate_splines_to_graphics`
    中退化为控制点折线，本类是最后一道安全网，处理无法修复的实体（如无控制点的
    样条）。
    """

    def draw_curve_entity(self, entity: DXFGraphic, properties: Properties) -> None:
        try:
            super().draw_curve_entity(entity, properties)
        except (ValueError, TypeError, ZeroDivisionError) as exc:
            _LOGGER.warning(
                "跳过几何数据非法的 %s 实体（handle=%s）：%s",
                entity.dxftype(),
                entity.dxf.handle,
                exc,
            )


# 线程安全：``_defer_content_wrap`` 会临时替换进程级全局的 ``fitz.Page.wrap_contents``。
# 用引用计数 + 锁让并发渲染共享同一补丁：首个进入者捕获原实现并打补丁，最后一个退出者
# 恢复原实现；中间并发进入者只递增计数，互不干扰，使同进程多线程并发渲染成为可能。
_wrap_contents_lock = threading.RLock()
_wrap_contents_refcount = 0
_wrap_contents_original: object | None = None


def _no_op_wrap_contents(*_args: object, **_kwargs: object) -> None:
    """``wrap_contents`` 的 no-op 替代实现（仅光栅化期间启用）。"""
    return None


@contextmanager
def _defer_content_wrap() -> Iterator[None]:
    """渲染光栅化期间禁用 PyMuPDF 的内容流平衡扫描。

    ``Shape.commit()`` 每次都会调用 ``Page.wrap_contents()``，后者通过
    ``pdf_count_q_balance`` 扫描整条已累积的内容流来计数 ``q/Q`` 操作符，N 次
    commit 累积成 O(N²)（实测在中等图纸上是 ``get_pixmap_bytes`` 的最大热点）。
    ezdxf 后端生成的填充/描边内容只用 ``w/J/j/gs/S/f`` 等操作符、不含 ``q/Q``，
    本身已平衡，因此该扫描是纯开销——逐字节比对下输出完全一致，却可提速约 2.5 倍，
    且实体越多收益越大。

    线程安全：引用计数 + 锁共享补丁（见模块级 ``_wrap_contents_*``），首个进入者
    打补丁、最后一个退出者恢复，同进程内多个线程可并发进入而不互相踩踏。
    """
    global _wrap_contents_refcount, _wrap_contents_original
    with _wrap_contents_lock:
        if _wrap_contents_refcount == 0:
            _wrap_contents_original = fitz.Page.wrap_contents
            fitz.Page.wrap_contents = _no_op_wrap_contents
        _wrap_contents_refcount += 1
    try:
        yield
    finally:
        with _wrap_contents_lock:
            _wrap_contents_refcount -= 1
            if _wrap_contents_refcount == 0:
                fitz.Page.wrap_contents = _wrap_contents_original
                _wrap_contents_original = None


def render_dxf(dxf_path: str | Path, output_path: str | Path, options: RenderOptions) -> Path:
    """把 DXF 渲染为 PNG 或 SVG，根据输出文件扩展名自动选择后端。

    Args:
        dxf_path: 源 DXF 文件路径。
        output_path: 输出文件路径（``.png`` 或 ``.svg``）。
        options: 渲染参数。

    Returns:
        输出文件路径。

    Raises:
        FileNotFoundError: 当源 DXF 不存在时。
        ValueError: 当输出扩展名不受支持，或渲染参数非法时。
        RuntimeError: 当 DXF 解析或渲染失败时。
    """
    target = Path(output_path)
    suffix = target.suffix.lower()
    if suffix == ".png":
        return render_to_png(dxf_path, target, options)
    if suffix == ".svg":
        return render_to_svg(dxf_path, target, options)
    raise ValueError(f"不支持的输出格式 '{suffix}'，仅支持 .png / .svg")


def render_to_png(dxf_path: str | Path, output_path: str | Path, options: RenderOptions) -> Path:
    """把 DXF 渲染为 PNG（PyMuPDF 后端）。

    Args:
        dxf_path: 源 DXF 文件路径。
        output_path: 输出 PNG 文件路径。
        options: 渲染参数。

    Returns:
        输出 PNG 文件路径。
    """
    target = Path(output_path)
    # 必须先扫描字体：bbox 测量文本尺寸时会加载字体，若字体未就绪会回退到内置 arial
    # 并被全局字体管理器缓存，导致后续（含中文字体）全部失效。
    _configure_fonts(options.font_dir)
    doc = _read_document(dxf_path)
    _decode_multibyte_text(doc)
    _expand_autocad_control_codes(doc)
    _remap_missing_glyphs(doc)
    _remap_text_style_fonts(doc)
    _remap_cjk_text_styles(doc)
    _remap_mtext_inline_fonts(doc)
    _remap_cjk_text_width(doc)
    _remap_cjk_text_width_wrap(doc)
    _remap_dimension_geometry_texts(doc)
    _remap_dimension_properties(doc)
    _remap_leader_dimension_to_graphics(doc)
    _remap_wide_polyline_to_graphics(doc)
    _remap_degenerate_splines_to_graphics(doc)
    _clear_mleader_proxy_graphics(doc)
    _remap_mleader_properties(doc)
    _remap_mleader_text(doc)
    _snap_leader_arrowheads(doc)
    _remap_tolerance_to_graphics(doc, options.font_dir)
    _scale_text_heights(doc, options.text_scale)
    dxf_layout = _select_layout(doc, options.layout_name)
    drawing_config = build_drawing_configuration(options)
    embedded_images = _extract_ole_images(dxf_layout)

    context = RenderContext(doc, ctb=_validate_ctb(options.ctb))
    backend = _SafePyMuPdfBackend()
    _SafeFrontend(context, backend, config=drawing_config).draw_layout(dxf_layout, finalize=True)
    # 用实际渲染内容（已排除 invisible/隐藏实体）确定页面，避免离群实体撑大页面、图形缩小。
    content_bbox = backend.player().bbox()
    page = _determine_page(dxf_layout, options, content_bbox)
    settings = _build_render_settings(options)
    dpi = _resolve_dpi(options, content_bbox, embedded_images)
    if options.auto_lineweight_scaling:
        # 必须在 draw_layout 之后、重放之前按「实际输出像素密度」算线宽缩放：录制阶段只记
        # 实体属性（线宽 mm），重放时后端才把 mm 换算为 PDF 线宽，此时改 config 生效。
        backend.configure(replace(drawing_config, lineweight_scaling=_auto_lineweight_scaling(options, dpi)))
    with _defer_content_wrap():
        if embedded_images:
            image_bytes = _render_pixmap_with_images(
                backend, page, settings, dpi, embedded_images
            )
        else:
            image_bytes = backend.get_pixmap_bytes(page, fmt="png", dpi=dpi, settings=settings)

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(image_bytes)
    return target


def render_to_svg(dxf_path: str | Path, output_path: str | Path, options: RenderOptions) -> Path:
    """把 DXF 渲染为 SVG（ezdxf SVG 后端）。

    Args:
        dxf_path: 源 DXF 文件路径。
        output_path: 输出 SVG 文件路径。
        options: 渲染参数。

    Returns:
        输出 SVG 文件路径。
    """
    target = Path(output_path)
    # 必须先扫描字体：bbox 测量文本尺寸时会加载字体，若字体未就绪会回退到内置 arial
    # 并被全局字体管理器缓存，导致后续（含中文字体）全部失效。
    _configure_fonts(options.font_dir)
    doc = _read_document(dxf_path)
    _decode_multibyte_text(doc)
    _expand_autocad_control_codes(doc)
    _remap_missing_glyphs(doc)
    _remap_text_style_fonts(doc)
    _remap_cjk_text_styles(doc)
    _remap_mtext_inline_fonts(doc)
    _remap_cjk_text_width(doc)
    _remap_cjk_text_width_wrap(doc)
    _remap_dimension_geometry_texts(doc)
    _remap_dimension_properties(doc)
    _remap_leader_dimension_to_graphics(doc)
    _remap_wide_polyline_to_graphics(doc)
    _remap_degenerate_splines_to_graphics(doc)
    _clear_mleader_proxy_graphics(doc)
    _remap_mleader_properties(doc)
    _remap_mleader_text(doc)
    _snap_leader_arrowheads(doc)
    _remap_tolerance_to_graphics(doc, options.font_dir)
    _scale_text_heights(doc, options.text_scale)
    dxf_layout = _select_layout(doc, options.layout_name)
    drawing_config = build_drawing_configuration(options)

    context = RenderContext(doc, ctb=_validate_ctb(options.ctb))
    backend = SVGBackend()
    _SafeFrontend(context, backend, config=drawing_config).draw_layout(dxf_layout, finalize=True)
    # 用实际渲染内容（已排除 invisible/隐藏实体）确定页面，避免离群实体撑大页面、图形缩小。
    content_bbox = backend.player().bbox()
    page = _determine_page(dxf_layout, options, content_bbox)
    settings = _build_render_settings(options)
    if options.auto_lineweight_scaling:
        # SVG 的 stroke-width 同样按「页面 mm → 像素密度」换算；用与 PNG 相同的实际 dpi，
        # 使 SVG 与 PNG 的线宽占图面比例一致（SVGBackend 也是 Recorder，重放前改 config 生效）。
        dpi = _resolve_dpi(options, content_bbox, [])
        backend.configure(replace(drawing_config, lineweight_scaling=_auto_lineweight_scaling(options, dpi)))
    svg_string = _normalize_svg_encoding(backend.get_string(page, settings=settings))

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(svg_string, encoding="utf-8")
    return target


def _read_document(dxf_path: str | Path) -> ezdxf.document.Drawing:
    """读取 DXF 文档，缺文件或内容非法时抛出带上下文的异常。"""
    source = Path(dxf_path)
    if not source.is_file():
        raise FileNotFoundError(f"源 DXF 文件不存在：{source}")
    try:
        return ezdxf.readfile(str(source))
    except (ezdxf.DXFError, OSError) as exc:
        raise RuntimeError(f"无法解析 DXF 文件 {source}：{exc}") from exc


# 线程安全：ezdxf 字体管理器是进程级单例，``scan_folder`` 会重建其索引，并发扫描
# 不安全。用锁 + 已扫描目录集合，使每个目录只扫描一次（幂等且线程安全），避免并发
# 渲染时多线程同时 scan_folder 互相踩踏。字体目录在进程生命周期内通常不变，一次即可。
_font_scan_lock = threading.Lock()
_scanned_font_dirs: set[Path] = set()


def _configure_fonts(font_dir: str) -> None:
    """把附加字体目录中的 SHX/TTF 字体扫描进 ezdxf 全局字体管理器。

    总是先扫描项目自带的 ``fonts/`` 目录（含从 TTC 提取出的中文字体），再扫描
    用户通过 ``--font-dir`` 指定的附加目录。字体管理器是进程级单例，扫描后该进程内
    后续所有渲染都能解析到这些字体。

    线程安全：扫描加锁且每个目录只扫一次（见模块级 ``_font_scan_lock`` /
    ``_scanned_font_dirs``），并发渲染安全；附加目录不存在时仍每次校验并抛错。

    Args:
        font_dir: 附加字体目录路径，空字符串表示仅扫描项目自带 ``fonts/``。

    Raises:
        FileNotFoundError: 当附加字体目录不存在时。
    """
    manager = ezdxf_fonts.font_manager
    bundled = _bundled_font_dir()
    dirs: list[Path] = []
    if bundled.is_dir():
        dirs.append(bundled)
    if font_dir:
        path = Path(font_dir)
        if not path.is_dir():
            raise FileNotFoundError(f"字体目录不存在：{path}")
        dirs.append(path.resolve())
    with _font_scan_lock:
        for directory in dirs:
            if directory not in _scanned_font_dirs:
                manager.scan_folder(directory)
                _scanned_font_dirs.add(directory)


def _bundled_font_dir() -> Path:
    """返回随包内置的 ``fonts/`` 目录（含中文字体）。

    字体作为包数据随 wheel 一起分发，目录相对包目录定位（``__file__`` 的父目录），
    因此在源码、editable 安装与正式安装三种布局下都能命中同一份字体。

    目录不存在时返回的路径仅用于 ``is_dir`` 判断，调用方据此决定是否扫描。
    """
    return Path(__file__).resolve().parent / "fonts"


# 专有字体 → 随包内置的开源字体（SIL OFL 1.1）。ezdxf 按文件名查找字体，
# 因此只需把文字样式的 font 名重写为内置字体的文件名即可命中。
_OPEN_CJK_FONT = "SourceHanSerifSC-Regular.ttf"  # 中文（含拉丁字符，TrueType 轮廓）
_OPEN_MONO_FONT = "NotoSansMono-Regular.ttf"  # ASCII 等宽，近似 CAD 单线字体

# 西文单线字体名（Autodesk 标准 SHX，近似 CAD 单线字体），规范化（小写、去 .shx/.ttf
# 后缀）后比较。命中 → 内置等宽字体；其余字体名（含所有中文字体名、中文 bigfont SHX、
# 未知名字）一律映射到内置中文字体。
#
# 这里刻意**不再维护"中文字体名白名单"**：用户会用到什么中文字体名（SimHei / FangSong /
# KaiTi / 宋体 / 仿宋 / 微软雅黑…）无法穷举，且不少是纯英文（SimHei、FangSong_GB2312
# 等）、名字里不含汉字、也不以 .shx 结尾，旧的白名单 + 汉字启发式会漏判 → 误入等宽
# 字体（无中文字形）→ 中文方框。改为"默认落思源宋体"：思源宋体含 CJK 与拉丁字形，
# 无论哪种字体名落到它都不会方框，代价仅是西文字体观感统一（单线变衬线），可接受。
_LATIN_MONO_FONT_STEMS = {
    "romans", "romanc", "romand", "romant",
    "txt", "monotxt",
    "simplex", "complex",
    "isocp", "isocp2", "isocp3", "isocpeur",
    "italic", "italicc", "italict",
    "gothic", "gothice", "gothicg", "gothici",
    "gdt",
    "arial",  # Arial（含 Arial.shx）：西文无衬线，等宽观感更接近 CAD 单线
}


def _normalize_font_stem(font_name: str) -> str:
    """规范化字体名：小写并去掉 .shx/.ttf 扩展名，得到用于白名单比较的 stem。"""
    lower = font_name.lower()
    for suffix in (".shx", ".ttf"):
        if lower.endswith(suffix):
            return lower[: -len(suffix)]
    return lower


def _map_font_name(font_name: str) -> str:
    """把字体名确定性映射到随包内置的两个开源字体之一。

    西文单线字体（Autodesk SHX）→ 内置等宽字体；其余（含所有中文字体名、中文
    bigfont SHX、空字体名、未知字体名）→ 内置思源宋体。思源宋体含 CJK 与拉丁字形，
    作为默认兜底，保证无论图纸引用哪种字体名，中文都不会渲染成方框。

    Args:
        font_name: 文字样式原始 font 名（如 ``"NSimSun.ttf"``、``"romans.shx"``）。

    Returns:
        内置开源字体文件名（``SourceHanSerifSC-Regular.ttf`` 或
        ``NotoSansMono-Regular.ttf``）。
    """
    name = font_name.strip()
    if not name:
        # 部分 ODA 版本转出的文字样式 font 为空。此时无从判断中西文，而内置中文
        # 字体同时含 CJK 与拉丁字形，作为兜底最安全（否则 ezdxf 回退到无中文字形
        # 的 arial，中文变方框）。
        return _OPEN_CJK_FONT
    if _normalize_font_stem(name) in _LATIN_MONO_FONT_STEMS:
        return _OPEN_MONO_FONT
    return _OPEN_CJK_FONT


def _remap_text_style_fonts(doc: ezdxf.document.Drawing) -> None:
    """把文档中引用专有字体的文字样式重写为随包内置的开源字体。

    在创建渲染上下文之前调用，确保引用 SimSun / romans / txt 等专有字体的图纸能
    命中开源替代字体，而不是回退到无中文字形的系统默认字体（中文变方框）。
    """
    for style in doc.styles:
        mapped = _map_font_name(style.dxf.font)
        if mapped != style.dxf.font:
            style.dxf.font = mapped
        # 清除扩展字体数据（XDATA "ACAD" 里的 family 名）：ezdxf 的
        # ``TextStyle.make_font()``（被 ``estimate_mtext_extents`` 用于 width=0.0
        # MTEXT 的宽度估算）优先读取扩展字体数据而非 ``dxf.font``，若不清理，
        # 上面重写的字体名会被忽略、回退到 family（如 SimSun / 未安装时 DejaVu），
        # 导致两平台宽度估算不一致、折行结果不同。而实际文字排版走
        # ``RenderContext.add_text_style``（dxf.font 非空即优先用它），两者路径
        # 不一致正是「Windows 不换行、Ubuntu 换行」的根因。清掉后统一落到重写的
        # 内置字体名。
        if style.has_extended_font_data:
            style.discard_extended_font_data()  # type: ignore[no-untyped-call]


def _ensure_cjk_style(doc: ezdxf.document.Drawing) -> str:
    """返回一个指向内置中文字体的样式名，不存在则创建。

    用于把含中文但样式字体无法渲染中文的文字实体（如空样式名、或引用 ``arial.ttf``
    等纯西文字体）重指到中文字体。优先复用已映射到内置中文字体的既有样式，避免每张
    图都新建样式。
    """
    for style in doc.styles:
        if style.dxf.get("font", "") == _OPEN_CJK_FONT:
            return str(style.dxf.name)
    name = "_cad2image_cjk"
    doc.styles.add(name, font=_OPEN_CJK_FONT)
    return name


def _contains_cjk(text: str) -> bool:
    """判断字符串是否含 CJK 汉字（用于识别需要中文字形渲染的文字）。"""
    return any("一" <= ch <= "鿿" for ch in text)


def _remap_cjk_text_styles(doc: ezdxf.document.Drawing) -> None:
    """把含中文但样式字体非中文字体的文字实体，重指到内置中文字体样式。

    ODA 转出的部分文字实体样式名为空（尤其 DIMENSION 几何块内的 MTEXT），ezdxf 渲染
    时把空样式回退到 ``Standard``（ODA 常写为 ``arial.ttf``，无中文字形）→ 中文方框。
    只重写样式表无效——这些实体的样式名本身是空的、根本没指到中文字体样式。这里按
    文字内容判中文，把这类实体统一指到 :func:`_ensure_cjk_style` 返回的样式。
    """
    cjk_style_name = _ensure_cjk_style(doc)
    for entity in _iter_text_entities(doc):
        raw = entity.dxf.get("text", "")
        if not _contains_cjk(raw):
            continue
        style_name = entity.dxf.get("style", "") or "Standard"
        style = doc.styles.get(style_name)
        font = style.dxf.get("font", "") if style is not None else ""
        if font == _OPEN_CJK_FONT:
            continue  # 已经是中文字体
        entity.dxf.style = cjk_style_name


def _iter_text_entities(doc: ezdxf.document.Drawing) -> Iterator[DXFGraphic]:
    """遍历文档内所有文字实体，覆盖模型/图纸空间与块定义（含匿名块）。

    ezdxf 渲染 INSERT 引用的块时会递归渲染块定义内的文字实体，而这些实体只存在于
    ``doc.blocks``（不在 ``doc.layouts``）。若只遍历 ``doc.layouts`` 会漏掉块内文字
    （标题栏、图框、工艺单等里的中文），导致内联字体 / 控制码 / 多字节转义未被处理，
    中文或符号变方框。
    """
    for block in doc.blocks:
        for entity in block:
            if entity.dxftype() in _TEXT_ENTITIES:
                yield entity


def _remap_mtext_inline_fonts(doc: ezdxf.document.Drawing) -> None:
    """移除 MTEXT 内联字体覆盖（``\\fXXX;`` / ``\\FXXX;``），回落到样式字体。

    ezdxf 对 MTEXT 内联字体的解析与样式字体不同：内联字体名（如 ``NSimSun`` 或
    改写后的 TTF 文件名）无法命中扫描目录、回退到默认字体，导致其中的西文/直径
    符号等变方框。移除内联覆盖后，文本统一使用样式字体（已在
    :func:`_remap_text_style_fonts` 中映射到内置字体），渲染正确。
    """
    for entity in _iter_text_entities(doc):
        if entity.dxftype() != "MTEXT":
            continue
        raw = entity.dxf.get("text", "")
        if not raw or "\\f" not in raw.lower():
            continue
        new = _INLINE_FONT_RE.sub("", raw)
        if new != raw:
            entity.dxf.text = new


def _remap_cjk_text_width(doc: ezdxf.document.Drawing) -> None:
    """把含中文的文字实体宽度因子压窄回 SHX 大字体宽度（固定 0.734，不叠加样式因子）。

    ezdxf 不支持 SHX 中文大字体（gbcbig/hztxt），中文用内置思源宋体（TrueType）替代。
    TrueType 的 cap_height 约 0.734em，中文字符（1.0em 全宽）渲染宽度是字高的 1/0.734 ≈
    1.36 倍；而 SHX 大字体中文字符宽度 = 1.0 字高。为对齐 SHX 原图、避免中文标注比原图
    宽约 36%，这里对含中文的文字统一把宽度因子设为 0.734（中文回落到 1.0 字高）。

    只处理**含中文**的文字：纯西文（尺寸数字、序号等）宽度因子保持 1.0 不受影响。同一段
    含中文的文字里的西文/数字也会被压窄约 26%，属于可接受的权衡。

    **不叠加样式宽度因子**：ezdxf 的 MTEXT/TEXT 渲染器都忽略文字样式的宽度因子（默认
    1.0），若把样式因子（如宋体/标准 0.707）乘进 0.734 写成 0.519，中文会被压到 0.707 字高、
    比正常 1.0 字高窄约 30%、观感明显「扁」。样式因子主要针对西文/ASCII，不应叠加到中文上，
    故这里只用固定的 0.734（中文 → 1.0 字高）。
    """
    for entity in _iter_text_entities(doc):
        raw = entity.dxf.get("text", "")
        if not raw or not _contains_cjk(raw):
            continue
        if entity.dxftype() == "MTEXT":
            if "\\W" not in raw:
                entity.dxf.text = f"\\W{_CJK_WIDTH_FACTOR:g};" + raw
        else:  # TEXT / ATTRIB / ATTDEF
            entity.dxf.width = _CJK_WIDTH_FACTOR

    # MULTILEADER 内容 MTEXT 不在这上面的 _iter_text_entities 覆盖范围，单独处理。
    for entity in _iter_mleaders(doc):
        mtext_data = entity.context.mtext
        if mtext_data is None:
            continue
        raw = mtext_data.default_content
        if not raw or not _contains_cjk(raw):
            continue
        if "\\W" in raw:
            continue
        mtext_data.default_content = f"\\W{_CJK_WIDTH_FACTOR:g};" + raw


# 匹配 MTEXT 文本开头的宽度因子前缀 ``\W<factor>;``（由 :func:`_remap_cjk_text_width` 添加）。
_LEADING_WIDTH_FACTOR_RE = re.compile(r"^\\W[^;]*;")

# MTEXT 内联格式码（字体/字高/堆叠/对齐/跟踪/颜色/倾斜/宽度等）。含这些码的文本按宽度
# 折行会破坏格式结构，跳过不折行。
_MTEXT_FORMAT_RE = re.compile(r"\\[fFhHsSaAtTcCqQwW]")

# 折行 token 化：CJK 汉字/全角标点逐字拆，西文/数字/半角标点连续段作为不可拆整体。
_CJK_WRAP_TOKEN_RE = re.compile(r"[⺀-鿿豈-﫿＀-￯]|[^⺀-鿿豈-﫿＀-￯]+")

# 折行避头尾（CJK 行首/行尾禁则，即 CSS ``line-break: strict`` 规则）。全角标点与半角
# 标点（``,`` ``.`` ``(`` ``)``）极易混淆，故逐项注释标注每个字符的含义。
# 行首禁则：闭标点、点号不应出现在行首。
_LINE_START_FORBIDDEN = (
    "，。、；：！？"  # ，。、；：！？
    "）〉》】〕〗"  # ）〉》】〕〗
    "』”’…—～·"  # 』”’…—～·
)
# 行尾禁则：开括号、开引号不应出现在行尾。
_LINE_END_FORBIDDEN = (
    "（〈《【〔〖"  # （〈《【〔〖
    "『“‘"  # 『“‘
)


def _apply_kinsoku(lines: list[str]) -> list[str]:
    """按 CJK 避头尾规则修正折行结果：闭标点不落行首、开标点不落行尾。"""
    if len(lines) < 2:
        return lines
    for i in range(len(lines) - 1):
        if lines[i] and lines[i][-1] in _LINE_END_FORBIDDEN:
            # 开标点被折到行尾：移到下一行开头。
            ch = lines[i][-1]
            lines[i] = lines[i][:-1]
            lines[i + 1] = ch + lines[i + 1]
        elif lines[i + 1] and lines[i + 1][0] in _LINE_START_FORBIDDEN and lines[i]:
            # 闭标点被折到行首：把上一行末尾字符挪到本行开头，使闭标点退到第二个位置。
            ch = lines[i][-1]
            lines[i] = lines[i][:-1]
            lines[i + 1] = ch + lines[i + 1]
    return lines


def _wrap_text_to_width(text: str, max_width: float, measure: Callable[[str], float]) -> list[str]:
    """把文本按 ``max_width`` 折行：CJK 逐字拆、西文连续段整体，折行后按避头尾规则修正。"""
    tokens = _CJK_WRAP_TOKEN_RE.findall(text)
    lines: list[str] = []
    line = ""
    for token in tokens:
        candidate = line + token
        if line and measure(candidate) > max_width:
            lines.append(line)
            line = token
        else:
            line = candidate
    if line:
        lines.append(line)
    return _apply_kinsoku(lines)


# 折行溢出容差：ODA 转出的「无框宽约束」MTEXT 会把 width（组码 41）填成文字实际渲染宽度，
# 而这里按 TrueType 测量再除以 0.734 的换算有两个误差源：(1) 浮点误差 ±1~2%；(2) 全角标点
# 在 TrueType 里是全宽（≈1.0 字高）、SHX 里却是窄的（≈0.3~0.5 字高），导致含标点的短文字
# 被高估——如「全部：」压窄后 7.5 比 ODA 的 width 5.9 宽 27%。若直接用 ``measure > width/0.734``
# 判定，这类「CAD 里本为单行」的 MTEXT 会被误判超宽而折成「全/部：」。故把「是否折行」的阈值
# 放宽 30%，只对压窄后明显超出框宽（>1.3 倍，即 CAD 里确有框宽约束自动折行）的 MTEXT 折行；
# 折行后的每行宽度仍按精确的 ``max_width`` 计算，不放大。
_WRAP_OVERFLOW_TOLERANCE = 1.30


def _remap_cjk_text_width_wrap(doc: ezdxf.document.Drawing) -> None:
    """对齐含中文 MTEXT 的折行：超宽者按框宽折行，无框宽者显式写最长行宽度。

    ezdxf 的 MTEXT 自动换行只按空格/单词边界折行，不拆分无空格的中文长串；当 CAD 里中文
    靠 MTEXT 框宽（width）自动折行时，ezdxf 会单行溢出（变一行）。这里在渲染前按框宽逐字
    折行（CJK 逐字、西文连续段整体），插入 ``\\P`` 对齐 CAD 的折行效果。

    无框宽约束（width=0，CAD 里单行）的 MTEXT：ezdxf 走 ``estimate_mtext_extents`` 估算
    框宽，而该估算按**样式宽度因子**（如 0.707）测量，比 :func:`_remap_cjk_text_width` 施加
    的 ``\\W0.734`` 窄约 4%，会把本应单行的文字（含已有 ``\\P`` 的多行文字）误折成多一行。
    这里按内置中文字体量出**最长行**的宽度后显式写入 width，绕开估算（含 ``\\P`` 时按各段取
    最大），保证不折（加 1% 余量防浮点误差）。

    宽度按 :func:`_remap_cjk_text_width` 施加的 0.734 宽度因子折算（框宽除以 0.734 换回
    未压窄的测量宽度）。
    """
    font_face = ezdxf_fonts.font_manager.get_font_face(_OPEN_CJK_FONT)
    renderer = UnifiedTextRenderer()

    for entity in _iter_text_entities(doc):
        if entity.dxftype() != "MTEXT":
            continue
        raw = entity.dxf.get("text", "")
        if not raw or not _contains_cjk(raw):
            continue
        char_height = entity.dxf.get("char_height", 2.5)

        # 剥离开头的宽度因子前缀（\W0.734;），折行后再拼回。
        prefix = ""
        match = _LEADING_WIDTH_FACTOR_RE.match(raw)
        if match is not None:
            prefix = match.group(0)
            raw = raw[match.end():]

        def measure(text: str, _ch: float = char_height) -> float:
            return renderer.get_text_line_width(text, font_face, _ch)

        width = entity.dxf.get("width", 0.0)
        if width <= 0:
            # 无框宽约束（width=0）：ezdxf 走 estimate_mtext_extents 按样式因子估算框宽，
            # 与 \W0.734 不一致（0.734 > 0.707 样式因子），本应单行/已有 \P 换行的文字会被
            # 误折行。显式写「最长行」宽度绕开估算（含 \P 按各段取最大）。
            lines = raw.split("\\P")
            entity.dxf.width = max(measure(line) for line in lines) * _CJK_WIDTH_FACTOR * 1.01
            continue

        # 含内联格式码或已有换行（\P）的跳过，避免折行破坏格式/手动换行。
        if _MTEXT_FORMAT_RE.search(raw) or "\\P" in raw:
            continue

        # 压窄后框宽换算回未压窄的测量宽度（0.734 宽度因子）。
        max_width = width / _CJK_WIDTH_FACTOR

        # 加溢出容差，避免「无框宽约束、文字恰好占满宽度」的 MTEXT 被浮点误差误折行。
        if measure(raw) <= max_width * _WRAP_OVERFLOW_TOLERANCE:
            continue
        lines = _wrap_text_to_width(raw, max_width, measure)
        if len(lines) <= 1:
            continue
        entity.dxf.text = prefix + "\\P".join(lines)


_LEADER_GRAPHICS_TYPES = {"LINE", "ARC", "CIRCLE", "LWPOLYLINE"}

# 判定 LEADER 箭头尖端是否「已贴住图形」的距离阈值（图纸单位）：尖端前方小于该距离即
# 视为已吸附到位，不再移动，避免把指向文字/坐标点的箭头误吸到更远处的无关图形。
_LEADER_TOUCH_EPSILON = 0.5


def _iter_leaders(doc: ezdxf.document.Drawing) -> Iterator[Leader]:
    """遍历模型/图纸空间（layouts）里的 LEADER 实体。

    只处理顶层布局里的 LEADER：块定义里的 LEADER 箭头指向的特征通常在块外（INSERT 后
    才定位），在块内局部坐标下无法正确吸附，故不处理（避免误吸到 model space 的图形）。
    """
    for layout in doc.layouts:
        for entity in layout:
            if isinstance(entity, Leader):
                yield entity


def _leader_arrow_size(doc: ezdxf.document.Drawing, entity: DXFGraphic) -> float:
    """读取 LEADER 箭头大小（dimasz × dimscale），默认 2.5。"""
    dimstyle_name = entity.dxf.get("dimstyle", "")
    dimstyle = doc.dimstyles.get(dimstyle_name) if dimstyle_name else None
    dimasz = 2.5
    dimscale = 1.0
    if dimstyle is not None:
        value = dimstyle.dxf.get("dimasz", None)
        if value:
            dimasz = float(value)
        value = dimstyle.dxf.get("dimscale", None)
        if value:
            dimscale = float(value)
    return dimasz * dimscale


def _ray_intersect_graphic(
    tip: Vec2, direction: Vec2, ray_len: float, entity: DXFGraphic
) -> Vec2 | None:
    """求从 tip 沿 direction 的射线（长度 ray_len）与图形实体的最近交点。

    支持 LINE / CIRCLE / ARC / LWPOLYLINE；ARC 按整圆求交（不校验圆弧角度范围，
    图形密集处可能误吸到圆弧延长部分，属可接受的近似）。
    """
    ray_end = tip + direction * ray_len
    t = entity.dxftype()
    best: Vec2 | None = None
    best_d = float("inf")

    if t == "LINE":
        hit = intersection_line_line_2d(
            (tip, ray_end), (Vec2(entity.dxf.start), Vec2(entity.dxf.end)), virtual=False
        )
        if hit is not None:
            d = (hit - tip).magnitude
            if d < best_d:
                best_d, best = d, hit
    elif t in ("CIRCLE", "ARC"):
        center = Vec2(entity.dxf.center)
        radius = float(entity.dxf.radius)
        dvec = tip - center
        a = direction.dot(direction)
        b = 2.0 * dvec.dot(direction)
        c = dvec.dot(dvec) - radius * radius
        disc = b * b - 4.0 * a * c
        if disc >= 0.0:
            t_root = (-b - math.sqrt(disc)) / (2.0 * a)
            if 0.0 <= t_root <= ray_len:
                best_d, best = t_root, tip + direction * t_root
    elif isinstance(entity, LWPolyline):
        points = [Vec2(p) for p in entity.get_points("xy")]
        for p0, p1 in zip(points, points[1:]):
            hit = intersection_line_line_2d((tip, ray_end), (p0, p1), virtual=False)
            if hit is not None:
                d = (hit - tip).magnitude
                if d < best_d:
                    best_d, best = d, hit
    return best


def _snap_leader_arrowheads(doc: ezdxf.document.Drawing) -> None:
    """把 LEADER 箭头尖端吸附到紧邻的图形轮廓，闭合 ODA 转换引入的微小悬空。

    ODA File Converter 转 DXF 时，LEADER 的特征端顶点（``vertices[0]``，即箭头尖端）
    偶尔没精确落在被标注的图形轮廓上，留下几单位的空白。这里对每条 LEADER：从箭头尖端
    沿指向方向发射射线，若前方约 1 个箭头大小的范围内命中图形，就把尖端直接挪到图形上。

    两个关键约束（防误吸、防位移）：

    - 只探测尖端前方一小段（1 倍箭头大小），且**尖端已贴住图形（前方
      ``_LEADER_TOUCH_EPSILON`` 单位内即有交点）则不动**——避免把指向文字/坐标点、本就
      贴着图形的箭头误吸到更远处的无关线（这是箭头整体位移的根源）。
    - 箭头尖端即 ``vertices[0]``（ezdxf 渲染 LEADER 时以它为 ``insert``、箭尖在块原点），
      故直接 ``vertices[0] = 交点``，不再像旧实现那样沿方向多退一个箭头大小。
    """
    graphics: list[DXFGraphic] = []
    for layout in doc.layouts:
        for entity in layout:
            if entity.dxftype() in _LEADER_GRAPHICS_TYPES:
                graphics.append(entity)

    for entity in _iter_leaders(doc):
        vertices = list(entity.vertices)
        if len(vertices) < 2:
            continue
        v0 = Vec3(vertices[0])
        v1 = Vec3(vertices[1])
        direction = v0 - v1
        length = direction.magnitude
        if length < 1e-9:
            continue
        direction = direction / length
        size = _leader_arrow_size(doc, entity)
        tip = Vec2(v0.x, v0.y)
        dir2 = Vec2(direction.x, direction.y)
        ray_len = size

        best: Vec2 | None = None
        best_d = float("inf")
        for graphic in graphics:
            hit = _ray_intersect_graphic(tip, dir2, ray_len, graphic)
            if hit is not None:
                d = (hit - tip).magnitude
                if d < best_d:
                    best_d, best = d, hit

        # 尖端已贴住图形（前方 _LEADER_TOUCH_EPSILON 内即有交点）→ 不动；否则直接挪到图形上。
        if best is not None and _LEADER_TOUCH_EPSILON <= best_d <= ray_len:
            entity.set_vertices([Vec3(best.x, best.y, v0.z)] + vertices[1:])


def _looks_like_image(data: bytes) -> bool:
    """判断字节流是否为可渲染的图片格式（BMP / PNG / JPEG / GIF）。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    # BMP：'BM' 魔数 + 至少 BITMAPFILEHEADER(14) + BITMAPINFOHEADER(12) 的头。
    return data.startswith(b"BM") and len(data) >= 26


def _find_ole_image_stream(ole: olefile.OleFileIO) -> bytes | None:
    """在 OLE 复合文档里找出内嵌图片流，优先命中常见流名，否则遍历全部流。"""
    for name in _OLE_IMAGE_STREAM_NAMES:
        if ole.exists(name):
            data = bytes(ole.openstream(name).read())
            if _looks_like_image(data):
                return data
    for entry in ole.listdir():
        data = bytes(ole.openstream(entry).read())
        if _looks_like_image(data):
            return data
    return None


def _extract_ole_images(layout: Layout) -> list[_EmbeddedImage]:
    """从布局里提取 OLE2FRAME 内嵌图片及其世界坐标包围盒。

    ezdxf 的 drawing 前端不渲染 OLE2FRAME（只画灰矩形占位）。这里用 ``olefile`` 解析
    其二进制数据（组码 310）里偏移 128 起的 OLE 复合文档、取出内嵌图片（通常 32 位
    BMP），连同 OLE2FRAME 的包围盒一起返回，供渲染后在对应位置合成回去。
    """
    images: list[_EmbeddedImage] = []
    for entity in layout:
        if not isinstance(entity, OLE2Frame):
            continue
        data = entity.binary_data()
        if not data:
            continue
        offset = data.find(_OLE_CF_MAGIC)
        if offset < 0:
            continue
        try:
            ole = olefile.OleFileIO(data[offset:])
        except olefile.OleFileError:
            continue
        try:
            image_bytes = _find_ole_image_stream(ole)
        finally:
            ole.close()
        if image_bytes is None:
            continue
        bounds = entity.bbox()
        if not bounds.has_data:
            continue
        corners = bounds.rect_vertices()
        images.append(
            _EmbeddedImage(
                image_bytes=image_bytes,
                corner_min=corners[0],
                corner_max=corners[2],
            )
        )
    return images


def _render_pixmap_with_images(
    backend: _SafePyMuPdfBackend,
    page: layout_module.Page,
    settings: layout_module.Settings,
    dpi: int,
    images: list[_EmbeddedImage],
) -> bytes:
    """渲染 PNG 并把内嵌图片合成到对应位置。

    复现 ``PyMuPdfBackend.get_pixmap_bytes`` 的坐标布局流程（``_get_replay``）：计算内容
    包围盒、确定最终页面、得到 CAD→页面坐标的变换矩阵，把记录回放到 fitz 页面之后、
    光栅化之前，将内嵌图片按 OLE2FRAME 的世界坐标包围盒变换到页面坐标插入，使嵌入图片
    与矢量内容一起渲染，不再只是灰矩形占位。
    """
    top_origin = True
    player = backend.player()
    render_box = player.bbox()
    # OLE2FRAME 是 2D 实体（z=0），ezdxf 的 draw_ole2frame_entity 用 3D 的 is_empty 判断
    # （z 方向尺寸为 0）误判为空、不画灰矩形，故 player.bbox() 不含 OLE 区域。这里把图片
    # 包围盒并入 render_box，否则图片会落在页面之外被裁剪掉。
    for image in images:
        render_box.extend((image.corner_min, image.corner_max))
    output_layout = layout_module.Layout(render_box, flip_y=True)
    final_page = output_layout.get_final_page(page, settings)
    settings = copy.copy(settings)
    settings.output_coordinate_space = pymupdf.get_coordinate_output_space(final_page)
    matrix = output_layout.get_placement_matrix(
        final_page, settings=settings, top_origin=top_origin
    )
    player.transform(matrix)
    render_backend = backend.make_backend(final_page, settings)
    player.replay(render_backend)

    for image in images:
        p_min = matrix.transform(Vec3(image.corner_min.x, image.corner_min.y, 0.0))
        p_max = matrix.transform(Vec3(image.corner_max.x, image.corner_max.y, 0.0))
        rect = fitz.Rect(
            min(p_min.x, p_max.x),
            min(p_min.y, p_max.y),
            max(p_min.x, p_max.x),
            max(p_min.y, p_max.y),
        )
        render_backend.page.insert_image(rect, stream=image.image_bytes)

    pixmap = render_backend.get_pixmap(dpi=dpi)
    return bytes(pixmap.tobytes(output="png"))


def _remap_dimension_geometry_texts(doc: ezdxf.document.Drawing) -> None:
    """重映射 DIMENSION 几何块内的文字实体。

    ezdxf 渲染 DIMENSION 时读的是关联匿名几何块里的 MTEXT/TEXT（由 ODA 转换时写死，
    含 ``%%c`` 控制码与 ``\\f`` 内联字体），**而不是** ``dxf.text``（组码 1 的覆盖），
    因此只改 ``dxf.text`` 不生效——直径尺寸标注的 ``%%c`` 不展开 → 方框。

    这里直接对几何块内的文字实体应用与普通文字相同的重映射链（解码 \\M+、展开
    %%c/%%d/%%p、替换缺字形、剥离内联字体），保证直径/度/正负符号正确渲染。

    另外，带 ``\\S`` 公差堆叠的纯西文文字会显式重指到内置中文字体样式（思源宋体，
    见 :func:`_ensure_cjk_style`），让公差上下偏差与主尺寸数字统一用思源宋体渲染。

    ``\\S`` 本身是分数堆叠（非换行），但这类 MTEXT 的 ``width`` 组码为 0 时，ezdxf
    的 ``defined_width`` 会用 ``estimate_mtext_extents``（走 ``fast_plain_mtext``，
    剥离 ``\\S`` 内联码、把上下偏差当普通字符串起来）来估算换行边界；思源宋体字形比
    等宽字体宽，实际文字宽度超过该低估的边界 → 公差上下偏差被**折到主尺寸数字的下一行**
    （"公差换行"）。故这里除重指样式外，再设一个远大于实际宽度的 ``width`` 关闭自动换行，
    使公差保持紧凑堆叠。
    """
    cjk_style_name: str | None = None
    for layout in doc.layouts:
        for entity in layout:
            if not isinstance(entity, Dimension):
                continue
            block = entity.get_geometry_block()
            if block is None:
                continue
            for block_entity in block:
                if block_entity.dxftype() not in _TEXT_ENTITIES:
                    continue
                raw = block_entity.dxf.get("text", "")
                if not raw:
                    continue
                new = _decode_multibyte_escapes(raw)
                new = _expand_autocad_control_codes_in_text(new)
                for src, dst in _GLYPH_FALLBACKS.items():
                    if src in new:
                        new = new.replace(src, dst)
                new = _INLINE_FONT_RE.sub("", new)
                if new != raw:
                    block_entity.dxf.text = new
                if block_entity.dxftype() == "MTEXT" and "\\S" in new and not _contains_cjk(new):
                    if cjk_style_name is None:
                        cjk_style_name = _ensure_cjk_style(doc)
                    block_entity.dxf.style = cjk_style_name
                    # 关闭自动换行：公差文字很短（直径 + 上下偏差），100×字高远大于
                    # 实际宽度，避免 width=0 时 ezdxf 用低估的估算宽度折行。
                    block_entity.dxf.width = block_entity.dxf.get("char_height", 2.5) * 100.0


def _remap_dimension_properties(doc: ezdxf.document.Drawing) -> None:
    """把 DIMENSION 几何块子实体的 ByBlock 颜色/线宽改成标注实体自身的值。

    ODA 转出的 DIMENSION 几何块内子实体（尺寸线、箭头、文字）颜色与线宽为 ByBlock（0 /
    -2），语义是"继承标注实体"。但 ezdxf 渲染 DIMENSION 时把几何块子实体当**虚拟实体**
    处理（没有块引用上下文），ByBlock 会被解析成布局默认值（颜色 ACI 7 白/黑、线宽
    0.25mm），而不是标注实体自己的 / 图层的值——导致 CTB"使用对象颜色"对标注不生效、
    线宽不认图层设置。

    这里把几何块子实体的 ByBlock 颜色/线宽改为标注实体自身的值（ByLayer 或显式），
    使解析回到正确链（ByLayer → 图层色/图层线宽 / 显式值）。
    """
    for layout in doc.layouts:
        for entity in layout:
            if not isinstance(entity, Dimension):
                continue
            block = entity.get_geometry_block()
            if block is None:
                continue
            dim_color = entity.dxf.color  # 默认 BYLAYER(256)，或显式 ACI，或 BYBLOCK(0)
            dim_lineweight = entity.dxf.lineweight  # 默认 BYLAYER(-1)，或显式线宽
            for block_entity in block:
                if block_entity.dxf.get("color", None) == ezdxf.const.BYBLOCK:
                    block_entity.dxf.color = dim_color
                if block_entity.dxf.get("lineweight", None) == ezdxf.const.LINEWEIGHT_BYBLOCK:
                    block_entity.dxf.lineweight = dim_lineweight


def _remap_leader_dimension_to_graphics(doc: ezdxf.document.Drawing) -> None:
    """把 ODA 转出的「引线标注」DIMENSION 转成块+INSERT，绕过 ezdxf 的直径/半径渲染器。

    ODA File Converter 会把 CAD 里的引线标注（leader annotation，如「防反孔」「重要：这两个
    孔不锁」）转成 DIMENSION 实体：``dimtype = 128（文字用户定位）+ 32（块引用）+ 3/4（直径/
    半径）``，且**缺 ``defpoint2``**（没有直径/半径测量点）。ezdxf 的
    ``DimensionRenderer.dispatch`` 用 ``dimtype & 15`` 归一化后走 Diameter/Radius 渲染器，
    该渲染器按「圆心 = defpoint 与 defpoint4 的中点」画箭头+中心标记，**不渲染
    virtual_entities 里的水平+斜折引线 LINE** → 引线整体缺失（只剩文字）。

    这里把满足判别条件的 DIMENSION 的 virtual_entities（引线 LINE + 箭头 SOLID + 文字
    MTEXT）复制进临时块，再用 INSERT 替换原实体，直接渲染引线+箭头+文字。
    """
    fake: list[tuple[BlockLayout, Dimension]] = []
    for block in doc.blocks:
        for entity in block:
            if (
                isinstance(entity, Dimension)
                and (entity.dxf.dimtype & 128)
                and entity.dxf.get("defpoint2") is None
            ):
                fake.append((block, entity))

    for block, entity in fake:
        try:
            virtual = list(entity.virtual_entities())
        except (AttributeError, ValueError):
            # DIMENSION 构造不完整（缺 text_midpoint 等），无法提取虚拟实体，保留原实体。
            continue
        graphics = [v for v in virtual if v.dxftype() in ("LINE", "SOLID", "MTEXT")]
        if not graphics:
            block.delete_entity(entity)
            continue

        name = f"_cad2image_ldim_{entity.dxf.handle}"
        if name not in doc.blocks:
            new_block = doc.blocks.new(name)
            for graphic in graphics:
                new_block.add_entity(graphic.copy())

        # INSERT 放在原点：块内实体保留 WCS 绝对坐标，渲染位置不变。
        attribs: dict[str, object] = {"layer": entity.dxf.layer}
        color = entity.dxf.get("color", None)
        if color is not None:
            attribs["color"] = color
        block.add_blockref(name, Vec3(0.0, 0.0, 0.0), dxfattribs=attribs)
        block.delete_entity(entity)


def _remap_wide_polyline_to_graphics(doc: ezdxf.document.Drawing) -> None:
    """把带宽度的 LWPOLYLINE（PL 命令画的箭头）展开成 LINE + SOLID。

    ezdxf 1.1.3 的 ``TraceBuilder`` 对「宽度 0→W→0」的带宽度多段线（如坐标指引线箭头：
    细引线 + 末端三角形箭头）生成的带状多边形会退化成零宽、渲染不可见。这里手动按每段
    宽度展开：零宽段画成 LINE，有宽段画成 SOLID（带状填充，末端尖点由重复顶点表达），
    绕过该 bug。含弧段（bulge）的多段线保留原实体，交给 ezdxf 处理。
    """
    targets: list[tuple[BlockLayout, LWPolyline]] = []
    for block in doc.blocks:
        for entity in block:
            if isinstance(entity, LWPolyline) and entity.has_width:
                targets.append((block, entity))

    for block, entity in targets:
        points = list(entity.lwpoints)  # (x, y, start_width, end_width, bulge)
        if len(points) < 2:
            continue
        if any(pt[4] != 0.0 for pt in points):
            continue
        const_width = entity.dxf.get("const_width", None)
        attribs: dict[str, object] = {"layer": entity.dxf.layer}
        for i in range(len(points) - 1):
            x0, y0, start_w, end_w, _ = points[i]
            x1, y1 = points[i + 1][0], points[i + 1][1]
            if const_width:
                start_w = end_w = float(const_width)
            p0 = Vec2(x0, y0)
            p1 = Vec2(x1, y1)
            if start_w == 0.0 and end_w == 0.0:
                block.add_line(p0, p1, dxfattribs=attribs)
                continue
            direction = p1 - p0
            length = direction.magnitude
            if length < 1e-9:
                continue
            normal = Vec2(-direction.y / length, direction.x / length)
            left0 = p0 + normal * (start_w / 2.0)
            right0 = p0 - normal * (start_w / 2.0)
            left1 = p1 + normal * (end_w / 2.0)
            right1 = p1 - normal * (end_w / 2.0)
            block.add_solid([left0, right0, left1, right1], dxfattribs=attribs)
        block.delete_entity(entity)


def _remap_degenerate_splines_to_graphics(doc: ezdxf.document.Drawing) -> None:
    """把无法构造曲线的 SPLINE 退化为控制点折线（LWPolyline）。

    ODA File Converter 等工具会输出 ezdxf 无法构造的 SPLINE：
    - degree 超出 C 扩展上限（实测 ``Basis`` 阶数上限 11，即 degree≤10；真实图纸里
      degree=11 的 11 次 Bézier 形直线样条抛 "invalid order"）；
    - degree≤0、控制点数少于阶数（DXFValueError）；
    - knot 向量全零（零跨度，构造时除零 ZeroDivisionError）。

    这些实体大多带 linear 标志（flags bit 16，控制点间直线连接），本质就是控制点
    折线，退化为 LWPolyline 是忠实呈现；其余坏数据按控制多边形退化呈现（与
    ``bbox.extents(fast=True)`` 同语义），保证几何可见而非整图跳过。

    控制点少于 2 个的 SPLINE 无法退化，保留原样交由 :class:`_SafeFrontend` 在渲染
    时跳过并告警。
    """
    targets: list[tuple[BlockLayout, Spline]] = []
    for block in doc.blocks:
        for entity in block:
            if not isinstance(entity, Spline) or len(entity.control_points) < 2:
                continue
            try:
                make_path(entity)
            except (ValueError, TypeError, ZeroDivisionError):
                targets.append((block, entity))

    for block, entity in targets:
        attribs: dict[str, object] = {
            "layer": entity.dxf.layer,
            "color": entity.dxf.color,
            "linetype": entity.dxf.linetype,
        }
        polyline = block.add_lwpolyline(
            [(float(p[0]), float(p[1])) for p in entity.control_points], dxfattribs=attribs
        )
        polyline.closed = entity.closed
        block.delete_entity(entity)


def _clear_mleader_proxy_graphics(doc: ezdxf.document.Drawing) -> None:
    """清除 MULTILEADER 实体的代理图形（proxy graphic），强制走原生渲染。

    ODA File Converter 转出的 MULTILEADER 代理图形把字体硬编码为 Windows 字体名
    （如 ``simsun.ttc``，一个 TTC 集合）。ezdxf 渲染 MULTILEADER 时，其
    ``__virtual_entities__`` 无论全局代理图形策略如何，都会**优先**用代理图形
    （``virtual_entities(proxy_graphic=True)``），而代理图形里解析出的 TEXT 样式名是
    ``simsun.ttc``——该 .ttc 不被字体管理器索引、无法命中 → 回退默认字体 → 中文变方框。

    清除代理图形后，``virtual_entities`` 回落到原生 RenderEngine，文本改用真实的
    文字样式（已在 :func:`_remap_text_style_fonts` 中映射到内置中文字体），中文正常。
    """
    for layout in doc.layouts:
        for entity in layout:
            if entity.dxftype() == "MULTILEADER":
                entity.proxy_graphic = None
    for block in doc.blocks:
        for entity in block:
            if entity.dxftype() == "MULTILEADER":
                entity.proxy_graphic = None


def _remap_mleader_properties(doc: ezdxf.document.Drawing) -> None:
    """把 MULTILEADER 引线/箭头/块内容的 ByBlock 颜色/线宽改回引线实体自身值。

    ODA 转出的 MULTILEADER 的 CONTEXT_DATA 里，引线（leader line）与箭头块的颜色为
    ByBlock(0)，引线的线宽（``leader_lineweight``）也是 ByBlock(-2)。ezdxf 渲染时这些
    虚拟实体被解析成布局默认值（颜色 ACI 7、线宽 0.25mm），而非引线实体的颜色 / 图层
    颜色 / 图层线宽 → 引线颜色与线宽都不随图层 / CTB 变化。这里把 ByBlock 改成引线实体
    的 ``dxf.color`` 与 ``dxf.lineweight``（默认 ByLayer）。
    """
    for layout in doc.layouts:
        for entity in layout:
            if not isinstance(entity, MultiLeader):
                continue
            target_color = ezdxf.colors.encode_raw_color(entity.dxf.color)  # 默认 BYLAYER(256)
            for leader in entity.context.leaders:
                for line in leader.lines:
                    if line.color == ezdxf.colors.BY_BLOCK_RAW_VALUE:
                        line.color = target_color
            block = entity.context.block
            if block is not None and block.color == ezdxf.colors.BY_BLOCK_RAW_VALUE:
                block.color = target_color
            if entity.dxf.get("leader_lineweight", None) == ezdxf.const.LINEWEIGHT_BYBLOCK:
                entity.dxf.leader_lineweight = entity.dxf.lineweight  # 默认 BYLAYER(-1)


def _iter_mleaders(doc: ezdxf.document.Drawing) -> Iterator[MultiLeader]:
    """遍历文档内所有 MULTILEADER 实体，覆盖模型/图纸空间与块定义。

    与 :func:`_iter_text_entities` 同理：MULTILEADER 也可能存在于块定义（如标题栏、
    图框），只遍历 ``doc.layouts`` 会漏掉块内引线文字。
    """
    for block in doc.blocks:
        for entity in block:
            if isinstance(entity, MultiLeader):
                yield entity


def _scale_text_heights(doc: ezdxf.document.Drawing, factor: float) -> None:
    """把所有文字实体的高度统一乘以 ``factor``（全局文字缩放）。

    覆盖 TEXT/ATTRIB/ATTDEF 的 ``dxf.height``、MTEXT 的 ``dxf.char_height``（含
    DIMENSION 几何块内的尺寸文字，因其匿名块在 ``doc.blocks`` 里），以及 MULTILEADER
    内容的 ``context.char_height``。MTEXT 内联相对高度 ``\\H<factor>x``（带 x 后缀）随
    基础高度缩放、无需单独处理；绝对高度 ``\\H<height>;`` 极罕见，暂不处理。

    Args:
        doc: 已重映射的 DXF 文档。
        factor: 缩放系数（> 0）。等于 1.0 时直接返回。
    """
    if abs(factor - 1.0) < 1e-9:
        return
    for entity in _iter_text_entities(doc):
        if entity.dxftype() == "MTEXT":
            char_height = entity.dxf.get("char_height")
            if char_height:
                entity.dxf.char_height = char_height * factor
        else:  # TEXT / ATTRIB / ATTDEF
            height = entity.dxf.get("height")
            if height:
                entity.dxf.height = height * factor
    for entity in _iter_mleaders(doc):
        char_height = entity.context.char_height
        if char_height:
            entity.context.char_height = char_height * factor


def _remap_mleader_text(doc: ezdxf.document.Drawing) -> None:
    """重映射 MULTILEADER 内容 MTEXT 的字体/控制码，与普通文字走同一重映射链。

    ezdxf 渲染 MULTILEADER 时，其内容来自 ``context.mtext.default_content``（组码 304）
    并经由 ``make_mtext`` 转成普通 MTEXT 交给文字渲染器。ODA 转出的引线内容常带内联字体
    （``\\fFangSong`` / ``\\fISOCPEUR``）与 AutoCAD 控制码（``%%c`` 直径等），而现有的
    文字级重映射函数（``_iter_text_entities``）只处理 TEXT/MTEXT/ATTRIB/ATTDEF，**不覆盖
    引线内容**——导致引线文字里的中文（内联 FangSong 命中失败 → 回退默认字体）变方框、
    直径符号 ``%%c`` 不展开（原样渲染成 "%c"）。

    这里把引线内容也解码 \\M+、展开 %%c/%%d/%%p、替换缺字形、剥离内联字体；并对含中文
    但样式非中文字体的引线内容，把其样式句柄（``style_handle``）重指到内置中文字体样式，
    与 :func:`_remap_cjk_text_styles` 对普通文字的处理对齐。
    """
    cjk_style = doc.styles.get(_ensure_cjk_style(doc))
    cjk_handle = cjk_style.dxf.handle if cjk_style is not None else "0"
    for entity in _iter_mleaders(doc):
        mtext_data = entity.context.mtext
        if mtext_data is None:
            continue
        raw = mtext_data.default_content
        if not raw:
            continue
        new = _decode_multibyte_escapes(raw)
        new = _expand_autocad_control_codes_in_text(new)
        for src, dst in _GLYPH_FALLBACKS.items():
            if src in new:
                new = new.replace(src, dst)
        new = _INLINE_FONT_RE.sub("", new)
        if new != raw:
            mtext_data.default_content = new
        if _contains_cjk(new):
            style = doc.entitydb.get(mtext_data.style_handle)
            font = style.dxf.get("font", "") if style is not None else ""
            if font != _OPEN_CJK_FONT and cjk_handle:
                mtext_data.style_handle = cjk_handle


def _strip_tolerance_formatting(text: str) -> str:
    """剥离 TOLERANCE 单元格里的内联字体/MTEXT 格式码与花括号，得到纯文本。"""
    text = _INLINE_FONT_RE.sub("", text)
    text = re.sub(r"\\[A-Za-z][^;]*;", "", text)
    return text.replace("{", "").replace("}", "")


def _convert_tolerance_cell(raw: str) -> str:
    """把 TOLERANCE 单个单元格的原始文本转换为可渲染文本。

    展开 GDT 符号（``\\Fgdt;X`` → Unicode 形位公差符号，缺字形时用
    :data:`_GDT_FALLBACKS` 近似）、剥离内联字体与其它 MTEXT 格式码、去掉包裹的
    花括号，得到纯文本内容。
    """
    text = _GDT_FONT_RE.sub(lambda m: _GDT_SYMBOLS.get(m.group(1).lower(), m.group(0)), raw)
    for src, dst in _GDT_FALLBACKS.items():
        text = text.replace(src, dst)
    return _strip_tolerance_formatting(text)


def _split_tolerance_cell_gdt(raw: str) -> list[tuple[str, bool]]:
    """把单个 TOLERANCE 单元格拆成 ``(text, is_gdt)`` 片段，供 GDT 字体优先渲染。

    匹配 ``\\Fgdt;X`` 符号片段并保留字母 X（标准 GDT 字体里 X 的字符码即该形位公差
    符号，见 :data:`_GDT_FONT_FILENAMES` 说明），标记 ``is_gdt=True``；其余文字
    （公差值、基准字母等）作为普通片段。普通片段同样剥离内联字体/格式码/花括号。
    """
    segments: list[tuple[str, bool]] = []
    pos = 0
    for match in _GDT_FONT_RE.finditer(raw):
        if match.start() > pos:
            plain = _strip_tolerance_formatting(raw[pos:match.start()])
            if plain:
                segments.append((plain, False))
        segments.append((match.group(1), True))
        pos = match.end()
    if pos < len(raw):
        plain = _strip_tolerance_formatting(raw[pos:])
        if plain:
            segments.append((plain, False))
    return segments


def _parse_tolerance_content(content: str) -> list[str]:
    """把 TOLERANCE 内容按 ``%%v`` 分隔成单元格，丢弃空单元格。

    AutoCAD 的 TOLERANCE 编辑对话框会在内容里追加多余的 ``%%v``（仅用于对话框回填，
    不参与实际渲染，见 ObjectARX AcDbFcf::setText 说明），这里直接丢弃空单元格，得到
    实际的形位公差框格序列（首格符号、次格公差值、后续各格基准字母）。
    """
    return [_convert_tolerance_cell(cell) for cell in content.split("%%v") if cell.strip()]


def _find_gdt_font(font_dir: str) -> str | None:
    """在随包 ``fonts/`` 与用户 ``--font-dir`` 里查找 GDT 符号字体，返回文件名或 ``None``。

    只做文件系统查找（大小写不敏感，见 :data:`_GDT_FONT_FILENAMES`）；字体扫描由
    :func:`_configure_fonts` 在渲染前统一完成，这里不重复 ``scan_folder``（避免并发
    渲染时的线程安全问题）。
    """
    directories = [_bundled_font_dir()]
    if font_dir:
        directories.append(Path(font_dir))
    for directory in directories:
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_file() and entry.name.lower() in _GDT_FONT_FILENAMES:
                return entry.name
    return None


def _ensure_gdt_style(doc: ezdxf.document.Drawing, gdt_font: str) -> str:
    """返回一个指向 GDT 符号字体的文字样式名，不存在则创建。

    用于 TOLERANCE 里 ``\\Fgdt;X`` 片段：样式 font 指向 GDT 字体，字母 X 渲染为该字体
    的形位公差符号。优先复用已指向该字体的既有样式，避免重复创建。
    """
    for style in doc.styles:
        if style.dxf.get("font", "").lower() == gdt_font.lower():
            return str(style.dxf.name)
    name = "_cad2image_gdt"
    doc.styles.add(name, font=gdt_font)
    return name


def _remap_tolerance_to_graphics(doc: ezdxf.document.Drawing, font_dir: str = "") -> None:
    """把 TOLERANCE（形位公差）实体转换为 ezdxf 可渲染的图形。

    ezdxf 1.1.3 的 drawing 前端**不支持 TOLERANCE**：它既不在派发表里，也不实现
    ``__virtual_entities__`` 协议，最终走 ``skip_entity`` 被整体丢弃 → 图纸上的同心度/
    形位公差框（含基准框）全部缺失。

    这里把每个 TOLERANCE 解析成框格序列（符号/公差值/基准），量取各格文字宽度后画成
    矩形框 + 分隔竖线 + 居中文字，放进一个临时块，再用带旋转角的 INSERT 替换原实体。
    这样既支持水平也支持垂直（``x_axis_vector`` 决定方向）的形位公差框，且 PNG/SVG
    后端通用。

    GDT 符号渲染有两种策略：若在项目 ``fonts/`` 或 ``font_dir`` 里检测到 GDT 符号字体
    （见 :func:`_find_gdt_font`），则保留 ``\\Fgdt;X`` 的字母 X 用该字体直接渲染，得到
    精确矢量符号；否则展开为 Unicode 字符（缺字形时用近似符号，见
    :func:`_parse_tolerance_content`）。

    Args:
        doc: 源 DXF 文档。
        font_dir: 附加字体目录，用于查找 GDT 符号字体（空字符串表示只查项目 ``fonts/``）。
    """
    tolerances: list[tuple[BlockLayout, DXFGraphic]] = []
    for block in doc.blocks:
        for entity in block:
            if entity.dxftype() == "TOLERANCE":
                tolerances.append((block, entity))

    if not tolerances:
        return

    gdt_font = _find_gdt_font(font_dir)
    gdt_face = None
    if gdt_font:
        face = ezdxf_fonts.font_manager.get_font_face(gdt_font)
        if face is not None and face.filename.lower() == gdt_font.lower():
            gdt_face = face
        else:
            # 字体文件存在但未被扫描进字体管理器（回退 arial），降级到 Unicode 展开。
            gdt_font = None
    gdt_style_name = _ensure_gdt_style(doc, gdt_font) if gdt_font else None
    cjk_style_name = _ensure_cjk_style(doc)
    cjk_face = ezdxf_fonts.font_manager.get_font_face(_OPEN_CJK_FONT)
    renderer = UnifiedTextRenderer()

    for block, entity in tolerances:
        content = entity.dxf.get("content", "")
        if gdt_style_name:
            # 每个 cell 是 [(text, style_name), ...] 片段：GDT 符号用 gdt 样式、其余用 cjk 样式。
            cells = [
                [(text, gdt_style_name if is_gdt else cjk_style_name)
                 for text, is_gdt in _split_tolerance_cell_gdt(cell)]
                for cell in content.split("%%v") if cell.strip()
            ]
        else:
            cells = [[(text, cjk_style_name)] for text in _parse_tolerance_content(content)]
        if not cells:
            block.delete_entity(entity)
            continue
        text_height = _tolerance_text_height(doc, entity)
        gap = text_height * 0.5  # 每格左右留白
        box_height = text_height * 2.0  # 形位公差框高约为字高 2 倍

        cell_widths: list[float] = []
        segment_widths: list[list[float]] = []
        for cell in cells:
            widths = [
                renderer.get_text_line_width(
                    text,
                    gdt_face if (gdt_style_name and style == gdt_style_name) else cjk_face,  # type: ignore[arg-type]
                    text_height,
                )
                for text, style in cell
            ]
            segment_widths.append(widths)
            cell_widths.append(sum(widths) + gap * 2.0)

        block_name = _build_tolerance_block(
            doc, entity, cells, segment_widths, cell_widths, box_height, text_height, gap
        )
        direction = entity.dxf.get("x_axis_vector", (1.0, 0.0, 0.0))
        angle = math.degrees(math.atan2(direction[1], direction[0]))
        insert = Vec3(entity.dxf.insert)
        attribs: dict[str, object] = {
            "rotation": angle,
            "layer": entity.dxf.layer,
        }
        block.add_blockref(block_name, insert, dxfattribs=attribs)
        block.delete_entity(entity)


def _tolerance_text_height(doc: ezdxf.document.Drawing, entity: DXFGraphic) -> float:
    """读取 TOLERANCE 的文字高度（DIMTXT × DIMSCALE）。

    AutoCAD 用 ``TOLERANCE``（AcDbFcf）创建形位公差时，会把创建时刻的 DIMSTYLE 变量
    覆盖（DIMTXT 组码 140、DIMSCALE 组码 40）以 XDATA 形式挂在实体上（应用名
    ``ACAD``、字符串 ``DSTYLE``）。这些覆盖值才是形位公差框的真实大小参数；实体
    ``dimstyle`` 指向的样式值只是样式默认值，当图纸经过整体缩放时二者相差数倍。

    DIMSCALE 是 AutoCAD 应用于所有标注大小变量（DIMTXT/DIMASZ/DIMGAP…）的全局比例
    因子：形位公差框的实际显示高度是 DIMTXT × DIMSCALE（如 dimtxt=2.5、dimscale=6
    的图纸显示 15.0）。故按有效 DIMTXT × 有效 DIMSCALE 计算——两项独立取值：优先
    XDATA 覆盖，读不到回退样式值，最终默认 DIMTXT=2.5、DIMSCALE=1.0；DIMSCALE<=0
    视为 1（对应 AutoCAD "自动缩放" 在模型空间等效 1 的语义）。
    """
    dimtxt_override, dimscale_override = _read_tolerance_dstyle_overrides(entity)
    dimstyle_name = entity.dxf.get("dimstyle", "")
    dimstyle = doc.dimstyles.get(dimstyle_name) if dimstyle_name else None

    if dimtxt_override is not None:
        dimtxt = dimtxt_override
    else:
        dimtxt = 2.5
        if dimstyle is not None:
            value = dimstyle.dxf.get("dimtxt", None)
            if value and value > 0:
                dimtxt = float(value)

    if dimscale_override is not None:
        dimscale = dimscale_override
    else:
        dimscale = 1.0
        if dimstyle is not None:
            value = dimstyle.dxf.get("dimscale", None)
            if value and value > 0:
                dimscale = float(value)

    if dimscale <= 0:
        dimscale = 1.0
    return dimtxt * dimscale


def _read_tolerance_dstyle_overrides(entity: DXFGraphic) -> tuple[float | None, float | None]:
    """从 TOLERANCE 实体的 XDATA 读 DSTYLE 覆盖（DIMTXT 组码 140、DIMSCALE 组码 40）。

    XDATA 结构（AutoCAD ``AcDbFcf`` 的 DSTYLE 覆盖）：组码-值对成对出现，
    ``(1000 "DSTYLE") (1002 "{") (1070 <组码>) (1040 <实数值>) ... (1002 "}")``。

    Returns:
        ``(dimtxt 覆盖, dimscale 覆盖)``；无对应覆盖的项为 ``None``。
    """
    dimtxt: float | None = None
    dimscale: float | None = None
    try:
        if not entity.has_xdata("ACAD"):
            return None, None
        tags = list(entity.get_xdata("ACAD"))
        for i, tag in enumerate(tags):
            if tag.code != 1070 or i + 1 >= len(tags):
                continue
            next_tag = tags[i + 1]
            if next_tag.code not in (1040, 1071):
                continue
            value = float(next_tag.value)
            if tag.value == 140 and value > 0:
                dimtxt = value
            elif tag.value == 40 and value > 0:
                dimscale = value
    except (AttributeError, TypeError, ValueError):
        return dimtxt, dimscale
    return dimtxt, dimscale


def _build_tolerance_block(
    doc: ezdxf.document.Drawing,
    entity: DXFGraphic,
    cells: list[list[tuple[str, str]]],
    segment_widths: list[list[float]],
    cell_widths: list[float],
    box_height: float,
    text_height: float,
    gap: float,
) -> str:
    """构建形位公差框块，返回块名。

    块内局部坐标约定：insert 点是框的**文字方向起点 + 框高方向中线**（AutoCAD 的
    TOLERANCE 插入点语义——引线/箭头的中线与框的垂直中线对齐，而非框左下角）。故：

        - 文字方向（+X）：框从 ``0`` 到 ``total_width``（insert 是起点）。
        - 框高方向（+Y）：框在 ``y=0`` 两侧对称（``±box_height/2``），中线与引线对齐。

    ``cells`` 每格是 ``(text, style_name)`` 片段列表（GDT 符号用 gdt 样式、普通文字用
    cjk 样式），``segment_widths`` 对应每段宽度，用于片段整体居中排版。

    块内实体：
        - 矩形框四条边（LINE）
        - 单元格之间的分隔竖线（LINE）
        - 每格居中文字（TEXT；每格可能含多个片段，从左到右排布、整体居中）
    最终由调用方以 ``x_axis_vector`` 的角度旋转 INSERT，实现水平/垂直框。
    """
    name = f"_cad2image_tol_{entity.dxf.handle}"
    if name in doc.blocks:
        return name
    block = doc.blocks.new(name)
    total_width = sum(cell_widths)
    half_height = box_height / 2.0

    # 框线：下、上、左、右（上下对称，中线在 y=0）
    block.add_line((0, -half_height), (total_width, -half_height))
    block.add_line((0, half_height), (total_width, half_height))
    block.add_line((0, -half_height), (0, half_height))
    block.add_line((total_width, -half_height), (total_width, half_height))

    # 分隔竖线
    x = 0.0
    for i, width in enumerate(cell_widths):
        x += width
        if i < len(cell_widths) - 1:
            block.add_line((x, -half_height), (x, half_height))

    # 每格居中文字（中线在 y=0）；每格片段从左到右排布、整体居中。
    x = 0.0
    for cell, seg_widths, cell_width in zip(cells, segment_widths, cell_widths):
        content_width = sum(seg_widths)
        seg_x = x + (cell_width - content_width) / 2.0
        for (text, style_name), seg_width in zip(cell, seg_widths):
            text_entity = block.add_text(
                text, dxfattribs={"style": style_name, "height": text_height}
            )
            text_entity.set_placement(
                (seg_x + seg_width / 2.0, 0.0), align=TextEntityAlignment.MIDDLE_CENTER
            )
            seg_x += seg_width
        x += cell_width

    return name


def _decode_multibyte_escapes(text: str) -> str:
    """把 ODA 的多字节转义 ``\\M+nXXXX`` 解码为 Unicode 汉字。

    ODA File Converter 在 Linux 上处理 CAD2000 老版本 DWG 时，中文文本会以
    ``\\M+5XXXX`` 形式输出 GBK 字节（``5`` 为字节数前缀，``XXXX`` 是 GBK 双字节
    的十六进制）。ezdxf 的 MTEXT 解析器不识别 ``M`` 转义，会原样渲染成乱码。
    这里在渲染前把转义解码为真正的汉字。

    Args:
        text: 含 ``\\M+XXXX`` 转义的原始文本。

    Returns:
        解码后的文本；无法解码的转义原样保留。
    """

    def replace(match: re.Match[str]) -> str:
        hexstr = match.group(1)
        if len(hexstr) == 5 and hexstr[0] in "0123456789":
            hexstr = hexstr[1:]  # 去掉 ODA 的字节数前缀
        try:
            return bytes.fromhex(hexstr).decode("gbk")
        except (ValueError, UnicodeDecodeError):
            return match.group(0)

    return _M_PLUS_ESCAPE_RE.sub(replace, text)


def _decode_multibyte_text(doc: ezdxf.document.Drawing) -> None:
    """解码文档内所有文字实体的多字节转义（见 :func:`_decode_multibyte_escapes`）。"""
    for entity in _iter_text_entities(doc):
        raw = entity.dxf.get("text", "")
        if not raw:
            continue
        decoded = _decode_multibyte_escapes(raw)
        if decoded != raw:
            entity.dxf.text = decoded


def _remap_missing_glyphs(doc: ezdxf.document.Drawing) -> None:
    """把内置字体缺少字形、或字形宽度异常的符号替换为视觉等价的有字形符号。

    思源宋体缺少直径符号 U+2300（渲染成 .notdef 方框），且 U+2205（∅）虽存在但是全宽
    字形、会让尺寸标注文字比 CAD 原图窄字体宽出 6%~43%。二者都替换为宽度更接近的
    U+00D8（Ø）。映射表见模块级 ``_GLYPH_FALLBACKS``。
    """
    for entity in _iter_text_entities(doc):
        raw = entity.dxf.get("text", "")
        if not raw:
            continue
        new = raw
        for src, dst in _GLYPH_FALLBACKS.items():
            if src in new:
                new = new.replace(src, dst)
        if new != raw:
            entity.dxf.text = new


def _expand_autocad_control_codes_in_text(text: str) -> str:
    """展开单段文本里的 AutoCAD 控制码与 Unicode 转义。

    - ``\\U+XXXX`` → 对应 Unicode 字符（如 ``\\U+00B0`` → °，ODA 转出的角度符号）
    - ``%%c`` → Ø（U+00D8）、``%%d`` → °（U+00B0）、``%%p`` → ±（U+00B1）、``%%%`` → ``%``

    ezdxf 不解析这些控制码/转义、会原样渲染成 "%c" / "\\U+00B0" 之类，故渲染前统一展开
    为内置字体实际包含的字形（宋体缺 U+2300，用有字形的 U+00D8）。
    """
    text = _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)

    def repl(match: re.Match[str]) -> str:
        code = match.group(0)[2:]
        if code == "%":
            return "%"
        return _AUTOCAD_CONTROL_MAP[code.lower()]

    return _AUTOCAD_CONTROL_RE.sub(repl, text)


def _expand_autocad_control_codes(doc: ezdxf.document.Drawing) -> None:
    """展开文档内所有文字实体的 AutoCAD 控制码（见 :func:`_expand_autocad_control_codes_in_text`）。"""
    for entity in _iter_text_entities(doc):
        raw = entity.dxf.get("text", "")
        if not raw or ("%%" not in raw and "\\U+" not in raw):
            continue
        new = _expand_autocad_control_codes_in_text(raw)
        if new != raw:
            entity.dxf.text = new


def _validate_ctb(ctb: str) -> str:
    """校验 CTB 打印样式表路径，缺文件时 fail-fast。"""
    if not ctb:
        return ""
    path = Path(ctb)
    if not path.is_file():
        raise FileNotFoundError(f"CTB 打印样式表不存在：{path}")
    return str(path)


def _build_render_settings(options: RenderOptions) -> layout_module.Settings:
    """构建传给 ``get_pixmap_bytes``/``get_string`` 的布局设置。

    相对线宽策略的 ``[min_stroke_width, max_stroke_width]`` 区间在此可配，
    用于控制线宽随页面缩放的粗细范围。
    """
    return layout_module.Settings(
        max_stroke_width=options.relative_max_stroke_width,
        min_stroke_width=options.relative_min_stroke_width,
    )


# 绝对线宽自动缩放的锚定值：在长边 2048px（_AUTO_LW_REFERENCE_RESOLUTION）的目标分辨率下，
# 0.3mm 线宽恒等于 2px；其它分辨率按比例线性换算（4K 长边时 0.3mm → 4px），使同一张图
# 在不同分辨率下线宽占图面的比例保持一致。
_AUTO_LW_REFERENCE_MM = 0.3
_AUTO_LW_REFERENCE_PX = 2.0
_AUTO_LW_REFERENCE_RESOLUTION = 2048


def _safe_layout_extents(dxf_layout: Layout, *, fast: bool = True) -> BoundingBox2d:
    """计算布局包围盒，容忍个别几何数据非法的实体（退化 SPLINE 等）。

    ``bbox.extents`` 对曲线实体走 ``make_path`` 构造路径，退化 SPLINE 等坏数据会抛
    ValueError/ZeroDivisionError（见 :class:`_SafeFrontend`）。先整图计算（正常图纸
    零开销），失败时退化为逐实体计算并跳过坏实体，保证其余实体仍能确定范围。跳过
    粒度是布局顶层实体：坏曲线嵌在 INSERT 内时整个 INSERT 的范围会被放弃。

    Args:
        dxf_layout: 要计算包围盒的布局。
        fast: 传给 ``bbox.extents`` 的 ``fast`` 参数（Bézier 用控制点近似）。

    Returns:
        布局包围盒；全部实体都非法时返回空盒（``has_data`` 为 False）。
    """
    box = BoundingBox2d()
    try:
        box.extend(bbox.extents(dxf_layout, fast=fast))
        return box
    except (ValueError, TypeError, ZeroDivisionError):
        pass
    skipped = 0
    for entity in dxf_layout:
        try:
            box.extend(bbox.extents([entity], fast=fast))
        except (ValueError, TypeError, ZeroDivisionError):
            skipped += 1
    if skipped:
        _LOGGER.warning("跳过 %d 个无法计算包围盒的实体（几何数据非法）", skipped)
    return box


def _auto_lineweight_scaling(options: RenderOptions, dpi: int) -> float:
    """按实际输出像素密度推导 ``lineweight_scaling``（绝对线宽策略），让锚定线宽恒等固定像素。

    绝对线宽下屏幕线宽（px）为 ``线宽mm × scaling × dpi / 25.4``。按锚定线宽
    （``_AUTO_LW_REFERENCE_MM``=0.3mm）反解：

    - ``--resolution`` 模式（目标长边像素，跨图尺寸归一化）：令 0.3mm 在
      ``_AUTO_LW_REFERENCE_RESOLUTION``（2048px）长边输出上恒等于
      ``_AUTO_LW_REFERENCE_PX``（2px），其它分辨率按比例缩放。此时
      ``scaling = ref_px × (resolution/2048) × 25.4 / (ref_mm × dpi)``，
      最终像素宽 ``px = 线宽mm / 0.3 × 2px × (resolution/2048)``——与图纸内容
      尺寸、页面余量都无关，小零件与大尺寸零件得到完全一致的线宽像素。
    - ``--dpi`` 模式：令 0.3mm 恒等于 2px，``scaling = ref_px × 25.4 / (ref_mm × dpi)``。

    两种模式下 ``options.lineweight_scaling`` 都作为自动结果的整体倍率（默认 1.0）：
    调大它可在保持线宽真实比例与跨图一致性的前提下整体加粗（如 1.5 → 0.3mm 恒等 3px，
    让 0.13/0.25/0.4/0.5mm 等常规线宽在 2K 图上粗细区分更明显）。

    必须在渲染出实际内容、算出最终 ``dpi`` 之后计算：``dpi`` 也是由实际渲染内容
    包围盒（``player.bbox()``）反推的（``--resolution`` 模式下 ``dpi = resolution ×
    25.4 / 内容长边``），因此公式里的内容尺寸项与 dpi 精确抵消。此前用绘制前
    ``bbox.extents`` 估算内容尺寸，会因 invisible/关闭图层实体与 MTEXT 宽度估算把
    内容长边高估数倍～数十倍，导致那些图纸的线宽被等比放大几倍到几十倍。

    Args:
        options: 渲染参数（读取 ``resolution`` 与倍率 ``lineweight_scaling``）。
        dpi: 最终光栅化 DPI（``_resolve_dpi`` 的返回值，已含像素上限钳制）。

    Returns:
        传给 ``Configuration.lineweight_scaling`` 的缩放系数。
    """
    if dpi <= 0:
        return options.lineweight_scaling
    reference_px = _AUTO_LW_REFERENCE_PX
    if options.resolution is not None:
        reference_px *= options.resolution / _AUTO_LW_REFERENCE_RESOLUTION
    return options.lineweight_scaling * reference_px * 25.4 / (_AUTO_LW_REFERENCE_MM * dpi)


def _normalize_svg_encoding(svg_string: str) -> str:
    """把 SVG XML 声明中的编码归一化为 utf-8。

    ezdxf 在中文 Windows 上可能产出 ``encoding='cp936'`` 的声明，与后续以
    utf-8 写盘不一致，这里统一改写为 utf-8。
    """
    return _XML_ENCODING_RE.sub(r"\1'utf-8'", svg_string, count=1)


def _select_layout(doc: ezdxf.document.Drawing, layout_name: str | None) -> Layout:
    """选择要渲染的布局：``None`` 表示模型空间，否则按名称查找。"""
    if layout_name is None:
        return doc.modelspace()
    try:
        return doc.layout(layout_name)
    except KeyError as exc:
        available = [layout.name for layout in doc.layouts]
        raise ValueError(f"布局 '{layout_name}' 不存在，可用布局：{available}") from exc


def _content_size_mm(
    options: RenderOptions,
    content_bbox: BoundingBox2d | None,
    embedded_images: list[_EmbeddedImage],
) -> tuple[float, float] | None:
    """确定用于像素估算的内容尺寸（宽 mm, 高 mm），无法确定时返回 ``None``。

    显式 ``width_mm/height_mm`` 优先，否则用实际渲染内容包围盒（``content_bbox``）并入
    嵌入图片包围盒。
    """
    if options.width_mm is not None and options.height_mm is not None:
        return float(options.width_mm), float(options.height_mm)
    box = BoundingBox2d()
    if content_bbox is not None and content_bbox.has_data:
        box.extend(content_bbox)
    for image in embedded_images:
        box.extend((image.corner_min, image.corner_max))
    if not box.has_data:
        return None
    return float(box.size.x), float(box.size.y)


def _clamp_dpi(
    dpi: int,
    content_bbox: BoundingBox2d | None,
    embedded_images: list[_EmbeddedImage],
    options: RenderOptions,
) -> int:
    """按输出像素总量上限钳制 dpi，防止超大页面光栅化时 OOM。

    部分图纸把嵌入图片（OLE2FRAME）放大到十几米的物理尺寸，默认 ``dpi=300`` 光栅化会产出
    几十 GB 内存的 pixmap，进程被系统 OOM 杀死（报 ``BrokenProcessPool``）。这里在渲染前
    估算最终页面的像素量（尺寸由 :func:`_content_size_mm` 确定：显式 ``width_mm/height_mm``
    优先，否则用实际渲染内容包围盒 ``player.bbox()`` 并入嵌入图片包围盒）。超过
    ``_MAX_OUTPUT_PIXELS`` 时按比例下调 dpi，只对超大页面生效。

    Args:
        dpi: 用户请求的 DPI。
        content_bbox: 实际渲染内容包围盒（``player.bbox()``）。
        embedded_images: 嵌入图片列表（其包围盒在超大页面场景下主导像素量）。
        options: 渲染参数（读取显式页面尺寸）。

    Returns:
        调整后的 DPI（不超过请求值）。
    """
    size = _content_size_mm(options, content_bbox, embedded_images)
    if size is None:
        return dpi
    width_mm, height_mm = size
    mm_per_inch = 25.4
    pixels = (width_mm * dpi / mm_per_inch) * (height_mm * dpi / mm_per_inch)
    if pixels <= _MAX_OUTPUT_PIXELS:
        return dpi
    # 像素量与 dpi 的平方成正比，按比例下调 dpi 使像素量刚好落在上限内。
    scale = math.sqrt(_MAX_OUTPUT_PIXELS / pixels)
    return max(int(dpi * scale), 1)


def _resolve_dpi(
    options: RenderOptions,
    content_bbox: BoundingBox2d | None,
    embedded_images: list[_EmbeddedImage],
) -> int:
    """计算实际渲染 DPI：``--resolution``（目标长边像素，优先）或 ``--dpi``，再受上限钳制。

    ``--resolution`` 语义：输出图长边固定为指定像素，内部按内容长边换算
    ``dpi = 长边像素 × 25.4 / 内容长边(mm)``，使图大图小输出清晰度一致；未指定
    ``--resolution`` 时退回固定 ``--dpi``。换算结果仍过 :func:`_clamp_dpi` 的像素上限
    保护，防止超大页面 OOM。

    Args:
        options: 渲染参数（读取 ``resolution`` / ``dpi`` 与显式页面尺寸）。
        content_bbox: 实际渲染内容包围盒（``player.bbox()``）。
        embedded_images: 嵌入图片列表。

    Returns:
        最终渲染 DPI。
    """
    dpi = options.dpi
    if options.resolution is not None:
        size = _content_size_mm(options, content_bbox, embedded_images)
        if size is not None:
            max_dim_mm = max(size)
            if max_dim_mm > 0:
                dpi = max(int(options.resolution * 25.4 / max_dim_mm), 1)
    return _clamp_dpi(dpi, content_bbox, embedded_images, options)


def _determine_page(
    dxf_layout: Layout,
    options: RenderOptions,
    content_bbox: BoundingBox2d | None = None,
) -> layout_module.Page:
    """确定渲染页面尺寸。

    优先级：显式 ``width_mm/height_mm`` → 图纸空间页面设置 → 内容包围盒自适应。

    ``content_bbox`` 为实际渲染内容的包围盒（渲染后由 ``player.bbox()`` 得到，已排除
    invisible/隐藏实体），用于内容自适应时计算边距——``bbox.extents`` 会把隐藏的离群
    实体也算进去，导致页面被撑大、图形缩小。
    """
    margins = layout_module.Margins.all(0)
    if options.width_mm is not None and options.height_mm is not None:
        if options.width_mm <= 0 or options.height_mm <= 0:
            raise ValueError(f"页面宽高必须为正数，得到 {options.width_mm} x {options.height_mm}")
        return layout_module.Page(options.width_mm, options.height_mm, layout_module.Units.mm, margins=margins)
    if options.width_mm is not None or options.height_mm is not None:
        raise ValueError("页面宽高（--width / --height）必须同时指定")

    page_from_layout = _page_from_paperspace(dxf_layout)
    if page_from_layout is not None and not options.fit_to_extents:
        return page_from_layout

    return _page_from_extents(dxf_layout, options.margin, content_bbox)


def _page_from_paperspace(dxf_layout: Layout) -> layout_module.Page | None:
    """若为图纸空间且定义了页面尺寸，返回对应 Page，否则返回 ``None``。"""
    if dxf_layout.is_modelspace:
        return None
    dxf_layout_obj = dxf_layout.dxf_layout  # 取底层 DXFLayout
    width = float(dxf_layout_obj.dxf.get("paper_width", 0.0) or 0.0)
    height = float(dxf_layout_obj.dxf.get("paper_height", 0.0) or 0.0)
    if width <= 0 or height <= 0:
        return None
    # ezdxf 1.1.x 的 stub 将参数声明为 Layout，运行时实际接受 DXFLayout。
    return layout_module.Page.from_dxf_layout(dxf_layout_obj)  # type: ignore[arg-type]


def _page_from_extents(
    dxf_layout: Layout,
    margin: float,
    content_bbox: BoundingBox2d | None = None,
) -> layout_module.Page:
    """按布局内容包围盒确定页面，四周留百分比余量。

    ``margin`` 为内容较小边长的百分比（0–100）。页面尺寸置 0，交由 ``get_pixmap_bytes``
    按实际渲染内容（player 的 bbox）自动推导，余量通过 ``Margins`` 表达——这样四周余量
    均匀，且不受 ``bbox.extents`` 与真实渲染内容之间的偏差影响（``bbox.extents`` 会把
    某些实体（如文字）估算得过宽，导致显式页面宽度失真、上下贴边）。

    ``content_bbox`` 为实际渲染内容的包围盒；提供时用它计算边距，避免 ``bbox.extents``
    把 invisible/隐藏的离群实体（如 ODA 转出的辅助线）也算进范围、撑大页面。
    """
    if content_bbox is not None and content_bbox.has_data:
        width = float(content_bbox.size.x)
        height = float(content_bbox.size.y)
    else:
        extents = _safe_layout_extents(dxf_layout)
        if not extents.has_data:
            raise RuntimeError("布局内容为空或包围盒无效，无法确定渲染范围")
        width = float(extents.size.x)
        height = float(extents.size.y)
    if width <= 0 or height <= 0:
        raise RuntimeError("布局内容为空或包围盒无效，无法确定渲染范围")
    margin_size = min(width, height) * margin / 100.0
    return layout_module.Page(
        0.0, 0.0, layout_module.Units.mm, margins=layout_module.Margins.all(margin_size)
    )
