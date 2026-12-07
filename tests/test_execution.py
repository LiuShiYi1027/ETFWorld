"""执行层测试：档位自动匹配、棋盘状态推导、破网处置"""
import pytest

from backend.models.database import Base
from backend.utils.db import engine, init_db
from backend.services.grid_service import (
    GridService, derive_level_states, generate_levels, match_grid_level,
)
from backend.services.trade_service import TradeService


@pytest.fixture(autouse=True)
def _clean_db():
    init_db()
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())


@pytest.fixture()
def services():
    return GridService(), TradeService()


_LEVELS = generate_levels(1.0, 5, 3, 10000)  # G1 1.0/1.0526, G2 0.95/1.0, G3 0.9025/0.95


class TestMatchGridLevel:
    def test_buy_matches_nearest_buy_price(self):
        assert match_grid_level(_LEVELS, 'buy', 0.951) == 2      # 0.95 ±1.5% 内
        assert match_grid_level(_LEVELS, 'buy', 1.001) == 1      # 1.0 附近

    def test_sell_matches_nearest_sell_price(self):
        assert match_grid_level(_LEVELS, 'sell', 1.05) == 1      # G1 卖价 1.0526
        assert match_grid_level(_LEVELS, 'sell', 0.949) == 3     # G3 卖价 0.95

    def test_out_of_tolerance_returns_none(self):
        assert match_grid_level(_LEVELS, 'buy', 0.85) is None    # 距 G3 0.9025 超 5%
        assert match_grid_level([], 'buy', 1.0) is None
        assert match_grid_level(_LEVELS, 'buy', 0) is None


class _T:  # 模拟 TradeTable 行
    def __init__(self, direction, shares, grid_level, price=1.0, fee=0.0):
        self.direction, self.shares, self.grid_level = direction, shares, grid_level
        self.price, self.fee = price, fee


class TestDeriveLevelStates:
    def test_four_states(self):
        trades = [
            _T('buy', 100, 1),                         # G1 已卖
            _T('sell', 100, 1),
            _T('buy', 200, 2), _T('sell', 100, 2, 2.1),  # G2 已回本，净剩 100
            _T('buy', 300, 3),                          # G3 持有
        ]
        assert derive_level_states(_LEVELS, trades) == ['sold', 'keep', 'hold']

    def test_all_wait_when_no_trades(self):
        assert derive_level_states(_LEVELS, []) == ['wait', 'wait', 'wait']

    def test_trades_without_level_ignored(self):
        trades = [_T('buy', 100, None)]
        assert derive_level_states(_LEVELS, trades) == ['wait', 'wait', 'wait']


    def test_loss_residual_is_hold_not_keep(self):
        trades = [_T('buy', 200, 1, 1.0), _T('sell', 100, 1, 1.0)]
        assert derive_level_states(_LEVELS, trades) == ['hold', 'wait', 'wait']

    @pytest.mark.parametrize('sell_fee, expected', [(7.0, 'keep'), (7.01, 'hold')])
    def test_keep_requires_net_proceeds_to_cover_all_fees(self, sell_fee, expected):
        trades = [
            _T('buy', 1000, 1, 1.0, fee=10.0),
            _T('sell', 900, 1, 1.13, fee=sell_fee),
        ]
        assert derive_level_states(_LEVELS, trades) == [expected, 'wait', 'wait']


