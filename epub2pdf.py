#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
epub2pdf.py - EPUB 转 PDF 工具（保留目录书签与内嵌跳转链接）

特性
----
* 基于 PyMuPDF 的 EPUB 渲染引擎，转换快，中文排版正常
* 把 EPUB 的 nav / NCX 目录完整写入 PDF 书签，层级不丢
* 自动修复常见 EPUB CSS 笔误（如 font- family），消除渲染告警
* 可选页面尺寸：A4 / A5 / Letter / 跟随原书
* 支持单文件、多文件、整个目录批量转换
* 转换后输出页数、书签条数、文件大小、耗时，便于验收

依赖
----
    pip install pymupdf        # >= 1.24，需支持 EPUB 文档格式

用法
----
    python epub2pdf.py book.epub
    python epub2pdf.py book.epub -o out.pdf
    python epub2pdf.py a.epub b.epub -o 输出目录
    python epub2pdf.py "书籍目录" --paper a4
    python epub2pdf.py book.epub --info
    python epub2pdf.py book.epub --no-fix-css --no-toc

说明
----
默认输出到输入文件同目录、与输入同名的 .pdf。
默认修复 CSS 笔误并保留目录书签，这两项都可用开关关闭。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Callable, Iterable

try:
    import pymupdf as fitz
except ImportError:  # PyMuPDF 旧版本兼容
    try:
        import fitz
    except ImportError:
        sys.exit("缺少依赖 PyMuPDF，请先运行: pip install pymupdf")

# MuPDF 遇到 EPUB 里不规范的 CSS 会向 stderr 刷大量语法告警，
# 本工具已默认修复这类笔误，关闭原始告警让进度输出保持干净。
fitz.TOOLS.mupdf_display_errors(False)


VERSION = "1.0.0"

# 目标纸张尺寸，单位为 pt（1 pt = 1/72 英寸）
PAPER_SIZES = {
    "keep": None,
    "a4": (595, 842),
    "a5": (420, 595),
    "letter": (612, 792),
}

# EPUB 里常见的 CSS 笔误：属性名的连字符后面多了空白
_CSS_FIXES = [
    (re.compile(r"font-\s+family", re.I), "font-family"),
    (re.compile(r"font-\s+size", re.I), "font-size"),
    (re.compile(r"font-\s+style", re.I), "font-style"),
    (re.compile(r"font-\s+weight", re.I), "font-weight"),
    (re.compile(r"line-\s+height", re.I), "line-height"),
    (re.compile(r"letter-\s+spacing", re.I), "letter-spacing"),
    (re.compile(r"text-\s+align", re.I), "text-align"),
    (re.compile(r"text-\s+indent", re.I), "text-indent"),
    (re.compile(r"text-\s+decoration", re.I), "text-decoration"),
    (re.compile(r"margin-\s+(top|bottom|left|right)", re.I), r"margin-\1"),
    (re.compile(r"padding-\s+(top|bottom|left|right)", re.I), r"padding-\1"),
    (re.compile(r"border-\s+(top|bottom|left|right|radius|collapse)", re.I), r"border-\1"),
]


def repair_css(text: str) -> tuple[str, int]:
    """修复 CSS 属性名中的多余空白，返回 (修正后的文本, 修复处数)。"""
    total = 0
    for pattern, replacement in _CSS_FIXES:
        text, count = pattern.subn(replacement, text)
        total += count
    return text, total


def repack_epub(
    src: Path,
    dst: Path,
    *,
    fix_css: bool,
    paper: str = "keep",
) -> dict:
    """
    按需要修复 CSS / 注入页面尺寸，重新打包为一个临时 EPUB。

    mimetype 必须是压缩包首个条目且以 STORED 方式存放，否则部分阅读器不认。
    """
    stats = {"css_files": 0, "css_fixes": 0}

    page_css = ""
    if PAPER_SIZES.get(paper):
        w, h = PAPER_SIZES[paper]
        page_css = f"\n/* injected by epub2pdf */\n@page {{ size: {w}pt {h}pt; }}\n"

    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(dst, "w") as zout:
        infos = zin.infolist()
        mime = next((i for i in infos if i.filename == "mimetype"), None)
        if mime is not None:
            zout.writestr(mime, zin.read("mimetype"), compress_type=zipfile.ZIP_STORED)

        for info in infos:
            if info.filename == "mimetype":
                continue
            data = zin.read(info.filename)
            if info.filename.lower().endswith(".css"):
                stats["css_files"] += 1
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                if text is not None and (fix_css or page_css):
                    changed = False
                    if fix_css:
                        text, count = repair_css(text)
                        stats["css_fixes"] += count
                        changed = changed or count > 0
                    if page_css:
                        text += page_css
                        changed = True
                    if changed:
                        data = text.encode("utf-8")
            zout.writestr(info, data)

    return stats


