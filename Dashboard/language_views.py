"""
Dashboard 语言管理视图

包含濒危语言数据的增删改查、列表展示、搜索功能
"""

import csv
import os
import re
import logging
from io import StringIO
from typing import Tuple

from django.conf import settings
from django.shortcuts import render, redirect
from django.db import transaction
from django.contrib import messages
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET
from django.http import JsonResponse, HttpResponse

from Dashboard.models import (
    Language, LEGACY_LEVEL_LABELS, ELCAT_LEVEL_LABELS,
    TRANSMISSION_LABELS,
)
from Dashboard.forms import LanguageForm
from Dashboard.common import (
    get_user_context, get_chart_data, get_overview_stats,
    get_paginated_languages, build_country_counter,
    parse_csv_row, check_duplicate_language,
    invalidate_language_stats_cache, pagination_window,
    ENDANGERMENT_LEVELS, MAX_SEARCH_LENGTH, CSV_BATCH_SIZE
)
from Dashboard import import_parsers
from Dashboard.constants import EXCLUDED_MAJOR_LANGUAGES, UNESCO_LEVEL_KEYS
from Dashboard.risk_service import (
    get_alerts, get_risk_profile, get_risk_stats, get_service_meta,
)
from language.utils import login_required_redirect

logger = logging.getLogger(__name__)


# =============================================================================
# 详情页展示字段：视图层把原始编码统一转成中文标签，模板不再比较值
# =============================================================================

# 使用者趋势：源库存 -1/1~5，旧库遗留 Increasing/Stable/Decreasing 等文本
_SPEAKER_TREND_PRESENTATION = {
    '-1': ('稳定/增长', '📈', '#10b981'),
    '1': ('缓慢下降', '↘️', '#d97706'),
    '2': ('逐步下降', '↘️', '#d97706'),
    '3': ('稳定下降', '📉', '#ef4444'),
    '4': ('加速下降', '📉', '#ef4444'),
    '5': ('快速下降', '📉', '#ef4444'),
    'increasing': ('增长', '📈', '#10b981'),
    'stable': ('稳定', '➡️', '#0f766e'),
    'decreasing': ('下降', '📉', '#ef4444'),
}


def _speaker_trend_presentation(value) -> Tuple[str, str, str]:
    """把使用者趋势编码转成 (中文标签, 图标, 颜色)，取不到时返回空。"""
    key = '' if value is None else str(value).strip().lower()
    return _SPEAKER_TREND_PRESENTATION.get(key, ('', '', ''))


def _speaker_trend_icon_class(value) -> str:
    """搜索页卡片使用的 bootstrap 图标，与展示映射同一套判定。"""
    _label, _icon, color = _speaker_trend_presentation(value)
    if color == '#10b981':
        return 'bi-arrow-up-circle-fill'
    if color == '#d97706':
        return 'bi-dash-circle-fill'
    if color == '#ef4444':
        return 'bi-arrow-down-circle-fill'
    return 'bi-dash-circle'


def _transmission_label(value) -> str:
    """把代际传承编码（-1~5 / many、some、few、none）转成中文标签。"""
    raw = '' if value is None else str(value).strip()
    return TRANSMISSION_LABELS.get(raw) or TRANSMISSION_LABELS.get(raw.lower(), '')


# 使用领域：源表 domain_of_use.level -1~5
_DOMAIN_OF_USE_LABELS = {
    '-1': '多数领域使用（含官方场合）',
    '1': '多数领域使用（官方场合除外）',
    '2': '部分非官方领域使用',
    '3': '主要用于家庭/与家人',
    '4': '基本仅用于家庭/与家人',
    '5': '仅用于少数特定领域',
}


def _domain_label(value) -> str:
    """把使用领域等级编码（-1~5）转成中文标签。"""
    raw = '' if value is None else str(value).strip()
    return _DOMAIN_OF_USE_LABELS.get(raw, '')


