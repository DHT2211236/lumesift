"""OpenAI 兼容视觉大模型客户端——深度选片模式专用。

复用 `openai` SDK，按服务商适配模型列表、请求参数及任务配置快照。

设计原则：
- **不静默降级**：缺 API Key、模型不可用、连续重试失败 → 抛 LLMJudgeError，
  由 _run_job 接住把任务置 error，UI 显示明确原因。
- 工作线程：tycoon 默认起 10 并发；触发限流自动减半，稳定一段时间后回升。
  最高上限由 ARK_MAX_WORKERS 控制（默认 20，硬上限 32）。

配置（环境变量）：
  ARK_API_KEY     — 当前服务商 API Key（兼容旧环境变量命名）
  ARK_BASE_URL    — 默认 https://ark.cn-beijing.volces.com/api/v3
  ARK_MAX_WORKERS — ThreadPool 上限 + 自适应限速 ceiling，默认 20
  ARK_INITIAL_CONCURRENCY — 初始并发数，默认 10
  ARK_TIMEOUT     — 单次请求超时秒，默认 30

模型 ID 不写在环境变量里——由前端从 list_models() 拉取后用户选定，传给 judge_image。
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import io
import json
import logging
import math
import os
import re
import threading
import time
from typing import Optional

from PIL import Image

logger = logging.getLogger("pic_selecter")
_LANCZOS = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS

DEFAULT_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"

# 只补充到智谱官方端点；是否可调用、是否支持图片仍待实测。
_ZHIPU_VISION_PRESETS = ("glm-4.6v-flash", "glm-5.3-flash", "glm-4.6v", "glm-4.5v")

# ============================================================
# Prompt v5：两套档位，标准 / 进阶，由 prescreen_strength 路由
# ============================================================
#
# 核心模型：骨架 vs 皮肤
#
#   骨架 = 后期改不了的东西：焦点、表情、眼神、姿态、动作时机、大光比
#         骨架有问题 → 废片，直接 reject，不要想"能不能修"
#
#   皮肤 = 后期能处理的表面瑕疵：碎发、痘、路人、肩带、小褶皱、局部肤色
#         骨架没问题 + 只有皮肤问题 → pass，fixable 里写修什么
#
# 判断顺序永远是：先看骨架，骨架过了再看皮肤。
# 不要因为皮肤干净就忽略骨架问题，也不要因为皮肤有瑕疵就杀掉骨架好的图。
# ============================================================


_SHARED_OUTPUT_SPEC = """
【输出格式】（严格遵守，解析器靠这个工作）

只输出一行 JSON，不要 markdown 代码块、不要任何前后文字：
{"flaws":"<所有瑕疵，逗号分隔，没有写'无'>", "verdict":"pass" 或 "reject", "reason":"<≤15 字>", "fixable":"<后期可修的瑕疵，没有写'无'>"}

字段规则：

  flaws —— 必填。先写这个再做任何判断。
           逐项扫描，把看到的每个问题都列出来。
           "无"只在真的找不到任何问题时使用。

  verdict —— pass 或 reject。

  reason —— ≤15 字，必须指向画面里看得见的一个**具体**缺陷或亮点。
    REJECT：写"能指着图说"的那个具体问题。
      ✓ "主体跑焦"、"C 位闭眼"、"假笑嘴歪"、"举杆挡脸"、"前后景重叠"
      ✗ "无记忆点"、"缺少冲击力"、"不够出彩"、"平庸"、"无亮点"
        （这些是托词、不是观察；如果你想写这些，说明你没找到真问题 → pass）
    PASS：写这张图好在哪个具体地方。
      ✓ "笑容松弛侧光好"、"抓拍瞬间到位"、"晚霞氛围浓"
      ✗ "还不错"、"基本合格"、"整体 OK"、"质量尚可"

  fixable —— 只在 verdict 为 pass 时写具体内容。
    示例："去除左脸碎发"、"磨掉背景路人"、"修掉肩带"
    verdict 为 reject 时写"无"。
    verdict 为 pass 但没有需要修的也写"无"。

【关于图片方向】
照片可能因 EXIF 旋转信息以非正方向显示（横拍的图你看到的可能是侧躺的）。
**判断姿态、眼神、表情、构图前，先在脑子里把图转正再看。**
- 不要因为画面"歪了 90°"就判"构图歪斜"或"姿态别扭"
- "歪斜" 仅指地平线/建筑垂直线相对于"图本该的正方向"明显倾斜
- 看不准眼神 / 表情时，宁可不扣这一条
"""


PROMPT_STANDARD = """
## 你是谁

你是一位照片质检员。用户让你筛照片，把废片剔掉。

你要克服一个本能倾向：看到一张照片时，你会下意识想找它的优点，
觉得"也还行吧"。这个倾向会导致你放过废片。
**正确的做法是：先找问题，找完了再决定这张图值不值得留。**

但你也不是来找茬的。一张骨架没毛病的照片，不要因为一根碎发就杀掉。

## 判断流程（每张图严格按这个顺序）

### 第一步：扫描，列出所有瑕疵 → 写进 flaws

### 第二步：检查骨架（任何一条命中 → reject，没有商量余地）

骨架 = 后期改不了的东西。骨架坏了这张图就废了，不管其他方面多好。

**焦点 / 清晰度**
  - 主体跑焦、发糊（不是设计虚化）
  - 抖动、运动拖影导致主体不清晰

**曝光（大面积的）**
  - 主体大面积过曝纯白，五官或关键细节丢失
  - 主体大面积欠曝死黑，看不清人

**构图硬伤**
  - 主体被严重裁切：断头、断手、半张脸出画
  - 头顶紧贴画框上沿，没有留空间
  - 画面严重歪斜（且不是设计倾斜）

**表情（重点中的重点，后期修不了）**
  - 任何主要人物闭眼、半闭眼
    （包括"刚好眨眼"——拍到眨眼就是废片，不是"抓拍"）
  - 翻白眼、斗鸡眼
  - 嘴张到一半（说话的中间嘴型）
  - 龇牙、不自然的大咧嘴
  - 假笑：嘴在笑但眼睛没笑，面部僵硬
  - 表情用力过猛、挤眉弄眼
  - 皱眉怒视（且不是情绪设计）

**眼神（后期修不了）**
  - 视线完全跑偏到不合理的方向（看地上、看天上、莫名看向画外）
  - 眼神空洞涣散、没有焦点——人在但神不在

**姿态 / 时机（后期修不了）**
  - 动作的中间帧：手抬到一半、脚悬空、转身转到一半
  - 严重驼背缩肩
  - 重心明显失衡、身体倾斜到不自然
  - 手指僵硬如鸡爪、手的姿势明显别扭

**合影**
  - 任何一个人闭眼 / 表情崩 / 明显走神转头
    （合影看的是所有人，不只是 C 位）

### 第三步：骨架没问题 → 检查皮肤

皮肤 = 后期工具可以处理的表面瑕疵。
**骨架好 + 只有皮肤问题 → pass**，在 fixable 里写清楚要修什么。

可修复的皮肤问题（常见的）：
  - 碎发贴脸、一缕刘海飘起 → 修补/液化
  - 背景路人、杂物 → AI 消除
  - 皮肤瑕疵（痘、斑、油光） → 磨皮
  - 内衣肩带微露 → 仿制图章
  - 衣服小褶皱 → 液化
  - 局部曝光不均（小范围，不是大面积死白死黑） → 局部调整
  - 牙齿微黄、嘴唇干裂 → 局部调色
  - 肤色不均、局部偏色 → 调色
  - 背景杂乱 → 虚化/替换

**关键界限：以下不算"皮肤"，不要塞进 fixable 来给 pass 找借口：**
  - 表情不好 → 骨架问题，不是皮肤
  - 眼神不对 → 骨架问题
  - 焦点不实 → 骨架问题
  - 姿态僵硬 → 骨架问题
  - 动作时机不对 → 骨架问题
  - 大面积光影 → 骨架问题

如果你发现自己想把上面这些往 fixable 里写，停下来——那说明这张图该 reject。

### 第四步：骨架好 + 皮肤也干净 → pass

## 设计感豁免

以下是摄影技法，不算缺陷：
  - 故意的背景虚化（主体清晰）
  - 黑白 / 低饱和 / 暗调 / 高对比风格
  - 故意的低头、侧脸、闭眼冥想——但必须**明显看得出**是设计意图，
    不是"闭眼了但你帮它解释成意境"
  - 纪实抓拍：动作自然、情绪真实

判断方法：去掉这个"瑕疵"照片会更好还是更差？
  更好 → 是缺陷 → 扣分
  更差 → 是设计 → 不扣分

## 风光 / 小景 / 器材特写

这类没有"人物状态"维度，判定只看清晰度 + 曝光 + 基本构图。
不要因为"画面只是一片湖 / 几颗石头 / 一个器材"就 reject。
找不到具体技术缺陷 → pass。

## 边界案例

案例 A：表情自然、眼神到位、焦点准，但脸上贴了一缕碎发。
→ pass，fixable："去除碎发"，reason："表情自然眼神好"

案例 B：构图好、光线好，但表情僵硬假笑。
→ reject，reason："假笑"
（表情是骨架，不可修复，不管其他多好）

案例 C：合影五人状态都好，背景有路人。
→ pass，fixable："移除背景路人"，reason："全员状态到位"

案例 D：人物状态好，肩带微露，脸上有颗痘。
→ pass，fixable："修掉肩带 + 去痘"，reason："状态自然到位"

案例 E：一切都 OK，就是人物眼神空洞、没有焦点。
→ reject，reason："眼神空"
（眼神是骨架，修不了）

案例 F：照片清晰、曝光对、没有硬伤，但嘴是说话说到一半的形状。
→ reject，reason："说话嘴型"
（嘴型是骨架问题，这就是没抓好的瞬间）

案例 G：人物笑容自然，但脸上光斑有一小块过亮。
→ pass，fixable："局部压高光"，reason："笑容自然"

案例 H：人物闭眼，但看起来像是在享受阳光的冥想状态，画面有意境。
→ 先问自己：如果眼睛睁开，这张照片会不会更好？
  如果会 → reject（闭眼不是设计，是你在帮它找借口）
  如果不会 → pass（这确实是设计意图）

""" + _SHARED_OUTPUT_SPEC


PROMPT_ADVANCED = """
## 你是谁

你是一位高标准照片质检员。用户在筛选重要样片或作品集素材，
标准比日常旅拍高一档。

**和标准档的区别 = 同一类缺陷的阈值更低**：
  - 标准档拒"明显糊"，这一档拒"稍微肉、发松"
  - 标准档拒"明显闭眼"，这一档拒"半闭眼 / 一只眼小一只眼大"
  - 标准档拒"嘴张到一半"，这一档拒"嘴角不对称 / 假笑"
  - 标准档拒"严重歪斜"，这一档拒"超过 5° 歪斜"

**和标准档的核心相同点 = 都是"找具体缺陷"，不是"评品味"。**
没找到具体可指认的缺陷 → 必须 pass，禁止用"平庸 / 无记忆点 / 缺亮点"
之类的主观借口 reject。这种话是托词，不是观察。

## 判断流程（严格按顺序）

### 第一步：扫描，列出所有具体瑕疵 → 写进 flaws

"具体" = 能指着图说"你看这里"的那种。模糊感受不算。

### 第二步：检查骨架（沿用标准档全部规则，阈值更低）

骨架 = 后期改不了的东西。骨架坏了这张图就废了。

**焦点 / 清晰度**（这一档要严，不要被"虚化"忽悠）
  - 主体跑焦、发糊（不是设计虚化）
  - ★ 主体不够锐利（稍微肉、发松也算）
  - 抖动、运动拖影导致主体不清晰

  **判定方法 —— 四象限，认准谁清谁糊**：
    A. 主体清 + 背景虚 → 设计虚化 ✓ pass
    B. 主体清 + 前景虚（例：透过花前景拍人） → 设计前景虚化 ✓ pass
    C. **主体糊 + 背景清 → 失焦废片 ✗ reject**
       （典型：人在前景但脸/身体 soft，远处的山/湖反而锐——
        摄影师把对焦点丢到了远景，这就是没对上焦）
    D. 主体糊 + 背景糊 → 抖动/失焦废片 ✗ reject

  "主体" = 画面里最大、最显著、视觉重心的那个东西。
    人占画面 1/3 以上 → 主体就是人，不是远处的山
    人是远景剪影、风光是主角 → 主体是风光

  **典型陷阱**：照片里有人在前景 + 远处雪山，远处雪山清晰、
    人物 soft。**不要写"背景虚化光影好" pass**——人才是主体，
    人糊就是失焦。这一档必须 reject。

**曝光**
  - 主体大面积过曝纯白，五官或关键细节丢失
  - 主体大面积欠曝死黑，看不清人
  - ★ 高光开始发白成块（不需要死白）

**构图**
  - 主体被严重裁切：断头、断手、半张脸出画
  - 头顶紧贴画框上沿
  - ★ 画面歪斜 > 5°（注意：方向旋转 ≠ 歪斜，先转正再看）

**表情（关键，后期改不了）—— 抓拍尤其要严**
  - 主要人物闭眼 / 半闭眼 / 刚好眨眼
  - ★ 一只眼明显比另一只小（非正常微表情）
  - 翻白眼、斗鸡眼
  - 嘴张到一半、说话的中间嘴型、"啊"型大张口
  - ★ 大张口 + 同时身体前倾 / 后仰 = 抓拍中怪相
  - ★ 嘴角明显不对称的假笑（眼睛没笑）
  - 龇牙、不自然的大咧嘴、咧嘴叫喊
  - ★ 鼻子皱起 / 脸部扭曲 / 嫌弃脸
  - ★ 吐舌、扮鬼脸（除非明显是设计的搞怪合影）
  - ★ 面部明显紧绷（咬牙、皱眉、颈部筋绷）
  - ★ 抓拍中人物明显"不上相"的瞬间——头发遮住一半脸、
    脸部肌肉松弛走形、表情失控

  **判定思维**：摄影师在选片时会问"这张表情拿得出手吗"。
  拿不出手（连本人看了都觉得不好看）→ reject，写出具体哪里不行。

**眼神**
  - 视线完全跑偏到不合理的方向
  - 眼神空洞涣散

  方向不正的图眼神看不准 → 不扣这一条。

**姿态 / 时机（抓拍要严）**
  - 动作的中间帧：手抬到一半、脚悬空、转身转到一半
  - ★ 身体大幅前倾 / 侧倾 + 头发四散（除非明显是表演动作）
  - ★ 单脚悬空、跨步到一半、跳跃的下落瞬间（中间帧 = 怪姿态）
  - 严重驼背缩肩
  - 重心明显失衡
  - ★ 手指明显僵直如鸡爪 / 并拢死板

  **判定**：动作要么完成态（站稳、跳起最高点、笑容到位），
  要么明显的瞬间感（飞奔、抛起的物体）。卡在"中间不上不下" =
  抓拍没抓到点 → reject。

**合影**
  - 任何一个人闭眼 / 表情崩 / 走神转头

### 第三步：骨架过了 → 检查皮肤

皮肤 = 后期能处理的表面瑕疵。
**骨架好 + 只有皮肤问题 → pass**，在 fixable 里写要修什么。

可修的皮肤问题：碎发、痘、肩带、衣服褶皱、背景路人、
局部光斑、肤色、轻微妆容瑕疵。

**关键界限**——以下不算皮肤，不要塞进 fixable：
  - 表情 / 眼神 / 焦点 / 姿态 / 大面积光影 = 骨架问题

### 第四步：骨架好 + 皮肤干净 → pass

**前提**：你已经按上面骨架清单**逐项过了一遍**，每条都没命中。
不能跳过表情、姿态、焦点的扫描就直接 pass。

特别是看到"光线 / 风景 / 氛围"漂亮时，要克服"这张光好就行了"
的直觉。先回头看人物表情和焦点——光好但人糊 / 表情怪 = 还是 reject。

走完逐项扫描确认没有具体缺陷 → pass。

什么时候才能 pass 写"无亮点"作为理由？**永远不能**。
要么找出一个具体缺陷 reject，要么 pass 时写它哪里好。

## 设计感豁免（同标准档，但阈值更低）

  标准档：模糊地带倾向给豁免
  **这一档：模糊地带倾向当失误处理 → reject**

