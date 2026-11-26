"""
Conversation Service：多个 agent 之间的自由对话

启动时给出参与者、发起人、第一句话和第一句话说给谁，之后由这里在后台驱动，直到没人接话、达到轮数上限或被停止。

两种模式（决定一句话说出来后谁收到）：
- group（群聊，像微信群）：任何人说的话，除说话人以外的所有参与者都收到
- free（自由社交）：话是说给谁的就只给谁。第一句给 to_agents；之后每句回复只给刚才对他说话的那个人

收到一句话 = 对这句话 react 一次。react 会真的决定说不说、说什么，并把这句话和自己的回应写进工作记忆；
沉默（response 为空）就是没接话，这句话到他这里结束。每说出一句非空的话，就按模式发给下一批人，排进队列。

对话内容不另存：每句话都在生命事件里（react_output / 发起人第一句的 proactive_talk）。
会话查询以会话的 started_at 为锚点，从 MongoDB 里取这之后参与者之间说的话；待办到点时主动对其他参与者
开口的话也在其中（它们不属于任何一场会话，只是恰好落在会话的时间段里）。

会话本身（参与的 agent、初始 poke 的话术、状态、开始/结束时间）存在 MongoDB 的 conversation_session 集合，
前端随时可以列出全部会话，再按 session_id 取它之后的对话，分页查询。
驱动任务仍在本进程内：服务重启后，记录还是 running 的会话会被标成中断（见 get）。

同一个 agent 同一时间只能在一个进行中的会话里：react 是按 agent 串行写工作记忆的，两个会话同时驱动同一个 agent 会把对话搅在一起。
没有沙箱，每个 agent 在系统里唯一存在，所以 started_at 就足够作为"这场会话第一条对话之前"的锚点。
"""
import asyncio
import logging
import random
import uuid
from collections import deque
from datetime import datetime
from typing import Any, Deque, Dict, List, Optional, Tuple

from app.repository.conversation_session_repository import (
    conversation_session_repository,
    to_api,
    utc_iso,
)
from app.repository.relationship_repository import relationship_repository
from app.service.agent_directory import is_agent
from app.service.agent_life_event_service import agent_life_event_service
from app.service.prefrontal_lobe_memory import prefrontal_lobe_memory

logger = logging.getLogger(__name__)

MODE_GROUP = "group"
MODE_FREE = "free"
MODES = (MODE_GROUP, MODE_FREE)

STATUS_RUNNING = "running"
STATUS_FINISHED = "finished"
STATUS_STOPPED = "stopped"
STATUS_FAILED = "failed"

DEFAULT_MAX_TURNS = 40

# 自己说的话在工作记忆里的说话人（与 cyber_brain.SELF_SPEAKER 一致）
SELF_SPEAKER = "我"


# 驱动循环每轮写回的字段：只写自己的，停止标记（stop_requested）由 request_stop 单独写
LOOP_FIELDS = ("status", "turns", "lines", "stop_reason", "ended_at")


class ConversationError(ValueError):
    """启动参数不合法（参与者不存在、发起人不在参与者里、正在别的会话里……）"""


