"""
ETFWorld FastAPI 应用

启动: uvicorn backend.api.main:app --reload
"""
import logging
import requests
import threading
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.utils.db import init_db, get_session
from backend.models.database import ValuationTable
from backend.services.valuation_service import ValuationService
from backend.services.grid_service import GridService
from backend.services.trade_service import TradeService
from backend.services.sw_service import SWService
from backend.services.readiness_service import ReadinessService
from backend.services.etf_service import ETFService
from backend.services.ai_service import AIService, AINotConfigured
from backend.services.backtest_service import BacktestService
from backend.services.dca_service import DcaService
from backend.services.lab_service import LabService
from backend.services.rotation_service import RotationService, rotation_target
from backend.services.portfolio_service import PortfolioService
from backend.services.today_service import TodayService
from backend.services.review_service import ReviewService
from backend.utils.matching import match_index_name
from backend.services import discovery_service
from backend.services.watchlist_service import WatchlistService
from backend.config import settings

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')

# 日志落盘：与数据库同目录的 etfworld.log（滚动 5MB×3），桌面版双击运行时
# 控制台不可见，排障全靠这个文件；目录不可写时静默降级为仅控制台
from logging.handlers import RotatingFileHandler

from backend.utils.paths import log_file_path

LOG_FILE = None
try:
    _log_path = log_file_path()
    _log_path.parent.mkdir(parents=True, exist_ok=True)
    _fh = RotatingFileHandler(_log_path, maxBytes=5 * 1024 * 1024,
                              backupCount=2, encoding='utf-8')
    _fh.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    logging.getLogger().addHandler(_fh)
    LOG_FILE = str(_log_path)
except OSError:  # noqa: BLE001
    pass

logger = logging.getLogger(__name__)

app = FastAPI(title='ETFWorld', description='基于E大投资理念的网格策略辅助工具')


@app.middleware('http')
async def _no_cache_static(request, call_next):
    """前端静态资源禁用缓存：本地单用户应用，304 重验证成本几乎为零，
    但旧缓存会导致「HTML 是新、JS 是旧」的混合态（按钮失灵、undefined 输入框）"""
    resp = await call_next(request)
    if request.url.path.startswith(('/js/', '/css/', '/vendor/')):
        resp.headers['Cache-Control'] = 'no-cache'
    return resp

FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / 'frontend'
FRONTEND = FRONTEND_DIR / 'index.html'

# 模块化前端的静态资源（js/css）；vendor 挂载见下方原有位置
app.mount('/js', StaticFiles(directory=FRONTEND_DIR / 'js'), name='js')
app.mount('/css', StaticFiles(directory=FRONTEND_DIR / 'css'), name='css')

grid_service = GridService()
trade_service = TradeService()
sw_service = SWService()
readiness_service = ReadinessService()
etf_service = ETFService()
ai_service = AIService()
backtest_service = BacktestService()
portfolio_service = PortfolioService()
dca_service = DcaService(trade_service)
rotation_service = RotationService(trade_service)
today_service = TodayService(grid_service, trade_service, etf_service,
                             readiness_service, portfolio_service, dca_service,
                             rotation_service)
review_service = ReviewService(grid_service, trade_service, portfolio_service,
                               etf_service)
watchlist_service = WatchlistService()

# 数据更新状态（启动自动更新 + 手动更新共用）
_data_state = {'updating': False, 'last_result': None}


def _auto_update_valuation():
    """启动时若数据落后则后台增量更新（未配置数据源或测试环境跳过）"""
    import os
    if os.environ.get('ETFWORLD_SKIP_AUTOUPDATE'):
        return
    if not settings.TUSHARE_TOKEN:
        return
    try:
        from backend.services.tushare_client import TushareClient
        from backend.models.database import ValuationTable
        from sqlalchemy import func as _func
        with get_session() as session:
            latest = session.query(_func.max(ValuationTable.trade_date)).scalar()
        newest = TushareClient().get_latest_trade_date()
        if newest and (latest is None or latest.strftime('%Y%m%d') < newest):
            _data_state['updating'] = True
            logger.info('检测到估值数据落后（库内 %s → 最新 %s），后台自动更新',
                        latest, newest)
            _data_state['last_result'] = ValuationService().update_latest()
            logger.info('自动更新完成: %s', _data_state['last_result'])
    except Exception as e:  # noqa: BLE001 — 自动更新失败不影响启动
        logger.warning('启动自动更新失败: %s', e)
    finally:
        _data_state['updating'] = False


@app.on_event('startup')
def startup():
    init_db()
    ValuationService().init_index_info()
    threading.Thread(target=_auto_update_valuation, daemon=True).start()


@app.get('/')
@app.head('/')  # pywebview/监控探针的 HEAD 请求不应 405
def index():
    # 主页也不许缓存：HTML 与 JS 必须同版本
    return FileResponse(FRONTEND, headers={'Cache-Control': 'no-cache'})


@app.get('/api/data-status')
def data_status():
    """估值数据状态：库内最新交易日 + 是否正在后台更新"""
    from sqlalchemy import func as _func
    with get_session() as session:
        latest = session.query(_func.max(ValuationTable.trade_date)).scalar()
    return {'latest_date': latest.isoformat() if latest else None,
            'updating': _data_state['updating'],
            'last_result': _data_state['last_result']}