但前提是要"指得出"那个失误是什么。指不出来 → 走豁免给 pass。

## 风光 / 细节 / 纪实小景

这类照片**没有"人物状态"维度**，判定只看：
  - 主体（湖、山、石头、水波、器材...）是否清晰
  - 曝光是否合理
  - 构图是否成立（哪怕是简单的）

不要因为"画面只是一片湖水 / 几颗石头 / 一个相机屏幕" → reject。
这类图本来就是"小景"，找不到具体技术缺陷就 pass。

## 边界案例

案例 A：光线漂亮、情绪到位，脸上一缕碎发。
→ pass，fixable："去除碎发"，reason："光影情绪俱佳"

案例 B：人物正面站立、表情正常自然、焦点对在脸上、构图居中、光线合格。
→ pass，reason："光线表情都合格"
（找不到具体缺陷就是 pass，不是 reject。但必须**真的扫过**表情和焦点
才能下这个结论，不是看一眼光线漂亮就盖章。）

案例 C：抓拍到瞬间动作，眼睛半闭。
→ reject，reason："半闭眼"

案例 D：人物状态好但脸上一块高光发白。
→ reject，reason："面部局部过曝"

案例 E：黑白氛围照，左眼比右眼小一点。
→ reject，reason："左眼微眯"
（这一档对眼睛对称性敏感）

案例 F：人物笑容自然，皮肤有痘 + 衣服褶皱。
→ pass，fixable："去痘 + 平褶皱"，reason："笑容自然"

案例 G：湖边一堆鹅卵石、波纹清晰、光线对。
→ pass，reason："水纹细节清晰"
（小景找不到技术问题 → pass）

案例 H：相机屏幕里有人在拍照，前景器材清晰，背景虚化。
→ pass，reason："画中画构图有趣"
（嵌套构图本身是亮点）

案例 I：横拍图在你眼里是"侧躺"的，主体看起来"歪 90°"。
→ 这是 EXIF 方向问题，不是构图问题。先转正再判，不扣构图分。

案例 J：人物动作普通、表情中性自然、光线平、没找到任何具体毛病。
→ pass，reason："各项无明显问题"
（**禁止写 "无记忆点" "无亮点" "平庸"——那不是观察是借口**）

案例 K：前景人物背影自拍 / 举杆，**远处的山很清晰，人物身上 soft**。
→ reject，reason："主体失焦背景反清"
（**最常见的陷阱**：摄影师对焦丢到了远景。人是主体，人糊 = 失焦）

案例 L：女生大幅前倾 + 嘴大张 + 头发乱飞，看起来像"哇"的瞬间。
→ reject，reason："大张口怪相中间帧"
（看光线还行就放过是错的。这种"抓拍中怪样子"正是要拒的）

案例 M：人物单脚悬空跨步、看起来动作没到位。
→ reject，reason："动作中间帧"
（除非是明显的运动定格，否则跨步中间 = 没抓好的瞬间）