def language(request):
    """
    首页视图 - 展示系统概览

    URL: /Dashboard/language/
    Method: GET
    """
    from Community.models import Post, Reply
    from User.models import User

    user, name, is_admin = get_user_context(request)

    # 概览统计统一走 get_overview_stats，明确区分记录数与去重语种数；
    # “濒危”只认 UNESCO 五级，安全 / 复苏 / 未分类单列。
    overview = get_overview_stats()
    chart_data = get_chart_data()

    total_languages = overview['total_records']
    distinct_languages = overview['distinct_languages']
    endangered_count = overview['endangered']
    total_speakers = overview['total_speakers']
    avg_speakers = overview['avg_speakers']
    family_count = overview['families']
    country_count = overview['countries']

    # 重点国家数量走查询，不再在模板里写死；口径与“濒危语言”一致（UNESCO 五级）
    endangered_countries = build_country_counter(
        Language.objects.filter(legacy_endangerment_level__in=UNESCO_LEVEL_KEYS)
    )
    australia_count = endangered_countries.get('Australia', 0)
    france_count = endangered_countries.get('France', 0)

    # 获取社区统计
    # 注意：Post 模型的状态值为 'draft'、'published'、'hidden'、'banned'，没有 'approved'
    total_posts = Post.objects.filter(status='published').count()
    total_replies = Reply.objects.filter(is_deleted=False).count()
    total_users = User.objects.filter(is_active=True).count()

    # 获取使用人数最多的濒危语言 Top 5（排除英语等主流大语种，且必须有分级数据）
    top_languages = Language.objects.exclude(
        language_name=''
    ).exclude(
        language_name__isnull=True
    ).exclude(
        language_name__startswith='未命名语言'
    ).exclude(
        language_name__in=EXCLUDED_MAJOR_LANGUAGES
    ).exclude(
        number_of_speakers__isnull=True
    ).exclude(
        level_of_endangerment__isnull=True
    ).exclude(
        level_of_endangerment=''
    ).order_by('-number_of_speakers').values(
        'language_name', 'number_of_speakers', 'level_of_endangerment',
        'legacy_endangerment_level', 'country'
    )

    # 按名称去重，避免重复导入的记录占据榜单
    top_list = []
    seen_names = set()
    for item in top_languages:
        language_name = (item['language_name'] or '').strip()
        if not language_name or language_name in seen_names:
            continue
        seen_names.add(language_name)
        item['legacy_label'] = LEGACY_LEVEL_LABELS.get(
            item['legacy_endangerment_level'], '未分类')
        item['elcat_label'] = ELCAT_LEVEL_LABELS.get(
            item['level_of_endangerment'], '未分类')
        top_list.append(item)
        if len(top_list) >= 5:
            break

    # 获取最新添加的语言（只取有分级数据、名称不重复的记录）
    latest_languages = Language.objects.exclude(
        language_name=''
    ).exclude(
        language_name__isnull=True
    ).exclude(
        language_name__startswith='未命名语言'
    ).exclude(
        level_of_endangerment__isnull=True
    ).exclude(
        level_of_endangerment=''
    ).order_by('-language_id').values(
        'language_name', 'level_of_endangerment', 'legacy_endangerment_level', 'country'
    )
    latest_list = []
    seen_names = set()
    for item in latest_languages:
        language_name = (item['language_name'] or '').strip()
        if not language_name or language_name in seen_names:
            continue
        seen_names.add(language_name)
        item['legacy_label'] = LEGACY_LEVEL_LABELS.get(
            item['legacy_endangerment_level'], '未分类')
        latest_list.append(item)
        if len(latest_list) >= 5:
            break

    context = {
        'name': name,
        'username': user.username if user else '',
        'is_admin': is_admin == 1 if user else False,
        'chart_data': chart_data,
        'total_languages': total_languages,
        'distinct_languages': distinct_languages,
        'endangered_count': endangered_count,
        'total_speakers': total_speakers,
        'avg_speakers': avg_speakers,
        'speaker_languages': overview['speaker_languages'],
        'risk_batches': overview['risk_batches'],
        'risk_total': overview['risk_total'],
        'family_count': family_count,
        'country_count': country_count,
        'australia_count': australia_count,
        'france_count': france_count,
        'total_posts': total_posts,
        'total_replies': total_replies,
        'total_users': total_users,
        'top_languages': top_list,
        'latest_languages': latest_list,
    }

    return render(request, 'language.html', context)


@login_required_redirect
@csrf_protect
def language_list(request):
    """
    语言数据列表视图 - 支持增删改查和多格式批量导入

    URL: /Dashboard/language_list/
    Methods: GET, POST
    """
    user, name, _ = get_user_context(request)

    if request.method == 'GET':
        return _handle_language_list_get(request, user, name)
    else:
        response = _handle_language_list_post(request, user, name)
        invalidate_language_stats_cache()
        return response


def _handle_language_list_get(request, user, name):
    """处理语言列表 GET 请求"""
    sort_field = request.GET.get('sort', 'language_id')
    order = request.GET.get('order', 'asc')
    page_number = request.GET.get('page', 1)

    allowed_sort_fields = [
        'language_id', 'language_name', 'level_of_endangerment',
        'number_of_speakers', 'speaker_trends', 'country'
    ]
    if sort_field not in allowed_sort_fields:
        sort_field = 'language_id'

    queryset = Language.objects.all()

    # 最小筛选参数：供洞察页「正在复苏」卡片跳转查看全部，沿用现有列表页
    legacy_level = request.GET.get('legacy_level', '')
    if legacy_level == 'awakening':
        queryset = queryset.filter(legacy_endangerment_level='awakening')

    if order == 'desc':
        queryset = queryset.order_by(f'-{sort_field}')
    else:
        queryset = queryset.order_by(sort_field)

    paginator, page_obj = get_paginated_languages(queryset, page_number)

    # 获取用户的管理员标识
    is_admin = getattr(user, 'admin', 0) == 1 if user else False

    csv_result = request.session.pop('csv_import_result', None)

    context = {
        'languages': page_obj,
        'paginator': paginator,
        'page_obj': page_obj,
        'page_numbers': pagination_window(page_obj.number, paginator.num_pages),
        'query_prefix': f'sort={sort_field}&order={order}&' + (
            f'legacy_level={legacy_level}&' if legacy_level == 'awakening' else ''),
        'legacy_level': legacy_level,
        'csv_result': csv_result,
        'data': get_chart_data(),
        'name': name,
        'username': user.username if user else '',
        'is_admin': is_admin,
        'sort_field': sort_field,
        'order': order,
        'endangerment_levels': ENDANGERMENT_LEVELS,
        'risk_alerts': get_alerts(limit=8, min_high_prob=0.75),
        'risk_stats': get_risk_stats(),
    }

    return render(request, 'language_list.html', context)


