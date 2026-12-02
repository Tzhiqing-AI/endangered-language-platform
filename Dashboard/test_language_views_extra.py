"""语言管理视图补充测试：列表/详情/检索/分页、权限、名称兜底与批量导入。"""
from __future__ import annotations

import io
import json
import re

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from Dashboard import import_parsers, language_views
from Dashboard.common import display_language_name, display_name_source
from Dashboard.models import (
    Country, Language, LanguageCountry, LanguageLocation,
)
from Community.models import Post

FORM_DATA = {
    'language_name': '新语言',
    'level_of_endangerment': 'unsafe',
    'legacy_endangerment_level': 'unsafe',
    'number_of_speakers': '12',
    'speaker_trends': 'Stable',
    'intergenerational_transmission': 'some',
    'language_family': '测试语系',
    'country': '测试国',
    'additional_notes': '',
}


def _make_language(name='测试语言', **kwargs):
    data = {
        'language_name': name,
        'level_of_endangerment': 'unsafe',
        'legacy_endangerment_level': 'unsafe',
        'number_of_speakers': 100,
        'language_family': '语系A',
        'country': '国家A',
        **kwargs,
    }
    return Language.objects.create(**data)


@pytest.fixture
def quiet_side_effects(monkeypatch):
    """列表页使用真实风险产物会很慢，测试只关心视图分支。"""
    monkeypatch.setattr(language_views, 'get_alerts', lambda **kwargs: [])
    monkeypatch.setattr(language_views, 'get_risk_stats', lambda: {
        'total': 0, 'average_score': 0, 'high_count': 0,
        'calibration_status': 'missing', 'calibration_applied': False,
    })
    monkeypatch.setattr(language_views, 'get_chart_data', lambda: {})
    monkeypatch.setattr(language_views, 'get_risk_profile', lambda code_id: None)
    monkeypatch.setattr(language_views, 'get_service_meta', lambda: {})


def test_list_pagination_sort_and_invalid_params(auth_client, quiet_side_effects):
    for index in range(3):
        _make_language(f'批量语言{index}', number_of_speakers=index)

    response = auth_client.get(reverse('Dashboard:language_list'), {
        'sort': 'not_allowed', 'order': 'desc', 'page': 'bad',
    })
    assert response.status_code == 200
    assert response.context['page_obj'].number == 1
    assert response.context['sort_field'] == 'language_id'

    response = auth_client.get(reverse('Dashboard:language_list'), {
        'sort': 'number_of_speakers', 'order': 'desc', 'page': 999,
    })
    assert response.status_code == 200
    assert response.context['page_obj'].number == 1
    assert response.context['query_prefix'] == 'sort=number_of_speakers&order=desc&'


def test_search_without_query_returns_empty(auth_client, quiet_side_effects):
    """空关键词不再返回全表，直接渲染空态且计数为 0。"""
    _make_language('随便一个语言')
    response = auth_client.get(reverse('Dashboard:language_search'))
    assert response.status_code == 200
    assert response.context['result_count'] == 0
    assert list(response.context['languages']) == []
    html = response.content.decode()
    assert '请输入搜索关键词' in html
    assert '随便一个语言' not in html


@pytest.mark.parametrize('trend,expected_label', [
    ('-1', '稳定/增长'),
    ('3', '稳定下降'),
    ('Increasing', '增长'),
    ('stable', '稳定'),
])
def test_detail_speaker_trend_label(admin_client, quiet_side_effects, trend, expected_label):
    """原始编码/遗留字符串都应在视图层转成中文标签。"""
    lang = _make_language('趋势语言', speaker_trends=trend)
    response = admin_client.get(
        reverse('Dashboard:language_detail', args=[lang.language_id])
    )
    assert response.context['speaker_trend_label'] == expected_label


@pytest.mark.parametrize('code,expected_label', [
    ('1', '多数成人+部分儿童'),
    ('2', '多数成人，儿童少'),
    ('many', '多数人使用'),
])
def test_detail_transmission_label(admin_client, quiet_side_effects, code, expected_label):
    lang = _make_language('传承语言', intergenerational_transmission=code)
    response = admin_client.get(
        reverse('Dashboard:language_detail', args=[lang.language_id])
    )
    assert response.context['transmission_label'] == expected_label