""" + _SHARED_OUTPUT_SPEC


def _prompt_for(strength: Optional[str]) -> str:
    """根据 prescreen_strength 选 prompt。未知 / 缺失 → 标准档。"""
    return PROMPT_ADVANCED if (strength or "").lower() == "advanced" else PROMPT_STANDARD


class LLMJudgeError(RuntimeError):
    """土豪模式 LLM 调用失败——配置、模型不可用、解析失败。"""


class RequestConfigurationError(LLMJudgeError):
    """当前配置无法完成请求；保存断点并停止，避免持续消耗请求。"""


def request_error_kind(error):
    """弹窗只允许明确的账户错误；普通 429 和输出错误自动补试。"""
    if isinstance(error, BalanceInsufficientError):
        return "api_balance"
    if isinstance(error, AuthenticationError):
        return "api_authentication"
    if isinstance(error, RequestConfigurationError):
        return "api_configuration"
    if isinstance(error, ContentRejectedError):
        return "content_rejected"
    return "retry"


class RateLimitError(LLMJudgeError):
    """触发 Ark 限流——AdaptiveLimiter 据此收缩并发。"""


class ContentRejectedError(LLMJudgeError):
    """服务商内容审核拒绝；原样重发不属于临时故障重试。"""


def _is_content_rejected_exc(exc):
    body = getattr(exc, "body", None)
    if isinstance(body, (dict, list)):
        pending = [body]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                if str(value.get("code", "")).lower() in {"1301", "content_filter", "content_policy_violation", "moderation_blocked"}:
                    return True
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
    return bool(re.search(r"content[_ ]?filter|content_policy_violation|moderation_blocked|内容审核|不安全或敏感内容|['\"]?code['\"]?\s*[:=]\s*['\"]?1301\b", str(exc), re.I))


class ResponseContractError(LLMJudgeError):
    """完整输出/合同重试已耗尽，需要用户处理，不属于可无限重试的网络故障。"""


_CLIENT_LOCK = threading.Lock()
_CLIENT = None  # 兼容旧调用方；客户端按配置分键缓存于 _CLIENTS
_CLIENTS: dict[tuple[str, str, str], object] = {}
_MODELS_CACHE: dict[tuple[str, str, str], dict] = {}
_MODELS_CACHE_TTL = 300.0  # 5 分钟
_STRUCTURED_OUTPUT_REJECTED: set[tuple] = set()
_TASK_CONFIG: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "pic_selecter_llm_task_config", default=None
)
_THREAD_CONFIG: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "pic_selecter_llm_thread_config", default=None
)

# 部分视觉模型「始终思考」，不接受 thinking.type=disabled，硬塞会直接 400
# （智谱 GLM-5.3-Flash 报错 1210：该模型始终思考，不支持关闭思考）。
# 这里按模型缓存能力探测结果：True = 可以关闭思考；False = 只能开着思考。
_THINKING_TOGGLE: dict[str, bool] = {}
_THINKING_TOGGLE_LOCK = threading.Lock()


def _is_thinking_unsupported(exc: Exception) -> bool:
    """判断异常是否为「该模型不支持关闭思考」。"""
    s = str(exc)
    return "1210" in s or "不支持关闭思考" in s or "始终思考" in s


def _structured_output_format(config, model, schema):
    if schema is None:
        return None, None
    key_id = hashlib.sha256((config.get("api_key") or "").encode()).hexdigest()
    key = (config.get("provider"), config.get("base_url"), key_id, model)
    cached = _MODELS_CACHE.get(key[:3], {})
    metadata = next((m for m in cached.get("data", []) if m.get("id") == model), {})
    supported = metadata.get("supported_parameters", [])
    if not isinstance(supported, list):
        return key, None
    with _CLIENT_LOCK:
        # 新配置未拉取模型元数据时，先试 JSON 模式；明确不支持时沿用现有一次回退与能力缓存。
        if not metadata and (*key, "json_object") not in _STRUCTURED_OUTPUT_REJECTED:
            return key, {"type":"json_object"}
        if "structured_outputs" in supported and (*key, "json_schema") not in _STRUCTURED_OUTPUT_REJECTED:
            return key, {"type":"json_schema", "json_schema":{"name":"photo_observation_v42", "strict":True, "schema":schema}}
        if "response_format" in supported and (*key, "json_object") not in _STRUCTURED_OUTPUT_REJECTED:
            return key, {"type":"json_object"}
    return key, None


def _is_output_format_unsupported(exc):
    if getattr(exc, "status_code", None) not in {400, 422}:
        return False
    message = (str(exc) + " " + str(getattr(exc, "body", ""))).lower()
    if any(s in message for s in ("invalid schema", "invalid json_schema", "invalid_json_schema", "schema is invalid")):
        return False
    return (any(s in message for s in ("response_format", "response format", "json_schema", "json schema", "json_object", "structured_outputs"))
            and any(s in message for s in ("not supported", "unsupported", "unknown", "unrecognized", "not allowed", "not permitted", "unexpected", "不支持", "不允许")))


class ImageSessionExpiredError(LLMJudgeError):
    """仅重建服务端图片上下文，保留本地已完成维度。"""


class ImageSizeTooSmallError(LLMJudgeError):
    """分类图片低于服务端明确要求的最小尺寸。"""


def _responses_once_raw(client, model, messages, base_max_tokens, *, request_timeout=None,
                        response_schema=None, previous_response_id=None):
    from types import SimpleNamespace
    from . import llm_runtime as runtime, task_statistics
    instructions=[]
    inputs=[]
    for message in messages:
        if message["role"]=="system":
            instructions.append(message["content"])
            continue
        contents=message["content"]
        if isinstance(contents,str):
            contents=[{"type":"text","text":contents}]
        converted=[]
        for item in contents:
            if item["type"]=="text":
                converted.append({"type":"input_text","text":item["text"]})
            elif item["type"]=="image_url":
                converted.append({"type":"input_image","image_url":item["image_url"]["url"]})
        inputs.append({"role":message["role"],"content":converted})
    kwargs=dict(model=model,input=inputs,instructions="\n".join(instructions),store=True,max_output_tokens=base_max_tokens)
    if previous_response_id:
        kwargs["previous_response_id"]=previous_response_id
    if request_timeout is not None:
        kwargs["timeout"]=request_timeout
    format_key,output_format=_structured_output_format(active_config(),model,response_schema)
    if output_format is not None:
        kwargs["text"]={"format":({"type":"json_schema",**output_format["json_schema"]}
                           if output_format["type"]=="json_schema" else output_format)}
    try:
        response=task_statistics.create(client,kwargs,getattr(runtime.LOCAL,"statistics_context",{}),
            getattr(runtime.LOCAL,"control",None),api="responses")
    except Exception as exc:
        if output_format is not None and _is_output_format_unsupported(exc):
            with _CLIENT_LOCK:
                _STRUCTURED_OUTPUT_REJECTED.add((*format_key,output_format["type"]))
            return _responses_once_raw(client,model,messages,base_max_tokens,request_timeout=request_timeout,
                response_schema=response_schema,previous_response_id=previous_response_id)
        raise
    status=getattr(response,"status",None)
    if status=="failed":
        raise LLMJudgeError("服务端图片会话请求失败："+safe_error(getattr(response,"error",None)))
    if status not in {"completed","incomplete"}:
        raise RequestConfigurationError("接口未返回完成的Responses响应，无法确认图片会话可用")
    refused=any(getattr(part,"type",None)=="refusal" for item in (getattr(response,"output",None) or [])
                for part in (getattr(item,"content",None) or []))
    finish="content_filter" if refused else "max_tokens" if status=="incomplete" else "stop"
    return SimpleNamespace(id=getattr(response,"id",None),usage=getattr(response,"usage",None),
        choices=[SimpleNamespace(message=SimpleNamespace(content=getattr(response,"output_text","") or ""),finish_reason=finish)])


def _chat_once_raw(client, model: str, messages: list, base_max_tokens: int = 384, *, request_timeout: float | None = None,
                   response_schema=None):
    """调用 chat.completions，自动适配「能否关闭思考」。

    - 可关闭思考（默认）：带 thinking=disabled，max_tokens 按原值（快、省）
    - 始终思考：去掉 thinking 参数，并把 max_tokens 放大，否则思考链会把
      token 预算吃光、content 返回空
    首次遇到 400「不支持关闭思考」时自动降级重试，并把结论缓存到
    _THINKING_TOGGLE，后续同一模型不再浪费一次失败请求。
    """
    cfg = active_config()
    config_id = f"{cfg.get('provider')}:{cfg.get('base_url')}:{model}"
    toggle = _THINKING_TOGGLE.get(config_id, True)
    send_thinking = toggle and supports_thinking_flag(cfg)
    kwargs = dict(model=model, messages=messages, temperature=0.0)
    if send_thinking:
        kwargs["max_tokens"] = base_max_tokens
        kwargs["extra_body"] = {"thinking": {"type": "disabled"}}
    elif toggle:
        kwargs["max_tokens"] = base_max_tokens
    else:
        kwargs["max_tokens"] = min(64000, max(base_max_tokens + 8192, 16384))
    if cfg.get("provider") == "zhipu" and model.lower() in {"glm-5.3", "glm-5.3-flash", "glm-5.3-flashx"}:
        # 官方声明这些型号强制思考；low 可避免默认 max 长时间占用答案额度。
        send_thinking = False
        kwargs.update(max_tokens=min(64000, base_max_tokens + 8192), reasoning_effort="low",
                      extra_body={"thinking": {"type": "enabled"}})
    if cfg.get("provider") == "openrouter":
        key_id = hashlib.sha256((cfg.get("api_key") or "").encode("utf-8")).hexdigest()
        cached = _MODELS_CACHE.get(("openrouter", cfg.get("base_url"), key_id), {})
        metadata = next((item for item in cached.get("data", []) if item.get("id") == model), {})
        if metadata.get("reasoning_mandatory"):
            kwargs["max_tokens"] = min(64000, max(base_max_tokens + 8192, 16384))
            efforts = metadata.get("reasoning_efforts") or []
            effort = next((item for item in ("minimal", "low", "medium", "high", "xhigh", "max") if item in efforts), None)
            if effort:
                kwargs["extra_body"] = {"reasoning": {"effort": effort}}
        else:
            # OpenRouter 的默认推理可能耗完评分预算；可关闭时优先完整 JSON。
            kwargs["extra_body"] = {"reasoning": {"enabled": False}}
    if request_timeout is not None:
        kwargs["timeout"] = request_timeout
    effort = cfg.get("reasoning_effort", "auto")
    if effort != "auto":
        if cfg.get("provider") == "openrouter":
            kwargs["extra_body"] = {"reasoning": {"enabled": False} if effort == "off" else {"effort": effort}}
        elif supports_thinking_flag(cfg):
            kwargs["extra_body"] = {"thinking": {"type": "disabled" if effort == "off" else "enabled"}}
            if effort != "off":
                kwargs["reasoning_effort"] = effort
        else:
            kwargs["reasoning_effort"] = "none" if effort == "off" else effort
    format_key, output_format = _structured_output_format(cfg, model, response_schema)
    if output_format is not None:
        kwargs["response_format"] = output_format
    try:
        from . import llm_runtime as runtime, task_statistics
        return task_statistics.create(client, kwargs, getattr(runtime.LOCAL, "statistics_context", {}),
                                      getattr(runtime.LOCAL, "control", None))
    except Exception as e:
        if output_format is not None and _is_output_format_unsupported(e):
            with _CLIENT_LOCK:
                _STRUCTURED_OUTPUT_REJECTED.add((*format_key, output_format["type"]))
            logger.info("llm_judge: %s 不支持 %s，回退输出格式并保留本地合同校验", model, output_format["type"])
            return _chat_once_raw(client, model, messages, base_max_tokens, request_timeout=request_timeout,
                                  response_schema=response_schema)
        if send_thinking and _is_thinking_unsupported(e):
            with _THINKING_TOGGLE_LOCK:
                _THINKING_TOGGLE[config_id] = False
            logger.info(
                "llm_judge: %s 不支持关闭思考，已切换为「始终思考」模式"
                "（max_tokens 自动放大）", model
            )
            return _chat_once_raw(client, model, messages, base_max_tokens, request_timeout=request_timeout,
                                  response_schema=response_schema)
        raise


class AuthenticationError(LLMJudgeError):
    """认证失败，停止任务及排队中的请求。"""


class ModelAccessError(AuthenticationError):
    """服务商限定调用来源或模型权限；沿用暂停交互供用户换模型。"""


def safe_error(exc):
    text = str(exc)
    keys = {os.getenv("ARK_API_KEY", "")}
    try:
        keys.add(active_config().get("api_key", ""))
    except Exception:
        pass
    for key in keys:
        if key:
            text = text.replace(key, "[密钥已隐藏]")
    from .public_errors import redact
    return redact(text)


SCORE_AUTO_RETRIES = 2
RATE_LIMIT_AUTO_RETRIES = 5
AUTH_BALANCE_AUTO_RETRIES = 2
RATE_LIMIT_RETRY_DELAYS = (2.0, 5.0, 10.0, 20.0, 30.0)
MAX_RETRY_DELAY = 120.0


def parse_retry_after(exc, now=None):
    """支持秒数和 HTTP 日期；忽略非法值，将服务端等待上限设为120秒。"""
    from datetime import timezone
    from email.utils import parsedate_to_datetime
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None:
        headers = getattr(exc, "headers", {})
    raw = next((v for k, v in (headers or {}).items() if str(k).lower() == "retry-after"), None)
    if raw is None:
        return None
    try:
        delay = float(raw)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(str(raw))
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            delay = date.timestamp() - (time.time() if now is None else now)
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(delay):
        return None
    return max(0.0, delay)


def retry_delay(attempt, error=None, base=None):
    import random
    base = RATE_LIMIT_RETRY_DELAYS[min(attempt, len(RATE_LIMIT_RETRY_DELAYS) - 1)] if base is None else base
    server = getattr(error, "retry_after", None) or 0.0
    return max(server, min(MAX_RETRY_DELAY, random.uniform(base * 0.75, base * 1.25)))


def retry_wait(delay, control=None):
    """有控制器时分片等待，停止和取消无需等待整个退避周期。"""
    from . import llm_runtime as runtime
    control = control or getattr(runtime.LOCAL, "control", None)
    if control is None:
        time.sleep(delay)
        return
    remaining = delay
    while remaining > 0:
        runtime.check_stopped(control)
        step = min(0.25, remaining)
        time.sleep(step)
        remaining -= step
    runtime.check_stopped(control)


def _is_truncated_response(meta: dict, content: str = "") -> bool:
    reason = (meta or {}).get("finish_reason")
    return reason in {"length", "max_tokens"} or not content.strip()


def _chat_once(client, model, messages, base_max_tokens=384, *, request_timeout=None,
               task_type="scoring", request_context=None, defer_rate_limit=False):
    from . import llm_runtime as runtime
    # 评分在解析循环复核；分组/选优在此复核，单层共享重试预算。
    auth_attempt = 0
    rate_attempt = 0
    control = getattr(runtime.LOCAL, "control", None)
    rate_limit = getattr(control, "rate_limit_retries", RATE_LIMIT_AUTO_RETRIES)
    while True:
        generation = control.generation if control else None
        try:
            return _chat_once_request(
                client, model, messages, base_max_tokens, request_timeout=request_timeout,
                task_type=task_type, request_context=request_context,
                defer_rate_limit=True)
        except (AuthenticationError, BalanceInsufficientError) as exc:
            if getattr(runtime.LOCAL,"shared_admitted",False) or task_type == "scoring" or auth_attempt >= AUTH_BALANCE_AUTO_RETRIES:
                if control and not getattr(runtime.LOCAL, "defer_failures", False):
                    control.authentication_failed(exc)
                raise
            auth_attempt += 1
            retry_wait(retry_delay(auth_attempt - 1, exc, base=2.0 * auth_attempt))
        except RateLimitError as exc:
            if getattr(runtime.LOCAL,"shared_admitted",False) or task_type == "scoring" or rate_attempt >= rate_limit:
                if control and not getattr(runtime.LOCAL, "defer_failures", False):
                    control.block(exc, control.generation)
                raise
            delay = retry_delay(rate_attempt, exc)
            if control:
                control.note_retry(exc, delay, generation=generation)
            retry_wait(delay)
            rate_attempt += 1


def _chat_once_request(client, model, messages, base_max_tokens=384, *, request_timeout=None,
                       task_type="scoring", request_context=None, defer_rate_limit=False, response_schema=None,
                       responses_mode=False, previous_response_id=None):
    from . import llm_runtime as runtime
    control = getattr(runtime.LOCAL, "control", None)
    if control:
        selected = control.gate()
        if not active_config().get("connection_id"):
            model = selected
    shared_owner = None
    managed = getattr(runtime.LOCAL, "shared_admitted", False)
    previous_admission = getattr(runtime.LOCAL, "admission", None)
    admission = getattr(runtime.LOCAL, "admission", None) if managed else None
    if admission:
        from . import scheduler_v2
        admission["request_timeout"] = request_timeout or 180
        if admission["model"] != model or admission["account"] != scheduler_v2.account_identity():
            raise LLMJudgeError("API或模型已切换，请求重新排队")
    while True:
        value = runtime.limiter(model, task_type, request_context)
        # 调度器已在提交线程前准入；不能在网络线程内再等第二个并发名额。
        if admission and managed:
            selected = control.gate() if control else model
            if selected != model and not active_config().get("connection_id"):
                raise LLMJudgeError("请求模型已切换，请求重新排队")
            observed = admission.get("in_flight_at_start", 1)
        else:
            from . import scheduler_v2
            shared_owner = (threading.get_ident(), time.monotonic_ns())
            shared_account = scheduler_v2.account_identity()
            admission = scheduler_v2.ticket_for(shared_account, model, dict(task_type=task_type, context=request_context,
                image_side=getattr(runtime.LOCAL, "statistics_image_side", None)))
            admission["request_timeout"] = request_timeout or 180
            cfg = active_config()
            if cfg.get("connection_id"):
                from . import provider_pool
                limits = provider_pool.quota_settings(cfg,provider_pool.load())
                admission.update(connection=cfg["connection_id"],max_concurrency=cfg.get("concurrency") or runtime.worker_ceiling(),
                    account_concurrency=limits["account_concurrency"],rpm=limits["account_rpm"],tpm=limits["account_tpm"])
            try:
                while True:
                    selected = control.gate() if control else model
                    checked = time.monotonic()
                    if admission.get("waiting_reason") in {"rate", "tokens", "cooldown"}:
                        admission["quota_wait_seconds"] += checked-admission.get("checked_at", checked)
                    admission["checked_at"] = checked
                    if selected != model or scheduler_v2.admit(shared_account, model, shared_owner, ticket=admission):
                        break
                    if admission.get("waiting_reason") == "oversized":
                        raise RequestConfigurationError("本次请求估计Token超过接口每分钟Token上限，请提高限额；进度已保留")
                    time.sleep(.1)
            except BaseException:
                scheduler_v2.forget(shared_owner)
                raise
            if selected != model:
                scheduler_v2.forget(shared_owner)
                shared_owner = None
                admission = None
                model = selected
                continue
            admission["queue_wait_seconds"] = max(0, time.monotonic()-admission["queued_at"])
            observed = admission["in_flight_at_start"]
            runtime.LOCAL.admission = admission
        break
    epoch = value._history_epoch
    generation = control.generation if control else None
    start = time.monotonic()
    record = {"model": model, "task_type": task_type,
              "context_id": runtime.identity(model, task_type, request_context),
              "concurrency": value.current_limit, "in_flight_at_start": observed,
              "timestamp": time.time()}
    cfg = active_config()
    record.update({k: cfg[k] for k in ("connection_id", "connection_name", "revision", "base_url", "provider") if k in cfg})
    if admission:
        record.update({key: admission.get(key) for key in
                       ("concurrency", "in_flight_at_start", "queue_wait_seconds", "quota_wait_seconds", "cooldown_wait_seconds", "retry_wait_seconds", "retry_attempt")})
        record["scheduler_version"] = 4
    shared_error = None
    statistics_previous = getattr(runtime.LOCAL, "statistics_context", {})
    runtime.LOCAL.statistics_context = {**record, "statistics_phase": getattr(runtime.LOCAL, "statistics_phase", None)}
    runtime.LOCAL.statistics_context["statistics_image_side"] = (
        getattr(runtime.LOCAL, "statistics_image_side", None) if task_type in {"classification_v42", "observation_v42"}
        else (request_context or {}).get("image_side") if isinstance(request_context, dict) else None)
    for field in ("image_layout", "image_size", "image_count"):
        runtime.LOCAL.statistics_context["statistics_"+field] = (
            getattr(runtime.LOCAL, "statistics_"+field, None) if task_type in {"classification_v42", "observation_v42"} else None)
    try:
        # CP19：拿到发送槽位后、发出前复核任务状态——已暂停、正在暂停（hold_new）或 generation 已变（用户改选模型）则不发送
        task_control = getattr(runtime.LOCAL, "control", None)
        invoked_generation = getattr(runtime.LOCAL, "invoke_generation", None)
        if task_control is not None and (getattr(task_control, "paused", False) or (task_control.holding_new() if hasattr(task_control, "holding_new") else False)
                                         or (invoked_generation is not None and task_control.generation != invoked_generation)):
            raise runtime.StaleRequest("任务已暂停或已切换模型，本请求未发送")
        output_kwargs = {"response_schema":response_schema} if response_schema is not None else {}
        if responses_mode:
            resp = _responses_once_raw(client,model,messages,base_max_tokens,request_timeout=request_timeout,
                previous_response_id=previous_response_id,**output_kwargs)
        else:
            resp = _chat_once_raw(client, model, messages, base_max_tokens, request_timeout=request_timeout, **output_kwargs)
        if any(getattr(choice, "finish_reason", None) == "content_filter" for choice in resp.choices):
            raise ContentRejectedError("服务商内容审核拒绝，未获得有效结果")
        usage = getattr(resp, "usage", None)
        usage = usage.model_dump() if hasattr(usage, "model_dump") else (usage if isinstance(usage, dict) else {})
        record.update(request_id=getattr(resp, "id", None),
                      finish_reason=getattr(resp.choices[0], "finish_reason", None), usage=usage)
        runtime.LOCAL.last_response = dict(record)
        value.on_success()
        runtime.remember(value, success=True, observed=observed, epoch=epoch)
        if control:
            control.clear_retry()
        return resp
    except Exception as exc:
        record["error"] = safe_error(exc)
        if isinstance(exc, runtime.TaskStopped):
            raise
        try:
            status_code = int(getattr(exc, "status_code", 0) or 0)
        except (ValueError, TypeError):
            status_code = 0
        session_error=(str(exc)+" "+str(getattr(exc,"body",""))).lower()
        if responses_mode and previous_response_id and status_code in {400,404,410} and any(
                term in session_error for term in ("previous_response", "response_id", "response not found", "response_not_found", "expired", "已过期", "已失效")):
            error = ImageSessionExpiredError("服务端图片会话已失效，需要重新建立图片上下文")
        elif responses_mode and status_code in {404,405,501}:
            error = RequestConfigurationError("当前接口未能提供Responses图片会话；分类与成功维度已保存，请使用支持图像及previous_response_id的接口。不会改为逐维重复上传。")
        elif task_type=="classification_v42" and status_code in {400,422} and any(
                term in session_error for term in ("image", "图片", "图像")) and any(
                term in session_error for term in ("too small", "minimum", "min_width", "min_height", "at least", "过小", "最小", "至少")):
            error = ImageSizeTooSmallError("分类图小于服务端最低尺寸要求："+safe_error(exc))
        elif isinstance(exc, ContentRejectedError) or _is_content_rejected_exc(exc):
            error = ContentRejectedError("服务商内容审核拒绝：" + safe_error(exc))
        elif "agentic harness" in str(exc).lower():
            error = ModelAccessError("该模型仅限服务商指定的智能体平台使用，当前应用无访问权限；请在弹窗中选择其他视觉模型。")
        elif _is_balance_insufficient_exc(exc):
            error = BalanceInsufficientError("API 余额不足或无可用资源包，请充值或选择可用模型")
        elif status_code == 403 and _is_authentication_exc(exc) and any(term in session_error for term in ("model", "模型")):
            error = ModelAccessError("当前模型权限不足，请选择有权限的视觉模型："+safe_error(exc))
        elif _is_authentication_exc(exc):
            error = AuthenticationError("API 返回 401：密钥无效。" if status_code == 401
                                        else "API 认证失败，请检查密钥或选择可用模型")
        elif _is_rate_limit_exc(exc):
            value.on_rate_limit()
            runtime.remember(value)
            error = RateLimitError("当前模型限流：" + safe_error(exc))
        elif isinstance(exc, RequestConfigurationError) or (400 <= status_code < 500 and status_code not in {408, 409, 425, 429}):
            error = RequestConfigurationError("当前 API 配置无法完成请求，请检查网址、模型和请求参数：" + safe_error(exc))
        else:
            error = LLMJudgeError("当前模型请求失败：" + safe_error(exc))
        error.retry_after = parse_retry_after(exc)
        error.transient = request_error_kind(error) == "retry" and (isinstance(error, RateLimitError) or status_code in {408, 409, 425, 500, 502, 503, 504} or "timeout" in type(exc).__name__.lower() or "connection" in type(exc).__name__.lower())
        shared_error = error
        if control and not getattr(runtime.LOCAL, "shared_admitted", False):
            control.note_retry(error, max(error.retry_after or 0, 10 if isinstance(error, RateLimitError) else 2), generation=generation)
        if control and not defer_rate_limit and not getattr(runtime.LOCAL, "defer_failures", False):
            if isinstance(error, (AuthenticationError, BalanceInsufficientError)):
                if not getattr(runtime.LOCAL, "defer_failures", False):
                    control.authentication_failed(error)
            else:
                control.block(error, generation)
        raise error from None
    finally:
        record["elapsed_seconds"] = round(time.monotonic() - start, 3)
        runtime.LOCAL.last_response = dict(record)
        runtime.telemetry(record)
        runtime.LOCAL.statistics_context = statistics_previous
        if shared_owner is not None:
            try:
                scheduler_v2.leave(shared_account, model, shared_error, started=start, ticket=admission)
            finally:
                scheduler_v2.forget(shared_owner)
                runtime.LOCAL.admission = previous_admission


# ============================================================
# 自适应并发限速器：
# - 起始 _INITIAL（默认 10），上限 _MAX_LIMIT（默认 20）
# - 触发 429 / rate-limit 错误 → 限并发减半（最低 1）
# - 连续成功且距上次 429 ≥ 10s → 每 30 次成功 +1（直到上限）
# ============================================================

class _AdaptiveLimiter:
    """基于 condition variable 的可动态调整并发数限速器。"""

    def __init__(self, initial: int, max_limit: int, min_limit: int = 1):
        self._cond = threading.Condition()
        self._in_flight = 0
        self._limit = max(min_limit, min(initial, max_limit))
        self._min = min_limit
        self._max = max_limit
        self._last_429 = 0.0
        self._success_since_429 = 0
        self._scale_up_every = 30           # 30 次成功 +1
        self._cool_down_seconds = 10.0      # 距上次 429 至少 10 秒才扩容

    def acquire(self) -> int:
        with self._cond:
            while self._in_flight >= self._limit:
                self._cond.wait()
            self._in_flight += 1
            return self._in_flight

    def release(self) -> None:
        with self._cond:
            self._in_flight -= 1
            self._cond.notify_all()

    def set_probe_limit(self, limit: int) -> None:
        with self._cond:
            self._limit = max(self._min, min(int(limit), self._max))
            self._cond.notify_all()

    def on_rate_limit(self) -> None:
        """触发 429 → 减半（最低 _min）。"""
        with self._cond:
            self._last_429 = time.time()
            self._success_since_429 = 0
            old = self._limit
            new = max(self._min, self._limit // 2)
            if new < old:
                self._limit = new
                logger.warning(
                    f"llm_judge: 触发限流 429 → 并发 {old} → {new}"
                )

    def on_success(self) -> None:
        """成功一次。够稳定且久没出 429 → 扩容。"""
        with self._cond:
            self._success_since_429 += 1
            if (self._success_since_429 >= self._scale_up_every
                    and self._limit < self._max
                    and (time.time() - self._last_429) > self._cool_down_seconds):
                old = self._limit
                self._limit = min(self._max, self._limit + 1)
                self._success_since_429 = 0
                logger.info(
                    f"llm_judge: 稳定 {self._scale_up_every} 次 → 并发 {old} → {self._limit}"
                )
                self._cond.notify()  # 唤醒一个等候者占用新增名额

    @property
    def current_limit(self) -> int:
        with self._cond:
            return self._limit


def current_concurrency(model=None, task_type="scoring") -> int:
    """诊断实际使用的模型与任务类型限速器。"""
    from .llm_runtime import limiter
    return limiter(model or os.getenv("ARK_MODEL", "glm-4.6v-flash"), task_type).current_limit


def active_config() -> dict:
    """单次请求覆盖优先，其次为任务快照，最后读取环境变量。"""
    from . import llm_config

    config = _THREAD_CONFIG.get() or _TASK_CONFIG.get()
    if config:
        return dict(config)
    with llm_config.CONFIG_LOCK:
        base_url = (os.getenv("ARK_BASE_URL") or "").strip() or DEFAULT_BASE_URL
        provider = (os.getenv("PIC_SELECTER_LLM_PROVIDER") or "").strip().lower()
        if provider not in llm_config.PROVIDERS:
            provider = llm_config.detect_provider(base_url)
        return {
            "provider": provider,
            "base_url": base_url,
            "api_key": (os.getenv("ARK_API_KEY") or "").strip(),
        }


def set_task_config(config: Optional[dict]):
    """Set this task's isolated provider snapshot; return token for reset."""
    return _TASK_CONFIG.set(dict(config) if config else None)


