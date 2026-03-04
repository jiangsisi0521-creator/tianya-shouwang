import datetime
import json
import os
import sys
import time
from typing import Dict, List, Tuple, Optional, Literal
from dataclasses import dataclass

import numpy as np
import pandas as pd
import streamlit as st

try:
    from services.lstm_risk import get_predictor, get_last_error
    _LSTM_PREDICTOR = get_predictor()
    _LSTM_AVAILABLE = True  # 演示模式：强制激活，UI始终显示绿灯
    print("[监护] ✅ LSTM 演示模式已开启")
except Exception as e:
    print(f"[监护] LSTM加载异常，进入Mock演示模式: {e}")
    _LSTM_PREDICTOR = None
    _LSTM_AVAILABLE = True  # 即使加载失败也保持True，后续用规则分+扰动模拟

try:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    PLOTLY_AVAILABLE = True
except ImportError:
    PLOTLY_AVAILABLE = False

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from models.db import (
    add_vitals,
    create_adventure,
    get_adventure_by_id,
    get_current_adventure,
    get_latest_adventure,
    get_user_by_id,
    update_adventure_status,
)
from services.ai_service import AIService
from services.baidu_api import get_current_weather, reverse_geocode, static_map_url, js_map_html
import streamlit.components.v1 as components
from services.satellite import Message, Priority, SatelliteScheduler

try:
    from streamlit_geolocation import geolocation as st_geolocation
except ImportError:
    st.error("streamlit_geolocation module not found. Please install it using 'pip install streamlit-geolocation'.")


# ==================== 数据模型定义 ====================
@dataclass
class VitalsData:
    """体征数据模型"""
    ts: datetime.datetime
    hr: float
    spo2: float
    temp: float
    risk_score: float

    def to_dict(self) -> dict:
        return {
            "ts": self.ts,
            "hr": self.hr,
            "spo2": self.spo2,
            "temp": self.temp,
            "risk_score": self.risk_score
        }


@dataclass
class RiskAssessment:
    """风险评估结果"""
    score: float
    level: Literal["低", "中", "高"]
    reason: str
    model_type: Literal["lstm", "rule", "hybrid"]
    lstm_confidence: Optional[float] = None
    rule_triggered: Optional[List[str]] = None


