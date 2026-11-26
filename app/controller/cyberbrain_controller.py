"""
CyberBrain Controller: 大脑主接口

提供 react 接口，直接透传给 cyber_brain.react() 方法
用于测试和集成调用
"""
import logging
from typing import Dict, List, Literal, Optional

from bson import ObjectId
from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel, Field

from app.service.conversation_service import (
    STATUS_FAILED,
    STATUS_FINISHED,
    STATUS_RUNNING,
    STATUS_STOPPED,
    MODE_GROUP,
    ConversationError,
    conversation_service,
)
from app.service.cyber_brain import cyber_brain
from app.service.outreach_service import outreach_service
from app.repository.agent_life_event_repository import agent_life_event_repository
from app.repository.conversation_session_repository import conversation_session_repository, to_api

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/brain", tags=["CyberBrain"])


class ReactRequest(BaseModel):
    """大脑反应请求"""
    agent_id: str = Field(..., description="Agent ID")
    signal: str = Field(..., description="外部输入信号")
    speaker: Optional[str] = Field(None, description="说话人姓名，用于关系查询、情绪反应和工作记忆标记")


class ReactResponse(BaseModel):
    """大脑反应响应"""
    response: str = Field(..., description="说出口的话")
    lies: list[str] = Field(default_factory=list, description="被标记为谎言的句子")
    silent: bool = Field(False, description="是否选择不说话（此时 response 为空）")
    route: str = Field(..., description="认知路径：fast / memory / deliberate")
    route_reason: str = Field("", description="选择该路径的原因：needs_reasoning / think_prob / hostile_to_known / low_action_confidence / knowledge / needs_memory / intuitive")
    emotion: dict = Field(..., description="System1 本能反应与认知门控")
    decision: Optional[dict] = Field(None, description="System2 社交决策（仅 deliberate 路径）")
    brief: list = Field(default_factory=list, description="召回的 Brief 记忆")
    episodic: list = Field(default_factory=list, description="召回的情景记忆")
    knowledge: list = Field(default_factory=list, description="召回的专业知识")
    requires_knowledge: bool = Field(..., description="是否需要专业知识")
    subjectivity: dict = Field(default_factory=dict, description="主体性观测：situation 进了哪些系统、是否有 overall_state")
    timings_ms: dict = Field(..., description="各阶段耗时（毫秒）")


@router.post("/react", response_model=ReactResponse, summary="大脑反应")
async def react(request: ReactRequest = Body(...)):
    """
    大脑主方法：接收外部信号，返回响应

    这是 CyberBrain 的核心接口，完整流程：
    1. 召回 Brief（信条/事实）
    2. System1：tev1 快速情绪量化打分
    3. 召回 Episodic（情景记忆）
    4. 如果需要知识，召回 Knowledge（知识记忆）
    5. 信号进入 PFC 短时记忆队列
    6. System2：结合所有信息，生成最终响应

    Args:
        request: 包含 agent_id, signal, speaker

    Returns:
        完整的响应结果，包含 response、emotion、记忆召回、耗时统计等
    """
    logger.info(f"CyberBrain.react: agent_id={request.agent_id}, speaker={request.speaker}, "
                f"signal={request.signal[:50]}...")

    result = await cyber_brain.react(
        agent_id=request.agent_id,
        signal=request.signal,
        speaker=request.speaker
    )

    return result



class TalkMessage(BaseModel):
    """agent 主动想对某人说的一句话"""
    id: str
    agent_id: str
    to: str = Field(..., description="说给谁（关系表里的人名）")
    content: str = Field(..., description="说出口的话")
    source: str = Field(..., description="来源：task（任务完成的通知）/ thought（想说出口的念头）")
    ref: Optional[str] = Field(None, description="关联的任务 id 或念头原文")
    created_at: str


