"""Replace historical drawdown alerts with current open-position loss alerts."""
from alembic import op

revision = "0006_open_position_loss_rule"
down_revision = "0005_position_risk"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "DELETE FROM risk_states WHERE rule_id IN ("
        "SELECT id FROM risk_rules WHERE metric = 'drawdown_pct'"
        ") OR rule_id = 'rule:drawdown_pct'"
    )
    op.execute(
        "UPDATE risk_rules SET metric = 'open_position_loss_pct', "
        "name = '当前持仓浮亏超限', "
        "description = '全部活跃持仓合计未实现亏损占当前账户权益达到阈值触发，浮亏降至恢复线以内或持仓平仓后重新启用。' "
        "WHERE metric = 'drawdown_pct'"
    )
    op.execute(
        "UPDATE risk_rules SET id = 'rule:open_position_loss_pct' "
        "WHERE id = 'rule:drawdown_pct'"
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM risk_states WHERE rule_id IN ("
        "SELECT id FROM risk_rules WHERE metric = 'open_position_loss_pct'"
        ") OR rule_id = 'rule:open_position_loss_pct'"
    )
    op.execute(
        "UPDATE risk_rules SET metric = 'drawdown_pct', "
        "name = '真实回撤超限', "
        "description = '按剔除出入金影响的 TWR 净值相对峰值回撤达到阈值触发，回升至恢复线以内后重新启用。' "
        "WHERE metric = 'open_position_loss_pct'"
    )
    op.execute(
        "UPDATE risk_rules SET id = 'rule:drawdown_pct' "
        "WHERE id = 'rule:open_position_loss_pct'"
    )