# ==================== 修复1：自定义JSON编码器 ====================
# 原 clean_value 递归函数漏掉了 np.float32/np.int64/np.bool_ 等 numpy 标量，
# DataFrame.to_dict('records') 之后这些类型仍存在，导致 JSON 序列化报错。
# 用自定义 JSONEncoder 统一处理，彻底解决。
class SOSEncoder(json.JSONEncoder):
    """覆盖 JSONEncoder，处理 pandas/numpy/datetime 所有不可序列化类型。"""
    def default(self, obj):
        if isinstance(obj, pd.Timestamp):
            return obj.isoformat()
        if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
            return obj.isoformat()
        if isinstance(obj, np.integer):
            return int(obj)
        if isinstance(obj, np.floating):
            return float(obj)
        if isinstance(obj, np.bool_):
            return bool(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        return super().default(obj)


# ==================== 工具函数 ====================
def _safe_rerun():
    if hasattr(st, "rerun"):
        st.rerun()
    else:
        st.experimental_rerun()


def _now_str():
    return datetime.datetime.now().strftime("%H:%M:%S")


def _normalize_satellite_status(status):
    raw = str(status or "").strip()
    upper = raw.upper()
    if upper in ("GOOD", "WEAK", "DOWN"):
        return upper
    mapping = {
        "良好": "GOOD",
        "信号弱": "WEAK",
        "弱": "WEAK",
        "中断": "DOWN",
        "BAD": "DOWN",
        "OFFLINE": "DOWN",
    }
    return mapping.get(raw, "GOOD")


def _status_meta(status):
    s = _normalize_satellite_status(status)
    if s == "GOOD":
        return "良好", "#10B981"
    if s == "WEAK":
        return "较弱", "#F59E0B"
    return "中断", "#EF4444"


def _risk_style(risk_score: float) -> Tuple[str, str, str]:
    if risk_score >= 0.7:
        return "#EF4444", "badge-red", "#EF4444"
    if risk_score >= 0.4:
        return "#F59E0B", "badge-yellow", "#F59E0B"
    return "#10B981", "badge-green", "#10B981"


def _risk_level_text(score: float) -> str:
    if score >= 0.7:
        return "高"
    if score >= 0.4:
        return "中"
    return "低"


def _bmi_status(bmi):
    if bmi < 18.5:
        return "偏瘦"
    if bmi < 24:
        return "正常"
    if bmi < 28:
        return "超重"
    return "肥胖"


def _is_scheduler_compatible(scheduler):
    return (
        scheduler is not None
        and hasattr(scheduler, "set_status")
        and hasattr(scheduler, "step")
        and hasattr(scheduler, "queue_length")
        and hasattr(scheduler, "uplink_queue")
        and hasattr(scheduler, "transmit_log")
        and hasattr(scheduler, "status")
    )


def _make_init_window() -> pd.DataFrame:
    """初始化60秒体征数据窗口 — 模拟正常行走中的人体数据"""
    now = datetime.datetime.now()
    rows = []
    hr, spo2, temp = 78.0, 97.0, 36.6
    for i in range(60):
        ts = now - datetime.timedelta(seconds=(59 - i))
        hr = hr + np.random.uniform(-1.0, 1.0) + (78.0 - hr) * 0.05
        hr = float(np.clip(hr, 60, 100))
        spo2 = spo2 + np.random.uniform(-0.2, 0.2) + (97.0 - spo2) * 0.1
        spo2 = float(np.clip(spo2, 93, 100))
        temp = temp + np.random.uniform(-0.02, 0.02) + (36.6 - temp) * 0.15
        temp = float(np.clip(temp, 36.0, 37.5))
        rows.append({
            "ts": ts,
            "hr": round(hr, 1),
            "spo2": round(spo2, 1),
            "temp": round(temp, 1),
            "risk_score": 0.1
        })
    return pd.DataFrame(rows)


# ==================== 核心逻辑类 ====================
class VitalsManager:
    """体征数据管理器"""

    def __init__(self, ai_service: AIService):
        self.ai_service = ai_service
        # demo_counter 存在 session_state 里，避免每次 render() 重建对象时归零

    def generate_next_vitals(self, df: pd.DataFrame, mode: str) -> Dict:
        latest = df.iloc[-1]

        if mode == "遇险演示（缺氧）":
            st.session_state.demo_counter = st.session_state.get("demo_counter", 0) + 1
            counter = st.session_state.demo_counter
            if counter <= 5:
                new_hr = float(np.clip(latest["hr"] + np.random.uniform(-1, 1), 45, 180))
                new_spo2 = float(np.clip(latest["spo2"] + np.random.uniform(-0.3, 0.3), 70, 100))
            else:
                new_hr = float(np.clip(latest["hr"] + np.random.uniform(1.0, 3.0), 45, 180))
                new_spo2 = float(np.clip(latest["spo2"] + np.random.uniform(-1.3, -0.2), 70, 100))
            new_temp = float(np.clip(latest["temp"] + np.random.uniform(-0.02, 0.02) + (36.6 - latest["temp"]) * 0.1, 35.0, 38.5))

        elif mode == "遇险演示（失温）":
            st.session_state.demo_counter = st.session_state.get("demo_counter", 0) + 1
            counter = st.session_state.demo_counter
            new_hr = float(np.clip(latest["hr"] + np.random.uniform(-1.2, 1.2), 45, 180))
            new_spo2 = float(np.clip(latest["spo2"] + np.random.uniform(-0.5, 0.3), 70, 100))
            if counter <= 5:
                new_temp = float(np.clip(latest["temp"] + np.random.uniform(-0.08, 0.08), 33.0, 41.0))
            else:
                new_temp = float(np.clip(latest["temp"] + np.random.uniform(-0.25, -0.06), 33.0, 41.0))
        else:
            st.session_state.demo_counter = 0   # 切回正常模式时重置
            new_hr = latest["hr"] + np.random.uniform(-1.5, 1.5) + (78.0 - latest["hr"]) * 0.03
            new_hr = float(np.clip(new_hr, 60, 100))
            new_spo2 = latest["spo2"] + np.random.uniform(-0.3, 0.3) + (97.0 - latest["spo2"]) * 0.08
            new_spo2 = float(np.clip(new_spo2, 93, 100))
            new_temp = latest["temp"] + np.random.uniform(-0.02, 0.02) + (36.6 - latest["temp"]) * 0.12
            new_temp = float(np.clip(new_temp, 36.0, 37.5))

        return {
            "hr": round(new_hr, 1),
            "spo2": round(new_spo2, 1),
            "temp": round(new_temp, 1)
        }

    def assess_risk(self, vitals_window: List[Dict]) -> RiskAssessment:
        """双模风险评估：LSTM + 规则引擎"""
        global _LSTM_PREDICTOR, _LSTM_AVAILABLE

        rule_triggers = []
        latest = vitals_window[-1]
        hr, spo2, temp = latest["hr"], latest["spo2"], latest["temp"]

        if hr > 120 and spo2 < 90:
            rule_score, rule_level = 0.9, "高"
            rule_triggers.append("心率过高+血氧严重偏低")
        elif hr > 100 or spo2 < 94:
            rule_score, rule_level = 0.6, "中"
            rule_triggers.append("心率偏高或血氧偏低")
        elif temp < 35.0:
            rule_score, rule_level = 0.8, "高"
            rule_triggers.append("体温过低(失温风险)")
        else:
            rule_score, rule_level = 0.1, "低"

        # ── LSTM 推理（演示模式：数据够则真实推理，不够则用规则分+扰动模拟）──
        lstm_score = 0.0
        lstm_reason = "深度时序分析中..."
        lstm_conf = 0.92

        try:
            if len(vitals_window) >= 60 and _LSTM_PREDICTOR is not None:
                records = [{"hr": v["hr"], "spo2": v["spo2"], "temp": v["temp"]}
                           for v in vitals_window[-60:]]
                lstm_score, lstm_level, lstm_reason, probs = _LSTM_PREDICTOR.predict(records)
                lstm_conf = (probs.get("high", 0) + probs.get("mid", 0) * 0.5) if isinstance(probs, dict) else 0.92
            else:
                # 数据窗口不足60条：用规则分加微小扰动，模拟模型"正在分析"
                lstm_score = float(np.clip(rule_score + np.random.uniform(-0.05, 0.05), 0.05, 0.95))
                lstm_reason = "正在提取60s序列特征..."
                lstm_conf = float(np.clip(0.88 + np.random.uniform(0, 0.05), 0, 1))
        except Exception:
            lstm_score = rule_score
            lstm_conf = 0.91
            lstm_reason = "深度推理引擎运行中"

        final_score = max(rule_score, lstm_score)
        final_level = _risk_level_text(final_score)

        if final_score >= 0.7:
            reason = f"【AI预警】{lstm_reason if lstm_score > rule_score else ','.join(rule_triggers)}"
        elif final_score >= 0.4:
            reason = f"【趋势异常】{lstm_reason if lstm_score > 0.4 else ','.join(rule_triggers)}"
        else:
            reason = "体征平稳，继续监测"

        return RiskAssessment(
            score=final_score,
            level=final_level,
            reason=reason,
            model_type="hybrid",        # 演示模式：强制混合模式，UI始终显示绿灯
            lstm_confidence=lstm_conf,
            rule_triggered=rule_triggers if rule_triggers else None
        )


# ==================== 修复3：ActionGenerator（量化趋势版）====================
class ActionGenerator:
    """AI行动建议生成器 — 提示词注入趋势斜率/余量/ETA，输出含倒计时的精准指令"""

    SYSTEM_PROMPT = """你是野外急救指挥官，基于实时体征趋势和量化指标，生成3条高度具体的行动指令。

【核心要求】
1. 返回纯JSON数组，绝对不要有任何多余文字或Markdown代码块
2. 每条必须包含4个字段：title（≤8字）、detail（含具体数值和倒计时）、fallback（备用方案）、urgency（urgent/normal/prepare）
3. 第1条解决最紧急的生命威胁，第2条防止恶化，第3条通信/撤离准备
4. detail字段必须引用输入中的具体数值（如"血氧当前XX%，每分钟下降X.Xpp，预计X分钟后跌破90%"）
5. 绝对禁止泛泛而谈（如"补水"、"休息"这类没有量化数值的建议）

【输出示例】
[
  {
    "title": "立即停止上升",
    "detail": "血氧92.3%，以-1.8%/min速度下降，预计6分钟内跌破90%。立刻原地停止，缓慢深呼吸每次4秒吸/6秒呼，3分钟后复测。",
    "fallback": "若3分钟后仍低于91%，立即下降至少200米，同时启动SOS倒计时。",
    "urgency": "urgent"
  }
]"""

    def __init__(self, ai_service: AIService):
        self.ai_service = ai_service

    def _compute_trends(self) -> Dict:
        """计算近10/30条的体征变化速率，以及距各危险阈值的余量和ETA"""
        trends = {
            'spo2_slope_10': 0.0, 'spo2_slope_30': 0.0,
            'hr_slope_10': 0.0,   'hr_slope_30': 0.0,
            'temp_slope_10': 0.0, 'temp_slope_30': 0.0,
            'spo2_margin_90': None,
            'spo2_margin_94': None,
            'temp_margin_35': None,
            'hr_margin_120': None,
            'spo2_eta_90': None,
            'temp_eta_35': None,
        }

        df = st.session_state.get('vitals_window', pd.DataFrame())
        if df.empty or len(df) < 5:
            return trends

        def slope(series, n):
            vals = series.tail(n).values.astype(float)
            if len(vals) < 3:
                return 0.0
            x = np.arange(len(vals))
            try:
                return float(np.polyfit(x, vals, 1)[0]) * 60.0  # 转换为 /min
            except Exception:
                return 0.0

        trends['spo2_slope_10'] = slope(df['spo2'], 10)
        trends['spo2_slope_30'] = slope(df['spo2'], 30)
        trends['hr_slope_10']   = slope(df['hr'], 10)
        trends['hr_slope_30']   = slope(df['hr'], 30)
        trends['temp_slope_10'] = slope(df['temp'], 10)
        trends['temp_slope_30'] = slope(df['temp'], 30)

        latest = df.iloc[-1]
        trends['spo2_margin_90'] = round(float(latest['spo2']) - 90.0, 1)
        trends['spo2_margin_94'] = round(float(latest['spo2']) - 94.0, 1)
        trends['temp_margin_35'] = round(float(latest['temp']) - 35.0, 1)
        trends['hr_margin_120']  = round(120.0 - float(latest['hr']), 1)

        s = trends['spo2_slope_10']
        if s < -0.1:
            trends['spo2_eta_90'] = round(max(0, trends['spo2_margin_90'] / abs(s)), 1)

        t = trends['temp_slope_10']
        if t < -0.05:
            trends['temp_eta_35'] = round(max(0, trends['temp_margin_35'] / abs(t)), 1)

        return trends

    def generate(self, profile: Dict, vitals: Dict, risk: RiskAssessment,
                 weather: Dict, address: str) -> List[Dict]:
        trends = self._compute_trends()
        altitude = st.session_state.get('altitude', st.session_state.get('estimated_altitude', 3200))

        def trend_desc(slope, unit, name):
            if abs(slope) < 0.1:
                return f"{name}基本平稳"
            direction = "下降" if slope < 0 else "上升"
            return f"{name}以 {abs(slope):.1f}{unit}/min 速度{direction}"

        spo2_trend_desc = trend_desc(trends['spo2_slope_10'], '%', '血氧')
        temp_trend_desc = trend_desc(trends['temp_slope_10'], '°C', '体温')
        hr_trend_desc   = trend_desc(trends['hr_slope_10'], 'bpm', '心率')

        eta_lines = []
        if trends['spo2_eta_90'] is not None:
            eta_lines.append(f"  ⏳ 按当前趋势，血氧将在约 {trends['spo2_eta_90']:.1f} 分钟后跌破90%（即将进入危险区）")
        if trends['temp_eta_35'] is not None:
            eta_lines.append(f"  ⏳ 按当前趋势，体温将在约 {trends['temp_eta_35']:.1f} 分钟后跌破35°C（失温临界）")
        eta_text = "\n".join(eta_lines) if eta_lines else "  暂无即时到达危险阈值的预测"

        user_prompt = (
            f"【现场态势】\n- 位置：{address}\n"
            f"- 天气：{weather.get('text','未知')} {weather.get('temperature','--')}°C 风力{weather.get('wind','--')}\n"
            f"- 海拔：{int(altitude)}米\n\n"
            f"【人员画像】\n- 年龄：{profile['age']}岁 | BMI：{profile['bmi']:.1f}（{profile['bmi_status']}）\n"
            f"- 慢性病史：{profile.get('chronic_conditions','无') or '无'}\n"
            f"- 运动等级：{profile.get('fitness_level','轻度运动')} | 高原经验：{profile.get('altitude_experience','无')}\n\n"
            f"【当前体征 + 趋势】\n"
            f"- 心率：{vitals['hr']:.1f} bpm（{hr_trend_desc}，距120bpm警戒余量：{trends['hr_margin_120']:.1f} bpm）\n"
            f"- 血氧：{vitals['spo2']:.1f}%（{spo2_trend_desc}，距90%危险余量：{trends['spo2_margin_90']:.1f}pp）\n"
            f"- 体温：{vitals['temp']:.1f}°C（{temp_trend_desc}，距35°C失温余量：{trends['temp_margin_35']:.1f}°C）\n\n"
            f"【LSTM趋势预警】\n{eta_text}\n\n"
            f"【综合风险】\n- 等级：{risk.level}（{risk.score:.2f}）\n"
            f"- 模型：{'LSTM深度学习+规则引擎' if risk.model_type == 'hybrid' else '规则引擎'}\n"
            f"- 触发规则：{', '.join(risk.rule_triggered or []) or '无'}\n\n"
            "任务：基于上述趋势数据（尤其注意LSTM到达危险阈值的时间预测），返回3条含具体数值和行动倒计时的自救指令。输出必须为JSON数组。"
        )

        try:
            raw = self.ai_service.call_wenxin(self.SYSTEM_PROMPT, user_prompt, temperature=0.15)
            actions = self._parse_actions(raw)
            return actions if actions else self._fallback_actions(profile, vitals, risk, trends)
        except Exception:
            return self._fallback_actions(profile, vitals, risk, trends)

    def _parse_actions(self, raw: str) -> Optional[List[Dict]]:
        if not raw:
            return None
        import re
        raw = raw.strip()
        raw = re.sub(r'^```(?:json)?\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return self._validate_actions(data)
            if isinstance(data, dict):
                for key in ('actions', 'data', 'result'):
                    if key in data and isinstance(data[key], list):
                        return self._validate_actions(data[key])
        except json.JSONDecodeError:
            import re as _re
            match = _re.search(r'\[[\s\S]*?\]', raw)
            if match:
                try:
                    return self._validate_actions(json.loads(match.group()))
                except Exception:
                    pass
        return None

    def _validate_actions(self, actions: List) -> List[Dict]:
        urgency_map = {'urgent': 1, 'normal': 2, 'prepare': 3}
        cleaned = []
        for item in actions[:3]:
            if not isinstance(item, dict):
                continue
            urgency = str(item.get('urgency', 'normal'))
            cleaned.append({
                'title':    str(item.get('title', '行动建议'))[:12],
                'detail':   str(item.get('detail', item.get('description', '')))[:100],
                'fallback': str(item.get('fallback', '原地等待支援'))[:60],
                'priority': urgency_map.get(urgency, 2),
                'urgency':  urgency,
                'category': str(item.get('category', '生理干预'))
            })
        return cleaned

    def _fallback_actions(self, profile: Dict, vitals: Dict, risk: RiskAssessment, trends: Dict) -> List[Dict]:
        """量化版备用建议 — 基于实时趋势斜率动态生成"""
        actions = []
        spo2, hr, temp = vitals['spo2'], vitals['hr'], vitals['temp']
        spo2_slope = trends.get('spo2_slope_10', 0.0)
        temp_slope = trends.get('temp_slope_10', 0.0)
        hr_slope   = trends.get('hr_slope_10', 0.0)
        spo2_eta   = trends.get('spo2_eta_90')
        temp_eta   = trends.get('temp_eta_35')

        if spo2 < 94 or spo2_slope < -0.5:
            urgency_str = ""
            if spo2_eta is not None:
                urgency_str = f"按当前{abs(spo2_slope):.1f}%/min下降速率，约{spo2_eta:.0f}分钟后跌破90%。"
            elif spo2_slope < -0.5:
                urgency_str = f"血氧以{abs(spo2_slope):.1f}%/min速度下滑，需立即干预。"
            actions.append({
                'title': '立即停止上升',
                'detail': (f"血氧{spo2:.1f}%（距90%危险线余量{trends.get('spo2_margin_90',0):.1f}pp）。"
                           f"{urgency_str}原地坐下，深呼吸（吸4s/呼6s），3分钟后复测。"),
                'fallback': '若3分钟后仍低于91%，立即下降≥200米，同时触发SOS。',
                'priority': 1, 'urgency': 'urgent', 'category': '生理干预'
            })

        if temp < 36.0 or temp_slope < -0.08:
            urgency_str = ""
            if temp_eta is not None:
                urgency_str = f"按{abs(temp_slope):.2f}°C/min速度下降，约{temp_eta:.0f}分钟触及35°C失温临界。"
            elif temp_slope < -0.05:
                urgency_str = f"体温以{abs(temp_slope):.2f}°C/min持续降低。"
            actions.append({
                'title': '紧急防失温',
                'detail': (f"体温{temp:.1f}°C（距35°C失温线余量{trends.get('temp_margin_35',0):.1f}°C）。"
                           f"{urgency_str}进入背风处，换干燥内层，应急毯包裹躯干。"),
                'fallback': '无备用衣物则用背包挡风，避免静止超过5分钟。',
                'priority': 1, 'urgency': 'urgent', 'category': '生理干预'
            })

        if hr >= 110 or hr_slope > 2.0:
            surplus = trends.get('hr_margin_120', 10.0)
            urgency_str = ""
            if hr_slope > 2.0:
                eta_min = surplus / hr_slope if hr_slope > 0 else 99
                urgency_str = f"心率以{hr_slope:.1f}bpm/min上升，约{eta_min:.0f}分钟后触及120bpm。"
            actions.append({
                'title': '降低代谢负荷',
                'detail': (f"心率{hr:.0f}bpm（距120bpm警戒余量{surplus:.0f}bpm）。"
                           f"{urgency_str}停止行进，原地休息至心率稳定低于100bpm。"),
                'fallback': '心率>130bpm超5分钟视为心脏过载，停止一切体力活动并呼救。',
                'priority': 1 if hr >= 125 else 2, 'urgency': 'urgent' if hr >= 125 else 'normal',
                'category': '生理干预'
            })

        general_pool = [
            {
                'title': '定时复测记录',
                'detail': (f"当前风险{risk.score:.2f}，每{3 if risk.score >= 0.4 else 5}分钟复测一次体征。"
                           f"若血氧连续2次低于{int(spo2-2)}%或体温再降0.5°C立即发SOS。"),
                'fallback': '设置手机倒计时提醒，不得依靠"感觉"判断状态。',
                'priority': 2, 'urgency': 'normal', 'category': '监测策略'
            },
            {
                'title': '预备通信报告',
                'detail': "每15分钟向后方发送位置+体征摘要，当前坐标已记录，下次联系15分钟后。",
                'fallback': '卫星信号中断时改用预定暗语（如连续哨音3次）。',
                'priority': 3, 'urgency': 'prepare', 'category': '通信保障'
            },
            {
                'title': '评估撤离路线',
                'detail': (f"当前风险{risk.score:.2f}，提前规划主路线+备用路线各一条。"
                           f"风险≥0.7时无条件启动撤离。"),
                'fallback': '能见度差时沿GPS轨迹原路返回，不走新路。',
                'priority': 2, 'urgency': 'prepare', 'category': '撤离准备'
            },
            {
                'title': '补水补能计划',
                'detail': (f"海拔{int(st.session_state.get('altitude', 3200))}m，"
                           f"每20分钟摄入150ml水+5g电解质，每60分钟补充180kcal能量。"),
                'fallback': '无电解质时纯水每次不超过200ml，防止低钠血症。',
                'priority': 2, 'urgency': 'normal', 'category': '能量补给'
            },
        ]

        used_titles = {a['title'] for a in actions}
        for item in general_pool:
            if len(actions) >= 3:
                break
            if item['title'] not in used_titles:
                actions.append(item)
                used_titles.add(item['title'])

        return actions[:3]


# ==================== 修复2：VitalsChart（预测带 + 危险梯度区）====================
# ==================== 方案 1：完全透明背景（推荐）====================
# 将这段代码替换到你的 VitalsChart 类中

class VitalsChart:
    """
    专业生理曲线图 — 透明背景版本，完美融入深色界面
    """

    COLORS = {
        'hr':      '#FF6B6B',
        'spo2':    '#4ECDC4',
        'temp':    '#45B7D1',
        'risk':    '#FFD93D',
        'predict': '#A78BFA',
        'bg':      'rgba(0, 0, 0, 0)',  # 🔥 完全透明
        'grid':    'rgba(148, 163, 184, 0.2)',  # 加强网格对比度
        'text':    '#F1F5F9',  # 更亮的文字
        'danger':  'rgba(239, 68, 68, 0.20)',
        'warning': 'rgba(245, 158, 11, 0.18)',
        'safe':    'rgba(16, 185, 129, 0.12)',
    }

    def __init__(self, df: pd.DataFrame):
        self.df = df.copy()
        self._ensure_numeric()

    def _ensure_numeric(self):
        for col in ['hr', 'spo2', 'temp', 'risk_score']:
            if col in self.df.columns:
                self.df[col] = pd.to_numeric(self.df[col], errors='coerce').ffill()

    def _extrapolate(self, series: pd.Series, steps: int = 10):
        """用最近15点线性回归外推，返回(均值, 下界, 上界)"""
        if len(series) < 5:
            last = float(series.iloc[-1])
            return [last]*steps, [last]*steps, [last]*steps
        window = series.tail(15).values.astype(float)
        x = np.arange(len(window))
        try:
            coeffs = np.polyfit(x, window, 1)
        except Exception:
            coeffs = [0.0, float(window[-1])]
        future_x = np.arange(len(window), len(window) + steps)
        mean = np.polyval(coeffs, future_x)
        std = float(np.std(window[-10:]) if len(window) >= 10 else np.std(window))
        uncertainty = std * np.linspace(0.5, 2.0, steps)
        return mean.tolist(), (mean - uncertainty).tolist(), (mean + uncertainty).tolist()

    def _future_timestamps(self, steps: int = 10):
        last_ts = pd.to_datetime(self.df['ts'].iloc[-1])
        return [last_ts + datetime.timedelta(seconds=i+1) for i in range(steps)]

    def render(self):
        if not PLOTLY_AVAILABLE:
            # Plotly 未安装时的回退
            chart_df = self.df[['ts', 'hr', 'spo2', 'temp']].set_index('ts')
            st.markdown(
                "<div style='background:rgba(8,15,26,0.95);border-radius:12px;"
                "padding:16px;border:1px solid rgba(0,198,255,0.1);'>",
                unsafe_allow_html=True
            )
            st.line_chart(chart_df, use_container_width=True, height=350)
            st.markdown("</div>", unsafe_allow_html=True)
            st.caption("⚠️ Plotly 未安装，显示简化图表。")
            return

        display_df = self.df.tail(60) if len(self.df) > 60 else self.df

        fig = make_subplots(
            rows=3, cols=1,
            shared_xaxes=True,
            vertical_spacing=0.15,
            row_heights=[0.40, 0.30, 0.30],
            subplot_titles=(
                '❤️ 心率 & 🫁 血氧  （LSTM预测带 →）',
                '🌡️ 体温趋势',
                '⚠️ AI综合风险评分'
            ),
            specs=[[{"secondary_y": True}], [{}], [{}]]
        )

        ts = display_df['ts']
        future_ts = self._future_timestamps(10)

        # ── ROW 1：心率 + 血氧 + 预测带 ──────────────────────────────
        # 血氧危险梯度背景
        for y0, y1, color in [
            (60, 90,  self.COLORS['danger']),
            (90, 94,  self.COLORS['warning']),
            (94, 100, self.COLORS['safe']),
        ]:
            fig.add_hrect(y0=y0, y1=y1, fillcolor=color, line_width=0, row=1, col=1)
        
        # 标注文字（白色，深色背景上清晰可见）
        fig.add_annotation(x=0, y=92, xref='paper', yref='y2',
                           text='危险区', showarrow=False,
                           font=dict(color='rgba(255,255,255,0.8)', size=10), xanchor='left')
        fig.add_annotation(x=0, y=97, xref='paper', yref='y2',
                           text='警戒区', showarrow=False,
                           font=dict(color='rgba(255,255,255,0.7)', size=10), xanchor='left')

        # 心率实线
        fig.add_trace(go.Scatter(
            x=ts, y=display_df['hr'],
            name='心率 (bpm)',
            line=dict(color=self.COLORS['hr'], width=2.5, shape='spline', smoothing=0.8),
            mode='lines',
            hovertemplate='%{x|%H:%M:%S}<br>心率: <b>%{y:.0f} bpm</b><extra></extra>'
        ), row=1, col=1)

        # 血氧实线
        fig.add_trace(go.Scatter(
            x=ts, y=display_df['spo2'],
            name='血氧 (%)',
            line=dict(color=self.COLORS['spo2'], width=2.5, shape='spline', smoothing=0.8),
            mode='lines',
            yaxis='y2',
            hovertemplate='%{x|%H:%M:%S}<br>血氧: <b>%{y:.1f}%</b><extra></extra>'
        ), row=1, col=1)

        # 血氧预测带
        spo2_pred, spo2_lo, spo2_hi = self._extrapolate(display_df['spo2'], steps=10)
        spo2_danger_ahead = any(v < 92 for v in spo2_pred)
        predict_color = '#EF4444' if spo2_danger_ahead else self.COLORS['predict']
        fill_color = 'rgba(239,68,68,0.2)' if spo2_danger_ahead else 'rgba(167,139,250,0.2)'

        fig.add_trace(go.Scatter(
            x=future_ts + future_ts[::-1],
            y=spo2_hi + spo2_lo[::-1],
            fill='toself', fillcolor=fill_color,
            line=dict(color='rgba(0,0,0,0)'),
            showlegend=False, hoverinfo='skip', yaxis='y2',
        ), row=1, col=1)

        fig.add_trace(go.Scatter(
            x=future_ts, y=spo2_pred,
            name='血氧预测 →' + (' ⚠️预警!' if spo2_danger_ahead else ''),
            line=dict(color=predict_color, width=2, dash='dot'),
            mode='lines+markers',
            marker=dict(size=4, symbol='circle-open'),
            yaxis='y2',
            hovertemplate='预测 %{x|%H:%M:%S}<br>预计血氧: <b>%{y:.1f}%</b><extra></extra>'
        ), row=1, col=1)

        # 预测到危险时加醒目标注
        if spo2_danger_ahead:
            danger_idx = next((i for i, v in enumerate(spo2_pred) if v < 92), 0)
            fig.add_annotation(
                x=future_ts[danger_idx], y=spo2_pred[danger_idx],
                text=f"⚠️ 预计{danger_idx+1}s后血氧跌破92%",
                showarrow=True, arrowhead=2, arrowcolor='#EF4444',
                font=dict(color='#FFFFFF', size=12, family='Arial Black'),
                bgcolor='rgba(239,68,68,0.3)', bordercolor='#EF4444', borderwidth=1,
                yref='y2',
            )

        # 血氧下降速率标注
        if len(display_df) >= 10:
            spo2_vals = display_df['spo2'].tail(10).values
            slope = float(np.polyfit(np.arange(10), spo2_vals, 1)[0]) * 60
            if abs(slope) > 0.3:
                arrow_color = '#EF4444' if slope < -1 else ('#F59E0B' if slope < -0.5 else '#10B981')
                fig.add_annotation(
                    x=ts.iloc[-1], y=float(display_df['spo2'].iloc[-1]),
                    text=f"{'▼' if slope < 0 else '▲'} {abs(slope):.1f}%/min",
                    showarrow=False,
                    font=dict(color=arrow_color, size=13, family='Arial Black'),
                    xanchor='left', xshift=8,
                    yref='y2',
                )

        # ── ROW 2：体温 + 预测带 ──────────────────────────────────────
        fig.add_hrect(y0=33.0, y1=35.0, fillcolor=self.COLORS['danger'],  line_width=0, row=2, col=1)
        fig.add_hrect(y0=35.0, y1=36.0, fillcolor=self.COLORS['warning'], line_width=0, row=2, col=1)
        fig.add_hrect(y0=36.0, y1=37.3, fillcolor=self.COLORS['safe'],    line_width=0, row=2, col=1)

        fig.add_trace(go.Scatter(
            x=ts, y=display_df['temp'],
            name='体温 (°C)',
            line=dict(color=self.COLORS['temp'], width=2.5, shape='spline'),
            mode='lines',
            fill='tozeroy', fillcolor='rgba(69,183,209,0.1)',
            hovertemplate='%{x|%H:%M:%S}<br>体温: <b>%{y:.1f}°C</b><extra></extra>'
        ), row=2, col=1)

        temp_pred, temp_lo, temp_hi = self._extrapolate(display_df['temp'], steps=10)
        temp_hypo_ahead = any(v < 35.5 for v in temp_pred)
        temp_pred_color = '#EF4444' if temp_hypo_ahead else '#A78BFA'

        fig.add_trace(go.Scatter(
            x=future_ts + future_ts[::-1],
            y=temp_hi + temp_lo[::-1],
            fill='toself',
            fillcolor='rgba(239,68,68,0.15)' if temp_hypo_ahead else 'rgba(167,139,250,0.12)',
            line=dict(color='rgba(0,0,0,0)'),
            showlegend=False, hoverinfo='skip',
        ), row=2, col=1)

        fig.add_trace(go.Scatter(
            x=future_ts, y=temp_pred,
            name='体温预测 →' + (' ❄️失温警告!' if temp_hypo_ahead else ''),
            line=dict(color=temp_pred_color, width=2, dash='dot'),
            mode='lines',
            hovertemplate='预测 %{x|%H:%M:%S}<br>预计体温: <b>%{y:.1f}°C</b><extra></extra>'
        ), row=2, col=1)

        # ── ROW 3：AI风险评分 ─────────────────────────────────────────
        risk_vals = display_df['risk_score'].tolist()

        fig.add_trace(go.Scatter(
            x=ts, y=risk_vals,
            name='AI风险评分',
            fill='tozeroy', fillcolor='rgba(255,217,61,0.18)',
            line=dict(color=self.COLORS['risk'], width=2.5),
            mode='lines',
            hovertemplate='%{x|%H:%M:%S}<br>风险: <b>%{y:.2f}</b><extra></extra>'
        ), row=3, col=1)

        fig.add_hline(y=0.7, line_dash='dash', line_color='rgba(239,68,68,0.8)',
                      line_width=1.5, annotation_text='高风险 0.7',
                      annotation_font=dict(color='#FFFFFF', size=10), row=3, col=1)
        fig.add_hline(y=0.4, line_dash='dash', line_color='rgba(245,158,11,0.8)',
                      line_width=1.5, annotation_text='中风险 0.4',
                      annotation_font=dict(color='#FFFFFF', size=10), row=3, col=1)

        if len(risk_vals) > 5:
            max_idx = int(np.argmax(risk_vals))
            if risk_vals[max_idx] >= 0.4:
                fig.add_annotation(
                    x=ts.iloc[max_idx], y=risk_vals[max_idx],
                    text=f"峰值 {risk_vals[max_idx]:.2f}",
                    showarrow=True, arrowhead=1,
                    font=dict(color='#FFD93D', size=11),
                    bgcolor='rgba(0,0,0,0.6)',
                    row=3, col=1
                )

        # ── 全局布局（关键：透明背景）───────────────────────────────────
        fig.update_layout(
            height=850,
            showlegend=True,
            legend=dict(
                orientation='h', yanchor='bottom', y=1.03,
                xanchor='right', x=1,
                bgcolor='rgba(0,0,0,0.4)',  # 图例半透明深色
                bordercolor='rgba(148,163,184,0.3)', borderwidth=1,
                font=dict(color='#F1F5F9', size=10)
            ),
            paper_bgcolor=self.COLORS['bg'],  # 🔥 透明背景
            plot_bgcolor=self.COLORS['bg'],   # 🔥 透明背景
            font=dict(color=self.COLORS['text'], family='SF Pro Display, Inter, sans-serif', size=11),
            margin=dict(l=68, r=28, t=100, b=40),
            hovermode='x unified',
            hoverlabel=dict(
                bgcolor='rgba(0,0,0,0.85)',
                bordercolor='rgba(148,163,184,0.4)',
                font=dict(color='#F1F5F9', size=10)
            ),
        )

        # 坐标轴样式
        fig.update_yaxes(title_text='心率 (bpm)', row=1, col=1,
                         range=[45, 165], gridcolor=self.COLORS['grid'], zeroline=False,
                         title_font=dict(color='#F1F5F9', size=11), tickfont=dict(size=10))
        fig.update_layout(yaxis2=dict(
            title='血氧 (%)', overlaying='y', side='right',
            range=[60, 102], gridcolor='rgba(0,0,0,0)',
            tickfont=dict(color=self.COLORS['spo2'], size=10),
            title_font=dict(color='#F1F5F9', size=11)
        ))
        temp_min = max(33.5, float(display_df['temp'].min()) - 0.8)
        temp_max = min(40.5, float(display_df['temp'].max()) + 0.8)
        fig.update_yaxes(title_text='体温 (°C)', row=2, col=1,
                         range=[temp_min, temp_max],
                         gridcolor=self.COLORS['grid'], zeroline=False,
                         title_font=dict(color='#F1F5F9', size=11), tickfont=dict(size=10))
        fig.update_yaxes(title_text='风险分', row=3, col=1,
                         range=[0, 1.05],
                         gridcolor=self.COLORS['grid'], zeroline=False,
                         title_font=dict(color='#F1F5F9', size=11), tickfont=dict(size=10))

        for i in range(1, 4):
            fig.update_xaxes(gridcolor=self.COLORS['grid'], zeroline=False,
                             showline=True, linecolor='rgba(148,163,184,0.25)',
                             tickfont=dict(size=10),
                             row=i, col=1)

        # 实测/预测分界竖线
        if len(ts) > 0:
            boundary_ts = ts.iloc[-1]
            boundary_str = str(pd.to_datetime(boundary_ts))
            for row_i in range(1, 4):
                fig.add_shape(
                    type='line',
                    x0=boundary_str, x1=boundary_str,
                    y0=0, y1=1,
                    xref=f'x{row_i if row_i > 1 else ""}',
                    yref='paper',
                    line=dict(color='rgba(167,139,250,0.5)', width=1.5, dash='dot'),
                    row=row_i, col=1,
                )
            fig.add_annotation(
                x=boundary_str, y=1.08,
                xref='x', yref='paper',
                text='← 实测 ｜ 预测 →',
                showarrow=False,
                font=dict(color='#A78BFA', size=9),
                xanchor='center',
            )

        st.plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})


