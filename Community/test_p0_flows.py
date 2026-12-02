# -*- coding: utf-8 -*-
"""P0 回归：回复审核统一流程、非专家草稿入口、搜索分页参数。"""
from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from Community import services
from Community.models import ContentModeration, Message, Post, Reply, Report


@pytest.fixture
def expert_client(test_expert):
    client = APIClient()
    session = client.session
    session['username'] = test_expert.username
    session['name'] = test_expert.name or test_expert.username
    session.save()
    return client


@pytest.mark.django_db
def test_set_reply_visibility_hides_recounts_and_rebuilds(test_post):
    visible = Reply.objects.create(
        post=test_post, author=test_post.author, content='可见回复'
    )
    Reply.objects.create(post=test_post, author=test_post.author, content='另一条回复')
    Post.objects.filter(pk=test_post.pk).update(reply_count=2)

    with patch(
        'Community.nosql_services.MongoService.rebuild_comments'
    ) as rebuild:
        services.set_reply_visibility(visible, visible=False)

    visible.refresh_from_db()
    test_post.refresh_from_db()
    assert visible.is_deleted is True
    assert test_post.reply_count == 1
    rebuild.assert_called_once_with(test_post.id)


@pytest.mark.django_db
def test_set_reply_visibility_rolls_back_when_snapshot_fails(test_post):
    reply = Reply.objects.create(
        post=test_post, author=test_post.author, content='待隐藏回复'
    )
    Post.objects.filter(pk=test_post.pk).update(reply_count=1)

    with patch(
        'Community.nosql_services.MongoService.rebuild_comments',
        side_effect=RuntimeError('mongo down'),
    ):
        with pytest.raises(RuntimeError):
            services.set_reply_visibility(reply, visible=False)

    reply.refresh_from_db()
    test_post.refresh_from_db()
    assert reply.is_deleted is False
    assert test_post.reply_count == 1


@pytest.mark.django_db
def test_moderate_post_hide_cleans_index_and_restore_reindexes(
    expert_client, test_post, django_capture_on_commit_callbacks
):
    """隐藏/拒绝帖子后清理语义索引与快照；恢复时重新入库。"""
    url = reverse('Community:moderate_content')

    with patch('Community.views.delete_post_data') as cleanup, \
            patch('Community.views.save_post') as reindex:
        with django_capture_on_commit_callbacks(execute=True):
            hide = expert_client.post(
                url, {'type': 'post', 'id': test_post.id, 'action': 'hide'}
            )
        assert hide.status_code == 200 and hide.json()['success']
        cleanup.assert_called_once_with(test_post.id)
        reindex.assert_not_called()

        test_post.refresh_from_db()
        assert test_post.status == 'hidden'

        cleanup.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            restore = expert_client.post(
                url, {'type': 'post', 'id': test_post.id, 'action': 'restore'}
            )
        assert restore.status_code == 200
        reindex.assert_called_once()
        cleanup.assert_not_called()


@pytest.mark.django_db
def test_moderate_reply_approve_reject_hide_all_rebuild(
    expert_client, test_post
):
    reply = Reply.objects.create(
        post=test_post, author=test_post.author, content='审核目标回复'
    )
    Post.objects.filter(pk=test_post.pk).update(reply_count=1)
    url = reverse('Community:moderate_content')

    with patch(
        'Community.nosql_services.MongoService.rebuild_comments'
    ) as rebuild:
        hide = expert_client.post(
            url, {'type': 'reply', 'id': reply.id, 'action': 'hide'}
        )
        assert hide.status_code == 200 and hide.json()['success']
        reply.refresh_from_db()
        test_post.refresh_from_db()
        assert reply.is_deleted is True
        assert test_post.reply_count == 0

        reject = expert_client.post(
            url, {'type': 'reply', 'id': reply.id, 'action': 'reject'}
        )
        assert reject.status_code == 200
        reply.refresh_from_db()
        test_post.refresh_from_db()
        assert reply.is_deleted is True
        assert test_post.reply_count == 0

        approve = expert_client.post(
            url, {'type': 'reply', 'id': reply.id, 'action': 'approve'}
        )
        assert approve.status_code == 200
        reply.refresh_from_db()
        test_post.refresh_from_db()
        assert reply.is_deleted is False
        assert test_post.reply_count == 1

    assert rebuild.call_count == 3
    assert ContentModeration.objects.filter(
        content_type='reply', content_id=reply.id
    ).count() == 3