@app.post('/api/notify')
def notify(p: dict):
    """系统通知（桌面提醒）：macOS 用 osascript，Windows 用 PowerShell 气泡。

    title/body 一律通过环境变量传给脚本进程，不把用户文本拼进脚本字符串，
    避免本机未鉴权端点被用来注入 AppleScript/PowerShell。
    """
    import os
    import subprocess
    import sys as _sys
    title = str(p.get('title', 'ETFWorld'))[:80]
    body = str(p.get('body', ''))[:200]
    env = {**os.environ, 'ETFW_TITLE': title, 'ETFW_BODY': body}
    try:
        if _sys.platform == 'darwin':
            subprocess.Popen(['osascript', '-e',
                              'display notification (system attribute "ETFW_BODY") '
                              'with title (system attribute "ETFW_TITLE")'],
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif _sys.platform.startswith('win'):
            ps = ("Add-Type -AssemblyName System.Windows.Forms;"
                  "$n=New-Object System.Windows.Forms.NotifyIcon;"
                  "$n.Icon='Info';$n.Visible=$true;"
                  "$n.ShowBalloonTip(5000,$env:ETFW_TITLE,$env:ETFW_BODY,'Info')")
            subprocess.Popen(['powershell', '-NoProfile', '-Command', ps],
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {'ok': True}
    except Exception as e:  # noqa: BLE001 — 通知失败不打断主流程
        logger.warning('系统通知发送失败: %s', e)
        return {'ok': False, 'error': str(e)}


@app.get('/api/health')
@app.head('/api/health')
def health():
    """桌面壳用于判断本地服务是否已经就绪。"""
    return {'status': 'ok'}


@app.get('/api/version')
def version():
    """应用版本：打包时由 CI 从 git tag 写入 frontend/version.json；源码运行为 dev"""
    import json as _json
    vf = FRONTEND_DIR / 'version.json'
    try:
        if vf.exists():
            return {'version': _json.loads(vf.read_text(encoding='utf-8')).get('version', 'dev')}
    except Exception:  # noqa: BLE001
        pass
    return {'version': 'dev'}


# ---------- 本机设置 ----------

class SettingsUpdate(BaseModel):
    tushare_token: Optional[str] = None
    tushare_api_url: Optional[str] = None
    ai_api_key: Optional[str] = None
    ai_api_url: Optional[str] = None
    ai_model: Optional[str] = None
    clear_tushare_token: bool = False
    clear_ai_api_key: bool = False


@app.get('/api/settings')
def settings_get():
    # 首启引导检测：未配置数据源或库内无估值数据时前端进入向导
    with get_session() as session:
        has_data = session.query(ValuationTable.id).limit(1).first() is not None
    return {
        'tushare_configured': bool(settings.TUSHARE_TOKEN),
        'tushare_api_url': settings.TUSHARE_API_URL,
        'ai_configured': bool(settings.AI_API_KEY),
        'ai_api_url': settings.AI_API_URL,
        'ai_model': settings.AI_MODEL,
        'has_data': has_data,
        'log_file': LOG_FILE,
    }


@app.put('/api/settings')
def settings_update(payload: SettingsUpdate):
    # 只更新显式传入的字段：首启向导只 PUT token 时，不能冲掉用户自定义的
    # Tushare 镜像 / AI 端点 / 模型配置。
    values = {}
    for field, key in (('tushare_api_url', 'TUSHARE_API_URL'),
                       ('ai_api_url', 'AI_API_URL'),
                       ('ai_model', 'AI_MODEL')):
        raw = getattr(payload, field)
        if raw is None:
            continue
        val = raw.strip()
        if not val:
            raise HTTPException(400, '接口地址和模型名称不能为空')
        values[key] = val
    if payload.clear_tushare_token:
        values['TUSHARE_TOKEN'] = ''
    elif payload.tushare_token and payload.tushare_token.strip():
        values['TUSHARE_TOKEN'] = payload.tushare_token.strip()
    if payload.clear_ai_api_key:
        values['AI_API_KEY'] = ''
    elif payload.ai_api_key and payload.ai_api_key.strip():
        values['AI_API_KEY'] = payload.ai_api_key.strip()
    settings.save_runtime_settings(values)
    return settings_get()


@app.post('/api/settings/test/{provider}')
def settings_test(provider: str):
    try:
        if provider == 'tushare':
            if not settings.TUSHARE_TOKEN:
                raise HTTPException(400, '请先填写并保存 Tushare Token')
            response = requests.post(
                settings.TUSHARE_API_URL,
                json={
                    'api_name': 'index_basic',
                    'token': settings.TUSHARE_TOKEN,
                    'params': {'limit': 1},
                    'fields': 'ts_code,name',
                },
                timeout=15,
            )
            response.raise_for_status()
            body = response.json()
            if body.get('code') not in (None, 0):
                raise HTTPException(400, body.get('msg') or 'Token 校验失败')
            return {'ok': True, 'message': 'Tushare 连接正常'}
        if provider == 'ai':
            if not settings.AI_API_KEY:
                raise HTTPException(400, '请先填写并保存 AI API Key')
            response = requests.post(
                settings.AI_API_URL,
                headers={'Authorization': f'Bearer {settings.AI_API_KEY}', 'Content-Type': 'application/json'},
                json={'model': settings.AI_MODEL, 'messages': [{'role': 'user', 'content': '只回复 OK'}], 'max_tokens': 4},
                timeout=15,
            )
            response.raise_for_status()
            return {'ok': True, 'message': 'AI 服务连接正常'}
        raise HTTPException(404, '未知配置项')
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f'连接失败：{exc}')


# 本地静态资源（ECharts、字体等），桌面/离线运行不依赖 CDN
app.mount('/vendor', StaticFiles(directory=str(FRONTEND_DIR / 'vendor')), name='vendor')


# ---------- 估值 ----------

@app.get('/api/valuation/overview')
def valuation_overview():
    """各指数最新估值与分位点概览"""
    return ValuationService().get_overview()


@app.get('/api/valuation/history/{ts_code}')
def valuation_history(ts_code: str, limit: int = 500):
    return ValuationService().get_history(ts_code, limit)


@app.post('/api/valuation/update')
def valuation_update():
    """拉取最新估值数据（需配置TUSHARE_TOKEN）"""
    _data_state['updating'] = True
    try:
        result = ValuationService().update_latest()
        _data_state['last_result'] = result
        if result.get('status') == 'failed':
            raise HTTPException(400, result.get('error'))
        return result
    finally:
        _data_state['updating'] = False


@app.post('/api/valuation/backfill')
def valuation_backfill(start: str, end: str):
    """回填历史数据，日期格式YYYYMMDD"""
    svc = ValuationService()
    result = svc.backfill(start, end)
    if result.get('status') == 'failed':
        raise HTTPException(400, result.get('error'))
    svc.calc_percentiles()
    return result


# ---------- 网格就绪度 ----------

@app.get('/api/readiness')
def readiness_all():
    """评估所有监控指数能否开网格，按就绪度排序"""
    return readiness_service.assess_all()


@app.get('/api/readiness/{ts_code}')
def readiness_one(ts_code: str):
    r = readiness_service.assess(ts_code)
    if not r:
        raise HTTPException(404, '无数据，请先回填该指数')
    return r


# ---------- ETF 标的查找 ----------

@app.get('/api/etf/search')
def etf_search(q: str, limit: int = 20):
    """按关键词搜索可交易ETF（匹配名称/基准，按成交额排序）"""
    return etf_service.search(q, limit)


@app.get('/api/etf/for/{ts_code}')
def etf_for_index(ts_code: str):
    """为某个监控指数查找跟踪它的ETF"""
    return etf_service.find_for_index(ts_code)


@app.get('/api/quote')
def quote(symbols: str):
    """批量取 ETF 最新收盘价，symbols 逗号分隔（如 512880,515790）"""
    syms = [s.strip() for s in symbols.split(',') if s.strip()]
    return etf_service.quotes(syms)


# ---------- 申万行业浏览 ----------

@app.get('/api/sw/list')
def sw_list(level: Optional[str] = None):
    """列出申万行业分类（level=L1/L2/L3，省略则全部）"""
    return sw_service.list_industries(level)


@app.get('/api/sw/search')
def sw_search(q: str, with_valuation: bool = True):
    """按关键词搜索申万行业，默认附带最新估值"""
    if with_valuation:
        return sw_service.search_with_valuation(q)
    return sw_service.search(q)


@app.get('/api/sw/valuation/{ts_code}')
def sw_valuation(ts_code: str):
    """查询单个申万行业最新估值"""
    val = sw_service.get_valuation(ts_code)
    if not val:
        raise HTTPException(404, '未查询到估值')
    return val


# ---------- 网格 ----------

class GridParams(BaseModel):
    name: str = '未命名计划'
    symbol: str = ''
    symbol_name: Optional[str] = None
    base_price: float = Field(gt=0)
    grid_step: float = Field(gt=0, le=50, description='网格大小%')
    grid_count: int = Field(gt=0, le=50)
    grid_mode: str = Field(default='amount', pattern='^(amount|shares)$',
                           description='投入方式：amount 等金额 / shares 等份额')
    amount_per_grid: Optional[float] = Field(default=None)
    shares_per_grid: Optional[float] = Field(default=None, description='每格份额（shares 模式）')
    step_increase: float = Field(default=0, ge=0, le=100, description='逐格加码%')
    profit_retention: float = Field(default=0, ge=0, le=100, description='留利润%')
    note: Optional[str] = None


@app.post('/api/grid/preview')
def grid_preview(params: GridParams):
    """预览网格计划（含压力测试），不保存"""
    try:
        return grid_service.preview(params.dict())
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post('/api/grid/plans')
def grid_create(params: GridParams):
    if not params.symbol:
        raise HTTPException(400, '请填写标的代码')
    try:
        return grid_service.create_plan(params.dict())
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post('/api/grid/plans/restore')
def grid_restore(snapshot: Dict):
    """撤销最近一次删除：恢复原计划 ID 及全部成交、档位关联。"""
    try:
        return grid_service.restore_plan(snapshot)
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(400, f'无法撤销删除：{e}')


@app.get('/api/grid/plans')
def grid_list():
    return grid_service.list_plans()


class BacktestParams(BaseModel):
    symbol: str
    grid_step: float = Field(gt=0, le=50)
    grid_count: int = Field(gt=0, le=50)
    grid_mode: str = Field(default='amount', pattern='^(amount|shares)$')
    amount_per_grid: Optional[float] = Field(default=None)
    shares_per_grid: Optional[float] = Field(default=None)
    step_increase: float = Field(default=0, ge=0, le=100)
    profit_retention: float = Field(default=0, ge=0, le=100)
    fee_rate: float = Field(default=settings.BACKTEST_FEE_RATE, ge=0, le=0.10)
    min_fee: float = Field(default=settings.BACKTEST_MIN_FEE, ge=0, le=1000)
    slippage_rate: float = Field(default=settings.BACKTEST_SLIPPAGE_RATE, ge=0, le=0.10)
    lookback_days: int = Field(default=750, ge=20, le=1500)
    anchor: str = Field(default='window', pattern='^(window|cross)$')
    compare_rebase: bool = True  # 附带「自动上移重开」对比口径


@app.post('/api/grid/backtest')
def grid_backtest(p: BacktestParams):
    """在真实 ETF 历史价格上回测网格 vs 一直持有（默认近3年，含日期轴）"""
    if (p.grid_mode or 'amount') == 'shares':
        if not p.shares_per_grid or p.shares_per_grid < 100:
            raise HTTPException(400, '等份额模式下每格份额需 ≥ 100（1 手）')
    elif not p.amount_per_grid or p.amount_per_grid <= 0:
        raise HTTPException(400, '每格金额必须大于 0')
    try:
        bars = etf_service.daily_bars(p.symbol, p.lookback_days)
        if len(bars) < 20:
            raise ValueError('历史数据不足，至少需要 20 个有效交易日')
        dates = [d for d, _ in bars]
        prices = [c for _, c in bars]
        return backtest_service.backtest(p.dict(), prices, dates)
    except ValueError as e:
        raise HTTPException(400, f'回测数据不可用：{e}')


@app.post('/api/grid/optimize')
def grid_optimize(p: BacktestParams):
    """间距×格数参数寻优，基于同一段真实历史价格（按等金额口径）"""
    if not p.amount_per_grid or p.amount_per_grid <= 0:
        raise HTTPException(400, '参数寻优按等金额口径，每格金额必须大于 0')
    try:
        prices = etf_service.daily_closes(p.symbol, p.lookback_days)
        if len(prices) < 20:
            raise ValueError('历史数据不足，至少需要 20 个有效交易日')
        return backtest_service.optimize(p.dict(), prices)
    except ValueError as e:
        raise HTTPException(400, f'寻优数据不可用：{e}')


class BreakActionParams(BaseModel):
    action: str  # hold / extend / stop
    new_base_price: Optional[float] = None  # extend 必填（现价）


@app.post('/api/grid/plans/{plan_id}/break-action')
def grid_plan_break_action(plan_id: int, p: BreakActionParams):
    """破网处置三选一：hold 装死持有 / extend 向下接网 / stop 止损归档"""
    try:
        result = grid_service.break_action(plan_id, p.action, p.new_base_price)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if result is None:
        raise HTTPException(404, '计划不存在')
    return result


@app.get('/api/grid/plans/{plan_id}')
def grid_get(plan_id: int):
    plan = grid_service.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, '计划不存在')
    return plan