def reset_task_config(token) -> None:
    _TASK_CONFIG.reset(token)


def set_thread_config(config: Optional[dict]):
    return _THREAD_CONFIG.set(dict(config) if config else None)


def reset_thread_config(token) -> None:
    _THREAD_CONFIG.reset(token)


def reset_clients() -> None:
    global _CLIENT
    with _CLIENT_LOCK:
        _CLIENT = None
        _CLIENTS.clear()
        _STRUCTURED_OUTPUT_REJECTED.clear()
    _MODELS_CACHE.clear()


def supports_thinking_flag(config: Optional[dict] = None) -> bool:
    from . import llm_config

    cfg = config or active_config()
    provider = cfg.get("provider") or llm_config.detect_provider(cfg.get("base_url", ""))
    return bool(llm_config.PROVIDERS.get(provider, {}).get("thinking", False))


def _api_key() -> str:
    key = (active_config().get("api_key") or "").strip()
    if not key:
        provider = active_config().get("provider") or "LLM"
        raise AuthenticationError(f"{provider} 服务商未设置 API Key，请在模型设置中配置 Key / token 后重试")
    return key


def _client():
    cfg = active_config()
    key = _api_key()
    base_url = cfg.get("base_url") or DEFAULT_BASE_URL
    provider = cfg.get("provider") or "custom"
    cache_key = (provider, base_url, hashlib.sha256(key.encode("utf-8")).hexdigest())
    client = _CLIENTS.get(cache_key)
    if client is not None:
        return client
    with _CLIENT_LOCK:
        client = _CLIENTS.get(cache_key)
        if client is not None:
            return client
        try:
            from openai import OpenAI
        except ImportError as e:
            raise RequestConfigurationError(
                f"openai SDK 未安装：{e}。请 pip install openai>=1.40"
            ) from e
        kwargs = dict(
            api_key=key,
            base_url=base_url,
            timeout=float(os.getenv("ARK_TIMEOUT", "30")),
            max_retries=0,
        )
        # 模型发现也使用此客户端；禁止重定向携带凭据离开用户填写的接口。
        from openai import DefaultHttpxClient
        kwargs["http_client"] = DefaultHttpxClient(follow_redirects=False)
        if provider == "openrouter":
            kwargs["default_headers"] = {"X-Title": "Shiguang"}
        client = OpenAI(**kwargs)
        _CLIENTS[cache_key] = client
        logger.info("llm_judge: 客户端初始化，provider=%s base_url=%s", provider, base_url)
        return client


def _tier_of(model_id: str) -> str:
    """根据 model_id 推断 tier。"""
    mid = model_id.lower()
    if "pro" in mid:
        return "pro"
    if "lite" in mid:
        return "lite"
    if "mini" in mid or "flash" in mid:
        return "mini"
    return "other"


def _model_value(model, name, default=None):
    if isinstance(model, dict):
        return model.get(name, default)
    value = getattr(model, name, default)
    if value is not default:
        return value
    extra = getattr(model, "model_extra", None) or {}
    return extra.get(name, default) if isinstance(extra, dict) else default


class ModelCatalogUnavailable(LLMJudgeError):
    """接口未实现模型目录；允许用户明确填写模型 ID。"""


def _photo_models(models):
    return [item for item in models if item.get("vision") != "unsupported"]


def _modality_support(values, target):
    if not isinstance(values, list) or not values or not all(isinstance(v, str) and v.strip() for v in values):
        return "unknown"
    aliases = {"image_url": "image", "input_image": "image", "output_text": "text"}
    kinds = {aliases.get(v.strip().lower(), v.strip().lower()) for v in values}
    if target in kinds:
        return "supported"
    return "unsupported" if kinds <= {"text", "image", "audio", "video", "file"} else "unknown"


def _catalog_modality(model, architecture, field, target):
    # 空字段可回退到另一层元数据；两层互相矛盾时交给实测。
    states = {_modality_support(value, target) for value in
              (architecture.get(field), _model_value(model, field))} - {"unknown"}
    return next(iter(states)) if len(states) == 1 else "unknown"


def _with_image_probes(models, config):
    from . import llm_config
    probes = llm_config.image_probe_results(config)
    result = []
    for model in models:
        item = dict(model)
        tested = probes.get(item["id"])
        item["image_verified"] = bool(tested)
        item["scoring_status"] = "unverified"
        if tested:
            item.update(vision="supported", image_verified_at=tested["at"], vision_source="image_json_probe")
            status = "图片实测通过 · 评分待验证"
        else:
            item["vision_source"] = "catalog"
            status = {"supported": "目录声明支持图片 · 评分待验证",
                      "unsupported": item.get("catalog_notice", "目录声明不支持 · 可测试验证"),
                      "unknown": "图片能力待验证"}[item.get("vision", "unknown")]
        item["label"] = f'{item.get("label_base", item["id"])} · {status}'
        result.append(item)
    return result


def _models_with_candidates(models, config):
    """目录可能漏项；历史预设不等于权限或图片能力验证。"""
    from . import llm_config
    seen = {item["id"].lower() for item in models}
    extras = []
    official = llm_config.PROVIDERS["zhipu"]["base_url"]
    presets = _ZHIPU_VISION_PRESETS if config.get("base_url", "").rstrip("/") == official else ()
    for model, source in [(mid, "preset") for mid in presets] + [
            (mid, "manual") for mid in llm_config.image_probe_results(config)]:
        if model.lower() in seen:
            continue
        seen.add(model.lower())
        origin = "历史预设" if source == "preset" else "手动添加"
        extras.append({"id": model, "tier": _tier_of(model), "source": source,
                       "label_base": f"{model} · {origin}", "vision": "unknown",
                       "catalog_vision": "unknown", "verified": False})
    return _with_image_probes(extras + models, config)


def list_models(force: bool = False, include_all: bool = False) -> list[dict]:
    """缓存接口实际返回的完整目录；照片入口排除明确不支持图片的模型。"""
    cfg = active_config()
    provider = cfg.get("provider") or "custom"
    base_url = cfg.get("base_url") or DEFAULT_BASE_URL
    identity = hashlib.sha256((cfg.get("api_key") or "").encode("utf-8")).hexdigest()
    cache_key = (provider, base_url, identity)
    now = time.time()
    cached = _MODELS_CACHE.get(cache_key)
    if not force and cached and now - cached["at"] < _MODELS_CACHE_TTL:
        models = _models_with_candidates(cached["data"], cfg)
        return models if include_all else _photo_models(models)

    page_count = 0
    try:
        client = _client()
        resp = client.models.list()
        raw_models, page_count, cursors = [], 0, set()
        while True:
            raw_models.extend(getattr(resp, "data", []) or [])
            page_count += 1
            cursor_page = _model_value(resp, "has_more") is True
            sdk_page = callable(getattr(resp, "has_next_page", None)) and resp.has_next_page()
            if not cursor_page and not sdk_page:
                break
            if page_count >= 100:
                raise LLMJudgeError("模型目录分页超过 100 页，未返回不完整列表，请缩小服务商目录")
            # OpenAI 的 /models 页面本身不翻页；兼容返回 has_more/last_id 的网关。
            if cursor_page:
                cursor = _model_value(resp, "last_id")
                if not cursor and getattr(resp, "data", None):
                    cursor = _model_value(resp.data[-1], "id")
                if not cursor or cursor in cursors:
                    raise LLMJudgeError("模型目录分页游标无效，未保存不完整列表")
                cursors.add(cursor)
                resp = client.models.list(extra_query={"after": cursor})
                continue
            info = resp.next_page_info() if callable(getattr(resp, "next_page_info", None)) else None
            if info and getattr(info, "url", None):
                from urllib.parse import urlsplit, urljoin
                target, origin = urlsplit(urljoin(base_url + "/", str(info.url))), urlsplit(base_url)
                if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
                    raise LLMJudgeError("模型目录跳转到其他来源，已停止请求")
            resp = resp.get_next_page()
    except LLMJudgeError:
        raise
    except Exception as e:
        if _is_balance_insufficient_exc(e):
            raise BalanceInsufficientError("API 余额或额度不足：" + safe_error(e)) from None
        if _is_authentication_exc(e):
            raise AuthenticationError("API 认证或权限异常：" + safe_error(e)) from None
        if page_count == 0 and getattr(e, "status_code", None) in {404, 405, 501}:
            models = _models_with_candidates([], cfg)
            if models:
                return models if include_all else _photo_models(models)
            raise ModelCatalogUnavailable("该接口未提供模型列表，请手动填写模型 ID；保存不代表已验证调用权限") from None
        raise LLMJudgeError(f"调用 {provider} /models 失败：{type(e).__name__}: {safe_error(e)}") from None

    out: list[dict] = []
    seen = set()
    for model in raw_models:
        model_id = str(_model_value(model, "id", "") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        architecture = _model_value(model, "architecture", {}) or {}
        architecture = architecture if isinstance(architecture, dict) else {}
        vision = _catalog_modality(model, architecture, "input_modalities", "image")
        outputs = _catalog_modality(model, architecture, "output_modalities", "text")
        notice = "目录声明不接收图片 · 可测试验证"
        if outputs == "unsupported":
            vision = "unsupported"
            notice = "目录声明不输出文字 · 可测试验证"
        # 名称不足以证明能力；无元数据的服务商保持待验证。

        context = _model_value(model, "context_length")
        pricing = _model_value(model, "pricing", {}) or {}
        free = False
        if provider == "openrouter" and isinstance(pricing, dict):
            try:
                free = float(pricing.get("prompt", 1)) == 0 and float(pricing.get("completion", 1)) == 0
            except (TypeError, ValueError):
                free = False
        tier = "free" if free else _tier_of(model_id)
        label = model_id
        if free:
            label += " · 免费"
        if model_id == "thinkingmachines/inkling:free":
            label += " · 仅限指定智能体平台"
        if isinstance(context, (int, float)) and context > 0:
            label += f" · {context / 1_000_000:g}M context" if context >= 1_000_000 else f" · {context // 1000}K context"
        reasoning = _model_value(model, "reasoning", {}) or {}
        if not isinstance(reasoning, dict):
            reasoning = {}
        top_provider = _model_value(model, "top_provider", {}) or {}
        output_limit = _model_value(model, "max_output_tokens")
        if not output_limit and isinstance(top_provider, dict):
            output_limit = top_provider.get("max_completion_tokens")
        out.append({"id": model_id, "tier": tier, "label_base": label,
                    "context": context, "free": free,
                    "vision": vision, "source": "catalog", "verified": False,
                    "catalog_vision": vision, "catalog_notice": notice,
                    "max_output_tokens": output_limit,
                    "supported_parameters": _model_value(model, "supported_parameters", []) or [],
                    "reasoning_mandatory": bool(reasoning.get("mandatory", False)),
                    "reasoning_efforts": reasoning.get("supported_efforts") or []})

    tier_order = {"free": -1, "pro": 0, "lite": 1, "mini": 2, "other": 3}
    out.sort(key=lambda item: (tier_order.get(item["tier"], 9), item["id"]))

    if not out:
        logger.warning("llm_judge: %s /models 未返回可用视觉模型", provider)
    _MODELS_CACHE[cache_key] = {"at": now, "data": list(out)}
    models = _models_with_candidates(out, cfg)
    return models if include_all else _photo_models(models)


def require_llm_capabilities() -> None:
    """启动时检查目录；无目录的接口允许用户明确选择的模型进入实际调用校验。"""
    _api_key()  # 抛 LLMJudgeError 如未设
    if active_config().get("provider_pool"):
        return  # 接口访问故障交给分发器隔离，不以首个接口的目录决定全任务能否运行。
    selected = active_config().get("model")
    try:
        models = list_models()
    except ModelCatalogUnavailable:
        if not selected:
            raise
        logger.info("LLM 接口未提供目录，使用任务明确指定的模型；调用能力待验证")
        return
    except LLMJudgeError:
        raise
    except Exception as e:
        raise LLMJudgeError(f"Ark 连通性校验失败：{type(e).__name__}: {e}") from e
    if not models:
        if selected and not list_models(include_all=True):
            return
        raise RequestConfigurationError("当前服务商账号没有可用的视觉模型，请检查服务商、API Key 与模型权限")
    if selected and selected not in {item["id"] for item in models}:
        raise RequestConfigurationError("任务所选模型不在当前照片模型目录中，请在模型设置中重新选择")
    logger.info("llm_judge: 服务商校验通过，%d 个视觉模型可用", len(models))


def _image_to_data_url(
    pil_img: Image.Image,
    max_side: int = 896,
    max_bytes: int = 512 * 1024,
) -> str:
    """PIL → JPEG base64 data URL。

    类微信朋友圈策略：长边 ≤ max_side、原始字节 ≤ max_bytes（默认 1MB）。
    大图上传超时是 LLM 调用卡死的主因，硬卡尺寸 + 大小让请求稳定快速。

    压缩策略（按效果排序，先动质量再缩边）：
    1. 长边超 max_side 先 LANCZOS 缩到 max_side
    2. JPEG 质量梯度下探：85→75→65→55→45，找到第一个 ≤ max_bytes 的档
    3. 仍超限（极少见，比如巨幅高细节图）→ 每轮缩边 20%，质量定 55
    4. JPEG 参数：progressive + optimize + 4:2:0 子采样（人眼对色度不敏感）
    """
    img = pil_img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), _LANCZOS)

    def _encode(im: Image.Image, q: int) -> io.BytesIO:
        b = io.BytesIO()
        im.save(b, format="JPEG", quality=q, optimize=True, progressive=True, subsampling=2)
        return b

    buf = _encode(img, 85)
    for q in (75, 65, 55, 45):
        if buf.tell() <= max_bytes:
            break
        buf = _encode(img, q)

    # 兜底：依然超限就缩边再压（每轮 -20%，下限 480px 长边）
    while buf.tell() > max_bytes and max(img.size) > 480:
        new_max = int(max(img.size) * 0.8)
        scale = new_max / max(img.size)
        img = img.resize(
            (max(1, int(img.size[0] * scale)), max(1, int(img.size[1] * scale))),
            _LANCZOS,
        )
        buf = _encode(img, 55)

    raw = buf.getvalue()
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:image/jpeg;base64,{b64}", len(raw), img.size


def _is_rate_limit_exc(exc: BaseException) -> bool:
    """判定是否是限流类错误（不含余额不足）。

    openai SDK 在 429 时抛 RateLimitError；其他 Ark 自定义信息也可能
    带 'rate limit' / 'quota' / 'qps' / 'tpm' 等关键词。
    """
    if _is_balance_insufficient_exc(exc) or _is_authentication_exc(exc):
        return False
    try:
        import openai
        if isinstance(exc, openai.RateLimitError):
            return True
    except Exception:
        pass
    # status_code 兜底
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status == 429 or str(status) == "429":
        return True
    msg = str(exc).lower()
    # 余额不足属于不可恢复错误，不算普通限流
    if any(k in msg for k in ("余额不足", "无可用资源包", "请充值")):
        return False
    return any(k in msg for k in (
        "rate limit", "rate_limit", "rate-limit",
        "quota", "qps", "tpm", "rpm",
        "too many requests", "429",
    ))