def test_language_list_header_uses_sequence(auth_client, quiet_side_effects):
    """表头为“序号”，与单元格的 forloop.counter 语义一致。"""
    _make_language('列表语言')
    response = auth_client.get(reverse('Dashboard:language_list'))
    html = response.content.decode()
    assert '<th>序号</th>' in html
    assert '<th>ID</th>' not in html


def test_language_list_actions_only_for_admin(auth_client, admin_client, quiet_side_effects):
    """编辑/删除按钮只对管理员渲染；空态文案按权限分支。"""
    _make_language('权限语言')
    url = reverse('Dashboard:language_list')

    html_user = auth_client.get(url).content.decode()
    assert 'openUpdateModal' not in html_user
    assert 'openDeleteModal' not in html_user

    html_admin = admin_client.get(url).content.decode()
    assert 'openUpdateModal' in html_admin
    assert 'openDeleteModal' in html_admin


def test_static_assets_use_unified_version(django_client, settings, db):
    """模板中的本地 CSS/JS 统一带 ?v={{ static_version }}。"""
    response = django_client.get(reverse('Dashboard:language'))
    html = response.content.decode()
    assert 'bootstrap.min.css?v=%s' % settings.STATIC_VERSION in html
    assert 'language_home.css?v=%s' % settings.STATIC_VERSION in html


def _extract_login_patterns(html):
    """从模板内联 JS 中取出 loginRequiredPatterns，转成 Python 正则。"""
    block = re.search(r'const loginRequiredPatterns = \[(.*?)\];', html, re.S)
    assert block, '模板中未找到 loginRequiredPatterns'
    patterns = []
    for line in block.group(1).splitlines():
        line = line.strip().rstrip(',')
        if not line.startswith('/') or not line.endswith('/'):
            continue
        # JS 正则里的 \/ 转义在 Python 中不需要
        patterns.append(re.compile(line[1:-1].replace(r'\/', '/')))
    return patterns


def test_login_interceptor_uses_real_community_path(django_client, db):
    """未登录拦截按路由模式命中，既覆盖真实发帖路径，也不误伤公开页面。"""
    response = django_client.get(reverse('Community:community_home'))
    html = response.content.decode()
    patterns = _extract_login_patterns(html)
    assert patterns, '登录拦截模式为空'

    def intercepted(path):
        return any(pattern.search(path) for pattern in patterns)

    # 真实需要登录的社区路由必须命中（含发帖与写操作）
    assert intercepted(reverse('Community:create_post'))
    assert intercepted(reverse('Community:edit_post', args=[1]))
    assert intercepted(reverse('Community:like_post', args=[1]))
    assert intercepted(reverse('Community:send_message', args=['someone']))
    assert intercepted(reverse('Community:messages'))
    assert intercepted(reverse('Community:social_graph', args=['someone']))

    # 原先写错的路径不应出现在模式里，也不该命中
    assert not intercepted('/Community/create/')

    # 公开页面不能被拦截：社区首页、帖子详情、搜索、用户主页
    assert not intercepted(reverse('Community:community_home'))
    assert not intercepted(reverse('Community:post_detail', args=[1]))
    assert not intercepted(reverse('Community:search_posts'))
    assert not intercepted(reverse('Community:user_profile', args=['someone']))

    # 整体豁免 /Community/ 的旧写法已移除（页面自动弹框的 exemptPaths 不受影响）
    assert "const exemptPaths = ['/Dashboard/language/', '/Community/']" not in html


def test_translation_page_has_no_swap_button(auth_client):
    """后端只支持译成中文，移除名不副实的「交换语言」按钮。"""
    response = auth_client.get(reverse('Dashboard:language_translation'))
    html = response.content.decode()
    assert response.status_code == 200
    assert '交换语言' not in html
    assert 'swap-btn' not in html
    assert 'swapText' not in html


@pytest.mark.parametrize('search_type,expected', [
    ('name', 0), ('family', 1), ('country', 1), ('all', 1), ('bad', 1),
])
def test_search_types(auth_client, quiet_side_effects, search_type, expected):
    _make_language('检索目标', language_family='唯一语系', country='唯一国家')

    response = auth_client.get(reverse('Dashboard:language_search'), {
        'q': '唯一', 'search_type': search_type,
    })
    assert response.status_code == 200
    assert response.context['search_type'] == (
        search_type if search_type in ('name', 'family', 'country', 'all') else 'all'
    )
    assert response.context['result_count'] == expected