def _handle_language_list_post(request, user, name):
    """处理语言列表 POST 请求（增删改查操作）"""
    # 检查是否为管理员
    is_admin = getattr(user, 'admin', 0) == 1 if user else False
    if not is_admin:
        messages.error(request, "权限不足，只有管理员才能进行此操作")
        return redirect('/Dashboard/language_list/')

    try:
        if 'addBtn' in request.POST:
            return _handle_add_language(request, user)
        elif 'updateBtn' in request.POST:
            return _handle_update_language(request, user)
        elif 'deleteBtn' in request.POST:
            return _handle_delete_language(request, user)
        elif 'fileBtn' in request.POST:
            return _handle_file_import(request, user)
        else:
            messages.warning(request, "未知的操作类型")
            return redirect('/Dashboard/language_list/')

    except Exception as e:
        logger.error(f"语言列表操作异常: {str(e)}", exc_info=True)
        messages.error(request, f"操作失败: {str(e)}")
        return redirect('/Dashboard/language_list/')


def _handle_add_language(request, user):
    """处理新增语言"""
    form = LanguageForm(request.POST)

    if not form.is_valid():
        error_msg = '; '.join([
            f"{field}: {', '.join(errors)}"
            for field, errors in form.errors.items()
        ])
        messages.error(request, f"表单验证失败: {error_msg}")
        return redirect('/Dashboard/language_list/')

    language_name = form.cleaned_data['language_name']

    if check_duplicate_language(language_name):
        messages.warning(request, f"语言 '{language_name}' 已存在，请勿重复添加")
        return redirect('/Dashboard/language_list/')

    with transaction.atomic():
        language_obj = form.save()
        logger.info(f"用户 {user.username} 新增语言: {language_name} (ID: {language_obj.language_id})")

    messages.success(request, f"成功添加语言: {language_name}")
    return redirect('/Dashboard/language_list/')


def _handle_update_language(request, user):
    """处理更新语言"""
    language_id = request.POST.get('language_id', '').strip()

    if not language_id:
        messages.error(request, "更新失败: 未提供语言 ID")
        return redirect('/Dashboard/language_list/')

    try:
        language_id = int(language_id)
    except ValueError:
        messages.error(request, "更新失败: ID 格式错误")
        return redirect('/Dashboard/language_list/')

    try:
        language_obj = Language.objects.get(language_id=language_id)
    except Language.DoesNotExist:
        messages.error(request, f"更新失败: 未找到 ID 为 {language_id} 的语言")
        return redirect('/Dashboard/language_list/')

    form = LanguageForm(request.POST, instance=language_obj)

    if not form.is_valid():
        error_msg = '; '.join([
            f"{field}: {', '.join(errors)}"
            for field, errors in form.errors.items()
        ])
        messages.error(request, f"表单验证失败: {error_msg}")
        return redirect('/Dashboard/language_list/')

    new_name = form.cleaned_data['language_name']

    if check_duplicate_language(new_name, exclude_id=language_id):
        messages.warning(request, f"语言名称 '{new_name}' 已被其他语言使用")
        return redirect('/Dashboard/language_list/')

    with transaction.atomic():
        form.save()
        logger.info(f"用户 {user.username} 更新语言: {new_name} (ID: {language_id})")

    messages.success(request, f"成功更新语言: {new_name}")
    return redirect('/Dashboard/language_list/')


def _archive_deleted_language(language_obj):
    """删除前把整行数据写入本地审计文件，便于误删恢复。"""
    import json
    from datetime import datetime
    from django.conf import settings
    from django.forms.models import model_to_dict

    archive_dir = os.path.join(settings.BASE_DIR, 'backups')
    os.makedirs(archive_dir, exist_ok=True)
    archive_file = os.path.join(archive_dir, 'deleted_languages.jsonl')
    payload = {
        'deleted_at': datetime.now().isoformat(timespec='seconds'),
        'deleted_by': getattr(language_obj, '_deleted_by', ''),
        'record': model_to_dict(language_obj),
    }
    with open(archive_file, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + '\n')


def _handle_delete_language(request, user):
    """处理删除语言"""
    language_id = request.POST.get('language_id', '').strip()

    if not language_id:
        messages.error(request, "删除失败: 未提供语言 ID")
        return redirect('/Dashboard/language_list/')

    try:
        language_id = int(language_id)
    except ValueError:
        messages.error(request, "删除失败: ID 格式错误")
        return redirect('/Dashboard/language_list/')

    try:
        language_obj = Language.objects.get(language_id=language_id)
    except Language.DoesNotExist:
        messages.error(request, f"删除失败: 未找到 ID 为 {language_id} 的语言")
        return redirect('/Dashboard/language_list/')

    language_name = language_obj.language_name
    language_obj._deleted_by = user.username

    with transaction.atomic():
        _archive_deleted_language(language_obj)
        language_obj.delete()
        logger.info(f"用户 {user.username} 删除语言: {language_name} (ID: {language_id})")

    messages.success(request, f"成功删除语言: {language_name}")
    return redirect('/Dashboard/language_list/')