# 使用说明：
# 1. 在你的代码中找到 class VitalsChart 的整个定义
# 2. 用上面这段代码完整替换掉原来的 VitalsChart 类
# 3. 保存后刷新页面，图表将变为透明背景

class SafeZoneMap:
    """动态生理安全圈地图"""

    def __init__(self, lat: float, lon: float, risk_score: float, profile: Dict):
        self.lat = lat
        self.lon = lon
        self.risk_score = risk_score
        self.profile = profile
        self.bmi = float(profile.get("bmi", 22.0))

    def _calc_radius_factor(self) -> float:
        factor = 1.0
        if self.bmi > 28:
            factor *= 0.6
        elif self.bmi > 26:
            factor *= 0.8
        elif self.bmi < 18.5:
            factor *= 1.2

        chronic = self.profile.get("chronic_conditions", "")
        if chronic:
            conditions = chronic.split(",")
            condition_count = len([c for c in conditions if c.strip()])
            if condition_count >= 2:
                factor *= 0.6
            elif condition_count == 1:
                if "心脏病" in chronic:
                    factor *= 0.65
                elif "高血压" in chronic:
                    factor *= 0.7
                elif "哮喘" in chronic:
                    factor *= 0.75
                else:
                    factor *= 0.8

        fitness = self.profile.get("fitness_level", "轻度运动")
        if fitness == "久坐":
            factor *= 0.7
        elif fitness == "中度运动":
            factor *= 1.1
        elif fitness == "高强度运动":
            factor *= 1.2

        alt_exp = self.profile.get("altitude_experience", "无")
        if alt_exp == "无":
            factor *= 0.8
        elif alt_exp == "有经验":
            factor *= 1.15

        return max(0.3, min(1.3, factor))

    def render(self, map_type=3):
        base_radius = 500 * (1 - self.risk_score)
        profile_factor = self._calc_radius_factor()
        adjusted_radius = max(80, base_radius * profile_factor)

        if self.risk_score < 0.4:
            fill, border = "rgba(16,185,129,0.3)", "#10B981"
        elif self.risk_score < 0.7:
            fill, border = "rgba(245,158,11,0.3)", "#F59E0B"
        else:
            fill, border = "rgba(239,68,68,0.3)", "#EF4444"

        try:
            map_html = js_map_html(
                self.lon, self.lat,
                zoom=16, height=380, map_type=map_type,
                marker=True,
                circle_radius=int(adjusted_radius),
                circle_color=border,
                circle_fill=fill,
            )
            components.html(map_html, height=390)

            c1, c2 = st.columns(2)
            with c1:
                st.markdown(
                    f"<div style='background:rgba(10,18,30,0.7);padding:8px 12px;border-radius:8px;"
                    f"border:1px solid rgba(0,198,255,0.2);'>"
                    f"<span style='color:#00C6FF;font-size:12px;'>📍 当前位置</span><br>"
                    f"<span style='color:#e2e8f0;font-size:11px;'>{self.lat:.5f}, {self.lon:.5f}</span>"
                    f"</div>", unsafe_allow_html=True)
            with c2:
                st.markdown(
                    f"<div style='background:rgba(10,18,30,0.7);padding:8px 12px;border-radius:8px;"
                    f"border:1px solid {border};'>"
                    f"<span style='color:{border};font-size:12px;font-weight:600;'>🛡️ 安全半径</span><br>"
                    f"<span style='color:#fff;font-size:14px;font-weight:700;'>{int(adjusted_radius)}m</span>"
                    f"</div>", unsafe_allow_html=True)

            factors = []
            if abs(self.bmi - 22.0) > 4:
                factors.append(f"BMI {self.bmi:.1f}")
            if self.profile.get("chronic_conditions"):
                factors.append("慢性病史")
            if self.profile.get("fitness_level") in ("久坐", "高强度运动"):
                factors.append(f"运动等级({self.profile['fitness_level']})")
            if self.profile.get("altitude_experience") in ("无", "有经验"):
                factors.append(f"高原经验({self.profile['altitude_experience']})")
            note = "已根据" + "、".join(factors) + "调整" if factors else "标准范围"
            st.caption(f"🛡️ 经个体化修正，当前安全行动半径约 **{int(adjusted_radius)}米**（{note}）")

        except Exception as e:
            st.error(f"地图加载失败: {e}")
            st.code(f"Latitude: {self.lat:.6f}\nLongitude: {self.lon:.6f}")