def clean_toc(toc: Iterable[list], page_count: int) -> list[list]:
    """清洗目录：丢弃页码越界、标题为空的条目，压缩多余空白。"""
    cleaned: list[list] = []
    for entry in toc:
        try:
            level, title, page = entry[0], entry[1], entry[2]
        except (IndexError, TypeError):
            continue
        try:
            page = int(page)
        except (ValueError, TypeError):
            continue
        if not 1 <= page <= page_count:
            continue
        title = re.sub(r"\s+", " ", str(title or "")).strip()
        if not title:
            continue
        try:
            level = max(1, min(6, int(level)))
        except (ValueError, TypeError):
            level = 1
        cleaned.append([level, title, page])
    return cleaned


def log(message: str, *, quiet: bool = False, sink: Callable[[str], None] | None = None) -> None:
    if quiet:
        return
    if sink is not None:
        sink(message)
    else:
        print(message, flush=True)


def convert_one(
    src: Path,
    dst: Path,
    *,
    fix_css: bool = True,
    paper: str = "keep",
    keep_toc: bool = True,
    quiet: bool = False,
    sink: Callable[[str], None] | None = None,
) -> dict:
    """转换单个 EPUB 为 PDF，返回统计信息。"""
    started = time.time()
    if not src.is_file():
        raise FileNotFoundError(f"找不到输入文件: {src}")

    work_src = src
    tmp_path: Path | None = None
    stats: dict = {"css_files": 0, "css_fixes": 0}

    if fix_css or paper != "keep":
        fd, tmp_name = tempfile.mkstemp(prefix="epub2pdf_", suffix=".epub")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            stats = repack_epub(src, tmp_path, fix_css=fix_css, paper=paper)
            work_src = tmp_path
        except Exception as exc:  # 重打包失败则直接转换原书，不中断任务
            log(f"  警告: CSS 预处理失败（{exc}），改用原始 EPUB 转换", quiet=quiet, sink=sink)
            work_src = src

    try:
        doc = fitz.open(str(work_src))
        if doc.page_count == 0:
            raise ValueError("EPUB 中没有可渲染的页面")
        toc = clean_toc(doc.get_toc(), doc.page_count) if keep_toc else []
        pdf_bytes = doc.convert_to_pdf()
        doc.close()

        pdf = fitz.open("pdf", pdf_bytes)
        if toc:
            pdf.set_toc(toc)
        dst.parent.mkdir(parents=True, exist_ok=True)
        pdf.save(str(dst), garbage=4, deflate=True)
        pages = pdf.page_count
        written_toc = len(pdf.get_toc())
        pdf.close()
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()

    return {
        "input": src,
        "output": dst,
        "pages": pages,
        "toc": written_toc,
        "size": dst.stat().st_size,
        "seconds": time.time() - started,
        "css_files": stats["css_files"],
        "css_fixes": stats["css_fixes"],
    }


def inspect_epub(src: Path) -> dict:
    """只读取 EPUB 信息，不做转换。"""
    doc = fitz.open(str(src))
    meta = doc.metadata or {}
    toc = clean_toc(doc.get_toc(), doc.page_count)
    info = {
        "title": meta.get("title") or src.stem,
        "author": meta.get("author") or "",
        "pages": doc.page_count,
        "toc": len(toc),
        "max_toc_level": max((t[0] for t in toc), default=0),
        "page_size": tuple(round(v, 1) for v in doc[0].rect[2:]) if doc.page_count else (),
    }
    doc.close()
    return info


