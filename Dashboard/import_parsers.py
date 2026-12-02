"""
Dashboard 批量导入 —— 多格式解析适配器。

设计目标：把「读文件」这一层做成可插拔适配器，任意格式都归一化成
``(行号, 8 列字符串)``，继续复用 ``Dashboard.common.parse_csv_row`` 以及
原有的「去重 / bulk_create / session 结果」管道，避免改动数据库与展示逻辑。

本模块只依赖标准库 + 延迟导入的 openpyxl / xlrd，不依赖 Django 模型或
Dashboard.common，因此可以被任何模块安全导入（不会形成循环导入）。

支持的格式：
    .csv / .txt / .tsv  —— 分隔文本（逗号 / Tab / 分号 / 竖线，自动探测）
    .md / .markdown     —— GFM 管道表格 或 「字段: 值」记录块
    .xlsx / .xlsm       —— openpyxl（read_only + data_only）
    .xls                —— xlrd
    .json               —— 对象数组 / 二维数组（键名走同一别名表）
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

# =============================================================================
# 配置常量
# =============================================================================

# 规范列顺序：必须与 Dashboard.common.parse_csv_row 的位置列顺序完全一致
# [0]名称 [1]濒危程度 [2]使用者数量 [3]趋势 [4]代际传承 [5]语系 [6]国家 [7]详细信息
CANONICAL_COLUMNS: Tuple[str, ...] = (
    'language_name',
    'level_of_endangerment',
    'number_of_speakers',
    'speaker_trends',
    'intergenerational_transmission',
    'language_family',
    'country',
    'additional_notes',
)

# 表头别名表：用户表头（中/英文）→ 规范列名
COLUMN_ALIASES: Dict[str, Tuple[str, ...]] = {
    'language_name': (
        'language_name', 'languagename', 'name', 'language', 'lang',
        '语言名称', '名称', '语言名', '语言', '语种名称',
    ),
    'level_of_endangerment': (
        'level_of_endangerment', 'levelofendangerment', 'endangermentlevel',
        'level', 'endangerment', 'endangerment_level', 'risklevel',
        '濒危程度', '濒危等级', '等级', '濒危级别', '风险等级',
    ),
    'number_of_speakers': (
        'number_of_speakers', 'numberofspeakers', 'speakercount',
        'speakers', 'population', 'speaker_number', 'numspeakers',
        '使用者数量', '使用人数', '使用者数', '使用者人数', '人数', '母语者数量',
    ),
    'speaker_trends': (
        'speaker_trends', 'speakertrends', 'speakertrend',
        'trend', 'trends', 'speaker_trend',
        '趋势', '使用者趋势', '人数趋势',
    ),
    'intergenerational_transmission': (
        'intergenerational_transmission', 'intergenerationaltransmission',
        'transmission', 'intergenerational',
        '代际传承', '传承', '代际传递',
    ),
    'language_family': (
        'language_family', 'languagefamily', 'family', 'genus', '语系', '语言家族',
        '语族', '家族', '分类',
    ),
    'country': (
        'country', 'nation', 'region', 'countryregion', 'location',
        '国家', '地区', '分布国家', '所在国家', '国家地区',
    ),
    'additional_notes': (
        'additional_notes', 'additionalnotes', 'notes', 'note', 'remarks',
        'description', 'comment', 'comments', 'detail', 'details',
        '详细信息', '备注', '说明', '注释', '描述', '补充信息',
    ),
}

FORMAT_LABELS: Dict[str, str] = {
    'csv': 'CSV',
    'txt': 'TXT 分隔文本',
    'tsv': 'TSV',
    'md': 'Markdown',
    'xlsx': 'Excel (.xlsx/.xlsm)',
    'xls': 'Excel (.xls)',
    'json': 'JSON',
}

FORMAT_BY_EXT: Dict[str, str] = {
    '.csv': 'csv',
    '.txt': 'txt',
    '.tsv': 'tsv',
    '.md': 'md',
    '.markdown': 'md',
    '.xlsx': 'xlsx',
    '.xlsm': 'xlsx',
    '.xls': 'xls',
    '.json': 'json',
}

SUPPORTED_EXTENSIONS_TEXT = '.csv, .txt, .tsv, .md, .markdown, .xlsx, .xlsm, .xls, .json'

# 下载模板支持的格式（xlrd 不能写 .xls，故 .xls 借用 CSV / XLSX 模板）
TEMPLATE_FORMATS: Tuple[str, ...] = ('csv', 'tsv', 'txt', 'md', 'json', 'xlsx')

IMPORT_MAX_FILE_SIZE_MB = 10
MAX_IMPORT_ROWS = 20000       # 数据行上限；xlsx 解压后可能极大，行上限比文件大小更重要
MAX_COLUMNS = 32              # 单行最大列数，防止畸形行（历史导出曾出现 57936 列）
MAX_CELL_CHARS = 2000         # 单元格最大字符数

# 二进制魔数：用于「扩展名伪装」校验
_BINARY_SIGNATURES: Tuple[bytes, ...] = (
    b'PK\x03\x04',                  # zip / xlsx / docx
    b'\xd0\xcf\x11\xe0',           # OLE2 / xls
    b'\x89PNG',                    # png
    b'\xff\xd8\xff',               # jpeg
    b'GIF87a', b'GIF89a',
    b'%PDF',
    b'\x1f\x8b',                   # gzip
    b'Rar!',
    b'7z\xbc\xaf',
    b'\x00\x00\x01\x00',           # ico
)

# 明显不可能承载导入数据的 MIME（其余一律放行，浏览器对 md/xlsx 的
# content_type 差异很大，白名单会误伤；真正的守卫是魔数 + 解析结果）
_MIME_BLACKLIST: Tuple[str, ...] = (
    'image/', 'video/', 'audio/', 'application/pdf',
    'application/x-rar', 'application/zip', 'application/x-7z',
)


class ImportFormatError(Exception):
    """文件格式/内容不符合要求，可直接展示给终端用户。"""


# =============================================================================
# 别名匹配
# =============================================================================

def _alias_key(value) -> str:
    """把表头/键名规整成可比较的形式（去空白、标点、Markdown 强调符）。"""
    text = str(value if value is not None else '').strip().lower()
    text = text.strip('*`')
    return re.sub(r'[\s_\-()（）【】\[\]：:*`、/\\.,;；]', '', text)


ALIAS_LOOKUP: Dict[str, str] = {}
for _canonical, _names in COLUMN_ALIASES.items():
    for _name in _names:
        ALIAS_LOOKUP.setdefault(_alias_key(_name), _canonical)
del _canonical, _names, _name


def _cell_str(value) -> str:
    """把任意单元格值（Excel / JSON）转成字符串。"""
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _match_header(cells: List[str]) -> Optional[Dict[str, int]]:
    """
    判断首行是否为表头，返回 ``规范列名 -> 列下标``。

    判定规则（防止把数据行误判成表头）：
      * 命中 language_name 且总命中数 >= 2；或
      * 总命中数 >= 6（表头里没有名称别名时的兜底）。
    """
    mapping: Dict[str, int] = {}
    for idx, cell in enumerate(cells):
        canonical = ALIAS_LOOKUP.get(_alias_key(cell))
        if canonical and canonical not in mapping:
            mapping[canonical] = idx
    if ('language_name' in mapping and len(mapping) >= 2) or len(mapping) >= 6:
        return mapping
    return None


# =============================================================================
# 中间表示
# =============================================================================

@dataclass
class ParseResult:
    fmt: str
    raw_rows: List[Tuple[int, List[str]]] = field(default_factory=list)
    # True: raw_rows 已经是「规范 8 列」，无需再做表头识别/列名映射
    pre_mapped: bool = False
    sheet_name: str = ''

    @property
    def format_label(self) -> str:
        return FORMAT_LABELS.get(self.fmt, self.fmt.upper())


# =============================================================================
# 格式探测与校验
# =============================================================================

def _peek(file_obj, size: int = 8) -> bytes:
    try:
        file_obj.seek(0)
        head = file_obj.read(size)
        file_obj.seek(0)
        return head or b''
    except Exception:
        return b''


def detect_format(file_obj) -> Tuple[Optional[str], str]:
    """按扩展名确定格式；扩展名决定解析方式，魔数负责校验一致性。"""
    if not file_obj:
        return None, '未选择文件'
    name = getattr(file_obj, 'name', '') or ''
    ext = os.path.splitext(name)[1].lower()
    fmt = FORMAT_BY_EXT.get(ext)
    if not fmt:
        return None, (
            f"不支持的文件格式（{ext or '无扩展名'}），"
            f"仅支持：{SUPPORTED_EXTENSIONS_TEXT}"
        )
    return fmt, ''


def _looks_binary(head: bytes) -> bool:
    if head.startswith(b'\xef\xbb\xbf'):          # UTF-8 BOM
        return False
    if head.startswith((b'\xff\xfe', b'\xfe\xff')):  # UTF-16 / UTF-32 BOM
        return False
    if any(head.startswith(sig) for sig in _BINARY_SIGNATURES):
        return True
    return b'\x00' in head[:512]


def validate_upload_file(file_obj, fmt: str) -> Tuple[bool, str]:
    """
    上传文件校验：大小、MIME（黑名单）、魔数（按格式族）。

    返回 ``(是否有效, 错误信息)``。校验结束会把文件指针复位到 0，
    便于后续解析器重新读取。
    """
    if not file_obj:
        return False, '未选择文件'

    size_mb = file_obj.size / (1024 * 1024)
    if size_mb > IMPORT_MAX_FILE_SIZE_MB:
        return False, f"文件大小超过限制（最大 {IMPORT_MAX_FILE_SIZE_MB}MB）"

    content_type = (getattr(file_obj, 'content_type', '') or '').lower()
    if content_type and any(content_type.startswith(p) or content_type == p
                            for p in _MIME_BLACKLIST):
        return False, f"文件类型不合法（MIME: {content_type}）"

    # 文本格式多读一些，才能可靠地发现藏在文件前部的 NUL 字节；
    # 带 BOM 的 UTF-16/32 由 _looks_binary 提前放行，不会被误判。
    head = _peek(file_obj, 512)
    if fmt == 'xlsx':
        if not head.startswith(b'PK\x03\x04'):
            return False, '.xlsx/.xlsm 文件内容不是有效的 Excel（缺少 ZIP 文件头），请勿通过改扩展名伪装格式'
    elif fmt == 'xls':
        if not head.startswith(b'\xd0\xcf\x11\xe0'):
            return False, '.xls 文件内容不是有效的旧版 Excel（缺少 OLE2 文件头），请另存为 .xlsx 再上传'
    else:
        if _looks_binary(head):
            return False, '二进制文件内容不是有效的文本格式，请勿通过改扩展名伪装格式'

    try:
        file_obj.seek(0)
    except Exception:
        pass
    return True, ''


# =============================================================================
# 文本解码 / 分隔符探测
# =============================================================================

def decode_text(content: bytes) -> str:
    """BOM 优先，其次 utf-8 → gb18030（GBK 超集）。"""
    if content.startswith((b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff')):
        return content.decode('utf-32')
    if content.startswith((b'\xff\xfe', b'\xfe\xff')):
        return content.decode('utf-16')
    if content.startswith(b'\xef\xbb\xbf'):
        return content.decode('utf-8-sig')
    for encoding in ('utf-8', 'gb18030'):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ImportFormatError(
        '文件编码无法识别：请使用 UTF-8（可带 BOM）、UTF-16 或 GBK/GB18030 编码的文本文件'
    )


def _sniff_delimiter(text: str, default: str = ',') -> str:
    """先用 csv.Sniffer，失败则按前若干行的分隔符计数兜底。"""
    lines = [ln for ln in text.splitlines() if ln.strip()][:5]
    if not lines:
        return default
    try:
        return csv.Sniffer().sniff('\n'.join(lines), delimiters=',\t;|').delimiter
    except csv.Error:
        pass
    best, best_score = default, 0
    for candidate in (',', '\t', ';', '|'):
        positive = [ln.count(candidate) for ln in lines if ln.count(candidate) > 0]
        if not positive:
            continue
        score = min(positive)
        if score > best_score:
            best, best_score = candidate, score
    return best


# =============================================================================
# 各格式解析器
# =============================================================================

def _parse_delimited(text: str, fmt: str) -> ParseResult:
    text = text.lstrip('\ufeff')
    if fmt == 'csv':
        delimiter = ','
    elif fmt == 'tsv':
        delimiter = '\t'
    else:  # txt
        delimiter = _sniff_delimiter(text)

    rows: List[Tuple[int, List[str]]] = []
    reader = csv.reader(io.StringIO(text, newline=''), delimiter=delimiter)
    for line_no, row in enumerate(reader, start=1):
        if line_no > MAX_IMPORT_ROWS + 1:
            raise ImportFormatError(
                f'数据行数超过上限（最多 {MAX_IMPORT_ROWS} 行），请拆分文件后再导入'
            )
        cells = [_cell_str(cell) for cell in row]
        while cells and not cells[-1].strip():
            cells.pop()
        rows.append((line_no, cells))
    return ParseResult(fmt=fmt, raw_rows=rows, pre_mapped=False)


def _is_table_line(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith('|') and stripped.count('|') >= 2


def _split_table_row(line: str) -> List[str]:
    text = line.strip()
    if text.startswith('|'):
        text = text[1:]
    if text.endswith('|'):
        text = text[:-1]
    # 先保护转义的竖线
    text = text.replace('\\|', '\x00')
    cells = [c.strip().replace('\x00', '|') for c in text.split('|')]
    while cells and not cells[-1]:
        cells.pop()
    return cells


def _is_separator_row(cells: List[str]) -> bool:
    if not cells:
        return False
    return all(re.fullmatch(r':?-{3,}:?', c.replace(' ', '')) for c in cells)


def _find_table_block(lines: List[str]) -> List[Tuple[int, str]]:
    """取最长的连续管道表格块，避免正文里的零星竖线被误当表格。"""
    best: List[Tuple[int, str]] = []
    current: List[Tuple[int, str]] = []
    for idx, line in enumerate(lines, start=1):
        if _is_table_line(line):
            current.append((idx, line))
        else:
            if len(current) > len(best):
                best = current
            current = []
    if len(current) > len(best):
        best = current
    return best


def _parse_field_blocks(lines: List[str]) -> List[Tuple[int, List[str]]]:
    """解析「语言名称：XX」键值块；空行 / --- / 标题行分隔记录。"""
    records: List[Tuple[int, Dict[str, str]]] = []
    current: Dict[str, str] = {}
    current_line = 1

    def flush():
        nonlocal current
        if current and any(current.get(col, '').strip() for col in CANONICAL_COLUMNS):
            values = [current.get(col, '') for col in CANONICAL_COLUMNS]
            records.append((current_line, values))
        current = {}

    for idx, raw in enumerate(lines, start=1):
        line = raw.strip()
        if (not line or re.fullmatch(r'[-*_]{3,}', line)
                or line.startswith('#') or _is_table_line(line)):
            flush()
            continue
        line = re.sub(r'^[-*+]\s+', '', line)
        match = re.match(r'^(.+?)\s*[:：]\s*(.*)$', line)
        if not match:
            continue
        if not current:
            current_line = idx
        key = match.group(1).strip().strip('*`').strip()
        canonical = ALIAS_LOOKUP.get(_alias_key(key))
        if canonical and not current.get(canonical):
            current[canonical] = match.group(2).strip()
    flush()
    return records


def _parse_markdown(text: str) -> ParseResult:
    lines = text.lstrip('\ufeff').splitlines()

    table_lines = _find_table_block(lines)
    if table_lines:
        rows: List[Tuple[int, List[str]]] = []
        for position, (line_no, line) in enumerate(table_lines):
            cells = _split_table_row(line)
            # GFM 对齐分隔行（|---|---:|）紧跟表头，跳过
            if position == 1 and _is_separator_row(cells):
                continue
            rows.append((line_no, cells))
        if len(rows) > MAX_IMPORT_ROWS + 1:
            raise ImportFormatError(
                f'数据行数超过上限（最多 {MAX_IMPORT_ROWS} 行），请拆分文件后再导入'
            )
        return ParseResult(fmt='md', raw_rows=rows, pre_mapped=False)

    field_rows = _parse_field_blocks(lines)
    if field_rows:
        if len(field_rows) > MAX_IMPORT_ROWS:
            raise ImportFormatError(
                f'记录数超过上限（最多 {MAX_IMPORT_ROWS} 条），请拆分文件后再导入'
            )
        return ParseResult(fmt='md', raw_rows=field_rows, pre_mapped=True)

    raise ImportFormatError(
        '未识别到 Markdown 数据：请使用「| 语言名称 | 濒危程度 | … |」管道表格，'
        '或「语言名称：XX」键值块（记录间用空行或 --- 分隔）。可先下载 Markdown 模板。'
    )


def _parse_json(text: str) -> ParseResult:
    text = text.lstrip('\ufeff')
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ImportFormatError(
            f'JSON 解析失败：{exc.msg}（第 {exc.lineno} 行第 {exc.colno} 列）'
        ) from exc

    if isinstance(payload, dict):
        for key in ('languages', 'data', 'rows', 'items', 'records'):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
        else:
            payload = [payload]
    if not isinstance(payload, list):
        raise ImportFormatError('JSON 顶层应为对象数组，或包含 languages/data/rows 数组的对象')
    if not payload:
        return ParseResult(fmt='json', raw_rows=[], pre_mapped=True)
    if len(payload) > MAX_IMPORT_ROWS:
        raise ImportFormatError(
            f'记录数超过上限（最多 {MAX_IMPORT_ROWS} 条），请拆分文件后再导入'
        )

    object_mode = isinstance(payload[0], dict)
    rows: List[Tuple[int, List[str]]] = []
    for index, item in enumerate(payload, start=1):
        if object_mode:
            if not isinstance(item, dict):
                raise ImportFormatError(f'JSON 第 {index} 个元素不是对象（与首元素类型不一致）')
            record: Dict[str, str] = {}
            for key, value in item.items():
                canonical = ALIAS_LOOKUP.get(_alias_key(key))
                if canonical and not record.get(canonical):
                    record[canonical] = _cell_str(value)
            rows.append((index, [record.get(col, '') for col in CANONICAL_COLUMNS]))
        else:
            if not isinstance(item, (list, tuple)):
                raise ImportFormatError(f'JSON 第 {index} 个元素不是数组（与首元素类型不一致）')
            rows.append((index, [_cell_str(v) for v in item]))
    return ParseResult(fmt='json', raw_rows=rows, pre_mapped=object_mode)


def _parse_xlsx(content: bytes) -> ParseResult:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise ImportFormatError(
            '服务器缺少 openpyxl，无法读取 .xlsx；请安装 requirements.txt 中的依赖，或改用 CSV 模板'
        ) from exc
    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise ImportFormatError(f'Excel 文件无法打开：{exc}') from exc

    try:
        if not workbook.worksheets:
            raise ImportFormatError('Excel 文件中没有工作表')
        sheet = workbook.worksheets[0]
        rows: List[Tuple[int, List[str]]] = []
        for line_no, row in enumerate(sheet.iter_rows(values_only=True), start=1):
            if line_no > MAX_IMPORT_ROWS + 1:
                raise ImportFormatError(
                    f'数据行数超过上限（最多 {MAX_IMPORT_ROWS} 行），请拆分文件后再导入'
                )
            cells = [_cell_str(v) for v in row]
            while cells and not cells[-1].strip():
                cells.pop()
            rows.append((line_no, cells))
        return ParseResult(fmt='xlsx', raw_rows=rows, pre_mapped=False,
                           sheet_name=sheet.title or '')
    finally:
        try:
            workbook.close()
        except Exception:
            pass


def _parse_xls(content: bytes) -> ParseResult:
    try:
        import xlrd
    except ImportError as exc:
        raise ImportFormatError(
            '服务器缺少 xlrd，无法读取 .xls；请安装 requirements.txt 中的依赖，或将文件另存为 .xlsx'
        ) from exc
    try:
        book = xlrd.open_workbook(file_contents=content)
    except Exception as exc:
        raise ImportFormatError(f'旧版 Excel 文件无法打开：{exc}') from exc
    sheet = book.sheet_by_index(0)
    if sheet.nrows > MAX_IMPORT_ROWS + 1:
        raise ImportFormatError(
            f'数据行数超过上限（最多 {MAX_IMPORT_ROWS} 行），请拆分文件后再导入'
        )
    rows: List[Tuple[int, List[str]]] = []
    for row_index in range(sheet.nrows):
        cells = [_cell_str(v) for v in sheet.row_values(row_index)]
        while cells and not cells[-1].strip():
            cells.pop()
        rows.append((row_index + 1, cells))
    return ParseResult(fmt='xls', raw_rows=rows, pre_mapped=False,
                       sheet_name=sheet.name or '')


_PARSERS = {
    'csv': lambda content: _parse_delimited(decode_text(content), 'csv'),
    'txt': lambda content: _parse_delimited(decode_text(content), 'txt'),
    'tsv': lambda content: _parse_delimited(decode_text(content), 'tsv'),
    'md': lambda content: _parse_markdown(decode_text(content)),
    'json': lambda content: _parse_json(decode_text(content)),
    'xlsx': _parse_xlsx,
    'xls': _parse_xls,
}


def parse_import_file(fmt: str, file_obj) -> ParseResult:
    """按格式解析上传文件，返回统一的 ParseResult。"""
    parser = _PARSERS.get(fmt)
    if parser is None:
        raise ImportFormatError(f'暂不支持的格式：{fmt}')
    try:
        file_obj.seek(0)
        content = file_obj.read()
    except Exception as exc:
        raise ImportFormatError(f'文件读取失败：{exc}') from exc
    if not content:
        raise ImportFormatError('文件内容为空')
    result = parser(content)
    if len(result.raw_rows) > MAX_IMPORT_ROWS + 1:
        raise ImportFormatError(
            f'数据行数超过上限（最多 {MAX_IMPORT_ROWS} 行），请拆分文件后再导入'
        )
    return result


# =============================================================================
# 归一化：表头识别 → 列名映射 → 8 列字符串
# =============================================================================

def _width_error(line_no: int, cells: List[str]) -> Optional[str]:
    """畸形宽行校验：必须在按表头映射截断成 8 列之前做，否则会被静默吞掉。"""
    if len(cells) > MAX_COLUMNS:
        return (f"第 {line_no} 行: 列数过多（{len(cells)} 列，"
                f"最多 {MAX_COLUMNS} 列），疑似畸形数据")
    return None


def iter_normalized_rows(result: ParseResult) -> Iterator[Tuple[int, List[str], str]]:
    """
    产出 ``(行号, 8 列字符串, 错误信息)``。

    ``错误信息`` 非空时该行应被跳过；否则可直接交给
    ``Dashboard.common.parse_csv_row``。
    """
    rows = result.raw_rows

    if result.pre_mapped:
        for line_no, cells in rows:
            error = _width_error(line_no, cells)
            if error:
                yield line_no, [], error
                continue
            yield from _finalize(line_no, list(cells))
        return

    if not rows:
        return

    first_line, first_cells = rows[0]
    mapping = _match_header(first_cells)
    if mapping is not None:
        data_rows = rows[1:]
        for line_no, cells in data_rows:
            if not cells or all(not c.strip() for c in cells):
                continue
            error = _width_error(line_no, cells)
            if error:
                yield line_no, [], error
                continue
            canonical_row = []
            for column in CANONICAL_COLUMNS:
                index = mapping.get(column)
                canonical_row.append(
                    cells[index] if index is not None and index < len(cells) else ''
                )
            yield from _finalize(line_no, canonical_row)
    else:
        # 无表头：按位置列处理，首行也是数据（保持旧 CSV 行为兼容）
        for line_no, cells in rows:
            if not cells or all(not c.strip() for c in cells):
                continue
            error = _width_error(line_no, cells)
            if error:
                yield line_no, [], error
                continue
            yield from _finalize(line_no, list(cells[:8]))


def _finalize(line_no: int, cells: List[str]) -> Iterator[Tuple[int, List[str], str]]:
    # 兜底：任何进入此处的行都不得超过 MAX_COLUMNS（正常路径已在上面校验）。
    error = _width_error(line_no, cells)
    if error:
        yield line_no, [], error
        return
    cleaned = [str(cell if cell is not None else '').strip()[:MAX_CELL_CHARS]
               for cell in cells]
    yield line_no, cleaned, ''


# =============================================================================
# 导入模板生成（供下载视图使用，避免二进制静态文件 + collectstatic 依赖）
# =============================================================================

TEMPLATE_HEADER: List[str] = [
    '语言名称', '濒危程度', '使用者数量', '趋势', '代际传承', '语言家族', '国家', '详细信息',
]
TEMPLATE_ROWS: List[List[str]] = [
    ['示例语言A', 'unsafe', '1200', 'Stable', 'some', '汉藏语系', '中国', '示例备注，可留空'],
    ['示例语言B', 'high', '80', 'Decreasing', 'few', '南亚语系', '缅甸', ''],
]


def build_template(fmt: str) -> Tuple[bytes, str, str]:
    """
    生成导入模板，返回 ``(内容字节, Content-Type, 文件名)``。

    xlsx 依赖 openpyxl；缺失时自动回退为 CSV 模板，保证下载入口始终可用。
    """
    fmt = (fmt or '').lower().lstrip('.')
    if fmt not in TEMPLATE_FORMATS:
        raise ImportFormatError(f'没有 {fmt} 格式的模板')

    if fmt == 'json':
        records = [dict(zip(TEMPLATE_HEADER, row)) for row in TEMPLATE_ROWS]
        body = json.dumps(records, ensure_ascii=False, indent=2)
        return body.encode('utf-8'), 'application/json; charset=utf-8', 'import_template.json'

    if fmt == 'xlsx':
        try:
            from openpyxl import Workbook
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = '语言数据'
            sheet.append(TEMPLATE_HEADER)
            for row in TEMPLATE_ROWS:
                sheet.append([int(cell) if cell.isdigit() else cell for cell in row])
            buffer = io.BytesIO()
            workbook.save(buffer)
            return (
                buffer.getvalue(),
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                'import_template.xlsx',
            )
        except ImportError:
            fmt = 'csv'  # 优雅回退

    if fmt == 'md':
        lines = [
            '# 语言数据导入模板',
            '',
            '（表格前后的说明文字会被忽略；下方为 GFM 管道表格）',
            '',
            '| ' + ' | '.join(TEMPLATE_HEADER) + ' |',
            '|' + '|'.join([':---'] * len(TEMPLATE_HEADER)) + '|',
        ]
        for row in TEMPLATE_ROWS:
            lines.append('| ' + ' | '.join(row) + ' |')
        lines += [
            '',
            '---',
            '',
            '也可使用键值块格式（记录之间用空行或 --- 分隔）：',
            '',
            '语言名称：示例语言C',
            '濒危程度：endangered',
            '使用者数量：30',
            '趋势：Decreasing',
            '代际传承：few',
            '语言家族：阿尔泰语系',
            '国家：中国',
            '详细信息：可选',
        ]
        body = '\n'.join(lines) + '\n'
        return body.encode('utf-8'), 'text/markdown; charset=utf-8', 'import_template.md'

    delimiter = '\t' if fmt == 'tsv' else ','
    buffer = io.StringIO(newline='')
    writer = csv.writer(buffer, delimiter=delimiter, lineterminator='\r\n')
    writer.writerow(TEMPLATE_HEADER)
    writer.writerows(TEMPLATE_ROWS)
    ext = {'csv': 'csv', 'tsv': 'tsv', 'txt': 'txt'}[fmt]
    mime = 'text/tab-separated-values' if fmt == 'tsv' else 'text/csv'
    # UTF-8 BOM 方便 Excel 直接双击打开不乱码
    return ('\ufeff' + buffer.getvalue()).encode('utf-8'), f'{mime}; charset=utf-8', f'import_template.{ext}'
