"""修复复用已归档片单后仍显示完结的追更订阅。"""

from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade():
    # 暂停下载不影响订阅意图。保留暂停状态，用户继续时即可追更。
    # target_mode 变更会使旧媒体计划失效，让后台在片单可运行时重新核对。
    op.execute("""UPDATE collections SET lifecycle='tracking', target_mode='dynamic', next_run=0
                  WHERE kind='tracking' AND lifecycle='archived' AND cancelled=0
                    AND state IN ('active','pausing','paused','resuming')
                    AND id IN (SELECT collection_id FROM subscriptions
                               WHERE enabled=1 AND status IN ('active','error'))""")


def downgrade():
    """未改变表结构，降级时保留已修复的订阅状态。"""