class ConversationService:

    def __init__(self):
        self._tasks: Dict[str, asyncio.Task] = {}
        self._busy: Dict[str, str] = {}  # agent_id -> 正在进行的 session_id

    # ---------------- 对外入口 ----------------

    async def start(self, participants: List[str], initiator: str, first_message: str,
                    to_agents: Optional[List[str]] = None, mode: str = MODE_FREE,
                    max_turns: int = DEFAULT_MAX_TURNS, turn_interval: float = 0.0) -> Dict[str, Any]:
        """
        启动一场对话，立即返回会话信息，对话在后台进行。

        Args:
            participants: 参与对话的全部 agent_id（至少 2 个）
            initiator: 发起人（必须在 participants 里）
            first_message: 发起人说的第一句话
            to_agents: 第一句话说给谁。free 模式必填；group 模式不看，第一句也给除发起人外的所有人
            mode: group（群聊）或 free（自由社交）
            max_turns: 最多 react 多少次（每个收到话的人 react 一次算一轮），防止对话无限进行
            turn_interval: 每轮之间停多少秒，给前端留出看的时间
        """
        participants = list(dict.fromkeys(p.strip() for p in participants if p and p.strip()))
        first_message = (first_message or "").strip()
        if mode not in MODES:
            raise ConversationError(f"mode 必须是 {MODES} 之一，收到 {mode!r}")
        if len(participants) < 2:
            raise ConversationError("至少需要 2 个参与者")
        if initiator not in participants:
            raise ConversationError(f"发起人 {initiator!r} 不在参与者里")
        if not first_message:
            raise ConversationError("第一句话不能为空")
        missing = [p for p in participants if not await is_agent(p)]
        if missing:
            raise ConversationError(f"这些 agent 不存在：{missing}")

        others = [p for p in participants if p != initiator]
        if mode == MODE_GROUP:
            first_to = others
        else:
            first_to = list(dict.fromkeys(a.strip() for a in (to_agents or []) if a and a.strip()))
            if not first_to:
                raise ConversationError("free 模式需要指定第一句话说给谁（to_agents）")
            bad = [a for a in first_to if a not in others]
            if bad:
                raise ConversationError(f"第一句话的接收人必须是发起人以外的参与者：{bad}")

        busy = {p: self._busy[p] for p in participants if p in self._busy}
        if busy:
            raise ConversationError(f"这些 agent 正在别的对话里：{busy}")

        session_id = f"conv_{uuid.uuid4().hex[:12]}"
        state = {
            "session_id": session_id,
            "mode": mode,
            "participants": participants,
            "initiator": initiator,
            "first_message": first_message,   # 初始 poke 的话术
            "first_to": first_to,
            "max_turns": max_turns,
            "turn_interval": turn_interval,
            "status": STATUS_RUNNING,
            "turns": 0,            # 已经 react 的次数
            "lines": 1,            # 说出口的话（含第一句）
            "stop_reason": None,
            "stop_requested": False,
            "strangers": await self._strangers(participants),
            # 会话内容的锚点：这场会话的话都在这之后说出（见 find_lines）。
            # 带 Z 的 UTC ISO：start 直接把 state 返回给接口，格式必须和 get（走 to_api）一致
            "started_at": utc_iso(),
            "ended_at": None,
        }
        await conversation_session_repository.create_session(state)
        for p in participants:
            self._busy[p] = session_id

        task = asyncio.create_task(self._run(state))
        self._tasks[session_id] = task
        task.add_done_callback(lambda _t, sid=session_id: self._tasks.pop(sid, None))
        logger.info(f"Conversation {session_id} started ({mode}): {initiator} → {first_to}, "
                    f"participants={participants}")
        return state

    async def get(self, session_id: str) -> Optional[Dict[str, Any]]:
        """会话状态（对外表示：时间是 ISO 字符串）；不存在返回 None"""
        doc = await conversation_session_repository.get_session(session_id)
        if not doc:
            return None
        if doc["status"] == STATUS_RUNNING and session_id not in self._tasks:
            # 记录是 running，但本进程里没有驱动任务（服务重启过、被强杀）：对话已经中断了
            await conversation_session_repository.update_session(session_id, {
                "status": STATUS_STOPPED,
                "stop_reason": doc.get("stop_reason") or "服务重启，对话中断",
                "ended_at": doc.get("ended_at") or utc_iso(),
            })
            doc.update(await conversation_session_repository.get_session(session_id))
        return to_api(doc)

    async def stop(self, session_id: str) -> Optional[Dict[str, Any]]:
        """停止会话：正在进行的那一次 react 会做完，之后不再继续"""
        state = await self.get(session_id)
        if not state:
            return None
        if state["status"] == STATUS_RUNNING:
            # 只打标记：驱动循环手上的 state 只写轮数等自己的字段，不会把它冲掉
            await conversation_session_repository.request_stop(session_id)
        return await self.get(session_id)

    async def find_lines(self, state: Dict[str, Any], after: Optional[str], limit: int) -> List[Dict[str, Any]]:
        """会话里说过的话（生命事件）：started_at 之后参与者之间说的话，从最早往后取，after 用来翻页"""
        from app.repository.agent_life_event_repository import agent_life_event_repository
        started_at = datetime.fromisoformat(str(state["started_at"]).rstrip("Z"))
        return await agent_life_event_repository.find_group_conversation(
            state["participants"], after=after, limit=limit, since=started_at)

    # ---------------- 驱动 ----------------

    async def _run(self, state: Dict[str, Any]) -> None:
        session_id = state["session_id"]
        participants = state["participants"]
        try:
            initiator, text = state["initiator"], state["first_message"]
            # 第一句话不是 react 说出来的：写进发起人的工作记忆（之后的对话接得上），并记一条主动开口事件
            await prefrontal_lobe_memory.append(initiator, text, role="assistant", speaker=SELF_SPEAKER)
            await agent_life_event_service.record_proactive_talk(agent_id=initiator, message={
                "id": f"msg_{uuid.uuid4().hex}",
                "agent_id": initiator,
                "to": state["first_to"],
                "content": text,
                "source": "conversation",
                "ref": session_id,
                "delivered_via": "react",
                "created_at": datetime.now().isoformat(),
            })

            # 队列里每一项是一句说出口的话：(说话人, 内容, 收到的人)
            queue: Deque[Tuple[str, str, List[str]]] = deque([(initiator, text, list(state["first_to"]))])
            stop_reason = "没有人再接话"
            while queue:
                speaker, text, recipients = queue.popleft()
                # 群聊里同一句话谁先接没有规定，打乱一下，别总是同一个人先说
                if state["mode"] == MODE_GROUP:
                    recipients = random.sample(recipients, len(recipients))
                for listener in recipients:
                    reason = await self._should_stop(state)
                    if reason:
                        stop_reason = reason
                        queue.clear()
                        break
                    if state["turns"] and state["turn_interval"] > 0:
                        await asyncio.sleep(state["turn_interval"])

                    from app.service.cyber_brain import cyber_brain
                    result = await cyber_brain.react(agent_id=listener, signal=text, speaker=speaker)
                    state["turns"] += 1
                    reply = (result.get("response") or "").strip()
                    if reply:
                        state["lines"] += 1
                        queue.append((listener, reply, self._next_recipients(state, listener, speaker)))
                    await self._save(state)
                    logger.info(f"Conversation {session_id} turn {state['turns']}: {speaker} → {listener}："
                                f"{reply[:40] or '（没接话）'}")

            status = STATUS_STOPPED if stop_reason == "手动停止" else STATUS_FINISHED
            await self._finish(state, status, stop_reason)
        except asyncio.CancelledError:
            # 服务关闭时驱动任务被取消：尽量把状态记成已停止，再把取消继续抛出去
            try:
                await self._finish(state, STATUS_STOPPED, "服务停止，对话中断")
            except Exception:
                pass
            raise
        except Exception as e:
            logger.error(f"Conversation {session_id} failed: {e}", exc_info=True)
            await self._finish(state, STATUS_FAILED, f"出错：{e}")
        finally:
            for p in participants:
                if self._busy.get(p) == session_id:
                    self._busy.pop(p, None)

    @staticmethod
    def _next_recipients(state: Dict[str, Any], speaker: str, replied_to: str) -> List[str]:
        """speaker 刚说了一句（回应 replied_to）：群聊发给除他以外的所有人，自由社交只回给刚才对他说话的人"""
        if state["mode"] == MODE_GROUP:
            return [p for p in state["participants"] if p != speaker]
        return [replied_to]

    async def _should_stop(self, state: Dict[str, Any]) -> Optional[str]:
        # 停止标记从库里读：stop 请求可能来自另一个请求线程，循环手上的 state 看不到
        doc = await conversation_session_repository.get_session(state["session_id"])
        if not doc:
            return "会话记录已被删除"
        if doc.get("stop_requested"):
            return "手动停止"
        if state["turns"] >= state["max_turns"]:
            return f"达到轮数上限（{state['max_turns']}）"
        return None

    async def _finish(self, state: Dict[str, Any], status: str, reason: str) -> None:
        state["status"] = status
        state["stop_reason"] = reason
        state["ended_at"] = utc_iso()
        await self._save(state)
        logger.info(f"Conversation {state['session_id']} {status}: {reason}, "
                    f"turns={state['turns']}, lines={state['lines']}")

    async def _save(self, state: Dict[str, Any]) -> None:
        """把驱动循环的进度写回库：只写循环自己的字段，停止标记由 stop 单独写"""
        await conversation_session_repository.update_session(
            state["session_id"], {k: state.get(k) for k in LOOP_FIELDS})

    @staticmethod
    async def _strangers(participants: List[str]) -> Dict[str, List[str]]:
        """
        谁的关系表里没有记谁（按 agent_id）。没记的人对他来说是陌生人：说话人识别会当成陌生人对待，
        不影响对话进行，但人设里"只对熟人怎样"的部分不会生效。返回给调用方作提示
        """
        out: Dict[str, List[str]] = {}
        for p in participants:
            rels = await relationship_repository.load_all(p)
            unknown = [q for q in participants if q != p and q not in rels]
            if unknown:
                out[p] = unknown
        return out


conversation_service = ConversationService()