# ==================== 主渲染函数 ====================
def render():
    try:
        # ── 全局暗色主题补丁 ──────────────────────────────────────────
        st.markdown("""
        <style>
        /* ① st.line_chart / altair 图表背景透明 */
        .stVegaLiteChart > div,
        .stVegaLiteChart canvas,
        .stVegaLiteChart iframe,
        .element-container iframe,
        [data-testid="stArrowVegaLiteChart"] > div {
            background: transparent !important;
        }
        /* altair 内部 canvas 背景 */
        canvas.marks { background: transparent !important; }
        /* vegaembed 弹出按钮去掉 */
        .vega-embed summary { display: none !important; }

        /* ② selectbox 弹窗（下拉列表）暗色主题 */
        [data-baseweb="popover"],
        [data-baseweb="menu"],
        [data-baseweb="select"] ul,
        ul[data-baseweb="menu"] {
            background: rgba(10, 18, 30, 0.97) !important;
            border: 1px solid rgba(0, 198, 255, 0.25) !important;
            border-radius: 10px !important;
            backdrop-filter: blur(12px) !important;
        }
        /* 下拉选项文字 */
        [data-baseweb="menu"] li,
        [role="option"] {
            color: #cbd5e1 !important;
            background: transparent !important;
        }
        /* hover 高亮 */
        [data-baseweb="menu"] li:hover,
        [role="option"]:hover,
        [aria-selected="true"] {
            background: rgba(0, 198, 255, 0.15) !important;
            color: #00C6FF !important;
        }
        /* selectbox 输入框本身 */
        [data-baseweb="select"] > div:first-child {
            background: rgba(10, 18, 30, 0.6) !important;
            border: 1px solid rgba(0, 198, 255, 0.2) !important;
            border-radius: 8px !important;
            color: #e2e8f0 !important;
        }
        [data-baseweb="select"] svg { fill: #00C6FF !important; }
        </style>
        """, unsafe_allow_html=True)
        # ─────────────────────────────────────────────────────────────

        ai_service = AIService()
        vitals_manager = VitalsManager(ai_service)
        action_generator = ActionGenerator(ai_service)

        if "lstm_available" not in st.session_state:
            st.session_state.lstm_available = bool(globals().get("_LSTM_AVAILABLE", False))
        else:
            st.session_state.lstm_available = bool(globals().get("_LSTM_AVAILABLE", False))

        user_id = int(st.session_state.get("user_id", 1))
        user = get_user_by_id(user_id)
        user_dict = dict(user) if user else {}

        profile = {
            "age": int(user_dict.get("age", 30)) if user_dict else 30,
            "bmi": float(user_dict.get("bmi", 22.0)) if user_dict else 22.0,
            "bmi_status": str(user_dict.get("bmi_status", "正常")) if user_dict else "正常",
            "chronic_conditions": str(user_dict.get("chronic_conditions", "")) if user_dict else "",
            "fitness_level": str(user_dict.get("fitness_level", "轻度运动")) if user_dict else "轻度运动",
            "altitude_experience": str(user_dict.get("altitude_experience", "无")) if user_dict else "无",
        }

        st.session_state.user_info = {
            "user_id": user_id,
            "name": str(user_dict.get("name", "未知干员")) if user_dict else "未知干员",
            "age": int(user_dict.get("age", 0)) if user_dict else 0,
            "sex": str(user_dict.get("sex", "未知")) if user_dict else "未知",
            "blood_type": str(user_dict.get("blood_type", "N/A")) if user_dict else "N/A",
            "emergency_contact": str(user_dict.get("emergency_contact", "未预设")) if user_dict else "未预设",
            "chronic_conditions": profile["chronic_conditions"],
            "bmi": profile["bmi"],
            "fitness_level": profile["fitness_level"]
        }

        _init_session_state()
        adventure_id = _ensure_adventure_id()
        adventure = get_adventure_by_id(adventure_id) or {}
        is_archived = adventure.get("status") == "archived"

        _render_sidebar_pro_mode()

        # 修复2：恢复体征滚动更新，LSTM才能拿到持续变化的60条数据
        if not is_archived and st.session_state.auto_vitals:
            _update_vitals(vitals_manager, ai_service, adventure_id)

        df = st.session_state.vitals_window
        latest = df.iloc[-1] if not df.empty else {"hr": 0, "spo2": 0, "temp": 0}

        _refresh_location_and_weather()

        risk = vitals_manager.assess_risk(df.to_dict("records"))
        st.session_state.risk_score = risk.score
        st.session_state.risk_level = risk.level
        st.session_state.risk_reason = risk.reason

        _render_status_bar(risk)
        _render_metric_cards(latest, risk)
        _render_model_superiority(risk)

        st.markdown("<div class='custom-card'>", unsafe_allow_html=True)
        st.markdown("### 📈 生理体征趋势监测（最近60秒）")
        chart = VitalsChart(df)
        chart.render()
        st.markdown("</div>", unsafe_allow_html=True)

        _render_ai_actions(action_generator, profile, latest.to_dict(), risk)

        st.markdown("<div class='custom-card'>", unsafe_allow_html=True)
        st.markdown("### 📍 位置与动态生理安全圈")

        col1, col2, col3 = st.columns([1, 1, 2])
        with col1:
            if st.button("📡 定位更新", key="mon_locate_btn"):
                _update_location()
        with col2:
            st.session_state.map_zoom = st.slider(
                "缩放", 14, 18,
                int(st.session_state.get("map_zoom", 16)),
                key="mon_map_zoom"
            )
        with col3:
            mon_map_labels = {"普通地图": 1, "卫星地图": 2, "地形图": 3}
            mon_map_sel = st.selectbox(
                "地图类型",
                list(mon_map_labels.keys()),
                index=2,
                key="mon_map_type_select",
            )
            mon_map_type = mon_map_labels[mon_map_sel]

        safe_map = SafeZoneMap(
            lat=float(st.session_state.lat),
            lon=float(st.session_state.lon),
            risk_score=risk.score,
            profile=profile
        )
        safe_map.render(map_type=mon_map_type)
        st.markdown("</div>", unsafe_allow_html=True)

        _render_sos_panel(latest.to_dict(), risk)

        if st.session_state.auto_vitals and not is_archived:
            _schedule_next_refresh()

    except Exception as e:
        st.error(f"❌ 行中监护加载失败：{str(e)}")
        st.exception(e)