class TestAddTradeAutoMatch:
    def test_auto_match_on_plan_trade(self, services):
        grid, trade = services
        plan = grid.create_plan({'name': '测试', 'symbol': '510300', 'base_price': 1.0,
                                 'grid_step': 5, 'grid_count': 3, 'amount_per_grid': 10000})
        t = trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                             'trade_date': '2026-07-01', 'direction': 'buy',
                             'price': 0.951, 'shares': 100})
        assert t['grid_level'] == 2  # 0.951 ≈ G2 买价 0.95

    def test_explicit_level_not_overwritten(self, services):
        grid, trade = services
        plan = grid.create_plan({'name': '测试', 'symbol': '510300', 'base_price': 1.0,
                                 'grid_step': 5, 'grid_count': 3, 'amount_per_grid': 10000})
        t = trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                             'trade_date': '2026-07-01', 'direction': 'buy',
                             'price': 0.951, 'shares': 100, 'grid_level': 3})
        assert t['grid_level'] == 3

    def test_grid_buy_requires_matching_symbol_and_valid_level(self, services):
        grid, trade = services
        plan = grid.create_plan({'name': '测试', 'symbol': '510300', 'base_price': 1.0,
                                 'grid_step': 5, 'grid_count': 3, 'amount_per_grid': 10000})
        with pytest.raises(ValueError, match='标的与计划标的不一致'):
            trade.add_trade({'plan_id': plan['id'], 'symbol': '512880',
                             'trade_date': '2026-07-01', 'direction': 'buy',
                             'price': 1.0, 'shares': 100, 'grid_level': 1})
        with pytest.raises(ValueError, match='有效档位'):
            trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                             'trade_date': '2026-07-01', 'direction': 'buy',
                             'price': 1.0, 'shares': 100, 'grid_level': 99})
        with pytest.raises(ValueError, match='计划不存在'):
            trade.add_trade({'plan_id': 999, 'symbol': '510300',
                             'trade_date': '2026-07-01', 'direction': 'buy',
                             'price': 1.0, 'shares': 100, 'grid_level': 1})
        assert trade.list_trades(plan_id=plan['id']) == []

    def test_planless_trade_stays_levelless(self, services):
        _, trade = services
        t = trade.add_trade({'symbol': '510300', 'trade_date': '2026-07-01',
                             'direction': 'buy', 'price': 1.0, 'shares': 100})
        assert t['grid_level'] is None

    def test_get_plan_includes_level_states(self, services):
        grid, trade = services
        plan = grid.create_plan({'name': '测试', 'symbol': '510300', 'base_price': 1.0,
                                 'grid_step': 5, 'grid_count': 3, 'amount_per_grid': 10000})
        trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                         'trade_date': '2026-07-01', 'direction': 'buy',
                         'price': 1.0, 'shares': 100})
        d = grid.get_plan(plan['id'])
        assert d['level_states'] == ['hold', 'wait', 'wait']


class TestBreakAction:
    def _plan(self, grid):
        return grid.create_plan({'name': '证券网格', 'symbol': '512880', 'base_price': 1.15,
                                 'grid_step': 6, 'grid_count': 10, 'amount_per_grid': 8000})

    def test_hold_marks_broken(self, services):
        grid, _ = services
        p = self._plan(grid)
        r = grid.break_action(p['id'], 'hold')
        assert r['action'] == 'hold'
        assert grid.get_plan(p['id'])['status'] == 'broken'

    def test_stop_marks_closed_only_without_position(self, services):
        grid, _ = services
        p = self._plan(grid)
        grid.break_action(p['id'], 'stop')
        assert grid.get_plan(p['id'])['status'] == 'closed'
        # 空仓归档可重复调用，不应产生任何额外账本记录。
        assert grid.break_action(p['id'], 'stop') == {'action': 'stop', 'id': p['id']}

    def test_stop_rejects_open_position_without_changing_ledger(self, services):
        grid, trade = services
        p = self._plan(grid)
        trade.add_trade({'plan_id': p['id'], 'symbol': '512880',
                         'trade_date': '2026-07-01', 'direction': 'buy',
                         'price': 1.15, 'shares': 100, 'grid_level': 1})
        grid.break_action(p['id'], 'hold')

        with pytest.raises(ValueError, match='不会自动生成卖出成交'):
            grid.break_action(p['id'], 'stop')

        assert grid.get_plan(p['id'])['status'] == 'broken'
        assert len(trade.list_trades(plan_id=p['id'])) == 1
        assert trade.get_positions()[0]['shares'] == 100

    def test_stop_allows_archive_after_real_sells_are_recorded(self, services):
        grid, trade = services
        p = self._plan(grid)
        trade.add_trade({'plan_id': p['id'], 'symbol': '512880',
                         'trade_date': '2026-07-01', 'direction': 'buy',
                         'price': 1.15, 'shares': 100, 'grid_level': 1})
        trade.add_trade({'plan_id': p['id'], 'symbol': '512880',
                         'trade_date': '2026-07-02', 'direction': 'sell',
                         'price': 1.05, 'shares': 100, 'grid_level': 1})

        assert grid.break_action(p['id'], 'stop') == {'action': 'stop', 'id': p['id']}
        assert grid.get_plan(p['id'])['status'] == 'closed'
        assert len(trade.list_trades(plan_id=p['id'])) == 2
        assert trade.get_positions()[0]['shares'] == 0

    def test_extend_creates_followup_plan(self, services):
        grid, _ = services
        p = self._plan(grid)
        r = grid.break_action(p['id'], 'extend', new_base_price=0.842)
        assert r['action'] == 'extend'
        old = grid.get_plan(p['id'])
        new = grid.get_plan(r['new_plan_id'])
        assert old['status'] == 'broken'
        assert new['status'] == 'active'
        assert new['name'] == '证券网格·接网'
        assert new['base_price'] == 0.842
        assert new['grid_step'] == old['grid_step']  # 原参数延续
        assert new['levels'][0]['buy_price'] == 0.842

    def test_extend_requires_price(self, services):
        grid, _ = services
        p = self._plan(grid)
        with pytest.raises(ValueError):
            grid.break_action(p['id'], 'extend')

    def test_unknown_action_and_missing_plan(self, services):
        grid, _ = services
        with pytest.raises(ValueError):
            grid.break_action(1, 'freeze')
        assert grid.break_action(999, 'hold') is None


