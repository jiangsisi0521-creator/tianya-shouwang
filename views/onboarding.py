import os
import sys

import streamlit as st

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from models.db import get_user_by_id, update_user_profile


def _safe_rerun():
    if hasattr(st, "rerun"):
        st.rerun()
    else:
        st.experimental_rerun()


def _bmi_status(bmi):
    if bmi < 18.5:
        return "偏瘦", "badge-yellow"
    if bmi < 24:
        return "正常", "badge-green"
    if bmi < 28:
        return "超重", "badge-yellow"
    return "肥胖", "badge-red"


def _ai_hint(bmi, chronic="", fitness="轻度运动", altitude_exp="无"):
    """增强版模板建议，基于 BMI + 体质数据"""
    hints = []

    # BMI 基础建议
    if bmi < 18.5:
        hints.append("基础储备偏低，建议提升耐力训练，行前强化碳水和蛋白补给。")
    elif bmi < 24:
        hints.append("体重区间适合户外活动，建议保持有氧+核心训练并持续补水。")
    elif bmi < 28:
        hints.append("负重和爬升路段建议控制节奏，重点关注膝踝保护与电解质补给。")
    else:
        hints.append("建议先做体能优化训练，路线优先低风险，减少高强度暴露时间。")

    # 过敏史建议
    if chronic and chronic != "无":
        allergies = chronic if isinstance(chronic, str) else ",".join(chronic)
        if "药物过敏" in allergies:
            hints.append("药物过敏：告知同队人员和救援团队，随身携带过敏记录卡。")
        if "食物过敏" in allergies:
            hints.append("食物过敏：准备双份补给品，避免团队食物污染。")
        if "花粉过敏" in allergies:
            hints.append("花粉过敏：高原地区花粉浓度变化，备好抗敏药物。")
        if "其他" in allergies:
            hints.append("特殊过敏：建议事先告知医护人员并随身携带应急用药。")

    # 运动等级建议
    if fitness == "久坐":
        hints.append("运动基础较弱，建议行前至少提前2周开始适应性训练。")
    elif fitness == "高强度运动":
        hints.append("运动基础较好，但仍需注意高原环境适应，不可过度自信。")

    # 高原经验建议
    if altitude_exp == "无" or altitude_exp == "初次":
        hints.append("建议首次高原行程控制在3500m以下，循序渐进适应海拔。")

    return " ".join(hints[:3])


def _ai_health_advice(bmi, bmi_status, age, chronic, fitness, altitude_exp):
    """调用文心模型生成个性化健康建议"""
    try:
        from services.ai_service import AIService
        ai = AIService()
        if not ai.client:
            return None

        system_prompt = (
            "你是一名持有WMAI（国际野外医学协会）认证的户外健康评估专家。"
            "根据用户的身体数据，给出简洁、专业、可执行的户外活动健康建议。"
            "建议需要针对用户的具体体质特征，而非泛泛而谈。"
            "输出要求：纯文本，3-4句话，每句话都包含具体的量化建议或行动指引，总计不超过120字。"
        )
        user_prompt = (
            f"用户画像：\n"
            f"- 年龄：{age}岁\n"
            f"- BMI：{bmi:.1f}（{bmi_status}）\n"
            f"- 过敏史：{chronic if chronic else '无'}\n"
            f"- 运动等级：{fitness}\n"
            f"- 高原经验：{altitude_exp}\n\n"
            "请根据以上信息，生成个性化户外探险健康建议。"
        )

        result = ai.call_wenxin(system_prompt, user_prompt, temperature=0.3)
        if result and "AI服务暂不可用" not in result and "AI调用失败" not in result:
            return result.strip()
    except Exception:
        pass
    return None


def _bmi_score(bmi):
    return max(0, min(100, int(100 - abs(float(bmi) - 22.0) * 8)))