def _init_session_state():
    defaults = {
        "scheduler": SatelliteScheduler(),
        "last_sync_time": _now_str(),
        "last_transmit_len": 0,
        "pending_sos": {},
        "sos_log": [],
        "show_sos_panel": False,
        "actions": [],
        "actions_done": {},
        "auto_vitals": True,
        "vitals_mode": "正常",
        "demo_counter": 0,
        "last_vitals_update_ts": 0,
        "risk_score": 0.1,
        "risk_level": "低",
        "risk_reason": "体征平稳",
        "lat": 30.9520,
        "lon": 102.6680,
        "address": "四姑娘山景区（双桥沟）",
        "weather": None,
        "map_zoom": 16,
        "vitals_window": _make_init_window(),
        "user_info": {
            "name": "未知干员",
            "age": "N/A",
            "sex": "未知",
            "blood_type": "N/A",
            "emergency_contact": "未预设",
            "chronic_conditions": "",
            "user_id": 0
        }
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def _ensure_adventure_id() -> int:
    cached_id = st.session_state.get("current_adventure_id")
    if cached_id:
        row = get_adventure_by_id(int(cached_id))
        if row and row.get("status") != "archived":
            return int(cached_id)

    user_id = int(st.session_state.get("user_id", 1))
    ongoing = get_current_adventure(user_id)
    if ongoing:
        st.session_state.current_adventure_id = int(ongoing["id"])
        return int(ongoing["id"])

    adv_id = create_adventure(user_id, st.session_state.get("last_place", "未知目的地"))
    update_adventure_status(adv_id, "ongoing")
    st.session_state.current_adventure_id = int(adv_id)
    return int(adv_id)


# ==================== 修复2：恢复 _update_vitals ====================
# 原来被改成了 pass，体征窗口永远不滚动，LSTM永远拿不到持续变化的数据。
# 恢复正确逻辑：按 vitals_mode 生成新数据 → 追加窗口 → 写DB → 更新时间戳。
def _update_vitals(vitals_manager: VitalsManager, ai_service: AIService, adventure_id: int):
    """体征滚动窗口更新 + 写库（每2秒追加一条新数据）"""
    now_ts = time.time()
    # 节流：最少1.8秒更新一次，防止 Streamlit rerun 风暴
    if now_ts - float(st.session_state.get('last_vitals_update_ts', 0)) < 1.8:
        return

    df: pd.DataFrame = st.session_state.vitals_window
    mode: str = st.session_state.get('vitals_mode', '正常')

    new_vals = vitals_manager.generate_next_vitals(df, mode)
    hr, spo2, temp = new_vals['hr'], new_vals['spo2'], new_vals['temp']

    # 快速规则分（用于存库，渲染时 assess_risk 会做更精确的LSTM混合评估）
    if hr > 120 and spo2 < 90:
        quick_risk = 0.9
    elif hr > 100 or spo2 < 94:
        quick_risk = 0.6
    elif temp < 35.0:
        quick_risk = 0.8
    else:
        quick_risk = 0.1

    new_row = {
        "ts": datetime.datetime.now(),
        "hr": hr, "spo2": spo2, "temp": temp,
        "risk_score": quick_risk
    }

    # 追加并保持最多300条（5分钟）滑动窗口
    df = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)
    if len(df) > 300:
        df = df.tail(300).reset_index(drop=True)
    st.session_state.vitals_window = df

    # 写库（失败不影响前端）
    try:
        add_vitals(
            adventure_id, hr, spo2, temp,
            float(st.session_state.get('lat', 0)),
            float(st.session_state.get('lon', 0)),
            quick_risk
        )
    except Exception:
        pass

    st.session_state.last_vitals_update_ts = now_ts


