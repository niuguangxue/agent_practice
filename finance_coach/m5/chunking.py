"""Markdown 文档切分：保留文档标题和章节路径，超长章节按字符窗口二次切分。

M5 不依赖 embedding，chunk 以“章节”为天然边界；chunk 元数据用于回答引用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

HEADING_RE = re.compile(r"^(#{1,4})\s+(.*?)\s*#*\s*$")


@dataclass(frozen=True)
class Chunk:
    index: int
    title: str
    section: str
    content: str


def _split_long_text(text: str, max_chars: int, overlap: int) -> list[str]:
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []

    pieces: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))

        # 尽量在换行处断开，避免把一句话硬切成两半。
        if end < len(text):
            window = text[start:end]
            break_pos = max(window.rfind("\n"), window.rfind("。"), window.rfind("；"))
            if break_pos > max_chars * 0.5:
                end = start + break_pos + 1

        piece = text[start:end].strip()
        if piece:
            pieces.append(piece)

        if end >= len(text):
            break
        start = max(end - overlap, start + 1)

    return pieces


def split_markdown(
    text: str,
    *,
    max_chars: int = 400,
    overlap: int = 50,
) -> list[Chunk]:
    doc_title = ""
    section_title = ""
    buffer: list[str] = []
    chunks: list[Chunk] = []

    def flush() -> None:
        nonlocal buffer
        body = "\n".join(buffer).strip()
        if not body:
            buffer = []
            return

        for piece in _split_long_text(body, max_chars, overlap):
            chunks.append(Chunk(
                index=len(chunks),
                title=doc_title,
                section=section_title or doc_title,
                content=piece,
            ))
        buffer = []

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        match = HEADING_RE.match(line.strip())

        if match:
            level = len(match.group(1))
            heading = match.group(2).strip()

            if level == 1 and not doc_title:
                doc_title = heading
                # 一级标题不进入正文缓冲，避免和 title 元数据重复。
                continue

            # 遇到新的二/三级标题，先结算上一章节。
            if level <= 3:
                flush()
                section_title = heading if level == 2 else (
                    f"{section_title} / {heading}" if section_title else heading
                )
                continue

        buffer.append(line)

    flush()

    # 没有任何标题的纯文本也能切。
    if not chunks and text.strip():
        for i, piece in enumerate(_split_long_text(text, max_chars, overlap)):
            chunks.append(Chunk(i, doc_title, doc_title or "正文", piece))

    # 重新编号，保证 index 连续。
    return [
        Chunk(index=i, title=c.title, section=c.section, content=c.content)
        for i, c in enumerate(chunks)
    ]
