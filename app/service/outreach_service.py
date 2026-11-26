"""
Outreach Service: agent 主动触达（主动开口说话）

两种来源：
- 任务完成：替某人完成的任务（如联网查资料）做完后，告诉对方结果
- 社交待办：要找某人的待办到点了（来自念头的，先由人格判断此刻去不去找，见 willingness_to_reach_out）。
  念头不当场说出口，想找某人一律先转成待办，经过去重

投递方式按对方的名字是不是系统里某个 agent 的 agent_id 决定（见 agent_directory）：
- 是 agent：直接调用对方的 react，"我"的 agent_id 作为说话人
- 不是：当作真人，写入发件箱 outbox:{agent_id}:{人名}，前端通过 GET /brain/fetch_talk 取走（取走即删除）。
  发件箱只保留 OUTBOX_TTL_SECONDS（5 分钟）：前端很久没来取时，下次打开对话框不会一下弹出一堆过时的话
- 不在关系表里：不主动联系（陌生人），等对方下次来问

说出口的话由 System3 按"我"的说话习惯生成；说完写入"我"的工作记忆，之后的对话知道自己已经说过。
"""
import json
import logging
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.client.doubao_client import doubao_client
from app.client.redis_client import redis_client
from app.repository.relationship_repository import relationship_repository
from app.service.agent_directory import is_agent
from app.service.agent_life_event_service import agent_life_event_service
from app.service.persona_manager import persona_manager
from app.service.prefrontal_lobe_memory import prefrontal_lobe_memory
from app.service.subjectivity_service import now_line, subjectivity_service

logger = logging.getLogger(__name__)

# 发件箱只保留最近的若干条：前端长时间不来取时，不让列表无限增长
OUTBOX_MAX = 50
# 发件箱里的话只在 5 分钟内有效：过了这个时间还没被取走，就不再弹给对方（"刚才想跟你说"已经不是刚才了）
OUTBOX_TTL_SECONDS = 300
# 主动开口时没有对方说的话，System3 需要一个"此刻对方说"的占位
PROACTIVE_SIGNAL = "（对方没有说话，这是我主动开口）"

# 没有动机信息时（如任务做完了通知对方）的"此刻的状态"。不写"平静"：没有对方的话可以反应，
# 不等于我很平静；写成"平静、强度 0"会和整体状态（心情很差、压力很大）互相矛盾
PROACTIVE_NO_INSTINCT = {"emotion": "没有特别的情绪", "intensity": 0.0, "impulse": "无", "engagement": 0.5}


def proactive_instinct(person: str, *, committed: bool, intensity: Optional[float] = None,
                       probs: Optional[Dict[str, float]] = None, defer_count: int = 0) -> Dict[str, Any]:
    """
    主动开口时"我此刻的状态"（System3 的本能反应栏）。

    主动开口时对方没有说话，System1 没有东西可以反应，以前固定给"平静、强度 0、无冲动"：
    和整体状态矛盾，也丢了开口的情绪——心里挂着的事有多重、想找又犹豫不犹豫、之前拖了几次。
    这些都在待办和"会不会去找"的判断里，不需要再调用模型：
    - intensity：念头的紧迫度（答应过的事没有，按中等）
    - impulse：会不会去找的判断。"现在去找"明显最高是想找，和"晚点"差不多是勉强开口；推迟过几次要说出来
    - engagement：现在去找的概率（越勉强越不想多说）
    """
    defer_count = int(defer_count or 0)
    delayed = ("，之前好几次想找都没去" if defer_count >= 2 else "，之前想找过一次没去" if defer_count == 1 else "")
    if committed:
        return {"emotion": "答应过的事，该去说了", "intensity": 0.5 if intensity is None else float(intensity),
                "impulse": f"把答应的事告诉{person}" + ("，已经拖了一阵" if defer_count else ""),
                "engagement": 0.5}
    now = later = None
    if probs:
        now, later = float(probs.get("now", 0.0)), float(probs.get("later", 0.0))
    if now is None:
        impulse = f"想去找{person}"
    elif now - later < 0.15:
        impulse = f"想找{person}，又有点犹豫"
    else:
        impulse = f"想去找{person}"
    return {"emotion": "心里一直挂着这件事", "intensity": 0.5 if intensity is None else float(intensity),
            "impulse": impulse + delayed,
            "engagement": 0.5 if now is None else max(0.0, min(1.0, now))}