@pytest.mark.django_db
def test_moderate_reply_failure_leaves_no_half_state(expert_client, test_post):
    reply = Reply.objects.create(
        post=test_post, author=test_post.author, content='失败回滚回复'
    )
    Post.objects.filter(pk=test_post.pk).update(reply_count=1)

    with patch(
        'Community.nosql_services.MongoService.rebuild_comments',
        side_effect=RuntimeError('mongo down'),
    ):
        response = expert_client.post(
            reverse('Community:moderate_content'),
            {'type': 'reply', 'id': reply.id, 'action': 'hide'},
        )

    assert response.status_code == 500
    reply.refresh_from_db()
    test_post.refresh_from_db()
    assert reply.is_deleted is False
    assert test_post.reply_count == 1
    assert ContentModeration.objects.count() == 0
    assert Message.objects.count() == 0


@pytest.mark.django_db
def test_non_expert_post_is_pending_and_visible_in_own_drafts(
    auth_client, test_user, test_category, monkeypatch
):
    monkeypatch.setattr('Community.views.save_post', lambda *a, **k: None)

    response = auth_client.post(
        reverse('Community:create_post'),
        {'title': '待审核帖子', 'content': '待审核正文', 'category': test_category.id},
        follow=True,
    )

    post = Post.objects.get(title='待审核帖子')
    assert post.status == 'draft'
    assert post.needs_moderation is True
    assert post.moderation_queue == 'pending'

    html = response.content.decode()
    assert f'/Community/user/{test_user.username}/' in response.redirect_chain[-1][0]
    assert '帖子已提交审核' in html
    assert '草稿/审核中' in html
    assert '待审核帖子' in html

    # 他人（匿名）访问同一主页时看不到草稿入口与内容
    anon = APIClient()
    anon_response = anon.get(
        reverse('Community:user_profile', kwargs={'user_id': test_user.username})
    )
    assert list(anon_response.context['draft_posts']) == []
    assert '草稿/审核中' not in anon_response.content.decode()


@pytest.mark.django_db
def test_search_pagination_keeps_filters_and_encodes_keyword(
    django_client, test_user, test_category, test_tag, monkeypatch
):
    monkeypatch.setattr('Community.views.search_posts_hybrid', lambda *a, **k: [])
    for i in range(16):
        post = Post.objects.create(
            author=test_user,
            category=test_category,
            title=f'A&B#C 测试{i}',
            content='正文',
            status='published',
            needs_moderation=False,
            moderation_queue='approved',
        )
        post.tags.add(test_tag)

    response = django_client.get(reverse('Community:search_posts'), {
        'keyword': 'A&B#C',
        'category': test_category.id,
        'tags': test_tag.id,
        'page': 1,
    })

    assert response.status_code == 200
    html = response.content.decode()
    assert 'keyword=A%26B%23C' in html
    assert f'category={test_category.id}' in html
    assert f'tags={test_tag.id}' in html
    assert 'page=2' in html


@pytest.mark.django_db
def test_messages_page_has_pagination(auth_client, test_user):
    """私信列表有分页控件，第 21 条起可通过翻页访问。"""
    for i in range(25):
        Message.objects.create(
            recipient=test_user, msg_type='system', content='通知%d' % i
        )
    url = reverse('Community:messages')

    response = auth_client.get(url)
    assert response.status_code == 200
    assert len(response.context['messages']) == 20
    assert response.context['paginator'].num_pages == 2
    assert 'page=2' in response.content.decode()

    response = auth_client.get(url, {'page': 2})
    assert len(response.context['messages']) == 5


# ==================== 收尾批次：举报清理 / 检索降级文案 / 人气用户 ====================

_FAKE_CHROMA_SEARCH = {'ids': [[]], 'metadatas': [[]], 'distances': [[]]}