def collect_inputs(items: list[str]) -> list[Path]:
    """展开输入：文件直接用，目录递归找 *.epub。"""
    found: list[Path] = []
    for raw in items:
        path = Path(raw).expanduser()
        if path.is_dir():
            found.extend(sorted(p for p in path.rglob("*") if p.suffix.lower() == ".epub"))
        elif path.is_file():
            found.append(path)
        else:
            raise FileNotFoundError(f"输入路径不存在: {raw}")
    # 去重并保持顺序
    seen: set[str] = set()
    result: list[Path] = []
    for p in found:
        key = str(p.resolve()).lower()
        if key not in seen:
            seen.add(key)
            result.append(p)
    return result


def human_size(num: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.1f} {unit}" if unit != "B" else f"{num} B"
        num /= 1024.0
    return f"{num:.1f} GB"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="epub2pdf.py",
        description="把 EPUB 转成 PDF，保留目录书签与内嵌跳转链接。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n"
        "  python epub2pdf.py book.epub\n"
        "  python epub2pdf.py book.epub -o out.pdf --paper a4\n"
        "  python epub2pdf.py ./books -o ./pdf_out\n"
        "  python epub2pdf.py book.epub --info\n",
    )
    parser.add_argument("inputs", nargs="*", help="EPUB 文件、多个文件或包含 EPUB 的目录")
    parser.add_argument("-o", "--output", help="输出 PDF 路径；多文件时作为输出目录")
    parser.add_argument("--paper", choices=list(PAPER_SIZES), default="keep",
                        help="页面尺寸，默认 keep（跟随原书）")
    parser.add_argument("--no-fix-css", action="store_true",
                        help="不修复 CSS 笔误（默认修复）")
    parser.add_argument("--no-toc", action="store_true",
                        help="不写入 PDF 书签（默认写入）")
    parser.add_argument("--info", action="store_true",
                        help="只查看 EPUB 信息，不转换")
    parser.add_argument("-q", "--quiet", action="store_true", help="静默模式")
    parser.add_argument("-v", "--version", action="version", version=f"epub2pdf {VERSION}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.inputs:
        build_parser().print_help()
        return 1

    try:
        inputs = collect_inputs(args.inputs)
    except FileNotFoundError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    if not inputs:
        print("错误: 没有找到任何 EPUB 文件", file=sys.stderr)
        return 2

    if args.info:
        for src in inputs:
            try:
                info = inspect_epub(src)
            except Exception as exc:
                print(f"{src.name}: 读取失败 - {exc}", file=sys.stderr)
                continue
            print(f"{src.name}")
            print(f"  书名: {info['title']}")
            print(f"  作者: {info['author'] or '未知'}")
            print(f"  页数: {info['pages']}  目录: {info['toc']} 条（最深 {info['max_toc_level']} 级）")
            print(f"  页面尺寸: {info['page_size']} pt")
        return 0

    multi = len(inputs) > 1
    out_arg = Path(args.output).expanduser() if args.output else None
    if out_arg and not multi and out_arg.suffix.lower() in ("", ".pdf"):
        outputs = [out_arg if out_arg.suffix.lower() == ".pdf" else out_arg / (inputs[0].stem + ".pdf")]
    else:
        outputs = [src.with_suffix(".pdf") for src in inputs]
        if out_arg:
            outputs = [out_arg / (src.stem + ".pdf") for src in inputs]
            out_arg.mkdir(parents=True, exist_ok=True)

    ok, failed = 0, 0
    for src, dst in zip(inputs, outputs):
        log(f"转换: {src.name}", quiet=args.quiet)
        try:
            result = convert_one(
                src, dst,
                fix_css=not args.no_fix_css,
                paper=args.paper,
                keep_toc=not args.no_toc,
                quiet=args.quiet,
            )
            ok += 1
            log(
                f"  完成: {result['pages']} 页 / {result['toc']} 条书签 / "
                f"{human_size(result['size'])} / {result['seconds']:.1f} 秒",
                quiet=args.quiet,
            )
            if result["css_fixes"]:
                log(f"  已修复 {result['css_fixes']} 处 CSS 笔误", quiet=args.quiet)
            log(f"  输出: {dst}", quiet=args.quiet)
        except Exception as exc:
            failed += 1
            print(f"  失败: {exc}", file=sys.stderr)

    if not args.quiet:
        print(f"\n共 {len(inputs)} 个文件: 成功 {ok}, 失败 {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