@app.patch('/api/grid/plans/{plan_id}/status')
def grid_status(plan_id: int, status: str):
    if status not in ('active', 'paused', 'closed'):
        raise HTTPException(400, '无效状态')
    if not grid_service.update_status(plan_id, status):
        raise HTTPException(404, '计划不存在')
    return {'ok': True}


@app.delete('/api/grid/plans/{plan_id}')
def grid_delete(plan_id: int):
    result = grid_service.delete_plan(plan_id)
    if result is None:
        raise HTTPException(404, '计划不存在')
    return result


# ---------- 定投（估值增强：低估多投、正常少投、高估停投） ----------

class DcaPlanParams(BaseModel):
    name: Optional[str] = None
    symbol: str
    symbol_name: Optional[str] = None
    base_amount: float = Field(gt=0, description='每期基准金额')
    frequency: str = Field(default='weekly', pattern='^(weekly|monthly)$')
    note: Optional[str] = None


@app.post('/api/dca/plans')
def dca_create(p: DcaPlanParams):
    try:
        return dca_service.create_plan(p.dict())
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get('/api/dca/plans')
def dca_list():
    plans = dca_service.list_plans()
    try:  # 附带当前投入建议（倍数规则的唯一口径在服务端）
        rows = readiness_service.assess_all()
        rmap = {r['name']: r for r in rows}
        for p in plans:
            idx_name = match_index_name(p.get('symbol_name') or '', list(rmap.keys()))
            idx = rmap.get(idx_name) if idx_name else None
            pct = idx.get('valuation_percentile') if idx else None
            s = DcaService.suggest(p, pct)
            p['suggestion'] = {**s, 'valuation_pct': pct, 'index_name': idx_name}
    except Exception as e:  # noqa: BLE001 — 估值数据缺失时无建议字段
        logger.warning('定投建议计算失败: %s', e)
    return plans