def _flush_import_batch(languages_to_create, error_messages, fmt_label, sheet_name):
    """写入一批（≤CSV_BATCH_SIZE 条），返回 (成功数增量, 失败数增量)。"""
    if not languages_to_create:
        return 0, 0
    batch_size = len(languages_to_create)
    source = f"{fmt_label}" + (f" / {sheet_name}" if sheet_name else "")
    try:
        with transaction.atomic():
            Language.objects.bulk_create(languages_to_create)
        logger.info(f"{source} 批量导入 {batch_size} 条语言数据")
        return batch_size, 0
    except Exception as e:
        logger.error(f"{source} 批量插入失败: {str(e)}", exc_info=True)
        # 数据库层面的拒绝（如字段超长）不能定位到具体行时，逐条重试，
        # 让好行仍然入库、坏行单独报错，避免整批被拖垮。
        saved, failed = 0, 0
        for obj in languages_to_create:
            try:
                with transaction.atomic():
                    obj.save()
                saved += 1
            except Exception as row_error:
                failed += 1
                error_messages.append(
                    f"语言 '{obj.language_name}' 写入失败: {row_error}"
                )
        if saved:
            logger.info(f"{source} 逐条回退写入 {saved} 条语言数据")
        error_messages.append(f"批量插入失败（{source}）: {str(e)}")
        return saved, failed


def _handle_file_import(request, user):
    """
    处理多格式批量导入（csv/txt/tsv/md/xlsx/xls/json）。

    流程：格式探测 → 上传校验 → 适配器解析 → 表头/列名归一化 → 8 列字符串
    → 复用 parse_csv_row / 去重 / bulk_create / session 结果。
    去重、批量写入、结果展示与原本 CSV 路径保持一致，仅「读文件」这一层
    换成了可插拔适配器。
    """
    uploaded_file = request.FILES.get('myFile')
    filename = getattr(uploaded_file, 'name', '') if uploaded_file else ''

    fmt, error_msg = import_parsers.detect_format(uploaded_file)
    if not fmt:
        messages.error(request, f"文件验证失败: {error_msg}")
        return redirect('/Dashboard/language_list/')

    is_valid, error_msg = import_parsers.validate_upload_file(uploaded_file, fmt)
    if not is_valid:
        messages.error(request, f"文件验证失败: {error_msg}")
        return redirect('/Dashboard/language_list/')

    try:
        parsed = import_parsers.parse_import_file(fmt, uploaded_file)
    except import_parsers.ImportFormatError as e:
        logger.warning(f"导入文件解析失败 [{filename}]: {e}")
        messages.error(request, f"文件解析失败: {e}")
        return redirect('/Dashboard/language_list/')
    except Exception as e:
        logger.error(f"导入文件解析异常 [{filename}]: {str(e)}", exc_info=True)
        messages.error(request, f"文件解析失败: {str(e)}")
        return redirect('/Dashboard/language_list/')

    fmt_label = parsed.format_label
    sheet_name = parsed.sheet_name
    location = sheet_name or fmt_label

    success_count = 0
    error_count = 0
    error_messages = []
    languages_to_create = []
    seen_names = set()

    for line_number, row, row_error in import_parsers.iter_normalized_rows(parsed):
        if row_error:
            error_count += 1
            error_messages.append(f"[{location} {row_error}]")
            continue

        is_valid_row, parsed_data, error_msg = parse_csv_row(row, line_number)
        if not is_valid_row:
            error_count += 1
            error_messages.append(f"[{location}] {error_msg}")
            continue

        normalized_name = parsed_data['language_name'].strip().lower()
        if normalized_name in seen_names:
            error_count += 1
            error_messages.append(
                f"[{location}] 第 {line_number} 行: 语言 '{parsed_data['language_name']}' 在文件中重复"
            )
            continue
        if check_duplicate_language(parsed_data['language_name']):
            error_count += 1
            error_messages.append(
                f"[{location}] 第 {line_number} 行: 语言 '{parsed_data['language_name']}' 已存在"
            )
            continue

        seen_names.add(normalized_name)
        languages_to_create.append(Language(**parsed_data))

        if len(languages_to_create) >= CSV_BATCH_SIZE:
            saved, failed = _flush_import_batch(
                languages_to_create, error_messages, fmt_label, sheet_name,
            )
            success_count += saved
            error_count += failed
            languages_to_create = []

    saved, failed = _flush_import_batch(
        languages_to_create, error_messages, fmt_label, sheet_name,
    )
    success_count += saved
    error_count += failed

    request.session['csv_import_result'] = {
        'success': success_count,
        'failed': error_count,
        'errors': error_messages[:500],
        # 新增字段：让结果区能显示「从哪种格式导入」
        'format': fmt_label,
        'filename': filename,
        'sheet': sheet_name,
    }

    logger.info(
        f"用户 {user.username} 从 {fmt_label} 文件 {filename} 导入语言数据: "
        f"成功 {success_count} 条，失败 {error_count} 条"
    )

    if success_count > 0:
        messages.success(request, f"成功从 {fmt_label} 导入 {success_count} 条语言数据")

    if error_count > 0:
        display_errors = error_messages[:5]
        if len(error_messages) > 5:
            display_errors.append(f"... 还有 {len(error_messages) - 5} 条错误")
        error_text = "; ".join(display_errors)
        messages.warning(request, f"导入完成，{error_count} 条失败: {error_text}")

    if success_count == 0 and error_count == 0:
        messages.info(request, "文件为空或未包含有效数据")

    return redirect('/Dashboard/language_list/')


