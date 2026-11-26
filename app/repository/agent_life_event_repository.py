"""
Agent Life Event Repository: Agent 生命事件数据访问层

职责：
- 封装 agent_life_event 集合的所有数据库操作
- 提供 CRUD 接口
- 管理索引创建
"""
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from bson import ObjectId

from app.client.mongodb_client import mongodb_client
from app.config.settings import settings

logger = logging.getLogger(__name__)


class AgentLifeEventRepository:
    """Agent 生命事件仓储"""

    def __init__(self):
        self.collection_name = settings.MONGODB_COLLECTION_LIFE_EVENT
        self._indexes_created = False

    async def ensure_indexes(self):
        """确保索引已创建（幂等操作）"""
        if self._indexes_created:
            return

        try:
            collection = mongodb_client.get_collection(self.collection_name)

            # 复合索引：agent_id + timestamp（倒序）
            await collection.create_index([
                ("agent_id", 1),
                ("timestamp", -1)
            ], name="agent_time_idx")

            # 单字段索引：event_type
            await collection.create_index("event_type", name="type_idx")

            # 单字段索引：timestamp（倒序）
            await collection.create_index([("timestamp", -1)], name="time_idx")

            self._indexes_created = True
            logger.info(f"Indexes created for collection: {self.collection_name}")

        except Exception as e:
            logger.error(f"Failed to create indexes: {e}", exc_info=True)

    async def insert_event(
        self,
        agent_id: str,
        event_type: str,
        data: Dict[str, Any],
        metadata: Optional[Dict[str, Any]] = None,
        rt: Optional[float] = None,
        trace: Optional[Dict[str, Any]] = None
    ) -> Optional[str]:
        """
        插入事件

        Args:
            agent_id: Agent ID
            event_type: 事件类型
            data: 事件数据
            metadata: 元数据
            rt: 产生这条事件的耗时（毫秒），react_output / thought / todo 写这个顶层字段
            trace: 中间过程的结构化记录，目前只有 react_output 写（System1/路由/System2/召回/耗时/token）

        Returns:
            插入的文档 ID，失败返回 None
        """
        if not mongodb_client.is_connected:
            logger.warning("MongoDB not connected, skip event recording")
            return None

        try:
            collection = mongodb_client.get_collection(self.collection_name)

            event = {
                "agent_id": agent_id,
                "event_type": event_type,
                "timestamp": datetime.utcnow(),
                "data": data,
                "metadata": metadata or {}
            }
            if rt is not None:
                event["rt"] = round(rt, 1)
            if trace is not None:
                event["trace"] = trace

            result = await collection.insert_one(event)
            return str(result.inserted_id)

        except Exception as e:
            logger.error(f"Failed to insert event: {e}", exc_info=True)
            return None

    async def find_events(
        self,
        agent_id: str,
        event_types: Optional[List[str]] = None,
        limit: int = 100,
        skip: int = 0,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None
    ) -> List[Dict[str, Any]]:
        """
        查询事件

        Args:
            agent_id: Agent ID
            event_types: 事件类型过滤
            limit: 返回数量限制
            skip: 跳过数量
            start_time: 开始时间
            end_time: 结束时间

        Returns:
            事件列表（按时间倒序）
        """
        if not mongodb_client.is_connected:
            logger.warning("MongoDB not connected")
            return []

        try:
            collection = mongodb_client.get_collection(self.collection_name)

            # 构建查询条件
            query = {"agent_id": agent_id}

            if event_types:
                query["event_type"] = {"$in": event_types}

            if start_time or end_time:
                query["timestamp"] = {}
                if start_time:
                    query["timestamp"]["$gte"] = start_time
                if end_time:
                    query["timestamp"]["$lte"] = end_time

            # 查询
            cursor = collection.find(query).sort(
                "timestamp", -1
            ).skip(skip).limit(limit)

            events = await cursor.to_list(length=limit)

            # 转换 ObjectId 为字符串
            for event in events:
                event["_id"] = str(event["_id"])

            return events

        except Exception as e:
            logger.error(f"Failed to find events: {e}", exc_info=True)
            return []

    async def count_events(
        self,
        agent_id: str,
        event_types: Optional[List[str]] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None
    ) -> int:
        """
        统计事件数量

        Args:
            agent_id: Agent ID
            event_types: 事件类型过滤
            start_time: 开始时间
            end_time: 结束时间

        Returns:
            事件数量
        """
        if not mongodb_client.is_connected:
            return 0

        try:
            collection = mongodb_client.get_collection(self.collection_name)

            query = {"agent_id": agent_id}

            if event_types:
                query["event_type"] = {"$in": event_types}

            if start_time or end_time:
                query["timestamp"] = {}
                if start_time:
                    query["timestamp"]["$gte"] = start_time
                if end_time:
                    query["timestamp"]["$lte"] = end_time

            count = await collection.count_documents(query)
            return count

        except Exception as e:
            logger.error(f"Failed to count events: {e}", exc_info=True)
            return 0

    async def find_conversation(
        self,
        agent_a: str,
        agent_b: str,
        after: Optional[str] = None,
        limit: int = 50,
        b_name_in_a: Optional[str] = None,
        a_name_in_b: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        两个 agent 之间说过的话，按说出的先后排列。

        一句话只取说话人那一份记录：
        - react_output：回应对方（data.speaker 是对方）
        - proactive_talk：主动对对方开口（data.to 是对方）
        听话人那边的 react_input 是同一句话的另一份，不取，否则主动开口的话会出现两遍。
        生命事件的 _id 按写入顺序递增，deliver 先记主动开口再调用对方，所以按 _id 排序就是对话顺序。

        Args:
            after: 增量游标（上次返回的最后一条的 id），只返回这之后的；不传时返回最近的 limit 条
            b_name_in_a / a_name_in_b: 双方互相怎么称呼，默认就是对方的 agent_id
        Returns:
            事件原文（不含 trace），按 _id 正序；MongoDB 未连接或出错时返回空列表
        """
        if not mongodb_client.is_connected:
            logger.warning("MongoDB not connected")
            return []
        b_name_in_a = b_name_in_a or agent_b
        a_name_in_b = a_name_in_b or agent_a
        query: Dict[str, Any] = {"$or": [
            {"agent_id": agent_a, "event_type": "react_output", "data.speaker": b_name_in_a},
            {"agent_id": agent_b, "event_type": "react_output", "data.speaker": a_name_in_b},
            {"agent_id": agent_a, "event_type": "proactive_talk", "data.to": b_name_in_a},
            {"agent_id": agent_b, "event_type": "proactive_talk", "data.to": a_name_in_b},
        ]}
        if after:
            query["_id"] = {"$gt": ObjectId(after)}
        try:
            collection = mongodb_client.get_collection(self.collection_name)
            projection = {"trace": 0}
            if after:
                events = await collection.find(query, projection).sort("_id", 1).limit(limit).to_list(length=limit)
            else:
                # 首次打开：取最近的 limit 条，再按先后排
                events = await collection.find(query, projection).sort("_id", -1).limit(limit).to_list(length=limit)
                events.reverse()
            return events
        except Exception as e:
            logger.error(f"Failed to find conversation {agent_a} <-> {agent_b}: {e}", exc_info=True)
            return []

    async def find_group_conversation(
        self,
        participants: List[str],
        after: Optional[str] = None,
        limit: int = 50,
        since: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """
        一组 agent 之间说过的话（多人对话），按说出的先后排列。规则同 find_conversation：
        只取说话人那一份——回应其他参与者的 react_output、对其他参与者主动开口的 proactive_talk（to 可以是列表）。

        Args:
            after: 增量游标；不传时从 since 往后取最早的 limit 条
            limit: 最多取多少条
            since: 会话的开始时间（UTC datetime）：只取这之后说的话，会话开始前的旧对话不会混进来
        Returns:
            事件原文（不含 trace），按 _id 正序；MongoDB 未连接或出错时返回空列表
        """
        if not mongodb_client.is_connected:
            logger.warning("MongoDB not connected")
            return []
        query: Dict[str, Any] = {"$or": [
            {"agent_id": p, "event_type": "react_output", "data.speaker": {"$in": [q for q in participants if q != p]}}
            for p in participants
        ] + [
            {"agent_id": p, "event_type": "proactive_talk", "data.to": {"$in": [q for q in participants if q != p]}}
            for p in participants
        ]}
        if after:
            query["_id"] = {"$gt": ObjectId(after)}
        elif since:
            query["timestamp"] = {"$gte": since}
        try:
            collection = mongodb_client.get_collection(self.collection_name)
            projection = {"trace": 0}
            if after:
                return await collection.find(query, projection).sort("_id", 1).limit(limit).to_list(length=limit)
            # 从会话开始往后取：翻页交给 after，不能像两个人那样"取最近的 limit 条"，否则会话长了第一页就漏
            return await collection.find(query, projection).sort("_id", 1).limit(limit).to_list(length=limit)
        except Exception as e:
            logger.error(f"Failed to find group conversation {participants}: {e}", exc_info=True)
            return []

    async def get_all_agent_ids(self) -> List[str]:
        """获取所有有事件记录的 Agent ID 列表"""
        if not mongodb_client.is_connected:
            return []

        try:
            collection = mongodb_client.get_collection(self.collection_name)
            agent_ids = await collection.distinct("agent_id")
            return agent_ids
        except Exception as e:
            logger.error(f"Failed to get agent IDs: {e}", exc_info=True)
            return []


# 全局单例
agent_life_event_repository = AgentLifeEventRepository()