@router.get("/fetch_talk", response_model=List[TalkMessage], summary="取走 agent 想对某人说的话")
async def fetch_talk(
    agent_id: str = Query(..., description="Agent ID"),
    human: str = Query(..., description="人类的角色名（与关系表里的人名一致，如'史塔克'）"),
):
    """
    agent 主动想对这个人说的话（任务完成后的通知、想说出口的念头），按时间先后返回。
    **取走即从发件箱删除**，同一条消息只会返回一次；没有消息时返回空列表。

    只有名字不是系统里某个 agent 的人才会有消息：对 agent 的主动联系直接调用对方的 react，不经过发件箱。
    消息只保留 5 分钟，超时没取走的不再返回。
    """
    return await outreach_service.fetch_talk(agent_id, human)



class ConversationLine(BaseModel):
    """两个 agent 对话中的一句话"""
    id: str = Field(..., description="这句话的事件 id，也是增量查询的游标")
    speaker: str = Field(..., description="说这句话的 agent_id")
    listener: str = Field(..., description="听这句话的 agent_id")
    content: str = Field(..., description="说出口的话；沉默时为空")
    silent: bool = Field(False, description="是否选择不说话（content 为空）")
    proactive: bool = Field(False, description="是否是主动开口（待办到点、任务完成通知等），不是回应对方")
    source: Optional[str] = Field(None, description="主动开口的来源：task / thought；回应对方时为空")
    timestamp: str = Field(..., description="说出这句话的时间（UTC，ISO 格式）")


class ConversationResponse(BaseModel):
    lines: List[ConversationLine]
    cursor: Optional[str] = Field(None, description="下次轮询传给 after 的游标；没有新内容时与传入的 after 相同")


@router.get("/conversation", response_model=ConversationResponse, summary="两个 agent 之间的对话")
async def conversation(
    agent_a: str = Query(..., description="一方的 agent_id"),
    agent_b: str = Query(..., description="另一方的 agent_id"),
    after: Optional[str] = Query(None, description="增量游标：上次返回的 cursor。不传时返回最近 limit 句"),
    limit: int = Query(50, ge=1, le=500, description="最多返回多少句"),
    include_silent: bool = Query(False, description="是否返回沉默的轮次（content 为空）"),
):
    """
    从生命事件里还原两个 agent 之间说过的话，按说出的先后排列。前端周期性地带上 cursor 轮询即可：
    驱动方用 react 一来一回的对话，和待办到点时主动开口（outreach deliver）说的话，都会出现在这里。

    双方互相的称呼就是对方的 agent_id（关系表里用对方的 agent_id 记对方），只返回两人之间的话。
    主动开口只说一轮：对方回了一句之后，要不要接着回应由对话的驱动方决定。
    """
    if after and not ObjectId.is_valid(after):
        raise HTTPException(status_code=400, detail=f"after 不是合法的游标：{after!r}")
    events = await agent_life_event_repository.find_conversation(agent_a, agent_b, after=after, limit=limit)
    other = {agent_a: agent_b, agent_b: agent_a}
    lines: List[ConversationLine] = []
    for e in events:
        data = e.get("data") or {}
        proactive = e["event_type"] == "proactive_talk"
        content = (data.get("content") if proactive else data.get("response")) or ""
        silent = not content.strip()
        if silent and not include_silent:
            continue
        lines.append(ConversationLine(
            id=str(e["_id"]),
            speaker=e["agent_id"],
            listener=other[e["agent_id"]],
            content=content,
            silent=silent,
            proactive=proactive,
            source=data.get("source") if proactive else None,
            timestamp=e["timestamp"].isoformat() + "Z",
        ))
    # 游标跟着事件走（包括被过滤掉的沉默），否则沉默的那条会被反复查到
    cursor = str(events[-1]["_id"]) if events else after
    return ConversationResponse(lines=lines, cursor=cursor)


# ---------------- 多人对话 ----------------

