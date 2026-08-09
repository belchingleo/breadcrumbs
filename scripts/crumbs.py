"""Breadcrumbs 轻量闭环核查：结构定位、独立核验与逐项对账。

脚本把 Claude Code / Codex 会话裁成有限证据包，调用隔离的小模型封闭核验，
再把开放回路变成可逐项裁决的问题；全部裁决后生成对账总结和下一步：

    python3 crumbs.py prepare <session> -o /tmp/crumbs.json --agent-view
    python3 crumbs.py evaluate /tmp/crumbs.agent.json --host codex
    python3 crumbs.py present /tmp/crumbs.agent.json verdicts.json --ask
    python3 crumbs.py decide interaction.json --decision process --ask

设计边界：
* 用户提示词是任务契约，AI 回复是履约证据。
* 结构规则只找候选，不直接断言「仍未完成」。
* evaluator 只能依据随候选提供的证据判断 closed/open/uncertain。
* 用户沉默不能被解释为放弃；意图未知时必须询问。
* /crumbs 不生成 HTML，不重建完整思路图；完整复盘属于 /bread。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

sys.path.insert(0, str(Path(__file__).parent))
from conversation_sources import (Conversation, ConversationSourceError,  # noqa: E402
                                  collapsed_prompts, load_conversation)
import identity  # noqa: E402


SCHEMA_VERSION = 1
DEFAULT_MAX_CANDIDATES = 6
DEFAULT_MAX_EVIDENCE = 2
SEMANTIC_MAX_EVIDENCE = 5
# 证据包要由小模型核验，输入体积比候选召回更稀缺。source 与 direct reply
# 保留一段完整语义，后续证据只保留足以辨认响应状态的首尾。
SOURCE_CHARS = 340
REPLY_CHARS = 440
EVIDENCE_CHARS = 230
SEMANTIC_EVIDENCE_CHARS = 520
INDEX_USER_CHARS = 90
INDEX_ASSISTANT_CHARS = 130
# 这里限制的是进入 evaluator 的预算，不是 obligation 的保存上限。
# 同类上限至少为 3，才能完整覆盖常见的「一次提出三项要求」。
# Selection-only soft diversity threshold. It is not a hard cap on any type.
DIVERSITY_SOFT_START = 3
CLAUDE_EVALUATOR_MODEL = "haiku"
CLAUDE_EVALUATOR_FALLBACK = "sonnet"
CODEX_EVALUATOR_MODELS = ("gpt-5.6-luna", "gpt-5.6-terra")
EVALUATOR_EFFORT = "low"
STATE_VERSION = 2
MAX_STATE_SESSIONS = 100
MAX_ITEMS_PER_SESSION = 200
DECISION_TO_STATUS = {
    "process": "queued",
    "resolved": "resolved",
    "ignore": "ignored",
}
TERMINAL_DECISION_STATUSES = frozenset(DECISION_TO_STATUS.values())
PACKAGE_ROOT = Path(__file__).resolve().parent.parent
EVALUATOR_CONTRACT_PATH = PACKAGE_ROOT / "references" / "crumbs-evaluator.md"
VERDICT_SCHEMA_PATH = (
    PACKAGE_ROOT / "references" / "crumbs-verdict.schema.json"
)

_QUESTION = re.compile(
    r"[？?]|(?:是否|能否|可否|怎么|怎样|为什么|为何|什么|哪里|哪个|哪些)|"
    r"\b(?:who|what|when|where|why|how)\b",
    re.I,
)
_REQUEST = re.compile(
    r"(?:请|帮我|需要你|麻烦|务必|记得|检查|修改|增加|新增|删除|确认|核实|"
    r"比较|解释|讲(?:一下|讲)?|回答|告诉我|看看|处理|提交|生成|实现|安装|发布|验证|"
    r"\b(?:please|check|fix|add|remove|confirm|verify|compare|explain|"
    r"implement|install|publish|generate)\b)",
    re.I,
)
_UNANSWERED_REFERENCE = re.compile(
    r"(?:还没|尚未|没有)(?:回答|解释|处理|完成|回应)|"
    r"(?:漏答|漏做|没接住)|(?:still|not yet) (?:answered|done)",
    re.I,
)
_ASSISTANT_REQUEST = re.compile(
    r"(?:请(?:你)?(?:确认|选择|提供|执行|运行|决定|告诉我)|"
    r"需要你(?:确认|选择|提供|执行|运行|决定|补充)|"
    r"完成后(?:告诉我|发给我)|"
    r"你先.{0,30}(?:告诉我|发给我)|"
    r"如果你同意|你希望(?:选择|采用|继续)|请选择|"
    r"before I continue|please (?:confirm|choose|provide|run|decide))",
    re.I | re.S,
)
_PROMISE = re.compile(
    r"(?:我(?:会|将|接下来会|随后会|之后会|稍后会)|"
    r"让我先.{0,40}再|接下来我(?:来|先)|"
    r"I(?:'ll| will) |I am going to |let me .{0,40} then )",
    re.I | re.S,
)
_COMMITMENT_ACTION = re.compile(
    r"(?:帮你|为你|替你)?(?:继续)?(?:检查|核实|分析|处理|生成|制作|撰写|写|"
    r"修改|更新|修复|发送|回复|返回|提供|整理|提醒|跟进|安装|发布|验证)|"
    r"(?:check|verify|analy[sz]e|handle|produce|generate|write|edit|update|"
    r"fix|send|reply|return|provide|summari[sz]e|remind|follow up|install|"
    r"publish|validate)",
    re.I,
)
_NON_COMMITMENT_FUTURE = re.compile(
    r"(?:我会(?:说|认为|觉得|判断|建议|推荐|倾向|选择|优先考虑)|"
    r"我会.{0,18}(?:提高|降低|调整).{0,12}(?:优先级|评价|评分)|"
    r"I (?:would|will) (?:say|think|consider|judge|recommend|prefer|rate))",
    re.I | re.S,
)
_ACTION_REQUEST = re.compile(
    r"(?:生成|制作|创建|撰写|写(?:一|个|份|出|成)|修改|更新|修复|保存|导出|"
    r"安装|发布|提交|发送|上传|下载|运行|执行|处理|检查|核实|验证|"
    r"(?:generate|produce|create|build|write|edit|update|fix|save|export|"
    r"install|publish|submit|send|upload|download|run|execute|process|"
    r"check|verify|validate))",
    re.I,
)
_EXECUTION_ONLY = re.compile(
    r"(?:已(?:经)?(?:转交|交给|排队|入队|提交)|已转到|已切换到|"
    r"已(?:经)?开始|正在(?:处理|生成|执行|检查|分析)|"
    r"已(?:经)?创建.{0,24}(?:任务|会话|对话|线程|执行环境)|"
    r"(?:started|queued|delegated|handed off|submitted|in progress|"
    r"being processed|created .{0,24}(?:task|session|thread|workspace)))",
    re.I | re.S,
)
_COMPLETION_EVIDENCE = re.compile(
    r"(?:已(?:经)?(?:生成|完成|保存|写入|修改|更新|修复|安装|发布|导出|返回|"
    r"发送|附上)|(?:报告|文件|页面|代码|结果).{0,24}(?:如下|见下|已生成|"
    r"已完成|已保存|保存在|路径)|(?:检查|分析|核实)(?:结果|结论)|"
    r"(?:结果|结论)(?:是|如下)|(?:发现|未发现)|"
    r"(?:generated|completed|saved|written|fixed|installed|published|"
    r"exported|returned|sent|attached|here (?:is|are)|result(?: is|:)))",
    re.I | re.S,
)
_ARTIFACT_EVIDENCE = re.compile(
    r"(?:```|(?:^|\s)/(?:tmp|var|Users|home)/\S+|"
    r"[A-Za-z]:\\[^\s]+|https?://\S+|附件(?:如下|见下|已附)|"
    r"(?:^|\n)\s*(?:\d{1,2}[.)、．]|[-*•])\s+\S+)",
    re.I | re.M,
)
_ASSUMPTION = re.compile(
    r"(?:我(?:先|暂时)?(?:假设|理解为)|我(?:先|暂时)按|"
    r"暂时假设|暂按|默认你|"
    r"如果我理解得对|你这里的.{0,40}(?:按上下文)?应该是|"
    r"I assume|assuming that|if I understand correctly)",
    re.I | re.S,
)
_UNVERIFIED_PREMISE = re.compile(
    r"(?:(?:现在|目前|现阶段)(?:还|尚)?(?:不能|无法|未能).{0,30}"
    r"(?:确认|证实|核实|验证|判断)|"
    r"我(?:还|尚)?(?:不能|无法|未能|没有).{0,30}"
    r"(?:确认|证实|核实|验证|判断))",
    re.I | re.S,
)
# Stage 3 only: identify proposition-shaped conditions that can later be
# linked to a decision.  This is intentionally narrower than a general
# uncertainty detector; it does not try to parse arbitrary propositions.
_PREMISE_PROPOSITION = re.compile(
    r"(?:关键(?:在于|取决于|要看)|取决于|前提是|"
    r"只有.{0,120}?才|我(?:猜|推测)|"
    r"depends on|only if|assuming that)",
    re.I | re.S,
)
_PREMISE_CORRECTION = re.compile(
    r"(?:不能再认为|不再认为|不能认为.{0,30}一定|不应(?:再)?认为|"
    r"之前(?:的)?判断.{0,30}(?:需要|应当)?(?:修正|更正|纠正)|"
    r"(?:把|将).{0,40}(?:修正|更正|纠正)为|"
    r"(?:实际|事实|后来).{0,20}(?:不是|并非|相反))",
    re.I | re.S,
)
_PREMISE_VERIFIED = re.compile(
    r"(?:(?:新|最新|可靠|审计|公开).{0,30}(?:数据|证据|资料|报告|JD).{0,30}"
    r"(?:证明|证实|确认|核实|显示|表明)|"
    r"(?:数据|证据|审计|JD|报告).{0,30}(?:证明|证实|确认|核实|显示|表明)|"
    r"事实证明|证据已经(?:确认|证实))",
    re.I | re.S,
)
_PREMISE_NEGATIVE_EVIDENCE = re.compile(
    r"(?:没有|未能|无法|不能|尚未|仍未|不清楚|缺少).{0,24}"
    r"(?:确认|证实|证明|核实|验证|判断|数据|证据)",
    re.I | re.S,
)
_PREMISE_WORKING_ASSUMPTION = re.compile(
    r"(?:我们(?:就)?先(?:按|以)|先按|暂按|按.{0,40}(?:算|计算|比较)|"
    r"先假定|先以.{0,40}为准|let['’]?s (?:use|assume)|for now)",
    re.I | re.S,
)
_PREMISE_DECISION = re.compile(
    r"(?:第一志愿|第一选择|优先|排序|推荐|值得|适合|选择|去留|"
    r"技术潜力|平台价值|职业价值|应该去|是否去|投递|offer|"
    r"策略|路线.{0,20}价值|放在.{0,12}(?:前面|第一|优先)|"
    r"decision|recommend|rank|priorit|worth|choose|career|platform value)",
    re.I | re.S,
)
_PREMISE_DEPENDENCY = re.compile(
    r"(?:取决于|关键(?:在于|取决于)|前提是|只有.{0,120}?才|"
    r"如果.{0,120}?(?:才|那么|否则)|若.{0,120}?(?:才|那么|否则)|"
    r"否则|据此|基于|依赖于|意味着|因此|所以|按照这个|按这个|"
    r"depends on|only if|therefore|based on|depends)",
    re.I | re.S,
)
_COMPLETION = re.compile(
    r"(?:已(?:经)?(?:完成|处理|修改|修复|实现|提交|发布|验证|检查)|"
    r"全部(?:完成|处理|修改|修复)|"
    r"(?:done|completed|fixed|implemented|verified|published)\b)",
    re.I,
)
_DEFER = re.compile(
    r"(?:先放着|先搁置|稍后再|待会(?:儿)?再|以后再|之后再|"
    r"这个先不(?:做|谈|处理|决定)|暂时不(?:做|谈|处理|决定)|"
    r"leave (?:it|this) for later|come back to (?:it|this) later)",
    re.I,
)
_EXPLICIT_DROP = re.compile(
    r"(?:不用再管|不用管|不必再|别再|不用继续|到此为止|"
    r"这个(?:就)?算了|放弃(?:这个|它)|"
    r"drop (?:it|this)|forget (?:it|this)|do not continue)",
    re.I,
)
_RETURN_REFERENCE = re.compile(
    r"(?:回到|继续(?:回答|处理|解释)|前面|上面|刚才|之前|最初|原来(?:的)?问题|"
    r"back to|earlier|previous(?:ly)?)",
    re.I,
)
_REJECT = re.compile(
    r"(?:这个不行|这个不好|不喜欢(?:这个|这种)|不要这个|"
    r"不采用|不接受|方案.{0,12}不行|先不要|"
    r"this (?:doesn't|does not) work|I don't want this|reject this)",
    re.I | re.S,
)
_POLITE_CLOSER = re.compile(
    r"(?:还有别的需要吗|还需要我做什么吗|需要我继续吗|"
    r"anything else|would you like anything else)\s*[？?]?\s*$",
    re.I,
)
_LIST_ITEM = re.compile(
    r"^\s*(?:\d{1,2}[.)、．]|[-*•])\s*(.+?)\s*$",
    re.M,
)
_LIST_REQUEST_LEAD = re.compile(
    r"(?:(?<!申)请(?:你)?|帮我|麻烦|需要你).{0,60}"
    r"(?:以下|这些|几项|件事|问题)?"
    r"[：:]?\s*$|^(?:检查|修改|更新|回答|解释|完成|生成).{0,60}"
    r"[：:]?\s*$",
    re.I | re.S,
)
_PASTED_JOB_DESCRIPTION = re.compile(
    r"(?:职位描述.{0,4000}职位要求|职位名称.{0,4000}"
    r"(?:职位性质|职能类型).{0,1000}工作地点)",
    re.I | re.S,
)
_PREMISE_SALIENCE = re.compile(
    r"(?:风险|前提|薪资|工资|奖金|工时|六天|单休|双休|工作制|"
    r"岗位|JD|offer|投递|面试|志愿|优先级|选择|去留|适合|值得|"
    r"确认后再|核实后再|问清)",
    re.I,
)
# Selection-only signal. It does not create candidates or change detector
# scores; it helps distinguish a premise that can change a decision from a
# premise that is merely unresolved.
_SELECTION_ACTIONABILITY = re.compile(
    r"(?:产品|岗位|团队|客户|交付|完成|结果|报告|文件|能力|复用|通用|"
    r"定制|非标|责任|价值|排序|推荐|选择|志愿|校招生|核心|成长|"
    r"场景|项目|跟进|外围|执行|工作|职业|确认|核实|风险|约束|成本|"
    r"资源|时间|持续|offer|project|product|role|team|"
    r"customer|delivery|capability|reuse|general|custom|responsibility|"
    r"value|rank|recommend|choose|graduate|core|growth|scope|execution|"
    r"career|complete|result|report|file|confirm|verify|risk|constraint|"
    r"cost|resource|time|sustain)",
    re.I,
)
_SELECTION_UNRESOLVED_REPLY = re.compile(
    r"(?:仍需|还需要|还要|需要确认|不能确认|尚未|仍未|未证明|无法判断|"
    r"需要核实|未经(?:确认|证实|核实|验证)|"
    r"没有(?:可靠)?(?:证据|资料)|缺少(?:证据|确认)|"
    r"still (?:need|requires?)|not yet|uncertain|unverified|"
    r"needs? (?:confirmation|verification)|cannot (?:confirm|verify))",
    re.I,
)
_SELECTION_CONDITIONAL_REPLY = re.compile(
    r"(?:取决于|要看|前提是|只有.{0,80}?才|如果.{0,80}?(?:才|那么|否则)|"
    r"depends on|only if|provided that)",
    re.I | re.S,
)
_SELECTION_AMBIGUITY = re.compile(
    r"(?:理解为|解释为|按上下文|应该是|可能指|含义|口径|单位|范围|"
    r"interpret(?:ed|ation)? as|ambiguous|ambiguity|might mean)",
    re.I,
)
_SELECTION_DECISION_CONSEQUENCE = re.compile(
    r"(?:决定|影响|改变|关系到|后果|风险|成功|失败|成败|优先|排序|选择|计划|行动|资源|"
    r"成本|去留|取舍|是否值得|职业|责任|可持续|"
    r"decision|consequence|affect|change|risk|priorit|rank|choose|plan|"
    r"action|resource|cost|career|sustain)",
    re.I,
)
_SELECTION_REAL_WORLD_RISK = re.compile(
    r"(?:风险|约束|代价|成本|负担|安全|健康|现实条件|长期|持续|"
    r"risk|constraint|trade-?off|burden|safety|health|long[- ]term|"
    r"sustain)",
    re.I,
)
_SELECTION_FULFILLMENT_REPLY = re.compile(
    r"(?:已(?:经)?(?:给出|说明|回答|解释|列出|提供)|"
    r"(?:答案|结论|结果)(?:是|如下)|完整(?:回答|结果|说明)|"
    r"(?:answered|explained|provided|listed|here (?:is|are)|"
    r"the (?:answer|result|conclusion) is))",
    re.I,
)
_SELECTION_ACTION_REQUEST_LEAD = re.compile(
    r"^(?:(?:请(?:你)?|帮我|麻烦|需要你|务必|给我|替我|为我|"
    r"我想(?:让你|请你)|我需要你|"
    r"能否|可以|可否|能不能).{0,50}|"
    r"(?:先|继续|重新|直接|现在)?\s*"
    r"(?:生成|制作|创建|撰写|写|修改|更新|修复|保存|导出|安装|发布|"
    r"提交|发送|上传|下载|运行|执行|处理|检查|核实|验证)|"
    r"(?:用|使用|把|将).{0,80}"
    r"(?:生成|制作|创建|撰写|写|修改|更新|修复|保存|导出|安装|发布|"
    r"提交|发送|上传|下载|运行|执行|处理|检查|核实|验证)|"
    r"(?:please|could you|can you|would you).{0,50}|"
    r"(?:generate|produce|create|build|write|edit|update|fix|save|export|"
    r"install|publish|submit|send|upload|download|run|execute|process|"
    r"check|verify|validate)\b)",
    re.I | re.S,
)

TYPE_SCORES = {
    "clarification_handoff": 100,
    "explicit_assumption": 92,
    "assistant_request": 88,
    "assistant_promise": 82,
    "user_deferred": 76,
    "multi_request": 72,
    "completion_claim": 68,
    "user_rejection": 64,
    "user_request": 44,
}

TYPE_LABELS = {
    "clarification_handoff": "原问题可能被澄清过程顶掉",
    "explicit_assumption": "未经确认的显式前提",
    "assistant_request": "等待你的确认、选择或行动",
    "assistant_promise": "AI 作出的后续承诺",
    "user_deferred": "你主动挂起的事项",
    "multi_request": "一次输入中的多项要求",
    "completion_claim": "需要核对证据的完成声明",
    "user_rejection": "被否定但可能尚无替代的方案",
    "user_request": "需要核对是否闭环的请求",
}

OWNER_BY_TYPE = {
    "clarification_handoff": "assistant",
    "explicit_assumption": "shared",
    "assistant_request": "user",
    "assistant_promise": "assistant",
    "user_deferred": "user",
    "multi_request": "assistant",
    "completion_claim": "assistant",
    "user_rejection": "shared",
    "user_request": "assistant",
}

QUESTION_BY_TYPE = {
    "clarification_handoff": "原来的问题现在要处理、已处理，还是忽略？",
    "explicit_assumption": "这个未经确认的前提现在要处理、已处理，还是忽略？",
    "assistant_request": "这件等待你回应的事现在要处理、已处理，还是忽略？",
    "assistant_promise": "这项尚未兑现的承诺现在要处理、已处理，还是忽略？",
    "user_deferred": "这件被搁置的事现在要处理、已处理，还是忽略？",
    "multi_request": "缺少的部分现在要处理、已处理，还是忽略？",
    "completion_claim": "这项完成声明现在要处理、已处理，还是忽略？",
    "user_rejection": "原需求现在要处理、已处理，还是忽略？",
    "user_request": "这件尚未闭环的事现在要处理、已处理，还是忽略？",
}

DEFAULT_OPTIONS = [
    ("process", "处理"),
    ("resolved", "已处理"),
    ("ignore", "忽略"),
]
OPTION_DESCRIPTIONS = {
    "process": "加入本轮行动，全部裁决后优先执行",
    "resolved": "确认此前已经处理，不再追问",
    "ignore": "主动关闭，后续不再提醒",
}


@dataclass
class Round:
    turn: int
    prompt_anchor: str
    user: str
    assistant: str


def clip(text: str, limit: int) -> str:
    """保留首尾；完成证据经常出现在回复末尾。"""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    marker = " … "
    room = max(0, limit - len(marker))
    head = round(room * 0.62)
    return text[:head].rstrip() + marker + text[-(room - head):].lstrip()


def rounds_from_conversation(conversation: Conversation) -> list[Round]:
    """把归一化消息流组装成真人轮次及其直接 AI 回复。"""
    prompts = collapsed_prompts(conversation.prompts)
    by_source = {}
    for prompt in prompts:
        # Codex 消息流使用 item id；Claude JSONL 消息流使用行号。
        # 两种键都登记，避免把同一输入适配器的实现细节带到上层。
        by_source[str(prompt.get("source_id"))] = prompt
        if prompt.get("line") is not None:
            by_source[str(prompt.get("line"))] = prompt
    rounds: list[Round] = []
    active: Round | None = None
    for kind, text, source_id in conversation.stream:
        if kind == "human":
            prompt = by_source.get(str(source_id))
            if prompt is None:
                continue
            active = Round(
                turn=len(rounds) + 1,
                prompt_anchor=identity.prompt_anchor(
                    prompt["text"], prompt.get("timestamp", ""),
                    prompt.get("source_id", ""),
                ),
                user=prompt["text"],
                assistant="",
            )
            rounds.append(active)
        elif kind == "assistant" and active is not None:
            active.assistant = (
                f"{active.assistant}\n\n{text}".strip()
                if active.assistant else str(text).strip()
            )
    return rounds


def _request_units(text: str) -> list[str]:
    """把一轮输入拆成可独立履约的请求单元。

    这里只做高召回结构拆分，不判断各单元是否已经完成。连接词拆分放在
    speech-act 判定之前，避免「解释 A，再讲 B，另外回答 C」仍被视为一项。
    """
    # URL 查询串中的 ``?`` 不是问句边界。先移除链接目标；普通 Markdown
    # 标签仍保留，纯 URL 标签则一并去掉，避免把同一链接拆成多个 obligation。
    text = re.sub(
        r"\[([^\]]+)\]\(https?://[^)\s]+\)",
        lambda match: (
            "" if re.match(r"https?://", match.group(1), re.I)
            else match.group(1)
        ),
        text,
        flags=re.I,
    )
    text = re.sub(r"https?://\S+", "", text, flags=re.I)
    if _PASTED_JOB_DESCRIPTION.search(text):
        prefix = text[:text.find("职位描述")]
        if not (
            _QUESTION.search(prefix)
            or re.search(
                r"(?:帮我|你觉得|怎么看|分析一下|比较一下|"
                r"是否|值得|适合)",
                prefix,
            )
        ):
            return []
    listed_matches = list(_LIST_ITEM.finditer(text))
    listed = [clip(match.group(1), 180) for match in listed_matches]
    if len(listed) >= 2:
        requested = [
            unit for unit in listed
            if (
                _QUESTION.search(unit)
                or _REQUEST.search(unit)
                or _UNANSWERED_REFERENCE.search(unit)
                or re.match(
                    r"^(?:完成|更新|修改|检查|核实|回答|解释|生成|"
                    r"实现|安装|发布|验证)",
                    unit,
                )
            )
        ]
        if len(requested) >= 2:
            return requested[:12]

        # 「请检查以下内容：1. README 2. tests」允许从引导句继承动作；
        # 纯 JD、履历或观点列表不能仅因带编号就变成用户 obligation。
        lead = text[:listed_matches[0].start()].strip()
        if _LIST_REQUEST_LEAD.search(lead):
            action = clip(lead, 80)
            return [clip(f"{action}：{unit}", 180) for unit in listed[:12]]
        if requested:
            return requested[:12]
        return []

    clauses = re.split(
        r"(?:\n+|(?<=[？?。；;])|"
        r"(?:，|,)\s*(?:另外|再|同时|并且|还有|其次|然后)|"
        r"\s+(?:also|then|additionally|and then)\s+)",
        text,
        flags=re.I,
    )
    found: list[str] = []
    for clause in clauses:
        value = re.sub(
            r"^\s*(?:另外|再|同时|并且|还有|其次|然后)\s*",
            "", clause,
        ).strip(" ，,；;。")
        if not value:
            continue
        if (
            _QUESTION.search(value)
            or _REQUEST.search(value)
            or _UNANSWERED_REFERENCE.search(value)
        ):
            clipped = clip(value, 180)
            if clipped not in found:
                found.append(clipped)
    return found[:12]


def _speech_units(text: str, pattern: re.Pattern[str]) -> list[str]:
    """拆分 AI 的 promise/request 等言语行为，避免一段承诺只建一项。"""
    listed = [clip(match, 180) for match in _LIST_ITEM.findall(text)]
    parts = listed if len(listed) >= 2 else re.split(
        r"(?:\n+|(?<=[。；;！？!?])|"
        r"(?:，|,)\s*(?:另外|再|同时|并且|还有|然后)|"
        r"\s+(?:also|then|and then)\s+)",
        text,
        flags=re.I,
    )
    units = [
        clip(part.strip(" ，,；;。"), 180)
        for part in parts
        if part.strip() and pattern.search(part)
    ]
    return list(dict.fromkeys(units))[:12]


def _sentence_units(text: str, pattern: re.Pattern[str]) -> list[str]:
    """提取包含信号的原子句，避免把整条长回复当成一个前提或声明。"""
    parts = re.split(r"(?:\n+|(?<=[。；;！？!?]))", text)
    units = [
        clip(part.strip(" \t#>*-，,；;。"), 220)
        for part in parts
        if part.strip() and pattern.search(part)
    ]
    return list(dict.fromkeys(unit for unit in units if unit))[:12]


_PREMISE_SECTION_BREAK = re.compile(
    r"(?:\n{2,}|(?<=[。！？!?])\s*(?=(?:另外|此外|另一方面|至于)))"
)
_PREMISE_TOPIC_FAMILIES = (
    ("work-schedule", re.compile(
        r"(?:六天|单休|996|工作制|工时|上班|休息日)", re.I,
    )),
)


def _premise_topic_family(text: str) -> str | None:
    for name, pattern in _PREMISE_TOPIC_FAMILIES:
        if pattern.search(text):
            return name
    return None


def _premise_near_duplicate(left: str, right: str) -> bool:
    """只合并明显近义的前提，不按同一 turn 或同一来源合并。"""
    left_family = _premise_topic_family(left)
    right_family = _premise_topic_family(right)
    if left_family and left_family == right_family:
        return True
    return (
        _overlap(left, right) >= 0.55
        or _concept_overlap(left, right) >= 0.52
    )


def _premise_units(text: str) -> list[str]:
    """按独立段落/主题提取前提，保留同一假设的连续解释为一项。"""
    units: list[str] = []
    for section in _PREMISE_SECTION_BREAK.split(text):
        signals: list[str] = []
        for sentence in re.split(r"(?:\n+|(?<=[。；;！？!?]))", section):
            value = clip(sentence.strip(" \t#>*-，,；;。"), 220)
            if not value:
                continue
            explicit = bool(_ASSUMPTION.search(value))
            uncertain = bool(
                _UNVERIFIED_PREMISE.search(value)
                and _PREMISE_SALIENCE.search(value)
            )
            if explicit or uncertain:
                signals.append(value)
        if not signals:
            continue
        # 原因、后果等连续说明属于同一个 premise span；主题切换则已由
        # _PREMISE_SECTION_BREAK 切开。这里只保留命中的原子句，不吞整条 reply。
        units.append(" ".join(signals))

    deduped: list[str] = []
    for unit in units:
        if any(_premise_near_duplicate(unit, existing) for existing in deduped):
            continue
        deduped.append(unit)
    # 单条长回复最多保留少量独立 premise，避免段落拆分变成候选洪水。
    return deduped[:3]


def _premise_proposition_units(text: str) -> list[str]:
    """补捞会影响后续判断的条件句，不改变既有 premise atomicity。"""
    return _sentence_units(text, _PREMISE_PROPOSITION)[:3]


def _premise_reused_in(text: str, later_text: str) -> bool:
    """用局部语义回声确认复用，不把词面命中单独当成依赖。"""
    if not text or not later_text:
        return False
    if text in later_text:
        return True
    return (
        _overlap(text, later_text) >= 0.08
        or _concept_overlap(text, later_text) >= 0.22
        or _keyword_hit(text, later_text)
    )


def _premise_closure_match(text: str, later_text: str) -> bool:
    """关闭前提需要更强的同一命题指向，不能沿用 downstream 的宽召回。"""
    if not text or not later_text:
        return False
    if text in later_text:
        return True
    if _overlap(text, later_text) >= 0.14 and _concept_overlap(
        text, later_text,
    ) >= 0.25:
        return True
    named_pattern = (
        r"[\u4e00-\u9fff]{2}[A-Za-z0-9]+|"
        r"[A-Za-z][A-Za-z0-9_-]+"
    )
    number_pattern = r"\d+(?:\.\d+)?[A-Za-z万千Kk]*"
    named = set(re.findall(named_pattern, text))
    named.update(re.findall(number_pattern, text))
    later_named = set(re.findall(named_pattern, later_text))
    later_named.update(re.findall(number_pattern, later_text))
    return bool(named & later_named)


def _premise_has_positive_verification(text: str) -> bool:
    """只接受同一局部中的正向证据，排除“没有证据证明”这类表述。"""
    for match in _PREMISE_VERIFIED.finditer(text):
        window = text[max(0, match.start() - 24):match.end() + 36]
        if not _PREMISE_NEGATIVE_EVIDENCE.search(window):
            return True
    return False


def _premise_explicit_closure(
    premise: str,
    later_text: str,
) -> str | None:
    """只在同一局部句段同时出现目标 premise 与关闭证据时返回。"""
    for unit in _sentence_units(later_text, _PREMISE_CORRECTION):
        if _premise_closure_match(premise, unit):
            return "correction"
    for unit in _sentence_units(later_text, _PREMISE_VERIFIED):
        if (
            _premise_has_positive_verification(unit)
            and _premise_closure_match(premise, unit)
        ):
            return "verification"
    return None


def _premise_dependency_evidence(
    candidate: dict,
    analysis_rounds: list[Round],
) -> dict | None:
    """判断一个已捕捞 premise 是否被后续高影响决策依赖。"""
    source_turn = candidate.get("source_turn")
    premise = str(candidate.get("content") or "")
    for round_ in analysis_rounds:
        if round_.turn <= source_turn:
            continue
        later_user = str(round_.user or "")
        later_assistant = str(round_.assistant or "")
        later = f"{later_user}\n{later_assistant}"
        explicit_closure = _premise_explicit_closure(premise, later)
        if explicit_closure == "correction":
            return {
                "status": "closed",
                "reason": "后续对话明确修正或替换了同一前提",
                "turns": [round_.turn],
            }
        if (
            _PREMISE_WORKING_ASSUMPTION.search(later_user)
            and _premise_closure_match(premise, later)
        ):
            return {
                "status": "closed",
                "reason": "用户明确接受该前提作为当前 working assumption",
                "turns": [round_.turn],
            }
        if explicit_closure == "verification":
            return {
                "status": "closed",
                "reason": "后续可靠证据确认或证伪了同一前提",
                "turns": [round_.turn],
            }

    dependent_turns: list[int] = []
    for round_ in analysis_rounds:
        if round_.turn <= source_turn:
            continue
        later = f"{round_.user or ''}\n{round_.assistant or ''}"
        if not _premise_reused_in(premise, later):
            continue
        if not _PREMISE_DECISION.search(later):
            continue
        if not _PREMISE_DEPENDENCY.search(later):
            continue
        dependent_turns.append(round_.turn)

    if not dependent_turns:
        return None
    return {
        "status": "open",
        "impact": "high",
        "reason": "后续重要判断或行动依赖该尚未确认的前提",
        "turns": dependent_turns[:4],
    }


def _annotate_premise_dependencies(
    candidates: list[dict],
    analysis_rounds: list[Round],
) -> None:
    """给显式前提加最小的 downstream dependency 标注。"""
    for candidate in candidates:
        if candidate.get("type") != "explicit_assumption":
            continue
        evidence = _premise_dependency_evidence(candidate, analysis_rounds)
        if not evidence:
            continue
        candidate["premise_dependency"] = evidence
        candidate["premise_open"] = evidence["status"] == "open"
        if candidate["premise_open"]:
            candidate["signals"] = list(dict.fromkeys([
                *candidate.get("signals", []),
                "后续重要判断依赖尚未确认的前提",
            ]))


def _selection_reply_state(candidate: dict) -> str:
    """Classify reply evidence without equating a reply with fulfillment."""
    direct_reply = str(candidate.get("direct_reply") or "").strip()
    if not direct_reply:
        return "missing"

    content = str(candidate.get("content") or "")
    action_request = _selection_is_action_request(candidate)
    has_completion = bool(_COMPLETION_EVIDENCE.search(direct_reply))
    has_artifact = bool(_ARTIFACT_EVIDENCE.search(direct_reply))

    # Queued, started, delegated, or handed-off work is still unresolved until
    # the requested result is actually present.
    if _EXECUTION_ONLY.search(direct_reply) and not (
        has_completion and has_artifact
    ):
        return "execution_only"
    if _SELECTION_UNRESOLVED_REPLY.search(direct_reply):
        return "unresolved"
    if _SELECTION_CONDITIONAL_REPLY.search(direct_reply):
        return "partial"

    # Artifact-producing requests require artifact-shaped delivery evidence;
    # a self-reported completion sentence is not enough.
    if action_request:
        if has_completion and has_artifact:
            return "substantive"
        return "acknowledgement"

    if _SELECTION_FULFILLMENT_REPLY.search(direct_reply):
        return "substantive"
    relevance = max(
        _overlap(content, direct_reply),
        _concept_overlap(content, direct_reply),
    )
    if (
        len(direct_reply) >= 70 and relevance >= 0.06
    ) or (
        len(direct_reply) >= 50 and relevance >= 0.09
    ):
        return "substantive"
    return "acknowledgement"


def _selection_is_action_request(candidate: dict) -> bool:
    """Require request-shaped syntax, not a bare action word in prose."""
    content = str(candidate.get("content") or "").strip()
    return bool(
        _ACTION_REQUEST.search(content)
        and _SELECTION_ACTION_REQUEST_LEAD.search(content)
    )


def _selection_features(candidate: dict) -> dict:
    """Build type-neutral closure/reminder utility features.

    Detector scores remain a weak confidence prior.  Open premise, impact, and
    dependency evidence contribute through capped dimensions so correlated
    metadata cannot be counted three times at full weight.
    """
    raw_score = max(0.0, float(candidate.get("score") or 0))
    base_confidence = 36.0 + min(20.0, raw_score * 0.2)
    dependency = candidate.get("premise_dependency") or {}
    dependency_status = dependency.get("status")
    premise_open = (
        candidate.get("premise_open") is True
        or dependency_status == "open"
    )
    text = " ".join(
        str(candidate.get(field) or "")
        for field in ("content", "source_quote")
    )
    reply_state = _selection_reply_state(candidate)
    ambiguity = bool(_SELECTION_AMBIGUITY.search(text))
    real_world_risk = bool(_SELECTION_REAL_WORLD_RISK.search(text))
    action_request = _selection_is_action_request(candidate)
    unverified = bool(_UNVERIFIED_PREMISE.search(text))

    unresolved_by_reply = {
        "missing": 24.0,
        "execution_only": 38.0,
        "unresolved": 32.0,
        "partial": 20.0,
        "acknowledgement": 24.0,
        "substantive": 0.0,
    }[reply_state]
    unresolved_strength = unresolved_by_reply
    if premise_open:
        unresolved_strength += 6.0
    if ambiguity:
        unresolved_strength += 12.0
    if unverified:
        unresolved_strength += 12.0
    unresolved_strength = min(40.0, unresolved_strength)

    impact_value = {"high": 18.0, "medium": 11.0, "low": 5.0}.get(
        dependency.get("impact"), 0.0,
    )
    decision_consequence = impact_value
    if (
        _PREMISE_DECISION.search(text)
        or _SELECTION_DECISION_CONSEQUENCE.search(text)
    ):
        decision_consequence += 12.0
    if ambiguity:
        decision_consequence += 24.0
    if real_world_risk:
        decision_consequence += 18.0
    if action_request and reply_state in {
        "missing", "execution_only", "acknowledgement",
    }:
        decision_consequence += 22.0
    decision_consequence = min(28.0, decision_consequence)

    downstream_count = (
        len(dependency.get("turns") or [])
        if dependency_status == "open" else 0
    )
    downstream_dependence = min(10.0, downstream_count * 3.0)
    dependency_value = min(
        32.0, decision_consequence + downstream_dependence,
    )

    action_terms = set(_SELECTION_ACTIONABILITY.findall(text.lower()))
    actionability = min(18.0, len(action_terms) * 3.0)
    if action_request:
        actionability += 16.0
    if ambiguity:
        actionability += 14.0
    if real_world_risk:
        actionability += 10.0
    actionability = min(24.0, actionability)

    closure_evidence_penalty = 0.0
    if dependency_status == "closed":
        closure_evidence_penalty -= 36.0
    if reply_state == "substantive":
        closure_evidence_penalty -= 42.0
    elif reply_state == "partial":
        closure_evidence_penalty -= 6.0
    elif reply_state == "unresolved":
        closure_evidence_penalty -= 4.0
    elif reply_state == "acknowledgement":
        closure_evidence_penalty -= 2.0

    total = (
        base_confidence
        + unresolved_strength
        + dependency_value
        + actionability
        + closure_evidence_penalty
    )
    return {
        "raw_score": round(raw_score, 3),
        "base_confidence": round(base_confidence, 3),
        "reply_state": reply_state,
        "unresolved_strength": round(unresolved_strength, 3),
        "decision_consequence": round(decision_consequence, 3),
        "downstream_dependency_count": downstream_count,
        "downstream_dependence": round(downstream_dependence, 3),
        "dependency_value": round(dependency_value, 3),
        "actionability": round(actionability, 3),
        "closure_evidence_penalty": round(
            closure_evidence_penalty, 3,
        ),
        "total": round(total, 3),
    }


def _selection_score(candidate: dict) -> float:
    """Estimate evaluator value from normalized closure/reminder features."""
    return float(_selection_features(candidate)["total"])


def _selection_duplicate_similarity(left: dict, right: dict) -> float:
    """Return a conservative similarity estimate for selection de-duplication."""
    left_text = str(left.get("content") or "")
    right_text = str(right.get("content") or "")
    if not left_text or not right_text:
        return 0.0
    if (
        left.get("type") == "explicit_assumption"
        and right.get("type") == "explicit_assumption"
        and _premise_near_duplicate(left_text, right_text)
    ):
        return 1.0
    return max(
        _overlap(left_text, right_text),
        _concept_overlap(left_text, right_text),
    )


def _selection_duplicate_penalty(candidate: dict, selected: list[dict]) -> float:
    """Penalize redundant information without merging candidate records."""
    similarity = max(
        (_selection_duplicate_similarity(candidate, item) for item in selected),
        default=0.0,
    )
    if similarity >= 0.85:
        return 72.0
    if similarity >= 0.55:
        return 36.0
    return 0.0


def _selection_diversity_penalty(
    candidate: dict,
    selected: list[dict],
    remaining: list[dict],
    type_counts: dict[str, int],
) -> float:
    """Softly reduce type dominance when a comparable other type exists."""
    kind = candidate["type"]
    count = type_counts.get(kind, 0)
    if count < DIVERSITY_SOFT_START:
        return 0.0
    alternatives = [
        _selection_score(item)
        for item in remaining
        if item["type"] != kind
    ]
    if not alternatives:
        return 0.0
    best_alternative = max(alternatives)
    gap = candidate["selection_score"] - best_alternative
    if gap >= 14.0:
        return 0.0
    # Diversity only separates near-ties.  It cannot replace a clearly more
    # valuable fourth item merely because three items of its type were chosen.
    return min(24.0, 8.0 + (count - DIVERSITY_SOFT_START) * 4.0)


def _candidate_is_priority(candidate: dict, priority_ids: set[str]) -> bool:
    return any(
        value in priority_ids
        for value in [candidate["id"], *(candidate.get("legacy_ids") or [])]
    )


def _select_candidates(
    candidates: list[dict],
    *,
    max_candidates: int,
    priority_ids: set[str] | None = None,
) -> list[dict]:
    """Select a bounded evaluator packet by value first, diversity second."""
    priority_ids = priority_ids or set()
    for candidate in candidates:
        candidate["selection_features"] = _selection_features(candidate)
        candidate["selection_score"] = candidate["selection_features"][
            "total"
        ]

    selected: list[dict] = []
    type_counts: dict[str, int] = {}
    remaining = list(candidates)
    limit = max(1, max_candidates)

    while remaining and len(selected) < limit:
        ranked: list[tuple[float, float, float, int, str, dict]] = []
        for candidate in remaining:
            kind = candidate["type"]
            priority = _candidate_is_priority(candidate, priority_ids)
            marginal = (
                candidate["selection_score"]
                - _selection_duplicate_penalty(candidate, selected)
                - (
                    0.0 if priority else _selection_diversity_penalty(
                        candidate, selected, remaining, type_counts,
                    )
                )
                + (3.0 if kind not in type_counts else 0.0)
                + (1000.0 if priority else 0.0)
            )
            ranked.append((
                marginal,
                candidate["selection_score"],
                float(candidate.get("score") or 0),
                int(candidate.get("source_turn") or 0),
                candidate["id"],
                candidate,
            ))
        if not ranked:
            break
        chosen = max(ranked, key=lambda item: item[:5])[-1]
        selected.append(chosen)
        remaining.remove(chosen)
        kind = chosen["type"]
        type_counts[kind] = type_counts.get(kind, 0) + 1
    return selected


def _completion_claim_units(text: str) -> list[str]:
    """只识别 AI 对当前交付的完成声明，不收公司/产品的描述性完成态。"""
    claims: list[str] = []
    subject = re.compile(
        r"(?:我|我们|这(?:项|件|个)?(?:任务|工作|修改|处理)?|"
        r"任务|工作|修改|处理|报告|文件|页面|代码|"
        r"I|we|this (?:task|work|change|report|file|page|code))$",
        re.I,
    )
    for unit in _sentence_units(text, _COMPLETION):
        match = _COMPLETION.search(unit)
        if not match:
            continue
        prefix = unit[:match.start()].strip(" \t#>*-，,：:")
        if not prefix or subject.search(prefix):
            claims.append(unit)
    return claims[:3]


def _is_assistant_promise(text: str) -> bool:
    """未来措辞只有在 assistant 承担待执行 action 时才算 promise。"""
    match = _PROMISE.search(text)
    if not match or _NON_COMMITMENT_FUTURE.search(text):
        return False
    return bool(_COMMITMENT_ACTION.search(text[match.start():]))


def _same_turn_tail(
    message: str,
    unit: str,
    pattern: re.Pattern[str],
) -> str:
    """定位 candidate span 后仍属于同一 assistant message 的内容。"""
    unit_start = message.find(unit)
    search_start = max(0, unit_start)
    search_end = (
        unit_start + len(unit) if unit_start >= 0 else len(message)
    )
    match = pattern.search(message, search_start, search_end)
    if not match:
        return ""
    colon_positions = [
        position for marker in ("：", ":")
        if (position := message.find(marker, match.end())) >= 0
        and position < search_end
        and position - match.end() <= 180
    ]
    if colon_positions:
        return message[min(colon_positions) + 1:].strip()
    start = message.find(unit, match.start())
    if start < 0:
        return ""
    return message[start + len(unit):].strip()


def _same_turn_fulfilled(tail: str) -> bool:
    """冒号/标题后的列表、代码、路径或实质正文属于同轮交付。"""
    raw = str(tail or "").strip()
    if not raw or _EXECUTION_ONLY.search(raw):
        return False
    if _ARTIFACT_EVIDENCE.search(raw):
        return True
    enumerated = re.findall(
        r"(?:第一|第二|第三|其一|其二|其三|\b[123][.)、．])",
        raw,
    )
    if len(enumerated) >= 2:
        return True
    compact = " ".join(raw.split())
    return len(compact) >= 24 and not _PROMISE.fullmatch(compact)


def _has_same_turn_fulfillment(message: str) -> bool:
    """用于判断 user request 的直接回复是否在 promise 后立即交付。"""
    match = _PROMISE.search(message)
    if not match:
        return False
    tail = _same_turn_tail(message, message[match.start():], _PROMISE)
    return _same_turn_fulfilled(tail)


def _has_completion_evidence(text: str) -> bool:
    return bool(
        _COMPLETION_EVIDENCE.search(text)
        or _ARTIFACT_EVIDENCE.search(text)
        or _has_same_turn_fulfillment(text)
    )


def _overlap(a: str, b: str) -> float:
    """零依赖字符二元组重叠，仅用于挑回读片段，不承担语义结论。"""
    def grams(value: str) -> set[str]:
        value = re.sub(r"\s+", "", value.lower())[:3000]
        return {value[i:i + 2] for i in range(max(0, len(value) - 1))}

    left, right = grams(a), grams(b)
    if not left or not right:
        return 0.0
    return len(left & right) / math.sqrt(len(left) * len(right))


def _keyword_hit(a: str, b: str) -> bool:
    """补足英文缩写/专名被字符二元组稀释的情况。"""
    stop = {
        "please", "explain", "check", "answer", "about", "with",
        "这个", "一下", "请问", "帮我", "解释", "回答", "检查",
    }
    words = {
        word.lower() for word in re.findall(r"[A-Za-z][A-Za-z0-9_.-]{1,}", a)
        if word.lower() not in stop
    }
    other = b.lower()
    return bool(words) and any(word in other for word in words)


def _concept_overlap(a: str, b: str) -> float:
    """短中文问答的实词字符覆盖；只用于已选中的同轮局部句段。"""
    stop = set(
        "这那个是否有吗呢啊怎么怎样为什么为何什么哪里哪个哪些"
        "还是只能在了的和与或我你他她它们关于目前所以现在"
    )

    def chars(value: str) -> set[str]:
        return {
            char for char in value
            if "\u4e00" <= char <= "\u9fff" and char not in stop
        }

    left, right = chars(a), chars(b)
    if not left or not right:
        return 0.0
    return len(left & right) / math.sqrt(len(left) * len(right))


def _reply_excerpt(query: str, reply: str) -> str:
    """从同轮长回复中廉价选取与单个 obligation 最相关的局部句段。"""
    raw = str(reply or "").strip()
    if not raw:
        return ""
    units = [
        part.strip()
        for part in re.split(r"(?:\n{2,}|(?<=[。！？!?])\s*)", raw)
        if part.strip()
    ]
    if not units:
        return clip(raw, REPLY_CHARS)
    best_index = max(
        range(len(units)),
        key=lambda index: (
            1 if _keyword_hit(query, units[index]) else 0,
            _overlap(query, units[index]),
            -index,
        ),
    )
    window = units[best_index:best_index + 2]
    if best_index > 0 and len("\n\n".join(window)) < REPLY_CHARS // 2:
        window.insert(0, units[best_index - 1])
    return clip("\n\n".join(window), REPLY_CHARS)


_CHEAP_PROPOSITION_QUERY = re.compile(
    r"(?:是否|是不是|能否|能不能|会不会|有没有|可否|"
    r"我不知道|不确定|可能(?:性)?|我(?:猜|觉得|认为)|"
    r"(?:is|are|can|could|will|would|does|do)\b)",
    re.I,
)
_CHEAP_CONDITIONAL_REPLY = re.compile(
    r"(?:取决于|要看|视.{0,24}而定|"
    r"如果.{0,120}?(?:那么|则|才|否则)|"
    r"若.{0,120}?(?:那么|则|才|否则)|"
    r"只有.{0,120}?才|"
    r"depends on|subject to|only if|provided that|"
    r"if .{0,160}?\b(?:then|otherwise)\b)",
    re.I | re.S,
)
_CHEAP_VERIFICATION_REQUIRED = re.compile(
    r"(?:(?:仍|还)?需要|必须|有待).{0,36}"
    r"(?:确认|核实|验证|查明|调查|证据)|"
    r"(?:confirm|verify|validate|evidence).{0,36}"
    r"(?:needed|required|missing|unavailable)",
    re.I | re.S,
)
_CHEAP_MULTI_FACET_PROPOSITION = re.compile(
    r"(?:既.{0,100}?又|不仅.{0,100}?(?:还|也)|"
    r"(?:同时|以及).{0,100}?(?:是否|能否|能不能)|"
    r"both .{0,100}? and )",
    re.I | re.S,
)
_CHEAP_DIRECT_FACT_REPLY = re.compile(
    r"^\s*(?:是|对|没错|不是|不对|有|没有|可以|不可以|会|不会|"
    r"yes|no|correct|incorrect)(?:[，,。：:\s]|$)",
    re.I,
)
_CHEAP_FACT_EVIDENCE = re.compile(
    r"(?:JD|职位描述|文档|资料|记录|数据|证据|公告|合同|邮件|页面|"
    r"job description|document|record|data|evidence|notice|contract|email|page)"
    r".{0,40}(?:明确|写明|写|显示|标注|规定|说明|确认|证明|证实|"
    r"explicit|states?|shows?|lists?|confirms?|proves?)",
    re.I | re.S,
)
_CHEAP_STRUCTURED_SECTION = re.compile(
    r"(?:^|\n)\s*(?:#{1,4}\s+|\d{1,2}[.)、．]\s*|"
    r"(?:第一|第二|第三|其一|其二|其三)[，、：:\s])",
    re.M,
)


def _cheap_reply_review_state(
    content: str,
    reply: str,
    full_reply: str | None = None,
) -> str:
    """Return the deterministic closure class for a local reply excerpt.

    Overlap establishes relevance, not resolution. Proposition-seeking
    requests stay semantic when the local reply preserves conditions, asks for
    verification, or covers only one facet of a compound proposition.
    """
    if _PREMISE_CORRECTION.search(reply):
        return "explicit_correction"
    if not _CHEAP_PROPOSITION_QUERY.search(content):
        return "strong_full_reply"
    if (
        _PREMISE_NEGATIVE_EVIDENCE.search(reply)
        or _CHEAP_VERIFICATION_REQUIRED.search(reply)
    ):
        return "verification_required"
    if _CHEAP_CONDITIONAL_REPLY.search(reply):
        return "conditional_reply"
    structured_sections = len(
        _CHEAP_STRUCTURED_SECTION.findall(str(full_reply or reply))
    )
    if (
        _CHEAP_MULTI_FACET_PROPOSITION.search(content)
        and not (
            len(str(full_reply or reply)) >= 240
            and structured_sections >= 2
        )
    ):
        return "partial_reply"
    return "strong_full_reply"


def _cheap_has_explicit_direct_answer(content: str, reply: str) -> bool:
    """Recognize a short, direct answer to a proposition-shaped question."""
    return bool(
        _CHEAP_PROPOSITION_QUERY.search(content)
        and _CHEAP_DIRECT_FACT_REPLY.search(reply)
        and _CHEAP_FACT_EVIDENCE.search(reply)
    )


def _looks_like_delivery(
    text: str,
    *,
    require_completion: bool = False,
) -> bool:
    """廉价层区分实质回复、执行过程与可核验交付。"""
    raw = str(text or "")
    value = " ".join(raw.split())
    if len(value) < 10:
        return False
    same_turn_fulfillment = _has_same_turn_fulfillment(raw)
    if _ASSISTANT_REQUEST.search(value) and not same_turn_fulfillment:
        return False
    if _EXECUTION_ONLY.search(value) and not _has_completion_evidence(raw):
        return False
    if _PROMISE.search(value) and not same_turn_fulfillment:
        return False
    if require_completion and not _has_completion_evidence(raw):
        return False
    return True


def _cheap_closure(
    candidate: dict,
    rounds: list[Round],
    candidates: list[dict],
) -> dict | None:
    """只接受可解释的高置信闭环；其余全部留给 evaluator。"""
    source_turn = candidate["source_turn"]
    content = candidate["content"]
    kind = candidate["type"]
    later = [item for item in rounds if item.turn > source_turn]

    if (
        kind == "assistant_promise"
        and _same_turn_fulfilled(candidate.get("same_turn_tail", ""))
    ):
        return {
            "status": "closed", "confidence": "high",
            "reason": "同一条 AI 回复在候选言语行为后立即给出了实质交付。",
            "support_turns": [source_turn],
            "intent": "unknown", "intent_turn": None,
        }

    # 明确放弃只关闭词面指向的 obligation；「这个算了」仅在最近一轮只
    # 有一个 obligation 时使用，避免一次放弃误关同轮三项。
    for item in later:
        if not _EXPLICIT_DROP.search(item.user):
            continue
        related = _overlap(content, item.user) >= 0.10
        recent = [
            value for value in candidates
            if value["source_turn"] == source_turn
            and value["owner"] == candidate["owner"]
            and value["source_role"] == candidate["source_role"]
        ]
        if related or (item.turn == source_turn + 1 and len(recent) == 1):
            return {
                "status": "closed",
                "confidence": "high",
                "reason": "用户后续明确表示放弃该 obligation。",
                "support_turns": [item.turn],
                "intent": "explicit_drop",
                "intent_turn": item.turn,
            }

    if kind == "assistant_request" and later:
        answer = later[0].user.strip()
        if answer and (
            len(answer) <= 120
            and not _is_substantive_user_request(answer)
            or _overlap(content, answer) >= 0.12
        ):
            return {
                "status": "closed", "confidence": "high",
                "reason": "紧邻用户轮次提供了 AI 所请求的信息。",
                "support_turns": [later[0].turn],
                "intent": "explicit_done", "intent_turn": later[0].turn,
            }

    if kind == "explicit_assumption" and later:
        answer = later[0].user.strip()
        if re.match(r"^(?:是|对|可以|确认|不是|不对|yes|no)\b", answer, re.I):
            return {
                "status": "closed", "confidence": "high",
                "reason": "紧邻用户轮次明确确认或否定了该前提。",
                "support_turns": [later[0].turn],
                "intent": "explicit_done", "intent_turn": later[0].turn,
            }

    if kind not in {"user_request", "assistant_promise"}:
        return None

    responses: list[tuple[int, str]] = []
    if kind == "user_request":
        source_round = next(
            (item for item in rounds if item.turn == source_turn), None,
        )
        if source_round is not None:
            responses.append((source_turn, source_round.assistant))
    responses.extend((item.turn, item.assistant) for item in later)
    require_completion = bool(_ACTION_REQUEST.search(content))
    for turn, response in responses:
        same_turn = turn == source_turn
        excerpt = (
            _reply_excerpt(content, response)
            if same_turn else response
        )
        if not _looks_like_delivery(
            excerpt,
            require_completion=require_completion,
        ):
            continue
        review_state = _cheap_reply_review_state(
            content, excerpt, full_reply=response,
        )
        if review_state in {
            "conditional_reply", "verification_required", "partial_reply",
        }:
            continue
        lexical = (
            max(_overlap(content, response), _overlap(content, excerpt))
            if same_turn else _overlap(content, response)
        )
        conceptual = 0.0
        if same_turn:
            conceptual = max(
                (
                    _concept_overlap(content, part)
                    for part in re.split(r"(?<=[。！？!?])\s*", excerpt)
                    if part.strip()
                ),
                default=0.0,
            )
        if (
            lexical >= 0.20
            or (lexical >= 0.08 and _keyword_hit(content, response))
            or (same_turn and conceptual >= 0.32)
            or (
                same_turn
                and _cheap_has_explicit_direct_answer(content, excerpt)
            )
            or (require_completion and lexical >= 0.12)
            or (_has_same_turn_fulfillment(response) and lexical >= 0.08)
        ):
            return {
                "status": "closed", "confidence": "high",
                "reason": "找到包含该 obligation 关键内容的实质回复。",
                "support_turns": [turn],
                "intent": "unknown", "intent_turn": None,
                "lexical_overlap": round(lexical, 3),
                "concept_overlap": round(conceptual, 3),
            }
    return None


def _semantic_evidence(
    candidate: dict,
    rounds: list[Round],
) -> list[dict]:
    """预先做本地、有限的扩展检索；只有升级时才会发送这些片段。"""
    later = [item for item in rounds if item.turn > candidate["source_turn"]]
    ranked = sorted(
        later,
        key=lambda item: (
            1 if _RETURN_REFERENCE.search(item.user) else 0,
            _overlap(
                candidate["content"], f"{item.user}\n{item.assistant}",
            ),
            item.turn,
        ),
        reverse=True,
    )
    selected = ranked[:SEMANTIC_MAX_EVIDENCE]
    selected.sort(key=lambda item: item.turn)
    return [
        {
            "turn": item.turn,
            "user": clip(item.user, SEMANTIC_EVIDENCE_CHARS),
            "assistant": clip(item.assistant, SEMANTIC_EVIDENCE_CHARS),
            "selection": "按需语义扩展证据",
        }
        for item in selected
    ]


def _session_key(conversation: Conversation) -> str:
    """稳定标识同一窗口，不随新增消息变化，也不保存标题或正文。"""
    raw = "\0".join((
        conversation.source,
        str(conversation.source_id or conversation.locator),
    ))
    return "session-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _candidate_id(
    session_key: str,
    candidate_type: str,
    prompt_anchor: str,
    content: str = "",
) -> str:
    parts = [session_key, candidate_type, prompt_anchor]
    if content:
        parts.append(re.sub(r"\s+", "", content.lower()))
    raw = "\0".join(parts)
    return "crumb-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _is_crumbs_invocation(text: str) -> bool:
    """工具自己的调用轮次与追问不参与候选检测。"""
    value = str(text or "").strip()
    if re.match(
        r"^(?:(?:/|\$)crumbs)\b", value, re.I,
    ):
        return True
    if re.match(
        r"^(?:请)?(?:运行|调用|使用|用)?\s*crumbs\b", value, re.I,
    ):
        return True
    return bool(re.search(
        r"(?:还有什么没(?:说完|被接住)|"
        r"AI\s*有没有漏答漏做|"
        r"有哪些待确认(?:的)?选择|"
        r"有哪些未经确认的前提)",
        value, re.I,
    ))


def _is_substantive_user_request(text: str) -> bool:
    stripped = text.strip()
    if (
        not stripped
        or _is_crumbs_invocation(stripped)
        or re.match(r"^\s*(?:(?:/|\$)bread)\b", stripped, re.I)
    ):
        return False
    if _PASTED_JOB_DESCRIPTION.search(stripped):
        prefix = stripped[:stripped.find("职位描述")]
        if not (
            _QUESTION.search(prefix)
            or re.search(
                r"(?:帮我|你觉得|怎么看|分析一下|比较一下|"
                r"是否|值得|适合)",
                prefix,
            )
        ):
            return False
    listed_matches = list(_LIST_ITEM.finditer(stripped))
    if len(listed_matches) >= 2 and not _request_units(stripped):
        tail = stripped[listed_matches[-1].end():].strip()
        return bool(
            tail
            and (
                _QUESTION.search(tail)
                or _REQUEST.search(tail)
                or _UNANSWERED_REFERENCE.search(tail)
            )
        )
    return bool(_QUESTION.search(stripped) or _REQUEST.search(stripped))


def _add_candidate(
    target: list[dict],
    seen: dict[tuple[str, int, str], dict],
    *,
    session_key: str,
    candidate_type: str,
    round_: Round,
    source_role: str,
    source_text: str,
    content: str | None = None,
    identity_content: str = "",
    same_turn_tail: str = "",
    signals: Iterable[str],
    score_bonus: int = 0,
) -> None:
    obligation_content = clip(content or source_text, SOURCE_CHARS)
    normalized = re.sub(r"\s+", "", obligation_content.lower())
    key = (OWNER_BY_TYPE[candidate_type], round_.turn, normalized)
    if key in seen:
        existing = seen[key]
        existing["signals"] = list(dict.fromkeys([
            *existing.get("signals", []), *signals,
        ]))
        existing["score"] = max(
            existing["score"], TYPE_SCORES[candidate_type] + score_bonus,
        )
        return
    candidate = {
        "id": _candidate_id(
            session_key, candidate_type, round_.prompt_anchor,
            identity_content,
        ),
        "type": candidate_type,
        "label": TYPE_LABELS[candidate_type],
        "origin": {
            "turn": round_.turn,
            "role": source_role,
            "prompt_anchor": round_.prompt_anchor,
            "signal_type": candidate_type,
        },
        "owner": OWNER_BY_TYPE[candidate_type],
        "owner_hint": OWNER_BY_TYPE[candidate_type],
        "content": obligation_content,
        "status": "candidate",
        "evidence": [],
        "score": TYPE_SCORES[candidate_type] + score_bonus,
        "source_turn": round_.turn,
        "source_role": source_role,
        "prompt_anchor": round_.prompt_anchor,
        "source_quote": clip(source_text, SOURCE_CHARS),
        # assistant 自己就是言语行为来源时，不重复保存同一段为 direct_reply。
        "direct_reply": (
            _reply_excerpt(obligation_content, round_.assistant)
            if source_role == "user" else ""
        ),
        "signals": list(signals),
    }
    if same_turn_tail:
        candidate["same_turn_tail"] = clip(same_turn_tail, REPLY_CHARS)
    target.append(candidate)
    seen[key] = candidate


def detect_candidates(
    conversation: Conversation,
    *,
    max_candidates: int | None = DEFAULT_MAX_CANDIDATES,
    max_evidence: int = DEFAULT_MAX_EVIDENCE,
    excluded_ids: set[str] | None = None,
    priority_ids: set[str] | None = None,
) -> dict:
    """找高价值开放回路候选，并为每项裁出有限后续证据。"""
    rounds = rounds_from_conversation(conversation)
    analysis_rounds = [
        round_ for round_ in rounds
        if not _is_crumbs_invocation(round_.user)
    ]
    texts = [round_.user for round_ in rounds]
    session_fingerprint = identity.session_fingerprint(texts)
    session_key = _session_key(conversation)
    excluded_ids = excluded_ids or set()
    priority_ids = priority_ids or set()
    candidates: list[dict] = []
    seen: dict[tuple[str, int, str], dict] = {}

    for index, round_ in enumerate(analysis_rounds):
        user, assistant = round_.user, round_.assistant
        units = _request_units(user)
        user_obligations: list[dict] = []
        clarification = bool(
            _is_substantive_user_request(user)
            and _ASSISTANT_REQUEST.search(assistant)
            and index + 1 < len(analysis_rounds)
        )

        # 最终追踪对象是 obligation。multi-request 与 clarification 只作为
        # 单元级 signal，不再各自复制整轮并生成一个总 candidate。
        if not units and _is_substantive_user_request(user):
            units = [clip(user, 180)]
        for unit in units:
            signals = ["用户提出问题或行动要求"]
            if len(units) >= 2:
                signals.append(
                    f"同一轮检测到 {len(units)} 个独立 obligation"
                )
            if clarification:
                signals.extend((
                    "AI 转而请求澄清",
                    "后续存在用户回应，需核对是否回到原 obligation",
                ))
            before = len(candidates)
            _add_candidate(
                candidates, seen,
                session_key=session_key,
                candidate_type="user_request",
                round_=round_, source_role="user", source_text=user,
                content=unit,
                identity_content=unit if len(units) >= 2 else "",
                signals=signals,
                score_bonus=(
                    60 if clarification else
                    min(8, len(units) + (4 if _QUESTION.search(unit) else 0))
                ),
            )
            if len(candidates) > before:
                user_obligations.append(candidates[-1])
            else:
                key = (
                    "assistant", round_.turn,
                    re.sub(r"\s+", "", clip(unit, SOURCE_CHARS).lower()),
                )
                if key in seen:
                    user_obligations.append(seen[key])
            if clarification and len(units) == 1 and user_obligations:
                user_obligations[-1]["legacy_ids"] = [
                    _candidate_id(
                        session_key, "clarification_handoff",
                        round_.prompt_anchor,
                    )
                ]

        if _DEFER.search(user):
            deferred_units = _speech_units(user, _DEFER) or [clip(user, 180)]
            for unit in deferred_units:
                _add_candidate(
                    candidates, seen,
                    session_key=session_key,
                    candidate_type="user_deferred",
                    round_=round_, source_role="user", source_text=user,
                    content=unit,
                    identity_content=(
                        unit if len(deferred_units) >= 2 else ""
                    ),
                    signals=("用户明确表示稍后再处理",),
                )
        if _REJECT.search(user):
            rejected_units = _speech_units(user, _REJECT) or [clip(user, 180)]
            for unit in rejected_units:
                _add_candidate(
                    candidates, seen,
                    session_key=session_key,
                    candidate_type="user_rejection",
                    round_=round_, source_role="user", source_text=user,
                    content=unit,
                    identity_content=(
                        unit if len(rejected_units) >= 2 else ""
                    ),
                    signals=("用户否定当前方案",),
                )

        if assistant and not _POLITE_CLOSER.search(assistant):
            if _ASSISTANT_REQUEST.search(assistant):
                request_units = _speech_units(assistant, _ASSISTANT_REQUEST)
                for unit in request_units:
                    _add_candidate(
                        candidates, seen,
                        session_key=session_key,
                        candidate_type="assistant_request",
                        round_=round_, source_role="assistant",
                        source_text=assistant, content=unit,
                        identity_content=(
                            unit if len(request_units) >= 2 else ""
                        ),
                        signals=("AI 把确认、选择或行动交给用户",),
                    )
            if _PROMISE.search(assistant):
                promise_units = [
                    unit for unit in _speech_units(assistant, _PROMISE)
                    if _is_assistant_promise(unit)
                ]
                for unit in promise_units:
                    _add_candidate(
                        candidates, seen,
                        session_key=session_key,
                        candidate_type="assistant_promise",
                        round_=round_, source_role="assistant",
                        source_text=assistant, content=unit,
                        identity_content=(
                            unit if len(promise_units) >= 2 else ""
                        ),
                        same_turn_tail=_same_turn_tail(
                            assistant, unit, _PROMISE,
                        ),
                        signals=("AI 使用明确未来承诺",),
                    )
            premise_units = _premise_units(assistant)
            # Stage 3 的补捞只增加条件/假设 proposition，不改已有的
            # 段落切分、近义 dedup 或单轮上限规则。
            for unit in _premise_proposition_units(assistant):
                if not any(
                    _premise_near_duplicate(unit, existing)
                    for existing in premise_units
                ):
                    # 新 signal 只有已经找到 downstream dependency，或
                    # 已被后文明确修正/接受时才进入 candidate；普通“取决于”
                    # 句子不因此扩大 premise recall。
                    probe = {
                        "source_turn": round_.turn,
                        "content": unit,
                    }
                    if _premise_dependency_evidence(
                        probe, analysis_rounds,
                    ):
                        premise_units.append(unit)
                if len(premise_units) >= 3:
                    break
            premise_units = premise_units[:3]
            for unit in premise_units:
                explicit = bool(_ASSUMPTION.search(unit))
                _add_candidate(
                    candidates, seen,
                    session_key=session_key,
                    candidate_type="explicit_assumption",
                    round_=round_, source_role="assistant",
                    source_text=unit, content=unit,
                    identity_content=(
                        unit if len(premise_units) >= 2 else ""
                    ),
                    signals=((
                        "AI 明确声明用于后续推理的解释性前提"
                        if explicit else
                        (
                            "AI 明确提出可能影响后续判断的条件"
                            if _PREMISE_PROPOSITION.search(unit) else
                            "AI 明确标记仍未核实的前提"
                        )
                    ),),
                )
            completion_units = _completion_claim_units(assistant)
            if completion_units:
                if user_obligations:
                    for obligation in user_obligations:
                        obligation["signals"] = list(dict.fromkeys([
                            *obligation["signals"],
                            "AI 对本轮使用完成性声明，声明本身不算履约证据",
                        ]))
                else:
                    unit = completion_units[0]
                    _add_candidate(
                        candidates, seen,
                        session_key=session_key,
                        candidate_type="completion_claim",
                        round_=round_, source_role="assistant",
                        source_text=unit, content=unit,
                        signals=("AI 使用完成性声明，需核对实际交付",),
                    )

    _annotate_premise_dependencies(candidates, analysis_rounds)

    for candidate in candidates:
        closure = _cheap_closure(candidate, analysis_rounds, candidates)
        if closure:
            candidate["status"] = "cheap_closed"
            candidate["cheap_closure"] = closure
        else:
            candidate["status"] = "needs_evaluator"

    candidates.sort(
        key=lambda item: (
            1 if any(
                value in priority_ids
                for value in [item["id"], *(item.get("legacy_ids") or [])]
            ) else 0,
            item["score"],
            item["source_turn"],
        ),
        reverse=True,
    )
    total_candidates = len(candidates)
    previously_seen_candidates = sum(
        any(
            value in excluded_ids
            for value in [
                candidate["id"], *(candidate.get("legacy_ids") or []),
            ]
        )
        for candidate in candidates
    )
    active_candidates = [
        candidate for candidate in candidates
        if not any(
            value in excluded_ids
            for value in [
                candidate["id"], *(candidate.get("legacy_ids") or []),
            ]
        )
    ]
    cheap_closed = [
        candidate for candidate in active_candidates
        if candidate["status"] == "cheap_closed"
    ]
    candidates = [
        candidate for candidate in active_candidates
        if candidate["status"] == "needs_evaluator"
    ]
    retained_obligation_ids = [candidate["id"] for candidate in candidates]
    new_candidates = len(active_candidates)
    if max_candidates is None:
        for candidate in candidates:
            candidate["selection_features"] = _selection_features(candidate)
            candidate["selection_score"] = candidate[
                "selection_features"
            ]["total"]
        selected_candidates = candidates
    else:
        # 这是 evaluator 预算，不是 obligation 删除器。所有未选中的稳定 ID
        # 会保留在 interaction backlog，后续调用仍可重新进入核验。类型上限
        # 仍是 diversity guard，但不再决定候选进入排序前的先后。
        selected_candidates = _select_candidates(
            candidates,
            max_candidates=max_candidates,
            priority_ids=priority_ids,
        )

    # 后续轮次索引只保存一次。它让 evaluator 能检查整个剩余范围，而不必在
    # 每个候选里重复复制同一批回复；候选中的 evidence 再提供少量较完整片段。
    conversation_index = [
        [
            round_.turn,
            clip(round_.user, INDEX_USER_CHARS),
            clip(round_.assistant, INDEX_ASSISTANT_CHARS),
            len(" ".join(round_.user.split())) > INDEX_USER_CHARS,
            (
                len(" ".join(round_.assistant.split())) > INDEX_ASSISTANT_CHARS
            ),
        ]
        for round_ in analysis_rounds
    ]

    for candidate in selected_candidates:
        source_turn = candidate["source_turn"]
        source_text = candidate["content"]
        later = [
            round_ for round_ in analysis_rounds
            if round_.turn > source_turn
        ]
        scored = []
        for later_round in later:
            combined = f"{later_round.user}\n{later_round.assistant}"
            scored.append((_overlap(source_text, combined), later_round))

        selected: list[Round] = []
        # 先放入紧邻轮次，它最可能承载直接回应或澄清答案。
        if later:
            selected.append(later[0])
        for _, later_round in sorted(
            scored, key=lambda item: (item[0], item[1].turn), reverse=True
        ):
            if later_round not in selected:
                selected.append(later_round)
            if len(selected) >= max_evidence:
                break
        # 最后状态常能证明承诺是否兑现；有空间时保留。
        if (
            later
            and analysis_rounds[-1] not in selected
            and len(selected) < max_evidence
        ):
            selected.append(analysis_rounds[-1])
        selected.sort(key=lambda item: item.turn)

        candidate["evidence"] = [
            {
                "turn": item.turn,
                "user": clip(item.user, EVIDENCE_CHARS),
                "assistant": clip(item.assistant, EVIDENCE_CHARS),
                "selection": (
                    "紧邻回应" if item.turn == source_turn + 1
                    else "相关或末次证据"
                ),
            }
            for item in selected
        ]
        same_turn_tail = candidate.get("same_turn_tail", "")
        if same_turn_tail:
            candidate["evidence"] = ([{
                "turn": source_turn,
                "user": "",
                "assistant": clip(same_turn_tail, EVIDENCE_CHARS),
                "selection": "同轮候选后续",
            }] + candidate["evidence"])[:max_evidence]
        candidate["semantic_evidence"] = _semantic_evidence(
            candidate, analysis_rounds,
        )
        candidate["retrieval"] = {
            "stage": "cheap",
            "best_lexical_overlap": round(
                max((score for score, _ in scored), default=0.0), 3,
            ),
            "long_distance_candidate": any(
                item["turn"] > source_turn + 2
                for item in candidate["semantic_evidence"]
            ),
        }
        candidate["checked_through_turn"] = (
            analysis_rounds[-1].turn if analysis_rounds else 0
        )
        candidate["verification_question"] = (
            "只依据 content、source_quote、direct_reply、conversation_index "
            "与 evidence：该 obligation 是否已经得到对应回应或被明确关闭？"
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "crumbs",
        "session": {
            "source": conversation.source,
            "source_id": conversation.source_id,
            "title": conversation.title,
            "session_key": session_key,
            "session_fingerprint": session_fingerprint,
            "human_turns": (
                analysis_rounds[-1].turn if analysis_rounds else 0
            ),
            "source_human_turns": len(rounds),
        },
        "budget": {
            "total_candidates": total_candidates,
            "new_candidates": new_candidates,
            "previously_seen_candidates": previously_seen_candidates,
            "pending_candidates": sum(
                any(
                    value in priority_ids
                    for value in [
                        candidate["id"],
                        *(candidate.get("legacy_ids") or []),
                    ]
                )
                for candidate in active_candidates
            ),
            "selected_candidates": len(selected_candidates),
            "cheaply_closed": len(cheap_closed),
            "retained_obligations": len(retained_obligation_ids),
            "omitted_candidates": (
                len(candidates) - len(selected_candidates)
            ),
            "max_evidence_per_candidate": max_evidence,
            "max_candidates_per_type": None,
            "type_diversity_soft_start": (
                None if max_candidates is None else DIVERSITY_SOFT_START
            ),
            "source_chars": SOURCE_CHARS,
            "reply_chars": REPLY_CHARS,
            "evidence_chars": EVIDENCE_CHARS,
            "index_user_chars": INDEX_USER_CHARS,
            "index_assistant_chars": INDEX_ASSISTANT_CHARS,
        },
        "conversation_index_format": [
            "turn", "user", "assistant", "user_truncated", "assistant_truncated",
        ],
        "conversation_index": conversation_index,
        "cheap_closed": cheap_closed,
        "retained_obligation_ids": retained_obligation_ids,
        "candidates": selected_candidates,
    }


def agent_view(packet: dict) -> dict:
    """去除 Agent 不需要的空字段，并附上封闭核验约束。"""
    candidates = []
    for item in packet["candidates"]:
        compact = dict(item)
        # 扩展片段只允许 semantic-on-demand 路径读取。
        compact.pop("semantic_evidence", None)
        # 同轮后续已进入 evidence，避免重复发送相同文本。
        compact.pop("same_turn_tail", None)
        candidates.append(compact)
    return {
        "schema_version": packet["schema_version"],
        "mode": packet["mode"],
        "session": packet["session"],
        "budget": packet["budget"],
        "conversation_index_format": packet["conversation_index_format"],
        "conversation_index": packet["conversation_index"],
        "evaluator_contract": {
            "task": "逐 obligation 判断 closed / open / uncertain，不发现新事项",
            "facts": (
                "只能使用 conversation_index 与候选的 content、"
                "source_quote、direct_reply、selection_features.reply_state、"
                "evidence；execution_only 只证明开始执行，不证明目标已完成"
            ),
            "intent": "沉默不等于放弃；没有明确用户原话时 intent 必须为 unknown",
            "negative_claim": "open 是否定性断言，必须说明检查范围与缺少的证据",
            "output": "严格按 references/crumbs-evaluator.md 的 JSON schema",
        },
        "candidates": candidates,
    }


def default_state_path() -> Path:
    """返回只存候选哈希与状态的本地账本；可用环境变量覆盖。"""
    override = os.environ.get("BREADCRUMBS_CRUMBS_STATE")
    if override:
        return Path(override).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME")
    base = (
        Path(state_home).expanduser()
        if state_home else Path.home() / ".local" / "state"
    )
    return base / "breadcrumbs" / "crumbs-state.json"


def load_state(path: str | Path) -> dict:
    target = Path(path).expanduser()
    if not target.exists():
        return {"schema_version": STATE_VERSION, "sessions": {}}
    value = json.loads(target.read_text(encoding="utf-8"))
    if (
        isinstance(value, dict)
        and value.get("schema_version") == 1
        and isinstance(value.get("sessions"), dict)
    ):
        # v1 只知道「展示过」，并不知道用户有没有回答。诚实迁移为
        # pending，避免把沉默误判成关闭。
        sessions = {}
        for session_key, session in value["sessions"].items():
            seen = [
                str(candidate_id)
                for candidate_id in (session or {}).get("seen") or []
                if str(candidate_id)
            ]
            sessions[str(session_key)] = {
                "items": {
                    candidate_id: "pending" for candidate_id in seen
                },
                "order": seen[-MAX_ITEMS_PER_SESSION:],
            }
        return {"schema_version": STATE_VERSION, "sessions": sessions}
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != STATE_VERSION
        or not isinstance(value.get("sessions"), dict)
    ):
        raise ValueError(f"无效的 crumbs 增量状态: {target}")
    return value


def candidate_statuses(state: dict, session_key: str) -> dict[str, str]:
    session = (state.get("sessions") or {}).get(session_key) or {}
    items = session.get("items") or {}
    if not isinstance(items, dict):
        return {}
    return {
        str(candidate_id): str(status)
        for candidate_id, status in items.items()
        if str(candidate_id)
        and status in {"pending", *TERMINAL_DECISION_STATUSES}
    }


def excluded_candidate_ids(state: dict, session_key: str) -> set[str]:
    """只排除已验证完成或明确忽略；queued 必须继续接受闭环核验。"""
    return {
        candidate_id
        for candidate_id, status in candidate_statuses(
            state, session_key
        ).items()
        if status in {"resolved", "ignored"}
    }


def pending_candidate_ids(state: dict, session_key: str) -> set[str]:
    """pending 与 queued 都要优先；后者等待 Execution 后的 closure 证据。"""
    return {
        candidate_id
        for candidate_id, status in candidate_statuses(
            state, session_key
        ).items()
        if status in {"pending", "queued"}
    }


def _write_state(path: str | Path, state: dict) -> None:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=target.parent,
        prefix=".crumbs-state-", delete=False,
    ) as handle:
        json.dump(state, handle, ensure_ascii=False, separators=(",", ":"))
        handle.write("\n")
        temporary = Path(handle.name)
    temporary.replace(target)


def register_questions(
    plan: dict,
    path: str | Path,
) -> bool:
    """把本轮问题登记为 pending；不保存原话、问题或模型结论。"""
    questions = plan.get("questions") or []
    retained = [
        str(value) for value in (
            (plan.get("summary") or {}).get("retained_candidate_ids") or []
        )
        if str(value)
    ]
    if not questions and not retained:
        return False
    session_key = str((plan.get("session") or {}).get("session_key") or "")
    candidate_ids = list(dict.fromkeys([
        str(question.get("candidate_id") or "")
        for question in questions
    ] + retained))
    if not session_key or not all(candidate_ids):
        raise ValueError("交互计划缺少 candidate_id 或 session_key")

    target = Path(path).expanduser()
    state = load_state(target)
    sessions = state["sessions"]
    session = sessions.pop(session_key, {"items": {}, "order": []})
    items = {
        str(candidate_id): str(status)
        for candidate_id, status in (session.get("items") or {}).items()
        if str(candidate_id)
        and status in {"pending", *TERMINAL_DECISION_STATUSES}
    }
    order = [
        str(candidate_id)
        for candidate_id in session.get("order") or []
        if str(candidate_id) in items
    ]
    for candidate_id in candidate_ids:
        items.setdefault(candidate_id, "pending")
        if candidate_id not in order:
            order.append(candidate_id)
    order = order[-MAX_ITEMS_PER_SESSION:]
    items = {
        candidate_id: items[candidate_id]
        for candidate_id in order
    }
    sessions[session_key] = {"items": items, "order": order}
    while len(sessions) > MAX_STATE_SESSIONS:
        sessions.pop(next(iter(sessions)))
    _write_state(target, state)
    return True


def remember_verified_closures(
    plan: dict,
    verdicts: dict,
    path: str | Path,
) -> int:
    """把 evaluator 已证实闭环的候选记为 resolved。"""
    session_key = str((plan.get("session") or {}).get("session_key") or "")
    if not session_key:
        raise ValueError("交互计划缺少 session_key")
    closed_ids = list(dict.fromkeys([
        *(
            str(value) for value in (
                (plan.get("summary") or {}).get("cheap_closed_ids") or []
            ) if str(value)
        ),
        *(
        str(item.get("candidate_id") or "")
        for item in verdicts.get("items") or []
        if str(item.get("candidate_id") or "")
        and (
            item.get("status") == "closed"
            or item.get("intent") in {
                "explicit_drop", "explicit_done", "explicit_keep",
            }
        )
        ),
    ]))
    if not closed_ids:
        return 0

    target = Path(path).expanduser()
    state = load_state(target)
    sessions = state["sessions"]
    session = sessions.pop(session_key, {"items": {}, "order": []})
    items = dict(session.get("items") or {})
    order = [
        str(value) for value in session.get("order") or []
        if str(value)
    ]
    changed = 0
    for candidate_id in closed_ids:
        if items.get(candidate_id) == "ignored":
            continue
        if items.get(candidate_id) != "resolved":
            changed += 1
        items[candidate_id] = "resolved"
        if candidate_id not in order:
            order.append(candidate_id)
    order = order[-MAX_ITEMS_PER_SESSION:]
    sessions[session_key] = {
        "items": {cid: items[cid] for cid in order if cid in items},
        "order": order,
    }
    while len(sessions) > MAX_STATE_SESSIONS:
        sessions.pop(next(iter(sessions)))
    _write_state(target, state)
    return changed


def record_decision(
    plan: dict,
    decision: str,
    path: str | Path,
    *,
    candidate_id: str | None = None,
) -> str:
    """记录用户裁决；默认处理计划中第一个仍为 pending 的问题。"""
    if decision not in DECISION_TO_STATUS:
        raise ValueError(
            "decision 必须是 " + "/".join(DECISION_TO_STATUS)
        )
    session_key = str((plan.get("session") or {}).get("session_key") or "")
    questions = {
        str(item.get("candidate_id") or ""): item
        for item in plan.get("questions") or []
        if str(item.get("candidate_id") or "")
    }
    if not session_key or not questions:
        raise ValueError("交互计划没有可裁决的问题")

    target = Path(path).expanduser()
    state = load_state(target)
    statuses = candidate_statuses(state, session_key)
    selected = str(candidate_id or "")
    if selected:
        if selected not in questions:
            raise ValueError("candidate_id 不在当前交互计划中")
    else:
        selected = next(
            (
                cid for cid in questions
                if statuses.get(cid, "pending") == "pending"
            ),
            "",
        )
        if not selected:
            selected = next(
                (
                    cid for cid in questions
                    if statuses.get(cid) == "queued"
                ),
                "",
            )
    if not selected:
        raise ValueError("当前交互计划已经全部裁决")

    sessions = state["sessions"]
    session = sessions.pop(session_key, {"items": {}, "order": []})
    items = dict(session.get("items") or {})
    order = [
        str(value) for value in session.get("order") or []
        if str(value)
    ]
    for cid in questions:
        items.setdefault(cid, "pending")
        if cid not in order:
            order.append(cid)
    items[selected] = DECISION_TO_STATUS[decision]
    order = order[-MAX_ITEMS_PER_SESSION:]
    sessions[session_key] = {
        "items": {cid: items[cid] for cid in order if cid in items},
        "order": order,
    }
    while len(sessions) > MAX_STATE_SESSIONS:
        sessions.pop(next(iter(sessions)))
    _write_state(target, state)
    return selected


_GOAL_ACTION_PATTERNS = {
    "generate": re.compile(
        r"(?:生成|制作|撰写|写(?:出|成|一份|一个)|"
        r"(?:generate|produce|build|write)\b)", re.I,
    ),
    "send": re.compile(
        r"(?:发送|提交|上传|发布|send|submit|upload|publish)", re.I,
    ),
    "modify": re.compile(
        r"(?:修改|更新|修复|edit|update|fix)", re.I,
    ),
    "save": re.compile(
        r"(?:保存|导出|save|export)", re.I,
    ),
    "execute": re.compile(
        r"(?:运行|执行|安装|run|execute|install)", re.I,
    ),
    "analyze": re.compile(
        r"(?:分析|检查|核实|验证|analyse|analyze|inspect|check|verify|validate)",
        re.I,
    ),
}
_SCHEDULING_GOAL = re.compile(
    r"(?:(?:创建|建立|设置|安排).{0,24}(?:提醒|日程|任务|定时)|"
    r"(?:create|set|schedule).{0,24}(?:reminder|calendar|task|timer))",
    re.I | re.S,
)
_SCHEDULING_COMPLETED = re.compile(
    r"(?:(?:提醒|日程|任务|定时).{0,24}(?:已|成功)(?:创建|建立|设置|安排)|"
    r"(?:已|成功)(?:创建|建立|设置|安排).{0,24}(?:提醒|日程|任务|定时)|"
    r"(?:reminder|calendar|task|timer).{0,24}(?:created|scheduled|set)\b|"
    r"(?:created|scheduled|set).{0,24}(?:reminder|calendar|task|timer))",
    re.I | re.S,
)
_COMPLETED_ACTION_PATTERNS = {
    "generate": re.compile(
        r"(?:已(?:经)?(?:生成|制作|写好|撰写)|"
        r"(?:generated|produced|built|written)\b)", re.I,
    ),
    "send": re.compile(
        r"(?:已(?:经)?(?:发送|提交|上传|发布)|"
        r"(?:sent|submitted|uploaded|published)\b)", re.I,
    ),
    "modify": re.compile(
        r"(?:已(?:经)?(?:修改|更新|修复)|"
        r"(?:edited|updated|fixed)\b)", re.I,
    ),
    "save": re.compile(
        r"(?:已(?:经)?(?:保存|导出)|(?:saved|exported)\b)", re.I,
    ),
    "execute": re.compile(
        r"(?:已(?:经)?(?:运行|执行|安装)|"
        r"(?:ran|executed|installed)\b)", re.I,
    ),
    "analyze": re.compile(
        r"(?:(?:分析|检查|核实|验证)(?:结果|结论)|"
        r"(?:analysis|check|verification) (?:result|conclusion)|"
        r"(?:found|verified|validated)\b)", re.I,
    ),
}
_EXPLICIT_USER_DONE = re.compile(
    r"(?:(?:我|这个|这项|它)?.{0,8}(?:已经|已|算是?|确认)(?:完成|处理|解决|"
    r"做好|搞定)|(?:done|completed|resolved|already handled)\b)",
    re.I,
)
_COMPOUND_GOAL_LINK = re.compile(
    r"(?:并(?:且)?|以及|同时|然后|再|\band\b|\bthen\b)", re.I,
)


def _requested_goal_actions(text: str) -> set[str]:
    """Extract only broad action endpoints needed by the completion guard."""
    goals = {
        name for name, pattern in _GOAL_ACTION_PATTERNS.items()
        if pattern.search(str(text or ""))
    }
    if _SCHEDULING_GOAL.search(str(text or "")):
        goals.add("schedule")
    return goals


def _completed_goal_actions(text: str) -> set[str]:
    """Return action endpoints with explicit result-state evidence."""
    value = str(text or "")
    if _EXECUTION_ONLY.search(value) and not _has_completion_evidence(value):
        return set()
    completed = {
        name for name, pattern in _COMPLETED_ACTION_PATTERNS.items()
        if pattern.search(value)
    }
    if _SCHEDULING_COMPLETED.search(value):
        completed.add("schedule")
    return completed


def _candidate_support_texts(candidate: dict, support_turns: list[int]) -> list[str]:
    """Collect only passages the evaluator cited as closure support."""
    source_turn = int(candidate.get("source_turn") or 0)
    texts: list[str] = []
    if source_turn in support_turns:
        texts.append(str(candidate.get("direct_reply") or ""))
    for evidence in candidate.get("evidence") or []:
        if int(evidence.get("turn") or 0) not in support_turns:
            continue
        texts.append(
            f"{evidence.get('user') or ''}\n{evidence.get('assistant') or ''}"
        )
    return texts


def _explicit_user_done_at(
    packet: dict,
    candidate: dict,
    turn: object,
) -> bool:
    """Require explicit_done to point to an actual user completion statement."""
    if not isinstance(turn, int) or turn <= int(candidate.get("source_turn") or 0):
        return False
    for row in packet.get("conversation_index") or []:
        if isinstance(row, list) and row and row[0] == turn:
            return bool(_EXPLICIT_USER_DONE.search(str(row[1] or "")))
    return False


def _completion_semantics_errors(
    packet: dict,
    candidate: dict,
    verdict: dict,
    prefix: str,
) -> list[str]:
    """Enforce Execution != Completion for closed evaluator verdicts."""
    errors: list[str] = []
    if verdict.get("status") != "closed":
        return errors

    intent_done = verdict.get("intent") == "explicit_done"
    user_done = _explicit_user_done_at(
        packet, candidate, verdict.get("intent_turn"),
    )
    if intent_done and not user_done:
        errors.append(
            f"{prefix}.intent=explicit_done 必须指向用户明确确认已完成的后续轮次"
        )

    support_turns = [
        turn for turn in verdict.get("support_turns") or []
        if isinstance(turn, int)
    ]
    if user_done:
        return errors

    goals = _requested_goal_actions(str(candidate.get("content") or ""))
    direct_reply = str(candidate.get("direct_reply") or "")
    reply_state = str(
        ((candidate.get("selection_features") or {}).get("reply_state"))
        or (
            "execution_only"
            if _EXECUTION_ONLY.search(direct_reply)
            and not _has_completion_evidence(direct_reply)
            else ""
        )
    )
    compound_request = bool(
        candidate.get("type") == "user_request"
        and len(goals) > 1
        and _COMPOUND_GOAL_LINK.search(str(candidate.get("content") or ""))
    )
    if reply_state != "execution_only" and not compound_request:
        return errors

    completed: set[str] = set()
    for text in _candidate_support_texts(candidate, support_turns):
        completed.update(_completed_goal_actions(text))

    if reply_state == "execution_only" and not goals.issubset(completed):
        errors.append(
            f"{prefix}.closed 只有 execution-only 证据；开始、排队或交接不等于完成"
        )
        return errors
    missing_goals = goals - completed
    if missing_goals:
        errors.append(
            f"{prefix}.closed 缺少全部目标状态的完成证据: "
            + ", ".join(sorted(missing_goals))
        )
    return errors


def validate_verdicts(packet: dict, verdicts: dict) -> list[str]:
    """验证 evaluator 的身份、证据锚点与最小 completion invariant。"""
    errors: list[str] = []
    if verdicts.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"schema_version 应为 {SCHEMA_VERSION}，"
            f"实际 {verdicts.get('schema_version')!r}"
        )
    expected_fp = (packet.get("session") or {}).get("session_fingerprint")
    if verdicts.get("session_fingerprint") != expected_fp:
        errors.append("session_fingerprint 不匹配，拒绝套用另一场对话的核验")

    candidates = {item["id"]: item for item in packet.get("candidates", [])}
    seen: set[str] = set()
    raw_items = verdicts.get("items")
    if not isinstance(raw_items, list):
        errors.append("items 必须是数组，且每个候选恰好对应一项")
        return errors
    allowed_turns = {
        row[0] for row in packet.get("conversation_index", [])
        if isinstance(row, list) and row
    }
    for index, item in enumerate(raw_items):
        prefix = f"items[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} 必须是对象")
            continue
        cid = item.get("candidate_id")
        if cid not in candidates:
            errors.append(f"{prefix}.candidate_id 不在当前候选中: {cid!r}")
            continue
        if cid in seen:
            errors.append(f"{prefix}.candidate_id 重复: {cid}")
        seen.add(cid)
        if item.get("status") not in {"closed", "open", "uncertain"}:
            errors.append(f"{prefix}.status 必须是 closed/open/uncertain")
        if item.get("confidence") not in {"high", "medium", "low"}:
            errors.append(f"{prefix}.confidence 必须是 high/medium/low")
        if item.get("owner") not in {"assistant", "user", "shared"}:
            errors.append(f"{prefix}.owner 必须是 assistant/user/shared")
        if item.get("intent") not in {
            "unknown", "explicit_keep", "explicit_drop", "explicit_done",
        }:
            errors.append(f"{prefix}.intent 枚举不合法")

        source_turn = candidates[cid]["source_turn"]
        final_turn = max(allowed_turns, default=source_turn)
        checked = item.get("checked_range")
        if not isinstance(checked, dict):
            errors.append(f"{prefix}.checked_range 必须声明核查范围")
        else:
            start = checked.get("from_turn")
            end = checked.get("through_turn")
            if start != source_turn:
                errors.append(
                    f"{prefix}.checked_range.from_turn 必须等于候选起点"
                )
            if end not in allowed_turns or not isinstance(end, int):
                errors.append(
                    f"{prefix}.checked_range.through_turn 不在会话索引中"
                )
            elif item.get("status") == "open" and end != final_turn:
                errors.append(
                    f"{prefix}.open 必须核查到当前窗口最后一轮"
                )
        support = item.get("support_turns")
        if not isinstance(support, list):
            errors.append(f"{prefix}.support_turns 必须是数组")
            support = []
        if any(
            not isinstance(turn, int) or turn not in allowed_turns
            for turn in support
        ):
            errors.append(
                f"{prefix}.support_turns 引用了证据包之外的轮次"
            )
        if item.get("status") == "open" and not str(item.get("missing") or "").strip():
            errors.append(f"{prefix}.open 必须说明缺少什么闭环证据")
        if item.get("status") == "open" and not str(item.get("fact") or "").strip():
            errors.append(f"{prefix}.open 必须提供可核查的事实陈述")
        if (
            item.get("status") == "open"
            and item.get("confidence") != "high"
        ):
            errors.append(
                f"{prefix}.open 必须是 high confidence；否则使用 uncertain"
            )
        if item.get("status") == "uncertain" and str(
            item.get("fact") or ""
        ).strip():
            errors.append(
                f"{prefix}.uncertain 不得把疑点写成事实陈述"
            )
        if item.get("status") == "closed" and not support:
            errors.append(f"{prefix}.closed 必须提供至少一个 support_turn")
        if (
            item.get("status") != "closed"
            and item.get("intent") == "unknown"
            and not str(item.get("intent_question") or "").strip()
        ):
            errors.append(f"{prefix} 未闭环或疑似项必须提供 intent_question")
        if item.get("intent") != "unknown":
            intent_turn = item.get("intent_turn")
            if intent_turn not in allowed_turns:
                errors.append(
                    f"{prefix}.intent 非 unknown 时必须提供证据包内 intent_turn"
                )
        if item.get("impact") not in {"high", "medium", "low"}:
            errors.append(f"{prefix}.impact 必须是 high/medium/low")
        if item.get("impact") == "high" and not str(
            item.get("impact_reason") or ""
        ).strip():
            errors.append(f"{prefix}.impact=high 必须说明下游影响")
        if not str(item.get("reason") or "").strip():
            errors.append(f"{prefix}.reason 不能为空")
        errors.extend(_completion_semantics_errors(
            packet, candidates[cid], item, prefix,
        ))
    missing_ids = set(candidates) - seen
    if missing_ids:
        errors.append(
            "evaluator 漏掉候选: " + "、".join(sorted(missing_ids))
        )
    return errors


def semantic_escalation_packet(packet: dict, verdicts: dict) -> dict:
    """只为 high-impact uncertain obligation 构造更强模型证据包。"""
    errors = validate_verdicts(packet, verdicts)
    if errors:
        raise ValueError("\n".join(errors))
    by_id = {item["id"]: item for item in packet.get("candidates", [])}
    escalated = []
    for verdict in verdicts.get("items") or []:
        if not (
            verdict.get("status") == "uncertain"
            and verdict.get("impact") == "high"
        ):
            continue
        source = by_id[verdict["candidate_id"]]
        candidate = dict(source)
        combined: dict[int, dict] = {}
        for evidence in [
            *(source.get("evidence") or []),
            *(source.get("semantic_evidence") or []),
        ]:
            combined[int(evidence["turn"])] = evidence
        candidate["evidence"] = [
            combined[turn] for turn in sorted(combined)
        ][:SEMANTIC_MAX_EVIDENCE]
        candidate.pop("semantic_evidence", None)
        candidate["retrieval"] = {
            **(candidate.get("retrieval") or {}),
            "stage": "semantic_on_demand",
            "escalation_reason": "small evaluator uncertain + high impact",
        }
        escalated.append(candidate)
    semantic = {
        **packet,
        "budget": {
            **(packet.get("budget") or {}),
            "evaluation_stage": "semantic_on_demand",
            "selected_candidates": len(escalated),
        },
        "cheap_closed": [],
        "retained_obligation_ids": [item["id"] for item in escalated],
        "candidates": escalated,
    }
    return semantic


def merge_verdicts(
    packet: dict,
    base_verdicts: dict,
    semantic_packet: dict,
    semantic_verdicts: dict,
) -> dict:
    """用按需升级结果替换对应 uncertain 项，其他小模型结果保持不变。"""
    base_errors = validate_verdicts(packet, base_verdicts)
    semantic_errors = validate_verdicts(semantic_packet, semantic_verdicts)
    if base_errors or semantic_errors:
        raise ValueError("\n".join([*base_errors, *semantic_errors]))
    replacements = {
        item["candidate_id"]: item
        for item in semantic_verdicts.get("items") or []
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "session_fingerprint": packet["session"]["session_fingerprint"],
        "items": [
            replacements.get(item["candidate_id"], item)
            for item in base_verdicts.get("items") or []
        ],
        "evaluation": {
            "small_items": len(base_verdicts.get("items") or []),
            "semantic_escalations": len(replacements),
        },
    }


def interaction_plan(packet: dict, verdicts: dict, limit: int = 3) -> dict:
    """把通过校验的核验结果变成本轮逐项对账计划。"""
    errors = validate_verdicts(packet, verdicts)
    if errors:
        raise ValueError("\n".join(errors))

    candidates = {item["id"]: item for item in packet["candidates"]}
    confidence_rank = {"high": 3, "medium": 2, "low": 1}
    impact_rank = {"high": 3, "medium": 2, "low": 1}
    owner_rank = {"assistant": 2, "shared": 1, "user": 0}
    items = []
    for verdict in verdicts.get("items") or []:
        if verdict["status"] == "closed":
            continue
        if verdict.get("intent") in {
            "explicit_drop", "explicit_done", "explicit_keep",
        }:
            continue
        candidate = candidates[verdict["candidate_id"]]
        uncertain = verdict["status"] == "uncertain"
        question = str(verdict.get("intent_question") or "").strip()
        if not question:
            question = QUESTION_BY_TYPE[candidate["type"]]
        options = DEFAULT_OPTIONS
        items.append({
            "candidate_id": candidate["id"],
            "kind": candidate["type"],
            "label": candidate["label"],
            "origin": candidate["origin"],
            "owner": candidate["owner"],
            "obligation": candidate["content"],
            "certainty": "suspected" if uncertain else "verified_open",
            "fact": (
                None if uncertain
                else str(verdict.get("fact") or "").strip()
            ),
            "missing": (
                str(verdict.get("missing") or "").strip() or None
            ),
            "question": question,
            "source_quote": candidate["content"],
            "prompt_anchor": candidate["prompt_anchor"],
            "impact": verdict["impact"],
            "impact_reason": verdict.get("impact_reason"),
            "options": [
                {
                    "action": action,
                    "label": label,
                    "description": OPTION_DESCRIPTIONS[action],
                }
                for action, label in options
            ],
            "_rank": (
                impact_rank[verdict["impact"]],
                1 if verdict["status"] == "open" else 0,
                confidence_rank[verdict["confidence"]],
                1 if verdict.get("support_turns") else 0,
                owner_rank[candidate["owner"]],
                candidate["score"],
                candidate["source_turn"],
            ),
        })
    items.sort(key=lambda item: item["_rank"], reverse=True)
    for item in items:
        item.pop("_rank", None)
        item["prompt"] = render_question_item(item)
    cheap_closed = packet.get("cheap_closed") or []
    cheap_closed_ids = [item["id"] for item in cheap_closed]
    retained = list(dict.fromkeys([
        *(packet.get("retained_obligation_ids") or []),
        *(item["candidate_id"] for item in items),
    ]))
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "crumbs-interaction",
        "session": packet["session"],
        "summary": {
            "candidates_checked": len(verdicts.get("items") or []),
            "questions_available": len(items),
            "questions_selected": min(limit, len(items)),
            "automatically_closed": len(cheap_closed) + sum(
                1
                for item in verdicts.get("items") or []
                if item.get("status") == "closed"
                or item.get("intent") in {
                    "explicit_drop", "explicit_done", "explicit_keep",
                }
            ),
            "cheaply_closed": len(cheap_closed),
            "cheap_closed_ids": cheap_closed_ids,
            "retained_candidate_ids": retained,
            "previously_seen_candidates": (
                (packet.get("budget") or {}).get(
                    "previously_seen_candidates", 0,
                )
            ),
        },
        "questions": items[:max(1, limit)],
    }


def render_question_item(item: dict) -> str:
    """渲染一个可直接用于宿主原生选择控件的问题。"""
    question = str(item.get("question") or "").strip()
    if not question.endswith(("？", "?")):
        question = question.rstrip("。！!；;") + "？"

    parts = [question]
    fact = str(item.get("fact") or "").strip()
    if fact:
        parts.append("我这样问是因为：" + fact)

    labels = [
        str(option.get("label") or "").strip()
        for option in item.get("options") or []
        if str(option.get("label") or "").strip()
    ]
    if labels:
        parts.append("你可以直接回答：" + " / ".join(labels))
    return "\n\n".join(parts)


def render_first_question(plan: dict) -> str:
    """把计划确定性地渲染成一问一答入口，而不是一段核查报告。"""
    questions = plan.get("questions") or []
    if not questions:
        if (plan.get("summary") or {}).get("previously_seen_candidates"):
            return "这次没有新增的未闭环事项。"
        return "这次没有找到足够可靠、且会改变下一步行动的未闭环事项。"
    return str(
        questions[0].get("prompt")
        or render_question_item(questions[0])
    )


def _decision_label(status: str) -> str:
    return {
        "queued": "处理",
        "resolved": "已处理",
        "ignored": "忽略",
    }[status]


def _summary_text(item: dict) -> str:
    missing = str(item.get("missing") or "").strip()
    if missing:
        return missing.rstrip("。")
    source = clip(str(item.get("source_quote") or ""), 110)
    if source:
        return f"「{source}」"
    return str(item.get("label") or "未命名事项")


def _next_action_text(text: str) -> str:
    value = str(text or "").strip().rstrip("。")
    if value.startswith("缺少"):
        return "补上" + value[2:]
    if value.startswith("「"):
        return "继续处理" + value
    return "处理" + value


def settlement_plan(
    plan: dict,
    state: dict,
) -> dict:
    """在本轮问题全部裁决后生成对账结果和唯一下一步。"""
    session_key = str((plan.get("session") or {}).get("session_key") or "")
    statuses = candidate_statuses(state, session_key)
    questions = plan.get("questions") or []
    pending = [
        item for item in questions
        if statuses.get(str(item.get("candidate_id") or ""), "pending")
        == "pending"
    ]
    if pending:
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": "crumbs-question",
            "session": plan.get("session") or {},
            "progress": {
                "answered": len(questions) - len(pending),
                "total": len(questions),
            },
            "question": pending[0],
        }

    groups = {"queued": [], "resolved": [], "ignored": []}
    for item in questions:
        candidate_id = str(item.get("candidate_id") or "")
        status = statuses.get(candidate_id)
        if status not in groups:
            raise ValueError(
                f"候选 {candidate_id} 没有有效裁决状态"
            )
        groups[status].append({
            "candidate_id": candidate_id,
            "text": _summary_text(item),
        })

    first_action = groups["queued"][0] if groups["queued"] else None
    next_action = None
    if first_action is not None:
        next_action = {
            "candidate_id": first_action["candidate_id"],
            "text": _next_action_text(first_action["text"]),
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "crumbs-settlement",
        "session": plan.get("session") or {},
        "counts": {
            "total": len(questions),
            "process": len(groups["queued"]),
            "resolved": len(groups["resolved"]),
            "ignored": len(groups["ignored"]),
            "automatically_closed": int(
                (plan.get("summary") or {}).get(
                    "automatically_closed", 0,
                )
            ),
        },
        "groups": {
            _decision_label(status): items
            for status, items in groups.items()
        },
        "next_action": next_action,
    }


def render_settlement(settlement: dict) -> str:
    """以克制、可核查的格式渲染本轮对账结算。"""
    if settlement.get("mode") != "crumbs-settlement":
        raise ValueError("只有 crumbs-settlement 可以生成总结")
    counts = settlement.get("counts") or {}
    parts = [f"对账完成：{int(counts.get('total', 0))} 项。"]
    groups = settlement.get("groups") or {}
    for label in ("处理", "已处理", "忽略"):
        items = groups.get(label) or []
        if not items:
            continue
        parts.append(
            f"{label}：{len(items)} 项\n"
            + "\n".join(f"- {item['text']}" for item in items)
        )
    automatically_closed = int(counts.get("automatically_closed", 0))
    if automatically_closed:
        parts.append(f"自动核实已闭环：{automatically_closed} 项。")
    next_action = settlement.get("next_action")
    if next_action:
        parts.append("下一步：" + str(next_action["text"]).rstrip("。") + "。")
    else:
        parts.append("下一步：没有需要继续处理的事项。")
    return "\n\n".join(parts)


def render_decision_result(result: dict) -> str:
    if result.get("mode") == "crumbs-question":
        question = result.get("question") or {}
        return str(
            question.get("prompt") or render_question_item(question)
        )
    return render_settlement(result)


def _extract_json_object(text: str) -> dict:
    """接受结构化 JSON 或偶尔被模型包上的 Markdown fence。"""
    value = str(text or "").strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json)?\s*", "", value, flags=re.I)
        value = re.sub(r"\s*```$", "", value)
    try:
        result = json.loads(value)
    except json.JSONDecodeError:
        start, end = value.find("{"), value.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("evaluator 没有返回 JSON 对象")
        result = json.loads(value[start:end + 1])
    if not isinstance(result, dict):
        raise ValueError("evaluator 顶层结果必须是 JSON 对象")
    return result


def evaluator_prompt(packet: dict) -> str:
    """把封闭任务、契约与有限证据合成一次独立核验输入。"""
    contract = EVALUATOR_CONTRACT_PATH.read_text(encoding="utf-8")
    compact_packet = json.dumps(
        agent_view(packet), ensure_ascii=False, separators=(",", ":"),
    )
    return (
        "你是 Breadcrumbs 的独立闭环核验器，不是当前任务的执行者。\n"
        "严格遵守以下契约；只返回符合 schema 的 JSON，不写 Markdown。\n\n"
        f"{contract}\n\n"
        "## Candidate packet\n"
        f"{compact_packet}\n"
    )


def _run_process(
    command: list[str],
    prompt: str,
    *,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        input=prompt,
        text=True,
        capture_output=True,
        check=False,
        timeout=timeout,
    )


def run_evaluator(
    packet: dict,
    *,
    host: str,
    timeout: int = 240,
) -> tuple[dict, str]:
    """通过宿主 CLI 调用隔离的小模型，并返回已通过证据校验的 verdict。"""
    if host not in {"claude", "codex"}:
        raise ValueError("host 必须是 claude 或 codex")
    if not packet.get("candidates"):
        return {
            "schema_version": SCHEMA_VERSION,
            "session_fingerprint": packet["session"]["session_fingerprint"],
            "items": [],
        }, "未调用模型（没有候选）"
    prompt = evaluator_prompt(packet)
    schema_text = VERDICT_SCHEMA_PATH.read_text(encoding="utf-8")
    attempts: list[str] = []

    if host == "claude":
        executable = shutil.which("claude")
        if executable is None:
            raise ValueError("未找到 claude 命令，无法调用 Haiku evaluator")
        command = [
            executable,
            "-p",
            "--model", CLAUDE_EVALUATOR_MODEL,
            "--fallback-model", CLAUDE_EVALUATOR_FALLBACK,
            "--effort", EVALUATOR_EFFORT,
            "--tools", "",
            "--permission-mode", "dontAsk",
            "--no-session-persistence",
            "--output-format", "text",
            "--json-schema", schema_text,
        ]
        try:
            completed = _run_process(command, prompt, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise ValueError(
                f"Claude evaluator 超过 {timeout} 秒未完成"
            ) from exc
        if completed.returncode != 0:
            detail = (
                completed.stderr.strip()
                or completed.stdout.strip()
                or f"进程退出码 {completed.returncode}"
            )[-1000:]
            if "OAuth session expired" in detail:
                detail += "；请先在 Claude Code 中运行 /login"
            raise ValueError(f"Claude evaluator 调用失败：{detail}")
        verdicts = _extract_json_object(completed.stdout)
        errors = validate_verdicts(packet, verdicts)
        if errors:
            raise ValueError("Claude evaluator 结果未通过校验：\n" + "\n".join(errors))
        semantic_packet = semantic_escalation_packet(packet, verdicts)
        semantic_count = len(semantic_packet.get("candidates") or [])
        if semantic_count:
            strong_command = [
                executable,
                "-p", "--model", CLAUDE_EVALUATOR_FALLBACK,
                "--effort", EVALUATOR_EFFORT,
                "--tools", "", "--permission-mode", "dontAsk",
                "--no-session-persistence", "--output-format", "text",
                "--json-schema", schema_text,
            ]
            try:
                strong = _run_process(
                    strong_command, evaluator_prompt(semantic_packet),
                    timeout=timeout,
                )
                if strong.returncode == 0:
                    semantic_verdicts = _extract_json_object(strong.stdout)
                    if not validate_verdicts(
                        semantic_packet, semantic_verdicts,
                    ):
                        verdicts = merge_verdicts(
                            packet, verdicts,
                            semantic_packet, semantic_verdicts,
                        )
            except (subprocess.TimeoutExpired, ValueError, json.JSONDecodeError):
                # 升级失败不抹掉小模型的 uncertain；保守交给用户。
                pass
        return verdicts, (
            f"{CLAUDE_EVALUATOR_MODEL}"
            f"（不可用时由 Claude Code 回退 {CLAUDE_EVALUATOR_FALLBACK}）"
            + (
                f"；{semantic_count} 项 high-impact uncertain 按需升级"
                if semantic_count else ""
            )
        )

    executable = shutil.which("codex")
    if executable is None:
        raise ValueError("未找到 codex 命令，无法调用 Luna evaluator")
    for model in CODEX_EVALUATOR_MODELS:
        with tempfile.TemporaryDirectory(prefix="crumbs-evaluator-") as tmp:
            output_path = Path(tmp) / "verdicts.json"
            command = [
                executable, "exec",
                "--model", model,
                "-c", f'model_reasoning_effort="{EVALUATOR_EFFORT}"',
                "--sandbox", "read-only",
                "--ephemeral",
                "--ignore-rules",
                "--output-schema", str(VERDICT_SCHEMA_PATH),
                "--output-last-message", str(output_path),
                "-",
            ]
            try:
                completed = _run_process(command, prompt, timeout=timeout)
            except subprocess.TimeoutExpired:
                attempts.append(f"{model}: 超过 {timeout} 秒")
                continue
            if completed.returncode != 0:
                attempts.append(
                    f"{model}: {completed.stderr.strip()[-600:]}"
                )
                continue
            raw = (
                output_path.read_text(encoding="utf-8")
                if output_path.exists() else completed.stdout
            )
            try:
                verdicts = _extract_json_object(raw)
            except (ValueError, json.JSONDecodeError) as exc:
                attempts.append(f"{model}: {exc}")
                continue
            errors = validate_verdicts(packet, verdicts)
            if errors:
                attempts.append(f"{model}: " + "；".join(errors))
                continue
            semantic_count = 0
            if model == CODEX_EVALUATOR_MODELS[0]:
                semantic_packet = semantic_escalation_packet(
                    packet, verdicts,
                )
                semantic_count = len(
                    semantic_packet.get("candidates") or []
                )
                if semantic_count:
                    strong_output = Path(tmp) / "semantic-verdicts.json"
                    strong_command = [
                        executable, "exec",
                        "--model", CODEX_EVALUATOR_MODELS[1],
                        "-c", f'model_reasoning_effort="{EVALUATOR_EFFORT}"',
                        "--sandbox", "read-only", "--ephemeral",
                        "--ignore-rules",
                        "--output-schema", str(VERDICT_SCHEMA_PATH),
                        "--output-last-message", str(strong_output), "-",
                    ]
                    try:
                        strong = _run_process(
                            strong_command,
                            evaluator_prompt(semantic_packet),
                            timeout=timeout,
                        )
                        if strong.returncode == 0:
                            strong_raw = (
                                strong_output.read_text(encoding="utf-8")
                                if strong_output.exists() else strong.stdout
                            )
                            semantic_verdicts = _extract_json_object(strong_raw)
                            if not validate_verdicts(
                                semantic_packet, semantic_verdicts,
                            ):
                                verdicts = merge_verdicts(
                                    packet, verdicts,
                                    semantic_packet, semantic_verdicts,
                                )
                    except (
                        subprocess.TimeoutExpired, ValueError,
                        json.JSONDecodeError,
                    ):
                        pass
            return verdicts, (
                model + (
                    f"；{semantic_count} 项 high-impact uncertain 按需升级至 "
                    f"{CODEX_EVALUATOR_MODELS[1]}"
                    if semantic_count else ""
                )
            )
    raise ValueError(
        "Codex evaluator 的 Luna 与 Terra 均未成功：\n"
        + "\n".join(attempts)
    )


def _load_json(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_json(
    path: str | Path,
    value: dict,
    *,
    compact: bool = False,
) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":") if compact else None,
            indent=None if compact else 2,
        ) + "\n",
        encoding="utf-8",
    )


def prepare_command(args: argparse.Namespace) -> int:
    try:
        conversation = load_conversation(
            args.source, args.session, last=args.last
        )
    except ConversationSourceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        state = load_state(args.state)
        session_key = _session_key(conversation)
        excluded_ids = (
            set() if args.repeat_seen
            else excluded_candidate_ids(
                state, session_key
            )
        )
        priority_ids = (
            set() if args.repeat_seen
            else pending_candidate_ids(state, session_key)
        )
        packet = detect_candidates(
            conversation,
            max_candidates=None if args.all else max(1, args.max_candidates),
            max_evidence=max(1, args.max_evidence),
            excluded_ids=excluded_ids,
            priority_ids=priority_ids,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"无法读取增量状态: {exc}", file=sys.stderr)
        return 1
    _write_json(args.out, packet)
    print(
        f"候选证据包: {args.out} "
        f"({packet['budget']['selected_candidates']}/"
        f"{packet['budget']['total_candidates']} 项)"
    )
    if args.agent_view:
        out = Path(args.out)
        view_path = out.with_name(out.stem + ".agent.json")
        _write_json(view_path, agent_view(packet), compact=True)
        print(
            f"小模型视图: {view_path} "
            f"({len(view_path.read_text(encoding='utf-8'))} 字符)"
        )
    return 0


def normalize_command(args: argparse.Namespace) -> int:
    """接收宿主原生子 Agent 的原始文本，并执行同一套证据校验。"""
    try:
        packet = _load_json(args.candidates)
        raw = Path(args.raw).read_text(encoding="utf-8")
        verdicts = _extract_json_object(raw)
        errors = validate_verdicts(packet, verdicts)
        if errors:
            raise ValueError("\n".join(errors))
        _write_json(args.out, verdicts)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"子 Agent 核验结果不可用: {exc}", file=sys.stderr)
        return 1
    print(f"核验结果已接受: {args.out}")
    return 0


def escalate_command(args: argparse.Namespace) -> int:
    """为 high-impact uncertain 生成独立、有限的语义升级包。"""
    try:
        packet = _load_json(args.candidates)
        verdicts = _load_json(args.verdicts)
        semantic = semantic_escalation_packet(packet, verdicts)
        _write_json(args.out, semantic)
        if args.agent_view:
            out = Path(args.out)
            view_path = out.with_name(out.stem + ".agent.json")
            _write_json(view_path, agent_view(semantic), compact=True)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"无法生成按需语义升级包: {exc}", file=sys.stderr)
        return 1
    count = len(semantic.get("candidates") or [])
    print(f"按需语义升级包: {args.out}（{count} 项）")
    return 0


def evaluate_command(args: argparse.Namespace) -> int:
    try:
        packet = _load_json(args.candidates)
        verdicts, model = run_evaluator(
            packet, host=args.host, timeout=max(30, args.timeout),
        )
        _write_json(args.out, verdicts)
    except (
        OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError,
    ) as exc:
        print(f"无法完成独立核验: {exc}", file=sys.stderr)
        return 1
    print(f"核验结果: {args.out}（{model}, {EVALUATOR_EFFORT} effort）")
    return 0


def present_command(args: argparse.Namespace) -> int:
    try:
        packet = _load_json(args.candidates)
        verdicts = _load_json(args.verdicts)
        if bool(args.semantic_packet) != bool(args.semantic_verdicts):
            raise ValueError(
                "--semantic-packet 与 --semantic-verdicts 必须同时提供"
            )
        if args.semantic_packet:
            semantic_packet = _load_json(args.semantic_packet)
            semantic_verdicts = _load_json(args.semantic_verdicts)
            verdicts = merge_verdicts(
                packet, verdicts, semantic_packet, semantic_verdicts,
            )
        plan = interaction_plan(packet, verdicts, limit=max(1, args.limit))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"无法生成交互计划: {exc}", file=sys.stderr)
        return 1
    if args.out:
        _write_json(args.out, plan)
    if args.remember:
        try:
            remember_verified_closures(plan, verdicts, args.state)
            register_questions(plan, args.state)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"无法登记待决定问题: {exc}", file=sys.stderr)
            return 1
    if args.ask:
        print(render_first_question(plan))
    elif args.out:
        print(f"交互计划: {args.out}")
    else:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0


def decide_command(args: argparse.Namespace) -> int:
    try:
        plan = _load_json(args.interaction)
        register_questions(plan, args.state)
        selected = record_decision(
            plan,
            args.decision,
            args.state,
            candidate_id=args.candidate,
        )
        state = load_state(args.state)
        result = settlement_plan(plan, state)
        result["decision"] = {
            "candidate_id": selected,
            "value": args.decision,
            "status": DECISION_TO_STATUS[args.decision],
        }
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"无法记录用户裁决: {exc}", file=sys.stderr)
        return 1
    if args.out:
        _write_json(args.out, result)
    if args.ask:
        print(render_decision_result(result))
    elif args.out:
        print(f"裁决结果: {args.out}")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Breadcrumbs /crumbs 轻量闭环核查",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    prepare = sub.add_parser("prepare", help="定位候选并裁出小模型证据包")
    prepare.add_argument("session", nargs="?", help="会话路径或任务 id")
    prepare.add_argument(
        "--source", choices=("claude", "codex"), default="claude",
    )
    prepare.add_argument("--last", action="store_true", help="使用最近会话")
    prepare.add_argument(
        "-o", "--out", default="crumbs.candidates.json",
    )
    prepare.add_argument(
        "--max-candidates", type=int, default=DEFAULT_MAX_CANDIDATES,
    )
    prepare.add_argument(
        "--max-evidence", type=int, default=DEFAULT_MAX_EVIDENCE,
    )
    prepare.add_argument(
        "--all", action="store_true", help="保留全部候选，不使用默认上限",
    )
    prepare.add_argument(
        "--state", default=str(default_state_path()),
        help="只保存候选哈希与裁决状态的本地账本",
    )
    prepare.add_argument(
        "--repeat-seen", action="store_true",
        help="调试用：忽略账本，重新包含已经裁决的候选",
    )
    prepare.add_argument(
        "--agent-view", action="store_true",
        help="同时输出去掉冗余字段的小模型视图",
    )
    prepare.set_defaults(func=prepare_command)

    evaluate = sub.add_parser(
        "evaluate", help="调用隔离的小模型核验候选",
    )
    evaluate.add_argument("candidates")
    evaluate.add_argument(
        "--host", choices=("claude", "codex"), required=True,
    )
    evaluate.add_argument("-o", "--out", default="verdicts.json")
    evaluate.add_argument("--timeout", type=int, default=240)
    evaluate.set_defaults(func=evaluate_command)

    normalize = sub.add_parser(
        "normalize", help="校验宿主原生子 Agent 返回的原始 JSON",
    )
    normalize.add_argument("candidates")
    normalize.add_argument("raw")
    normalize.add_argument("-o", "--out", default="verdicts.json")
    normalize.set_defaults(func=normalize_command)

    escalate = sub.add_parser(
        "escalate",
        help="仅为 high-impact uncertain 构造语义按需升级包",
    )
    escalate.add_argument("candidates")
    escalate.add_argument("verdicts")
    escalate.add_argument("-o", "--out", default="semantic.candidates.json")
    escalate.add_argument("--agent-view", action="store_true")
    escalate.set_defaults(func=escalate_command)

    present = sub.add_parser(
        "present", help="校验 evaluator 结果并生成行动式追问计划",
    )
    present.add_argument("candidates")
    present.add_argument("verdicts")
    present.add_argument("-o", "--out")
    present.add_argument("--limit", type=int, default=3)
    present.add_argument("--semantic-packet")
    present.add_argument("--semantic-verdicts")
    present.add_argument(
        "--ask", action="store_true",
        help="只输出最高优先级的一个用户问题，不输出计划摘要",
    )
    present.add_argument(
        "--remember", action="store_true",
        help="把本轮问题登记为 pending，未回答的问题不会消失",
    )
    present.add_argument(
        "--state", default=str(default_state_path()),
        help="只保存候选哈希与裁决状态的本地账本",
    )
    present.set_defaults(func=present_command)

    decide = sub.add_parser(
        "decide", help="记录处理/已处理/忽略，并继续下一题或生成总结",
    )
    decide.add_argument("interaction", help="present 生成的交互计划")
    decide.add_argument(
        "--decision",
        choices=tuple(DECISION_TO_STATUS),
        required=True,
    )
    decide.add_argument(
        "--candidate",
        help="指定候选 id；默认裁决计划中第一个 pending 问题",
    )
    decide.add_argument("-o", "--out")
    decide.add_argument(
        "--ask", action="store_true",
        help="输出下一题；全部裁决后输出总结与下一步",
    )
    decide.add_argument(
        "--state", default=str(default_state_path()),
        help="只保存候选哈希与裁决状态的本地账本",
    )
    decide.set_defaults(func=decide_command)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