@app.get('/api/dca/plans/{plan_id}')
def dca_get(plan_id: int):
    plan = dca_service.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, '计划不存在')
    plan['summary'] = dca_service.plan_summary(plan_id)
    return plan


@app.patch('/api/dca/plans/{plan_id}/status')
def dca_status(plan_id: int, status: str):
    try:
        ok = dca_service.update_status(plan_id, status)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, '计划不存在')
    return {'ok': True}


@app.delete('/api/dca/plans/{plan_id}')
def dca_delete(plan_id: int):
    if not dca_service.delete_plan(plan_id):
        raise HTTPException(404, '计划不存在')
    return {'ok': True}


class DcaBacktestParams(BaseModel):
    symbol: str
    symbol_name: Optional[str] = None
    base_amount: float = Field(gt=0)
    frequency: str = Field(default='weekly', pattern='^(weekly|monthly)$')
    lookback_days: int = Field(default=750, ge=60, le=2500)
    fee_rate: float = Field(default=settings.BACKTEST_FEE_RATE, ge=0, le=0.10)
    min_fee: float = Field(default=settings.BACKTEST_MIN_FEE, ge=0, le=1000)
    slippage_rate: float = Field(default=settings.BACKTEST_SLIPPAGE_RATE, ge=0, le=0.10)