class StartConversationRequest(BaseModel):
    """启动多个 agent 之间的自由对话"""
    participants: List[str] = Field(..., min_length=2, description="参与对话的全部 agent_id（至少 2 个）")
    initiator: str = Field(..., description="首先发起对话的 agent_id，必须在 participants 里")
    first_message: str = Field(..., min_length=1, description="发起人说的第一句话")
    to_agents: List[str] = Field(default_factory=list,
                                 description="第一句话说给谁（发起人以外的参与者）。free 模式必填；group 模式忽略，第一句给所有人")
    mode: Literal["free", "group"] = Field(
        "free", description="free（自由社交）：话说给谁就只给谁，之后每句回复只回给刚才对他说话的人；"
                            "group（群聊，像微信群）：任何人说的话，其他所有参与者都收到")
    max_turns: int = Field(40, ge=1, le=500, description="最多 react 多少次（每个收到话的人 react 一次算一轮）")
    turn_interval: float = Field(0.0, ge=0, le=60, description="每轮之间停多少秒，给前端留出看的时间")


class ConversationSession(BaseModel):
    session_id: str
    mode: str
    participants: List[str]
    initiator: str
    first_message: str
    first_to: List[str]
    max_turns: int
    turn_interval: float
    status: str = Field(..., description="running / finished（没人接话或到轮数上限）/ stopped / failed")
    turns: int = Field(..., description="已经 react 的次数")
    lines: int = Field(..., description="说出口的话的句数（含第一句）")
    stop_reason: Optional[str] = None
    stop_requested: bool = Field(False, description="是否已经请求停止（循环里下一次检查前会看到）")
    strangers: Dict[str, List[str]] = Field(
        default_factory=dict, description="谁的关系表里没有记谁（按 agent_id）：对他来说对方是陌生人。只是提示，不影响对话进行")
    started_at: str = Field(..., description="会话开始时间（UTC，ISO 格式）。会话内容就是这之后参与者之间说的话")
    ended_at: Optional[str] = None


class ConversationSessionList(BaseModel):
    sessions: List[ConversationSession]
    cursor: Optional[str] = Field(None, description="下一页传给 before 的游标（本页最后一场的 session_id）；没有更多时为 null")


class SessionLine(BaseModel):
    """多人对话中的一句话"""
    id: str = Field(..., description="这句话的事件 id，也是增量查询的游标")
    speaker: str = Field(..., description="说这句话的 agent_id")
    reply_to: Optional[str] = Field(None, description="这句话是在回应谁；主动开口时为空")
    listeners: List[str] = Field(..., description="这句话说给谁：free 模式是回应的那个人，group 模式是其他所有参与者")
    content: str
    proactive: bool = Field(False, description="是否是主动开口（第一句话、待办到点主动说的话），不是回应别人")
    source: Optional[str] = Field(None, description="主动开口的来源：conversation（第一句）/ task / thought")
    timestamp: str = Field(..., description="UTC，ISO 格式")


class SessionLinesResponse(BaseModel):
    session: ConversationSession
    lines: List[SessionLine]
    cursor: Optional[str] = Field(None, description="下次轮询传给 after 的游标；没有新内容时与传入的 after 相同")


async def _get_session(session_id: str) -> dict:
    state = await conversation_service.get(session_id)
    if not state:
        raise HTTPException(status_code=404, detail=f"会话不存在或已过期：{session_id}")
    return state


@router.post("/conversation/start", response_model=ConversationSession, summary="启动多个 agent 之间的自由对话")
async def start_conversation(request: StartConversationRequest = Body(...)):
    """
    发起人先说第一句，之后在后台驱动：收到话的人各自 react 一次，说出口的话按模式发给下一批人，
    直到没人再接话（都沉默）、达到 max_turns 或被停止。接口立即返回，对话内容用
    `GET /brain/conversation/{session_id}/lines` 带 cursor 轮询。

    参与者之间用 agent_id 互相称呼：关系表里没用对方的 agent_id 记对方时，对方会被当成陌生人（见返回的 strangers）。
    同一个 agent 同一时间只能在一场进行中的对话里。
    """
    try:
        return await conversation_service.start(
            participants=request.participants, initiator=request.initiator.strip(),
            first_message=request.first_message, to_agents=request.to_agents, mode=request.mode,
            max_turns=request.max_turns, turn_interval=request.turn_interval,
        )
    except ConversationError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/conversation/sessions", response_model=ConversationSessionList, summary="全部多人对话会话（从新到旧翻页）")