@login_required_redirect
@require_GET
def import_template(request, fmt):
    """下载指定格式的批量导入模板（仅登录用户可用）。"""
    try:
        content, content_type, filename = import_parsers.build_template(fmt)
    except import_parsers.ImportFormatError as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    except Exception as e:
        logger.error(f"生成导入模板失败: {str(e)}", exc_info=True)
        return JsonResponse({'status': 'error', 'message': '模板生成失败'}, status=500)

    response = HttpResponse(content, content_type=content_type)
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Content-Length'] = str(len(content))
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@login_required_redirect
def language_search(request):
    """
    语言数据搜索视图 - 支持多条件模糊搜索

    URL: /Dashboard/language_search/
    Method: GET
    """
    from django.db.models import Q

    user, name, is_admin = get_user_context(request)

    search_query = request.GET.get('q', '').strip()
    search_type = request.GET.get('search_type', 'all')
    page_number = request.GET.get('page', 1)

    # 搜索关键词只做长度限制；不按字符集过滤，否则西里尔文、阿拉伯文、
    # 带变音符的拉丁文等原生文字会被直接清空。
    if len(search_query) > MAX_SEARCH_LENGTH:
        search_query = search_query[:MAX_SEARCH_LENGTH]

    allowed_types = ['name', 'family', 'country', 'all']
    if search_type not in allowed_types:
        search_type = 'all'

    if search_query:
        if search_type == 'name':
            queryset = Language.objects.filter(Q(language_name__icontains=search_query))
        elif search_type == 'family':
            queryset = Language.objects.filter(Q(language_family__icontains=search_query))
        elif search_type == 'country':
            queryset = Language.objects.filter(Q(country__icontains=search_query))
        else:
            queryset = Language.objects.filter(
                Q(language_name__icontains=search_query) |
                Q(language_family__icontains=search_query) |
                Q(country__icontains=search_query) |
                Q(additional_notes__icontains=search_query)
            ).distinct()
    else:
        # 空关键词不返回全表：既慢又容易被误读为“检索结果”，直接渲染空态
        queryset = Language.objects.none()

    queryset = queryset.order_by('-language_id')

    paginator, page_obj = get_paginated_languages(queryset, page_number)

    # 趋势标签/颜色/图标在视图层统一映射，模板不再比较原始编码，
    # 旧库遗留的 Increasing / Decreasing 也会正常显示
    for lang in page_obj:
        label, _icon, color = _speaker_trend_presentation(lang.speaker_trends)
        lang.speaker_trend_label = label
        lang.speaker_trend_color = color
        lang.speaker_trend_icon_class = _speaker_trend_icon_class(lang.speaker_trends)

    context = {
        'languages': page_obj,
        'paginator': paginator,
        'page_obj': page_obj,
        'page_numbers': pagination_window(page_obj.number, paginator.num_pages),
        'search_query': search_query,
        'search_type': search_type,
        'name': name,
        'username': user.username if user else '',
        'is_admin': is_admin == 1 if user else False,
        'endangerment_levels': ENDANGERMENT_LEVELS,
        'result_count': paginator.count
    }

    return render(request, 'language_search.html', context)


@login_required_redirect
def user_management(request):
    """
    用户管理页面 - 仅管理员可见

    URL: /Dashboard/user_management/
    Method: GET
    """
    from django.db.models import Count, Q

    user, name, is_admin = get_user_context(request)

    # 检查是否为管理员
    if str(is_admin) != '1':
        messages.error(request, "权限不足，只有管理员才能访问此页面")
        return redirect('/Dashboard/language/')

    from User.models import User, UserProfile
    from Community.models import Post, Reply

    # 引导账号从环境变量读取，不再把用户名写死在代码里
    super_admin_username = getattr(settings, 'SUPER_ADMIN_USERNAME', '')
    is_super_admin = bool(
        user and user.is_admin and super_admin_username and user.username == super_admin_username
    )

    # 权限筛选：all / admin / expert / normal
    current_role = request.GET.get('role', 'all')
    if current_role not in ('all', 'admin', 'expert', 'normal'):
        current_role = 'all'

    from django.core.paginator import Paginator
    from types import SimpleNamespace

    # 统计走一次聚合；分页走 QuerySet，避免把全部活跃用户读进内存
    active_users = User.objects.filter(is_active=True)
    role_stats = active_users.aggregate(
        total_count=Count('username'),
        admin_count=Count('username', filter=Q(admin=1)),
        expert_count=Count('username', filter=Q(expert=1)),
        normal_count=Count('username', filter=Q(admin=0, expert=0)),
    )

    users_qs = active_users.annotate(
        post_count=Count('posts', filter=Q(posts__status='published')),
        reply_count=Count('replies', filter=Q(replies__is_deleted=False))
    ).order_by('username')

    if current_role == 'admin':
        users_qs = users_qs.filter(admin=1)
    elif current_role == 'expert':
        users_qs = users_qs.filter(expert=1)
    elif current_role == 'normal':
        users_qs = users_qs.filter(admin=0, expert=0)

    paginator = Paginator(users_qs, 20)
    # 角色筛选后的总数已在聚合里算过，直接复用，省掉 Paginator 的 count 查询
    role_total = {
        'all': role_stats['total_count'],
        'admin': role_stats['admin_count'],
        'expert': role_stats['expert_count'],
        'normal': role_stats['normal_count'],
    }[current_role]
    paginator.count = role_total
    page_obj = paginator.get_page(request.GET.get('page', 1))

    # 仅包装当前页的 20 条，模板沿用 item.user / item.post_count 结构
    users_data = [
        SimpleNamespace(
            user=u,
            post_count=u.post_count,
            reply_count=u.reply_count,
        )
        for u in page_obj.object_list
    ]

    total_count = role_stats['total_count']
    admin_count = role_stats['admin_count']
    expert_count = role_stats['expert_count']
    normal_count = role_stats['normal_count']

    context = {
        'name': name,
        'username': user.username if user else '',
        'is_admin': True,
        'is_super_admin': is_super_admin,
        'super_admin_username': super_admin_username,
        'users_data': users_data,
        'page_obj': page_obj,
        'page_numbers': pagination_window(page_obj.number, paginator.num_pages),
        'current_role': current_role,
        'total_count': total_count,
        'admin_count': admin_count,
        'normal_count': normal_count,
        'expert_count': expert_count,
    }
    return render(request, 'user_management.html', context)