class TestDeletePlan:
    def _plan(self, grid, name='测试'):
        return grid.create_plan({'name': name, 'symbol': '510300', 'base_price': 1.0,
                                 'grid_step': 5, 'grid_count': 3, 'amount_per_grid': 10000})

    def test_delete_unlinks_trades_to_core(self, services):
        """回归：删除计划不连带删除成交——解绑为底仓，账本不随计划蒸发"""
        grid, trade = services
        plan = self._plan(grid)
        t = trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                             'trade_date': '2026-07-01', 'direction': 'buy',
                             'price': 1.0, 'shares': 100})
        assert t['grid_level'] == 1

        r = grid.delete_plan(plan['id'])
        assert r['ok'] is True
        assert r['unlinked_trades'] == 1
        assert r['undo']['plan']['id'] == plan['id']
        assert r['undo']['trades'] == [{'id': t['id'], 'grid_level': 1}]
        assert grid.get_plan(plan['id']) is None
        kept = trade.list_trades(symbol='510300')
        assert len(kept) == 1                        # 成交保留
        assert kept[0]['plan_id'] is None            # 解绑 → 落入底仓
        assert kept[0]['grid_level'] is None
        pos = trade.get_positions()
        assert pos[0]['shares'] == 100               # 持仓账本完好

    def test_restore_api_recovers_original_plan_trades_and_levels(self, services):
        from fastapi.testclient import TestClient
        from backend.api.main import app

        grid, trade = services
        plan = self._plan(grid)
        trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                         'trade_date': '2026-07-01', 'direction': 'buy',
                         'price': 1.0, 'shares': 100, 'grid_level': 1})
        trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                         'trade_date': '2026-07-02', 'direction': 'sell',
                         'price': 1.0526, 'shares': 100, 'grid_level': 1})
        trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                         'trade_date': '2026-07-01', 'direction': 'buy',
                         'price': 0.95, 'shares': 200, 'grid_level': 2})
        before = grid.get_plan(plan['id'])
        before_trades = trade.list_trades(plan_id=plan['id'])
        client = TestClient(app)

        deleted = client.delete(f"/api/grid/plans/{plan['id']}")
        assert deleted.status_code == 200
        restored_response = client.post('/api/grid/plans/restore', json=deleted.json()['undo'])
        assert restored_response.status_code == 200
        assert restored_response.json() == before
        assert trade.list_trades(plan_id=plan['id']) == before_trades

        # 同一快照不能重复恢复或重复关联成交。
        with pytest.raises(ValueError, match='已被占用'):
            grid.restore_plan(deleted.json()['undo'])
        assert grid.get_plan(plan['id']) == before

    def test_restore_missing_trade_rolls_back_plan(self, services):
        grid, trade = services
        plan = self._plan(grid)
        t = trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                             'trade_date': '2026-07-01', 'direction': 'buy',
                             'price': 1.0, 'shares': 100})
        snapshot = grid.delete_plan(plan['id'])['undo']
        assert trade.delete_trade(t['id']) is True

        with pytest.raises(ValueError, match='原成交已被删除'):
            grid.restore_plan(snapshot)
        assert grid.get_plan(plan['id']) is None
        assert trade.list_trades(symbol='510300') == []

    def test_restore_rejects_core_position_conflict_atomically(self, services):
        grid, trade = services
        plan = self._plan(grid)
        original = trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                                    'trade_date': '2026-07-01', 'direction': 'buy',
                                    'price': 1.0, 'shares': 100})
        snapshot = grid.delete_plan(plan['id'])['undo']
        # 删除后原成交暂属底仓，用户已用这笔份额完成真实卖出。
        trade.add_trade({'symbol': '510300', 'trade_date': '2026-07-02',
                         'direction': 'sell', 'price': 1.1, 'shares': 100})

        with pytest.raises(ValueError, match='底仓历史持仓为负'):
            grid.restore_plan(snapshot)
        assert grid.get_plan(plan['id']) is None
        kept = trade.list_trades(symbol='510300')
        assert len(kept) == 2
        assert all(t['plan_id'] is None and t['grid_level'] is None for t in kept)
        assert next(t for t in kept if t['id'] == original['id'])['direction'] == 'buy'

    def test_delete_missing_plan(self, services):
        grid, _ = services
        assert grid.delete_plan(999) is None

    def test_delete_and_restore_plan_without_trades(self, services):
        grid, _ = services
        plan = self._plan(grid, name='空仓')
        deleted = grid.delete_plan(plan['id'])
        assert deleted['ok'] is True
        assert deleted['unlinked_trades'] == 0
        assert deleted['undo']['trades'] == []
        assert grid.restore_plan(deleted['undo'])['id'] == plan['id']


