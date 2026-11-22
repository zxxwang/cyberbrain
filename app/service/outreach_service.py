"""
Outreach Service: agent 主动触达（主动开口说话）

两种来源：
- 任务完成：替某人完成的任务（如联网查资料）做完后，告诉对方结果
- 社交待办：要找某人的待办到点了（来自念头的，先由人格判断此刻去不去找，见 willingness_to_reach_out）。
  念头不当场说出口，想找某人一律先转成待办，经过去重

投递方式由关系表里对方的 kind 决定（不靠名字推测）：
- human：写入发件箱 outbox:{agent_id}:{人名}，前端通过 GET /brain/fetch_talk 取走（取走即删除）
- agent：用关系里记录的 agent_id 调用对方的 react，"我"作为说话人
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
from app.repository.relationship_repository import KIND_AGENT, KIND_HUMAN, relationship_repository
from app.service.agent_life_event_service import agent_life_event_service
from app.service.persona_manager import persona_manager
from app.service.prefrontal_lobe_memory import prefrontal_lobe_memory
from app.service.subjectivity_service import now_line, subjectivity_service

logger = logging.getLogger(__name__)

# 发件箱只保留最近的若干条：前端长时间不来取时，不让列表无限增长
OUTBOX_MAX = 50
# 主动开口时没有对方说的话，System3 需要一个"此刻对方说"的占位
PROACTIVE_SIGNAL = "（对方没有说话，这是我主动开口）"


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
        """取走 agent 想对某人说的话（按时间先后），取走即从发件箱删除"""
        key = outbox_key(agent_id, person_name)
        async with redis_client.client.pipeline(transaction=True) as pipe:
            pipe.lrange(key, 0, -1)
            pipe.delete(key)
            raw, _ = await pipe.execute()
        return [json.loads(r) for r in raw]

    # ---------------- 投递 ----------------

    async def deliver(self, agent_id: str, person_name: str, plan: str, source: str, ref: Any = None) -> Optional[Dict]:
        """
        按关系表里对方的 kind 投递"我"主动要说的话。
        Returns: 投递记录（含说出口的话），对方不在关系表里或没有说出口时返回 None
        """
        rel = await relationship_repository.get(agent_id, person_name)
        if not rel:
            logger.info(f"Outreach skipped for {agent_id}: '{person_name}' is not in relationships (stranger)")
            return None

        text = await self._speak(agent_id, person_name, plan)
        if not text:
            return None

        message = {
            "id": f"msg_{uuid.uuid4().hex}",
            "agent_id": agent_id,
            "to": person_name,
            "content": text,
            "source": source,
            "ref": ref,
            "created_at": datetime.now().isoformat(),
        }
        if rel["kind"] == KIND_HUMAN:
            key = outbox_key(agent_id, person_name)
            async with redis_client.client.pipeline(transaction=True) as pipe:
                pipe.rpush(key, json.dumps(message, ensure_ascii=False))
                pipe.ltrim(key, -OUTBOX_MAX, -1)
                await pipe.execute()
            message["delivered_via"] = "outbox"
        elif rel["kind"] == KIND_AGENT:
            # 对方是 agent：调用对方的 react。说话人用"对方关系表里对我的称呼"，对方才认得出是谁；
            # 对方没有记录我时，退回用我的 agent_id
            from app.service.cyber_brain import cyber_brain
            my_name = await self._name_known_by(rel["agent_id"], agent_id)
            reply = await cyber_brain.react(agent_id=rel["agent_id"], signal=text, speaker=my_name)
            message["delivered_via"] = "react"
            message["reply"] = reply.get("response", "")
            # 对方的回复也是"我"经历的对话
            if message["reply"]:
                await prefrontal_lobe_memory.append(agent_id, message["reply"], role="user", speaker=person_name)

        await agent_life_event_service.record_proactive_talk(agent_id=agent_id, message=message)
        logger.info(f"Outreach {agent_id} → {person_name} via {message['delivered_via']} ({source}): {text[:60]}")
        return message

    @staticmethod
    async def _name_known_by(other_agent_id: str, my_agent_id: str) -> str:
        """对方（另一个 agent）的关系表里，记录的 kind=agent 且 agent_id 是我的那个名字"""
        for name, rel in (await relationship_repository.load_all(other_agent_id)).items():
            if rel["kind"] == KIND_AGENT and rel["agent_id"] == my_agent_id:
                return name
        return my_agent_id

    async def _speak(self, agent_id: str, person_name: str, plan: str) -> str:
        """用 System3 把要说的意思变成"我"说出口的话，并写入工作记忆"""
        from app.service.cyber_brain import NEUTRAL_EMOTION, cyber_brain, parse_lies
        speaker_info, _ = await cyber_brain._format_speaker_info(person_name, agent_id)
        _, state_only = subjectivity_service.format_for_prompts(await subjectivity_service.get_context(agent_id))
        working_memory = await prefrontal_lobe_memory.get_context(agent_id)
        raw = await cyber_brain._system3(
            agent_id, dict(NEUTRAL_EMOTION), plan, working_memory, PROACTIVE_SIGNAL, speaker_info, state_only)
        text, lies = parse_lies(raw)
        if not text:
            return ""
        # 写入工作记忆，标明是主动对谁说的：之后对方来问，"我"知道自己已经说过
        await prefrontal_lobe_memory.append(agent_id, f"（主动找{person_name}说）{text}", role="assistant",
                                            speaker="我", lies=lies)
        return text


outreach_service = OutreachService()