@app.post('/api/dca/backtest')
def dca_backtest(p: DcaBacktestParams):
    """定投回测：信号确认后的下一交易日买入，使用费后账户与 XIRR。"""
    try:
        bars = etf_service.daily_bars(p.symbol, p.lookback_days)
        if len(bars) < 20:
            raise ValueError('历史数据不足，至少需要 20 个有效交易日')
        return dca_service.backtest(p.dict(), bars)
    except ValueError as e:
        raise HTTPException(400, f'回测数据不可用：{e}')


# ---------- 策略实验室 ----------

class LabCompareParams(BaseModel):
    kind: str = Field(default='single', pattern='^(single|rotation)$')
    symbol: Optional[str] = None
    symbol_name: Optional[str] = None
    strategies: Optional[List[str]] = None
    grid: Optional[Dict] = None
    dca: Optional[Dict] = None
    pool: Optional[List[Dict]] = None
    window: int = Field(default=20, ge=5, le=120)
    rebalance: str = Field(default='weekly', pattern='^(weekly|monthly)$')
    lookback_days: int = Field(default=750, ge=60, le=2500)
    budget: float = Field(default=100000, gt=0)
    fee_rate: float = Field(default=settings.BACKTEST_FEE_RATE, ge=0, le=0.10)
    min_fee: float = Field(default=settings.BACKTEST_MIN_FEE, ge=0, le=1000)
    slippage_rate: float = Field(default=settings.BACKTEST_SLIPPAGE_RATE, ge=0, le=0.10)


lab_service = LabService()


@app.post('/api/lab/compare')
def lab_compare(p: LabCompareParams):
    """策略对擂：同一 budget、同一交易日轴、统一净值口径"""
    if p.kind == 'single' and not p.symbol:
        raise HTTPException(400, '请选择标的')
    try:
        return lab_service.compare(p.dict(), etf_service.daily_bars)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f'回测失败: {e}')


class LabNoteParams(BaseModel):
    title: str
    spec: Dict
    stats: Optional[Dict] = None
    note: Optional[str] = None


@app.post('/api/lab/notes')
def lab_note_save(p: LabNoteParams):
    try:
        return lab_service.save_note(p.dict())
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get('/api/lab/notes')
def lab_note_list():
    return lab_service.list_notes()


@app.delete('/api/lab/notes/{note_id}')
def lab_note_delete(note_id: int):
    if not lab_service.delete_note(note_id):
        raise HTTPException(404, '笔记不存在')
    return {'ok': True}


# ---------- 轮动计划（动量轮动的执行侧） ----------

class RotationPlanParams(BaseModel):
    name: Optional[str] = None
    pool: List[Dict]
    window: int = Field(default=20, ge=5, le=120)
    rebalance: str = Field(default='weekly', pattern='^(weekly|monthly)$')
    note: Optional[str] = None


@app.post('/api/rotation/plans')
def rotation_create(p: RotationPlanParams):
    try:
        return rotation_service.create_plan(p.dict())
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get('/api/rotation/plans')
def rotation_list():
    return rotation_service.list_plans()


@app.get('/api/rotation/plans/{plan_id}')
def rotation_get(plan_id: int):
    plan = rotation_service.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, '计划不存在')
    plan['holding'] = rotation_service.current_holding(plan_id)
    try:  # 当前动量目标（行情失败则缺省）
        closes_map = {p['symbol']: etf_service.daily_closes(p['symbol'], plan['window'] + 10)
                      for p in plan['pool']}
        target, mom = rotation_target(closes_map, plan['window'])
        names = {p['symbol']: p.get('symbol_name') for p in plan['pool']}
        plan['target'] = {'symbol': target, 'symbol_name': names.get(target),
                          'momentum': mom.get(target)} if target else None
        plan['momentum'] = mom
    except Exception as e:  # noqa: BLE001
        logger.warning('轮动目标计算失败: %s', e)
    return plan


@app.patch('/api/rotation/plans/{plan_id}/status')
def rotation_status(plan_id: int, status: str):
    try:
        ok = rotation_service.update_status(plan_id, status)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, '计划不存在')
    return {'ok': True}