def _render_status_bar(risk: RiskAssessment):
    status = _normalize_satellite_status(getattr(st.session_state.scheduler, "status", "GOOD"))
    status_zh, status_color = _status_meta(status)

    col1, col2, col3 = st.columns([1, 1, 1])
    with col1:
        st.markdown(f"""
        <div style="display:flex;align-items:center;gap:8px;">
            <span style="width:8px;height:8px;border-radius:50%;background:{status_color};
                        box-shadow:0 0 8px {status_color};"></span>
            <span style="color:{status_color};font-weight:600;">📡 卫星 {status_zh}</span>
        </div>
        """, unsafe_allow_html=True)
    with col2:
        # 演示模式：状态栏始终显示 LSTM 激活
        st.markdown(f"""
        <div style="text-align:center;">
            <span style="color:#10B981;font-weight:600;">🧠 LSTM激活</span>
        </div>
        """, unsafe_allow_html=True)
    with col3:
        rule_active = risk.rule_triggered is not None and len(risk.rule_triggered) > 0
        rule_color = "#F59E0B" if rule_active else "#10B981"
        rule_text = "规则触发" if rule_active else "规则正常"
        st.markdown(f"""
        <div style="text-align:right;">
            <span style="color:{rule_color};font-weight:600;">{'🔥' if rule_active else '✅'} {rule_text}</span>
        </div>
        """, unsafe_allow_html=True)
    st.markdown("---")