@login_required_redirect
@csrf_protect
def user_management_post(request):
    """
    用户管理操作 - 仅超级管理员可用

    URL: /Dashboard/user_management/ POST
    """
    user, name, is_admin = get_user_context(request)

    # 检查是否为管理员
    if str(is_admin) != '1':
        return JsonResponse({'success': False, 'message': '权限不足'}, status=403)

    from User.models import User
    action = request.POST.get('action', '')
    target_username = request.POST.get('username', '').strip()

    if not target_username:
        return JsonResponse({'success': False, 'message': '未指定用户'})

    try:
        target_user = User.objects.get(username=target_username)
    except User.DoesNotExist:
        return JsonResponse({'success': False, 'message': '用户不存在'})

    super_admin_username = getattr(settings, 'SUPER_ADMIN_USERNAME', '')
    is_super_admin = bool(
        user and user.is_admin and super_admin_username and user.username == super_admin_username
    )

    # 防止操作自己
    if user is None or target_username == user.username:
        if action == 'delete':
            return JsonResponse({'success': False, 'message': '不能删除自己'})
        return JsonResponse({'success': False, 'message': '不能修改自己的权限'})

    # 管理员账号互相保护，只有引导账号可以调整管理员角色
    if target_user.admin == 1 and not is_super_admin:
        return JsonResponse({'success': False, 'message': '管理员账号只能由超级管理员调整'}, status=403)

    if action in ('set_admin', 'set_normal'):
        if not is_super_admin:
            return JsonResponse({'success': False, 'message': '只有超级管理员才能调整管理员角色'}, status=403)
    elif action in ('set_expert', 'unset_expert', 'delete'):
        if target_user.admin == 1:
            return JsonResponse({'success': False, 'message': '不能修改管理员账号'}, status=403)
    else:
        return JsonResponse({'success': False, 'message': '未知操作'})

    if action == 'set_admin':
        target_user.admin = 1
        target_user.save(update_fields=['admin'])
        return JsonResponse({'success': True, 'message': f'已将 {target_username} 设为管理员'})
    elif action == 'set_normal':
        target_user.admin = 0
        target_user.save(update_fields=['admin'])
        return JsonResponse({'success': True, 'message': f'已将 {target_username} 设为普通用户'})
    elif action == 'set_expert':
        target_user.expert = 1
        target_user.save(update_fields=['expert'])
        return JsonResponse({'success': True, 'message': f'已将 {target_username} 设为专家'})
    elif action == 'unset_expert':
        target_user.expert = 0
        target_user.save(update_fields=['expert'])
        return JsonResponse({'success': True, 'message': f'已取消 {target_username} 的专家资格'})
    elif action == 'delete':
        target_user.delete()
        return JsonResponse({'success': True, 'message': f'已删除用户 {target_username}'})


def _fetch_vitality_dimensions(vitality):
    """一次查询取回代际传承、使用者趋势、使用领域三张查找表的记录。

    三张表都是 6 行的静态参考表，通过 UNION 合并成一条 SQL，
    避免每个详情页请求额外产生 3 条独立查询。
    """
    from django.db.models import Value, CharField
    from Dashboard.models import (
        Transmission, SpeakerNumberTrend, DomainOfUse,
    )

    specs = (
        ('transmission', Transmission, vitality.transmission_id),
        ('trend', SpeakerNumberTrend, vitality.speaker_number_trends_id),
        ('domain', DomainOfUse, vitality.domains_of_use_id),
    )
    querysets = [
        model.objects.filter(id=pid).annotate(
            kind=Value(kind, output_field=CharField()),
        ).values('kind', 'id', 'level', 'description')
        for kind, model, pid in specs if pid is not None
    ]
    if not querysets:
        return None, None, None

    rows = querysets[0].union(*querysets[1:]) if len(querysets) > 1 else querysets[0]
    models_by_kind = {kind: model for kind, model, _ in specs}
    records = {}
    for row in rows:
        model = models_by_kind[row['kind']]
        records[row['kind']] = model(
            id=row['id'], level=row['level'], description=row['description'])
    return (
        records.get('transmission'),
        records.get('trend'),
        records.get('domain'),
    )