@app.delete('/api/rotation/plans/{plan_id}')
def rotation_delete(plan_id: int):
    if not rotation_service.delete_plan(plan_id):
        raise HTTPException(404, '计划不存在')
    return {'ok': True}


# ---------- 交易 ----------

class TradeParams(BaseModel):
    plan_id: Optional[int] = None
    symbol: str
    symbol_name: Optional[str] = None
    trade_date: str = Field(description='YYYY-MM-DD')
    direction: str = Field(pattern='^(buy|sell)$')
    price: float = Field(gt=0)
    shares: float = Field(gt=0)
    fee: float = Field(default=0, ge=0)
    grid_level: Optional[int] = None
    dca_plan_id: Optional[int] = None
    rotation_plan_id: Optional[int] = None
    note: Optional[str] = None


@app.post('/api/trades')
def trade_add(params: TradeParams):
    try:
        return trade_service.add_trade(params.dict())
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get('/api/trades')
def trade_list(symbol: Optional[str] = None, plan_id: Optional[int] = None,
               dca_plan_id: Optional[int] = None,
               rotation_plan_id: Optional[int] = None):
    return trade_service.list_trades(symbol, plan_id, dca_plan_id, rotation_plan_id)


@app.delete('/api/trades/{trade_id}')
def trade_delete(trade_id: int):
    try:
        ok = trade_service.delete_trade(trade_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, '记录不存在')
    return {'ok': True}


@app.get('/api/positions')
def positions():
    return trade_service.get_positions()


# ---------- AI 研判（OpenAI 兼容服务代理） ----------

class AIGridReviewParams(BaseModel):
    ts_code: str


class AIPlanReviewParams(BaseModel):
    plan_id: int


@app.get('/api/ai/status')
def ai_status():
    """前端据此决定是否展示 AI 研判入口，并显示当前模型名"""
    return {'enabled': ai_service.enabled,
            'model': settings.AI_MODEL if ai_service.enabled else None}


@app.post('/api/ai/grid-review')
def ai_grid_review(params: AIGridReviewParams):
    """网格适配性研判：上下文由服务端从估值库组装。未配置key → 503，前端回退规则结论。"""
    ctx = readiness_service.assess(params.ts_code)
    if not ctx:
        raise HTTPException(404, '该指数暂无估值数据，请先更新数据')
    try:
        return ai_service.grid_review(ctx)
    except AINotConfigured as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # noqa: BLE001 — 网络/解析失败统一兜底
        raise HTTPException(502, f'AI 调用失败: {e}')


@app.post('/api/ai/plan-review')
def ai_plan_review(params: AIPlanReviewParams):
    """计划参数 + 压力测试 + 真实资金约束；缺数据时由 AI 服务拒绝研判。"""
    plan = grid_service.get_plan(params.plan_id)
    if not plan:
        raise HTTPException(404, '计划不存在')
    ov = portfolio_service.overview()
    position = next((p for p in ov['accounts']['grid']['positions']
                     if p.get('plan_id') == params.plan_id), None)
    remaining_need = sum(float(level.get('amount') or 0)
                         for level, state in zip(plan.get('levels') or [],
                                                 plan.get('level_states') or [])
                         if state in ('wait', 'sold'))
    plan = {
        **plan,
        'principal': float(ov['principal']),
        'cash': float(ov['cash']),
        'grid_full_capital': float(ov['grid_full_capital']),
        'plan_invested': float(position['cost']) if position else 0.0,
        'remaining_need': round(remaining_need, 2),
    }
    try:
        return ai_service.plan_review(plan)
    except AINotConfigured as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # noqa: BLE001 — 网络/解析失败统一兜底
        raise HTTPException(502, f'AI 调用失败: {e}')


@app.post('/api/ai/exit-review')
def ai_exit_review(params: AIPlanReviewParams):
    """退出研判：计划状态 + 持仓 + 估值分位 → 该不该收网、怎么收。未配置key → 503。"""
    plan = grid_service.get_plan(params.plan_id)
    if not plan:
        raise HTTPException(404, '计划不存在')

    position, rounds, realized = {}, None, None
    prices = {}
    try:
        quotes = etf_service.quotes([plan['symbol']])
        quote = quotes.get(plan['symbol']) or {}
        if quote.get('close'):
            prices[plan['symbol']] = float(quote['close'])
    except Exception as e:  # noqa: BLE001 — 缺价时 AI 服务会返回数据不足
        logger.warning('退出研判行情获取失败: %s', e)
    try:
        ov = portfolio_service.overview(prices)
        position = next(({k: p.get(k) for k in
                          ('shares', 'cost', 'market_value', 'unrealized_pnl')}
                         for p in ov['accounts']['grid']['positions']
                         if p.get('plan_id') == params.plan_id and p['shares'] > 0),
                        {'shares': 0.0, 'cost': 0.0,
                         'market_value': 0.0, 'unrealized_pnl': 0.0})
    except Exception as e:  # noqa: BLE001
        logger.warning('退出研判持仓汇总失败: %s', e)
    try:
        for rp in review_service.review(prices=prices)['plans']:
            if rp.get('plan_id') == params.plan_id:
                rounds, realized = rp.get('rounds'), rp.get('realized_pnl')
                break
    except Exception as e:  # noqa: BLE001
        logger.warning('退出研判复盘汇总失败: %s', e)

    idx_ctx = {}
    try:
        rows = readiness_service.assess_all()
        hit = match_index_name(plan.get('symbol_name') or '', [r['name'] for r in rows])
        if hit:
            r = next(x for x in rows if x['name'] == hit)
            idx_ctx = {k: r.get(k) for k in ('name', 'valuation_percentile', 'verdict',
                                             'volatility', 'dist_52w_high', 'trade_date')}
    except Exception as e:  # noqa: BLE001
        logger.warning('退出研判估值数据获取失败: %s', e)

    ctx = {'plan': plan, 'position': position, 'rounds': rounds,
           'realized_pnl': realized, 'index': idx_ctx,
           'current_price': prices.get(plan['symbol'])}
    try:
        return ai_service.exit_review(ctx)
    except AINotConfigured as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f'AI 调用失败: {e}')