@pytest.mark.django_db
def test_report_hide_post_cleans_index(
    expert_client, test_post, django_capture_on_commit_callbacks
):
    """举报隐藏帖子后，语义索引与 Mongo 快照与审核队列同口径清理。"""
    report = Report.objects.create(
        reporter=test_post.author, post=test_post,
        reason='spam', description='垃圾内容',
    )
    url = reverse('Community:report_action')

    with patch('Community.views.delete_post_data') as cleanup:
        with django_capture_on_commit_callbacks(execute=True):
            resp = expert_client.post(url, {'id': report.id, 'action': 'hide'})

    assert resp.status_code == 200 and resp.json()['success']
    cleanup.assert_called_once_with(test_post.id)
    test_post.refresh_from_db()
    report.refresh_from_db()
    assert test_post.status == 'hidden'
    assert report.status == 'processed'
    assert ContentModeration.objects.filter(
        content_type='post', content_id=test_post.id, action='hide'
    ).exists()


@pytest.mark.django_db
def test_report_hide_reply_reuses_unified_flow(expert_client, test_post):
    """举报隐藏回复复用 set_reply_visibility：状态 + 快照重建 + 计数重算。"""
    reply = Reply.objects.create(
        post=test_post, author=test_post.author, content='被举报回复'
    )
    Post.objects.filter(pk=test_post.pk).update(reply_count=1)
    report = Report.objects.create(
        reporter=test_post.author, reply=reply,
        reason='spam', description='举报回复',
    )
    url = reverse('Community:report_action')

    with patch(
        'Community.nosql_services.MongoService.rebuild_comments'
    ) as rebuild:
        resp = expert_client.post(url, {'id': report.id, 'action': 'hide'})

    assert resp.status_code == 200 and resp.json()['success']
    rebuild.assert_called_once_with(test_post.id)
    reply.refresh_from_db()
    test_post.refresh_from_db()
    assert reply.is_deleted is True
    assert test_post.reply_count == 0


@pytest.mark.django_db
def test_search_page_shows_degraded_note_when_semantic_down(auth_client, test_post):
    """语义服务不可用时，搜索页明确标注降级为关键词匹配，不再宣称混合搜索。"""
    url = reverse('Community:search_posts')

    with patch(
        'Community.nosql_services.ChromaService.search_posts',
        side_effect=RuntimeError('chroma down'),
    ):
        resp = auth_client.get(url, {'keyword': '测试'})

    assert resp.status_code == 200
    assert resp.context['search_mode'] == 'keyword'
    html = resp.content.decode()
    assert '语义检索暂不可用' in html
    assert '混合搜索' not in html


@pytest.mark.django_db
def test_search_page_shows_hybrid_mode_when_semantic_up(auth_client, test_post):
    """语义服务可用时，搜索页保持混合搜索说明。"""
    url = reverse('Community:search_posts')

    with patch(
        'Community.nosql_services.ChromaService.search_posts',
        return_value=_FAKE_CHROMA_SEARCH,
    ):
        resp = auth_client.get(url, {'keyword': '测试'})

    assert resp.status_code == 200
    assert resp.context['search_mode'] == 'hybrid'
    assert '混合搜索' in resp.content.decode()


@pytest.mark.django_db
def test_post_detail_related_source_labels(auth_client, test_post, test_user, test_category):
    """语义推荐可用时标 ChromaDB；降级为分类/标签推荐时不再宣称语义。"""
    other = Post.objects.create(
        author=test_user, category=test_category,
        title='同类帖子', content='同类内容', status='published',
        needs_moderation=False, moderation_queue='approved',
    )
    url = reverse('Community:post_detail', args=[test_post.id])

    with patch(
        'Community.nosql_services.ChromaService.get_recommendations',
        side_effect=RuntimeError('chroma down'),
    ):
        resp = auth_client.get(url)
    assert resp.status_code == 200
    html = resp.content.decode()
    assert '同分类/标签' in html
    assert 'ChromaDB' not in html

    with patch(
        'Community.nosql_services.ChromaService.get_recommendations',
        return_value=[{'post_id': other.id, 'score': 0.9}],
    ):
        resp = auth_client.get(url)
    assert resp.status_code == 200
    html = resp.content.decode()
    assert '语义推荐' in html
    assert 'ChromaDB' in html


@pytest.mark.django_db
def test_community_home_shows_popularity_users(auth_client):
    """按粉丝数排序的榜单文案为「人气用户」，不再叫「活跃用户」。"""
    resp = auth_client.get(reverse('Community:community_home'))
    assert resp.status_code == 200
    html = resp.content.decode()
    assert '人气用户' in html
    assert '活跃用户' not in html
