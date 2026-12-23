"""从 Plex 认领到追番目录的片单没有追更过，不再记成追更结束。"""

from alembic import op

revision = "0015"
down_revision = "0014"


def upgrade():
    # 认领后又订阅过的有 tracking_* 记录，取消订阅后确实是停止追更，保持原样。
    op.execute("""UPDATE collections SET lifecycle='collecting'
                  WHERE kind='tracking' AND lifecycle='aired'
                    AND id NOT IN (SELECT collection_id FROM subscriptions)
                    AND EXISTS (SELECT 1 FROM audit WHERE collection_id=collections.id
                                AND action='adopted')
                    AND NOT EXISTS (SELECT 1 FROM audit WHERE collection_id=collections.id
                                    AND action GLOB 'tracking_*')""")


def downgrade():
    """未改变表结构，降级时保留已修正的状态。"""