def test_search_truncates_long_query(auth_client):
    long_query = 'x' * 500
    response = auth_client.get(reverse('Dashboard:language_search'), {'q': long_query})
    assert response.status_code == 200
    assert len(response.context['search_query']) <= 100
    assert response.context['search_query']


def test_list_and_search_require_login(django_client):
    assert django_client.get(reverse('Dashboard:language_list')).status_code == 302
    assert django_client.get(reverse('Dashboard:language_search')).status_code == 302


def test_detail_renders_with_related_data(admin_client, quiet_side_effects,
                                          test_user, test_category):
    lang = _make_language('详情语言', language_family='同族')
    LanguageLocation.objects.create(
        language_name=lang.language_name, longitude='120.1', latitude='30.2',
    )
    country = Country.objects.create(name='详情国')
    LanguageCountry.objects.create(id=1, language_id=lang.language_id,
                                   country_id=country.id)
    Post.objects.create(
        author=test_user, category=test_category, title='相关帖子',
        content='详情语言', status='published', related_language=lang,
    )

    response = admin_client.get(reverse('Dashboard:language_detail',
                                        args=[lang.language_id]))
    assert response.status_code == 200
    assert response.context['location_valid'] is True
    assert list(response.context['countries']) == ['详情国']
    assert response.context['post_count'] == 1


def test_detail_404(admin_client, quiet_side_effects):
    response = admin_client.get(reverse('Dashboard:language_detail', args=[999999]))
    assert response.status_code == 404


def test_non_admin_cannot_write(auth_client):
    response = auth_client.post(reverse('Dashboard:language_list'),
                                {'addBtn': '1', **FORM_DATA})
    assert response.status_code == 302
    assert not Language.objects.filter(language_name='新语言').exists()


def test_anonymous_cannot_write(django_client, db):
    response = django_client.post(reverse('Dashboard:language_list'),
                                  {'addBtn': '1', **FORM_DATA})
    assert response.status_code == 302
    assert not Language.objects.filter(language_name='新语言').exists()


def test_admin_add_invalid_duplicate_and_success(admin_client):
    response = admin_client.post(reverse('Dashboard:language_list'),
                                 {'addBtn': '1',
                                  **{**FORM_DATA, 'number_of_speakers': 'not-a-number'}})
    assert response.status_code == 302
    assert Language.objects.count() == 0

    _make_language('新语言')
    response = admin_client.post(reverse('Dashboard:language_list'),
                                 {'addBtn': '1', **FORM_DATA})
    assert response.status_code == 302
    assert Language.objects.count() == 1

    response = admin_client.post(reverse('Dashboard:language_list'),
                                 {'addBtn': '1', **FORM_DATA, 'language_name': '全新语言'})
    assert response.status_code == 302
    assert Language.objects.filter(language_name='全新语言').exists()


def test_admin_update_branches(admin_client):
    lang = _make_language('待更新')
    other = _make_language('已占用')

    for payload in ({}, {'language_id': 'abc'}, {'language_id': '999999'}):
        response = admin_client.post(reverse('Dashboard:language_list'),
                                     {'updateBtn': '1', **payload})
        assert response.status_code == 302

    response = admin_client.post(reverse('Dashboard:language_list'), {
        'updateBtn': '1', 'language_id': lang.language_id,
        **FORM_DATA, 'language_name': '已占用',
    })
    assert Language.objects.get(language_id=lang.language_id).language_name == '待更新'

    response = admin_client.post(reverse('Dashboard:language_list'), {
        'updateBtn': '1', 'language_id': lang.language_id,
        **FORM_DATA, 'language_name': '更新成功',
    })
    assert response.status_code == 302
    assert Language.objects.get(language_id=lang.language_id).language_name == '更新成功'
    assert other.language_name == '已占用'


def test_admin_delete_branches(admin_client, monkeypatch):
    monkeypatch.setattr(language_views, '_archive_deleted_language', lambda obj: None)
    lang = _make_language('待删除')

    for payload in ({}, {'language_id': 'abc'}, {'language_id': '999999'}):
        response = admin_client.post(reverse('Dashboard:language_list'),
                                     {'deleteBtn': '1', **payload})
        assert response.status_code == 302

    response = admin_client.post(reverse('Dashboard:language_list'), {
        'deleteBtn': '1', 'language_id': lang.language_id,
    })
    assert response.status_code == 302
    assert not Language.objects.filter(language_id=lang.language_id).exists()


