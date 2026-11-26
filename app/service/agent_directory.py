"""
Agent Directory：系统里现在有哪些 agent

一个 agent 存在 = Redis 里有它的 persona（persona:{id}:system1）或主体性上下文（subject_context:{id}）：
- initialize_agent 传了 persona 就会写 persona
- 传了 situation / overall_state / thoughts / tasks，或这个 agent 发生过对话，就会写 subject_context
不用 Qdrant episodic：没有情景记忆、或记忆已被衰减删除的 agent 都会漏掉。

主动开口时用它判断对方是谁：名字就是某个 agent 的 agent_id → 对方是 agent，直接调用它的 react；
否则当作真人，写进发件箱等前端取走。
"""
from typing import List

from app.client.redis_client import redis_client
from app.service.persona_manager import PERSONA_KEY_PREFIX

SUBJECT_CONTEXT_PREFIX = "subject_context:"
_PERSONA_SUFFIX = ":system1"


async def list_agent_ids() -> List[str]:
    """系统里全部 agent 的 id（排序）"""
    persona_keys = await redis_client.scan_keys(f"{PERSONA_KEY_PREFIX}*{_PERSONA_SUFFIX}")
    context_keys = await redis_client.scan_keys(f"{SUBJECT_CONTEXT_PREFIX}*")
    ids = {k[len(PERSONA_KEY_PREFIX):-len(_PERSONA_SUFFIX)] for k in persona_keys}
    # subject_context 下还有 :tasks_lock / :situation_lock 这类辅助 key，不是 agent
    ids |= {k[len(SUBJECT_CONTEXT_PREFIX):] for k in context_keys if ":" not in k[len(SUBJECT_CONTEXT_PREFIX):]}
    return sorted(ids)


async def is_agent(name: str) -> bool:
    """这个名字是不是系统里某个 agent 的 agent_id。只查两个 key 是否存在，不扫描"""
    if not name:
        return False
    return await redis_client.client.exists(
        f"{PERSONA_KEY_PREFIX}{name}{_PERSONA_SUFFIX}", f"{SUBJECT_CONTEXT_PREFIX}{name}") > 0
