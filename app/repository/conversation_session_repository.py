"""
Conversation Session Repository: 多人对话会话数据访问层（MongoDB）

职责：
- 一场会话一份文档：参与的 agent、初始 poke 的话术、状态、开始/结束时间等
- 前端随时可以列出全部会话（从新到旧翻页），再按会话的开始时间取它之后的对话
- 不做业务判断

会话内容不在这里：每句话都是生命事件（react_output / proactive_talk），按"会话开始时间之后、
参与者之间"从 agent_life_event 里取（见 AgentLifeEventRepository.find_group_conversation）。

文档里的 started_at / ended_at 是 datetime（UTC）。对外（接口、日志）一律是带 Z 的 ISO 字符串，
转换在 to_api；写回时由 _normalize_times 把 ISO 字符串还原成 datetime，避免驱动循环
每轮回调都写一遍两层时间。
"""
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.client.mongodb_client import mongodb_client
from app.config.settings import settings

logger = logging.getLogger(__name__)

TIME_FIELDS = ("started_at", "ended_at")


def utc_iso() -> str:
    """当前 UTC 时间，带 Z 后缀。start / _finish 写进文档的值和 to_api 读出来的格式要一致"""
    return datetime.utcnow().isoformat() + "Z"


def api_iso(value: Any) -> Optional[str]:
    """datetime → 对外表示的 UTC ISO 字符串；已经是字符串或空值时原样返回"""
    if not value or isinstance(value, str):
        return value
    return value.isoformat() + "Z"


def to_api(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Mongo 文档 → 对外表示：去掉 _id，时间转成 UTC ISO 字符串（秒级精度带毫秒，和事件的时间戳一致）"""
    out = {k: v for k, v in doc.items() if k != "_id"}
    for field in TIME_FIELDS:
        out[field] = api_iso(out.get(field))
    return out


def _normalize_times(values: Dict[str, Any]) -> Dict[str, Any]:
    """把更新里给的 ISO 字符串还原成 datetime；驱动循环手上的 state 是 ISO 字符串"""
    out = dict(values)
    for field in TIME_FIELDS:
        value = out.get(field)
        if isinstance(value, str):
            out[field] = datetime.fromisoformat(value.rstrip("Z"))
    return out


class ConversationSessionRepository:
    """多人对话会话仓储"""

    def __init__(self, collection_name: Optional[str] = None):
        # 测试可以指定自己的集合
        self._collection_name = collection_name
        self._indexes_created = False

    @property
    def collection_name(self) -> str:
        return self._collection_name or settings.MONGODB_COLLECTION_CONVERSATION_SESSION

    async def ensure_indexes(self):
        """确保索引已创建（幂等操作）"""
        if self._indexes_created:
            return
        try:
            collection = mongodb_client.get_collection(self.collection_name)
            # 列表用 _id 从新到旧翻页：不额外建索引，_id 索引是 MongoDB 固有的，反向遍历即可
            # （_id 上只能有 {_id: 1}，倒序索引建不了）
            # 按状态筛 / 按参与者筛
            await collection.create_index("status", name="session_status_idx")
            await collection.create_index("participants", name="session_participants_idx")
            # 服务重启后判断"记录还是 running、但本进程没有驱动任务"的会话
            await collection.create_index("started_at", name="session_started_idx")
            self._indexes_created = True
            logger.info(f"Indexes created for collection: {self.collection_name}")
        except Exception as e:
            logger.error(f"Failed to create conversation session indexes: {e}", exc_info=True)

    async def create_session(self, state: Dict[str, Any]) -> None:
        """写入一场新会话。state 来自 ConversationService.start（时间是 ISO 字符串）"""
        collection = mongodb_client.get_collection(self.collection_name)
        doc = _normalize_times(state)
        doc.pop("_id", None)
        await collection.insert_one(doc)

    async def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """按 session_id 取会话文档（含 _id，翻页要用）；不存在返回 None"""
        collection = mongodb_client.get_collection(self.collection_name)
        return await collection.find_one({"session_id": session_id})

    async def update_session(self, session_id: str, values: Dict[str, Any]) -> bool:
        """
        只更新给定的字段。

        驱动循环每轮把轮数写回，必须只写自己的字段：停止标记是另一处写进来的，
        整体覆盖会把它冲掉（之前放在 Redis 会话记录里就踩过这个坑）。
        """
        values = {k: v for k, v in _normalize_times(values).items() if k not in ("_id", "session_id")}
        if not values:
            return False
        collection = mongodb_client.get_collection(self.collection_name)
        result = await collection.update_one({"session_id": session_id}, {"$set": values})
        return result.matched_count > 0

    async def request_stop(self, session_id: str) -> bool:
        """给进行中的会话打停止标记；会话不存在或已经结束时返回 False"""
        collection = mongodb_client.get_collection(self.collection_name)
        result = await collection.update_one(
            {"session_id": session_id, "status": "running"}, {"$set": {"stop_requested": True}})
        return result.matched_count > 0

    async def list_sessions(
        self,
        limit: int = 20,
        before: Optional[str] = None,
        status: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        会话列表，从新到旧。

        Args:
            limit: 一页多少条
            before: 上一页最后一条的游标（对外用的是 session_id）
            status: 只看某个状态（running / finished / stopped / failed）
            agent_id: 只看包含这个 agent 的会话
        """
        query: Dict[str, Any] = {}
        if status:
            query["status"] = status
        if agent_id:
            query["participants"] = agent_id
        if before:
            # 游标是一场会话的 session_id：按它的 _id 往后翻
            doc = await self.get_session(before)
            if doc is None:
                raise ValueError(f"游标不是任何一场会话：{before!r}")
            query["_id"] = {"$lt": doc["_id"]}
        collection = mongodb_client.get_collection(self.collection_name)
        cursor = collection.find(query).sort("_id", -1).limit(limit)
        return [doc async for doc in cursor]


conversation_session_repository = ConversationSessionRepository()