def test_unknown_action_redirects(admin_client):
    response = admin_client.post(reverse('Dashboard:language_list'), {'other': '1'})
    assert response.status_code == 302


def test_csv_import_validation_and_rows(admin_client):
    _make_language('已存在语言')

    response = admin_client.post(reverse('Dashboard:language_list'), {'fileBtn': '1'})
    assert response.status_code == 302

    csv_content = (
        'name,level,speakers,trend,transmission,family,country,notes\n'
        'CSV语言1,unsafe,10,Stable,some,语系,国家,备注\n'
        'CSV语言1,unsafe,20,Stable,some,语系,国家,重复\n'
        '已存在语言,unsafe,30,Stable,some,语系,国家,已存在\n'
        ',unsafe,40,Stable,some,语系,国家,空名\n'
        'CSV坏行,unsafe,abc\n'
        '\n'
    )
    upload = SimpleUploadedFile('languages.csv', csv_content.encode('utf-8'),
                                content_type='text/csv')
    response = admin_client.post(reverse('Dashboard:language_list'),
                                 {'fileBtn': '1', 'myFile': upload})
    assert response.status_code == 302

    result = admin_client.session['csv_import_result']
    assert result['success'] == 1
    assert result['failed'] >= 3
    assert Language.objects.filter(language_name='CSV语言1').exists()
    assert result.get('format')  # 结果对象带格式标签


def test_csv_import_rejects_bad_extension(admin_client):
    """白名单外的扩展名被拒；.txt 现在属于受支持格式（正例另测）。"""
    upload = SimpleUploadedFile('malware.exe', b'MZ\x90\x00',
                                content_type='application/octet-stream')
    response = admin_client.post(reverse('Dashboard:language_list'),
                                 {'fileBtn': '1', 'myFile': upload})
    assert response.status_code == 302
    assert 'csv_import_result' not in admin_client.session
    assert not Language.objects.filter(language_name='CSV语言1').exists()


# ---------------------------------------------------------------------------
# 多格式批量导入测试
# ---------------------------------------------------------------------------

IMPORT_HEADER = ['语言名称', '濒危程度', '使用者数量', '趋势',
                 '代际传承', '语言家族', '国家', '详细信息']
IMPORT_ROW = ['格式测试语言', 'unsafe', '42', 'Stable', 'some', '语系A', '国家A', '备注A']


def _post_import(admin_client, filename, content, content_type='application/octet-stream'):
    """提交一个导入文件并返回 session 中的 csv_import_result（或 None）。"""
    upload = SimpleUploadedFile(filename, content, content_type=content_type)
    response = admin_client.post(reverse('Dashboard:language_list'),
                                 {'fileBtn': '1', 'myFile': upload})
    assert response.status_code == 302
    return admin_client.session.get('csv_import_result')


@pytest.mark.parametrize('fmt,filename,builder', [
    ('tsv', 'languages.tsv',
     lambda: ('\t'.join(IMPORT_HEADER) + '\n' + '\t'.join(IMPORT_ROW) + '\n').encode('utf-8')),
    ('txt', 'languages.txt',
     lambda: ('\t'.join(IMPORT_HEADER) + '\n' + '\t'.join(IMPORT_ROW) + '\n').encode('gb18030')),
    ('md', 'languages.md',
     lambda: ('| ' + ' | '.join(IMPORT_HEADER) + ' |\n'
              + '| ' + ' | '.join(['---'] * 8) + ' |\n'
              + '| ' + ' | '.join(IMPORT_ROW) + ' |\n').encode('utf-8')),
    ('json', 'languages.json',
     lambda: json.dumps([dict(zip(import_parsers.CANONICAL_COLUMNS, IMPORT_ROW))],
                        ensure_ascii=False).encode('utf-8')),
])
def test_import_text_formats(admin_client, fmt, filename, builder):
    """TSV / TXT(GB18030) / Markdown 表格 / JSON 对象数组都能导入同一行数据。"""
    result = _post_import(admin_client, filename, builder())
    assert result is not None, f'{fmt} 未进入导入结果'
    assert result['success'] == 1, f'{fmt} 导入失败: {result.get("errors")}'
    assert result.get('format')
    lang = Language.objects.get(language_name='格式测试语言')
    assert lang.number_of_speakers == 42
    assert lang.language_family == '语系A'
    Language.objects.filter(language_name='格式测试语言').delete()


