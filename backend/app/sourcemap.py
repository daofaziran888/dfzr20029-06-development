"""最小 Source Map 解码器（仅依赖标准库）。

实现 Source Map Revision 3 的 VLQ 解码与生成位置反查：
给定压缩脚本中的（行, 列），返回私有映射记录的源码文件、源码行与列。
行号对外统一使用 1-based，列号使用 0-based（与浏览器 Error 事件一致）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_BASE64 = {
    char: index
    for index, char in enumerate(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    )
}


def decode_vlq(segment: str) -> list[int]:
    """解码一个 Base64-VLQ 段，返回其中的有符号整数序列。"""
    values: list[int] = []
    accumulated = 0
    shift = 0
    for char in segment:
        digit = _BASE64[char]
        continuation = bool(digit & 32)
        digit &= 31
        accumulated += digit << shift
        if not continuation:
            negative = accumulated & 1
            accumulated >>= 1
            values.append(-accumulated if negative else accumulated)
            accumulated = 0
            shift = 0
        else:
            shift += 5
    return values


def parse_mappings(mappings: str) -> list[list[list[int]]]:
    """把 mappings 字符串解析成按生成行组织的段列表。

    每个段为 [生成列, 源索引, 源码行, 源码列, 名称索引?]，
    不含源信息的段只有 [生成列]。
    """
    result: list[list[list[int]]] = []
    source_index = 0
    source_line = 0
    source_column = 0
    name_index = 0
    for generated_line, line in enumerate(mappings.split(";")):
        segments: list[list[int]] = []
        generated_column = 0
        if line:
            for raw_segment in line.split(","):
                if not raw_segment:
                    continue
                values = decode_vlq(raw_segment)
                generated_column += values[0]
                segment = [generated_column]
                if len(values) >= 4:
                    source_index += values[1]
                    source_line += values[2]
                    source_column += values[3]
                    segment.extend([source_index, source_line, source_column])
                    if len(values) >= 5:
                        name_index += values[4]
                        segment.append(name_index)
                segments.append(segment)
        result.append(segments)
    return result


def locate(map_data: dict[str, Any], line: int, column: int) -> dict[str, int | str] | None:
    """按压缩脚本中的 1-based 行、0-based 列反查源码位置。

    没有任何段覆盖该位置时返回 None（调用方据此区分“资料缺失”与
    “确实没有匹配点”）。目标行上取最后一个生成列不大于目标列的段，
    目标行之前的最后一个已映射段会跨行延续（标准源码映射行为）。
    """
    if line < 1 or column < 0:
        return None
    parsed = parse_mappings(map_data.get("mappings", ""))
    target_line = line - 1
    # 生成脚本不存在的行没有任何段可覆盖，属于确实没有匹配点。
    if target_line >= len(parsed):
        return None
    chosen: list[int] | None = None
    for current_line in range(target_line + 1):
        for segment in parsed[current_line]:
            # 完整映射段至少含 [生成列, 源索引, 源码行, 源码列] 四项。
            if len(segment) < 4:
                continue
            if current_line < target_line or segment[0] <= column:
                chosen = segment
    if chosen is None:
        return None
    sources = map_data.get("sources", [])
    source_index = chosen[1]
    if source_index >= len(sources):
        return None
    return {
        "source_file": sources[source_index],
        "source_line": chosen[2] + 1,
        "source_column": chosen[3],
    }


def locate_in_file(map_path: str | Path, line: int, column: int) -> dict[str, int | str] | None:
    """读取磁盘上的映射文件并反查。"""
    data = json.loads(Path(map_path).read_text(encoding="utf-8"))
    return locate(data, line, column)


def column_of(text: str, marker: str, line: int = 1) -> int:
    """工具方法：返回标记字符串在指定生成行上的 0-based 列。"""
    lines = text.splitlines()
    if line - 1 >= len(lines):
        raise ValueError(f"生成脚本只有 {len(lines)} 行，无法取第 {line} 行")
    return lines[line - 1].index(marker)
