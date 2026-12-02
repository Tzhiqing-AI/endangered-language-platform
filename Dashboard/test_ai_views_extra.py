"""AI 视图补充测试：全部使用 mock，不访问任何外部 API 或搜索服务。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.urls import reverse

from Dashboard import ai_views
from Dashboard.models import (
    Glossary, Language, LanguageLocation, LanguageLocationDetail, TranslationMemory,
)
from Dashboard.search_service import SearchOutcome, SearchResult, SearchStatus
from User.models import ChatHistory


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _completion(content=None, tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _tool_call(call_id='call-1', name='web-search', arguments='{"query":"濒危语言"}'):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(
        name=name, arguments=arguments))


def _outcome(results=None, status=SearchStatus.OK):
    return SearchOutcome(
        status=status,
        provider='tavily',
        results=results or [],
        message='',
    )


def _results():
    return [
        SearchResult(title='语言保护', url='https://example.com/a', snippet='摘要A'),
        SearchResult(title='濒危语言', url='https://example.com/b', snippet='摘要B'),
    ]


def _enable_ai(monkeypatch, module=ai_views):
    import Dashboard.common as common
    monkeypatch.setattr(common, 'OPENAI_API_KEY', 'test-key')


def test_chat_tool_loop_runs_search_once(monkeypatch):
    _enable_ai(monkeypatch)
    monkeypatch.setattr(ai_views, 'search_is_available', lambda: True)
    calls = []

    def fake_search(query, top_k=5):
        calls.append((query, top_k))
        return _outcome(_results())

    monkeypatch.setattr(ai_views, 'execute_web_search', fake_search)
    completions = [
        _completion(tool_calls=[_tool_call(arguments='{"query":"濒危语言","top_k":2}')]),
        _completion(content='根据资料，濒危语言需要保护 https://example.com/a'),
    ]
    monkeypatch.setattr(ai_views, '_create_completion',
                        lambda messages, tools=None: completions.pop(0))

    answer = ai_views.chat_with_web_search('问题', [])

    assert calls == [('濒危语言', 2)]
    assert answer.search_used is True
    assert answer.search_status == 'ok'
    assert len(answer.sources) == 2
    assert 'https://example.com/a' in answer.text


def test_chat_invalid_tool_arguments_and_second_call_has_no_tools(monkeypatch):
    _enable_ai(monkeypatch)
    monkeypatch.setattr(ai_views, 'search_is_available', lambda: True)
    seen = []

    def fake_search(query, top_k=5):
        seen.append((query, top_k))
        return _outcome([], status=SearchStatus.EMPTY)

    monkeypatch.setattr(ai_views, 'execute_web_search', fake_search)
    completions = [_completion(tool_calls=[_tool_call(arguments='not-json')]),
                   _completion(content='普通回答')]
    calls = []

    def fake_completion(messages, tools=None):
        calls.append(tools)
        return completions.pop(0)

    monkeypatch.setattr(ai_views, '_create_completion', fake_completion)

    answer = ai_views.chat_with_web_search('问题', [])

    assert seen == [('', 5)]
    assert calls[0] is not None and calls[1] is None  # 第二轮不暴露工具
    assert answer.search_status == 'empty'


def test_chat_ignores_duplicate_tool_calls(monkeypatch):
    _enable_ai(monkeypatch)
    monkeypatch.setattr(ai_views, 'search_is_available', lambda: True)
    called = []
    monkeypatch.setattr(ai_views, 'execute_web_search',
                        lambda query, top_k=5: called.append(query) or _outcome(_results()))
    completions = [_completion(tool_calls=[_tool_call('1'), _tool_call('2')]),
                   _completion(content='回答')]
    captured = []

    def fake_completion(messages, tools=None):
        captured.append(list(messages))
        return completions.pop(0)

    monkeypatch.setattr(ai_views, '_create_completion', fake_completion)

    ai_views.chat_with_web_search('问题', [])

    assert called == ['濒危语言']
    tool_messages = [m for m in captured[1] if isinstance(m, dict) and m.get('role') == 'tool']
    assert len(tool_messages) == 2
    assert '最多执行一次' in tool_messages[1]['content']


def test_chat_without_tool_calls_and_switch_off(monkeypatch):
    _enable_ai(monkeypatch)
    monkeypatch.setattr(ai_views, 'search_is_available', lambda: True)
    calls = []
    monkeypatch.setattr(ai_views, '_create_completion',
                        lambda messages, tools=None: calls.append(tools)
                        or _completion(content='直接回答'))

    answer = ai_views.chat_with_web_search('问题', [], allow_search=False)

    assert calls == [None]
    assert answer.search_status == 'off'
    assert answer.search_used is False


def test_chat_search_service_disabled(monkeypatch):
    _enable_ai(monkeypatch)
    monkeypatch.setattr(ai_views, 'search_is_available', lambda: False)
    monkeypatch.setattr(ai_views, '_create_completion',
                        lambda messages, tools=None: _completion(content='回答'))

    answer = ai_views.chat_with_web_search('问题', [], allow_search=True)

    assert answer.search_status == 'disabled'
    assert answer.search_used is False


def test_chat_exception_is_wrapped(monkeypatch):
    _enable_ai(monkeypatch)
    monkeypatch.setattr(ai_views, 'search_is_available', lambda: True)

    def boom(messages, tools=None):
        raise RuntimeError('boom')

    monkeypatch.setattr(ai_views, '_create_completion', boom)

    with pytest.raises(ai_views.AIUnavailable) as exc:
        ai_views.chat_with_web_search('问题', [])
    assert exc.value.code == 'unknown'


def test_chat_requires_api_key(monkeypatch):
    import Dashboard.common as common
    monkeypatch.setattr(common, 'OPENAI_API_KEY', '')
    with pytest.raises(ai_views.AIUnavailable) as exc:
        ai_views.chat_with_web_search('问题', [])
    assert exc.value.code == 'disabled'


def test_create_completion_and_retry(monkeypatch):
    import Dashboard.common as common

    monkeypatch.setattr(common, 'OPENAI_API_KEY', 'test-key')
    fake_client = SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=lambda **kwargs: _completion('ok')),
    ))
    monkeypatch.setattr(common, 'get_openai_client', lambda: fake_client)

    assert ai_views._create_completion([{'role': 'user', 'content': 'x'}]) is not None

    monkeypatch.setattr(common, 'OPENAI_API_KEY', '')
    with pytest.raises(ai_views.AIUnavailable):
        ai_views._create_completion([])


def test_chat_rules_for_search_switches(monkeypatch):
    captured = {}

    def fake_chat(query, history, system_prompt=None, *, allow_search=True):
        captured['prompt'] = system_prompt
        return ai_views.ChatAnswer(text='ok')

    monkeypatch.setattr(ai_views, 'chat_with_web_search', fake_chat)

    monkeypatch.setattr(ai_views, 'search_is_available', lambda: True)
    ai_views.chat('q', [], allow_search=True)
    assert '已打开联网搜索开关' in captured['prompt']

    monkeypatch.setattr(ai_views, 'search_is_available', lambda: False)
    ai_views.chat('q', [], allow_search=True)
    assert '未配置搜索服务' in captured['prompt']

    ai_views.chat('q', [], allow_search=False)
    assert '未启用联网搜索' in captured['prompt']


@pytest.mark.parametrize('raw,expected', [
    ('```json\n{"translation":"你好","uncertain":false,"reason":""}\n```',
     ('你好', False, '')),
    ('{"translation":"你好"}', ('你好', True, '')),
    ('{"translation":"","uncertain":false}', ('', True, '')),
    ('not-json', ('', True, '模型未返回结构化结果')),
    ('{"translation":"你好","uncertain":"no"}', ('你好', True, '')),
])
def test_translate_once(monkeypatch, raw, expected):
    monkeypatch.setattr(ai_views, '_create_completion',
                        lambda messages, tools=None: _completion(raw))

    result = ai_views.translate_once('原文')

    assert (result['translation'], result['uncertain'], result['reason']) == expected


def test_reference_translation_from_search(monkeypatch):
    results = _results()
    monkeypatch.setattr(ai_views, '_create_completion', lambda messages, tools=None:
                        _completion(json.dumps({
                            'reference_translation': '参考译文',
                            'found': True,
                            'explanation': '说明',
                            'used_sources': [2, 99, 2],
                        })))

    reference = ai_views.reference_translation_from_search('原文', _outcome(results))

    assert reference['found'] is True
    assert reference['reference_translation'] == '参考译文'
    assert reference['results'] == [results[1]]

    monkeypatch.setattr(ai_views, '_create_completion',
                        lambda messages, tools=None: _completion('oops'))
    fallback = ai_views.reference_translation_from_search('原文', _outcome(results))
    assert fallback['found'] is False
    assert fallback['results'] == []

    monkeypatch.setattr(ai_views, '_create_completion', lambda messages, tools=None:
                        _completion(json.dumps({'reference_translation': '',
                                                'found': True})))
    no_sources = ai_views.reference_translation_from_search('原文', _outcome(results))
    assert no_sources['found'] is False
    assert no_sources['results'] == results


def test_format_reference_and_search_query():
    reference = {'reference_translation': '译文', 'explanation': '说明',
                 'results': _results()}
    text = ai_views._format_reference_translation(reference)
    assert '参考译法' in text and '核对来源' in text
    assert ai_views.build_translation_search_query('  a   b  ').endswith('中文翻译 释义 参考译法')
    assert len(ai_views.build_translation_search_query('x' * 300)) < 240


def test_offline_chat_and_translation_fallback(db, test_user):
    assert '濒危语言' in ai_views.offline_chat_answer('什么是濒危语言')
    assert ai_views.offline_chat_answer('完全无关的问题') == ''

    failure = ai_views.AIUnavailable('disabled')
    assert '本次未生成翻译' in ai_views.offline_translation_fallback('abc', failure)

    Glossary.objects.create(term='词', translation='word', username=test_user.username)
    TranslationMemory.objects.create(
        source_text='abc 文本', translated_text='ABC 译文',
        username=test_user.username,
    )
    glossary = Glossary.objects.get(term='词')
    text = ai_views.offline_translation_fallback('abc', failure, [glossary])
    assert '词 → word' in text
    assert 'ABC 译文' in text


def test_text_char_length_matches_browser_count():
    assert ai_views._text_char_length('') == 0
    assert ai_views._text_char_length('语' * 5000) == 5000
    # 辅助平面字符在浏览器里按 2 个 UTF-16 码元计
    assert ai_views._text_char_length('😀' * 3) == 6


def test_translation_view_keeps_source_text_on_success_and_overlong(monkeypatch, auth_client):
    monkeypatch.setattr(ai_views, 'search_is_available', lambda: False)
    monkeypatch.setattr(
        ai_views, 'translate_once',
        lambda text, glossary_context='': {
            'translation': '译文示例', 'uncertain': False, 'reason': '',
        },
    )
    url = reverse('Dashboard:language_translation')

    # 成功路径：原文回填 + 译文展示
    response = auth_client.post(url, {'language_text': '原文成功'})
    assert response.context['language_text'] == '原文成功'
    assert response.context['result'] == '译文示例'
    assert '原文成功' in response.content.decode()

    # 超长路径：报错但原文完整回填
    overlong = '语' * (ai_views.TEXT_INPUT_MAX_CHARS + 1)
    response = auth_client.post(url, {'language_text': overlong})
    assert response.status_code == 200
    assert response.context['language_text'] == overlong
    assert overlong in response.content.decode()


def test_translation_view_keeps_source_text_on_ai_failure(monkeypatch, auth_client):
    monkeypatch.setattr(ai_views, 'search_is_available', lambda: False)

    def boom(text, glossary_context=''):
        raise ai_views.AIUnavailable('network', '网络不可用')

    monkeypatch.setattr(ai_views, 'translate_once', boom)
    response = auth_client.post(
        reverse('Dashboard:language_translation'), {'language_text': '失败原文'}
    )
    assert response.status_code == 200
    assert response.context['language_text'] == '失败原文'
    assert '失败原文' in response.content.decode()
    assert '离线提示' in response.context['result']


def test_translation_form_uses_shared_limit(auth_client):
    html = auth_client.get(reverse('Dashboard:language_translation')).content.decode()
    assert f'maxlength="{ai_views.TEXT_INPUT_MAX_CHARS}"' in html
    assert f'var CHAR_LIMIT = {ai_views.TEXT_INPUT_MAX_CHARS};' in html


def test_visualization_view_echoes_analysis_input(auth_client):
    url = reverse('Dashboard:language_visualization')
    page = auth_client.get(url)
    assert page.status_code == 200
    assert page.context['language_text'] == ''

    overlong = '分' * (ai_views.TEXT_INPUT_MAX_CHARS + 1)
    response = auth_client.post(url, {'language_text': overlong})
    assert response.status_code == 200
    assert response.context['language_text'] == overlong
    assert overlong in response.content.decode()


def test_chat_context_and_history_building(db, test_user):
    ChatHistory.objects.create(username=test_user, question='问1', answer='答1')
    ChatHistory.objects.create(username=test_user, question='', answer='空问题')
    ChatHistory.objects.create(username=test_user, question='问2', answer='答2')

    questions, answers, times, user_obj = ai_views.get_user_chat_context(test_user.username)
    assert sorted(questions) == ['问1', '问2']
    assert sorted(answers) == ['答1', '答2']
    assert len(times) == 2
    assert user_obj == test_user

    empty = ai_views.get_user_chat_context('no-such-user')
    assert empty[0] == [] and empty[3] is None
    assert ai_views.get_user_chat_context('')[0] == []

    ChatHistory.objects.create(
        username=test_user, question='会话A', answer='答A', session_id='session-a'
    )
    ChatHistory.objects.create(
        username=test_user, question='会话B', answer='答B', session_id='session-b'
    )
    session_q, session_a, _, _ = ai_views.get_user_chat_context(
        test_user.username, session_id='session-a'
    )
    assert session_q == ['会话A']
    assert session_a == ['答A']

    history = ai_views.build_chat_history(['q'], ['a'])
    assert history == [{'role': 'user', 'content': 'q'},
                       {'role': 'assistant', 'content': 'a'}]


def test_get_chat_history_view(auth_client, test_user):
    ChatHistory.objects.create(username=test_user, question='问题', answer='回答',
                               session_id='session-a')
    url = reverse('Dashboard:language_chat_history')

    assert auth_client.get(url).json()['status'] == 'error'
    assert auth_client.get(url, {'before': 'bad'}).json()['status'] == 'error'
    # 向更早翻页：未来时间点应包含该记录
    response = auth_client.get(url, {'before': '2030-01-01T00:00:00'})
    assert response.json()['status'] == 'success'
    assert response.json()['messages'][0]['question'] == '问题'
    # 早于记录的时间点不应再返回
    assert auth_client.get(url, {'before': '2020-01-01T00:00:00'}).json()['messages'] == []
    # 指定会话时只返回该会话记录
    assert auth_client.get(url, {
        'before': '2030-01-01T00:00:00', 'session_id': 'session-a'
    }).json()['messages'][0]['question'] == '问题'
    assert auth_client.get(url, {
        'before': '2030-01-01T00:00:00', 'session_id': 'session-b'
    }).json()['messages'] == []


def test_get_chat_history_legacy_session_filter(auth_client, test_user):
    """session_id 为 NULL 的旧记录必须按 __legacy__ 仍能查到。"""
    legacy = ChatHistory.objects.create(
        username=test_user, question='旧问题', answer='旧回答', session_id=None
    )
    ChatHistory.objects.create(
        username=test_user, question='新问题', answer='新回答', session_id='session-a'
    )
    url = reverse('Dashboard:language_chat_history')

    data = auth_client.get(url, {
        'before': '2030-01-01T00:00:00', 'session_id': '__legacy__'
    }).json()
    assert [item['chat_id'] for item in data['messages']] == [legacy.chat_id]
    assert data['messages'][0]['session_id'] == ''

    # 不带 session_id 时仍展示全部记录（侧栏兼容旧行为）
    all_ids = [item['chat_id'] for item in auth_client.get(
        url, {'before': '2030-01-01T00:00:00'}
    ).json()['messages']]
    assert len(all_ids) == 2


def test_chat_delete_message_view(auth_client, test_user):
    own = ChatHistory.objects.create(
        username=test_user, question='我的问题', answer='我的回答', session_id='session-a'
    )
    from User.models import User
    other_user = User.objects.create(username='other_user', password='md5$test', name='other_user')
    other = ChatHistory.objects.create(
        username=other_user, question='他人问题', answer='他人回答', session_id='session-b'
    )
    url = reverse('Dashboard:language_chat_delete_message')

    assert auth_client.post(url, {'chat_id': 'abc'}).json()['status'] == 'error'
    response = auth_client.post(url, {'chat_id': str(other.chat_id)})
    assert response.status_code == 404
    assert ChatHistory.objects.filter(chat_id=other.chat_id).exists()

    response = auth_client.post(url, {'chat_id': str(own.chat_id)})
    assert response.json() == {'status': 'success', 'deleted_chat_id': own.chat_id}
    assert not ChatHistory.objects.filter(chat_id=own.chat_id).exists()


def _reload_session(client):
    """测试客户端会缓存 session 对象，POST 后需强制重新读取。"""
    if hasattr(client, '_session'):
        del client._session
    return client.session


def test_chat_session_new_and_select_views(auth_client):
    new_url = reverse('Dashboard:language_chat_new_session')
    select_url = reverse('Dashboard:language_chat_select_session')

    response = auth_client.post(new_url, {'session_id': 'front-end-id'})
    assert response.json() == {'status': 'success', 'session_id': 'front-end-id'}
    assert _reload_session(auth_client)['chat_session_id'] == 'front-end-id'

    # 为空时由后端生成
    generated = auth_client.post(new_url, {}).json()['session_id']
    assert generated and _reload_session(auth_client)['chat_session_id'] == generated

    # __legacy__ 归一为空串，表示浏览未归属会话的旧历史
    auth_client.post(select_url, {'session_id': '__legacy__'})
    assert _reload_session(auth_client)['chat_session_id'] == ''
    auth_client.post(select_url, {'session_id': 'session-x'})
    assert _reload_session(auth_client)['chat_session_id'] == 'session-x'


def test_chat_clear_session_view(auth_client, test_user):
    ChatHistory.objects.create(
        username=test_user, question='A1', answer='答1', session_id='session-a'
    )
    ChatHistory.objects.create(
        username=test_user, question='A2', answer='答2', session_id='session-a'
    )
    kept = ChatHistory.objects.create(
        username=test_user, question='B1', answer='答1', session_id='session-b'
    )
    legacy = ChatHistory.objects.create(
        username=test_user, question='旧', answer='旧答', session_id=None
    )
    url = reverse('Dashboard:language_chat_session_clear')

    response = auth_client.post(url, {
        'session_id': 'session-a', 'new_session_id': 'brand-new'
    })
    data = response.json()
    assert data['status'] == 'success'
    assert data['deleted_count'] == 2
    assert data['session_id'] == 'brand-new'
    assert _reload_session(auth_client)['chat_session_id'] == 'brand-new'
    assert ChatHistory.objects.filter(session_id='session-a').count() == 0
    assert ChatHistory.objects.filter(chat_id=kept.chat_id).exists()
    assert ChatHistory.objects.filter(chat_id=legacy.chat_id).exists()

    # 旧历史未归属会话，禁止整段清空
    response = auth_client.post(url, {'session_id': '__legacy__'})
    assert response.status_code == 400
    assert ChatHistory.objects.filter(chat_id=legacy.chat_id).exists()


def test_language_chat_page_renders_session_and_sidebar(auth_client, test_user):
    legacy = ChatHistory.objects.create(
        username=test_user, question='侧栏问题', answer='侧栏回答', session_id=None
    )
    response = auth_client.get(reverse('Dashboard:language_chat'))
    assert response.status_code == 200

    session_id = response.context['initial_session_id']
    assert session_id and session_id in response.content.decode()
    html = response.content.decode()
    assert 'data-chat-id="%s"' % legacy.chat_id in html
    assert '未归属' in html
    assert 'data-session-id=""' in html


def test_chat_post_does_not_inherit_other_session_context(auth_client, test_user, monkeypatch):
    """点新对话后发送消息时，不能继承其他会话的上下文。"""
    ChatHistory.objects.create(
        username=test_user, question='旧会话问题', answer='旧会话回答', session_id='session-a'
    )
    captured = {}

    def fake_chat(text, history, allow_search=False):
        captured['history'] = history
        return ai_views.ChatAnswer(text='新回答')

    monkeypatch.setattr(ai_views, 'chat', fake_chat)
    response = auth_client.post(
        reverse('Dashboard:language_chat'),
        {'language_text': '新会话问题', 'session_id': 'session-new'},
        HTTP_X_REQUESTED_WITH='XMLHttpRequest',
    )
    data = response.json()
    assert data['status'] == 'success'
    assert captured['history'] == []
    assert ChatHistory.objects.get(chat_id=data['chat_id']).session_id == 'session-new'


def test_language_chat_post_with_legacy_session_keeps_null(auth_client, test_user, monkeypatch):
    """在未归属会话里继续对话时，新记录仍为 NULL，不会凭空归属到新会话。"""
    monkeypatch.setattr(
        ai_views, 'chat',
        lambda text, history, allow_search=False: ai_views.ChatAnswer(text='回答')
    )
    url = reverse('Dashboard:language_chat')
    response = auth_client.post(
        url,
        {'language_text': '旧会话里的问题', 'session_id': '__legacy__'},
        HTTP_X_REQUESTED_WITH='XMLHttpRequest',
    )
    data = response.json()
    assert data['status'] == 'success'
    record = ChatHistory.objects.get(chat_id=data['chat_id'])
    assert record.session_id is None
    assert record.question == '旧会话里的问题'


def test_history_answer_text_appends_sources():
    address = ai_views.ChatAnswer(text='回答', sources=[
        {'title': '来源', 'url': 'https://example.com/x'},
    ])
    text = ai_views._history_answer_text(address)
    assert '参考来源' in text and 'https://example.com/x' in text

    address.text = '回答 https://example.com/x'
    assert '参考来源' not in ai_views._history_answer_text(address)
    assert ai_views._history_answer_text(ai_views.ChatAnswer(text='纯文本')) == '纯文本'


def test_map_parsers_and_filters():
    assert ai_views._parse_coordinates('30.2,120.1;31,121') == (120.1, 30.2)
    assert ai_views._parse_coordinates('bad') == (None, None)
    assert ai_views._parse_coordinates('a,b') == (None, None)
    assert ai_views._parse_coordinates('') == (None, None)

    assert ai_views._parse_bbox('120,30,121,31') == (120.0, 30.0, 121.0, 31.0)
    for bad in ('1,2,3', 'a,b,c,d', '200,0,201,1', '0,100,1,101', '2,0,1,1'):
        with pytest.raises(ValueError):
            ai_views._parse_bbox(bad)

    assert ai_views._resolve_level('') is None
    assert ai_views._resolve_level('endangered') == ai_views.LEGACY_LEVEL_LABELS['endangered']
    assert ai_views._resolve_level('unknown') == '未分类'
    assert ai_views._resolve_level('未分类') == '未分类'
    with pytest.raises(ValueError):
        ai_views._resolve_level('bad-level')

    points = [
        {'longitude': 120.0, 'latitude': 30.0, 'endangerment': '濒危'},
        {'longitude': 130.0, 'latitude': 40.0, 'endangerment': '危险'},
    ]
    assert ai_views._filter_points(points) == points
    assert ai_views._filter_points(points, bbox=(119, 29, 121, 31)) == [points[0]]
    assert ai_views._filter_points(points, level='危险') == [points[1]]


def test_map_snapshot_and_json_view(monkeypatch, db):
    lang = Language.objects.create(
        language_name='地图语言', legacy_endangerment_level='endangered',
        level_of_endangerment='endangered', number_of_speakers=50,
        country='地图国', language_family='地图语系',
    )
    LanguageLocationDetail.objects.create(
        id=1, code_id=lang.language_id, coordinates='120.1,30.2', preferred=True,
    )
    monkeypatch.setattr('Dashboard.risk_service.get_risk_profile',
                        lambda code_id: {
                            # 新口径字段
                            'high_risk_prob': 0.62,
                            'high_risk_prob_pct': 62.0,
                            'risk_tier': 'high',
                            'calibration': {
                                'applied': True, 'method': 'temperature_scaling',
                                'temperature': 1.2, 'reason': '',
                            },
                            # 旧字段保留
                            'risk_score': 88.0, 'risk_band_label': '极高',
                        })

    snapshot = ai_views._build_map_snapshot()
    assert snapshot['total'] == 1
    assert snapshot['points'][0]['id'] == lang.language_id
    assert snapshot['points'][0]['riskScore'] == 88.0
    assert snapshot['points'][0]['riskProbPct'] == 62.0
    assert snapshot['points'][0]['riskTier'] == 'high'
    assert snapshot['riskMeta']['tiers']['high']['label'] == '高风险'
    assert snapshot['riskMeta']['calibration']['applied'] is True
    assert snapshot['points'][0]['endangerment'] == ai_views.LEGACY_LEVEL_LABELS['endangered']
    assert ai_views._get_map_snapshot()['total'] == 1

    # 缓存结构损坏时重新构建
    cache.set(ai_views.MAP_SNAPSHOT_CACHE_KEY, {'bad': 1})
    assert ai_views._get_map_snapshot()['total'] == 1


def test_language_map_view(admin_client):
    lang = Language.objects.create(
        language_name='地图语言', legacy_endangerment_level='endangered',
        number_of_speakers=10, country='国', language_family='族',
    )
    LanguageLocation.objects.create(
        language_name=lang.language_name, longitude='120.1', latitude='30.2',
    )
    url = reverse('Dashboard:language_map')

    response = admin_client.get(url, {'bbox': '119,29,121,31', 'level': 'endangered',
                                      'mode': 'marker', 'format': 'json'})
    data = response.json()
    assert data['status'] == 'success'
    assert data['count'] == 1
    assert data['mode'] == 'marker'

    assert admin_client.get(url, {'bbox': 'bad'}).status_code == 400
    assert admin_client.get(url, {'level': 'bad'}).status_code == 400

    page = admin_client.get(url)
    assert page.status_code == 200


def test_translation_memory_and_rate(auth_client, test_user):
    memory = TranslationMemory.objects.create(
        source_text='原文', translated_text='译文', username=test_user.username,
    )
    url = reverse('Dashboard:translation_memory_list')
    assert auth_client.get(url).status_code == 200

    rate_url = reverse('Dashboard:translation_rate')
    assert auth_client.get(rate_url).json()['status'] == 'error'
    assert auth_client.post(rate_url, {'id': memory.id, 'score': '9'}).json()['status'] == 'error'
    assert auth_client.post(rate_url, {'id': memory.id, 'score': 'x'}).json()['status'] == 'error'
    assert auth_client.post(rate_url, {'id': 99999, 'score': '4'}).json()['status'] == 'error'
    assert auth_client.post(rate_url, {'id': memory.id, 'score': '4'}).json()['status'] == 'success'
    memory.refresh_from_db()
    assert memory.quality_score == 4


def test_glossary_manage_flows(auth_client, admin_client, test_user):
    url = reverse('Dashboard:glossary_manage')
    assert auth_client.get(url, {'search': '词', 'category': '语言'}).status_code == 200

    assert auth_client.post(url, {'action': 'add'}).json()['status'] == 'error'
    assert auth_client.post(url, {
        'action': 'add', 'term': '词', 'translation': 'word',
        'language': 'zh', 'category': '语言',
    }).json()['status'] == 'success'
    glossary = Glossary.objects.get(term='词')
    assert glossary.is_approved is False

    other = Glossary.objects.create(term='他人词', translation='x', username='other')
    assert auth_client.post(url, {'action': 'delete', 'id': other.id}).json()['message'] == '权限不足'
    assert auth_client.post(url, {'action': 'delete', 'id': glossary.id}).json()['status'] == 'success'
    assert auth_client.post(url, {'action': 'delete', 'id': 99999}).json()['status'] == 'error'

    pending = Glossary.objects.create(term='待审', translation='y', username='other')
    assert auth_client.post(url, {'action': 'approve', 'id': pending.id}).json()['message'] == '权限不足'
    assert admin_client.post(url, {'action': 'approve', 'id': pending.id}).json()['status'] == 'success'
    pending.refresh_from_db()
    assert pending.is_approved is True
    assert admin_client.post(url, {'action': 'approve', 'id': 99999}).json()['status'] == 'error'

    admin_client.post(url, {'action': 'add', 'term': '管理员词', 'translation': 'admin'})
    assert Glossary.objects.get(term='管理员词').is_approved is True


def test_rate_limit_and_classify_error():
    assert ai_views._retry_on_transient_error(lambda: 'ok') == 'ok'
    error = SimpleNamespace(status_code=429)
    assert ai_views.classify_ai_error(error) == 'rate_limit'


def test_rate_limit_plain_form_redirects_with_message(auth_client):
    """普通表单超限回到来源/首页并给出消息，而不是直接展示 JSON。"""
    url = reverse('Dashboard:language_translation')
    for _ in range(10):
        assert auth_client.post(url, {'language_text': ''}).status_code == 200

    response = auth_client.post(url, {'language_text': ''})
    assert response.status_code == 302
    assert response['Location'] == '/'


def test_rate_limit_ajax_returns_json_429(auth_client):
    url = reverse('Dashboard:language_translation')
    for _ in range(10):
        auth_client.post(url, {'language_text': ''})

    response = auth_client.post(
        url, {'language_text': ''}, HTTP_X_REQUESTED_WITH='XMLHttpRequest'
    )
    assert response.status_code == 429
    data = response.json()
    assert data['status'] == 'error'
    assert data['retry_after'] >= 1


def test_translation_memory_list_paginates(auth_client, test_user):
    """翻译记忆按分页展示，总数用 paginator.count 而非当前页长度。"""
    for i in range(25):
        TranslationMemory.objects.create(
            source_text='原文%d' % i, translated_text='译文%d' % i,
            username=test_user.username,
        )
    url = reverse('Dashboard:translation_memory_list')

    response = auth_client.get(url)
    assert response.context['total_count'] == 25
    assert len(response.context['memories']) == 20
    assert response.context['paginator'].num_pages == 2
    assert 'page=2' in response.content.decode()

    response = auth_client.get(url, {'page': 2})
    assert len(response.context['memories']) == 5