def language_detail(request, language_id):
    """
    语言详情页 - 展示语言的详细信息、相关帖子、统计数据

    URL: /Dashboard/language/<int:language_id>/
    Method: GET
    """
    from django.db.models import Q
    from Dashboard.models import (
        LanguageLocation, LanguageVitality, SpeakerData, BibliographyLink,
        LanguageSource, LanguageOrthography, LanguageContext,
        LanguageLocationDetail, LanguageMedia, LanguageActivity, LanguageSample,
        Country, LanguageCountry,
    )
    from Dashboard.sample_views import SAMPLE_TYPES, sample_media
    from Community.models import Post, Like

    user, name, is_admin = get_user_context(request)

    # 获取语言详情
    try:
        lang = Language.objects.get(language_id=language_id)
    except Language.DoesNotExist:
        from django.http import Http404
        raise Http404('语言不存在')

    code_id = lang.language_id

    # 获取位置信息（兼容层），并校验经纬度可用于地图
    location = LanguageLocation.objects.filter(language_name=lang.language_name).first()
    location_valid = False
    if location:
        try:
            float(location.longitude)
            float(location.latitude)
            location_valid = True
        except (TypeError, ValueError):
            location_valid = False

    # 获取濒危等级中文标签（本系统 UNESCO 五级）
    endangerment_label = lang.legacy_level_display

    # 活力评估（含三个维度）
    # 一次取回全部活力记录：既作为档案计数，也用于选出首选记录，避免额外 COUNT 查询
    vitality_records = list(LanguageVitality.objects.filter(
        code_id=code_id).order_by('-preferred', 'id'))
    vitality = vitality_records[0] if vitality_records else None
    vitality_info = None
    if vitality:
        transmission, trend, domain = _fetch_vitality_dimensions(vitality)
        vitality_info = {
            'record': vitality,
            'transmission': transmission,
            'trend': trend,
            'domain': domain,
            'source': None,
            # 等级编码统一在视图层转成中文标签，模板不再直接输出源表编号
            'transmission_label': _transmission_label(transmission.level) if transmission else '',
            'trend_label': _speaker_trend_presentation(trend.level)[0] if trend else '',
            'domain_label': _domain_label(domain.level) if domain else '',
        }

    # 使用者记录：优先 preferred，缺失字段时选信息最全的一条
    speaker_records = list(SpeakerData.objects.filter(
        code_id=code_id).order_by('-preferred', 'id'))
    speaker = None
    if speaker_records:
        fields = ['speaker_number', 'children', 'young_adults',
                  'older_adults', 'elders', 'ethnic_population']
        speaker = max(speaker_records, key=lambda r: sum(
            1 for f in fields if getattr(r, f) is not None))

    speaker_demographics = []
    if speaker:
        demo_items = [
            ('儿童', speaker.children),
            ('青年', speaker.young_adults),
            ('老年', speaker.older_adults),
            ('长老', speaker.elders),
        ]
        max_demo = max([value for _, value in demo_items if value] or [1]) or 1
        speaker_demographics = [{
            'label': label,
            'value': value or 0,
            'pct': round((value or 0) / max_demo * 100, 1),
        } for label, value in demo_items]

    # 文献：只展示真实来源，占位行不展示
    # 一次取回全部关联来源：关联数即 source_ids 长度，真实条数即有效来源数，
    # 无需再发两条 COUNT 查询
    source_ids = list(BibliographyLink.objects.filter(
        code_id=code_id).values_list('source_id', flat=True))
    bibliography_count = len(source_ids)
    real_sources = list(LanguageSource.objects.filter(
        id__in=source_ids, is_placeholder=False
    ).exclude(title='').order_by('year'))
    bibliography = real_sources[:10]
    real_bibliography_count = len(real_sources)

    # 活力评估来源通常也在文献关联中，优先复用已加载的来源，避免重复查询
    if vitality_info is not None and vitality.source_id is not None:
        vitality_source = next(
            (s for s in real_sources if s.id == vitality.source_id), None)
        if vitality_source is None:
            vitality_source = LanguageSource.objects.filter(
                id=vitality.source_id).first()
        vitality_info['source'] = vitality_source

    # 正字法：只展示有内容的记录
    # 一次取回全部记录，展示仍按原规则只扫描前 30 条，总数直接用长度
    orthography_records = list(LanguageOrthography.objects.filter(
        code_id=code_id).order_by('-preferred', 'id'))
    orthography = []
    for record in orthography_records[:30]:
        if (record.scripts or record.public_comment
                or record.competing_orthographies or record.standard_orthography):
            orthography.append(record)
        if len(orthography) >= 5:
            break
    orthography_count = len(orthography_records)

    language_context = LanguageContext.objects.filter(
        code_id=code_id).order_by('-preferred', 'id').first()
    location_records = list(LanguageLocationDetail.objects.filter(
        code_id=code_id).order_by('-preferred', 'id'))
    locations = location_records[:5]
    media_records = list(LanguageMedia.objects.filter(code_id=code_id))
    media = media_records[:6]
    activity_records = list(LanguageActivity.objects.filter(
        code_id=code_id).order_by('-date', '-id'))
    activities = activity_records[:10]

    # 一次取回全部未移除样本：展示仍取前 6 条有标题的，总数直接用长度
    sample_records = list(LanguageSample.objects.filter(
        code_id=code_id, removed=False).order_by(
        '-featured', '-view_count', '-id'))
    samples = [s for s in sample_records if s.title][:6]
    for sample in samples:
        sample.thumbnail, sample.play_url = sample_media(sample)
        sample.type_label = SAMPLE_TYPES.get(sample.sample_type, '其他')

    data_counts = {
        'vitality': len(vitality_records),
        'speaker': len(speaker_records),
        'bibliography': bibliography_count,
        'bibliography_real': real_bibliography_count,
        'orthography': orthography_count,
        'location': len(location_records),
        'activity': len(activity_records),
        'media': len(media_records),
        'samples': len(sample_records),
    }

    # 获取相关帖子（名称为空时不能用空串做 icontains，否则会匹配全部帖子）
    language_name = (lang.language_name or '').strip()
    related_post_filter = Q(related_language=lang)
    if language_name:
        related_post_filter |= Q(content__icontains=language_name)
    related_posts = Post.objects.filter(
        related_post_filter, status='published'
    ).order_by('-created_at')[:10]

    # 获取同语系的语言
    related_languages = []
    if lang.language_family:
        related_languages = Language.objects.filter(
            language_family=lang.language_family
        ).exclude(language_id=lang.language_id)[:6]

    # 获取同国家的语言（基于 language_country_map 的完整多国关系）
    # 国家 ID 用子查询直接过滤，省去单独物化 ID 列表的查询
    country_id_subquery = LanguageCountry.objects.filter(
        language_id=code_id).values_list('country_id', flat=True)
    countries = list(Country.objects.filter(
        id__in=country_id_subquery).values_list('name', flat=True))
    same_country_languages = []
    if countries:
        # 先取其他语言 ID（保持原有 LIMIT 6 的选取顺序），再取语言对象，
        # 保证与原实现的条目选择完全一致
        other_ids = list(LanguageCountry.objects.filter(
            country_id__in=country_id_subquery
        ).exclude(language_id=code_id).values_list(
            'language_id', flat=True).distinct()[:6])
        same_country_languages = Language.objects.filter(
            language_id__in=other_ids)

    # 统计信息
    post_count = Post.objects.filter(
        related_post_filter, status='published'
    ).count()

    # 展示字段统一在视图层转换，模板只负责输出
    trend_label, trend_icon, trend_color = _speaker_trend_presentation(lang.speaker_trends)
    transmission_label = _transmission_label(lang.intergenerational_transmission)

    context = {
        'language': lang,
        'location': location,
        'location_valid': location_valid,
        'endangerment_label': endangerment_label,
        'endangerment_class': lang.legacy_endangerment_level or 'unknown',
        'speaker_trend_label': trend_label,
        'speaker_trend_icon': trend_icon,
        'speaker_trend_color': trend_color,
        'transmission_label': transmission_label,
        'vitality_info': vitality_info,
        'speaker': speaker,
        'speaker_demographics': speaker_demographics,
        'bibliography': bibliography,
        'orthography': orthography,
        'language_context': language_context,
        'locations': locations,
        'media': media,
        'activities': activities,
        'samples': samples,
        'data_counts': data_counts,
        'related_posts': related_posts,
        'related_languages': related_languages,
        'same_country_languages': same_country_languages,
        'countries': countries,
        'post_count': post_count,
        'risk': get_risk_profile(code_id),
        'risk_meta': get_service_meta(),
        'name': name,
        'username': user.username if user else '',
        'is_admin': is_admin == 1 if user else False,
    }

    return render(request, 'language_detail.html', context)


