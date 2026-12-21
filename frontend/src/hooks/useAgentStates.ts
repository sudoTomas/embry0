import { useMemo } from "react";
import type { LogEvent, PauseBudget, PipelineGraph } from "@/lib/types";
import { eventNode } from "@/lib/wire";
import { isSuccessfulTerminal, isTerminalStatus } from "@/lib/jobStatus";
import { deriveNodeStates, nodeCompletedFailed, physicalOf } from "@/lib/pipeline-live";

export type AgentStatus = "pending" | "running" | "completed" | "failed";

export interface ToolCallEntry {
  tool_name: string;
  tool_id: string;
  input: string;
  result?: string;
  is_error?: boolean;
  timestamp?: string;
  /** Calls a subagent made on behalf of this one (their `parent_tool_use_id` is this `tool_id`). */
  children: ToolCallEntry[];
  /** Set by `subagent_start`/`subagent_end`, whose `tool_id` is this (Task) call's id. */
  subagent?: { name: string; is_error?: boolean };
}

/** Built from the contract's `interrupt.reason` and `summary.*`: the fields the paused banner reads. */
export interface InterruptData {
  reason?: string;
  retry_count?: number;
  latest_review?: string;
  budget?: PauseBudget;
  options?: string[];
}

/** One agent run (`run_id`); a retried node is a second state, not a replacement. */
export interface AgentState {
  runId: string;
  node: string;
  agent: string;
  attempt: number;
  status: AgentStatus;
  events: LogEvent[];
  toolCalls: ToolCallEntry[];
  thinkingBlocks: string[];
  textBlocks: string[];
  costUsd: number;
  durationMs: number;
  startedAt?: string;
  turnCount: number;
  toolCallCount: number;
  summary: string;
  retryLabel?: string;
  model?: string;
  errorCode?: string;
}

function makeAgentState(runId: string, node: string, agent: string, attempt: number, status: AgentStatus): AgentState {
  return {
    runId,
    node,
    agent,
    attempt,
    status,
    events: [],
    toolCalls: [],
    thinkingBlocks: [],
    textBlocks: [],
    costUsd: 0,
    durationMs: 0,
    turnCount: 0,
    toolCallCount: 0,
    summary: "",
    retryLabel: attempt > 1 ? `attempt ${attempt}` : undefined,
  };
}

function findCall(calls: ToolCallEntry[], toolId: string): ToolCallEntry | undefined {
  for (const c of calls) {
    if (c.tool_id === toolId) return c;
    const nested = findCall(c.children, toolId);
    if (nested) return nested;
  }
  return undefined;
}

