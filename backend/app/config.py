"""应用配置与持久化。

系统定位：主升浪捕手 —— 标的池股票命中主升浪战法即发邮件提醒。
通知渠道仅保留 SMTP 邮件，其余渠道已移除。

配置项（标的池、战法开关与阈值、邮件、扫描节奏）保存在
backend/data/config.json，支持运行时通过 API 修改并立即生效。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CONFIG_FILE = DATA_DIR / "config.json"
DATA_DIR.mkdir(parents=True, exist_ok=True)


# ----------------------------- 数据模型 -----------------------------

STRATEGY_NAMES = ["量价突破", "三重共振", "四特征共振", "龙出水", "三线底部启动", "涨停回调", "强势续攻", "洗盘反包"]
BEAR_STRATEGY_NAMES = ["双线死叉", "三死叉见顶", "生命线破位", "MACD高位死叉", "量价背离"]


class StrategyRules(BaseModel):
    """战法量化阈值（可通过界面调整）。"""

    volume_ratio: float = Field(default=1.5, ge=1.0, le=5, description="放量倍数阈值")
    resonance_window: int = Field(default=3, ge=1, le=10, description="三重共振同步窗口(交易日)")
    feature_window: int = Field(default=20, ge=5, le=60, description="四特征回看窗口(交易日)")
    box_days: int = Field(default=40, ge=20, le=120, description="龙出水横盘天数")
    box_max_range: float = Field(default=0.35, ge=0.05, le=1.0, description="龙出水箱体最大振幅")
    ma_spread: float = Field(default=0.10, ge=0.01, le=0.5, description="均线粘合离散度")
    box_break_vol: float = Field(default=2.0, ge=1.0, le=5, description="龙出水突破放量倍数")
    cross_window: int = Field(default=5, ge=1, le=15, description="三线金叉回看窗口")
    # 涨停回调（低吸）
    limitup_lookback: int = Field(default=20, ge=5, le=60, description="涨停回看窗口(交易日，含连板)")
    pullback_max_days: int = Field(default=8, ge=2, le=20, description="涨停后最长回调天数")
    pullback_shrink_days: int = Field(default=3, ge=2, le=10, description="回调缩量观察天数")
    pullback_shrink_ratio: float = Field(default=0.7, ge=0.2, le=1.0, description="回调均量/涨停日量上限")
    pullback_vol_ratio: float = Field(default=1.5, ge=1.0, le=5, description="放量启动量比阈值")
    # 强势续攻（涨停后缩量整理/直接续板，不必跌破涨停收盘价）
    strong_max_days: int = Field(default=10, ge=2, le=20, description="强势续攻涨停后观察天数")
    strong_vol_ratio: float = Field(default=1.2, ge=1.0, le=5, description="缩量转折放量阈值(默认1.2,抓缩量后首波启动)")
    strong_shrink_ratio: float = Field(default=1.0, ge=0.3, le=1.5, description="转折前一日量比上限(缩量确认)")
    strong_accel_ratio: float = Field(default=2.0, ge=1.0, le=8, description="连续板直接加速放量阈值")
    strong_max_vol_ratio: float = Field(default=3.0, ge=0.0, le=20.0,
                                         description="强势续攻量比上限(0=不限)。10月回测:量比<3时大亏-43%、妖股保留85.7%，"
                                                     "妖股模式若手动开启强势续攻时同样生效，默认3.0保护追高")
    # 洗盘反包（大跌洗盘后首板反包，抓连板股启动初期）
    wash_lookback: int = Field(default=8, ge=3, le=15, description="洗盘反包回看窗口(交易日)")
    wash_drop_pct: float = Field(default=7.0, ge=3.0, le=15.0, description="洗盘大跌门槛(跌幅百分比,默认7%)")
    # 位置过滤（2026-11-30 五年回测）：反包当日已是追高位置的信号质量更差。
    wash_pos_filter_enabled: bool = Field(
        default=False,
        description="洗盘反包位置过滤：近10日涨幅与距60日高点同时达标才出信号（默认关）。"
                    "五年回测（闸门内）：加换手≤8%后 49.2%/+2.18% → 再加位置过滤 51.8%/+2.21%，"
                    "但笔数 -31%、累计收益 -30%（1500→1052），2025 年略差；"
                    "三条全开只覆盖 25/1210 个交易日（约 5 天/年），信号会明显变少——"
                    "要极致胜率再开，日常盯盘建议关")
    wash_gain10_max: float = Field(default=5.0, ge=0, le=50,
                                   description="位置过滤·近10日累计涨幅上限(%)：超过视为追高，不出信号（默认5%）")
    wash_dist60h_max: float = Field(default=-10.0, ge=-50, le=0,
                                    description="位置过滤·距60日高点上限(%)：越接近0越贴高点，"
                                                "超过此值（如 -5%）视为追高，不出信号（默认 -10%，即需离高点至少10%）")
    # 下跌战法
    death_cross_window: int = Field(default=5, ge=1, le=15, description="死叉回看窗口(交易日)")
    death_high_pct: float = Field(default=0.5, ge=0, le=1, description="双线死叉相对高位分位门槛")
    triple_death_window: int = Field(default=5, ge=1, le=10, description="三死叉同步窗口(交易日)")
    break_vol: float = Field(default=1.5, ge=1.0, le=5, description="破位放量增强倍数")
    divergence_window: int = Field(default=30, ge=10, le=90, description="背离/新高回看窗口(交易日)")


class StrategySwitches(BaseModel):
    """上涨战法开关。

    默认按 2026-11-21 三个月全市场回测冠军方案：洗盘反包单战法 +
    情绪点火闸门（胜率 64.5%、平均 +5.36%，基线 22.8%/-3.92%）。
    涨停回调（34笔/胜率8.8%/妖股0）与强势续攻（胜率17.6%，仅强市
    &量比<3 下可用）默认关闭，可在配置页随时开启。
    """
    量价突破: bool = False
    三重共振: bool = False
    四特征共振: bool = False
    龙出水: bool = False
    三线底部启动: bool = False
    涨停回调: bool = False
    强势续攻: bool = False
    洗盘反包: bool = True

    def as_dict(self) -> dict[str, bool]:
        return {name: getattr(self, name) for name in STRATEGY_NAMES}


class BearStrategySwitches(BaseModel):
    """下跌/离场战法开关。默认只保留双线死叉与生命线破位两个核心危险信号。"""
    双线死叉: bool = True
    三死叉见顶: bool = False
    生命线破位: bool = True
    MACD高位死叉: bool = False
    量价背离: bool = False

    def as_dict(self) -> dict[str, bool]:
        return {name: getattr(self, name) for name in BEAR_STRATEGY_NAMES}


class AlertRules(BaseModel):
    """保留的通用异动阈值（页面仍展示，但不用于主升浪推送）。"""

    price_change_pct: float = Field(default=4.0, ge=0.1, le=20, description="个股日内涨跌幅阈值(%)")
    volume_ratio: float = Field(default=2.0, ge=1.0, le=10, description="放量倍数阈值")
    fund_flow_amount: float = Field(default=50_000_000, ge=0, description="主力资金净额阈值(元)")
    sector_change_pct: float = Field(default=3.0, ge=0.1, le=15, description="板块涨跌幅阈值(%)")
    lhb_net_buy: float = Field(default=20_000_000, ge=0, description="龙虎榜净买入阈值(元)")
    watchlist_only: bool = Field(default=True, description="异动是否仅针对标的池")


class NotifierConfig(BaseModel):
    """邮件通知渠道配置（唯一支持的渠道）。"""

    id: str = "email"
    type: Literal["email"] = "email"
    name: str = "邮件通知"
    enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 465
    # auto=按端口自动协商（465 SSL / 587 STARTTLS / 其他明文）并在失败时降级重试；
    # 也可强制 ssl / starttls / plain，用于企业邮箱只支持某一种的场景。
    smtp_security: Literal["auto", "ssl", "starttls", "plain"] = "auto"
    smtp_timeout: int = 15
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = ""
    mail_to: str = ""


class ScanConfig(BaseModel):
    """扫描节奏配置。"""

    enabled: bool = Field(default=True, description="是否开启后台自动盯盘（默认开启）")
    trading_interval: int = Field(default=300, ge=30, description="盘中扫描间隔(秒)")
    lunch_interval: int = Field(default=600, ge=30, description="午休扫描间隔(秒)")
    closed_interval: int = Field(default=1800, ge=60, description="收盘后扫描间隔(秒)")
    only_trading_days: bool = Field(default=True, description="兼容旧配置，自动盯盘仅限交易日")
    only_trading_hours: bool = Field(default=True,
                                     description="仅盘中推送标的池信号（9:30-11:30/13:00-15:00）。"
                                                 "关闭后交易日凌晨也会拿最近交易日数据扫描推送——"
                                                 "2026-11-23 凌晨误推【主升浪提醒】的根因，默认开")
    cooldown_seconds: int = Field(default=86400, ge=0,
                                  description="同一股票同一战法告警冷却时间(秒)，默认24小时避免重复提醒")
    market_push_times: list[str] = Field(
        default=["14:00", "14:40"],
        description="全市场扫描推送/买进时点(HH:MM 列表，支持全天任意交易时段)。"
                    "默认 14:00/14:40 尾盘双时点；改动后由 scheduler.refresh 立即重排，无需重启",
    )
    kline_refresh_time: str = Field(
        default="15:10",
        description="收盘后自动刷新全市场K线缓存的时点(HH:MM，回放功能数据源；休市日自动跳过)",
    )
    daily_check_time: str = Field(
        default="09:20",
        description="每日系统自检邮件时点(HH:MM)：检查数据源/K线缓存/调度任务/邮件渠道/持仓并邮件汇报",
    )
    wzq_watch_enabled: bool = Field(
        default=True,
        description="弱转强观察池：收盘后筛当日巨量炸板（触板未封+收盘离板≥1.5%+量比≥2.5），"
                    "纯观察提醒供次日竞价人工判断，不构成买卖信号",
    )
    wzq_watch_time: str = Field(
        default="15:20",
        description="弱转强观察池扫描推送时点(HH:MM，收盘后行情快照口径；休市日跳过)",
    )
    pattern_watch_enabled: bool = Field(
        default=True,
        description="盘中形态监控：全市场「洗盘反包·进行中」与「N日新高突破」实时提醒（每票每日每形态一次）",
    )
    pattern_poll_minutes: int = Field(default=3, ge=1, le=15,
                                      description="形态监控轮询间隔(分钟，仅盘中)。慢车道：全市场形态+板块异动")
    pattern_fast_seconds: int = Field(default=45, ge=0, le=300,
                                      description="反包候选快车道轮询秒数(0=关)：只盯反包候选池几十只票，"
                                                  "爆发(涨幅≥5%或触板且守生命线)45秒级提醒。HTTP行情源的物理极限即此，"
                                                  "秒级tick需websocket数据源")
    intraday_wzq_enabled: bool = Field(default=True,
                                      description="盘中弱转强：仅昨日连板断板/炸板，今日先弱后收复、放量突破并持续确认；买入候选提醒，规则待验证，不自动下单")
    dip_watch_enabled: bool = Field(default=True,
                                    description="水下低吸提醒：白名单(近10日涨停∪断板∪持仓)内，现价-2%~+1.5%且量比≥2.5且站上分时均价线→提醒；依据5年320万样本消融(水下+爆量+3.65%/73%)，不自动下单")
    war_map_time: str = Field(default="09:25", description="盘前作战地图发送时点(HH:MM)：候选名单+生命线+昨日情绪背景")
    lunch_review_time: str = Field(default="11:35", description="午盘复盘发送时点(HH:MM)：上午板块红绿榜+点火读数+候选异动+持仓快照+午后展望")
    sentiment_panel_time: str = Field(default="15:18", description="市场情绪面板计算发送时点(HH:MM)：收盘后统计赚钱效应/连板高度/炸板率并归档")
    tailpick_enabled: bool = Field(default=True, description="尾盘优选推荐开关（个股≤4只+ETF建议）")
    tailpick_time: str = Field(default="14:35", description="尾盘优选计算推送时点(HH:MM)：14:35 开始算、14:40 前送达，赶在尾盘买入")
    tailpick_plan_time: str = Field(default="15:38", description="明日候选推送时点(HH:MM)：盘后基于收盘数据预筛次日优选，提前一天通知")
    tailpick_watch_enabled: bool = Field(default=True, description="低吸提醒开关：次日盘中候选回落进买入区间（昨收~+3%）/跌破止损即推送，每标的每日至多一次")
    vp_weekly_avoid_enabled: bool = Field(default=True,
                                         description="放量追高回避：尾盘三档统一剔除「量价齐升(涨幅≥2%+量比1.5~3)+周线向上」票。"
                                                     "回测5年177万样本：量价齐升 40.4%/−0.37%、周线向上 43.0%/−0.33%、"
                                                     "组合 38.5%/−0.63%，均弱于基线 44.0%/−0.23%，负期望不作买点")
    holdings_digest_enabled: bool = Field(default=True, description="持仓与昨日提醒汇总邮件开关：早盘11:20/尾盘14:45各一封，含持仓卖出风控摘要+昨日提醒复盘+今日已触发提醒")
    duanban_watch_enabled: bool = Field(default=True, description="断板弱转强：盘后登记昨日连板≥2断板票，次日9:27竞价高开分层提醒（回测：高开2~5 上板率33.8%/+1.23%，高开≥5 秒板档77%）；断板日尾盘买入已证伪不提醒")
    tdx_enabled: bool = Field(default=True, description="通达信指标日K预警（收盘后）：鬼手抄底（回测7-11月485次、次日开盘买胜率71.8%/均+5.82%）、"
                                                       "鬼手减仓（信号后5日均-2.50%的卖出预警）等；CCI超卖/金叉反弹触发过频不提醒")
    tdx_time: str = Field(default="15:15", description="通达信指标预警发送时点(HH:MM)：收盘后等K线刷新完成再扫描，用于次日操作")
    lanban_evening_time: str = Field(default="15:25", description="烂板接力·盘后候选发送时点(HH:MM)：收盘数据刷新完成后发送次日接力候选+接力确认价")
    oversold_alert_enabled: bool = Field(default=True,
                                         description="超跌反转盘中提醒：等权市场5日动量低于超跌线（动量死区下界-5%）时，"
                                                     "在指定时点播报超跌状态+点火读数+接力候选表现——超跌+点火=反转黄金坑（回测8月/9-14）")
    oversold_times: list[str] = Field(default_factory=lambda: ["10:30", "11:20", "14:00", "14:40"],
                                      description="超跌反转提醒时点列表(HH:MM)")
    auction_buy_enabled: bool = Field(default=True, description="竞价买入提醒：9:18预计算，撮合前提前候选与限价参考，撮合后开盘前复核；站内+邮件，不自动下单")
    lanban_auction_time: str = Field(default="09:23", description="竞价提前提醒(HH:MM)：9:20~9:24内，反包/鬼手/烂板/断板候选统一分层")
    early_review_time: str = Field(default="09:26", description="开盘前复核(HH:MM)：9:25~9:29内，按撮合开盘价复核可考虑/观察/放弃")
    pattern_break_high_days: int = Field(default=20, ge=5, le=120,
                                         description="新高突破的N日窗口")
    pattern_break_vr: float = Field(default=1.5, ge=1.0, le=10,
                                    description="新高突破的量比门槛")
    pattern_max_alerts: int = Field(default=20, ge=1, le=100,
                                    description="每日形态提醒总量上限（防刷屏）")
    pattern_board_alert: bool = Field(default=True,
                                      description="板块异动提醒：行业板块指数（或成分中位回退口径）达到阈值时提醒拉涨/砸盘（每板块每日各一次）")
    pattern_board_anomaly_pct: float = Field(default=1.9, ge=1.0, le=10,
                                             description="板块异动·拉涨阈值(%)：板块涨跌幅≥此值触发拉涨提醒（默认1.9）")
    pattern_board_down_pct: float = Field(default=2.3, ge=0.5, le=10,
                                          description="板块异动·砸盘阈值(%)：板块涨跌幅≤-此值触发砸盘提醒（默认2.3，独立于拉涨阈值，可更灵敏）")
    signal_track_enabled: bool = Field(default=True,
                                       description="信号验证闭环：trigger 级实盘信号落盘（data/signals/），"
                                                   "每日收盘后自动回填 T+1/5/10 结果并统计分策略胜率")
    signal_eval_time: str = Field(default="15:30",
                                  description="信号结果回填时点(HH:MM)：须晚于 kline_refresh（默认15:10），"
                                              "否则当日收盘K线未入库会少算一天的T+N窗口")
    signal_keep_days: int = Field(default=120, ge=7, le=3650,
                                  description="信号记录保留天数(默认120)，超期自动清理")
    auc_absorb_enabled: bool = Field(default=True,
                                     description="竞价承接扫描（9:26）：持仓个股+标的池+ETF池的量价分层处置指引。"
                                                 "口径=竞价承接矩阵（158万样本）：放量承接日内+3~4%、缩量高开-0.8~-1%")
    auc_absorb_time: str = Field(default="9:26", description="竞价承接扫描时点(HH:MM，集合竞价结束后、开盘前)")


class SellConfig(BaseModel):
    """持仓卖出风控：天量破位 + 20日线确认破位，盘中预警 + 尾盘确认。"""

    enabled: bool = Field(default=True, description="是否开启持仓卖出提醒")
    price_alert_enabled: bool = Field(default=True, description="盘中每分钟检查日跌幅与冲高回落")
    price_warn_pct: float = Field(default=3, ge=0.5, le=20, description="日跌幅或高点回落预警（%）")
    price_escalate_pct: float = Field(default=5, ge=1, le=30, description="日跌幅或高点回落升级（%）")
    # 主动止盈（2026-12-19）：回测证实洗盘反包的利润集中在信号→次日冲高段，
    # 之后继续持有为负期望(胜率15.2%)。新增"涨上去主动兑现"通道，与破位通道并行。
    # 照搬 ETF etfwatch 已验证的峰值跟踪口径（锚昨收），默认开、参数保守。
    spike_enabled: bool = Field(default=True,
                                description="主动止盈：盘中冲高兑现提醒（持仓票峰值回撤兑现+冲高兑现区），"
                                            "回测洗盘反包持有段−2.64%/胜率15.2%、次日冲高兑现+7.41%/91.4%，"
                                            "故涨上去也要主动提示兑现，与破位卖出并行")
    spike_trail_enabled: bool = Field(default=True,
                                      description="峰值回撤兑现：盘中高点较昨收≥spike_trail_min%后自高点回落≥spike_trail_dd%即提示兑现")
    spike_trail_min: float = Field(default=5.0, ge=1.0, le=20.0,
                                   description="峰值回撤兑现的峰值涨幅门槛(%)：当日盘中高点较昨收涨幅达此值")
    spike_trail_dd: float = Field(default=2.0, ge=0.5, le=10.0,
                                  description="峰值回撤兑现的回落幅度(%)：自当日高点回落达此值")
    spike_zone_enabled: bool = Field(default=True,
                                     description="冲高兑现区：现价较昨收涨幅≥spike_zone_pct%即提示（急拉后回落概率大，可部分兑现）")
    spike_zone_pct: float = Field(default=6.0, ge=2.0, le=15.0,
                                  description="冲高兑现区涨幅门槛(%)")
    volume_surge_ratio: float = Field(default=4.5, ge=1.0, le=20,
                                      description="天量破位量比阈值（盘中用行情源量比，默认4.5）")
    ma20_buffer: float = Field(default=0.01, ge=0, le=0.1,
                               description="20日线有效跌破缓冲比例")
    ma20_slope: float = Field(default=-0.005, ge=-0.05, le=0.05,
                              description="MA20 五日斜率门槛，向下才算破位")
    fast_break_enabled: bool = Field(default=True, description="是否启用快速破位确认通道")
    fast_break_pct: float = Field(default=0.02, ge=0.005, le=0.1,
                                  description="快速破位：单日收盘低于MA20的比例(默认2%)")
    # 双通道：盘中急跌预警 + 尾盘破MA10确认（针对连板急跌，MA20 严重滞后的问题）
    rapid_drop_enabled: bool = Field(default=True, description="是否启用盘中急跌预警通道")
    rapid_drop_pct: float = Field(default=0.08, ge=0.02, le=0.2,
                                  description="盘中急跌预警：当日跌幅达此比例即预警(默认8%)")
    ma10_break_enabled: bool = Field(default=True, description="是否启用尾盘破MA10确认通道")
    ma10_break_drop_pct: float = Field(default=0.05, ge=0.01, le=0.2,
                                       description="破MA10确认：当日跌幅达此比例(默认5%)")
    # 缩量跌停确认：放量急跌多为洗盘，缩量跌停才是趋势末端。盘中急跌预警仍照发，
    # 但尾盘「急跌破位」确认要求破MA10 或 缩量跌停，避免强势票洗盘被反复确认轰炸。
    shrink_limit_ratio: float = Field(default=0.5, ge=0.1, le=3.0,
                                      description="缩量跌停量比上限(默认0.5)，量比≤此值且跌幅达标才算缩量跌停")
    shrink_limit_drop: float = Field(default=0.095, ge=0.05, le=0.2,
                                     description="缩量跌停跌幅门槛(默认9.5%)")
    ma10_consec_enabled: bool = Field(default=True,
                                      description="MA10连续破位卖出：连续N天收盘跌破MA10即确认卖出（第4通道）")
    ma10_consec_days: int = Field(default=2, ge=2, le=10,
                                  description="MA10连续破位天数：连续N天收盘<MA10即触发")
    touch_ma10_exit_enabled: bool = Field(default=True,
                                          description="30日内首板后第4次回踩MA10预警卖出（第5通道）：涨停后每次回踩到MA10附近均视为一次考验，第4次说明主力反复护盘已到极限")
    touch_ma10_count: int = Field(default=4, ge=2, le=10,
                                  description="回踩MA10次数阈值：达到此次数即预警卖出")
    touch_ma10_window: int = Field(default=30, ge=10, le=60,
                                   description="首板回看窗口(交易日)：从最近30日内首个涨停日起算")
    touch_strong_reset_enabled: bool = Field(default=False,
                                             description="第5通道回踩计数从最近一次强势日(大阳线)起算：洗盘反包的入场日即反包大阳，等价于从买入日起算，避免入场前洗盘段的回踩把计数用满")
    touch_strong_pct: float = Field(default=5.0, ge=3.0, le=15.0,
                                    description="强势日判定：当日涨幅≥此值(%)视为强势确认日，回踩计数从其次日重新开始")
    surge_exit_enabled: bool = Field(default=False,
                                     description="三次放量卖出（第6通道，默认关）：仅适用于烂板接力持仓的出场纪律"
                                                 "（从波内首次涨停起算，累计3次放量即离场——不贪最后一个铜板），"
                                                 "非全持仓通用规则；烂板接力持仓另行按此纪律管理")
    surge_days: int = Field(default=3, ge=2, le=6, description="放量次数阈值（默认3次即预警）")
    surge_vol_ratio: float = Field(default=1.5, ge=1.0, le=5.0,
                                   description="放量判定：当日量≥此前5日均量×此值")
    surge_window: int = Field(default=20, ge=5, le=60,
                              description="首次涨停回看窗口(交易日)：波内首个封板日起算")
    cooldown_enabled: bool = Field(default=True, description="是否启用确认冷却期(同一波下跌不重复发确认邮件)")
    cooldown_reset_pct: float = Field(default=0.03, ge=0.005, le=0.2,
                                      description="冷却重置：股价较上次确认价上涨超此比例视为创新高，允许新一轮确认")
    intraday_interval_minutes: int = Field(default=5, ge=1, le=30,
                                           description="盘中预警扫描间隔(分钟)")
    confirm_time: str = Field(default="14:50", description="尾盘确认时点(HH:MM)")
    notify_times: int = Field(default=2, ge=1, le=4,
                              description="同一破位交易日尾盘确认后追加提醒次数(至少2次通知)")
    # 浮盈分档止损：2026-11-21 回测显示持有>16天胜率48.8%、>30天100%，
    # 一律8%急跌砍仓会误伤主升浪。浮盈垫厚的票放宽阈值，让利润奔跑。
    tier_enabled: bool = Field(default=False,
                               description="是否启用浮盈分档止损（8-10月下跌市回测未证明有效，默认关闭）")
    tier_profit_pct: float = Field(default=0.30, ge=0.05, le=0.5,
                                   description="浮盈达标比例(默认30%)，超过则放宽止损")
    tier_rapid_pct: float = Field(default=0.12, ge=0.08, le=0.3,
                                  description="厚利档急跌预警阈值(默认12%，基准档8%)")
    tier_shrink_drop: float = Field(default=0.115, ge=0.08, le=0.25,
                                    description="厚利档缩量跌停确认门槛(默认11.5%，基准档9.5%)")
    tier_ma10_trail: bool = Field(default=True,
                                  description="厚利档启用10日线移动止盈：跌破MA10且收阴即确认，不等急跌")
    # 强市放宽卖出（2026-11-30 五年回测证伪，默认关）
    bull_relax_enabled: bool = Field(default=False,
                                     description="强市放宽卖出：指数站上MA20且MA20向上时，关闭第3通道"
                                                 "「急跌破位」尾盘确认（缩量跌停/破MA10），弱市自动恢复。"
                                                 "5 年回测（9431 笔反包样本）全线劣于现行：现行配置 +1.44% → "
                                                 "关第3通道 +1.31%、再关第4通道 +0.99%、"
                                                 "加浮盈≥10%门槛 +1.37%，仅 2022 年例外。默认关，供实盘对照")

    @model_validator(mode="after")
    def check_price_alerts(self) -> SellConfig:
        if self.price_escalate_pct <= self.price_warn_pct:
            raise ValueError("升级幅度必须大于预警幅度")
        return self


class FundamentalFilterConfig(BaseModel):
    """基本面筛选（2026-11-25 研究落地）：全市场信号关联业绩报表后按营收增速过滤。

    7-11月回测：营收同比>10% 的信号 117 笔胜率 53.0%、平均 +2.73%、总营收 +31,905 元，
    优于全部信号（276 笔 46.0%、+0.99%、+27,189 元）——少一半交易反而多赚钱。
    注意：7 月曾反向（31% vs 53%），因子中等强度非铁律；业绩缺失（未披露/新股）默认保留。
    """

    enabled: bool = Field(default=True, description="是否启用基本面筛选（营收增速）")
    min_rev_yoy: float = Field(default=10.0, ge=-100, le=1000,
                               description="最低营收同比增长(%)：低于此值的信号被过滤；业绩缺失的保留并标注")
    pick_max_float_cap: float = Field(default=150.0, ge=0, le=10000,
                                      description="精选候选流通市值上限(亿元)，0=不限。资金有限优选中小盘")
    pick_per_industry: int = Field(default=2, ge=1, le=10,
                                   description="精选名单每行业最多几只（龙头+龙二）")




class MarketRegimeConfig(BaseModel):
    """大盘环境过滤：指数在MA20下方或MA20向下时暂停/减半开新仓。

    2026-11-21 回测结论：8/10-8/30 的 508 个买入信号全程处于上证-9.7%的
    下跌市，逆势开仓是最大亏损来源。强市（指数站上MA20且MA20不向下）才
    全力开新仓；弱市暂停或减半，避免信号被系统性下跌带垮。

    情绪点火闸门（2026-11-21 三个月全市场回测新增）：昨日涨停股今日的
    涨幅中位数 ≥ 阈值视为「情绪点火日」。8/9/10 月 2014 笔信号回测：
    基线胜率 22.8%，点火闸门(中位数≥3%)后 44.9%；配合洗盘反包单战法
    64.5%、平均收益 +5.36%（8月弱市洗盘反包胜率高达 60.6%）。阈值
    2.0~4.0 全区间稳健（55%~65.5%），非过拟合孤点。
    """

    enabled: bool = Field(default=True, description="是否启用大盘环境过滤")
    index_code: str = Field(default="sh000001", description="大盘指数代码（腾讯/sina 格式）")
    ma_period: int = Field(default=20, ge=5, le=60, description="大盘均线周期(默认20日)")
    slope_lookback: int = Field(default=5, ge=2, le=20, description="均线斜率回看交易日(默认5日)")
    weak_action: str = Field(default="half", pattern="^(pause|half)$",
                             description="弱市动作：pause=暂停开新仓，half=减半（仅保留主战法）。"
                                         "三个月回测显示弱市里洗盘反包胜率 42.4%(8月弱市 60.6%)，"
                                         "half 优于 pause")
    # 战法权重倾斜：洗盘反包为主战法；强势续攻仅在强市开启
    wash_primary: bool = Field(default=True, description="洗盘反包设为主战法（通知/排序优先）")
    strong_requires_bull: bool = Field(default=True,
                                       description="强势续攻仅在强市开启（弱市自动屏蔽该战法）")
    monster_force_strong: bool = Field(default=False,
                                       description="妖股模式是否强制开启强势续攻。5 年回测（2021-12~2026-11）："
                                                   "强势续攻无闸门口径 18893 笔胜率 27.2%、平均 -1.66%、盈亏比 0.68，"
                                                   "是妖股模式 -0.19% 的主要拖累；关掉强制续攻后妖股模式（反包+无闸门）"
                                                   "回到 42.2%/+1.82%。默认关，保留开关供对照")
    # 情绪点火闸门：昨日涨停股今日溢价决定今日能否开新仓（妖股模式自动绕过）
    ignition_enabled: bool = Field(default=True,
                                   description="是否启用情绪点火闸门：昨日涨停股今日涨幅中位数低于阈值时暂停开新仓")
    ignition_threshold: float = Field(default=3.0, ge=0.0, le=10.0,
                                      description="点火阈值(%)：昨日涨停股今日涨幅中位数≥此值视为点火日，"
                                                  "三个月回测 3.0 最优(2.0~4.0 均稳健)")
    # 点火盘中监控：确认点火立即提醒（稳妥版：连续确认+退潮预警+一日两条封顶）
    ignition_watch_enabled: bool = Field(default=True,
                                         description="盘中点火监控：连续 ignition_sustain_checks 次达标即提醒点火，跌破0提醒退潮")
    ignition_watch_minutes: int = Field(default=1, ge=1, le=30,
                                        description="点火监控检查间隔(分钟)，默认1分钟：连续3次达标约3分钟确认点火（原5分钟轮询需15分钟）")
    ignition_sustain_checks: int = Field(default=3, ge=1, le=10,
                                         description="确认点火需要的连续达标次数(默认3次=约3分钟持续)，过滤开盘冲高假点火")
    ignition_min_pool: int = Field(default=10, ge=1, le=100,
                                   description="点火监控最小样本池(昨日涨停家数)，过小不可信则跳过")
    ignition_auto_scan: bool = Field(default=False,
                                     description="点火确认后是否立即执行一次全市场扫描推送（默认关，仅提醒；稳妥起见信号仍按推送时点出）")
    ignition_min_breadth: int = Field(default=60, ge=0, le=1000,
                                      description="点火日广度确认：当日实时涨停家数≥此值才开仓（0=关）。"
                                                  "阶段研究：点火∧高潮(家数≥100)信号胜率82.7%/+8.3万，"
                                                  "点火∧修复(家数不足)仅14.6%/-5.1万。2026-11-30 五年回测复核"
                                                  "（闸门+换手≤8%，604~689 笔）：60→50.1%/+2.31%/累计1537、"
                                                  "80→50.3%/+2.33%/累计1433、100→52.2%/累计1311，三档胜率"
                                                  "差异不显著（95%CI±4pp）。60 档与 80 档开仓日仅差 1 天但"
                                                  "累计收益最高，故默认 60（盘中 14:00 池子约覆盖九成，等效全量约 68）；"
                                                  "只做普涨日设 100，0=关")
    ignition_tier_breadth: int = Field(default=100, ge=1, le=1000,
                                       description="全仓档广度阈值：点火日当日涨停家数≥此值为全仓档，低于为试错档"
                                                   "(建议1/4仓位)。纯提示不拦截——回测全仓档胜率82.7%、试错档19.8%，"
                                                   "阶梯仓位样本内营收+7.1万 vs 全等仓+3.4万，资金敞口降43%")
    ignition_bomb_gate_enabled: bool = Field(default=True,
                                             description="炸板闸门：昨日市场炸板率(触板未封/触板)超阈值时即使溢价达标也不点火。"
                                                         "情绪周期经典指标——7-11月回测：叠加后总收益+5.99→+8.36万，胜率51.8%→57.5%（全网因子研究最优）")
    ignition_bomb_rate_max: float = Field(default=45.0, ge=10.0, le=80.0,
                                          description="炸板闸门阈值(%)：昨日炸板率超过此值拦截开新仓（默认45，对应「资金分歧极大」）")
    momentum_dead_zone_enabled: bool = Field(default=True,
                                             description="市场动量死区过滤：等权全市场5日动量在阴跌区间（默认-5~0%）时"
                                                         "即使点火也不开新仓。6-11月回测：该区间入场24.7%胜率/场均-1.77%（89笔-1.58万）"
                                                         "为最差环境；过滤后改善约+1.58万（+20%）。与炸板闸门互补（阴跌区≠炸板高潮）")
    momentum_dead_low: float = Field(default=-5.0, ge=-30.0, le=0.0,
                                     description="动量死区下界(%)：等权市场5日动量低于此值视为超跌反转区（允许，历史出黄金坑）")
    momentum_dead_high: float = Field(default=0.0, ge=-10.0, le=10.0,
                                      description="动量死区上界(%)：等权市场5日动量高于此值视为动量向上（允许）")
    # 波动收缩标注（2026-11-28 引入，仅信息标注不改判定——回测结论见 STRATEGY_BOUNDARY.md）
    vcp_note_enabled: bool = Field(default=True,
                                   description="启动信号附带波动收缩读数：trigger 信号 readings 带 VCP收缩比/"
                                               "布林squeeze，收缩成立时在买入理由追加标注（不影响战法判定）")
    vcp_contraction_max: float = Field(default=0.65, ge=0.2, le=1.5,
                                       description="波动收缩判定：近10日振幅/前20日振幅 ≤ 此值视为收缩（VCP 口径，默认0.65）")
    absorb_note_enabled: bool = Field(default=True,
                                      description="洗盘反包信号附带「分歧强承接」标注：盘中破开盘价后收回（低点<开盘≤现价）。"
                                                  "2026-11-28 回测：该组 141笔 胜率75.9%/+5.48% vs 全天不破开盘组 65.9%/+4.36%"
                                                  "——短暂击穿快速收回=强势洗盘（仅标注不改判定）")


class MarketFilterConfig(BaseModel):
    """全市场涨停回调扫描的板块与价格筛选。"""

    include_st: bool = Field(default=False, description="是否纳入 ST / *ST 股票")
    main_board: bool = Field(default=True, description="主板（60/00 开头）")
    kcb: bool = Field(default=True, description="科创板（688/689 开头）")
    cyb: bool = Field(default=True, description="创业板（300/301 开头）")
    bj: bool = Field(default=False, description="北交所（43/83/87/92 开头）")
    min_price: float = Field(default=0.0, ge=0, description="最低股价(元)，0 表示不限")
    max_price: float = Field(default=0.0, ge=0, description="最高股价(元)，0 表示不限")
    turnover_max: float = Field(default=8.0, ge=0.0, le=100.0,
                                description="换手率上限(%)，反包/续攻当日换手超过此值不产生买入信号（0=不限）。"
                                            "五年回测（8310 笔反包）：换手≤8% 5137 笔胜率 47.9%/均 +2.69%/累计 +1.38 万；"
                                            "换手>8% 3173 笔仅 33.1%/+0.40%——换手过高=分歧过大、承接差。"
                                            "叠加大盘闸门后 45.2%→49.2%，累计收益 1465→1500（不降反升），5/5 年提升。"
                                            "抓妖股模式同样生效：关掉(0)会多保留约 40% 的大牛，但胜率降 14pp")
    daily_signal_cap: int = Field(default=0, ge=0, le=200,
                                  description="每次扫描最多推送的信号数(0=不限)。回测:点火日信号可多达71只集中爆发"
                                              "(单只1万需71万资金)，按资金量设10~20可控制占用；随机等权抽签，"
                                              "强度排序已被回测证伪(高分=追高)不采用")
    a_kill_skip_enabled: bool = Field(default=False,
                                      description="A杀过滤：多日连跌(≥5天且累计≥15%)触底后N个交易日内的股票不产生买入信号。"
                                                  "7-11月回测证伪：被过滤的56笔反而更强(胜率57.1%/+3.09% vs 其余49.3%/+0.77%)——"
                                                  "深跌后的反包涨停是超跌深度洗盘形态，质量更高；默认关闭供实盘对照")
    a_kill_days: int = Field(default=3, ge=0, le=10,
                             description="触底后不碰交易日数：A杀触底日及随后N-1个交易日内不碰(默认3)")
    a_kill_down_days: int = Field(default=5, ge=2, le=20,
                                  description="A杀判定：连续下跌交易日数≥此值(默认5天连跌)")
    a_kill_cum_drop: float = Field(default=15.0, ge=5.0, le=50.0,
                                   description="A杀判定：连跌段累计跌幅≥此值(%)，从段前收盘到段底(默认15%)")
    vp_combo_filter_enabled: bool = Field(default=True,
                                          description="换手率×量比四象限过滤：剔除C1（换手>5%且量比2~3的温和放量反包）。"
                                                      "7-11月回测：C1入场21笔胜率19%/均-2.76%，为全样本最差象限（经典口径反向）；剔除后总收益4.52→5.10万")
    vp_combo_exclude_c4: bool = Field(default=False,
                                      description="四象限过滤同时剔除C4（换手>10%且量比<1，无量诱多）：入场45.9%偏弱但合计仍+0.13万，剔除约中性，默认不剔")
    rank_sort_enabled: bool = Field(default=True,
                                    description="信号排序权重（只重排展示顺序，不做任何过滤）。同批信号按「温和量 + 低位」打分："
                                                "量能=当日量/昨日量，落在温和区间得满分；位置=距前 60 日最高，越低分越高。"
                                                "43,305 笔真实信号的实测：按此权重排序取前 10%，洗盘反包期望 +3.96%/胜率 68.2%，"
                                                "后 10% 仅 -0.19%；而旧的「按强度排序」前 10% 是 -2.22%（验证了强度高分=追高）。"
                                                "关闭后回落到「阶段 → 主战法 → 强度」旧口径")
    rank_vol_lo: float = Field(default=0.7, ge=0.0, le=3.0,
                               description="温和量区间下沿（当日量/昨日量）。默认 0.7 对应「0.7~1.0 温和量」经验；"
                                           "实测量能是严格单调的（越缩越好）：<0.5 +4.37%、0.5~0.7 +1.28%、"
                                           "0.7~0.85 +0.86%、0.85~1.0 -0.40%、>3.0 -2.63%。"
                                           "放宽到 0.5 后前 10% 期望 +1.79%→+2.01%，可按需下调")
    rank_vol_hi: float = Field(default=1.0, ge=0.0, le=5.0,
                               description="温和量区间上沿（当日量/昨日量）。超过后线性衰减，2.7 倍以上归零"
                                           "（巨量=出货，次日溢价基本被吃光）")


class EtfItem(BaseModel):
    code: str = Field(description="ETF 代码（6位）")
    name: str = Field(default="", description="ETF 名称")
    alert_below: float | None = Field(default=None,
                                      description="手动盯盘线：盘中现价跌破该价即推送一次预警（每标的每日至多一次），"
                                                  "用于自定义操作纪律（如『跌破1.20先减一半』）；不设则不触发")
    alert_below_note: str = Field(default="", description="跌破手动盯盘线时的提示文案（拼进预警，说明该执行什么纪律）")


class EtfConfig(BaseModel):
    """场内板块 ETF 监控：策略经 2026-11-28 长历史回测定稿（见 STRATEGY_BOUNDARY.md ETF 节）。

    S4 波动收缩突破为唯一稳健胜出（12 组参数 9~10/10 正收益），默认开启；
    S1 趋势/S2 轮动/S3 情绪联动被证伪或过拟合，开关保留默认关。
    所有信号收盘确认、次日执行（ETF 为 T+1，当日买入不可当日卖出）。
    """

    enabled: bool = Field(default=True, description="是否启用 ETF 监控（盘后刷新+扫描推送）")
    pool: list[EtfItem] = Field(default_factory=lambda: [
        EtfItem(code="588000", name="科创50ETF"),
        EtfItem(code="588200", name="科创芯片ETF"),
        EtfItem(code="512480", name="半导体ETF"),
        EtfItem(code="515880", name="通信ETF"),
        EtfItem(code="159326", name="电网设备ETF"),
        EtfItem(code="518880", name="黄金ETF"),
    ], description="ETF 自选池（页面上可搜索全市场 ETF 增删）")
    safe_asset: str = Field(default="cash", description="空仓去处：cash=持币，或货币/国债ETF代码（回测未胜出现金，字段保留）")
    etf_holdings: list[str] = Field(default_factory=list,
                                    description="手动登记的 ETF 持仓（代码列表）——盘中跌破中轨卖出预警只对登记持仓生效")
    etf_costs: dict[str, float] = Field(default_factory=dict,
                                        description="ETF 持仓成本 {code: 买入价}——浮盈显示与试错纪律按此计算")
    squeeze_enabled: bool = Field(default=True,
                                  description="S4 波动收缩突破（主策略）：布林带宽 squeeze 后放量突破上轨买入，跌回中轨卖出")
    trend_enabled: bool = Field(default=False, description="S1 趋势 MA20 生命线（回测不稳健，默认关）")
    rotation_enabled: bool = Field(default=False, description="S2 双动量轮动（参数悬崖过拟合，默认关）")
    ignition_link_enabled: bool = Field(default=False, description="S3 情绪联动（回测证伪，默认关）")
    bb_window: int = Field(default=20, ge=10, le=60, description="布林带窗口")
    bb_std: float = Field(default=2.0, ge=1.0, le=3.0, description="布林带标准差倍数")
    squeeze_window: int = Field(default=60, ge=20, le=120, description="带宽 25 分位回看窗口")
    vol_ratio_min: float = Field(default=1.2, ge=1.0, le=3.0, description="突破日量比门槛（量/前5日均量）")
    freeze_note_enabled: bool = Field(default=True,
                                      description="情绪冰点状态提醒（非买入信号）：z20≤freeze_z 且 5日跌幅≤freeze_r5 双确认时标注。"
                                                  "2026-11-28 回测：冰点组 T+10 平均 -0.4~-0.6%——冰点后大概率继续弱，提醒勿急于抄底")
    freeze_z: float = Field(default=-1.5, ge=-4.0, le=0.0, description="冰点判定：收盘距 MA20 的 z 值上限")
    freeze_r5: float = Field(default=-4.0, ge=-20.0, le=0.0, description="冰点判定：5日累计跌幅上限(%)")
    freeze_intraday_enabled: bool = Field(default=True,
                                          description="盘中冰点快报（14:40）：用实时价近似 z20/5日涨幅，双确认即推送"
                                                      "「盘中冰点（收盘复核为准）」——2026-11-26 14:40 该提醒可覆盖科创50/半导体/电网设备/黄金四只冰点")
    freeze_intraday_time: str = Field(default="14:40", description="盘中冰点快报时点(HH:MM，仅交易时段)", pattern=r"^\d{1,2}:\d{2}$")
    preconfirm_enabled: bool = Field(default=False,
                                     description="独立预确认邮件开关（14:45）。ETF 预确认口径已并入 14:35 尾盘优选邮件"
                                                 "同封推送（资金分口径∪预确认口径去重合并），默认停发独立邮件；"
                                                 "如需恢复单独 14:45 提醒可开启")
    preconfirm_time: str = Field(default="14:45", description="预确认提醒时点(HH:MM，仅交易时段)", pattern=r"^\d{1,2}:\d{2}$")
    intraday_enabled: bool = Field(default=True,
                                   description="ETF 盘中预警（每5分钟）：持仓标的盘中跌破中轨→卖出预警（当日可卖，高价值）；"
                                               "未持仓标的盘中触及突破位→买入预警（当日买入T+1次日起可卖）。"
                                               "预警≠确认——执行仍以 15:20 收盘复核为准（该口径已经回测验证）")
    intraday_interval_minutes: int = Field(default=1, ge=1, le=30, description="盘中预警轮询间隔(分钟，默认1分钟≈实时；每次轮询=1次腾讯批量请求，成本可忽略)")
    trail_enabled: bool = Field(default=True,
                                description="浮盈回撤兑现提醒：持仓ETF当日盘中高点浮盈≥5%后，自高点回落≥2%即推送兑现提醒"
                                            "（冲高回落是板块ETF最常见的回吐形态）")
    trail_profit_min: float = Field(default=5.0, ge=1.0, le=20.0, description="回撤提醒的浮盈门槛(%)：当日盘中高点较昨收涨幅达到此值")
    trail_drawdown: float = Field(default=2.0, ge=0.5, le=10.0, description="回撤提醒的回落幅度(%)：自当日高点回落达此值")
    rapid_enabled: bool = Field(default=True,
                                description="盘中急跌预警：持仓ETF较昨收下跌≥rapid_drop_pct即推送（比破中轨更快触发，持仓者当日可卖）")
    rapid_drop_pct: float = Field(default=3.0, ge=1.0, le=15.0, description="急跌预警跌幅门槛(%)：ETF单日-3%已属大幅波动（用户校准：3个点就要）")
    spike_enabled: bool = Field(default=True,
                                description="冲高兑现区提醒：持仓ETF较昨收上涨≥spike_pct即推送（兑现区口径：急拉后回落概率大，"
                                            "2026-11-30 半导体ETF单日+10%场景即此）")
    spike_pct: float = Field(default=6.0, ge=2.0, le=15.0, description="冲高兑现提醒涨幅门槛(%)")
    vwap_enabled: bool = Field(default=True,
                               description="分时均线（VWAP）防线：持仓ETF盘中跌破当日量加权均价≥缓冲即推送「失守」"
                                           "（日内转弱），此前失守后收复则推送「收复」（分歧强承接=日内转强标记）。"
                                           "即教学『守住分时均线』的量化版")
    vwap_buffer_pct: float = Field(default=0.2, ge=0.0, le=2.0, description="VWAP 判定缓冲(%)：跌破/收复均需越过此缓冲防毛刺")
    fund_enabled: bool = Field(default=True,
                               description="ETF 资金监控（60 秒级）：东财主力净流入 + 腾讯主动买卖/折溢价，"
                                           "出「资金流入→可买」「拉高派发/折价出货→减」提醒。"
                                           "与价格硬线（跌破中轨/触及上轨）互补，两者独立去重")
    fund_interval_seconds: int = Field(default=60, ge=30, le=600,
                                       description="ETF 资金扫描间隔(秒)：池内走腾讯按码，成本极低")
    auction_enabled: bool = Field(default=True,
                                  description="ETF 竞价资金判断（9:25）：竞价量占昨量 + 高开幅度 + 折溢价，"
                                              "给「平开放量=可布局 / 高开抢筹=等回踩 / 深低开放量=减」")
    refresh_time: str = Field(default="15:12", description="ETF K线缓存刷新时点（须晚于个股 kline_refresh 15:10）")
    scan_time: str = Field(default="15:20", description="ETF 策略扫描推送时点（收盘确认口径，信号次日执行）")


class AppConfig(BaseModel):
    run_mode: str = Field(
        default="stable", pattern="^(stable|monster)$",
        description="运行模式：stable=稳健（大盘过滤+战法倾斜+快止损）；"
                    "monster=抓妖股（弱市照开+连板加速+厚利放宽止损且不移动止盈）",
    )
    watchlist: list[str] = Field(default_factory=lambda: ["600519", "000858", "300750"])
    available_capital: float = Field(default=0.0, ge=0,
                                     description="可用资金(元)，0=不做资金分配建议。设置后点火推送自动给出"
                                                 "具体组合：几只、每只几手、金额、留存现金与佣金预估（按置信档位+"
                                                 "盈利+行业分散优选，100股/手最小单位折算）。资金自管，系统不预留")
    alloc_max_count: int = Field(default=0, ge=0, le=10,
                                 description="资金分配最大只数，0=按资金自动分档（<3000=1只/<6000=2只/<10000=3只/其余4只）")
    commission_rate: float = Field(default=0.00025, gt=0, le=0.01,
                                   description="佣金率（小数）：默认0.00025=万2.5；万一填0.0001")
    commission_min: float = Field(default=5.0, ge=0,
                                  description="单笔最低佣金(元)：免5填0。影响小资金拆分成本，免5后多拆几只无额外负担")
    holdings: list[str] = Field(default_factory=list, description="已标记为持有的股票代码")
    holding_costs: dict[str, float] = Field(default_factory=dict,
                                            description="持仓成本价 {code: 买入价}，用于浮盈分档止损")
    sell: SellConfig = Field(default_factory=SellConfig)
    strategies: StrategySwitches = Field(default_factory=StrategySwitches)
    bear_strategies: BearStrategySwitches = Field(default_factory=BearStrategySwitches)
    strategy_rules: StrategyRules = Field(default_factory=StrategyRules)
    market_filter: MarketFilterConfig = Field(default_factory=MarketFilterConfig)
    fundamental_filter: FundamentalFilterConfig = Field(default_factory=FundamentalFilterConfig)
    market_regime: MarketRegimeConfig = Field(default_factory=MarketRegimeConfig)
    etf: EtfConfig = Field(default_factory=EtfConfig)
    rules: AlertRules = Field(default_factory=AlertRules)
    notification: list[NotifierConfig] = Field(
        default_factory=lambda: [NotifierConfig()]
    )
    scan: ScanConfig = Field(default_factory=ScanConfig)


# ----------------------------- 默认配置 -----------------------------

def default_config() -> AppConfig:
    return AppConfig()


_lock = threading.RLock()
_config: AppConfig | None = None


def _migrate(raw: dict[str, Any]) -> dict[str, Any]:
    """兼容旧配置：移除其他通知渠道，仅保留 email；补齐新字段。"""
    raw = dict(raw)
    # 运行模式：旧配置默认稳健模式
    raw.setdefault("run_mode", "stable")
    # 通知渠道只保留 email，并规范化字段
    old_channels = raw.get("notification") or []
    emails = [c for c in old_channels if isinstance(c, dict) and c.get("type") == "email"]
    if emails:
        kept = []
        for c in emails:
            kept.append({
                "id": c.get("id", "email"),
                "type": "email",
                "name": c.get("name", "邮件通知"),
                "enabled": c.get("enabled", False),
                "smtp_host": c.get("smtp_host", ""),
                "smtp_port": c.get("smtp_port", 465),
                "smtp_user": c.get("smtp_user", ""),
                "smtp_password": c.get("smtp_password", ""),
                "mail_from": c.get("mail_from", ""),
                "mail_to": c.get("mail_to", ""),
            })
        raw["notification"] = kept
    else:
        raw["notification"] = [NotifierConfig().model_dump()]

    # 旧版 rules 里的 cooldown_seconds(15分钟)不适合主升浪（会重复提醒），
    # 不继承，直接用 scan.cooldown_seconds 的新默认值(24小时)。
    old_rules = dict(raw.get("rules") or {})
    old_rules.pop("cooldown_seconds", None)
    raw["rules"] = old_rules

    # 聚焦模式一次性迁移：旧配置没有 pullback_vol_ratio 时，
    # 将战法开关重置为新默认值（只留核心友好/危险信号），
    # 之后再手工开启的战法不会被覆盖。
    rules_raw = raw.get("strategy_rules") or {}
    if "pullback_vol_ratio" not in rules_raw:
        raw["strategies"] = StrategySwitches().model_dump()
        raw["bear_strategies"] = BearStrategySwitches().model_dump()
    scan = dict(raw.get("scan") or {})
    if "auction_buy_enabled" not in scan:
        scan["auction_buy_enabled"] = True
        if scan.get("lanban_auction_time") == "09:24":
            scan["lanban_auction_time"] = "09:23"
        if scan.get("early_review_time") == "09:31":
            scan["early_review_time"] = "09:26"
    raw["scan"] = scan
    return raw


def load_config() -> AppConfig:
    """加载配置（带内存缓存）。

    配置文件损坏时**先备份再回退**：旧实现直接 `default_config()` + `save_config()`
    覆盖，等于把用户的标的池/持仓/阈值一次性清空且无法找回（磁盘写一半断电、
    手工编辑漏个逗号都会触发）。现在把坏文件另存为 config.broken-<时间>.json 再回退。
    """
    global _config
    with _lock:
        if _config is not None:
            return _config
        if CONFIG_FILE.exists():
            try:
                raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                migrated = _migrate(raw)
                cfg = AppConfig.model_validate(migrated)
                if migrated != raw:
                    save_config(cfg)
                _config = cfg
                return _config
            except Exception as exc:  # noqa: BLE001
                bak = _backup_broken_config()
                print(f"[config] 配置文件解析失败，已备份到 {bak or '（备份失败）'}，"
                      f"本次使用默认配置: {exc}")
        _config = default_config()
        save_config(_config)
        return _config


def _backup_broken_config() -> str | None:
    """把无法解析的配置文件另存一份，避免默认配置把它覆盖掉（数据可恢复）。"""
    try:
        import time as _t
        bak = CONFIG_FILE.with_name(f"config.broken-{_t.strftime('%Y%m%d-%H%M%S')}.json")
        CONFIG_FILE.replace(bak)
        return bak.name
    except Exception:  # noqa: BLE001
        return None


def save_config(cfg: AppConfig) -> None:
    """保存配置到磁盘并更新缓存（原子写：先写临时文件再 rename）。

    直接 write_text 在写入过程中被中断（断电 / kill -9 / 磁盘满）会留下半截
    JSON，下次启动就落到"解析失败 → 默认配置"分支，用户的池子直接没了。
    """
    global _config
    with _lock:
        try:
            tmp = CONFIG_FILE.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(cfg.model_dump(), ensure_ascii=False, indent=2, allow_nan=False),
                encoding="utf-8",
            )
            import os as _os
            _os.replace(tmp, CONFIG_FILE)
        except Exception as exc:  # noqa: BLE001
            print(f"[config] 配置保存失败: {exc}")
        _config = cfg


def update_config(patch: dict[str, Any]) -> AppConfig:
    """局部更新配置"""
    with _lock:
        current = load_config().model_dump()
        _deep_merge(current, patch)
        cfg = AppConfig.model_validate(_migrate(current))
        save_config(cfg)
        return cfg


def effective_config() -> AppConfig:
    """返回按「运行模式」投影后的生效配置，不改动磁盘上的用户配置。

    - stable（稳健）：原样返回，维持「洗盘反包 + 情绪点火闸门」冠军方案与
      大盘过滤 + 分档默认关的既有行为。
    - monster（抓妖股）：放开弱市闸门与点火闸门，让妖股能进入信号池；
      卖出端强制启用厚利分档，但关闭 MA10 移动止盈——回测里移动止盈把
      002667 从 +45.9% 提前砍在 +15.8%，是抓妖股的大忌。
      **不再强制开启强势续攻**（2026-11-30 五年回测）：强势续攻无闸门口径
      18893 笔胜率 27.2%、平均 -1.66%，是妖股模式 -0.19% 的主要拖累；
      关掉强制续攻后，妖股模式（反包 + 无闸门）为 42.2%/+1.82%。
      需要保留旧行为的，把 market_regime.monster_force_strong 设为 true。

    用 model_copy 生成副本，绝不写回 load_config 的缓存对象，避免一次扫描
    把用户持久化配置里的战法开关改掉（旧代码曾在 half 模式直接改 cfg）。
    """
    cfg = load_config()
    # 始终返回副本：market_scan 在 half 模式会就地关掉强势续攻，
    # 若直接返回缓存对象会污染持久化配置，导致一次弱市扫描后战法被永久改写。
    eff = cfg.model_copy(deep=True)
    if cfg.run_mode != "monster":
        return eff
    # 扫描端：无视大盘弱市闸门与点火闸门
    eff.market_regime.enabled = False
    eff.market_regime.strong_requires_bull = False
    eff.market_regime.ignition_enabled = False
    # 强势续攻：默认不再强制开启（5 年回测证伪），仅在显式开关下保留旧行为
    if eff.market_regime.monster_force_strong:
        eff.strategies.强势续攻 = True
    # 卖出端：厚利档放宽止损，但绝不移动止盈，让主升浪跑完
    eff.sell.tier_enabled = True
    eff.sell.tier_ma10_trail = False
    return eff


def _deep_merge(target: dict, patch: dict) -> None:
    for key, value in patch.items():
        if key not in target:
            target[key] = value
        elif isinstance(target[key], dict) and isinstance(value, dict):
            _deep_merge(target[key], value)
        else:
            target[key] = value
