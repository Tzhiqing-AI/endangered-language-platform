"""Neo4j 关注关系同步补偿队列的回归测试。

全部用 mock 模拟 Neo4j 不可用与恢复，不依赖真实图数据库。
"""
from unittest.mock import patch

from django.test import TestCase

from Community import services
from Community.models import Follow, Neo4jFollowSyncTask
from Community.nosql_services import Neo4jService
from User.models import User


class Neo4jFollowSyncQueueTest(TestCase):
    def setUp(self):
        self.alice = User.objects.create(
            username='sync_alice', password='!unusable', name='Alice'
        )
        self.bob = User.objects.create(
            username='sync_bob', password='!unusable', name='Bob'
        )

    @staticmethod
    def _neo4j_down():
        """让 Neo4j 的写入方法全部抛错，模拟服务不可用。"""
        return (
            patch.object(Neo4jService, 'sync_user', side_effect=RuntimeError('neo4j refused')),
            patch.object(Neo4jService, 'sync_follow', side_effect=RuntimeError('neo4j refused')),
        )

    def test_follow_failure_enqueues_task_without_raising(self):
        """Neo4j 不可用时：MySQL 关注成功，意图落库，用户侧不报错。"""
        down_user, down_follow = self._neo4j_down()
        with down_user, down_follow:
            result = services.toggle_follow(self.alice, self.bob)

        self.assertEqual(result, {'following': True, 'error': None})
        self.assertTrue(Follow.objects.filter(follower=self.alice, following=self.bob).exists())

        task = Neo4jFollowSyncTask.objects.get()
        self.assertEqual(task.follower_username, 'sync_alice')
        self.assertEqual(task.following_username, 'sync_bob')
        self.assertEqual(task.action, 'follow')
        self.assertEqual(task.status, 'pending')
        self.assertEqual(task.attempts, 0)
        self.assertIn('neo4j refused', task.last_error)
        self.assertIsNotNone(task.created_at)
        self.assertEqual(services.pending_neo4j_sync_count(), 1)

    def test_recovery_flush_is_idempotent(self):
        """恢复后补偿成功，重复 flush 不会重复写边。"""
        down_user, down_follow = self._neo4j_down()
        with down_user, down_follow:
            services.toggle_follow(self.alice, self.bob)

        with patch.object(Neo4jService, 'sync_user') as sync_user, \
                patch.object(Neo4jService, 'sync_follow') as sync_follow:
            stats = services.flush_pending_neo4j_sync_tasks()
            self.assertEqual(stats['picked'], 1)
            self.assertEqual(stats['succeeded'], 1)
            sync_follow.assert_called_once_with(self.alice, self.bob, created=True)
            self.assertEqual(Neo4jFollowSyncTask.objects.count(), 0)

            stats_again = services.flush_pending_neo4j_sync_tasks()
            self.assertEqual(stats_again['picked'], 0)
            sync_follow.assert_called_once()

    def test_follow_then_unfollow_compensates_latest_intent(self):
        """关注后立刻取关：同一对用户只留最新意图，补偿后不留边。"""
        down_user, down_follow = self._neo4j_down()
        with down_user, down_follow:
            services.toggle_follow(self.alice, self.bob)   # 关注
            services.toggle_follow(self.alice, self.bob)   # 立刻取关

        self.assertEqual(Neo4jFollowSyncTask.objects.count(), 1)
        task = Neo4jFollowSyncTask.objects.get()
        self.assertEqual(task.action, 'unfollow')
        self.assertFalse(Follow.objects.filter(follower=self.alice).exists())

        with patch.object(Neo4jService, 'sync_user'), \
                patch.object(Neo4jService, 'sync_follow') as sync_follow:
            stats = services.flush_pending_neo4j_sync_tasks()
            self.assertEqual(stats['succeeded'], 1)
            sync_follow.assert_called_once_with(self.alice, self.bob, created=False)

        self.assertEqual(Neo4jFollowSyncTask.objects.count(), 0)
        self.assertFalse(Follow.objects.filter(follower=self.alice).exists())

    def test_abandon_after_max_attempts(self):
        """连续失败达到上限后标记为已放弃，不再参与补偿。"""
        down_user, down_follow = self._neo4j_down()
        with down_user, down_follow:
            services.toggle_follow(self.alice, self.bob)

        with down_user, down_follow:
            for _ in range(services.NEO4J_SYNC_MAX_ATTEMPTS):
                services.flush_pending_neo4j_sync_tasks()

        task = Neo4jFollowSyncTask.objects.get()
        self.assertEqual(task.status, 'abandoned')
        self.assertEqual(task.attempts, services.NEO4J_SYNC_MAX_ATTEMPTS)
        self.assertIn('neo4j refused', task.last_error)

        with patch.object(Neo4jService, 'sync_follow') as sync_follow:
            stats = services.flush_pending_neo4j_sync_tasks()
            self.assertEqual(stats['picked'], 0)
            sync_follow.assert_not_called()

    def test_successful_sync_auto_flushes_backlog(self):
        """任一关注操作同步成功，会自动补偿此前积压的意图。"""
        down_user, down_follow = self._neo4j_down()
        with down_user, down_follow:
            services.toggle_follow(self.alice, self.bob)

        with patch.object(Neo4jService, 'sync_user'), \
                patch.object(Neo4jService, 'sync_follow') as sync_follow:
            services.toggle_follow(self.bob, self.alice)   # 恢复后的新操作

        self.assertEqual(Neo4jFollowSyncTask.objects.count(), 0)
        compensated = [c.kwargs.get('created') for c in sync_follow.call_args_list]
        pairs = [(c.args[0].username, c.args[1].username) for c in sync_follow.call_args_list]
        self.assertIn(('sync_alice', 'sync_bob'), pairs)
        self.assertIn(True, compensated)