async def list_conversation_sessions(
    limit: int = Query(20, ge=1, le=100, description="一页多少场"),
    before: Optional[str] = Query(None, description="翻页游标：上一页返回的 cursor（session_id）"),
    status: Optional[str] = Query(None, description="只看某个状态：running / finished / stopped / failed"),
    agent_id: Optional[str] = Query(None, description="只看包含这个 agent 的会话"),
):
    """
    会话的配置和状态都在 MongoDB 里，随时可以查，不受会话是否结束、服务是否重启过影响。
    一场会话的内容用 `GET /conversation/{session_id}/lines` 取：以 started_at 为锚点，取这之后参与者之间说的话。
    """
    if status and status not in (STATUS_RUNNING, STATUS_FINISHED, STATUS_STOPPED, STATUS_FAILED):
        raise HTTPException(status_code=400, detail=f"status 只能是 running / finished / stopped / failed，收到 {status!r}")
    try:
        docs = await conversation_session_repository.list_sessions(
            limit=limit + 1, before=before, status=status, agent_id=agent_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    has_more = len(docs) > limit
    docs = docs[:limit]
    sessions = [ConversationSession(**to_api(d)) for d in docs]
    return ConversationSessionList(
        sessions=sessions,
        cursor=sessions[-1].session_id if has_more else None)


@router.get("/conversation/{session_id}", response_model=ConversationSession, summary="查询多人对话的状态")
async def get_conversation_session(session_id: str):
    return await _get_session(session_id)


@router.post("/conversation/{session_id}/stop", response_model=ConversationSession, summary="停止多人对话")
async def stop_conversation(session_id: str):
    """正在进行的那一次 react 会做完，之后不再继续"""
    state = await conversation_service.stop(session_id)
    if not state:
        raise HTTPException(status_code=404, detail=f"会话不存在或已过期：{session_id}")
    return state


@router.get("/conversation/{session_id}/lines", response_model=SessionLinesResponse, summary="多人对话的内容（分页）")
async def conversation_lines(
    session_id: str,
    after: Optional[str] = Query(None, description="翻页游标：上次返回的 cursor。不传时从会话开始（started_at）取最早的 limit 句"),
    limit: int = Query(50, ge=1, le=500, description="最多返回多少句"),
):
    """
    会话开始（started_at）之后参与者之间说的话，按说出的先后排列，从最早往后翻页；
    会话结束后也能继续查（会话记录永久保留）。通过页面上的 cursor 拿下一页，到最后一页 cursor 不再变化。

    除了对话驱动里一来一回的话，待办到点时参与者主动对其他参与者开口的话也在这段时间里，会出现（proactive=true）。
    """
    if after and not ObjectId.is_valid(after):
        raise HTTPException(status_code=400, detail=f"after 不是合法的游标：{after!r}")
    state = await _get_session(session_id)
    events = await conversation_service.find_lines(state, after=after, limit=limit)
    participants = state["participants"]
    lines: List[SessionLine] = []
    for e in events:
        data = e.get("data") or {}
        speaker = e["agent_id"]
        proactive = e["event_type"] == "proactive_talk"
        content = ((data.get("content") if proactive else data.get("response")) or "").strip()
        if not content:  # 沉默：没接话，不算一句
            continue
        if proactive:
            to = data.get("to")
            listeners = [t for t in (to if isinstance(to, list) else [to]) if t in participants]
            reply_to = None
        else:
            reply_to = data.get("speaker")
            listeners = ([p for p in participants if p != speaker] if state["mode"] == MODE_GROUP
                         else [reply_to])
        lines.append(SessionLine(
            id=str(e["_id"]), speaker=speaker, reply_to=reply_to, listeners=listeners, content=content,
            proactive=proactive, source=data.get("source") if proactive else None,
            timestamp=e["timestamp"].isoformat() + "Z",
        ))
    cursor = str(events[-1]["_id"]) if events else after
    return SessionLinesResponse(session=state, lines=lines, cursor=cursor)
