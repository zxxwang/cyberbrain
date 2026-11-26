# CyberBrain Architecture

**English** | [中文](ARCHITECTURE.md)

This document describes CyberBrain's core architecture and design trade-offs. Parameter names appear only where they explain a mechanism; exact interface fields and default values live in the code. For the motivation see [README.en.md](../README.en.md), and for setup see [QUICKSTART.en.md](../QUICKSTART.en.md).

## Contents

1. [Design principles](#design-principles)
2. [Overall structure](#overall-structure)
3. [Where data lives](#where-data-lives)
4. [One turn of conversation](#one-turn-of-conversation)
5. [System1: instinct](#system1-instinct)
6. [Choosing a cognitive route](#choosing-a-cognitive-route)
7. [System2: social decision](#system2-social-decision)
8. [System3: expression](#system3-expression)
9. [Speaker identification](#speaker-identification)
10. [Lies and fact sources](#lies-and-fact-sources)
11. [The memory system](#the-memory-system)
12. [Memory Gate](#memory-gate)
13. [Episode consolidation](#episode-consolidation)
14. [Subjectivity: the 3F model](#subjectivity-the-3f-model)
15. [To-dos and autonomous behavior](#to-dos-and-autonomous-behavior)
16. [Proactive outreach and reflection](#proactive-outreach-and-reflection)
17. [Multi-agent conversations](#multi-agent-conversations)
18. [Background workers](#background-workers)
19. [Observability and runtime config](#observability-and-runtime-config)
20. [Known issues and limits](#known-issues-and-limits)
21. [References](#references)

---

## Design principles

CyberBrain does not simulate "an assistant that answers questions" but a person with memory, emotion, a situation of their own, and a schedule. Seven core trade-offs follow from that; the rest of the document unpacks them.

**1. The persona is written in three parts, and each system reads its own.** System1 (instinct), System2 (deliberation) and System3 (speech) read different persona fragments:

- `persona_system1`: the floor — identity, relationship boundaries, honesty. Visible on every route, every turn
- `persona_system2`: how to weigh things, advise, and flag risk when deliberating. Used only on the deliberate route
- `speaking_manner`: speech habits. Style only, no judgment

Splitting them is deliberate: the floor must be present every turn, and putting it only in System2 lets the intuitive route fail outright (when privacy, authorization and risk were written only in System2, the fast route violated them). Conversely, giving deliberate-route reasoning to System3 makes it blurt out its justifications.

**2. Most speech is intuitive; only some turns deliberate.** The intuitive route is one small-model judgment plus one speech generation; the deliberate route adds a large-model decision. Routing is not "deliberate when hard" but a handful of concrete, tunable signals: reasoning needed, intuition unsure, unusual hostility toward someone known, a recalled past the agent cannot remember. Costs and benefits are in [Choosing a cognitive route](#choosing-a-cognitive-route).

**3. Four kinds of memory, and exactly one writer each.** Working memory (what is happening), Episodic (experiences), Brief (convictions), Knowledge (expertise), plus a relationship table. Conversation goes only to working memory; consolidation distills working memory into Episodic; only reflection writes Brief; only initialization, web tasks and the admin API write Knowledge. Each memory therefore has a clear answer to "who changed it, and why trust it".

**4. Everything is temporal.** Emotion decays toward a baseline, energy is spent each turn, memories decay and reactivate, thoughts go stale. None of this is refreshed by cron jobs; it is settled at read time from elapsed time — a value nobody reads does not need to be current.

**5. Subjectivity: the agent knows its own situation.** The 3F model — Fact (situation: current work, dated events, ongoing states), Feeling (overall state: mood, stress, energy), Fabrication (thoughts: inner monologue never spoken aloud). Situation and state enter the prompts and decide how the same sentence is treated on different days; thoughts never enter a conversation, only feed to-dos.

**6. Autonomous behavior becomes a to-do first, and the persona decides whether to act.** Promises, people the agent wants to reach, things it wants to look up — all enter one to-do queue, and a worker decides at the due time whether to act now. Proactive outreach goes through the same layer: later and less is better than "delivering" the moment the words leave its mouth.

**7. Every decision leaves evidence.** Each turn, each emotion change, each to-do, each proactive message is a life event; every react turn's trace records the route and reason, all of System1's output, System2's decision, the scores of the three recalls, stage timings and token usage. When behavior looks wrong, read the trace instead of guessing.

---

## Overall structure

```
                         ┌────────────────────────────┐
  POST /brain/react ───▶ │   cyber_brain.react()      │
                         │  System1 → route → System2  │
                         │          → System3          │
                         └──────┬───────────┬─────────┘
                                │           │
          ┌─────────────────────┼───────────┼──────────────────────┐
          ▼                     ▼           ▼                      ▼
  memory recall (Qdrant)  working memory / persona /        life events (MongoDB)
  Brief / Episodic /      subjectivity / relationships
  Knowledge                      (Redis)
          ▲                     ▲
          │                     │
  ┌───────┴─────────────────────┴───────────────────────────────────┐
  │ Background workers: decay · daily PFC tidy (with reflection) ·   │
  │ thought generation · task reminders                              │
  └─────────────────────────────────────────────────────────────────┘
```

Layers: `app/controller/` (HTTP entry), `app/service/` (main flow and subsystems), `app/repository/` (memory and relationship access), `app/client/` (Doubao, Embedding, Rerank, Qdrant, Redis, MongoDB), `app/worker/` (background tasks started with the service), `app/config/` (settings, runtime parameters, prompts).

Startup order (`app/main.py`, lifespan): initialize both mem0 clients (Brief / Episodic) → initialize the Knowledge collection → connect MongoDB (warn only on failure) → start the four workers. `app/common/httpx_patch.py` flips httpx's `trust_env` default to `False` at import, so the macOS system proxy cannot intercept localhost connections.

---

## Where data lives

Three databases, each with one job:

| Store | Contents | Why here |
|---|---|---|
| **Redis** | Working memory, the three persona fragments, subjectivity context, relationships and personal profiles, capability flags, the outbox for proactive messages | Per-turn reads and writes need low latency; keys are partitioned per agent, and the `{agent_id}` hash tag keeps one agent in one slot so transactions work |
| **Qdrant** | Brief, Episodic and Knowledge collections; dense vectors plus BM25 sparse vectors | Semantic recall; Brief/Episodic go through mem0, Knowledge is read and written directly |
| **MongoDB** | Life events (`agent_life_event`) | Append-only, queried by time; if it is down the service only warns |

Conventions that matter:

- **mem0 is always written with `infer=False`**: raw text goes straight in, with no LLM extraction and no dedup or merge — the same content written twice yields two records. Consolidation and merging are the upper layer's job (see [Episode consolidation](#episode-consolidation)), so two components never edit the same passage
- mem0 does not write BM25 sparse vectors, so `memory_repository.add()` writes them afterwards with `qdrant/bm25`; on startup the `bm25` slot is checked for IDF modification
- Working memory, compressed blocks and the outbox are append-only Redis lists; compaction and the daily tidy compute first, then in one transaction `LTRIM` + `RPUSH`. If any step fails the raw text is kept
- `subject_context:{agent_id}` is a single JSON holding situation, overall state, thoughts, to-dos, the baseline and two timestamps; every write resets a 30-day TTL
- With no persona configured, a built-in default is returned so the flow never crashes

---

## One turn of conversation

Entry point `POST /brain/react`, implemented in `cyber_brain.react()`. The response carries `response`, `lies`, `silent`, `route`, `route_reason`, all of System1's output, System2's decision, the three recall sets and stage timings; the full trace goes to the `react_output` life event, which is where you look when investigating.

```
record react_input
  │
  ├─ serial prefix: identify speaker → read subjectivity context → append the sentence to working memory
  │
  ├─ compute one query embedding (shared by all three recalls)
  ├─ in parallel: Episodic recall · Brief recall · Knowledge prefetch (cosine screen + rerank)
  ├─ System1: emotion, impulse, intuitive action, several "should I deliberate" probabilities
  │
  ├─ choose a route: fast / memory / deliberate
  │    ├─ fast: no recall, straight to the intuitive plan
  │    ├─ memory: intuitive plan + recalled experiences + matched knowledge
  │    └─ deliberate: System2 decides (falls back to the intuitive plan on failure)
  │
  ├─ System3 speaks (skipped when System2 decides to stay silent)
  ├─ parse [谎言] ("lie") tags; append "my" reply to working memory
  │
  ├─ synchronous: write the react_output event (with the full trace)
  ├─ asynchronous (does not block the return): Memory Gate evaluates the sentence,
  │    decides whether it created a to-do, adjusts overall state by emotion,
  │    possibly generates a thought
  └─ return
```

Who sees what is deliberate: System1 and System2 get the full "overall state + situation" text; System3 gets only the overall state and **no Brief, Episodic, knowledge or situation** — the facts to say are already in the behavior plan, and more input only invites invention.

One temporal constraint sits across all of it (`THIS_TURN_FACT`): the reply is generated and returned first, while whatever the other person asked for is judged and executed afterwards in the background, and may not happen at all. So both the intuitive plan and System2's decision plan end with the fact "this turn I have done nothing but speak". Stating only the ordering, without prescribing wording, yields "Sure, I'll take care of it" instead of "Reminder set" (for Jarvis, claiming completion dropped from 10/16 to 2/33).

---

## System1: instinct

Implemented in `app/service/system1_tev1.py` against Volcano Ark's System One decision API (`doubao_client.decide()`). It **generates no text**; it answers a set of multiple-choice and scored questions and returns probabilities. One request asks eleven:

| Question | What comes back |
|---|---|
| `situation` | One of 7 scene types: ordinary talk, showing care, making a request, joking, questioning or criticizing, provoking, raising a shared memory |
| `emotion` | 16 discrete emotions in four groups by valence × arousal |
| `impulse` | One of 12 first impulses (explore, help, confront, freeze, draw close…) |
| `intensity` / `engagement` / `conflict` | Emotional intensity, willingness to keep talking, conflict with my values (0–4 scores mapped linearly to 0–1) |
| `requires_knowledge` | Whether expertise is needed |
| `user_intent` | One of 14 intents |
| `quick_action` | One of 13 intuitive actions (reply in passing, show care, agree readily, snap back, freeze and ask, need to think…) |
| `needs_memory` / `needs_reasoning` | Whether a specific memory is required, and whether it is worth stopping to think |

Mapping: the probability of "need to think" inside `quick_action` becomes `think_prob`, while the largest remaining option becomes the intuitive action together with its confidence. `emotion` is the most probable one; the top three are stored for observation only and never drive routing. On failure the result is neutral with `think_prob` and `needs_reasoning` forced to 1.0, so failure falls back to deliberation — one extra call beats a failed call becoming a casual answer.

**Overall state must be prose, and must sit next to the other person's words.** With state as three lines of numbers at the top of the context, System1 barely changed (Lin Shiyu showed 7/6/6 negative emotions in bad/mid/good states). As one sentence placed just before the signal, with a note on the general rule (when mood is low, stress high or tired, the same sentence stings more easily; when things are good, one is more forgiving), the same counts became 12/3/1, and engagement 0.47/0.74/0.83.

**Caring in a relationship is background, not a filter on every sentence.** When a relationship description said "she is barely holding on", "good night" was rated as anxiety (0.99). Writing that such care is only stirred when the sentence touches that matter brought anxiety on unrelated sentences from 4/15 to 0/15 while 7/9 on-topic ones still registered. The same principle decides where information goes: stable relationships in the relationship description, changing states in the situation, past events in experiences.

**Give it the last few turns**: answers like "need to", "OK", "no need" carry their meaning entirely in the previous line; from two isolated characters System1 can only guess.

---

## Choosing a cognitive route

`_choose_route()` checks in order, and the first match wins; the reason goes into `route_reason` and the trace. All thresholds are tunable at runtime.

| Order | Condition | Route |
|---|---|---|
| 1 | `needs_reasoning` ≥ 0.6 | deliberate |
| 2 | `think_prob` ≥ 0.5 | deliberate |
| 3 | Speaker is known, intuitive action is "refuse outright / snap back", yet conflict < 0.4 | deliberate |
| 4 | Confidence of the intuitive action < 0.55 | deliberate |
| 5 | The other person is talking about the past, but the best recall is not enough to remember a specific event | deliberate |
| 6 | Knowledge was used | memory |
| 7 | `needs_memory` ≥ 0.6 | memory |
| 8 | Best rerank score among the parallel Episodic recalls ≥ 0.75 | memory |
| 9 | None of the above | fast |

Each rule has its own reason:

- Rule 3: refusing a familiar person while conflict is nearly zero usually means the small model misread the sentence; let System2 double-check. Refusing a stranger, or refusing with genuinely high conflict, still executes intuitively
- Rule 4: when several intuitive actions are nearly tied, the pick is close to random and should not become an answer directly
- Rule 5: asked about a past the agent cannot recall, a person pauses. Writing "I can't remember" as a fact into the intuitive plan fails — the character model fills in details anyway; only System2 deciding "say so plainly, hedge, or ask back" makes System3 follow
- Rules 7 and 8: either is enough to bring memory along. `needs_memory` is a single binary judgment that swings between 0.47 and 0.05 on the same sentence; past events are usually triggered by what the other person said, so a highly relevant recall should be remembered, the same way knowledge is used when anything survives reranking

**Knowledge is injected with a credibility label, not a number.** Each title carries "high / medium / low", and the prompts state that low-credibility material may only be cited as "some sources say". Whether knowledge is used depends only on whether anything survives reranking. When nothing survives while the other person is asking or seeking advice, this is recorded as a knowledge gap: the intuitive plan states only the fact "nothing in my material directly addresses this", and **how to behave without knowledge is left to the persona** — say so, answer from impression, change the subject or ask back. That is metacognition, and it differs by character.

**Prompts cannot fix what the agent cannot see.** For "current conditions it cannot possibly know" — weather, prices, mailbox counts, parking spots — the fast route invents numbers (Jarvis, 17 of 18) and the deliberate route turns "I don't know" into "I'll look it up" (10 of 12); meanwhile questions whose answers really were in the situation were answered correctly 12 of 12. The root cause is not the route but the information supply: nothing in the context says "I cannot see live data", while the persona and situation imply that data is reachable and the agent really does have web search. This needs a structural fix, listed under [known issues](#known-issues-and-limits).

---

## System2: social decision

Implemented in `cyber_brain._system2()`, called only on the deliberate route, with `DOUBAO_MODEL_PRO` at temperature 0.3. Inputs: the two persona fragments, System1's instinct (as prose, no numbers), situation, Brief, Episodic, knowledge, working memory and the sentence itself.

To save tokens the output is numbered lines without field names: is this reasonable → what I'm thinking → what to do → core meaning → extra → withheld → manner → lies → fact sources. "What I'm thinking" is for the decision only and never reaches System3's plan, so it cannot explain itself.

Key points:

- **Failure falls back to intuition**: on a call or parse failure it returns `None`, the main flow uses the intuitive plan, and a reply is always possible
- **Fact boundary**: to-dos and events in the situation mean "this exists", not "this was done"; nothing that has not happened may be described as done
- **Fact sources are checkable**: `[event]=source` annotations are parsed, and a source that looks like a memory ID but is not among this turn's recalls is rewritten as "guess", with a warning
- **Silence**: silence is a decision, expressed by writing "not speaking" as the core meaning, or by a silence word appearing in both the core meaning and "what to do". It is never the default

---

## System3: expression

Implemented in `cyber_brain._system3()` with `DOUBAO_MODEL_CHARACTER` at temperature 0.5. **It is deliberately given little**: self-knowledge (`persona_system1`, annotated as "to get the identity and register right, not to be said aloud"), speech habits, who the other person is, overall state, working memory, the sentence, the instinct (as prose) and the behavior plan. Not Brief, Episodic, knowledge or situation.

Self-knowledge is included because knowing oneself is as instinctive as knowing the other person and should always be present; otherwise, on the fast route, a question like "who are you, what can you do" leaves System3 with nothing but the sentence patterns from its speech habits.

The prompt requires: follow the plan faithfully; express only what the plan allows; speak naturally; let the plan set the length; invent no people, places, numbers or experiences absent from the plan; never claim an action the plan does not mark as done; no parenthetical stage directions; use the other person's language; tag specified lies at the end of the sentence with `[谎言]`.

Post-processing: when the incoming signal is under 10% Chinese characters, append "reply in the other person's language"; `_only_spoken()` strips stage directions that stand alone as a sentence (1–30 characters in brackets) and quotes wrapping the whole line, and **returns an empty string when the output is nothing but stage directions**. That, together with System2 choosing silence, is one of the two sources of the "(stays silent)" display. A failed call likewise returns an empty string.

---

## Speaker identification

`_format_speaker_info()` turns a speaker into a description shared by System1/2/3: a relationship record yields its description ("direct manager, distant, rather strict"); a speaker seen in working memory is "someone briefly met"; otherwise, or with no speaker given, "a total stranger".

Matching is **exact name matching**, with no alias merging. The name written into the relationship table at initialization is the only name that identifies that person: to the system, "Tony Stark" and "Stark" are two different people. During the daily tidy, anyone who appeared the day before but is not in the table is recorded as "a stranger met once on {date}".

Relationships do not record whether someone is a human or an agent. Proactive outreach decides by name: a name that is the agent_id of an agent in the system is an agent; anything else is treated as a human. So when two agents know each other, each one's relationship table should use the other's agent_id as the person's name.

---

## Lies and fact sources

Lying is a deliberate social act, and the chain is built end to end: System2 writes the intended lie in field 8 → System3 tags the corresponding spoken sentence with `[谎言]` → `parse_lies()` splits the reply into sentences, extracts the tagged ones as `lies`, and strips the tags (when System3 forgets to tag, System2's intended lie is used as fallback) → the tags are saved with the working-memory record and re-applied whenever it is rendered.

Later turns of System2, compaction and the daily tidy therefore all know which sentences "I" invented. A lie has to be remembered by its teller before it can be maintained.

---

## The memory system

The four kinds differ not in storage but in **how they are written and how they are forgotten**:

| Memory | What it is | Written by | Forgotten? |
|---|---|---|---|
| Working memory | The ongoing conversation, raw text plus compressed blocks | react (append-only on the hot path) | Compacted into summaries, pruned after the daily tidy |
| Episodic | One consolidated experience | Consolidation, task results, proactive conversation summaries, admin API | Yes, by decay weight |
| Brief | My convictions and facts about myself | **Only** initialization and reflection | No |
| Knowledge | Expertise | Initialization, append API, web tasks | No |

### Brief (convictions)

Hybrid recall straight against Qdrant, bypassing mem0: dense and BM25 searches take a batch each → RRF fusion → rerank filter → recency conflict ordering → top 10.

Conflict ordering handles "lives in Shanghai" and "moved to Hangzhou" being recalled together: when rerank scores differ by ≤ 0.05 and the two memory vectors have cosine ≥ 0.85, they are treated as old and new versions of one fact, and the newer `updated_at` ranks first. Brief feeds System1 and System2 only.

### Episodic (experiences)

mem0 dense recall (optionally after query rewriting, off by default), deduplicated by id → skip rerank when the best score is high enough → otherwise rerank and filter → order by `created_at` → top 5. **Episodic uses no BM25**: experiences are narratives, where keywords do worse than meaning.

Ranking ignores decay weight; weight only decides when an item is deleted. Reactivation (`reactivate_related()`) runs in Memory Gate on every sentence, whether or not it is worth remembering: similar old experiences go back to weight 1.0 and their `updated_at` is refreshed — both decay and reflection depend on it to know "this came up again recently".

### Knowledge (expertise)

Read and written directly in Qdrant. Retrieval is two steps: dense recall (cosine ≥ 0.5), then rerank to judge whether the item actually answers the question. Cosine alone cannot separate "on topic" from "answers it": within one theme, questions with no answer in the library still recall items above 0.55; measured, answered items scored at least 0.529 on rerank while unanswered ones peaked at 0.484.

### Relationships

A Redis hash with exact name matching, used for speaker identification, routing proactive outreach, and each person's self-stated profile (17 controlled slots: address, occupation, allergies, important dates…).

Profiles record only the **current and long-term**: facts dropped in passing while telling a past story, or temporary states, are not extracted; values pass slot validation and spelling normalization; statements from people not in the relationship table are ignored; single-value slots replace the old value and push it into `history`, so the agent can answer "he used to live in Beijing". When read, they are presented separately from "my convictions".

### Working memory (PFC)

Two Redis lists, raw text and compressed blocks, both append-only. Raw records carry `id` (so Memory Gate can tag them) and `ts` (so consolidation can split events and date them), but neither is rendered, so they cost no tokens.

- **The hot path calls no LLM**: the other person's line is written first, then "my" reply once generated (or "（没有接话）" when silent)
- **Rolling compaction**: above 100 entries, the oldest 50 are taken in the background — **consolidated into experiences first, then summarized** (once summarized, the detail is gone)
- **Reading**: compressed blocks first, then raw text, rendered as `[speaker] content`; summaries appear as `[摘要]` and daily summaries as `[昨日日程]`

Working memory feeds System2 and System3, and is also used for speaker identification.

---

## Memory Gate

Runs in the background after each reply, without blocking the return, and **only evaluates what the other person said**. It writes **neither Episodic nor Brief** — experiences are extracted by consolidation from working memory (which can see the context and what "I" said), and convictions are written only by reflection. It does only the four things that must happen immediately:

1. **Reactivation**: similar old experiences are reset to full weight, as above
2. **Tagging**: importance, memory type, and System1's emotion and intensity are written onto that working-memory record as the "first impression" for consolidation
3. **Personal profile**: extracted into controlled slots in the relationship table
4. **Situation and state**: updated only when importance ≥ 3 ("the proposal is due tomorrow" must raise stress at once)

The evaluation is one System One request asking three things: importance (0–4), memory type (EPISODIC / SEMANTIC), and whether the other person stated something stable about themselves. Failure is treated as importance 2, SEMANTIC.

**Conversation never writes Brief directly.** Brief is "my judgment about myself"; a conversation is "what the other person said". An important sentence first becomes an experience, and only reflection can turn it into self-knowledge. Forging it directly into a conviction means deciding on the agent's behalf how it should be affected — and Brief never decays, never reactivates and has no delete endpoint. This is one of the boundaries that must not be broken.

**Situation updates** run as read → judge → generate → write back, with two model calls in between, so they are serialized per agent; otherwise two important sentences in a row overwrite each other. The prompt carries today's date (so relative times can be converted), the speaker and the preceding lines (elliptical replies need context), and the boundaries: actions I have yet to take are to-dos, finished events are experiences, and neither belongs in the situation; a rescheduled event rewrites its entry, and anything settled is deleted rather than marked done.

---

## Episode consolidation

Implemented in `app/service/episode_consolidation_service.py`, mirroring how experiences are consolidated during sleep.

Unlike per-sentence real-time judgment, consolidation sees the context (a lone "with me." means nothing; joined to the previous line it is "who keeps the child after the divorce"), and it sees what "I" said and which sentence was a lie. Both entry points work on raw text about to disappear from working memory: before rolling compaction, and during the daily tidy.

Extraction is one LLM call that splits by event and outputs `{content, speakers, importance, emotion, emotion_charge, has_commitment, has_lie}`; small talk and content-free Q&A are skipped; experiences are written in the first person and **contain only what the raw text contains**, with names, places, numbers and times kept verbatim.

Merging takes two layers: an embedding screen (up to 3 candidates with cosine ≥ 0.65), then an LLM judgment of whether it is the same event. A threshold alone cannot do it — the same event reworded scores about 0.72–0.81, while "Zhang San's divorce / Li Si's divorce" also scores 0.73. The same event with new progress is rewritten in place, refreshing `updated_at` and restoring the weight; with nothing new, it is only reactivated.

---

## Subjectivity: the 3F model

Implemented in `subjectivity_service`; everything lives in one `subject_context:{agent_id}` JSON.

### Fact: situation

Current work, dated events, ongoing states and current focus. Written by initialization and Memory Gate; **task execution never writes the situation** — an ordinary task's "result" is a sentence the model makes up, and in the past fabricated lines like "had a deep talk with so-and-so" were appended as ongoing states.

Rendering goes through `render_situation()` so System1, System2 and the intuitive plan all see the same text. Expired, undated and malformed events are hidden; time-sensitive events are sorted by deadline, take the first three and are labelled "today / tomorrow / in N days" (a bare date leaves the model unable to tell past from future); at most three per category.

**The whole thing is given, not a relevance-filtered subset.** The situation is by nature the few things on the agent's mind, no more than three per category. On the fast/memory routes there is no System2, and without the situation System3 can only invent answers to "when does the certificate expire" or "which book is the reading group on". Measured: 2/12 correct without the situation, 12/12 with all of it, and idle chat never got the situation shoehorned in. A relevance-filtered variant (cosine screen plus rerank) did worse — 9/12 — and was removed.

### Feeling: overall state

`mood` (−1 to 1), `stress` and `energy` (0 to 1), three independent continuous values, with their scale stated in the prompt.

**Baseline plus settlement at read time**: each person has a baseline; on read, regression is settled from `state_updated_at` to now, with no cron job — a value nobody reads need not be current. Mood and stress return about 63% of the way to baseline in six hours and barely move in minutes, so an ongoing conversation is not flattened; energy recovers toward baseline in four hours, more slowly under more stress.

**Diminishing increments**: an increment is multiplied by the fraction of range left to the boundary, so pushing toward an edge gets harder while pulling back is nearly unaffected; repeated same-direction stimuli saturate instead of pinning to the edge within a few turns.

**After each turn, state is adjusted by emotion** (all 16 emotions carry mood/stress coefficients) and energy is spent (0.02 × (1 + arousal × intensity)). Only nine emotions used to be handled, so trust, sadness and boredom changed nothing: Jarvis, mostly judged "trust", never changed state, while Lin Shiyu, mostly "anxious", accumulated to mood −1 and stress 1 and stayed pinned. Energy is no longer derived from stress, because that cannot express "tired but not stressed".

### Fabrication: thoughts

An inner monologue of at most 20 characters, plus a person to reach, an urgency and a related event. **Thoughts never enter any react prompt** — they are not lines, they are seeds of behavior.

The input includes the current time, `persona_system1`, the situation, overall state, the last ~800 characters of working memory, and the people known with their relationship descriptions; with an empty situation, nothing is generated. With only the situation and state, 86 of 88 thoughts in a simulation were variations on one thing; with working memory added, a character can see what it just said — and that it has already sent the same line eleven times.

Two sources: asynchronous generation after a turn (when emotional intensity is high enough or engagement is high; the last three are kept), and the periodic Thought Generator (not saved; sent straight to the to-do funnel).

---

## To-dos and autonomous behavior

### Capability is a switch, not a personality trait

Web search is a very concrete mechanism: seconds later a sourced digest is delivered, written into knowledge, and the requester is notified. That suits a knowledge-base assistant, not a human-like character — a friend who says "I'll look it up for you later" and hands over a structured list half a minute later no longer sounds like a person.

So whether the agent can go online is an **agent-level capability flag** (off by default), written into neither the persona nor the prompts: it is whether the tool objectively exists. Without it the funnel is not asked the web question, and "I'll look it up for you later" remains an ordinary to-do.

### How to-dos are created

**From conversation** (in the background after each turn): one System One request judges four things — whether a real promise was made, whether the agent will later need to contact the other person specifically, whether the web is needed (only if capable), and whether to start now. When the yes probability of `has_commitment` is ≥ 0.85, a lite model distills a task description of at most 30 characters and works out the deadline from any time mentioned.

Judging "was there a promise" is where this funnel most often errs, and the standard is **meant seriously, doable, and to be done later**: banter, jokes, exaggerated bets ("sure, I'll stack you eighty layers of omelette"), actions being done on the spot ("I'll get it out right now"), merely confirming a plan already agreed, and noncommittal "some other day / when I'm free" all do not count. They used to become to-dos, and the agent would later proactively message the other person to "deliver" on them.

Whether the agent must contact the other person uses a dialogue-specific question (send a message, report a result, remind, bring something over) rather than the thoughts' "does it need another person to take part": agreeing to see the ginkgo trees together also needs the other person, so it was judged as needing contact and turned into a proactive "I'm here" at execution time.

**Immediate execution is enabled only for web tasks**: an ordinary task's "execution" is a made-up completion sentence, and executing it on the spot would put undone things into the very next turn; and a social task created in conversation targets the person already talking, so "reaching out" immediately means nothing.

**From thoughts**: one System One request decides whether a thought becomes a concrete task; a yes probability ≥ 0.8 creates it at once, 0.6–0.8 asks for confirmation. Thoughts are never spoken on the spot — wanting to reach someone always becomes a to-do first, goes through dedup, and lets the persona decide at the due time. Previously a thought was also judged for speaking immediately, without looking at the dedup result, and in one simulation the same appointment was spoken five times in a day.

**Dedup**: compare the text first, then screen by embedding (up to 3 candidates with cosine ≥ 0.6), then let System One decide whether it is the same task. A threshold alone cannot: the same task reworded often scores around 0.65, while "remind me to take my medicine tomorrow morning" and "remind me about the meeting tomorrow morning" score 0.78.

### How to-dos execute

Timing depends on the deadline and priority, using a hash of the task ID instead of randomness so the same task always gets the same verdict.

Execution falls into three kinds, **web first** (decision models often mark "look this up and add it to the knowledge base" as also needing contact, though its substance is acquiring information):

- **Web tasks**: rewrite the to-do into two queries — one asking directly, one asking for risks, limits, counter-evidence or disputes — and search them in parallel, deduplicating by link. With a single search, whichever side the results lean toward is the side the knowledge will lean toward. An LLM then classifies each source type (academic / official or expert consensus / news / merchant marketing) and writes 1–3 knowledge entries stating provenance and limits, with credibility set from the most reliable source; an experience is also written ("looked up X for Y"). If nothing reliable turns up, that is recorded honestly, never invented
- **Ordinary tasks**: an LLM simulates a completion sentence in the first person, and **only a life event is written**. Nothing goes to Episodic, Knowledge or the situation — the simulation is a made-up "done", not something that happened. It used to be written into Episodic, and a four-day simulation accumulated ten interactions that never happened, later recalled and told as past events
- **Social tasks**: cancelled when the person is not in the relationship table (no reaching out to strangers). Ones from thoughts promised nothing to anyone, so before executing the persona decides whether to go now, later or never; deferrals have a cooldown and a cap (6 by default, about a day), after which the task is cancelled as "thought about it, never went" — the input is identical and the judgment highly consistent, so without a cap it defers forever (one task hung for over three days with 75 deferrals in a simulation). Ones from conversation are promises, which may be postponed, but once the cap is reached the next check executes directly

---

## Proactive outreach and reflection

### Proactive outreach

Two sources: notifying someone that a web task is done, and a social to-do speaking up when due.

Delivery is decided by the other person's name, with nothing configured in the relationship: if the name is the agent_id of an existing agent (one with a persona or subjectivity context, see `agent_directory`), its `react()` is called directly with "my" agent_id as the speaker, and its reply is written back into "my" working memory; otherwise the person is treated as a human and the message goes to the outbox, deleted once the frontend fetches it. **The outbox keeps messages for only 5 minutes** (the key has a TTL, and messages are also filtered by their own timestamps on fetch), so opening the chat after a long absence does not flood it with stale messages. People not in the relationship table are never contacted.

Proactive speech to an agent is **a single round**: the `proactive_talk` event is recorded first, then the other side's `react()` is called, so life events in insertion order are the conversation order. The other side's reply is written into "my" working memory marked as awaiting my answer; if the driver later has "me" `react` to that reply, `react` claims that record instead of writing it a second time.

**Viewing a conversation between two agents**: `GET /brain/conversation?agent_a=&agent_b=&after=` rebuilds what the two said from life events — each line is taken only from the speaker's side (`react_output` replying to the other, `proactive_talk` addressed to the other), never from the listener's `react_input`, ordered by `_id`. The frontend just polls with the returned `cursor`: both the turns the driver runs and the lines spoken proactively when a to-do comes due show up there, with no need to intercept `deliver`.

The words are generated by System3 as usual and also written into "my" working memory, tagged "（主动找某人说）" — so later conversations know it was said.

**The "state I am in" when speaking up is assembled from motives, without an extra model call.** Nobody has said anything, so System1 has nothing to react to; a fixed "calm, intensity 0, no impulse" both contradicted the overall state and threw away the emotion of speaking. Now: a reach-out from a thought takes the thought's urgency for intensity, derives the impulse from the "now or later" judgment, and records prior deferrals; a promised task reads "something I promised, time to say it"; a task-completion notice has no motive and says only "no particular emotion", not "calm".

### Multi-agent conversations

Several agents can talk among themselves (`POST /brain/conversation/start`). The initiator speaks first, then a background driver takes over: everyone who receives a line `react()`s to it once, and what they say goes on to the next batch according to the mode, until nobody picks it up (everyone stays silent), the turn limit is reached, or the session is stopped. The endpoint returns immediately; the conversation is polled with a cursor.

The mode decides who receives a line: `group` (like a group chat) delivers anything said to every other participant; `free` (free socializing) delivers a line only to whom it was addressed, and a reply goes back only to the person who just spoke to the speaker.

**Sessions are stored in MongoDB, not Redis** (the `conversation_session` collection): one document per session holding the participants, the opening poke text, the status (running / finished / stopped / failed), start and end times, and turn counts. The frontend can list every session at any time with `GET /brain/conversation/sessions` (newest first, paged with `before`, filterable by status or participant), regardless of whether a session has ended or the service has restarted.

**Conversation content is not stored separately.** Every line already is a life event (`react_output` / `proactive_talk`); queries use the session's `started_at` as the anchor and take what the participants said after it (`GET /brain/conversation/{session_id}/lines`, paged forwards from the earliest with `after`). There is no sandbox here and every agent exists exactly once, so a single point in time is enough to separate "before and after this session" without tagging events with a session id. Lines a participant speaks proactively to the others when a to-do comes due also fall in that window and show up alongside.

The driver tasks still live in-process: after a restart, a session still recorded as running with no task behind it is marked interrupted. An agent can be in only one running conversation at a time — `react` writes working memory per agent serially, and two sessions driving the same agent would scramble both conversations.

### Reflection: experiences → convictions

Implemented in `app/worker/reflection_worker.py`, mirroring the replay and consolidation of memory in sleep. It is **the only writer of Brief besides initialization**.

It has no schedule of its own and runs after the daily working-memory tidy — reflection must see the experiences consolidated and reactivated today; runs are at least 20 hours apart.

Candidates are experiences that were re-raised, updated within 24 hours and important enough. One LLM call judges them against seven criteria: attribution (someone else's words are not a conviction), stability (a one-off is not a conviction), independence, testability, non-duplication, staying in scope (personal facts belong to the profile) and non-self-harm (not adopting someone's criticism of oneself as one's own judgment).

**Writes are bounded steps**: at most two per agent per run, skipped below a confidence threshold; `add` checks for duplicates first so no near-identical "one qualifier longer" entry appears; `revise` and `merge` never delete, they write `superseded_by` so recall ignores the old entry while history is kept — rollback-able and explainable.

---

## Background workers

Four workers start with the service and stop with it:

| Worker | When | What |
|---|---|---|
| Decay | 24 hours after the last run | Episodic weight × 0.96, deleted below 0.2. About 40 days by default; reactivation restores 1.0. Brief and Knowledge do not decay |
| PFC | Daily at 4 am | Consolidate experiences → replace the compressed queue with the day's summary → record newly seen speakers → review the situation → trigger reflection |
| Thought Generator | One hour after start, then hourly | Generate thoughts for agents with a subjectivity context, feeding the to-do funnel |
| Task Reminder | Once at startup, then hourly | Check to-dos by deadline and priority and execute them |

Schedules are kept in Redis, so a restart neither decays twice nor starves a job.

**The situation review in the daily tidy** deserves its own note. In-conversation updates see one sentence at a time, and over time leave behind finished states, duplicates, to-dos and past events. The review first deletes expired events in code, then hands the situation (numbered), the to-dos, the day's summary and the day's raw text to an LLM, which judges **each entry in two steps**: what this entry *is* (situation / to-do / finished event), and then, only for situations, whether to keep, delete or rewrite it. The split exists because when both questions sit on one level the model keeps to-dos and past events, reasoning "it wasn't mentioned today"; "no evidence means keep" and "not a situation means delete" interfere with each other. After the split, five rounds all behaved as intended. Without evidence that something has ended, it is kept: not being mentioned for a long time does not mean it is over.

If consolidation or summarization fails, nothing is cleaned up and the data waits for the next run.

---

## Observability and runtime config

**Life events** (MongoDB; skipped when unavailable) record everything the agent undergoes: sentences heard, sentences spoken (with the full trace), thoughts, to-do creation and completion, situation updates, emotion changes, task executions and proactive messages. The trace inside `react_output` contains the speaker description, lies, route and reason, all of System1's output, System2's decision, the recalled ids/scores/texts of all three recalls, the overall state before the turn, working-memory length, stage timings, and token usage of every LLM call in the turn (collected with `contextvars`). When behavior looks wrong, read the trace first.

**The external API** is just three groups: `/brain/react` (conversation), `/brain/fetch_talk` (fetch and delete proactive messages), and `/admin/*` (initialize and update agents, append memories, clear working memory, read the timeline, read and change runtime parameters).

Initialization and update carry meaning. Initialization writes persona, all memories, relationships, situation, state, thoughts and to-dos in one go, guarded by a Redis lock, and is refused when the agent already has any data. Update is overwrite-style and touches only the fields sent; relationships are cleared and rewritten (people still in the list keep the profile accumulated from conversation), and non-pending entries in `pending_tasks` are ignored.

**Runtime parameters** are a whitelist of about 36 items (retrieval thresholds, decay, working memory, routing, knowledge recall, System2/3 temperature and tokens, dedup, route fallbacks). A change is validated as a whole (whitelist, types, ranges, mutual constraints): if any item is invalid, nothing changes. When valid, the new values are **written back to `.env` first (atomic replace, comments preserved), then into memory**. Code reads `settings.X` at call time, so the change takes effect on next use. Precedence: environment variables > `.env` > defaults.

Model assignments: System1, Memory Gate, the to-do funnels and the small judgments use the System One decision API (lite model); System2 uses pro; System3 uses the character model; consolidation, summaries, query rewriting and task simulation use lite; Embedding and Rerank are separate external APIs.

---

## Known issues and limits

**Memory and retrieval**

- Episodic conflict ordering does not actually work: it depends on memory vectors, but mem0 results carry none, so similarity is always 0 and results are ordered by rerank score only
- Memory Gate looks only at the other person's words: what "I" said (promises, lies) stays in working memory and never reaches long-term memory
- The Knowledge recall count (5) is hard-coded, not configurable
- The Knowledge rerank threshold was calibrated on a 17-item, single-theme library with thin margins on both sides; it must be re-validated when the library grows or its themes change
- Dated knowledge has no expiry: weather and price entries in knowledge and experiences carry dates but may be recalled as current values

**Cognition and behavior**

- Thoughts never join a conversation: they enter no prompt, only feed to-dos, and the periodically generated ones are not even saved
- The overall-state range is inconsistent: initialization and update require `mood` in [0, 1], while in-conversation adjustment allows [−1, 1]
- **Live-information gap**: "current conditions the agent cannot know" — weather, prices, mailbox counts — are missed on both routes (fast invents numbers, deliberate says "I'll look it up / already looked it up"). The root cause is that no runtime fact says "I cannot see live data"; see [Choosing a cognitive route](#choosing-a-cognitive-route)
- **Promise-to-query has no closure**: the reply returns first, the query is judged later in the background and may not run; when it does, it usually finds only method-level material. Yet the reply still says "I'll share the results shortly"
- **Exact name matching**: the relationship table matches names verbatim, so aliases and changes of address ("Stark" vs "Tony Stark") are treated as different people
- Silence has two sources (System2 deciding it, System3 emitting only stage directions) and both surface as the same placeholder in the UI, making them hard to tell apart after the fact; the trace is needed

**Operations**

- `/admin` has no authentication

---

## References

- Kahneman (2011). *Thinking, Fast and Slow* — dual-process theory
- Ebbinghaus (1885). *Über das Gedächtnis* — the forgetting curve
- Baddeley & Hitch (1974). Working Memory Model
- Scoville & Milner (1957). Patient H.M. — hippocampus and episodic memory
- Plutchik (1980). Emotion Wheel — discrete emotions
- Russell (1980). Circumplex Model of Affect — emotions grouped by valence × arousal
- Cannon (1915). Fight-or-Flight Response — stress reactions and defensive impulses
- Raichle et al. (2001). Default Mode Network — spontaneous thought
