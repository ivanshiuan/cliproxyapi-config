"""Markdown 計畫書 → Word（A4、12 點、標楷體），並轉 PDF 回報頁數。

用法：make proposal-docx  （或 python scripts/build_proposal_docx.py <md> [<out.docx>]）
需要 pandoc；有 LibreOffice 時另輸出 PDF 並印出頁數（申請須知正文上限 30 頁）。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

# A4、上下左右 2 公分邊界
SECT = (
    '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
    '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" '
    'w:header="567" w:footer="567" w:gutter="0"/></w:sectPr>'
)


def _reference_docx(tmp: Path) -> Path:
    ref = tmp / "reference.docx"
    src = tmp / "default.docx"
    subprocess.run(
        ["pandoc", "-o", str(src), "--print-default-data-file", "reference.docx"],
        check=True,
    )
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(ref, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            content = zin.read(item.filename)
            if item.filename == "word/styles.xml":
                xml = content.decode("utf-8")
                # 預設字型：西文 Times New Roman、中文標楷體；12 點；1.5 倍行高
                xml = re.sub(
                    r"<w:rFonts [^>]*/>",
                    '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" '
                    'w:eastAsia="標楷體" w:cs="Times New Roman"/>',
                    xml,
                    count=1,
                )
                xml = re.sub(
                    r"(<w:pPrDefault>\s*<w:pPr>\s*)<w:spacing [^>]*/>",
                    r'\1<w:spacing w:after="120" w:line="360" w:lineRule="auto"/>',
                    xml,
                    count=1,
                )
                content = xml.encode("utf-8")
            elif item.filename == "word/document.xml":
                xml = content.decode("utf-8")
                xml = re.sub(r"<w:sectPr\s*/>|<w:sectPr>.*?</w:sectPr>", SECT, xml, flags=re.S)
                content = xml.encode("utf-8")
            zout.writestr(item, content)
    return ref


def main() -> int:
    md = Path(sys.argv[1] if len(sys.argv) > 1 else "docs/subsidies/moea_rd_layout_proposal.md")
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else md.with_suffix(".docx")
    if shutil.which("pandoc") is None:
        print("需要 pandoc", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        ref = _reference_docx(tmp)
        subprocess.run(
            ["pandoc", str(md), "-f", "markdown", "-o", str(out), f"--reference-doc={ref}"],
            check=True,
        )
        print(f"Word：{out}")
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        if soffice:
            subprocess.run(
                [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(tmp), str(out)],
                check=True,
                capture_output=True,
            )
            pdf = tmp / (out.stem + ".pdf")
            pages = re.search(rb"/Type\s*/Pages\b.*?/Count\s+(\d+)", pdf.read_bytes(), re.S)
            if pages:
                print(f"頁數（LibreOffice 排版，含封面與附件清單）：{int(pages.group(1))}")
            shutil.copy(pdf, out.with_suffix(".pdf"))
            print(f"PDF：{out.with_suffix('.pdf')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