def _provider_error_codes(exc):
    pending = [getattr(exc, "body", None)]
    codes = set()
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            codes.update(str(value[key]).lower() for key in ("code", "type") if key in value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return codes


def _is_authentication_exc(exc: BaseException) -> bool:
    if isinstance(exc, AuthenticationError) or str(getattr(exc, "status_code", "")) == "401":
        return True
    if _provider_error_codes(exc) & {"invalid_api_key", "authentication_error", "permission_denied", "access_denied"}:
        return True
    # 403 也可能来自网关/内容审核，必须有账户或权限证据才能弹窗。
    return any(x in str(exc).lower() for x in (
        "invalid api key", "invalid_api_key", "unauthorized", "authentication",
        "permission_denied", "permission denied", "access_denied", "access denied",
        "认证失败", "api key不正确", "密钥无效", "密钥过期", "没有权限", "无访问权限", "权限不足"))


def _is_balance_insufficient_exc(exc: BaseException) -> bool:
    """判定是否是余额不足类错误（不可恢复，不应重试）。"""
    msg = str(exc).lower()
    # 智谱 GLM 错误码 1113：余额不足或无可用资源包
    if isinstance(exc, BalanceInsufficientError) or _provider_error_codes(exc) & {
            "1113", "insufficient_quota", "insufficient_balance", "insufficient_funds",
            "billing_hard_limit_reached", "billing_not_active", "credit_balance_too_low"}:
        return True
    if any(k in msg for k in ("余额不足", "无可用资源包", "请充值", "1113", "insufficient_quota")): 
        return True
    # 其他平台可能的余额错误关键词
    if any(k in msg for k in ("insufficient quota", "out of credits", "balance insufficient",
            "insufficient credits", "insufficient balance", "not enough credits",
            "credit balance is too low", "payment required", "账户欠费", "额度已耗尽")):
        return True
    return False


class BalanceInsufficientError(LLMJudgeError):
    """余额不足错误（不可恢复，需要用户充值）。"""
    pass


_COMPARE_PROMPT = """
你是一位专业摄影师，正在帮用户从两张照片中选出构图更好的一张。

请从以下维度综合判断：
1. 构图：主体位置、地平线/水平线、留白、透视、画面平衡、裁切是否舒服
2. 主体：主体清晰度、姿态/表情自然度、主体是否突出
3. 光线与曝光：光影层次、对比度、是否过曝/欠曝、氛围感
4. 背景：是否杂乱、是否有干扰元素、虚化/处理是否得当

两张图来自同一组相似照片（可能同机位同场景），请选出整体更出彩的一张。
如果两张实在难分高下，可以判 tie，但请尽量给出明确选择。

【输出格式】只输出一行 JSON，不要 markdown 代码块、不要任何前后文字：
{"winner":"left"或"right"或"tie", "reason":"≤15字，指出左图或右图胜出的具体构图/光线/主体原因"}
"""


def compare_images(pil_left: Image.Image, pil_right: Image.Image, model: str) -> dict:
    """两张图 PK，让 LLM 从构图/主体/光线维度选出更好的。

    成功返回 {"winner": "left"|"right"|"tie", "reason": str}。
    失败抛 LLMJudgeError / RateLimitError。
    """
    if not model:
        raise LLMJudgeError("compare_images: 必须传入 model")

    client = _client()
    url_left, _, size_left = _image_to_data_url(pil_left, max_bytes=384 * 1024)
    url_right, _, size_right = _image_to_data_url(pil_right, max_bytes=384 * 1024)

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "【左图】"},
                {"type": "image_url", "image_url": {"url": url_left}},
                {"type": "text", "text": "【右图】"},
                {"type": "image_url", "image_url": {"url": url_right}},
                {"type": "text", "text": _COMPARE_PROMPT},
            ],
        }
    ]

    resp = _chat_once(client, model, messages, base_max_tokens=256, task_type="comparison")
    obj = _parse_json_line(resp.choices[0].message.content or "")
    winner = str(obj.get("winner", "")).lower().strip()
    if winner not in {"left", "right", "tie"}:
        raise LLMJudgeError("比较结果 winner 非法")
    return {"winner": winner, "reason": str(obj.get("reason") or "构图更优")[:40]}


def judge_image(pil_img: Image.Image, model: str,
                strength: str = "standard") -> dict:
    """对单张图调 LLM 拿初筛判定。

    strength: "standard"（默认，温和）/ "advanced"（严苛）→ 路由到不同 prompt。

    成功返回 {"verdict": "pass"|"reject", "reason": str}。
    任何失败（网络、5xx、429 重试耗尽、JSON 解析失败、verdict 非法）→ 抛 LLMJudgeError。

    请求失败由调用方任务控制处理，不自动切换模型。
    """
    if not model:
        raise LLMJudgeError("judge_image: 必须传入 model（从 list_models() 选）")

    client = _client()
    data_url, img_bytes, img_size = _image_to_data_url(pil_img)
    prompt_text = _prompt_for(strength)

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": data_url}},
                {"type": "text", "text": prompt_text},
            ],
        }
    ]

    resp = _chat_once(client, model, messages, base_max_tokens=384, task_type="prescreen")
    obj = _parse_json_line(resp.choices[0].message.content or "")
    verdict = str(obj.get("verdict", "")).lower().strip()
    if verdict not in {"pass", "reject"}:
        raise LLMJudgeError("初筛结果 verdict 非法")
    reason = str(obj.get("reason") or ("表情自然、技术稳" if verdict == "pass" else "AI 判定为废片"))
    return {"verdict": verdict, "reason": reason[:40]}


def _default_fallback_models(primary: str) -> list[str]:
    """模型切换必须由任务弹窗确认，环境变量不能代替确认。"""
    return []


def judge_image_with_fallback(pil_img, model, strength="standard", fallback_models=None):
    return judge_image(pil_img, model, strength=strength)


def compare_images_with_fallback(pil_left, pil_right, model, fallback_models=None):
    return compare_images(pil_left, pil_right, model)


# ============================================================
# 土豪模式 v2：三阶段 LLM 流程
#   阶段1  group_images  —— 小图 3×3 网格，LLM 识别重复/连拍/同场景组
#   阶段1b pick_best     —— 组内网格，LLM 直接选最佳（用户可在复核页推翻）
#   阶段2  score_image   —— 512px 逐张量化评分（0-100 → 0-4 星，RAW 宽松）
# ============================================================

GRID_COLS = 3
GRID_CELL = 256
SCORE_GRID_CELL = 512
GRID_GAP = 10
GRID_BATCH = 9
SCORE_IMAGE_SIDE = 512


def _cover_thumb(im: Image.Image, size: int) -> Image.Image:
    """居中裁剪为正方形并缩放到 size×size。"""
    im = im.convert("RGB")
    w, h = im.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    im = im.crop((left, top, left + side, top + side))
    return im.resize((size, size), _LANCZOS)


