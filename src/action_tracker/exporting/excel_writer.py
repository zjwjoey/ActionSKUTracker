"""导出专用 Excel 写入器，不复用 Master writer，也绝不修改 Master。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping

import openpyxl
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


def write_catalog_xlsx(
    path: Path,
    *,
    headers: list[str],
    rows: Iterable[dict[str, Any]],
    workbook_format: dict[str, Any],
    image_root: Path | None = None,
    embed_images: bool = False,
    image_eligibility: Mapping[str, bool] | None = None,
    preserve_annotations: bool = False,
) -> dict[str, Any]:
    """原子写入单工作表商品清单。调用方负责所有业务校验。"""
    from .repair_rules import clean_review_notes

    materialized = list(rows)
    note_index = headers.index("备注") if "备注" in headers else None
    workbook = openpyxl.Workbook()
    ws = workbook.active
    ws.title = str(workbook_format.get("sheet_name") or "商品全量")
    ws.append(headers)
    for row in materialized:
        # Direct business deliveries can originate from already annotated workbooks.
        values = [row.get(header) for header in headers]
        if not preserve_annotations and note_index is not None:
            note = clean_review_notes(values[note_index], remarks=True, language="zh")
            values[note_index] = clean_review_notes(note, remarks=True, language="es")
        ws.append(values)

    header_cfg = workbook_format.get("header") or {}
    fill = PatternFill("solid", fgColor=str(header_cfg.get("fill") or "1F4E78"))
    font = Font(bold=bool(header_cfg.get("bold", True)), color=str(header_cfg.get("font_color") or "FFFFFF"))
    for cell in ws[1]:
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    ws.freeze_panes = str(workbook_format.get("freeze_panes") or "A2")
    if workbook_format.get("auto_filter", True):
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(materialized) + 1}"

    index = {header: pos + 1 for pos, header in enumerate(headers)}
    text_wrap = set((workbook_format.get("body") or {}).get("wrap_text_columns") or [])
    max_row_height = float((workbook_format.get("body") or {}).get("max_row_height") or 405)
    widths = {
        "图片": 36 if embed_images else 12,
        "编号": 14, "标题": 28, "分类1": 16, "分类2": 18, "规格": 26,
        "折后价": 13, "原价": 13, "单价": 16, "描述": 48, "产品详情": 56,
        "图片链接": 42, "商品链接": 58, "备注": 34,
    }
    for header, col in index.items():
        ws.column_dimensions[get_column_letter(col)].width = widths.get(header, 18)

    price_format = str((workbook_format.get("price") or {}).get("number_format") or "€#,##0.00")
    embedded_count = 0
    missing_count = 0
    missing_skus: list[str] = []
    for row_no in range(2, len(materialized) + 2):
        image_embedded = False
        for header, col in index.items():
            cell = ws.cell(row=row_no, column=col)
            cell.alignment = Alignment(
                vertical="top",
                wrap_text=header in text_wrap,
            )
            if header == "编号" and cell.value is not None:
                cell.number_format = "@"
            elif header in {"折后价", "原价"} and cell.value is not None:
                cell.number_format = price_format
            elif header in {"图片链接", "商品链接"} and cell.value:
                target = str(cell.value)
                # Keep the real URL visible in the cell while also attaching
                # the hyperlink.  Display labels such as “查看商品” hide the
                # source address and make exported lists harder to audit or
                # copy into downstream tools.
                cell.value = target
                cell.hyperlink = target
                cell.style = "Hyperlink"
        if embed_images:
            sku = str(materialized[row_no - 2].get("编号") or "").strip()
            image_path = None
            if image_root and sku:
                # The established derivative cache is PNG, while export-only
                # bundles may deliberately use white-background JPEGs. Keep
                # PNG as the first choice for backward compatibility and
                # accept JPG/JPEG without changing the workbook contract.
                for suffix in (".png", ".jpg", ".jpeg"):
                    candidate = image_root / f"{sku}{suffix}"
                    if candidate.exists():
                        image_path = candidate
                        break
            image_column = index.get("图片")
            eligible = image_eligibility is None or image_eligibility.get(sku, False)
            if image_column and image_path and image_path.exists() and eligible:
                image = ExcelImage(str(image_path))
                image.width = 250
                image.height = 250
                ws.add_image(image, f"{get_column_letter(image_column)}{row_no}")
                image_embedded = True
                embedded_count += 1
            elif image_column:
                missing_count += 1
                if sku:
                    missing_skus.append(sku)
        description_lines = max(
            (_wrapped_line_count(ws.cell(row=row_no, column=index[header]).value, widths[header])
             for header in ("描述", "产品详情", "备注") if header in index),
            default=1,
        )
        text_height = max(20, 15 * description_lines + 4)
        image_height = 190 if image_embedded else 20
        # Image rows must not be compressed by the later text-height pass.
        # If a configured cap is below the image requirement, preserve the
        # image minimum rather than producing an overlapping worksheet.
        ws.row_dimensions[row_no].height = min(max_row_height, max(text_height, image_height, 20))
        if image_embedded:
            ws.row_dimensions[row_no].height = max(ws.row_dimensions[row_no].height, image_height)

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".xlsx", dir=path.parent)
    os.close(fd)
    temp_path = Path(temporary)
    try:
        workbook.save(temp_path)
        temp_path.replace(path)
    finally:
        workbook.close()
        if temp_path.exists():
            temp_path.unlink()
    return {
        "embedded_count": embedded_count,
        "missing_count": missing_count,
        "missing_skus": sorted(set(missing_skus)),
    }


def _wrapped_line_count(value: Any, width: int) -> int:
    """按列宽估算行高，避免描述/详情在常见 Excel 缩放下被截断。"""
    if value is None:
        return 1
    text = str(value)
    if not text:
        return 1
    return sum(max(1, (len(line) + width - 1) // width) for line in text.splitlines() or [""])