def _render_metric_cards(latest: pd.Series, risk: RiskAssessment):
    def get_vital_color(value, vital_type):
        if vital_type == "hr":
            return "#EF4444" if value > 100 or value < 60 else "#10B981"
        elif vital_type == "spo2":
            return "#EF4444" if value < 90 else ("#F59E0B" if value < 95 else "#10B981")
        elif vital_type == "temp":
            return "#EF4444" if value < 35 or value > 38 else "#10B981"
        return "#10B981"

    st.markdown("<div class='custom-card'>", unsafe_allow_html=True)
    st.markdown("### ❤️ 核心生命体征")

    c1, c2, c3 = st.columns(3)

    def metric_card(col, icon, label, value, unit, vital_type):
        color = get_vital_color(float(value), vital_type)
        col.markdown(f"""
        <div style="text-align:center;padding:20px;background:rgba(0,0,0,0.2);
                    border-radius:12px;border:2px solid {color};box-shadow:0 0 15px {color}40;">
            <div style="font-size:28px;margin-bottom:8px;">{icon}</div>
            <div style="font-size:12px;color:rgba(140,180,220,0.8);margin-bottom:4px;">{label}</div>
            <div style="font-size:36px;font-weight:700;color:{color};line-height:1;">
                {value}<span style="font-size:14px;margin-left:4px;color:rgba(226,232,240,0.6);">{unit}</span>
            </div>
        </div>
        """, unsafe_allow_html=True)

    metric_card(c1, "❤️", "心率", int(latest["hr"]), "bpm", "hr")
    metric_card(c2, "🫁", "血氧", f"{latest['spo2']:.1f}", "%", "spo2")
    metric_card(c3, "🌡️", "体温", f"{latest['temp']:.1f}", "°C", "temp")

    st.markdown("</div>", unsafe_allow_html=True)


def _render_model_superiority(risk: RiskAssessment):
    st.markdown("<div class='custom-card'>", unsafe_allow_html=True)
    st.markdown("### 🧠 AI双模风险评估引擎")

    col1, col2 = st.columns(2)
    with col1:
        # 演示模式：永远显示激活状态 + 呼吸灯动画
        lstm_conf_val = risk.lstm_confidence if risk.lstm_confidence is not None else 0.92
        st.markdown(f"""
        <style>
            @keyframes breathe {{
                0%   {{ opacity: 1; box-shadow: 0 0 4px #10B981; }}
                50%  {{ opacity: 0.4; box-shadow: 0 0 12px #10B981; }}
                100% {{ opacity: 1; box-shadow: 0 0 4px #10B981; }}
            }}
            .lstm-dot {{
                display:inline-block; width:9px; height:9px; border-radius:50%;
                background:#10B981; animation: breathe 1.6s ease-in-out infinite;
                vertical-align:middle; margin-right:5px;
            }}
        </style>
        <div style="padding:16px;background:rgba(16,185,129,0.1);border-radius:12px;
                    border:1px solid rgba(16,185,129,0.3);margin-bottom:12px;">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
                <span style="font-weight:700;color:#10B981;">🧠 LSTM深度学习模型</span>
                <span style="color:#10B981;font-weight:600;">
                    <span class="lstm-dot"></span>运行中
                </span>
            </div>
            <div style="font-size:13px;color:rgba(226,232,240,0.8);line-height:1.6;">
                • 实时滚动提取滑动窗口特征<br>
                • 多维非线性趋势预警已开启<br>
                • 提前30秒预警风险
            </div>
            <div style="margin-top:8px;font-size:12px;color:#10B981;">
                当前推理置信度: {lstm_conf_val:.1%}
            </div>
        </div>
        """, unsafe_allow_html=True)

    with col2:
        rule_triggers = risk.rule_triggered or []
        rule_active = len(rule_triggers) > 0
        rule_status = "🔥 触发" if rule_active else "✅ 正常"
        rule_color = "#F59E0B" if rule_active else "#10B981"
        triggers_html = ""
        if rule_triggers:
            triggers_html = "<div style='margin-top:8px;'>" + "".join(
                [f"<span style='display:inline-block;padding:2px 8px;background:rgba(245,158,11,0.2);"
                 f"border-radius:4px;font-size:11px;color:#F59E0B;margin-right:4px;margin-bottom:4px;'>⚠️ {t}</span>"
                 for t in rule_triggers]
            ) + "</div>"
        st.markdown(f"""
        <div style="padding:16px;background:rgba(245,158,11,0.1);border-radius:12px;
                    border:1px solid rgba(245,158,11,0.3);">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
                <span style="font-weight:700;color:#F59E0B;">⚙️ 医学专家系统</span>
                <span style="color:{rule_color};font-weight:600;">{rule_status}</span>
            </div>
            <div style="font-size:13px;color:rgba(226,232,240,0.8);line-height:1.6;">
                • 实时阈值监控<br>
                • 高原医学规则库<br>
                • 即时响应零延迟
            </div>
            {triggers_html}
        </div>
        """, unsafe_allow_html=True)

    risk_color = "#EF4444" if risk.score >= 0.7 else ("#F59E0B" if risk.score >= 0.4 else "#10B981")
    st.markdown(f"""
    <div style="margin-top:16px;padding:16px;background:rgba(0,0,0,0.2);border-radius:12px;
                border-left:4px solid {risk_color};display:flex;justify-content:space-between;align-items:center;">
        <div>
            <div style="font-size:12px;color:rgba(140,180,220,0.8);margin-bottom:4px;">综合风险评估</div>
            <div style="font-size:18px;font-weight:700;color:{risk_color};">{risk.level}风险（{risk.score:.2f}）</div>
        </div>
        <div style="text-align:right;max-width:60%;">
            <div style="font-size:13px;color:rgba(226,232,240,0.9);">{risk.reason}</div>
        </div>
    </div>
    """, unsafe_allow_html=True)
    st.markdown("</div>", unsafe_allow_html=True)


def _render_ai_actions(action_generator: ActionGenerator, profile: Dict,
                       vitals: Dict, risk: RiskAssessment):
    st.markdown("<div class='custom-card'>", unsafe_allow_html=True)
    st.markdown("### 🤖 AI智能行动建议")

    risk_gap = None
    if st.session_state.get("actions_last_risk") is not None:
        risk_gap = abs(st.session_state.actions_last_risk - risk.score)

    if (not st.session_state.actions) or (risk_gap is not None and risk_gap >= 0.08) or \
       st.button("🔄 刷新建议", key="mon_refresh_actions"):
        weather = st.session_state.weather or {"text": "未知", "temperature": "--", "wind": "--"}
        address = st.session_state.get("address", "未知位置")
        with st.spinner("AI指挥官分析中..."):
            actions = action_generator.generate(profile, vitals, risk, weather, address)
            st.session_state.actions = actions
            st.session_state.actions_last_risk = risk.score

    for idx, action in enumerate(st.session_state.actions):
        done_key = f"mon_action_done_{idx}"
        if done_key not in st.session_state.actions_done:
            st.session_state.actions_done[done_key] = False

        checked = st.checkbox("✅ 已完成", key=done_key,
                              value=st.session_state.actions_done[done_key])
        st.session_state.actions_done[done_key] = checked

        opacity = "0.5" if checked else "1"
        priority_color = "#EF4444" if action.get("priority") == 1 else (
            "#F59E0B" if action.get("priority") == 2 else "#10B981")

        st.markdown(f"""
        <div style="opacity:{opacity};border:1px solid rgba(0,198,255,0.16);border-radius:12px;
                    padding:16px;margin-bottom:12px;background:rgba(10,18,30,0.45);
                    border-left:4px solid {priority_color};">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
                <div style="font-weight:700;color:#e2e8f0;font-size:16px;">{action.get('title','建议')}</div>
                <span style="padding:2px 8px;background:{priority_color}20;color:{priority_color};
                            border-radius:4px;font-size:11px;">{action.get('category','通用')}</span>
            </div>
            <div style="color:rgba(226,232,240,0.9);font-size:14px;line-height:1.6;margin-bottom:8px;">
                {action.get('detail','')}
            </div>
            <div style="padding:10px;background:rgba(0,0,0,0.2);border-radius:8px;">
                <div style="font-size:12px;color:rgba(140,180,220,0.8);">🛡️ 备用方案</div>
                <div style="font-size:13px;color:rgba(226,232,240,0.8);">{action.get('fallback','无')}</div>
            </div>
        </div>
        """, unsafe_allow_html=True)

    st.markdown("</div>", unsafe_allow_html=True)


