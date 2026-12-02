"""补偿 Neo4j 关注关系同步的积压意图。

用法：
    python manage.py flush_neo4j_sync            # 补偿一批
    python manage.py flush_neo4j_sync --repeat   # 循环补偿，直到没有待处理或本轮无成功
"""
from django.core.management.base import BaseCommand

from Community.services import (
    NEO4J_SYNC_FLUSH_LIMIT,
    flush_pending_neo4j_sync_tasks,
    pending_neo4j_sync_count,
)


class Command(BaseCommand):
    help = '把 Neo4j 不可用期间积压的关注关系同步意图补偿到图数据库'

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit', type=int, default=NEO4J_SYNC_FLUSH_LIMIT,
            help='本批最多补偿多少条（默认 %(default)s）',
        )
        parser.add_argument(
            '--repeat', action='store_true',
            help='循环执行，直到没有待补偿任务或本轮没有成功',
        )

    def handle(self, *args, **options):
        limit = max(1, options['limit'])
        self.stdout.write('待补偿任务: %d' % pending_neo4j_sync_count())

        total = {'picked': 0, 'succeeded': 0, 'failed': 0, 'abandoned': 0}
        while True:
            stats = flush_pending_neo4j_sync_tasks(limit=limit)
            for key in total:
                total[key] += stats[key]
            self.stdout.write(
                '本批: 取出 {picked}，成功 {succeeded}，失败 {failed}，放弃 {abandoned}'.format(**stats)
            )
            if not options['repeat'] or stats['picked'] == 0 or stats['succeeded'] == 0:
                break

        self.stdout.write('剩余待补偿: %d' % pending_neo4j_sync_count())
        self.stdout.write(
            '合计: 取出 {picked}，成功 {succeeded}，失败 {failed}，放弃 {abandoned}'.format(**total)
        )