@app.post('/api/ai/weekly-review')
def ai_weekly_review():
    """组合周报复述：复盘统计 + 预警 → 叙述性周报。未配置key → 503。"""
    from datetime import datetime as _dt
    year, week, _ = _dt.now().isocalendar()
    try:
        review = review_service.review()
        alerts = today_service.today()['alerts']
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f'复盘数据汇总失败: {e}')
    ctx = {
        'week': f'{year}-W{week:02d}',
        'totals': review['totals'],
        'plans': [{k: p[k] for k in ('name', 'status', 'rounds', 'realized_pnl',
                                     'missed_buy', 'missed_sell')}
                  for p in review['plans']],
        'alerts': alerts,
    }
    try:
        return ai_service.weekly_review(ctx)
    except AINotConfigured as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f'AI 调用失败: {e}')


class AIOptimizeReviewParams(BaseModel):
    symbol: str
    symbol_name: Optional[str] = None
    amount_per_grid: float = Field(default=10000, gt=0)
    step_increase: float = 0
    profit_retention: float = 0
    fee_rate: float = Field(default=settings.BACKTEST_FEE_RATE, ge=0, le=0.10)
    min_fee: float = Field(default=settings.BACKTEST_MIN_FEE, ge=0, le=1000)
    slippage_rate: float = Field(default=settings.BACKTEST_SLIPPAGE_RATE, ge=0, le=0.10)
    lookback_days: int = Field(default=750, ge=20, le=1500)


@app.post('/api/ai/optimize-review')
def ai_optimize_review(p: AIOptimizeReviewParams):
    """AI 解读参数寻优：读 25 格矩阵给出带上下文的建议。未配置key → 503。"""
    try:
        prices = etf_service.daily_closes(p.symbol, p.lookback_days)
        if len(prices) < 20:
            raise ValueError('历史数据不足，至少需要 20 个有效交易日')
        matrix = backtest_service.optimize(p.dict(), prices)
    except ValueError as e:
        raise HTTPException(400, f'寻优数据不可用：{e}')

    # 关联监控指数上下文（估值分位/结论/波动），关联不上则跳过
    idx_ctx = {}
    try:
        rows = readiness_service.assess_all()
        hit = match_index_name(p.symbol_name or '', [r['name'] for r in rows])
        if hit:
            r = next(x for x in rows if x['name'] == hit)
            idx_ctx = {'name': hit, 'valuation_percentile': r.get('valuation_percentile'),
                       'verdict': r.get('verdict'), 'volatility': r.get('volatility')}
    except Exception:  # noqa: BLE001
        pass
    safety_ratio = None
    try:
        safety_ratio = portfolio_service.overview().get('safety_ratio')
    except Exception:  # noqa: BLE001
        pass

    ctx = {
        'symbol': p.symbol, 'symbol_name': p.symbol_name, 'n': matrix['n'],
        'amount': p.amount_per_grid, 'inc': p.step_increase, 'ret': p.profit_retention,
        'cells': matrix['cells'], 'best': matrix['best'],
        'costs': matrix.get('costs') or {
            'fee_rate': p.fee_rate, 'min_fee': p.min_fee,
            'slippage_rate': p.slippage_rate,
        },
        'validation': matrix.get('validation'),
        'index': idx_ctx, 'safety_ratio': safety_ratio,
    }
    try:
        return ai_service.optimize_review(ctx)
    except AINotConfigured as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f'AI 调用失败: {e}')


@app.post('/api/ai/discovery-review')
def ai_discovery_review(top: int = 10):
    """AI 研判最近一轮扫描的头部候选（不死属性判断）。未配置key → 503。"""
    result = discovery_service.scan_state().get('result')
    if not result or not result.get('items'):
        raise HTTPException(400, '请先运行一次品种扫描')
    ctx = {'batch': result.get('finished_at'), 'items': result['items'][:top]}
    try:
        return ai_service.discovery_review(ctx)
    except AINotConfigured as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f'AI 调用失败: {e}')


@app.get('/api/summary')
def summary():
    return trade_service.get_summary()


@app.get('/api/today')
def today(near_pct: float = 2.0):
    """今日视图：临近档位待办 + 三盏预警灯 + 组合摘要（执行感知）"""
    return today_service.today(near_pct=near_pct)