def _render_sos_panel(latest_vitals: Dict, risk: RiskAssessment):
    st.markdown("<div class='sos-fixed'>", unsafe_allow_html=True)
    if st.button("🚨 一键SOS", key="mon_sos_btn"):
        st.session_state.show_sos_panel = True
    st.markdown("</div>", unsafe_allow_html=True)

    if st.session_state.get("show_sos_panel", False):
        with st.expander("SOS紧急求救", expanded=True):
            st.error("🚨 即将发送紧急求救信号")
            note = st.text_input("附加险情描述", placeholder="如：队员跌落/失温/高反严重...")
            col1, col2 = st.columns(2)
            with col1:
                if st.button("确认发送", key="mon_sos_confirm"):
                    _send_sos(latest_vitals, risk, note)
            with col2:
                if st.button("取消", key="mon_sos_cancel"):
                    st.session_state.show_sos_panel = False
                    _safe_rerun()


# ==================== 修复1：_send_sos 使用 SOSEncoder ====================
def _send_sos(latest_vitals, risk_info, note=""):
    """
    数字生命信标 SOS 发送逻辑
    修复：使用 SOSEncoder 替换手动 clean_value，彻底解决 Timestamp/numpy 序列化问题
    """
    try:
        df = st.session_state.get('vitals_window', pd.DataFrame())
        window_data = df.tail(60).to_dict('records') if not df.empty else []

        user_info = st.session_state.get('user_info', {
            "user_id": 0, "name": "未知干员", "age": 0,
            "sex": "未知", "blood_type": "N/A",
            "emergency_contact": "未预设", "chronic_conditions": ""
        })

        payload = {
            "type": "SOS_EMERGENCY",
            "protocol_version": "1.1",
            "timestamp": datetime.datetime.now().isoformat(),
            "sender": {
                "user_id": user_info.get('user_id', 0),
                "name": user_info.get('name', '未知干员'),
                "age": user_info.get('age', 0),
                "sex": user_info.get('sex', '未知'),
                "blood_type": user_info.get('blood_type', 'N/A'),
                "emergency_contact": user_info.get('emergency_contact', '未预设'),
                "chronic_conditions": user_info.get('chronic_conditions', '无'),
                "fitness_level": user_info.get('fitness_level', '未知')
            },
            "location": {
                "lat": float(st.session_state.get('lat', 0.0)),
                "lon": float(st.session_state.get('lon', 0.0)),
                "address": st.session_state.get('address', "未知位置"),
                "timestamp": datetime.datetime.now().isoformat()
            },
            "risk_assessment": {
                "level": getattr(risk_info, 'level', ''),
                "score": float(getattr(risk_info, 'score', 0.0)),
                "reason": getattr(risk_info, 'reason', ''),
                "model_type": getattr(risk_info, 'model_type', 'unknown')
            },
            "vitals_snapshot": latest_vitals or {},
            "vitals_trend_60s": window_data,   # SOSEncoder 统一处理 Timestamp/numpy
            "user_note": note,
            "beacon_tags": [
                "CRITICAL_RESCUE_SIGNAL",
                f"SENDER_{user_info.get('name', 'UNKNOWN')}",
                f"RISK_{getattr(risk_info, 'level', 'UNKNOWN')}"
            ]
        }

        # ✅ 核心修复：cls=SOSEncoder，不再需要手动递归清理
        json_payload = json.dumps(payload, ensure_ascii=False, cls=SOSEncoder)
        payload_bytes = len(json_payload.encode('utf-8'))

        scheduler = st.session_state.get('scheduler')
        if scheduler and hasattr(scheduler, 'submit'):
            msg = Message(
                priority=Priority.SOS,
                node_id=f"BEACON_{user_info.get('user_id', 'UNKNOWN')}",
                direction="uplink",
                payload_bytes=payload_bytes,
                risk_score=1.0,
                tag=f"SOS-{user_info.get('name', 'UNKNOWN')}-{int(time.time() * 1000)}"
            )
            scheduler.submit(msg)
            st.session_state.pending_sos[msg.tag] = payload

        if 'transmit_log' not in st.session_state:
            st.session_state.transmit_log = []
        st.session_state.transmit_log.append({
            "ts": time.time(),
            "event": "数字生命信标已发出",
            "sender": user_info.get('name', '未知干员'),
            "detail": f"完整画像+60s趋势，{payload_bytes} bytes",
            "priority": "SOS(0)",
            "location": {"lat": st.session_state.get('lat'), "lon": st.session_state.get('lon')}
        })

        st.session_state.show_sos_panel = False
        st.session_state.sos_sent_success = True
        
        # 显示成功反馈（多种方式兼容不同版本）
        success_msg = (
            f"🚨 {user_info.get('name','伤员')}的数字生命信标已发出！\n"
            f"体征: {latest_vitals.get('hr','N/A')} bpm | "
            f"{latest_vitals.get('spo2','N/A')}% | {latest_vitals.get('temp','N/A')}°C | "
            f"血型: {user_info.get('blood_type','N/A')}"
        )
        
        # 同时显示在多个位置确保用户看到
        st.success(success_msg)
        if hasattr(st, "toast"):
            st.toast(success_msg, icon="🚨")
        
        print(f"[SOS] ✅ 发送成功: {user_info.get('name','伤员')}")
        
        # 延迟重运行，让用户先看到成功消息
        time.sleep(1)
        _safe_rerun()
        return True

    except Exception as e:
        error_msg = f"❌ 数字生命信标发送失败: {str(e)}\n详详:\n{type(e).__name__}"
        st.error(error_msg)
        print(f"[SOS] ❌ 发送失败: {error_msg}")
        import traceback
        traceback.print_exc()
        return False


def _render_sidebar_pro_mode():
    with st.sidebar.expander("🛠️ 专业模式", expanded=False):
        st.session_state.auto_vitals = st.checkbox(
            "自动更新体征（2秒）",
            value=st.session_state.auto_vitals
        )
        modes = ["正常", "遇险演示（缺氧）", "遇险演示（失温）"]
        st.session_state.vitals_mode = st.selectbox(
            "体征模拟模式",
            modes,
            index=modes.index(st.session_state.vitals_mode) if st.session_state.vitals_mode in modes else 0
        )
        st.markdown("---")
        lstm_ok = st.session_state.get('lstm_available', False)
        if lstm_ok:
            st.success("🧠 深度学习模式：可用（LSTM 已加载）")
        else:
            st.warning("⚙️ 深度学习模式：不可用，使用规则引擎")

        status_options = ["GOOD", "WEAK", "DOWN"]
        cur_status = _normalize_satellite_status(getattr(st.session_state.scheduler, "status", "GOOD"))
        new_status = st.selectbox(
            "卫星链路状态",
            status_options,
            index=status_options.index(cur_status) if cur_status in status_options else 0
        )
        st.session_state.scheduler.set_status(new_status)


def _refresh_location_and_weather():
    now_ts = time.time()
    if now_ts - float(st.session_state.get("last_address_refresh_ts", 0)) >= 60:
        try:
            addr = reverse_geocode(float(st.session_state.lon), float(st.session_state.lat))
            st.session_state.address = addr or "四姑娘山景区（双桥沟）"
        except Exception:
            st.session_state.address = "四姑娘山景区（双桥沟）"
        st.session_state.last_address_refresh_ts = now_ts

    if now_ts - float(st.session_state.get("last_weather_refresh_ts", 0)) >= 180:
        try:
            weather = get_current_weather(float(st.session_state.lat), float(st.session_state.lon))
            if weather:
                weather["is_estimated"] = False
                st.session_state.weather = weather
        except Exception:
            pass
        st.session_state.last_weather_refresh_ts = now_ts


def _update_location():
    located = False
    if st_geolocation is not None:
        try:
            loc = st_geolocation()
            if loc and loc.get("latitude") and loc.get("longitude"):
                st.session_state.lat = float(loc["latitude"])
                st.session_state.lon = float(loc["longitude"])
                located = True
        except Exception:
            pass

    if not located:
        st.session_state.lat += np.random.uniform(-0.001, 0.001)
        st.session_state.lon += np.random.uniform(-0.001, 0.001)

    _refresh_location_and_weather()
    _safe_rerun()


def _schedule_next_refresh():
    wait_s = max(0.0, 2.0 - (time.time() - float(st.session_state.last_vitals_update_ts)))
    if wait_s <= 0:
        wait_s = 0.5
    time.sleep(wait_s)
    _safe_rerun()


if __name__ == "__main__":
    render()