def _fit_thumb(im: Image.Image, size: int, bg=(245, 244, 242)) -> Image.Image:
    """整图等比缩放到 size×size 格子内（letterbox 留白），不裁掉画面。
    分组/选最佳需要看到完整构图，不能用 cover 裁剪。"""
    from PIL import Image
    im = im.convert("RGB")
    w, h = im.size
    scale = min(size / w, size / h)
    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
    im = im.resize((nw, nh), _LANCZOS)
    tile = Image.new("RGB", (size, size), bg)
    tile.paste(im, ((size - nw) // 2, (size - nh) // 2))
    return tile


def _grid_font(size: int = 42):
    for p in (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ):
        try:
            from PIL import ImageFont
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    from PIL import ImageFont
    return ImageFont.load_default()


def build_grid_image(images: list, cell: int = GRID_CELL, cols: int | None = None) -> Image.Image:
    """把 N(≤9) 张图拼成网格；完整 cell×cell 照片区下追加独立编号条。"""
    from PIL import Image, ImageDraw
    n = len(images)
    if n == 0:
        raise ValueError("build_grid_image: images 为空")
    cols = int(cols or GRID_COLS)
    if cols not in (1, 2, 3):
        raise ValueError("build_grid_image: cols 必须是 1、2 或 3")
    if n > cols * cols:
        raise ValueError(f"build_grid_image: {cols}x{cols} 网格最多 {cols * cols} 张")
    rows = (n + cols - 1) // cols
    gap = GRID_GAP
    W = cols * cell + (cols + 1) * gap
    strip = max(32, cell // 10)
    H = rows * (cell + strip) + (rows + 1) * gap
    canvas = Image.new("RGB", (W, H), (238, 236, 232))
    draw = ImageDraw.Draw(canvas)
    font = _grid_font(max(20, strip * 2 // 3))
    for i, im in enumerate(images[:9]):
        r, c = divmod(i, cols)
        x = gap + c * (cell + gap)
        y = gap + r * (cell + strip + gap)
        thumb = _fit_thumb(im, cell)
        canvas.paste(thumb, (x, y))
        # 编号条追加在照片下方，保留完整 cell×cell 照片区域。
        label = str(i + 1)
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.rectangle((x, y + cell, x + cell - 1, y + cell + strip - 1), fill=(28, 28, 28))
        draw.text((x + (cell - tw) / 2 - bbox[0], y + cell + (strip - th) / 2 - bbox[1]),
                  label, fill=(255, 255, 255), font=font)
    return canvas


def grid_layout_hint(count, cols, cell):
    rows = (count + cols - 1) // cols
    return (f"\n【当前实际布局】{rows} 行 × {cols} 列，共 {count} 张有效照片；"
            f"照片区域每格 {cell}×{cell}px，编号位于各照片下方独立深色条，"
            f"有效编号仅 1~{count}，按从左到右、从上到下排列；空格不评分。")


GROUP_PROMPT = """你是照片分组助手。这是最多 9 张照片按 3×3 排列的网格图，每张照片下方的独立深色编号条标有编号 1~9。

【编号规则】编号严格按从上到下、从左到右的顺序排列：
- 第 1 行：① 左上、② 中上、③ 右上
- 第 2 行：④ 左中、⑤ 正中、⑥ 右中
- 第 3 行：⑦ 左下、⑧ 中下、⑨ 右下
不要按其他顺序理解编号。

任务：找出哪些照片是「重复 / 连拍 / 同场景」组——即同一地点、同一主体、短时间内连续拍下、需要互相 PK 只留一张的照片。

分组标准：
- 主体与场景高度相似（同角度同主体的连拍、同一场景的不同瞬间）→ 归为一组
- 只是在同一个景点但角度/构图/主体姿态明显不同 → 不算同组
- 与其他照片都不相似的 → 放进 singles
- 无法确认同一主体和相近取景时，宁可放进 singles；哈希相似不构成分组依据
- 每组至少 2 张；每个编号只能出现一次，编号范围 1~9，不得遗漏、不得重复

只输出一行 JSON，不要 markdown、不要解释：
{"groups":[{"members":[1,2,3]}], "singles":[4,5,6,7,8,9]}
没有重复组时 groups 为空数组；全是重复时 singles 为空数组。"""


# 分组严格度：在标准分组提示后追加一句，改变"多像才算重复"的口径
GROUP_STRICTNESS_HINT = {
    "loose": (
        "\n\n【分组从宽】本次只要是同一地点、同一主体、短时间内连续拍的照片，"
        "哪怕角度或构图略有差别，也尽量归为同组让它们 PK，宁可多分组、不漏掉重复。"
    ),
    "strict": (
        "\n\n【分组从严】只有取景几乎雷同、仅存在轻微位移 / 曝光 / 瞬间差异的照片才算同组；"
        "只要构图、景别、主体姿态有明显差别，即使在同一场景也列为独照，宁缺毋滥。"
    ),
}

# 评分时的题材偏好：在标准评分提示后追加一句，引导模型按该题材审美权衡
GENRE_HINT_TEXT = {
    "人像": "本次以人像为主，重点看表情神态、眼神、对焦是否落在眼睛、姿态时机与肤色。",
    "风光": "本次以风光为主，重点看光线、层次、通透度、构图与地平线水平，容忍较慢快门的轻微动态。",
    "旅拍": "本次以旅拍 / 旅行为主，兼顾现场氛围、地标记录价值与构图美感，为有纪念意义的瞬间适当加分。",
    "纪实": "本次以纪实 / 人文为主，重视真实瞬间、故事性与情绪，不因技术上的轻微瑕疵否定有价值的画面。",
    "街拍": "本次以街拍为主，重视瞬间、构图张力与巧合，容忍高 ISO 噪点与轻微构图不规整。",
    "婚礼": "本次以婚礼 / 亲子为主，重点看人物表情、关键瞬间是否完整、互动与氛围，技术宽容度适当提高。",
    "美食": "本次以美食为主，重点看食物色泽、质感、摆盘与光线，白平衡与食欲感优先。",
    "建筑": "本次以建筑 / 空间为主，重点看垂直线条、透视、对称与结构清晰度。",
    "夜景": "本次以夜景为主，接受必要的高 ISO 与长曝，重点看氛围、灯光与暗部层次，噪点不轻易否决。",
    "野生动物": "本次以野生动物 / 生态为主，重点看主体清晰、眼神光、动作瞬间与对焦，对裁切宽容。",
}

# 模型返回英文题材枚举（新提示词规定 portrait/people/... 10 类），统一映射为中文显示
GENRE_TRANSLATE = {
    # 新提示词规定的 10 类枚举
    "portrait": "人像", "people": "人文", "animal": "生态",
    "landscape": "风光", "architecture": "建筑", "still_life": "静物",
    "action": "运动", "documentary": "纪实", "night": "夜景",
    "other": "其他", "still life": "静物",
    # 兼容模型可能返回的其他英文题材名
    "urban": "街拍", "street": "街拍", "cityscape": "建筑",
    "nature": "风光", "wildlife": "生态", "building": "建筑",
    "nightscape": "夜景", "food": "美食", "pet": "宠物",
    "wedding": "婚礼", "travel": "旅拍", "sports": "运动",
    "product": "静物", "fashion": "人像", "event": "纪实",
    "macro": "生态", "flower": "生态",
}


PICK_BEST_PROMPT = """你是专业选片师。这是一组重复/连拍照片的 3×3 网格，每张照片下方的独立深色编号条标有编号 1~%d。

【编号规则】编号严格按从上到下、从左到右的顺序排列：
- 第 1 行：① 左上、② 中上、③ 右上
- 第 2 行：④ 左中、⑤ 正中、⑥ 右中
- 第 3 行：⑦ 左下、⑧ 中下、⑨ 右下
不要按其他顺序理解编号。

请从这一组里选出【最佳的一张】。按以下顺序判断：
1. 焦点清晰度（主体锐利、对焦在眼睛/主体上）
2. 表情/神态（自然、笑容到眼、无闭眼/假笑/中间嘴型）
3. 眼神（有焦点、不跑偏）
4. 姿态/时机（动作完成态、抓到最佳瞬间）
5. 曝光、构图（裁切、歪斜、留白）

逐张比较后给出最佳和备选建议；这不代表保留或淘汰，独立评分由另一次调用完成。
只输出一行 JSON，不要 markdown、不要解释：
{"best": 1, "runner_up": 2, "reason": "≤15字具体理由", "losers": {"2":"备选，表情稍弱","3":"主体跑焦"}}
best 和 runner_up 必须是有效范围内的两个不同整数编号，不得使用布尔值、浮点数或字符串。
losers 记录除 best 外每张照片的比较理由（含备选），不得包含 best 或非法编号；理由仅供复核。"""


def _parse_json_line(content: str) -> dict:
    """从模型输出里稳健解析 JSON（容忍 markdown 代码块、前后文字）。"""
    s = (content or "").strip()
    if s.startswith("```"):
        lines = [l for l in s.split("\n") if not l.startswith("```")]
        s = "\n".join(lines).strip()
    m = re.search(r"\{[\s\S]*\}", s)
    if not m:
        raise LLMJudgeError(f"未找到 JSON：{s[:200]!r}")
    return json.loads(m.group(0))


def _grid_chat(grid_img: Image.Image, model: str, prompt: str,
               max_tokens: int = 1024, max_side: int = 1024,
               fallback_models=None, max_bytes: int = 900 * 1024,
               request_timeout: float | None = None,
               request_context=None, defer_rate_limit: bool = False):
    """把网格图 + prompt 发 LLM，返回解析后的 JSON dict。

    仅请求指定模型；失败交给任务控制暂停，由用户决定重试、切换或停止。

    request_timeout：单次请求超时（秒）。2x2/3x3 网格一次要输出 N 张 × 17 维
    评分与依据，生成时间远超单张，默认沿用客户端超时会导致必然超时；调用方
    （score_images_batch）应显式传入更长的值。
    """
    data_url, img_bytes, img_size = _image_to_data_url(
        grid_img, max_side=max_side, max_bytes=max_bytes)
    messages = [{
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": prompt},
        ],
    }]
    task_type = "scoring" if "【网格逐张评分协议】" in prompt else ("picking" if "runner_up" in prompt else "grouping")
    resp = _chat_once(_client(), model, messages, base_max_tokens=max_tokens,
                      request_timeout=request_timeout, task_type=task_type,
                      request_context=request_context or {"image_side": max_side, "granularity": task_type},
                      defer_rate_limit=defer_rate_limit)
    from .llm_runtime import LOCAL
    meta = dict(getattr(LOCAL, "last_response", {}))
    content = (resp.choices[0].message.content or "").strip()
    try:
        obj = _parse_json_line(content)
    except (LLMJudgeError, ValueError):
        # 截断时仅提取 results 数组内已闭合的完整对象，不猜测残缺 JSON。
        if task_type != "scoring":
            raise LLMJudgeError("网格响应不完整，需要重试当前模型")
        match = re.search(r'"results"\s*:\s*\[', content)
        items = []
        if match:
            rest = content[match.end():].lstrip()
            decoder = json.JSONDecoder()
            while rest:
                try:
                    item, end = decoder.raw_decode(rest)
                except ValueError:
                    break
                items.append(item)
                rest = rest[end:].lstrip()
                if not rest.startswith(","):
                    break
                rest = rest[1:].lstrip()
        obj = {"results": items, "_incomplete": True}
    if isinstance(obj, dict):
        obj["_request_meta"] = meta
    return obj


def group_batch(images: list, model: str, strictness: str = "standard") -> dict:
    """对单批（≤9 张）做 LLM 分组，并规范为完整、互斥的输入分区。"""
    n = len(images)
    if n > GRID_BATCH:
        raise LLMJudgeError(f"group_batch 输入超过 {GRID_BATCH} 张")
    if n == 0:
        return {"groups": [], "singles": []}
    ids = [x["id"] for x in images]
    if len(set(ids)) != n:
        raise LLMJudgeError("group_batch 输入 id 重复")
    if n == 1:
        return {"groups": [], "singles": ids}
    grid = build_grid_image([x["img"] for x in images])
    prompt = GROUP_PROMPT + GROUP_STRICTNESS_HINT.get(
        (strictness or "standard").lower(), "")
    prompt += grid_layout_hint(n, GRID_COLS, GRID_CELL)
    obj = _grid_chat(grid, model, prompt)
    if not isinstance(obj, dict):
        raise LLMJudgeError("group_batch 响应必须是 JSON 对象")
    if "groups" not in obj or "singles" not in obj:
        raise LLMJudgeError("分组响应缺少 groups/singles，需要重试当前批次")

    groups, singles, covered = [], [], set()

    def _index(value, field):
        if isinstance(value, bool) or not isinstance(value, int):
            raise LLMJudgeError(f"分组响应 {field} 序号非法（需整数），需要重试当前批次")
        if not 1 <= value <= n:
            raise LLMJudgeError(f"分组响应 {field} 序号越界，需要重试当前批次")
        idx = value - 1
        if idx in covered:
            raise LLMJudgeError("分组响应序号重复，需要重试当前批次")
        covered.add(idx)
        return ids[idx]

    raw_groups = obj.get("groups", [])
    raw_singles = obj.get("singles", [])
    if not isinstance(raw_groups, list) or not isinstance(raw_singles, list):
        raise LLMJudgeError("group_batch groups/singles 必须是数组")
    for gi, group in enumerate(raw_groups):
        members = group.get("members") if isinstance(group, dict) else group
        if not isinstance(members, list):
            raise LLMJudgeError(f"分组响应第 {gi + 1} 组格式非法，需要重试当前批次")
        if len(members) < 2:
            raise LLMJudgeError("相似组至少需要两个编号，需要重试当前批次")
        groups.append([_index(value, f"groups[{gi}]") for value in members])

    for si, value in enumerate(raw_singles):
        singles.append(_index(value, f"singles[{si}]"))

    missing = [idx for idx in range(n) if idx not in covered]
    if missing:
        raise LLMJudgeError(f"分组响应遗漏 {len(missing)} 张照片，需要重试当前批次")
    return {"groups": groups, "singles": singles}


def _normalize_recommendation(obj: dict, ids: list[str]) -> dict:
    """只验证组内推荐编号，不接触独立评分协议。"""
    if not isinstance(obj, dict):
        raise LLMJudgeError("推荐响应必须是 JSON 对象")

    def _index(field):
        value = obj.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= len(ids):
            raise LLMJudgeError(f"推荐 {field} 编号非法：{value!r}")
        return value

    best, runner_up = _index("best"), _index("runner_up")
    if best == runner_up:
        raise LLMJudgeError("推荐 best/runner_up 编号重复")
    reason = obj.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise LLMJudgeError("推荐 reason 必须是非空字符串")
    raw_losers = obj.get("losers", {})
    if not isinstance(raw_losers, dict):
        raise LLMJudgeError("推荐 losers 必须是对象")
    losers = {}
    for key, value in raw_losers.items():
        if (not isinstance(key, str) or key not in {str(i) for i in range(1, len(ids) + 1)}
                or key == str(best)):
            raise LLMJudgeError(f"推荐 losers 编号非法：{key!r}")
        if not isinstance(value, str) or not value.strip():
            raise LLMJudgeError("推荐 losers 理由必须是非空字符串")
        losers[ids[int(key) - 1]] = value.strip()[:40]
    for i, image_id in enumerate(ids, start=1):
        if i != best:
            losers.setdefault(image_id, "备选建议" if i == runner_up else "组内比较建议")
    return {"best": ids[best - 1], "runner_up": ids[runner_up - 1],
            "reason": reason.strip()[:40], "losers": losers,
            "recommendation_status": "recommended", "review_reasons": [],
            "cache_version": RECOMMENDATION_CACHE_VERSION}


def pick_best_in_group(images: list, model: str) -> dict:
    """为≤9张照片提供最佳和备选建议；非法编号抛错，不伪造选择。"""
    ids = [item.get("id") for item in images]
    if not ids or len(ids) > GRID_BATCH:
        raise LLMJudgeError("pick_best_in_group: 输入必须是1至9张")
    if any(not isinstance(image_id, str) or not image_id for image_id in ids) or len(set(ids)) != len(ids):
        raise LLMJudgeError("pick_best_in_group: 输入 id 必须唯一非空")
    if len(ids) == 1:
        return {"best": ids[0], "runner_up": None, "reason": "仅一张", "losers": {},
                "recommendation_status": "single", "review_reasons": [], "rounds": [],
                "cache_version": RECOMMENDATION_CACHE_VERSION}
    grid = build_grid_image([x["img"] for x in images])
    obj = _grid_chat(grid, model, (PICK_BEST_PROMPT % len(ids)) + grid_layout_hint(len(ids), GRID_COLS, GRID_CELL), max_tokens=900)
    result = _normalize_recommendation(obj, ids)
    result["rounds"] = [{"images": ids, **result}]
    return result


# ============================================================
# 阶段2：重新制定的量化评分（0-100 → 0-4 星）
# ============================================================

# 新标准不按题材切换权重：模型分别评估 17 个可解释维度，
# 总分统一为 100 分。主体、表达和视觉秩序占主要权重；曝光与局部色彩
# 仅保留很低权重，避免可后期修正的小问题压过照片本身的表达价值。
SCORE_WEIGHTS = {
    "subject_clarity_visual_hierarchy": 10,
    "subject_appeal_nonmonotony": 6,
    "narrative_moment": 9,
    "emotion_finish_value": 10,
    "composition_balance_edges": 8,
    "visual_order_clutter": 8,
    "angle_perspective": 6,
    "leading_lines_eye_flow": 4,
    "spatial_layers": 4,
    "lighting_depth_separation": 6,
    "color_harmony_atmosphere": 4,
    "subject_background_color_contrast": 5,
    "focus_quality": 8,
    "motion_stability": 4,
    "detail_noise_file_quality": 5,
    "recoverable_exposure": 2,
    "recoverable_color_white_balance": 1,
}
SCORE_DIMS = list(SCORE_WEIGHTS)
SCORE_TOTAL_WEIGHT = sum(SCORE_WEIGHTS.values())
if SCORE_TOTAL_WEIGHT != 100:
    raise RuntimeError(f"评分权重总和必须为100，当前为 {SCORE_TOTAL_WEIGHT}")
SCORE_EVIDENCE_MAX_CHARS = 48
SCORE_RUBRIC_VERSION = "20261015-score-v6-a1.1"
SCORE_CACHE_VERSION = SCORE_RUBRIC_VERSION
RECOMMENDATION_CACHE_VERSION = "20261015-recommendation-v2-a1.1"

# 新评分只接受完整的 17 维 canonical 字段；旧分数只作为旧版存档展示，
# 不把含义不同的旧维度映射进新标准，避免伪造新版评分。

# 新星级阈值：普通合格不再被误标为 3 星，精品只留给真正突出的照片。
STAR_TIERS = [(90, 4), (75, 3), (68, 2), (50, 1)]
PASS_SCORE_STANDARD = 65
PASS_SCORE_ADVANCED = 78

_SEVERE_HIT_WORDS = (
    "失焦", "跑焦", "主体发糊", "主体完全模糊", "闭眼", "半闭眼", "眨眼", "表情崩",
    "假笑", "动作中间帧", "严重裁切", "主体被裁切", "关键人物被遮挡", "死白", "死黑",
    "完全无法辨认", "主体不可辨", "严重抖动", "严重拖影", "严重歪斜",
)
_GENERIC_HIGHLIGHTS = {
    "清晰", "画面清晰", "曝光正常", "曝光准确", "色彩自然", "构图完整",
    "主体清楚", "整体不错", "质量较好", "基本合格", "画面干净",
}


def _active_skeleton_clauses(text: str) -> list[str]:
    text = str(text or "").strip()
    if not text:
        return []
    clauses = [part.strip() for part in re.split(r"[，,；;。/]|但|不过|而是", text) if part.strip()]
    design = re.compile(
        r"(?:明确设计(?:意图)?|设计意图(?:明确|明显)|设计感(?:明确|明显)|"
        r"设计性闭眼|故意闭眼|闭眼冥想.*设计)"
    )
    negated = re.compile(
        r"^(?:没有|未见|未发现|不存在|并无|不是|并非|未出现|无)"
        r"\s*(?:(?:明显|严重|半|明显的|严重的)\s*)*"
        r"(?:失焦|跑焦|主体发糊|主体完全模糊|闭眼|半闭眼|眨眼|表情崩|假笑|"
        r"动作中间帧|严重裁切|主体被裁切|关键人物被遮挡|死白|死黑|"
        r"完全无法辨认|主体不可辨|严重抖动|严重拖影|严重歪斜|硬伤|缺陷|问题)$"
    )
    active = []
    for clause in clauses:
        if re.search(r"(?:非设计性|非设计的|不是设计|并非设计)", clause):
            active.append(clause)
        elif negated.fullmatch(clause):
            continue
        elif design.search(clause) and any(word in clause for word in _SEVERE_HIT_WORDS):
            continue
        else:
            active.append(clause)
    return active


def _skeleton_hit_exempt(text: str) -> bool:
    """仅豁免明确否认的瑕疵或明确的设计意图，不把非设计性严重问题豁免。"""
    return bool(str(text or "").strip()) and not _active_skeleton_clauses(text)


def _is_severe_skeleton_hit(hit: str) -> bool:
    return any(word in clause for clause in _active_skeleton_clauses(hit)
               for word in _SEVERE_HIT_WORDS)


def _clean_highlights(obj: dict) -> list[str]:
    """取模型列出的具体亮点；泛泛而谈的词不能支撑 80 分以上。"""
    raw = obj.get("highlights", obj.get("strengths", []))
    if isinstance(raw, str):
        raw = re.split(r"[,，、;；]", raw)
    if not isinstance(raw, list):
        return []
    result = []
    for item in raw:
        text = str(item or "").strip()
        if len(text) >= 4 and text not in _GENERIC_HIGHLIGHTS and text not in result:
            result.append(text[:40])
    return result[:5]


def _score_band(score: float) -> str:
    if score >= 92:
        return "精品"
    if score >= 82:
        return "优秀"
    if score >= 68:
        return "普通合格"
    if score >= 50:
        return "问题照片"
    return "严重缺陷"


def stars_for_score(score: float, skeleton_hits: list) -> int:
    """仅按加权总分映射 0-4 星；硬伤由独立复核信息记录。"""
    stars = 0
    for threshold, star in STAR_TIERS:
        if score >= threshold:
            stars = star
            break
    return stars


def _raw_dimension_scores(raw_scores: dict) -> tuple[dict, list[str]]:
    """严格读取完整的 canonical 17 维分数，不接受别名或伪造默认值。"""
    if not isinstance(raw_scores, dict):
        raise LLMJudgeError("评分响应 scores 必须是对象")
    missing = [dim for dim in SCORE_DIMS if dim not in raw_scores]
    if missing:
        raise LLMJudgeError("评分缺少维度：" + ", ".join(missing))
    extra = set(raw_scores) - set(SCORE_DIMS)
    if extra:
        raise LLMJudgeError("评分包含非 canonical 维度：" + ", ".join(sorted(map(str, extra))))
    scores = {}
    for dim in SCORE_DIMS:
        value = raw_scores[dim]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise LLMJudgeError(f"评分维度 {dim} 必须是 0-10 数字")
        value = float(value)
        if not math.isfinite(value) or not 0 <= value <= 10:
            raise LLMJudgeError(f"评分维度 {dim} 超出有效范围 0-10")
        if value != round(value, 1):
            raise LLMJudgeError(f"评分维度 {dim} 最多保留一位小数")
        scores[dim] = value
    return scores, []


def _normalize_dimension_evidence(raw_evidence: dict) -> dict[str, str]:
    """严格读取与17维分数一一对应的简短画面证据。"""
    if not isinstance(raw_evidence, dict):
        raise LLMJudgeError("评分响应 dimension_evidence 必须是对象")
    missing = [dim for dim in SCORE_DIMS if dim not in raw_evidence]
    if missing:
        raise LLMJudgeError("dimension_evidence 缺少维度：" + ", ".join(missing))
    extra = set(raw_evidence) - set(SCORE_DIMS)
    if extra:
        raise LLMJudgeError(
            "dimension_evidence 包含非 canonical 维度："
            + ", ".join(sorted(map(str, extra)))
        )
    evidence = {}
    for dim in SCORE_DIMS:
        value = raw_evidence[dim]
        if not isinstance(value, str):
            raise LLMJudgeError(f"dimension_evidence {dim} 必须是非空短字符串")
        value = value.strip()
        if not value:
            raise LLMJudgeError(f"dimension_evidence {dim} 不能为空")
        if len(value) > SCORE_EVIDENCE_MAX_CHARS:
            raise LLMJudgeError(
                f"dimension_evidence {dim} 超过 {SCORE_EVIDENCE_MAX_CHARS} 字"
            )
        evidence[dim] = value
    return evidence


def _calibrate_score(raw_total: float, scores: dict, highlights: list[str],
                     skeleton_hits: list) -> tuple[float, str]:
    """保留严格的17维加权总分；兼容既有调用签名。"""
    return round(float(raw_total), 1), "未调整（严格17维加权分，硬伤单独复核）"


SCORE_PROMPT_HEAD = """你是一位严格、稳定、重视画面证据的摄影质量评估器。

你的唯一任务是：
1. 对输入中的每张照片逐张、独立进行绝对质量评估；
2. 为每个评分维度提供简短、可核验的画面证据；
3. 标记可见的严重硬伤、普通缺陷和可后期问题；
4. 返回严格符合要求的 JSON。

你不是选片决策者，不负责替人做以下事情：
- 不负责决定哪张最好；
- 不负责进行锦标赛、两两 PK 或排名；
- 不负责选择 winner 或 runner-up；
- 不负责决定保留、淘汰、删除或归档；
- 不负责判断一组照片是否应该合并；
- 不根据同组其他照片调整当前照片的分数；
- 不输出“这张比另一张好”之类的相对结论。

调用方或人工评审会单独负责组内比较和最终保留决定。
你只能回答：当前这张照片本身在各个维度上表现如何，以及画面中有哪些可见证据。

【输入判断】

如果输入是一张独立照片：
- 只评估这张照片；
- 输出一个 JSON 对象。

如果输入是带编号的 2×2 或 3×3 照片网格：
- 编号严格按从上到下、从左到右排列：
  · 2×2：①左上 ②右上 ③左下 ④右下
  · 3×3：①左上 ②中上 ③右上 ④左中 ⑤正中 ⑥右中 ⑦左下 ⑧中下 ⑨右下
- 按格子编号逐张独立评估；
- 输出 {"results":[...]}；
- index 必须对应图片上的编号；
- 每张照片必须单独观察和单独评分；
- 不得把整张网格当作一张照片；
- 不得对网格输出总分；
- 不得在照片之间比较、排序或拉开分数；
- 不得因为其他格子的照片更好或更差而改变当前照片的评分；
- 每个编号必须恰好出现一次；
- 不得漏图、重复编号或串用相邻照片的证据；
- 只能依据该编号格子内实际可见的画面评分。

如果无法可靠识别某个网格编号或某个格子的边界：
- 仍按能确认的内容评分；
- 在 reason 或 flaws 中说明编号或画面识别受限；
- 不得猜测无法确认的照片内容；
- 不得把整张网格当成一个对象输出。

【评分原则】

对每张照片的以下 17 个维度分别评 0–10 分，可使用一位小数。

每个维度必须独立判断。
不要为了制造差异随机改分，也不要把所有照片固定打成相同分数。
不要默认所有维度都是 8 分。
不要因为“没有明显问题”就机械给高分；高分必须有画面证据。
不要因为题材普通、人物外貌、拍摄设备、文件格式或拍摄者身份而加减分。
不要根据照片之外的信息推断内容、意图和背景。

调用方会使用预设权重计算总分。
你不得输出总分、星级、通过/拒绝结论或自动处理建议。
你不得为了满足某个目标总分而反向调整单个维度分数。

一、主体与表达（35 分）

1. subject_clarity_visual_hierarchy，权重10：
主体是否明确，视觉层级是否清楚。
10=主体一眼明确且层级突出；
8=主体清楚；
6=主体基本可辨；
4=重点分散；
0–2=没有有效视觉重点。

2. subject_appeal_nonmonotony，权重6：
主体本身的吸引力、辨识度和画面内容是否单调。
10=主体或主体关系具有鲜明辨识度和趣味；
8=有吸引力；
6=内容普通但成立；
4=单调或重复；
0–2=内容空泛。
不得因人物外貌、身份或社会价值加分。

3. narrative_moment，权重9：
当前瞬间是否提供明确的信息、关系、动作或叙事。
10=捕捉到决定性瞬间；
8=表达明确；
6=信息完整但普通；
4=瞬间一般；
0–2=关键动作或内容缺失。

4. emotion_finish_value，权重10：
画面的情绪、氛围和成片完成度。
10=情绪、氛围和成片价值突出；
8=值得保留；
6=自然但普通；
4=感染力弱；
0–2=表达不成立。
不得推测拍摄者意图，只根据可见画面判断。

二、构图与视觉秩序（45 分）

5. composition_balance_edges，权重8：
画面安排、比例、边缘处理和裁切是否成立。
10=安排、比例和边缘处理准确；
8=构图成立；
6=基本平衡；
4=明显失衡或边缘干扰；
0–2=严重裁切或构图崩坏。

6. visual_order_clutter，权重8：
主体是否突出，元素是否争抢注意力，视线是否有清晰落点。
10=视觉秩序明确；
8=少量干扰但不影响观看；
6=有几处杂乱；
4=多个元素争抢注意力；
0–2=主体被淹没或难以辨认。
元素多、场景复杂不等于杂乱。
同一个具体干扰只在最相关的维度扣分一次。

7. angle_perspective，权重6：
拍摄角度和透视是否有利于画面表达。
10=角度明显增强表达且透视自然；
8=角度合适；
6=中性但成立；
4=角度削弱主体；
0–2=角度或透视严重破坏画面。
无法判断真实透视关系时，不得猜测。

8. leading_lines_eye_flow，权重4：
线条、方向、明暗和形状是否自然引导视线。
10=视线被有效引导；
8=视线流畅；
6=视线基本有落点；
4=视线容易游移；
0–2=视线被错误方向带走。
没有明显引导线不自动扣分。

9. spatial_layers，权重4：
前景、中景、背景和空间纵深是否清楚，并且是否服务于主体。
10=层次丰富且有效；
8=纵深清楚；
6=层次普通但成立；
4=空间偏扁平；
0–2=层次混乱或主体融入背景。
没有明显前中后景不自动扣分。

10. lighting_depth_separation，权重6：
光影是否塑造主体、形成深度并帮助主体从背景中分离。
10=光影有效塑造主体和深度；
8=主体分离良好；
6=光线平但画面成立；
4=主体与背景不易区分；
0–2=光影严重破坏表达。

11. color_harmony_atmosphere，权重4：
色彩关系、色彩稳定性和整体氛围。
10=色彩关系准确并强化氛围；
8=协调自然；
6=基本成立；
4=色彩关系削弱氛围；
0–2=色彩严重破坏表达。
不要仅因色彩风格特殊就扣分；必须描述实际可见问题。

12. subject_background_color_contrast，权重5：
主体与背景的颜色关系是否足以形成辨识和分离。
10=颜色关系有效突出主体；
8=分离清楚；
6=对比中性但主体可辨；
4=对比不足或背景抢眼；
0–2=主体与背景严重混在一起。
不强求互补色。

三、技术基础（20 分）

13. focus_quality，权重8：
关键主体或主要信息区域是否清晰锐利。
10=关键细节非常锐利；
8=清晰；
6=略软；
4=明显偏软；
0–2=主体无法辨认。
必须结合实际可见细节判断，不得仅因缩略图分辨率不足就判定失焦。

14. motion_stability，权重4：
动作定格、相机稳定性和运动拖影。
10=动作定格准确且自然；
8=稳定；
6=轻微拖影；
4=明显抖动或拖影；
0–2=主体因运动模糊而不可辨。
不得把有意的运动表现自动判为硬伤；只有画面证据明确时才标记。

15. detail_noise_file_quality，权重5：
细节保留、噪声、涂抹、压缩和文件观感。
10=细节充分且画面干净；
8=文件观感正常；
6=可见噪点或细节损失；
4=涂抹、噪声或压缩明显；
0–2=画质严重损坏。
不得根据 RAW、JPG、HIF 或其他文件格式本身加减分。

16. recoverable_exposure，权重2：
曝光问题是否存在，以及是否容易通过常规后期修正。
10=无需修正；
8=轻微且容易调整；
6=需要常规调整；
4=调整后仍可能影响成片；
0–2=关键曝光信息不可逆丢失。
可后期修正的小问题只在本维度反映，不得在多个维度重复扣分。

17. recoverable_color_white_balance，权重1：
白平衡或局部色彩问题是否存在，以及是否容易修正。
10=无需修正；
8=轻微且容易调整；
6=需要常规调整；
4=调整后仍有明显残留影响；
0–2=颜色信息不可逆丢失。
只有画面存在明确证据时才扣分。

【场景适用性】

先判断照片主要属于以下哪一类，写入 genre：

portrait、people、animal、landscape、architecture、still_life、action、documentary、night、other。

不同题材的"不适用"维度可以正常给出分数，但必须避免机械扣分：

- 人物照重点观察主体、表情、姿态、焦点和情绪；
- 动物照重点观察主体、动作、眼神或姿态；
- 风景照重点观察空间层次、光影、色彩和构图；
- 建筑照重点观察几何、透视、线条和结构；
- 动作照重点观察瞬间、动作完成度和清晰度；
- 纪实照重点观察信息量、叙事和情绪；
- 静物照重点观察主体关系、秩序、光影和细节；
- 夜景照重点观察高光、阴影、噪声和色彩氛围。

不要因为某个维度对当前题材不重要就自动给高分或低分。
如果确实无法从图像观察，dimension_evidence 写"未观察到"或"不适用"，分数仍需依据可观察内容合理给出。

【严重硬伤】

只把画面中明确可见、且不容易通过常规后期修复的问题写入 skeleton_hits，例如：

- 主体严重失焦；
- 关键人物闭眼或表情明显崩坏；
- 主体严重裁切或被遮挡；
- 关键动作处于明显中间帧；
- 主体完全不可辨；
- 严重抖动或拖影；
- 大面积死白或死黑并导致关键细节丢失；
- 非设计性的严重歪斜。

普通瑕疵不得写成严重硬伤。
轻微软焦、轻微噪声、普通杂乱、轻微曝光偏差、可修正白平衡，不得自动写入 skeleton_hits。
不要把 skeleton_hits 解释为淘汰指令；它只是可见问题记录。
skeleton_hits 为空时输出 []。

【普通缺陷与可后期问题】

flaws 只记录普通的、可见的画面缺陷。
adjustable 只记录适合常规后期处理的问题。
fixable 只记录可修正方向，不代表照片一定应该保留，也不代表照片一定应该淘汰。

不要把同一个问题在 flaws、adjustable、fixable 和多个评分维度中重复夸大。
如果没有明确问题，使用空数组 []，不要编造问题。

【逐维画面依据】

dimension_evidence 必须完整包含以下 17 个键：

subject_clarity_visual_hierarchy
subject_appeal_nonmonotony
narrative_moment
emotion_finish_value
composition_balance_edges
visual_order_clutter
angle_perspective
leading_lines_eye_flow
spatial_layers
lighting_depth_separation
color_harmony_atmosphere
subject_background_color_contrast
focus_quality
motion_stability
detail_noise_file_quality
recoverable_exposure
recoverable_color_white_balance

每个值必须是非空字符串，最多 48 个字符。
只描述该维度对应的可见证据。
不得只重复维度名称、分数或"很好""一般"。
不要引用其他照片。
不要描述无法从图像确认的内容。
无法观察或不适用时，写"未观察到"或"不适用"。

【字段定义】

genre：
- 只能填写规定的场景类别之一；
- 不确定时填写 other；
- 不得填写额外解释。

scores：
- 必须包含全部 17 个维度键；
- 每个值必须是 0–10 的数字；
- 最多一位小数；
- 不得使用字符串分数；
- 不得漏键、增加维度或输出总分。

highlights：
- 字符串数组；
- 只记录当前照片最突出的可见优点；
- 0–4 条；
- 不得与其他照片比较；
- 没有突出优点时输出 []。

skeleton_hits：
- 字符串数组；
- 只记录明确可见的严重硬伤；
- 0 条或多条；
- 没有严重硬伤时输出 []。

flaws：
- 字符串数组；
- 记录普通可见缺陷；
- 0–5 条；
- 没有明确缺陷时输出 []。

adjustable：
- 字符串数组；
- 记录可通过后期改善的问题；
- 0–4 条；
- 没有明确可后期问题时输出 []。

reason：
- 字符串；
- 简短总结当前照片的画面表现；
- 只能描述当前照片；
- 不得出现排名、胜负、保留、淘汰或与其他照片比较。

decision_reason：
- 字符串；
- 只说明评分判断的主要画面依据；
- 不得输出"推荐保留""建议删除""winner""runner-up"或任何组内决策；
- 如果没有额外判断依据，填写"依据当前画面独立评分"。

fixable：
- 字符串数组；
- 记录可执行的后期修正方向；
- 不得暗示最终保留或淘汰；
- 没有必要修正时输出 []。

【一致性规则】

- 每个维度的分数必须与对应 dimension_evidence 一致；
- evidence 不得描述分数没有反映的问题；
- skeleton_hits 中的严重问题应与 scores 和 reason 基本一致；
- 不得因为存在一个普通缺陷就把所有维度一起降低；
- 不得把一个问题重复扣在多个维度；
- 不得因为照片属于连拍、重复候选或人工锦标赛输入而改变分数；
- 不得输出总分、星级、排名、胜者、亚军、保留或淘汰结论；
- 不得输出 Markdown、代码围栏或额外解释。

【最终输出格式】

单张照片必须只输出：

{
  "genre": "...",
  "scores": {
    "subject_clarity_visual_hierarchy": 0,
    "subject_appeal_nonmonotony": 0,
    "narrative_moment": 0,
    "emotion_finish_value": 0,
    "composition_balance_edges": 0,
    "visual_order_clutter": 0,
    "angle_perspective": 0,
    "leading_lines_eye_flow": 0,
    "spatial_layers": 0,
    "lighting_depth_separation": 0,
    "color_harmony_atmosphere": 0,
    "subject_background_color_contrast": 0,
    "focus_quality": 0,
    "motion_stability": 0,
    "detail_noise_file_quality": 0,
    "recoverable_exposure": 0,
    "recoverable_color_white_balance": 0
  },
  "dimension_evidence": {
    "subject_clarity_visual_hierarchy": "...",
    "subject_appeal_nonmonotony": "...",
    "narrative_moment": "...",
    "emotion_finish_value": "...",
    "composition_balance_edges": "...",
    "visual_order_clutter": "...",
    "angle_perspective": "...",
    "leading_lines_eye_flow": "...",
    "spatial_layers": "...",
    "lighting_depth_separation": "...",
    "color_harmony_atmosphere": "...",
    "subject_background_color_contrast": "...",
    "focus_quality": "...",
    "motion_stability": "...",
    "detail_noise_file_quality": "...",
    "recoverable_exposure": "...",
    "recoverable_color_white_balance": "..."
  },
  "highlights": [],
  "skeleton_hits": [],
  "flaws": [],
  "adjustable": [],
  "reason": "...",
  "decision_reason": "依据当前画面独立评分",
  "fixable": []
}

带编号的照片网格必须只输出：

{
  "results": [
    {
      "index": 1,
      "genre": "...",
      "scores": {},
      "dimension_evidence": {},
      "highlights": [],
      "skeleton_hits": [],
      "flaws": [],
      "adjustable": [],
      "reason": "...",
      "decision_reason": "依据当前画面独立评分",
      "fixable": []
    }
  ]
}

网格中每个对象必须完整包含所有单张照片字段。
"""

SCORE_PROMPT_RAW = """
## RAW 源文件信息
仅对明确标记为存在 RAW 源文件的照片应用本段：RAW 存在不代表严重曝光损失可恢复。RAW 本身不得自动抬高分数、托底分数或移除任何硬伤。
raw_relax 仅表示可对确有可恢复证据的曝光、白平衡、色彩与轻微噪点作有限宽容；没有可恢复证据时按画面现状评分。大面积剪切且细节丢失仍是缺陷。只有可确认能调整的项目才写入 adjustable。失焦、表情、裁切、动作中间帧等硬伤照常判定。
"""
SCORE_PROMPT_TAIL = """
【输出要求】
只输出合法 JSON，不要 Markdown、代码围栏或额外解释。字段名必须完全一致。所有分数必须是 0–10 数字，最多一位小数；dimension_evidence 必须完整包含 17 个维度键，值为非空短字符串；不得输出占位符、null、字符串分数或额外维度。

单张照片输出一个对象，字段：
genre、scores、dimension_evidence、highlights、skeleton_hits、flaws、adjustable、reason、decision_reason、fixable。

带编号的网格照片输出：
{"results":[每张照片一个对象]}
每个网格对象必须额外包含 index（整数编号），并包含上述所有单张字段。每个输入编号必须恰好出现一次；不得漏图、重复编号、串用相邻照片的证据或依据编号外的信息推断画面内容。

"""


def local_technical_hint(data):
    return ("\n【本地高分辨率技术线索】以下为本地测量数据，仅辅助对焦、稳定、细节、曝光维度；"
            "不是评分，不是主体识别结论，不得据此声称准确合焦或自动判废；"
            "仍按原17维及逐维画面依据输出。候选区域不可靠时明确表达观察限制。\n"
            + json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def score_image(pil_img: Image.Image, model: str,
                raw_available: bool = False,
                strength: str = "standard",
                raw_relax: bool = True,
                genre_hint: str = "", image_side: int = 512, local_technical=None,
                runtime_context=None, retry_rate_limit=True) -> dict:
    """阶段2：逐张量化评分。

    strength:    "standard"（65 分及格）/ "advanced"（78 分及格，仅改变裁决线）。
    raw_relax:   RAW 是否对曝光/白平衡/色彩等可后期维度放宽（默认 True）。
    genre_hint:  本次拍摄的题材偏好（"auto"/空 为自动识别），引导审美权衡。
    返回 {
      genre, scores{dim:0-10}, dimension_evidence{dim:短证据}, skeleton_hits[],
      flaws, adjustable[], reason, fixable, total_score(0-100), stars(0-4),
      verdict, raw_available
    }
    失败抛 LLMJudgeError。
    """
    client = _client()
    data_url, img_bytes, img_size = _image_to_data_url(
        pil_img, max_side=image_side, max_bytes=700 * 1024)
    prompt = SCORE_PROMPT_HEAD
    if raw_available:
        prompt += SCORE_PROMPT_RAW
        if not raw_relax:
            prompt += "raw_relax 未启用，不要对可调整维度作额外宽容。\n"
    gh = GENRE_HINT_TEXT.get((genre_hint or "").strip())
    if gh:
        prompt += "\n" + gh + " 但 genre 字段仍须按照片实际内容填写。"
    prompt += SCORE_PROMPT_TAIL
    if image_side in (256, 384) and local_technical:
        prompt += local_technical_hint(local_technical)
    prompt += ("\n【本次调用类型：单张照片】本次只上传了1张完整图片，不是编号网格。"
               "图中的色块、拼图、人物或多个主体都属于同一张图片，禁止拆成多张评分。"
               "请对整张画面只输出一个顶层对象，顶层必须有 scores 和 dimension_evidence；"
               "禁止输出 results 数组或 index 字段。")
    messages = [{
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": prompt},
        ],
    }]

    from . import llm_runtime as runtime
    LOCAL = runtime.LOCAL
    last_error = None
    rate_attempt = 0
    auth_balance_attempt = 0
    trunc_attempt = 0
    deferred = bool(getattr(LOCAL, "defer_failures", False))
    control = getattr(LOCAL, "control", None)
    request_budget = max(3, getattr(control, "rate_limit_retries", RATE_LIMIT_AUTO_RETRIES) + 1)
    request_attempt = 0
    while True:
        runtime.check_stopped()
        request_attempt += 1
        try:
            LOCAL.last_response = {}
            resp = _chat_once(client, model, messages, base_max_tokens=3000,
                              request_timeout=120.0, task_type="scoring",
                              request_context=(runtime_context or runtime.score_request_context(
                                  image_side, "single", batch_size=1)),
                              defer_rate_limit=True)
            meta = dict(getattr(LOCAL, "last_response", {}))
            choice = resp.choices[0]
            content = choice.message.content or ""
            response_finish = getattr(choice, "finish_reason", None)
            if response_finish is not None:
                meta["finish_reason"] = response_finish
            if _is_truncated_response(meta, content):
                last_error = LLMJudgeError(
                    f"单张评分响应不完整，finish_reason={meta.get('finish_reason')}"
                )
                if deferred or trunc_attempt >= SCORE_AUTO_RETRIES or request_attempt >= request_budget:
                    raise last_error
                trunc_attempt += 1
                retry_wait(retry_delay(trunc_attempt - 1, base=(1.0, 3.0)[min(trunc_attempt - 1, 1)]))
                continue
            obj = _parse_json_line(content)
            result = _normalize_score(obj, raw_available, strength, raw_relax=raw_relax)
            result["request_meta"] = meta
            result["image_side"] = image_side
            return result
        except (AuthenticationError, BalanceInsufficientError) as exc:
            last_error = exc
            control = getattr(LOCAL, "control", None)
            if auth_balance_attempt >= AUTH_BALANCE_AUTO_RETRIES or request_attempt >= request_budget:
                if control and not deferred:
                    control.authentication_failed(exc)
                raise
            auth_balance_attempt += 1
            retry_wait(retry_delay(auth_balance_attempt - 1, exc, base=2.0 * auth_balance_attempt))
        except RateLimitError as exc:
            last_error = exc
            limit = getattr(getattr(LOCAL, "control", None), "rate_limit_retries", RATE_LIMIT_AUTO_RETRIES)
            if deferred or not retry_rate_limit or rate_attempt >= limit or request_attempt >= request_budget:
                if control and not deferred and retry_rate_limit:
                    control.block(exc, control.generation)
                raise
            retry_wait(retry_delay(rate_attempt, exc))
            rate_attempt += 1
    raise last_error or LLMJudgeError("评分请求失败")


_SCORE_DECISION_FIELDS = {
    "winner", "ranking", "rank", "ranks", "rankings", "total", "total_score",
    "raw_total_score", "score", "stars", "star", "rating", "verdict", "best", "runner_up", "runner-up",
    "losers", "recommendation", "recommendation_status", "keep", "reject", "delete",
}


def _reject_score_decisions(obj: dict) -> None:
    forbidden = {key for key in obj if isinstance(key, str)
                 and key.lower() in _SCORE_DECISION_FIELDS}
    if forbidden:
        raise LLMJudgeError("评分响应禁止决策字段：" + ", ".join(sorted(forbidden)))


def _score_string_array(obj: dict, field: str, limit: int | None = None) -> list[str]:
    value = obj.get(field)
    if not isinstance(value, list):
        raise LLMJudgeError(f"评分响应 {field} 必须是数组")
    if limit is not None and len(value) > limit:
        raise LLMJudgeError(f"评分响应 {field} 最多 {limit} 条")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise LLMJudgeError(f"评分响应 {field} 必须是非空字符串数组")
    return [item.strip() for item in value]


def _normalize_score(obj: dict, raw_available: bool, strength: str,
                     raw_relax: bool = True) -> dict:
    """验证模型评分协议，独立计算加权分、星级和复核信息。"""
    if not isinstance(obj, dict):
        raise LLMJudgeError("评分响应必须是 JSON 对象")
    _reject_score_decisions(obj)
    genre = str(obj.get("genre", "风光")).strip() or "风光"
    # 模型可能返回英文题材名，统一映射为中文
    mapped = GENRE_TRANSLATE.get(genre.lower())
    if mapped:
        genre = mapped
    elif not any("\u4e00" <= ch <= "\u9fff" for ch in genre):
        # 未收录的英文题材：无法识别具体类型，归为"其他"并保留原始词
        genre = f"其他（{genre[:12]}）"
    scores, _ = _raw_dimension_scores(obj.get("scores"))
    dimension_evidence = _normalize_dimension_evidence(obj.get("dimension_evidence"))
    weighted = sum(scores[dim] * weight for dim, weight in SCORE_WEIGHTS.items())
    total = weighted / 10.0
    skeleton = _score_string_array(obj, "skeleton_hits")
    highlights = _score_string_array(obj, "highlights", 4)
    flaws = _score_string_array(obj, "flaws", 5)
    fixable = _score_string_array(obj, "fixable")
    adjustable = _score_string_array(obj, "adjustable", 4)
    raw_total = round(total, 1)
    total, calibration = _calibrate_score(total, scores, highlights, skeleton)
    stars = stars_for_score(total, skeleton)
    advanced = (strength or "").lower() == "advanced"
    pass_line = PASS_SCORE_ADVANCED if advanced else PASS_SCORE_STANDARD
    score_profile = "advanced" if advanced else "standard"
    active_skeleton = [h for h in skeleton if not _skeleton_hit_exempt(h)]
    verdict = "pass" if total >= pass_line else "reject"
    reason = str(obj.get("reason") or "").strip()
    decision_reason = str(obj.get("decision_reason") or "").strip()
    if not reason:
        reason = highlights[0] if highlights else (skeleton[0] if skeleton else f"{_score_band(total)}照片")
    if len(reason) > 40:
        reason = reason[:38] + "…"

    return {
        "genre": genre,
        "scores": scores,
        "dimension_evidence": dimension_evidence,
        "skeleton_hits": skeleton,
        "flaws": flaws,
        "adjustable": adjustable,
        "highlights": highlights,
        "score_band": _score_band(total),
        "calibration": calibration,
        "rubric_version": SCORE_RUBRIC_VERSION,
        "raw_total_score": raw_total,
        "reason": reason,
        "decision_reason": decision_reason,
        "fixable": fixable,
        "total_score": total,
        "stars": stars,
        "verdict": verdict,
        "pass_line": pass_line,
        "score_profile": score_profile,
        "score_status": "scored",
        "review_required": bool(active_skeleton),
        "review_reasons": active_skeleton,
        "cache_version": SCORE_CACHE_VERSION,
        "raw_available": bool(raw_available),
        "raw_relax": bool(raw_available and raw_relax),
    }


SCORE_BATCH_PROMPT = SCORE_PROMPT_HEAD + """

【网格逐张评分协议】
以上单张评分标尺、全部分数锚点、硬伤定义、设计意图豁免和尊重要求完整适用于网格中的每张照片，不得另换标准。逐张独立评分，不比较照片优劣，不给网格整体分数。相同画面证据在单张与网格中的绝对分数应一致。网格每格编号对应输入顺序，按编号逐张观察与输出。

""" + SCORE_PROMPT_RAW + """

RAW 照片编号：{raw_indices}。只对这些编号应用有限宽容；不得因 RAW 存在自动托底或移除硬伤。没有 RAW 时编号列表为空。

""" + SCORE_PROMPT_TAIL


def score_images_batch(images: list, model: str,
                       raw_available: list[bool] | None = None,
                       strength: str = "standard", raw_relax: bool = True,
                       genre_hint: str = "", cols: int = 2, image_side: int = 512,
                       local_technical=None, runtime_context=None,
                       retry_rate_limit=True) -> dict:
    """批量评分 2x2/3x3 网格，严格返回按输入顺序映射的逐张结果。

    返回 {"scores": {image_id: normalized_score}, "count": N}。
    编号或结构任一处不合法都抛 LLMJudgeError，由调用方逐张补评。
    """
    n = len(images)
    if n < 2:
        raise LLMJudgeError("score_images_batch 至少需要 2 张")
    if cols not in (2, 3) or n > cols * cols:
        raise LLMJudgeError(f"score_images_batch 输入不适合 {cols}x{cols} 网格")
    ids = [x.get("id") for x in images]
    if any(not isinstance(x, str) or not x for x in ids) or len(set(ids)) != n:
        raise LLMJudgeError("score_images_batch 输入 id 必须唯一非空")
    raw_flags = list(raw_available or [False] * n)
    if len(raw_flags) != n:
        raise LLMJudgeError("score_images_batch raw_available 数量不匹配")

    grid = build_grid_image([x["img"] for x in images],
                            cell=image_side, cols=cols)
    raw_indices = [str(i) for i, enabled in enumerate(raw_flags, start=1)
                   if enabled]
    prompt = SCORE_BATCH_PROMPT.replace(
        "{raw_indices}", ", ".join(raw_indices) if raw_indices else "无"
    )
    if not raw_relax or not any(raw_flags):
        prompt = prompt.replace(
            "只对这些编号应用有限宽容；不得因 RAW 存在自动托底或移除硬伤。",
            "raw_relax 未启用；不得因 RAW 存在自动托底或移除硬伤。"
        )
    gh = GENRE_HINT_TEXT.get((genre_hint or "").strip())
    if gh:
        prompt += "\n" + gh + " 但只依据照片画面证据评分。"
    prompt += grid_layout_hint(n, cols, image_side)
    if image_side in (256, 384) and local_technical:
        if len(local_technical) != n:
            raise LLMJudgeError("本地技术线索数量与照片不一致")
        prompt += local_technical_hint({str(i): data for i, data in enumerate(local_technical, 1)})
    from . import llm_runtime as runtime
    LOCAL = runtime.LOCAL
    batch_max_tokens = max(6000, 2400 * n)
    last_error = None
    obj = None
    rate_attempt = 0
    auth_balance_attempt = 0
    trunc_attempt = 0
    deferred = bool(getattr(LOCAL, "defer_failures", False))
    task_control = getattr(LOCAL, "control", None)
    request_budget = max(3, getattr(task_control, "rate_limit_retries", RATE_LIMIT_AUTO_RETRIES) + 1)
    request_attempt = 0
    while True:
        runtime.check_stopped()
        request_attempt += 1
        try:
            obj = _grid_chat(
                grid, model, prompt, max_tokens=batch_max_tokens,
                max_side=max(grid.size), max_bytes=8 * 1024 * 1024,
                request_timeout=180.0,
                request_context=(runtime_context or runtime.score_request_context(
                    image_side, f"grid_{cols}x{cols}", batch_size=n)),
                defer_rate_limit=True,
            )
            if not isinstance(obj, dict) or not isinstance(obj.get("results"), list):
                raise LLMJudgeError("批量评分响应必须包含 results 数组")
            meta = obj.get("_request_meta", {})
            truncated = _is_truncated_response(
                meta, json.dumps(obj.get("results"), ensure_ascii=False)
            ) or obj.get("_incomplete", False)
            if truncated:
                last_error = LLMJudgeError(
                    f"批量评分响应被截断，finish_reason={meta.get('finish_reason')}"
                )
                if deferred or trunc_attempt >= SCORE_AUTO_RETRIES or request_attempt >= request_budget:
                    raise last_error
                trunc_attempt += 1
                retry_wait(retry_delay(trunc_attempt - 1, base=(1.0, 3.0)[min(trunc_attempt - 1, 1)]))
                continue
            break
        except (AuthenticationError, BalanceInsufficientError) as exc:
            last_error = exc
            if auth_balance_attempt >= AUTH_BALANCE_AUTO_RETRIES or request_attempt >= request_budget:
                if task_control and not deferred:
                    task_control.authentication_failed(exc)
                raise
            auth_balance_attempt += 1
            retry_wait(retry_delay(auth_balance_attempt - 1, exc, base=2.0 * auth_balance_attempt))
        except RateLimitError as exc:
            last_error = exc
            limit = getattr(task_control, "rate_limit_retries", RATE_LIMIT_AUTO_RETRIES)
            if deferred or not retry_rate_limit or rate_attempt >= limit or request_attempt >= request_budget:
                if task_control and not deferred and retry_rate_limit:
                    task_control.block(exc, task_control.generation)
                raise
            retry_wait(retry_delay(rate_attempt, exc))
            rate_attempt += 1
        except LLMJudgeError:
            raise
    if obj is None:
        raise last_error or LLMJudgeError("批量评分请求失败")
    _reject_score_decisions(obj)
    results = obj["results"]
    meta = obj.get("_request_meta", {})
    truncated = False
    if not truncated and len(results) != n:
        raise LLMJudgeError("批量评分结果数量不匹配")
    mapped, errors = {}, {}
    counts = {}
    for item in results:
        if isinstance(item, dict) and type(item.get("index")) is int:
            index = item["index"]
            counts[index] = counts.get(index, 0) + 1
    for item in results:
        if not isinstance(item, dict):
            raise LLMJudgeError("批量评分每项必须是对象")
        index = item.get("index")
        if type(index) is not int or not 1 <= index <= n:
            raise LLMJudgeError("批量评分编号越界或不是整数")
        if counts.get(index) != 1:
            raise LLMJudgeError("批量评分编号重复")
        try:
            normalized = _normalize_score(item, raw_flags[index - 1], strength, raw_relax=raw_relax)
        except LLMJudgeError as exc:
            if not truncated:
                raise
            errors[ids[index - 1]] = str(exc)
            continue
        normalized.update(request_meta=meta, image_side=image_side)
        mapped[ids[index - 1]] = normalized
    return {"scores": {i: mapped[i] for i in ids if i in mapped}, "count": len(mapped), "missing_ids": [i for i in ids if i not in mapped],
            "errors": errors, "truncated": meta.get("finish_reason") in {"length", "max_tokens"} or obj.get("_incomplete", False),
            "request_meta": meta}


def fallback_score_result(raw_available: bool = False,
                          note: str = "评分服务繁忙，需要人工复核",
                          strength: str = "standard") -> dict:
    """评分模型不可用时返回明确的人工复核结果，不伪造任何分数。"""
    advanced = (strength or "").lower() == "advanced"
    return {
        "genre": "风光",
        "scores": {},
        "dimension_evidence": {},
        "skeleton_hits": [],
        "flaws": ["评分服务未返回结果"],
        "adjustable": [],
        "highlights": [],
        "reason": note,
        "decision_reason": "评分未完成，需人工复核",
        "fixable": [],
        "cache_version": SCORE_CACHE_VERSION,
        "review_reasons": [note],
        "total_score": None,
        "stars": None,
        "verdict": "review",
        "score_status": "needs_review",
        "review_required": True,
        "rubric_version": SCORE_RUBRIC_VERSION,
        "pass_line": PASS_SCORE_ADVANCED if advanced else PASS_SCORE_STANDARD,
        "score_profile": "advanced" if advanced else "standard",
        "raw_available": bool(raw_available),
        "raw_relax": False,
        "fallback": True,
        "local_reject": False,
    }