def test_import_header_alias_mapping(admin_client):
    """中英文表头别名按名映射，列顺序打乱也能正确落到对应字段。"""
    header = ['language_name', 'number_of_speakers', 'country', 'language_family',
              'level_of_endangerment', 'speaker_trends',
              'intergenerational_transmission', 'additional_notes']
    row = ['别名语言', '7', '国家B', '语系B', 'unsafe', 'Stable', 'some', '备注B']
    content = ('\t'.join(header) + '\n' + '\t'.join(row) + '\n').encode('utf-8')
    result = _post_import(admin_client, 'alias.tsv', content)
    assert result and result['success'] == 1, result and result.get('errors')
    lang = Language.objects.get(language_name='别名语言')
    assert lang.number_of_speakers == 7
    assert lang.country == '国家B'
    assert lang.language_family == '语系B'


def test_import_markdown_field_block(admin_client):
    """无表格时，Markdown「字段: 值」块也能解析成一条记录。"""
    block = ('语言名称: 字段块语言\n'
             '濒危程度: unsafe\n'
             '使用者数量: 3\n'
             '国家: 国家C\n')
    result = _post_import(admin_client, 'block.md', block.encode('utf-8'))
    assert result and result['success'] == 1, result and result.get('errors')
    assert Language.objects.filter(language_name='字段块语言').exists()


def test_import_markdown_without_table_or_block_is_rejected(admin_client):
    """自由文本 Markdown 不做 AI 猜测，直接拒绝且提示可用模板。"""
    result = _post_import(admin_client, 'free.md', b'# just some free text\n\nno table here\n')
    # 解析失败走 messages.error + redirect，不写 csv_import_result（空文档也算解析失败）
    assert result is None or result.get('success') == 0
    assert not Language.objects.filter(language_name='格式测试语言').exists()


def test_import_xlsx(admin_client):
    """.xlsx（openpyxl）单表导入；依赖缺失时跳过。"""
    pytest.importorskip('openpyxl')
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = '语言清单'
    ws.append(IMPORT_HEADER)
    ws.append(IMPORT_ROW)
    buf = io.BytesIO()
    wb.save(buf)
    result = _post_import(admin_client, 'languages.xlsx', buf.getvalue())
    assert result and result['success'] == 1, result and result.get('errors')
    assert result.get('sheet') == '语言清单'
    assert Language.objects.filter(language_name='格式测试语言').exists()


def test_import_rejects_oversize_and_binary(admin_client):
    """伪装成 CSV 的 PNG 与超限文件都要被拒。"""
    png = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64
    result = _post_import(admin_client, 'fake.csv', png)
    assert result is None

    big = b'a,b,c\n' + b'x' * (11 * 1024 * 1024)
    result = _post_import(admin_client, 'big.csv', big)
    assert result is None


def test_import_field_length_rejects_long_name(admin_client):
    """超长 language_name 单独报错，不再拖垮整批 bulk_create。"""
    long_name = '长' * 300
    content = ('语言名称,濒危程度,使用者数量,趋势,代际传承,语言家族,国家,详细信息\n'
               + f'好语言,unsafe,1,Stable,some,语系,国家,备注\n'
               + f'{long_name},unsafe,2,Stable,some,语系,国家,备注\n').encode('utf-8')
    result = _post_import(admin_client, 'long.csv', content)
    assert result and result['success'] == 1
    assert result['failed'] == 1
    assert any('超长' in e for e in result['errors'])


def test_import_template_downloads(admin_client):
    """每种模板都能下载，且带附件响应头。"""
    for fmt in import_parsers.TEMPLATE_FORMATS:
        response = admin_client.get(reverse('Dashboard:import_template', kwargs={'fmt': fmt}))
        assert response.status_code == 200, f'{fmt} 模板下载失败'
        assert 'attachment' in response['Content-Disposition']
        assert response['X-Content-Type-Options'] == 'nosniff'
        assert len(response.content) > 0

    bad = admin_client.get(reverse('Dashboard:import_template', kwargs={'fmt': 'exe'}))
    assert bad.status_code == 400