@login_required_redirect
def admin_dashboard(request):
    """
    管理员仪表盘 - 展示系统关键指标和统计数据

    URL: /Dashboard/admin_dashboard/
    Method: GET
    """
    from django.db.models import Count, Sum, Avg, Q
    from django.utils import timezone
    from datetime import timedelta
    from Community.models import Post, Reply, Like, Report
    from User.models import User

    user, name, is_admin = get_user_context(request)

    # 检查管理员权限
    if is_admin != 1:
        messages.error(request, '权限不足')
        return redirect('Dashboard:language')

    # 时间范围
    now = timezone.now()
    week_ago = now - timedelta(days=7)

    # 语言统计（与首页共用 get_overview_stats，口径一致）
    overview = get_overview_stats()
    total_languages = overview['total_records']
    endangered_languages = overview['endangered']

    # 用户统计
    total_users = User.objects.filter(is_active=True).count()
    active_users_week = User.objects.filter(is_active=True, last_login__gte=week_ago).count()
    new_users_week = User.objects.filter(is_active=True, regtime__gte=week_ago).count()
    expert_users = User.objects.filter(is_active=True, expert=1).count()

    # 帖子统计：与社区首页保持一致，只统计已发布帖子；
    # 待审数单独统计，Reply 模型没有审核字段，因此不含回复。
    published_posts = Post.objects.filter(status='published')
    total_posts = published_posts.count()
    posts_week = published_posts.filter(created_at__gte=week_ago).count()
    posts_pending = Post.objects.filter(needs_moderation=True, moderation_queue='pending').count()

    # 回复统计
    total_replies = Reply.objects.filter(is_deleted=False).count()
    replies_week = Reply.objects.filter(created_at__gte=week_ago, is_deleted=False).count()

    # 举报统计
    reports_pending = Report.objects.filter(status='pending').count()
    reports_total = Report.objects.count()

    # 热门帖子
    hot_posts = Post.objects.filter(
        status='published'
    ).order_by('-view_count')[:5]

    # 最新注册用户
    new_users = User.objects.order_by('-regtime')[:5]

    context = {
        'name': name,
        'username': user.username,
        'is_admin': True,
        # 语言
        'total_languages': total_languages,
        'endangered_languages': endangered_languages,
        # 用户
        'total_users': total_users,
        'active_users_week': active_users_week,
        'new_users_week': new_users_week,
        'expert_users': expert_users,
        # 帖子
        'total_posts': total_posts,
        'posts_week': posts_week,
        'posts_pending': posts_pending,
        # 回复
        'total_replies': total_replies,
        'replies_week': replies_week,
        # 举报
        'reports_pending': reports_pending,
        'reports_total': reports_total,
        # 列表
        'hot_posts': hot_posts,
        'new_users': new_users,
    }

    return render(request, 'admin_dashboard.html', context)