@app.get('/api/review')
def review(lookback_days: int = 250):
    """复盘统计：分计划回合/已实现/留存/纪律违约 + 组合合计"""
    prices = {}
    try:
        symbols = [p['symbol'] for p in trade_service.get_positions() if p['shares'] > 0]
        if symbols:
            prices = {s: q['close'] for s, q in etf_service.quotes(symbols).items()
                      if q and q.get('close')}
    except Exception as e:  # noqa: BLE001
        logger.warning('复盘页行情获取失败，降级为成本口径: %s', e)
    return review_service.review(lookback_days=lookback_days, prices=prices)


# ---------- 监控池管理 ----------

class WatchlistAddParams(BaseModel):
    ts_code: str
    name: str
    category: Optional[str] = None
    source: str = 'index'  # index(宽基/中证) / sw(申万)
    backfill_years: int = Field(default=5, ge=1, le=10)


@app.get('/api/watchlist')
def watchlist_get():
    """监控池清单（雷达/估值管线读取对象）"""
    return watchlist_service.list_indices()


@app.post('/api/watchlist')
def watchlist_add(p: WatchlistAddParams):
    """加入监控池，并在后台回填该指数历史估值（默认 5 年）"""
    try:
        item = watchlist_service.add(p.ts_code, p.name, p.category, p.source)
    except ValueError as e:
        raise HTTPException(400, str(e))

    def _backfill():
        try:
            ValuationService().backfill_index(
                {'ts_code': p.ts_code, 'name': p.name, 'source': p.source},
                years=p.backfill_years)
        except Exception as e:  # noqa: BLE001
            logger.warning('监控池新增回填失败 %s: %s', p.ts_code, e)

    threading.Thread(target=_backfill, daemon=True).start()
    return {'ok': True, 'item': item, 'message': '已加入监控池，历史数据回填中'}


@app.delete('/api/watchlist/{ts_code}')
def watchlist_remove(ts_code: str):
    """移出监控池（历史估值数据保留，雷达不再展示）"""
    if not watchlist_service.remove(ts_code):
        raise HTTPException(404, '该指数不在监控池中')
    return {'ok': True}


# ---------- 品种发现（智能寻品） ----------

@app.post('/api/discovery/scan')
def discovery_scan():
    """启动全池扫描（后台线程）：申万 L1+L2 行业指数，低估+波动+流动性三筛"""
    if discovery_service.scan_state()['running']:
        return {'ok': True, 'message': '扫描已在进行中'}
    threading.Thread(target=discovery_service.run_scan,
                     args=(sw_service, etf_service), daemon=True).start()
    return {'ok': True, 'message': '扫描已启动'}


@app.get('/api/discovery/scan')
def discovery_scan_state():
    """扫描进度与最近结果"""
    return discovery_service.scan_state()


# ---------- 组合层（底仓/网格/现金三账户 + 资金流水） ----------

class FundFlowParams(BaseModel):
    flow_date: str  # YYYY-MM-DD
    direction: str  # deposit / withdraw
    amount: float = Field(gt=0)
    note: Optional[str] = None


@app.get('/api/portfolio')
def portfolio_overview(with_quotes: bool = True):
    """三账户总览：本金/现金/底仓/网格/留存 + 安全线（满格资金÷本金）"""
    prices = {}
    if with_quotes:
        try:
            symbols = [p['symbol'] for p in trade_service.get_positions() if p['shares'] > 0]
            if symbols:
                prices = {s: q['close'] for s, q in etf_service.quotes(symbols).items()
                          if q and q.get('close')}
        except Exception as e:  # noqa: BLE001 — 行情不可用则按成本口径返回
            logger.warning('组合页行情获取失败，降级为成本口径: %s', e)
    try:
        watchlist_rows = watchlist_service.list_indices()
    except Exception as e:  # noqa: BLE001 — 监控池不可用则不产出行业分布
        logger.warning('监控池读取失败，跳过行业分布: %s', e)
        watchlist_rows = None
    return portfolio_service.overview(prices, watchlist_rows=watchlist_rows)


@app.get('/api/portfolio/allocation')
def portfolio_allocation():
    """资金分配建议：现金水位 × 雷达评分 → 下一笔钱的去向"""
    prices = {}
    try:
        symbols = [p['symbol'] for p in trade_service.get_positions() if p['shares'] > 0]
        if symbols:
            prices = {s: q['close'] for s, q in etf_service.quotes(symbols).items()
                      if q and q.get('close')}
    except Exception as e:  # noqa: BLE001 — 行情不可用按成本口径
        logger.warning('资金分配建议行情获取失败，降级为成本口径: %s', e)
    ov = portfolio_service.overview(prices)
    try:
        rows = readiness_service.assess_all()
    except Exception as e:  # noqa: BLE001 — 无估值数据时按无候选处理
        logger.warning('资金分配建议雷达数据获取失败: %s', e)
        rows = []
    return PortfolioService.allocation_advice(ov, rows)


@app.get('/api/portfolio/fund-flows')
def fund_flow_list():
    return portfolio_service.list_flows()


@app.post('/api/portfolio/fund-flows')
def fund_flow_add(p: FundFlowParams):
    try:
        return portfolio_service.add_flow(p.dict())
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete('/api/portfolio/fund-flows/{flow_id}')
def fund_flow_delete(flow_id: int):
    if not portfolio_service.delete_flow(flow_id):
        raise HTTPException(404, '流水不存在')
    return {'ok': True}