def outbox_key(agent_id: str, person_name: str) -> str:
    return f"outbox:{agent_id}:{person_name}"


class OutreachService:

    # ---------------- 对外入口 ----------------

    async def notify_task_done(self, agent_id: str, task: Dict, summary: str, details: str = "") -> Optional[Dict]:
        """
        替某人完成的任务做完了，告诉对方。只通知关系表里的人（陌生人不主动联系）。

        Args:
            summary: 结果概述（如"上网查了资料，整理进知识库：……"）
            details: 可以提一两句的要点（如新知识的正文）
        """
        person = task.get("related_person")
        if not person:
            return None
        plan = (f"我主动告诉对方：之前答应替对方做的事「{task.get('content', '')}」已经做完了。\n"
                f"结果：{summary}\n"
                + (f"可以简要提一两个要点（只说下面写到的，不要补充别的）：\n{details}\n" if details else "")
                + "说清做完了、结果是什么。这是我主动开口，对方刚才没有说话。")
        return await self.deliver(agent_id, person, plan, source="task", ref=task.get("task_id"))

    async def willingness_to_reach_out(self, agent_id: str, person: str, reason: str,
                                       rel: Optional[Dict] = None) -> Optional[Dict[str, float]]:
        """
        念头转成的社交待办到点了：按"我"的性格、和对方的关系、刚才的对话，判断此刻会不会主动去找对方。
        返回三个选项的概率 {"now", "later", "never"}，失败返回 None。

        问的是会不会去找这个人，不是会不会把心事说出来（念头多半是心事，"病理报告还没出""她是不是在躲我"，
        按后者问连"要不要联系自己的妈妈"都是 0）：找了也不一定提这件事，可以找个由头、问问近况
        """
        rel = rel or await relationship_repository.get(agent_id, person)
        if not rel:
            return None
        persona = await persona_manager.get(agent_id)
        recent = await prefrontal_lobe_memory.get_context(agent_id)
        state = (f"【此刻】{now_line()}\n\n"
                 f"【我是谁】\n{persona['system1']}\n\n"
                 f"【对方是谁】{person}：{rel['relationship']}，{rel['description']}\n\n"
                 f"【最近的对话】\n{recent[-1500:] or '（无）'}\n\n"
                 f"【我一直在想的事】{reason}")
        try:
            resp = await doubao_client.decide(state=state, questions={"reach_out": {
                "type": "choice",
                "instructions": (f"按我的性格和我与{person}的关系，我会不会主动去找{person}（发消息、打电话或者见面）？"
                                 f"找了不一定要提心里这件事，可以找个由头，或者只是问问近况。"),
                "criteria": {
                    "now": "会，现在就去找",
                    "later": "会去找，但不是现在（比如现在找不合时宜）",
                    "never": "不会主动去找；或者刚刚才找过",
                },
            }})
            probs = resp.get("answers", {}).get("reach_out", {}).get("probabilities") or {}
            return {k: float(probs.get(k, 0.0)) for k in ("now", "later", "never")}
        except Exception as e:
            logger.error(f"Reach-out decision failed for {agent_id}: {e}", exc_info=True)
            return None

    async def fetch_talk(self, agent_id: str, person_name: str) -> List[Dict]:
        """
        取走 agent 想对某人说的话（按时间先后），取走即从发件箱删除。
        key 的过期时间每次写入都会刷新，所以再按每条的 created_at 过滤一次：只返回 5 分钟内说的
        """
        key = outbox_key(agent_id, person_name)
        async with redis_client.client.pipeline(transaction=True) as pipe:
            pipe.lrange(key, 0, -1)
            pipe.delete(key)
            raw, _ = await pipe.execute()
        now = datetime.now()
        messages = []
        for r in raw:
            msg = json.loads(r)
            try:
                age = (now - datetime.fromisoformat(msg.get("created_at", ""))).total_seconds()
            except (TypeError, ValueError):
                age = 0  # 没有时间戳的按刚说的处理
            if age <= OUTBOX_TTL_SECONDS:
                messages.append(msg)
        return messages

    # ---------------- 投递 ----------------

    async def deliver(self, agent_id: str, person_name: str, plan: str, source: str, ref: Any = None,
                      instinct: Optional[Dict[str, Any]] = None) -> Optional[Dict]:
        """
        投递"我"主动要说的话：对方的名字是系统里的 agent → 调用对方的 react；否则写进发件箱。
        Args:
            instinct: 开口时"我此刻的状态"（见 proactive_instinct）；不传时用 PROACTIVE_NO_INSTINCT
        Returns: 投递记录（含说出口的话），对方不在关系表里或没有说出口时返回 None
        """
        rel = await relationship_repository.get(agent_id, person_name)
        if not rel:
            logger.info(f"Outreach skipped for {agent_id}: '{person_name}' is not in relationships (stranger)")
            return None

        instinct = instinct or dict(PROACTIVE_NO_INSTINCT)
        text = await self._speak(agent_id, person_name, plan, instinct)
        if not text:
            return None

        message = {
            "id": f"msg_{uuid.uuid4().hex}",
            "agent_id": agent_id,
            "to": person_name,
            "content": text,
            "source": source,
            "ref": ref,
            "instinct": instinct,  # 开口时的状态，便于回看"为什么这样说"
            "created_at": datetime.now().isoformat(),
        }
        if await is_agent(person_name):
            # 对方是 agent：直接调用对方的 react，说话人是我的 agent_id。
            # 对方要认得出我，它的关系表里就得用我的 agent_id 记我（与我记它的方式对称）。
            # 先记下"我说了这句话"再调用对方：生命事件按写入顺序就是对话顺序（开场白在对方回复之前），
            # 对话查询接口（/brain/conversation）按这个顺序还原两个人的对话
            from app.service.cyber_brain import cyber_brain
            message["delivered_via"] = "react"
            await agent_life_event_service.record_proactive_talk(agent_id=agent_id, message=message)
            reply = await cyber_brain.react(agent_id=person_name, signal=text, speaker=agent_id)
            message["reply"] = reply.get("response", "")
            # 对方的回复也是"我"经历的对话。主动开口只说这一轮，要不要接着回应由对话的驱动方决定：
            # 让"我"react 这句回复时，react 会认领这条记录（awaiting_reply），不会重复写入工作记忆
            if message["reply"]:
                await prefrontal_lobe_memory.append(agent_id, message["reply"], role="user", speaker=person_name,
                                                    awaiting_reply=True)
            logger.info(f"Outreach {agent_id} → {person_name} via react ({source}): {text[:60]}")
            return message
        else:
            # 不是系统里的 agent：当作真人，写进发件箱等前端取走，5 分钟没取走就作废
            key = outbox_key(agent_id, person_name)
            async with redis_client.client.pipeline(transaction=True) as pipe:
                pipe.rpush(key, json.dumps(message, ensure_ascii=False))
                pipe.ltrim(key, -OUTBOX_MAX, -1)
                pipe.expire(key, OUTBOX_TTL_SECONDS)
                await pipe.execute()
            message["delivered_via"] = "outbox"

        await agent_life_event_service.record_proactive_talk(agent_id=agent_id, message=message)
        logger.info(f"Outreach {agent_id} → {person_name} via {message['delivered_via']} ({source}): {text[:60]}")
        return message

    async def _speak(self, agent_id: str, person_name: str, plan: str,
                     instinct: Optional[Dict[str, Any]] = None) -> str:
        """用 System3 把要说的意思变成"我"说出口的话，并写入工作记忆"""
        from app.service.cyber_brain import cyber_brain, parse_lies
        speaker_info, _ = await cyber_brain._format_speaker_info(person_name, agent_id)
        _, state_only = subjectivity_service.format_for_prompts(await subjectivity_service.get_context(agent_id))
        working_memory = await prefrontal_lobe_memory.get_context(agent_id)
        raw = await cyber_brain._system3(
            agent_id, instinct or dict(PROACTIVE_NO_INSTINCT), plan, working_memory, PROACTIVE_SIGNAL,
            speaker_info, state_only)
        text, lies = parse_lies(raw)
        if not text:
            return ""
        # 写入工作记忆，标明是主动对谁说的：之后对方来问，"我"知道自己已经说过
        await prefrontal_lobe_memory.append(agent_id, f"（主动找{person_name}说）{text}", role="assistant",
                                            speaker="我", lies=lies)
        return text


outreach_service = OutreachService()