class TestSellValidationByAccount:
    def test_plan_sell_cannot_use_core_shares(self, services):
        """底仓有货也不能记成网格计划卖出：按 (symbol, plan_id) 校验"""
        grid, trade = services
        plan = grid.create_plan({'name': '测试', 'symbol': '510300', 'base_price': 1.0,
                                 'grid_step': 5, 'grid_count': 3, 'amount_per_grid': 10000})
        trade.add_trade({'symbol': '510300', 'trade_date': '2026-07-01',
                         'direction': 'buy', 'price': 1.0, 'shares': 10000})  # 底仓
        with pytest.raises(ValueError, match='超过当前持仓'):
            trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                             'trade_date': '2026-07-02', 'direction': 'sell',
                             'price': 1.0, 'shares': 5000})

    def test_core_sell_cannot_use_plan_shares(self, services):
        """网格计划持仓也不能被底仓卖出挪用"""
        grid, trade = services
        plan = grid.create_plan({'name': '测试', 'symbol': '510300', 'base_price': 1.0,
                                 'grid_step': 5, 'grid_count': 3, 'amount_per_grid': 10000})
        trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                         'trade_date': '2026-07-01', 'direction': 'buy',
                         'price': 1.0, 'shares': 10000})
        with pytest.raises(ValueError, match='超过当前持仓'):
            trade.add_trade({'symbol': '510300', 'trade_date': '2026-07-02',
                             'direction': 'sell', 'price': 1.0, 'shares': 5000})

    def test_delete_buy_that_would_make_negative_position_rejected(self, services):
        """删除成交同样要回放校验：删掉买入会留下裸卖空时拒绝删除"""
        _, trade = services
        b = trade.add_trade({'symbol': '510300', 'trade_date': '2026-07-01',
                             'direction': 'buy', 'price': 1.0, 'shares': 1000})
        trade.add_trade({'symbol': '510300', 'trade_date': '2026-07-02',
                         'direction': 'sell', 'price': 1.1, 'shares': 1000})
        with pytest.raises(ValueError, match='持仓为负'):
            trade.delete_trade(b['id'])
        assert len(trade.list_trades(symbol='510300')) == 2  # 两笔都还在


    def test_backdated_sell_before_buy_rejected_even_if_final_balance_positive(self, services):
        """补录必须回放历史：最终不透支，也不能掩盖成交当日裸卖空"""
        _, trade = services
        trade.add_trade({'symbol': '510300', 'trade_date': '2026-07-02',
                         'direction': 'buy', 'price': 1.0, 'shares': 1000})
        with pytest.raises(ValueError, match='历史可用份额'):
            trade.add_trade({'symbol': '510300', 'trade_date': '2026-07-01',
                             'direction': 'sell', 'price': 1.1, 'shares': 1000})
        assert len(trade.list_trades(symbol='510300')) == 1

    def test_grid_sell_cannot_oversell_level_using_other_level_shares(self, services):
        grid, trade = services
        plan = grid.create_plan({'name': '测试', 'symbol': '510300', 'base_price': 1.0,
                                 'grid_step': 5, 'grid_count': 3, 'amount_per_grid': 10000})
        for level, shares in ((1, 100), (2, 1000)):
            trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                             'trade_date': '2026-07-01', 'direction': 'buy',
                             'price': 1.0, 'shares': shares, 'grid_level': level})
        with pytest.raises(ValueError, match='该网格档位持仓'):
            trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                             'trade_date': '2026-07-02', 'direction': 'sell',
                             'price': 1.05, 'shares': 200, 'grid_level': 1})
        assert len(trade.list_trades(plan_id=plan['id'])) == 2

    def test_grid_sell_requires_matching_symbol_and_valid_level(self, services):
        grid, trade = services
        plan = grid.create_plan({'name': '测试', 'symbol': '510300', 'base_price': 1.0,
                                 'grid_step': 5, 'grid_count': 3, 'amount_per_grid': 10000})
        trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                         'trade_date': '2026-07-01', 'direction': 'buy',
                         'price': 1.0, 'shares': 1000, 'grid_level': 1})
        with pytest.raises(ValueError, match='标的与计划标的不一致'):
            trade.add_trade({'plan_id': plan['id'], 'symbol': '512880',
                             'trade_date': '2026-07-02', 'direction': 'sell',
                             'price': 1.05, 'shares': 100, 'grid_level': 1})
        with pytest.raises(ValueError, match='有效档位'):
            trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                             'trade_date': '2026-07-02', 'direction': 'sell',
                             'price': 1.05, 'shares': 100, 'grid_level': 99})

    def test_delete_grid_buy_cannot_hide_level_negative_with_other_level(self, services):
        grid, trade = services
        plan = grid.create_plan({'name': '测试', 'symbol': '510300', 'base_price': 1.0,
                                 'grid_step': 5, 'grid_count': 3, 'amount_per_grid': 10000})
        first = trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                                 'trade_date': '2026-07-01', 'direction': 'buy',
                                 'price': 1.0, 'shares': 100, 'grid_level': 1})
        trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                         'trade_date': '2026-07-01', 'direction': 'buy',
                         'price': 0.95, 'shares': 1000, 'grid_level': 2})
        trade.add_trade({'plan_id': plan['id'], 'symbol': '510300',
                         'trade_date': '2026-07-02', 'direction': 'sell',
                         'price': 1.05, 'shares': 100, 'grid_level': 1})
        with pytest.raises(ValueError, match='网格档位持仓为负'):
            trade.delete_trade(first['id'])
        assert len(trade.list_trades(plan_id=plan['id'])) == 3