export function useAgentStates(
  events: LogEvent[],
  jobStatus?: string,
  graph?: PipelineGraph | null,
): { agents: AgentState[]; interruptData: InterruptData | null; prUrl: string | null; pausedForInput: boolean } {
  return useMemo(() => {
    const runs = new Map<string, AgentState>();
    const latestRunByNode = new Map<string, string>();
    // The graph's physical nodes. A run under a name the graph does not know,
    // started while a graph node is the last one started, is nested inside
    // that node and is that node's work (#90, #104).
    const knownPhysicals = graph ? new Set(graph.nodes.map(physicalOf)) : null;
    // Nested runs per nesting node. A node nesting exactly one run hands its
    // run-less rows (node_completed) to it; one nesting several leaves each
    // run its own outcome and keeps a card of its own for the node's verdict.
    const nestedRunsByNode = new Map<string, string[]>();
    const attemptByNode = new Map<string, number>();
    let lastStartedNode = "";
    let lastStartedIndex = 0;
    let prUrl: string | null = null;
    let pausedForInput = false;
    let interruptData: InterruptData | null = null;

    events.forEach((event, index) => {
      const node = eventNode(event);

      if (event.type === "agent_paused_for_input") {
        pausedForInput = true;
        return;
      }
      if (event.type === "agent_started" || event.type === "node_completed" || event.type === "agent_completed" || event.type === "job_finished") {
        pausedForInput = false;
      }

      // Job-level events: they belong to no run.
      if (event.type === "pr_created") {
        prUrl = event.pr_url;
        return;
      }
      if (event.type === "interrupt") {
        const reviewError = event.summary?.review_error;
        interruptData = {
          reason: event.reason ?? event.summary?.reason,
          retry_count: event.summary?.retry_count,
          latest_review: event.summary?.latest_review ?? (reviewError ? `Review error: ${reviewError}` : undefined),
          budget: event.summary?.budget,
          options: Array.isArray(event.summary?.options) ? event.summary.options : undefined,
        };
        return;
      }
      if (event.type === "node_started") {
        // A card is a run, not a node: only the attempt is recorded here.
        attemptByNode.set(node, event.attempt ?? (attemptByNode.get(node) ?? 0) + 1);
        lastStartedNode = node;
        lastStartedIndex = index;
        return;
      }
      if (event.type === "agent_started") {
        // A pre-contract agent_started carries neither run_id nor node; it opens
        // a card for the node that last started. The old executor stamped that
        // run's later rows with `node` = agent type (`reviewer` under `review`),
        // so the legacy run is also found under its agent.
        // A run nested inside a LangGraph node stamps its own name (`qa` under
        // `orchestrate_qa`), which the graph does not know: when the node last
        // started is one the graph has, the run is that node's, so the node
        // gets no graph card of its own on top (#104). Its run-less rows still
        // carry the nested name, so the run is also found under it, and its
        // record opens with the node's own rows since node_started (the QA
        // boot rows), which no run claims.
        const nested = knownPhysicals !== null && node !== "" && !knownPhysicals.has(node) && knownPhysicals.has(lastStartedNode);
        const runNode = node && !nested ? node : lastStartedNode;
        const runId = event.run_id ?? `legacy:${index}`;
        const state = makeAgentState(runId, runNode, event.agent ?? runNode, attemptByNode.get(runNode) ?? 1, "running");
        state.model = event.model;
        state.startedAt = event.timestamp;
        runs.set(runId, state);
        if (nested) {
          const siblings = [...(nestedRunsByNode.get(runNode) ?? []), runId];
          nestedRunsByNode.set(runNode, siblings);
          // The node's run-less rows go to its one nested run, to none of several.
          if (siblings.length === 1) latestRunByNode.set(runNode, runId);
          else latestRunByNode.delete(runNode);
          latestRunByNode.set(node, runId);
          for (const row of events.slice(lastStartedIndex, index)) {
            if (row.run_id === undefined) state.events.push(row);
          }
        } else {
          latestRunByNode.set(runNode, runId);
        }
        if (!event.run_id && event.agent) latestRunByNode.set(event.agent, runId);
        state.events.push(event);
        return;
      }

      // A pre-contract agent_completed carries neither run_id nor node, like
      // its agent_started. A failed one closes the run of the node that last
      // started, so the failure shows; a clean one adds nothing the node's own
      // rows do not already say, and stays out as it always has.
      const legacyFailure = event.type === "agent_completed" && !event.run_id && event.is_error === true;
      const runNode = node || (legacyFailure ? lastStartedNode : "");
      const key = event.run_id ?? latestRunByNode.get(runNode);
      const agent = key ? runs.get(key) : undefined;
      if (!agent) return;
      agent.events.push(event);

      switch (event.type) {
        case "node_completed":
          if (nodeCompletedFailed(event)) agent.status = "failed";
          else if (agent.status === "running") agent.status = "completed";
          // The node's action fills in for a run with no outcome of its own;
          // what agent_completed said (an error message, the output) says more.
          if (event.action && !agent.summary) agent.summary = event.action;
          if (agent.durationMs === 0 && agent.startedAt && event.timestamp) {
            agent.durationMs = new Date(event.timestamp).getTime() - new Date(agent.startedAt).getTime();
          }
          break;
        case "tool_call": {
          const entry: ToolCallEntry = {
            tool_name: event.tool_name,
            tool_id: event.tool_id,
            input: event.summary,
            timestamp: event.timestamp,
            children: [],
          };
          // A child whose parent is unknown (lost to a bus overflow) stays at the top level.
          const parent = event.parent_tool_use_id ? findCall(agent.toolCalls, event.parent_tool_use_id) : undefined;
          (parent ? parent.children : agent.toolCalls).push(entry);
          agent.toolCallCount++;
          break;
        }
        case "tool_result": {
          const tc = findCall(agent.toolCalls, event.tool_id);
          if (tc) {
            tc.result = event.content;
            tc.is_error = event.is_error;
          }
          break;
        }
        case "subagent_start": {
          const tc = findCall(agent.toolCalls, event.tool_id);
          if (tc) tc.subagent = { name: event.name };
          break;
        }
        case "subagent_end": {
          const tc = findCall(agent.toolCalls, event.tool_id);
          if (tc?.subagent) tc.subagent.is_error = event.is_error;
          break;
        }
        case "thinking":
          if (event.text) agent.thinkingBlocks.push(event.text);
          break;
        case "text":
          if (event.text) agent.textBlocks.push(event.text);
          break;
        case "context_compacted":
          agent.textBlocks.push("[context compacted]");
          break;
        case "turn_start":
          agent.turnCount = Math.max(agent.turnCount, event.turn_number);
          agent.model ??= event.model;
          break;
        case "cost_update":
          agent.costUsd += event.cost_usd;
          agent.durationMs = event.duration_ms;
          break;
        case "agent_completed":
          agent.status = event.is_error ? "failed" : "completed";
          agent.summary = event.is_error ? event.error_message : event.output;
          agent.errorCode = event.error_code ?? undefined;
          agent.costUsd = event.cost_usd;
          agent.durationMs = event.duration_ms;
          break;
        case "error":
          // An error naming a tool is a recoverable denial: the run goes on.
          if (event.tool_name) break;
          agent.status = "failed";
          agent.summary = event.message;
          agent.errorCode = event.code;
          break;
        case "progress":
          // A finished run's summary is its outcome; the nesting node's own
          // closing progress row ("QA fan-out complete") arrives after it.
          if (agent.status === "running") agent.summary = event.message;
          break;
      }
    });

    const agents = [...runs.values()];

    // If the job is in a terminal state, mark any "running" agents as failed
    // (they were orphaned by an orchestrator restart or crash and never completed).
    if (isTerminalStatus(jobStatus)) {
      for (const agent of agents) {
        if (agent.status === "running") {
          const ok = isSuccessfulTerminal(jobStatus);
          agent.status = ok ? "completed" : "failed";
          if (!agent.summary) {
            agent.summary = ok ? "" : "Agent did not complete (orphaned)";
          }
        }
      }
    }

    // Graph nodes without a run card of their own get one card in their derived
    // state: pending for the nodes that have not started (deriveNodeStates only
    // reports nodes some event touched, so an absent entry is pending too), and
    // running/completed/failed for a node no agent runs on (QA, onboarding
    // steps), which would otherwise vanish from the Pipeline tab once it starts.
    // A node nesting several runs keeps a card too, for its own verdict: the
    // runs carry the cost and the turns, so this card carries none.
    if (graph) {
      const states = deriveNodeStates(graph, events, jobStatus);
      const multiNested = new Set([...nestedRunsByNode].filter(([, ids]) => ids.length > 1).map(([n]) => n));
      const withRun = new Set(agents.map((a) => a.node).filter((n) => !multiNested.has(n)));
      const terminal = isTerminalStatus(jobStatus);
      for (const n of graph.nodes) {
        const st = states[n.node_id];
        const physical = physicalOf(n);
        const agentType = st?.agent_type ?? n.agent_type;
        if (!st || st.state === "pending" || st.state === "ready") {
          if (!terminal) agents.push(makeAgentState(`pending:${n.node_id}`, physical, agentType, 0, "pending"));
          continue;
        }
        if (withRun.has(physical)) continue;
        const card = makeAgentState(`node:${n.node_id}`, physical, agentType, st.iteration, st.state);
        card.costUsd = multiNested.has(physical) ? 0 : st.cost_usd;
        card.durationMs = st.duration_seconds * 1000;
        agents.push(card);
      }
    }

    return { agents, interruptData, prUrl, pausedForInput };
  }, [events, jobStatus, graph]);
}
