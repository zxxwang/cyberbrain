
---

## 七、双 Agent 自主社交仿真（2026-11-20）

- 框架：`tests/social_sim/`（gitignore 下）。运行：`.venv/bin/python tests/social_sim/run.py 4`；整理：`python3 tests/social_sim/analyze.py`
- 隔离：Redis db9、`sim_*` Qdrant collection、Mongo `cyberbrain_sim`；每次运行先清空仿真命名空间
- 第一轮（`out_v1/`）：两人之间 0 次沟通；模拟结果写进 episodic，造成虚假记忆；念头待办链路是断的
- 已改三处（未提交）：模拟结果不写 episodic；念头漏斗加 needs_interaction、related_person=target_person；generate_thought 带人设、关系、最近对话。另外加了执行社交待办前的人格判断（复用 `willingness_to_speak`）
- 第二轮（`out/`）：记忆污染消失，社交待办链路接通（16 条），但执行时 16 条全被拒，仍是 0 次沟通
- 待用户决定：A 改社交待办的判断问法（现在问的是"会不会说出这件心事"，应该问"会不会去找这个人"）；B 补外部世界推进；C 换人物组合

## 八、第四轮：给推迟设上限（2026-11-21）

- 改动（未提交）：`TODO_DEFER_MAX=6`、`TODO_DEFER_COOLDOWN_HOURS=4`；新增 `subjectivity_service.defer_task()` 记 `defer_count` 并设 `retry_after`；念头来源的社交待办推迟满上限 → 取消（"想过联系X，一直没去找"）；对话来源推迟满上限后不再挑时间、下一次检查直接执行；`task_reminder_worker` 在 `retry_after` 之前跳过判断
- 修复：编辑时误删 `cancel_task`，被第一轮仿真抓到（`AttributeError`），已补回
- 第一组（`out_v4/`，4 天）：单条最多推迟 5 次（第三轮 75 次），推迟判断 49 次（第三轮 150 次），9 条取消；本轮 0 次投递——16 条社交待办首次判断全落在"晚点/不会"，不是上限造成
- 第二组（`out_pals_v4/`，嘉禾 × 程野 3 天）：12 条投递全部成功（10 条 agent 对话带续聊 + 2 条真人），推迟上限没有阻断正常联系；对话来源 2 条推满 6 次后按设计直接执行
- 剩余：第一组社交待办几乎必然"推迟到上限→取消"（判断输入相同、结论稳定），属人设结论；取消后 24 小时去重窗口会挡住同一件事重新生成待办
- 文档：`docs/ARCHITECTURE(.en).md` 的社交任务一节补上推迟上限与冷却