def test_import_parsers_normalization_pure():
    """iter_normalized_rows 的补列 / 截断 / 表头识别 / 别名映射无需 Django 即可验证。"""
    from Dashboard.import_parsers import ParseResult, MAX_COLUMNS
    result = ParseResult(fmt='csv', raw_rows=[
        (1, IMPORT_HEADER),
        (2, ['位置回退语言', 'unsafe', '5']),
    ])
    rows = list(import_parsers.iter_normalized_rows(result))
    assert len(rows) == 1
    line_no, row, err = rows[0]
    assert err == ''
    assert row[0] == '位置回退语言'
    assert len(row) == 8
    assert row[7] == ''  # 缺列补默认空值

    # 别名表头（顺序打乱）按名映射
    alias_result = ParseResult(fmt='csv', raw_rows=[
        (1, ['language_name', 'number_of_speakers', 'country']),
        (2, ['别名语言', '9', '国家D']),
    ])
    alias_rows = list(import_parsers.iter_normalized_rows(alias_result))
    assert len(alias_rows) == 1
    assert alias_rows[0][1][0] == '别名语言'
    assert alias_rows[0][1][2] == '9'        # number_of_speakers
    assert alias_rows[0][1][6] == '国家D'    # country

    # 超宽行产生逐行错误，不抛异常（即使被表头映射到 8 列也不能静默吞掉）
    wide = ParseResult(fmt='csv', raw_rows=[
        (1, IMPORT_HEADER),
        (2, ['超宽行'] + ['x'] * (MAX_COLUMNS + 5)),
    ])
    wide_rows = list(import_parsers.iter_normalized_rows(wide))
    assert len(wide_rows) == 1 and wide_rows[0][2]  # row_error 非空


def test_admin_user_management_page(admin_client):
    response = admin_client.get(reverse('Dashboard:user_management'),
                                {'role': 'expert', 'page': 2})
    assert response.status_code == 200
    assert response.context['current_role'] == 'expert'
    assert response.context['expert_count'] >= 0

    response = admin_client.get(reverse('Dashboard:user_management'),
                                {'role': 'bad'})
    assert response.context['current_role'] == 'all'


def test_normal_user_cannot_view_user_management(auth_client):
    response = auth_client.get(reverse('Dashboard:user_management'))
    assert response.status_code == 302


def test_admin_dashboard_permissions(admin_client, auth_client):
    assert admin_client.get(reverse('Dashboard:admin_dashboard')).status_code == 200
    assert auth_client.get(reverse('Dashboard:admin_dashboard')).status_code == 302


def test_user_management_post_branches(admin_client, test_user, test_admin):
    from User.models import User

    def post(**data):
        return admin_client.post(reverse('Dashboard:user_management_post'), data)

    assert post(action='set_expert')['Content-Type'].startswith('application/json')
    assert post(action='set_expert', username='missing').json()['success'] is False
    assert post(action='delete', username=test_admin.username).json()['success'] is False

    other_admin = User.objects.create(username='other_admin', password='md5$test',
                                      name='other_admin', admin=1)
    response = post(action='set_expert', username=other_admin.username)
    assert response.status_code == 403

    response = post(action='set_admin', username=test_user.username)
    assert response.status_code == 403

    assert post(action='set_expert', username=test_user.username).json()['success'] is True
    test_user.refresh_from_db()
    assert test_user.expert == 1

    assert post(action='unset_expert', username=test_user.username).json()['success'] is True
    test_user.refresh_from_db()
    assert test_user.expert == 0

    assert post(action='unknown', username=test_user.username).json()['success'] is False

    assert post(action='delete', username=test_user.username).json()['success'] is True
    assert not User.objects.filter(username=test_user.username).exists()


def test_non_admin_user_management_post_returns_403(auth_client):
    response = auth_client.post(reverse('Dashboard:user_management_post'),
                                {'action': 'set_expert', 'username': 'someone'})
    assert response.status_code == 403


def test_display_name_fallbacks():
    assert display_language_name({'language_id': 3, 'language_name': ''}) == '未命名语言 #3'
    assert display_language_name({'code_id': 5, 'language_name': None}) == '未命名语言 #5'
    assert display_language_name({'language_name': '正常名称'}) == '正常名称'
    assert display_name_source('manual:unresolved:abc') == '待核实'
    assert display_name_source('manual:verified') == 'manual:verified'
    assert display_name_source(None) == ''