def render():
    user_id = st.session_state.get("user_id")
    if not user_id:
        st.error("用户会话异常，请重新登录。")
        return

    user = get_user_by_id(user_id) if user_id else None

    st.markdown(
        """
        <style>
        .onboard-title {
            font-size: 30px;
            font-weight: 700;
            color: #e2e8f0;
            letter-spacing: 0.5px;
        }
        .onboard-sub {
            font-size: 14px;
            color: rgba(140, 180, 220, 0.78);
            margin-bottom: 18px;
        }
        .onboard-kpi {
            font-size: 48px;
            font-weight: 800;
            color: #00C6FF;
            line-height: 1;
            margin: 4px 0 8px 0;
        }
        .onboard-kpi-sub {
            font-size: 16px;
            color: rgba(226, 232, 240, 0.9);
            margin-bottom: 10px;
        }
        .onboard-foot {
            margin-top: 8px;
            color: rgba(140, 180, 220, 0.8);
            font-size: 13px;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    age_default = int(user["age"]) if user and user["age"] is not None else 25
    height_default = int(float(user["height"])) if user and user["height"] is not None else 170
    weight_default = int(float(user["weight"])) if user and user["weight"] is not None else 65

    if "onboard_age" not in st.session_state:
        st.session_state.onboard_age = age_default
    if "onboard_height" not in st.session_state:
        st.session_state.onboard_height = height_default
    if "onboard_weight" not in st.session_state:
        st.session_state.onboard_weight = weight_default

    st.markdown("<div class='custom-card'>", unsafe_allow_html=True)
    st.markdown("<div class='onboard-title'>完善个人资料</div>", unsafe_allow_html=True)
    st.markdown(
        "<div class='onboard-sub'>用于初始化守望阈值与个性化保障策略（约30秒完成）</div>",
        unsafe_allow_html=True,
    )
    st.markdown("</div>", unsafe_allow_html=True)

    col_l, col_r = st.columns([1, 1], gap="large")

    with col_l:
        st.markdown("<div class='custom-card'>", unsafe_allow_html=True)
        st.markdown("### 🧾 基础信息")
        age = st.number_input("年龄", min_value=10, max_value=100, step=1, key="onboard_age")
        height = st.number_input("身高 (cm)", min_value=100, max_value=250, step=1, key="onboard_height")
        weight = st.number_input("体重 (kg)", min_value=30, max_value=200, step=1, key="onboard_weight")

        st.markdown("### 🏥 健康档案")
        allergy_options = ["无", "药物过敏", "食物过敏", "花粉过敏", "其他"]
        chronic = st.multiselect(
            "过敏史（可多选）",
            allergy_options,
            default=["无"],
            key="onboard_chronic",
        )
        chronic_str = ",".join([c for c in chronic if c != "无"]) if "无" not in chronic or len(chronic) > 1 else ""

        fitness = st.selectbox(
            "日常运动等级",
            ["久坐", "轻度运动", "中度运动", "高强度运动"],
            index=1,
            key="onboard_fitness",
        )

        altitude_exp = st.selectbox(
            "高原经验",
            ["无", "初次", "有经验"],
            index=0,
            key="onboard_altitude_exp",
        )

        st.markdown("<div class='onboard-foot'>这些参数仅用于个性化预警阈值，不会公开展示。</div>", unsafe_allow_html=True)
        st.markdown("</div>", unsafe_allow_html=True)

    bmi = float(weight) / ((float(height) / 100.0) ** 2) if height > 0 else 0.0
    status, badge_class = _bmi_status(bmi)
    score = _bmi_score(bmi)

    with col_r:
        st.markdown("<div class='custom-card'>", unsafe_allow_html=True)
        st.markdown("### 📊 实时评估")
        st.markdown(f"<div class='onboard-kpi'>{bmi:.1f}</div>", unsafe_allow_html=True)
        st.markdown(
            f"<div class='onboard-kpi-sub'>BMI 状态：<span class='{badge_class}'>{status}</span></div>",
            unsafe_allow_html=True,
        )
        st.progress(score / 100.0)
        st.caption(f"身体适配评分：{score}/100（基于 BMI 粗略估算，仅作行前参考）")

        # AI 个性化建议
        ai_advice = _ai_health_advice(bmi, status, age, chronic_str, fitness, altitude_exp)
        if ai_advice:
            st.info(f"🤖 AI 个性化建议：{ai_advice}")
        else:
            hint = _ai_hint(bmi, chronic_str, fitness, altitude_exp)
            st.info(f"建议：{hint}")

        st.markdown("</div>", unsafe_allow_html=True)

    st.markdown("<div class='custom-card'>", unsafe_allow_html=True)
    if st.button("开启守望之旅", key="onboard_submit"):
        try:
            update_user_profile(
                user_id, age, height, weight, bmi, status,
                chronic_conditions=chronic_str,
                fitness_level=fitness,
                altitude_experience=altitude_exp,
            )
            st.session_state.profile_complete = True
            st.session_state.nav_page = "行前规划"
            st.session_state.active_tab = -1
            st.success("资料已保存，正在进入主导航…")
            _safe_rerun()
        except Exception:
            st.error("资料保存失败，请稍后重试。")
    st.markdown("</div>", unsafe_allow_html=True)
