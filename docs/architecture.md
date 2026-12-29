# embry0 Architecture

Detailed technical documentation of the embry0 agent orchestration engine.

---

## System Overview

embry0 is a general-purpose agent orchestration engine built on LangGraph and Claude Agent SDK. GitHub issues or API requests create issues which are triaged by an LLM agent, questions are dispatched to the user via multiple channels (Dashboard, Telegram, GitHub, Linear), agents execute inside Docker sandboxes, and on success a PR is opened automatically. Agents work on customer code only inside ephemeral sandbox containers; the copies that outlive them (job events, saved agent sessions, pre-built QA images and per-repo volumes) and the settings that bound them are listed in [SECURITY.md](../SECURITY.md#data-retention).

```mermaid
graph TB
    GH["GitHub Issue"] -->|webhook POST| API["FastAPI<br/>/api/v1/webhook"]
    LN["Linear Issue<br/>(embry0 label)"] -->|webhook POST| API
    TG["Telegram"] -->|callback POST| API
    API -->|create issue + triage| EX["Issue Executor"]
    EX -->|"run workflow"| LG["LangGraph Engine<br/>(StateGraph + Checkpoints)"]
    LG -->|checkpoints| PG[("PostgreSQL")]

    LG --> SM["Sandbox Manager"]
    SM -->|"docker run/exec<br/>via DinD"| SB["Sandbox Container<br/>(Agent SDK + git/GitHub)"]
    SB -.->|"Claude API<br/>(OAuth token via env)"| AN["api.anthropic.com"]
    SB -.->|"git clone/push"| GP["git-proxy"]
    SB -.->|"GitHub REST API"| GHP["github-proxy"]
    SB -.->|"grok models"| XP["xai-proxy"]

    SB -->|"create PR, post comments<br/>(via proxy)"| GH

    LG -->|events| WS["WebSocket<br/>(live streaming)"]
    EX --> NT["Notifications<br/>(Telegram / GitHub / Linear /<br/>outbound webhooks)"]

    style GH fill:#24292e,color:#fff
    style SB fill:#1a1a2e,color:#fff
```

---

## Deployment Topology

One Docker Compose stack per tenant. No shared workspace volumes — sandbox containers clone repos internally and code is deleted on teardown.

```mermaid
graph TB
    subgraph Stack["Docker Compose Stack"]
        FE["Frontend<br/>nginx + React SPA<br/>:8200"]

        subgraph Orchestrator["Orchestrator Container"]
            API["FastAPI :8000"]
            LG["LangGraph Engine"]
            EX["Issue Executor"]
            SM["Sandbox Manager"]
            IM["Image Manager"]
        end

        PG["PostgreSQL 16<br/>Jobs + Issues + Checkpoints"]

        subgraph DinD["Docker-in-Docker"]
            DD["Docker Daemon"]
            subgraph Proxies["Proxies (sandbox-restricted network)"]
                GP["git-proxy<br/>(git smart HTTP)"]
                GHP["github-proxy<br/>(GitHub REST)"]
                AP["auth-proxy<br/>(Anthropic key — optional)"]
                XP["xai-proxy<br/>(grok bearer)"]
                CP["context-proxy<br/>(watcher log queries, opt-in)"]
                MP["minio-proxy"]
                PP["presign-proxy"]
            end
            S1["Sandbox (Job A)<br/>clones repo internally"]
            S2["Sandbox (Job B)<br/>clones repo internally"]
            SQ["QA Sandbox (Job C)<br/>+ Chromium + Docker CLI"]
            QAN["qa-net-jobC<br/>(per-QA-job network)"]
            APP["Target app stack<br/>(compose -p qa_jobC)"]
        end

        MIN["MinIO<br/>qa-artifacts bucket"]
    end

    FE <-->|reverse proxy| API
    API --> EX
    EX --> LG
    LG --> SM
    SM -->|"docker run/exec via TLS"| DD
    DD --> S1
    DD --> S2
    DD --> SQ
    S1 -.-> GP
    S1 -.-> GHP
    S2 -.-> GP
    S2 -.-> XP
    SQ -.->|launches| APP
    SQ -.->|attached to| QAN
    APP -.->|attached to| QAN
    SQ -.->|presigned PUT/GET| MP
    SQ -.->|refresh URLs| PP
    MP -.-> MIN
    PP --> API
    LG <--> PG

    GH["GitHub"] -->|webhooks| API
    LN["Linear"] -->|webhooks| API
    TG["Telegram"] -->|callback| API
    CFW["Cloudflare Tunnel<br/>(webhooks-only)"] -->|webhook paths| API
    CFD["Cloudflare Tunnel<br/>(dashboard, Auth0 SSO)"] -->|https| FE

    style Stack fill:#1a1a2e,stroke:#333,color:#fff
    style Orchestrator fill:#0f3460,stroke:#533483,color:#fff
    style Proxies fill:#1b4332,stroke:#2d6a4f,color:#fff
    style DinD fill:#2c2c54,stroke:#474787,color:#fff
    style GH fill:#24292e,color:#fff
```

### Docker Network Segmentation

| Network | Services | Purpose |
|---------|----------|---------|
| `frontend` | Frontend, Orchestrator | Isolates frontend from database/DinD |
| `backend` | Orchestrator, PostgreSQL, DinD | Backend services only |
| `sandbox-restricted` | Proxy services, Sandbox containers | No internet (masquerade off), proxy-only access. A sandbox can open a connection to a proxy here and to no other sandbox: the `EMBRY0-SANDBOX-ISOLATION` chain (#554), described below. |
| `sandbox-internet` | Default `slim` profile and the other non-qa profiles, plus deployed-target QA, attached for the whole job. No per-step switch. | NAT egress so the Claude CLI can reach its API: `sandbox-restricted` has masquerade off and auth-proxy is not wired. Public egress stays open. The private-range drop (RFC1918, carrier-grade NAT, and link-local, except declared targets) is installed for every container on this network. |
| `qa-net-{job_id}__{app}` | One QA sub-task's sandbox + the target app's compose stack | Per-sub-task DinD network (DinD-mode apps only) created by `acquire_sandbox` and torn down by `cleanup_qa_resources` in `release_sandbox`. Lets the target app's services reach each other and the agent's browser backend (Playwright or Vibium) reach the frontend by short DNS names (`gateway`, `redis`, `frontend`). |

> **Networks are asserted at orchestrator startup, not auto-created.** The
> orchestrator inspects each network and refuses to start if `sandbox-restricted`
> lacks `enable_ip_masquerade=false`. The compose `init-sandbox-networks`
> one-shot service runs `infra/scripts/setup-sandbox-networks.sh` inside DinD
> as a prerequisite; the orchestrator depends on its successful completion.

#### Sandbox-to-sandbox isolation on `sandbox-restricted`

Docker leaves container-to-container traffic on for a bridge network, and
every sandbox joins `sandbox-restricted`, so without a rule one job's sandbox
could connect to whatever another job's sandbox listens on (a QA app's dev
server, a test database). `embry0/execution/runtime/isolation.py` installs one chain
in DinD's `DOCKER-USER` for the whole bridge, not rules per sandbox:

```
-A DOCKER-USER -i br-<id> -o br-<id> -j EMBRY0-SANDBOX-ISOLATION      (first rule)
-A EMBRY0-SANDBOX-ISOLATION -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
-A EMBRY0-SANDBOX-ISOLATION -d <each proxy's address>/32 -j RETURN
-A EMBRY0-SANDBOX-ISOLATION -m limit --limit 6/min -j LOG --log-prefix "embry0-isolation-block: "
-A EMBRY0-SANDBOX-ISOLATION -j DROP
```

- **When it is written.** At startup right after the proxies launch (their
  addresses change with every start), at the end of every `SandboxManager.create`
  for a sandbox on the network, after its egress rules so the jump stays above
  them, and when a paused sandbox is re-enrolled. Each write is one
  `iptables-restore` transaction that replaces the chain and moves the jump to
  the top.
- **Fail-closed.** The write refuses unless bridged traffic reaches iptables at
  all (`net.bridge.bridge-nf-call-iptables` is 1 in DinD's network namespace),
  the bridge interface exists, `FORWARD` jumps to `DOCKER-USER`, and the jump and
  the final DROP are evaluated after the write. It also refuses a chain that
  would allow no proxy. A sandbox whose create cannot write it is destroyed; a
  resume that cannot write it leaves the job paused; at startup it is logged as
  `sandbox_isolation_unavailable`.
- **Nothing per sandbox.** No rule names a sandbox's address, so there is
  nothing to remove when a sandbox ends and nothing for a crash to leak.
- **Untouched.** Traffic to the bridge gateway (DinD itself, how a
  `dind_enabled` sandbox reaches the daemon) is INPUT, not FORWARD.
  `sandbox-internet` keeps its own private-range drop (below), and traffic
  between bridges (`qa-net-{job_id}` to anything else) is dropped by Docker's
  own isolation chains.
- **Blocked attempts** are counted on the chain's DROP rule:
  `docker exec <dind> iptables -L EMBRY0-SANDBOX-ISOLATION -v -n`. The
  rate-limited `LOG` rule (prefix `embry0-isolation-block:`) reaches the kernel
  log only when the host sets `net.netfilter.nf_log_all_netns=1`, because DinD
  has its own network namespace.

#### The private-range drop on `sandbox-internet`

`embry0/execution/runtime/egress.py` gives every sandbox on `sandbox-internet`
a short block in `DOCKER-USER`, keyed on its address there, and one chain
shared by every sandbox holds the drop and the proxy exceptions:

```
-A DOCKER-USER -s <sandbox>/32 -d <declared target>/32 -j RETURN   (each, from the profile)
-A DOCKER-USER -s <sandbox>/32 -j EMBRY0-SANDBOX-EGRESS
-A EMBRY0-SANDBOX-EGRESS -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
-A EMBRY0-SANDBOX-EGRESS -d <each proxy's sandbox-internet address>/32 -j RETURN
-A EMBRY0-SANDBOX-EGRESS -d <private range> -m limit --limit 6/min -j LOG --log-prefix "embry0-egress-block: "
-A EMBRY0-SANDBOX-EGRESS -d <private range> -j DROP   (each of RFC1918, CGN, link-local)
```

- **Why the proxies are in the shared chain (#568).** The proxies are recreated
  at every start, and Docker may give them new addresses and give their old
  ones to new sandboxes. Per-sandbox proxy exceptions would follow neither for a
  sandbox that outlives the restart. The chain is rewritten from the running
  proxies, in one `iptables-restore` transaction, at startup, at every
  `SandboxManager.create` for a sandbox on the network, and when a paused
  sandbox is re-enrolled. The same refresh converts the rules of a sandbox
  created before the chain existed: its RETURNs outside the network's subnet
  (its declared targets) are kept, the rest is replaced by the jump.
- **Fail-closed.** An empty chain would allow everything, so a jump to it is
  written only after the chain is checked to end in its last DROP. A sandbox
  whose create cannot write its rules is destroyed; a resume that cannot leaves
  the job paused.
- **Blocked attempts** are counted on the chain's DROP rules:
  `docker exec <dind> iptables -L EMBRY0-SANDBOX-EGRESS -v -n`. The `LOG` line
  reaches the kernel log only with `net.netfilter.nf_log_all_netns=1` on the
  host (#567).

#### The same networks on the rootless runtime

With `AGENT_RUNTIME=rootless` (#268) the networks, both chains and the proxies
live on a dedicated rootless Docker daemon instead of DinD, in rootlesskit's
network namespace, and are written by the same helper container on
`--network host`. What differs:

- **The bridge gateway** is rootlesskit's namespace, where nothing listens: the
  daemon serves only its unix socket, and no sandbox is ever given the daemon
  (`dind_enabled` profiles and QA `mode: dind` are refused). Anything that did
  listen there would be reachable from every sandbox, which is why the daemon
  never gets a TCP socket.
- **Outbound traffic** leaves through slirp4netns, which opens each connection
  as the daemon's account; the private-range drop applies before it, and host
  loopback is off. `sandbox-restricted` has no masquerade, so it still leads
  nowhere.
- **The rules are counted** with
  `DOCKER_HOST=unix:///run/embry0-sandbox/docker.sock docker run --rm --network host --cap-add NET_ADMIN --entrypoint iptables embry0-egress-helper:latest -L EMBRY0-SANDBOX-ISOLATION -v -n`.

The full mapping of each DinD mechanism is in
[provisioning.md §10](ops/provisioning.md#10-a-rootless-sandbox-daemon).

### Services

| Service | Image | Purpose | Resources |
|---------|-------|---------|-----------|
| Frontend | `embry0-frontend` | nginx serving React SPA, reverse proxy | — |
| Orchestrator | `embry0-orchestrator` | FastAPI + LangGraph, job management, proxy services. Never checks out customer code; stores job events and agent sessions, which carry it ([Data retention](../SECURITY.md#data-retention)). | configurable via `.env` |
| PostgreSQL | `postgres:16` | Application data + LangGraph checkpoints | configurable via `.env` |
| DinD | `docker:dind` | Runs sandbox containers (privileged) | configurable via `.env` |
| MinIO | `pgsty/silo` (Silo, the community fork of MinIO) | S3-compatible artifact store. `qa-artifacts` bucket holds QA `result.json`, screenshots, traces, and `logs/full.log` per `<job_id>/<attempt_n>/...`. | configurable via `.env` |

No shared workspace volumes. All resource limits, ports, image tags, and credentials are configurable via `.env` file.

Beyond these five core services, the compose file defines 19 services in total: supporting long-running services (`postgres-backup` for daily dumps, an in-stack `registry` sidecar that DinD pulls sandbox images from, the hosted MCP endpoint `mcp`, the `cloudflared` webhooks-only tunnel, and the `cloudflared-dashboard` tunnel that fronts the SSO-gated public dashboard), four one-shot init services (`registry-auth-init`, which generates the registry's login; `init-sandbox-networks`; `init-push-images`, which pushes the sandbox and proxy images and records the digest each one runs by; and `cloudflared-dashboard-config`, which renders the dashboard tunnel's ingress), and five image builders behind the `images` profile (`sandbox`, `dev-python`, `dev-jvm-python`, `qa`, `proxy`).

---

## Issues & Human-in-the-Loop

Issues are first-class entities in embry0 — independent of jobs. An issue is the **what** (the problem/request), a job is the **how** (the execution). Issues support optional two-way GitHub sync and can be decomposed into child issues by the triage agent.

### Issue Lifecycle

```mermaid
stateDiagram-v2
    [*] --> open: created (API / webhook)
    open --> triaging: auto-triage or manual
    triaging --> awaiting_input: needs_info (blocking questions)
    triaging --> in_progress: proceed (jobs running)
    triaging --> open: split (child issues created)
    triaging --> paused: pipeline interrupt (max retries, budget)
    awaiting_input --> triaging: all questions answered
    paused --> in_progress: resumed
    paused --> open: reaper expired
    in_progress --> closed: all jobs completed
    open --> cancelled: user cancels
    closed --> [*]
    cancelled --> [*]
```

Both `paused` and `awaiting_input` jobs have configurable reaper TTLs (`paused_job_ttl_hours`, default 48h, and `awaiting_input_ttl_hours`, default 168h / 7 days; setting `awaiting_input_ttl_hours=0` disables `awaiting_input` expiry). When either passes its TTL (sparing paused jobs parked on an `account_wait`), the `ContainerReaper` expires the job, resolves any pending `issue_inputs` as skipped, destroys its sandbox, purges its checkpoint, and reopens the issue (`paused` / `awaiting_input` → `open`). A wedged `running` job with no status update or log activity for `running_job_max_wall_hours` (default 12h; `0` disables) is similarly failed by the reaper watchdog. Resumption always rebuilds the sandbox.

### Multi-Channel Notifications

When the pipeline needs human input (`interrupt()`), questions are dispatched to three channels simultaneously:

| Channel | Mechanism | Answer Matching |
|---------|-----------|----------------|
| **Dashboard** | Questions panel on issue detail page | `POST /api/v1/issues/{id}/inputs/{input_id}/answer` |
| **Telegram** | Per-question message with inline buttons | None: a reply, matched to its question via `telegram_message_id`, is refused and logged (`telegram_reply_refused`), as nothing ties a Telegram sender to a person |
| **GitHub** | Comment on linked GitHub issue | `issue_comment.created` webhook — `/answer <input_id>:` (the id is printed under each question; `/answer <n>:` is sugar for one comment's numbering and is refused when two comments have questions outstanding), collaborators only (#253) |
| **Linear** | Question + Q&A decision-trail comments on the linked Linear issue (RAV-1076) | Read-only trail — answer via any other channel |
| **Outbound webhooks** | HMAC-signed POSTs for job/watcher/question events (RAV-1052) | Consumer-defined (the operator's own client) |

Answers from any channel trigger cross-channel sync (e.g., answer on the dashboard → edit GitHub comment). When all blocking questions are answered, the pipeline resumes automatically. Each step is taken once (#499): an answer is recorded only on a question not answered yet, so of two answers to one question given at once the second is refused (409 on the API, not counted as applied on GitHub). Going on is taken once too: the issue first, when it waits for answers (`awaiting_input` to `triaging` in one statement, `IssuesRepository.claim_answered`), the one gate for both resuming its waiting job and starting a fresh run, then the job (`awaiting_input` to `running`, `IssueExecutor.resume_answered`). So of two answers, or an answer and an inbound reply, that each leave no blocking question, only one resumes the job, and none starts a fresh run while the issue's job is going on. An answer given while embry0 shuts down is refused (503) before it is recorded, so it can be sent again once embry0 is back; and at startup each job still awaiting input whose blocking questions are all answered is resumed as its last answer would have resumed it (`resume_answered_waits`). A job whose issue was closed or cancelled while it waited is not resumed by an answer or by that pass: it is cancelled, with the reason (a close on GitHub or GitLab cancels the issue's waiting and paused jobs at once, and `POST /jobs/{id}/resume` refuses a paused job of such an issue with 409 for any choice but `abandon`); an answer to a question of a job that ended unfinished (cancelled, failed, expired or skipped) is refused, with 409 on the API that says the job ended and how to start again (Run again, or the trigger label removed and added again; a reopen starts nothing by itself), and not applied from a GitHub or Telegram reply, while a completed job's questions still take a person's answer for the issue's next run; and a job that ends, however it ends (failed, cancelled, refused by the budget, paused at its retries, skipped as a duplicate, split, or a resume or a fresh run that failed), never puts a closed or cancelled issue back to `open` (#518, #521): every job end asks `IssueExecutor._issue_back_to_open`, and a test keeps a bare `open` write out of the executor.

**Who answers.** Every answer, from the dashboard, a key, the chat relay or a forge comment, is judged by one person rule (`embry0/services/answer_rule.py`; [who may answer](api.md#who-may-answer)), and a disabled user or person answers nothing. A forge comment's `/answer` and `/skip` are applied only for the person holding the commenter's login; one the rule refuses is logged (`inbound_directive_refused`) and nothing of it is applied. A Telegram reply answers nothing: it is admitted by its chat (`TELEGRAM_CHAT_ID`) and its sender's Telegram id (`TELEGRAM_ALLOWED_SENDER_IDS`), then refused and logged (`telegram_reply_refused`), since nothing ties a Telegram sender to an embry0 person.

**Delivery retries (#252).** A question that never reaches its channel leaves the job in `awaiting_input` with nothing for the operator to answer, so every outbound send shares one retry policy (`embry0/notifications/retry.py`): three attempts, exponential backoff from one second, and an advertised `Retry-After` — delta-seconds or HTTP-date — honoured on every transient response, 5xx included. Advertised and computed delays share one 30s ceiling, and a `Retry-After: 0` reads as "no delay advertised" rather than "retry now". A 429, any 5xx and a dropped connection are transient and buy another attempt, as does a 4xx that advertises a rate limit via `Retry-After` or `x-ratelimit-remaining: 0` (GitHub signals its secondary rate limit as a 403) and a Telegram reply of any status carrying `parameters.retry_after` flood control, whose window the plain backoff curve would sit inside. Every other 4xx is permanent and stops immediately, because a rejected token or a malformed payload fails identically next time. Each retry logs `notification_retry`, and every lost notification logs exactly one `notification_failed` — `permanent=true` when the first attempt was rejected outright, `false` when the budget ran out — so an alert keyed on that single event misses no drop. Both carry the channel name and attempt count. Telegram swallows an exhausted send (`send_message` keeps returning `None`, which callers already read as "not delivered"); the GitHub comment channel re-raises, and `dispatch_to_channels` isolates that per channel so one dead surface can't block the others. The signed outbound webhook keeps its own pre-existing rule of retrying every non-2xx, its consumer contract being consumer-defined; moving it onto the shared helper did change two observable things, though — it now honours `Retry-After`, and its `webhook_attempt_failed` log event is gone, replaced by `notification_retry` / `notification_failed`.

### GitHub Two-Way Sync

- **Outbound (embry0 → GitHub):** Issue create/update pushes to GitHub API
- **Inbound (GitHub → embry0):** Webhook handles `issues.opened`, `issues.edited`, `issues.closed`, `issues.reopened`, `issues.labeled`, `issues.unlabeled`, `issue_comment.created`
- **Which inbound events dispatch a job:** only `issues.opened` and `issues.labeled`, and only when the label set intersects `TRIGGER_LABELS`. The rest are state sync. `issues.labeled` dispatches on the *transition* into the labelled state — re-delivery, or an unrelated label added to an already-labelled issue, does not re-fire. An issue embry0 has never seen is adopted on its first trigger label. Dispatch requires the issue to be `open`, so an issue with a job already running is synced but not re-dispatched, and a closed issue is not resurrected by a label.
- **An issue embry0 is pushing (#622):** GitHub sends `issues.opened` as it makes the issue a create asked for, and that delivery can be handled before the create's answer. While the create is under way, the webhook links the embry0 issue being pushed instead of making a second one, and starts no triage for it. It matches as the create's own lookup does after an unknown outcome: the token's own issue, with the title and body sent, created within the lookup's window. When two creates under way sent the same words, it makes no embry0 issue and each create links the one its answer names. The creates under way are kept in memory: the orchestrator runs as one process (one uvicorn worker, `infra/Dockerfile.orchestrator`), and a restart loses one only in its seconds-long window. A `WEB_CONCURRENCY` above 1 in the root `.env` would start several workers, and a delivery another worker handled would track the issue as before; the sync logs `github_sync_several_workers` at startup when it is set.
- **A create whose outcome stayed unknown (#629):** when a create's answer is a 5xx or lost and its lookup cannot read GitHub either, the create raises, and its record is kept for `UNKNOWN_OUTCOME_KEPT` (10 minutes). A late `issues.opened` webhook for the issue it made links the pushed embry0 issue rather than making a mirror. Only an issue made before the outcome became unknown, by the lookup's margin (`LOOKUP_MARGIN`), is taken for it: the token's issue with the same words made later, by another deployment or a script with the same token, is not. The next push of that embry0 issue first looks for what the earlier create made, with what it sent and its window: it links that issue, creates nothing while GitHub still cannot be read (the sync route answers 502, saying to try again in a few minutes), and creates only when the issues were read and it is not there. Kept records past their time are dropped on any repository's event. They live in the orchestrator's memory: a restart forgets them, and the next push of such an issue then creates without looking first. Two creates that sent the same words and lost both answers each claim the issue their lookup takes, so they do not both take the same one. A delivery the webhook left to creates under way (two matched, or the token's user could not be read to confirm one) is handled again when each of them resolves: by then each has linked what it made, so an issue none of them made, a person's with the same words, is tracked as any other, and its trigger label starts a triage. What was left to a kept record that runs out of time unresolved is dropped with it; that issue is tracked by a later delivery of it.
- **Conflict handling:** Last-write-wins with timestamps

---

## Request Lifecycle

End-to-end flow from issue creation to PR:

```mermaid
sequenceDiagram
    participant C as Client / GitHub
    participant API as FastAPI
    participant EX as Issue Executor
    participant LG as LangGraph (astream)
    participant SM as Sandbox Manager
    participant SB as Sandbox
    participant SDK as Agent SDK
    participant NT as Notifications

    C->>API: POST /api/v1/issues (or webhook)
    API->>API: Create issue, GitHub sync
    API->>EX: execute(issue_id) — auto-triage

    EX->>EX: Create job, link to issue
    Note over EX: PR dedup (RAV-1079), for a repository on GitHub — if an open PR already<br/>matches the issue, skip + link it (zero agent spend);<br/>if a failed job of this issue left it, continue on it (#349),<br/>unless its head is a fork or the default branch
    EX->>SM: create sandbox container
    SM->>SB: docker run (DinD)
    Note over SB: Clone repo via Git Proxy

    EX->>LG: graph.astream(initial_state)

    loop For each node (triage → developer → review)
        LG->>SM: run_agent(container_id, config)
        SM->>SB: docker exec → runner.py
        SB->>SDK: query(prompt, tools, model)
        SDK->>SDK: Tool calls (Read/Write/Bash)
        SB-->>SM: JSON lines (stdout)
        SM-->>LG: AgentOutput → state update
        LG-->>EX: StreamWriter events (custom)
        EX-->>C: WebSocket events (live)
    end

    alt Triage needs info
        LG->>LG: interrupt(questions)
        EX->>EX: Create issue_inputs records
        EX->>NT: Dispatch to Telegram + GitHub + Dashboard
        NT-->>C: Questions via all channels
        C->>API: Answer (any channel)
        API->>EX: resume — Command(resume=answers)
        EX->>LG: Continue from checkpoint
    end

    alt Review approved
        Note over SB: Developer already created PR
        SB-->>LG: pr_url in state
    else Review rejected (retry ≤ 3)
        LG->>LG: Inject feedback, retry developer
    else Max retries reached
        LG->>LG: interrupt(options) — ask user
    end

    EX->>SM: destroy sandbox (code deleted)
    EX->>API: Update job (pr_url, cost, status)
    API-->>C: Job result
```

---

## Issue-to-PR Pipeline

The built-in workflow. The triage node uses an LLM to assess complexity, configure the pipeline, and determine if more information is needed or the issue should be split.

```mermaid
stateDiagram-v2
    [*] --> Init
    Init --> Triage: create sandbox, clone repo

    state Triage {
        Assess: Assess complexity + confidence
        Assess --> Proceed: confidence >= threshold
        Assess --> NeedsInfo: confidence < threshold
        Assess --> Split: issue too large
        NeedsInfo --> Await: interrupt() — ask for info
    }

    Triage --> Developer: action = proceed
    Triage --> [*]: action = split
    Triage --> [*]: duplicate_of_pr (skip + link existing PR)

    state Developer {
        Code: Write code + tests
        Code --> Git: git branch, commit, push
        Git --> PR: Create PR (Closes #issue)
    }

    Developer --> BudgetCheck: check cost vs. budget
    BudgetCheck --> Review: within budget
    BudgetCheck --> AskUser: budget exceeded

    state Review {
        Assess2: Code review
        Assess2 --> Approved: decision = approved
        Assess2 --> ChangesReq: decision = changes_requested
    }

    Review --> QAGate: approved
    ChangesReq --> Retry: inject feedback
    Retry --> Developer: retry (max 3)
    Retry --> AskUser: max retries reached
    AskUser --> Developer: user says continue
    AskUser --> End2: user says merge or abandon

    state QAGate {
        Decide: needs_qa? (set by triage)
        Decide --> QAFlow: yes
        Decide --> End1: no
    }

    state QAFlow {
        InitOrch: init_orchestrator<br/>bootstrap sandbox: clone, diff, load stored QA config
        Orchestrate: orchestrate_qa<br/>one parallel sub-task per affected app
        QAReport: qa_report<br/>sticky PR comment
        Bookkeep: qa_failure_bookkeeping<br/>bump failure_rounds on failed
        InitOrch --> Orchestrate
        Orchestrate --> QAReport
        QAReport --> Bookkeep
        Bookkeep --> Pass: passed → END
        Bookkeep --> Fail: failed → triage (retry_developer / rerun_qa / ask_user)
        Bookkeep --> Exhaust: failure_rounds at cap → ERR_QA_FAILURES_UNRESOLVED
    }

    Fail --> Triage: re-invoke with failure summary

    End1 --> [*]
    End2 --> [*]
```

> **Note on `split`:** The `split` action creates child issues as a side effect inside `run_triage_node` (calling the embry0 API proxy) and then terminates the current workflow; there is no dedicated child-creation node in the graph.

> **Note on verification tiers (#298/#299):** `needs_qa` is triage's request, not the last word. After an approved review the `verify` node runs the deterministic test gate and prunes the QA step for backend-only diffs and for repos whose QA config has no branch-booted (`target: managed`) app; a branch job never QAs a `target: deployed` app. Details: `docs/verification.md`.

> **Note on QA gate:** Triage emits `set_qa_decision` (initial pass) and `qa_failure_action` (after a failed QA run) inline in its JSON output. The QA subpath reuses the standalone QA workflow's nodes (`orchestrate_qa` in its branch variant, which never QAs a `target: deployed` app) — see the QA Pipeline section below for the inner workings.

### Graph Nodes

| Node | Agent? | Tools | Purpose |
|------|--------|-------|---------|
| `init` | No | — | Create sandbox container, clone repo |
| `triage` | Yes | Read, Glob, Grep | Analyze issue, configure pipeline. Can `interrupt()` for questions. Also emits `set_qa_decision` (whether QA gate runs), `duplicate_of_pr` (skip + link when an open PR already covers the issue, RAV-1079) and, on re-invocation after QA failure, `qa_failure_action` (retry_developer / rerun_qa / ask_user). |
| `developer` | Yes | Read, Write, Edit, Bash, Glob, Grep | Write code, create branch, commit, push, open PR |
| `review` | Yes | Read, Bash, Glob, Grep | Code review with structured JSON output. Can request changes (triggers retry). |
| `verify` | No | — | After an approved review (#298/#299): stop the processes earlier steps left in the dev sandbox, list the change's files with a fresh diff there and classify them into a verification tier, run the repo's configured test commands on base and head in the dev sandbox (each side in a fresh checkout of its commit, each run judged by its exec's exit status, between two process sweeps), store the result (`job_verifications`). New test failures end the job (`ERR_VERIFY_NEW_TEST_FAILURES`); otherwise the route plan continues, with the QA step pruned unless the change is frontend-touching and the repo's QA config can boot the app from the branch. See `docs/verification.md`. |
| `verification_run` | No | — | After a coding run that pushed, while the job's verification runs are on (spec 2026-12-10): run the repository's check on the pushed head through the engine, then go on, start a fix round, or apply `done_when.on_unmet`. See "Verification runs" below. |
| `retry` | No | — | Inject review feedback into state, increment counter |
| `max_retries` | No | — | `interrupt()` — ask user: continue, merge as-is, or abandon |
| `deliver_as_is` | No | — | After "merge as is" on a job with no change request yet (#459): open it (`IssueExecutor._deliver_as_is`, handed in `configurable["deliver_as_is"]`) and complete the job; when none opens, go back to `max_retries` at the stage the pause came from, with what the forge said in `merge_as_is_failed`, and pause again |
| `init_orchestrator` | No | — | (QA gate, when `needs_qa=true`) In a short-lived `slim` bootstrap sandbox: clone, compute the diff, load the stored `repo_qa_configs` document into `state["qa"]` |
| `orchestrate_qa` | Yes (per app) | The QA agent: Read, Glob, Grep, Bash, Edit, plus the selected browser backend's MCP tools (Playwright: 23, Vibium: 49 — see `workflows/qa/browser_backends.py`) | Fan out one sub-task per affected app (the sub-task graph, see QA Pipeline), aggregate the results, set `qa.final_status` |
| `qa_report` | No | — | Write the sticky QA PR comment with the aggregate verdict and per-app breakdown |
| `qa_failure_bookkeeping` | No | — | Increment `qa.failure_rounds` when `final_status=failed` |
| `qa_exhausted` | No | — | Terminal node when `failure_rounds` hits the cap; sets `error_code=ERR_QA_FAILURES_UNRESOLVED` |

### Triage Decision

The LLM triage node outputs a pipeline configuration.

| Field | Type | Purpose |
|-------|------|---------|
| `action` | `proceed \| needs_info \| split` | What to do next |
| `confidence` | `float (0.0-1.0)` | Confidence in implementation approach |
| `pipeline_template` | `str` | Template name or "custom" |
| `pipeline_config.sandbox_profile` | `str` | Sandbox profile name |
| `pipeline_config.agent_models` | `dict[str, str]` | Model per agent |
| `pipeline_config.agent_tools` | `dict[str, list[str]]` | Narrows an agent's tools; never adds one ([api.md](api.md#agents), "Tools at run time") |
| `pipeline_config.agent_skills` | `dict[str, list[str] \| {"add", "remove"}]` | Narrows an agent's Claude Code skills: removes, and adds only a skill the agent's `triage_may_add_skills` names, from a source its list already loads; a request that leaves nothing hides every skill ([api.md](api.md#agents)) |
| `pipeline_config.system_prompts`, `pipeline_config.mcp_servers` | `dict[str, …]` | Accepted so a decision that names them parses, and ignored (logged) |
| `pipeline_config.max_feedback_loops` | `int` | Review → retry cycles (default: 3) |
| `pipeline_config.reviewer_enabled` | `bool` | Whether review is included (default: true) |
| `pipeline_config.validator_modes` | `list[str]` | Which validators to run (test, lint, typecheck) |
| `pipeline_config.budget_usd` | `float` | Suggested budget for this job |
| `questions` | `list[dict]` | When `needs_info`: `{question, importance, suggested_answer}` |
| `sub_tasks` | `list[dict]` | When `split`: `{task, description}` objects |
| `reasoning` | `str` | Why this configuration was chosen |

**Per-repo preference override (Plan K).** If a row exists in `repo_preferences` for the current `owner/repo`, its `sandbox_profile` value **overrides** whatever the triage LLM chose in `pipeline_config.sandbox_profile`. The override is applied after triage parsing and before graph execution; the LLM is still free to reason about profiles, but the repo preference wins at execution time. See the ER diagram for the `repo_preferences` table.

### LangGraph Native Patterns

| Pattern | Usage |
|---------|-------|
| `interrupt(value)` | Pause graph for human input (triage questions, max retries) |
| `Command(resume=value)` | Resume paused graph with user's answer |
| `get_stream_writer()` | Nodes emit custom events (progress, tool calls, PR created) |
| `graph.astream(stream_mode=["updates", "custom"])` | Executor captures live events |
| `config["configurable"]` | Dependency injection: AgentRunner, SandboxManager, proxy URLs |

---

## QA Pipeline

The QA agent boots a target full-stack application inside DinD, drives a headless browser via the repo's selected browser backend (Playwright MCP by default; Vibium MCP via `browser_backend: vibium` — see docs/qa-yaml-reference.md), and validates each acceptance criterion with screenshots, browser console, network activity, and per-service container logs as evidence. Two modes:

- **Standalone** (`POST /api/v1/jobs` with `pipeline=qa`) — run QA against any branch on demand. Used for ad-hoc validation and CI smoke. Graph: `embry0/workflows/qa/graph.py`.
- **PR-gated** (issue→PR with `needs_qa=true`) — triage decides whether the resulting PR should be QA-validated; the issue→PR graph routes through `init_orchestrator → orchestrate_qa → qa_report → qa_failure_bookkeeping` after `review`/`verify` and re-invokes triage on failure with the failure summary so it can pick `retry_developer` / `rerun_qa` / `ask_user`.

Both modes run the same three top-level nodes:

| Node | Module | Does |
|------|--------|------|
| `init_orchestrator` | `workflows/qa/orchestrator.py` | Allocates a short-lived `slim` bootstrap sandbox, clones the repo for the diff and workspace staging, loads the repo's stored QA config (qa.yaml v2) from the DB, destroys the sandbox |
| `orchestrate_qa` | `workflows/qa/orchestrator.py` | Resolves which apps the change affects and runs one **sub-task** per app in parallel; aggregates the `SubTaskResult`s into `qa.per_app_results` and `qa.final_status`, persists them (`qa_app_results`) and publishes the `done` event the dashboard's SSE stream closes on |
| `qa_report` | `workflows/qa/orchestrator_report.py` | Upserts the sticky PR comment (the only QA reporting surface) |

Each sub-task is a linear subgraph (`workflows/qa/subtask_graph.py`). Every node short-circuits once an earlier one has set the sub-task's `status`, so `release_sandbox` and `emit_result` always run. The sub-task's job id is `<run_id>__<app>`.

```mermaid
graph LR
    A[acquire_sandbox] --> B[boot_app] --> S[seed] --> AU[auth_setup] --> E[e2e] --> X[exploratory_qa] --> C[collect_artifacts] --> R[release_sandbox] --> M[emit_result]
```

| Sub-task node | Does |
|---------------|------|
| `acquire_sandbox` | Picks the sandbox image (a pre-baked QA image or warm volume when available), creates `qa-net-<run_id>__<app>` for DinD-mode apps, creates the sandbox, clones via git-proxy (`prep_qa_sandbox_clone`), registers the sandbox token and writes `/workspace/.qa/job.json` with presigned PUT URLs (`prep_qa_sandbox_jobjson`) |
| `boot_app` | Runs the app's `boot_command` and `ready_checks` (`run_boot_phase`); on failure uploads a diagnostic screenshot and sets `BOOT_FAILURE` / `READY_CHECK_FAILED` |
| `seed` | Optional data seeding |
| `auth_setup` | Optional: writes `/workspace/.qa/storage-state.json` for pre-authenticated QA from a secret or a login command |
| `e2e` | Optional repo e2e suite, before exploratory QA |
| `exploratory_qa` | Runs the QA agent (`qa_node` in `workflows/qa/nodes.py`) through its browser backend's MCP tools; it validates each acceptance criterion and writes `result.json` |
| `collect_artifacts` | Reads and Pydantic-validates `/workspace/.qa/result.json`, adds the boot section, maps the verdict to a `SubTaskStatus` |
| `release_sandbox` | Destroys the sandbox, unregisters its token, runs `cleanup_qa_resources` (containers, volumes and network by label) |
| `emit_result` | Builds the `SubTaskResult` and publishes a `subtask_status` event for the dashboard's SSE stream |

Sub-task statuses: `passed`, `qa_failure`, `e2e_failure`, `boot_failure`, `ready_check_failed`, `infra_failure`, `inconclusive`, `skipped`. There are no automatic QA retries: a failed run in the PR-gated mode goes back to triage (below).

```mermaid
graph LR
    subgraph DinD
        QS["QA Sandbox (one per app)<br/>embry0-sandbox-qa<br/>(JDK 21, Docker CLI, Chromium +<br/>Playwright MCP, Chrome for Testing +<br/>Vibium MCP)"]
        QN["qa-net-run__app"]
        APP["Target app stack<br/>compose -p qa_run__app<br/>(gateway, frontend, db, ...)"]
        MP["minio-proxy"]
        PP["presign-proxy"]
    end

    subgraph Orch["Orchestrator (sub-task nodes)"]
        AQ["acquire_sandbox"]
        CA["collect_artifacts"]
        RS["release_sandbox"]
        AR["agent_runner.py"]
    end

    MIN["MinIO<br/>qa-artifacts"]

    AQ -->|"docker network create"| QN
    AQ -->|"sandbox_mgr.create + attach"| QS
    AQ -->|"presign PUT URLs"| MIN
    AQ -->|"write /workspace/.qa/job.json"| QS
    AR -->|"docker exec runner"| QS
    QS -->|"docker compose up"| APP
    QS -.->|"headless browser (backend MCP)<br/>http://frontend:3000"| APP
    QS -->|"PUT screenshots/result.json<br/>(presigned URL via DNS)"| MP
    QS -->|"refresh URLs"| PP
    PP -->|"POST /internal/qa/presign"| Orch
    MP -.-> MIN
    CA -->|"cat result.json + validate"| QS
    RS -->|"sandbox.destroy → network rm"| QN
```

### Per-sub-task lifecycle

| Step | Owner | Action |
|------|-------|--------|
| 1. network | `acquire_sandbox` | `docker network create qa-net-<run_id>__<app>` (DinD-mode apps) |
| 2. sandbox | `acquire_sandbox` | Create the QA sandbox container, attach to qa-net + sandbox-restricted |
| 3. clone | `acquire_sandbox` | Clone the branch from inside the sandbox via git-proxy (skipped when a warm volume is mounted) |
| 4. presign + job.json | `acquire_sandbox` | Register the sandbox token, mint presigned PUT URLs (`result.json`, `logs/full.log`) against the **sandbox-facing** endpoint (`minio-proxy:9100`), write `/workspace/.qa/job.json` |
| 5. boot | `boot_app` | Start the app and wait for its ready checks |
| 6. agent | `exploratory_qa` | `python -m embry0.sandbox.runner` invokes the QA agent, which uploads artifacts via curl |
| 7. parse | `collect_artifacts` | `cat /workspace/.qa/result.json` → `QAResult` validation → `SubTaskStatus` |
| 8. teardown | `release_sandbox` | sandbox destroy → token unregister → `cleanup_qa_resources`. Order matters — the sandbox must die before `network rm` or it stays attached. |

### Two MinIO clients

Phase 1.5 architecture decision: presigned URLs are signed against whichever endpoint the *requester* will use to hit MinIO. The orchestrator and the sandbox live on different networks (host-side `backend` vs DinD-side `sandbox-restricted`), so two `QAMinioClient` instances are wired into `app.state`:

| Client | Endpoint | Used by |
|--------|----------|---------|
| `qa_minio` | `minio:9000` (host backend network) | Orchestrator-side reads (`/jobs/{id}/qa/attempts/{n}/result` GET) |
| `qa_minio_sandbox` | `minio-proxy:9100` (DinD sandbox-restricted) | `acquire_sandbox_node` mints PUT URLs the sandbox will follow |

`minio-proxy` and `presign-proxy` are containers running inside DinD on `sandbox-restricted` (paired with the `git-proxy` family). `minio-proxy` is a thin reverse proxy onto the host MinIO; `presign-proxy` forwards `POST /api/v1/internal/qa/presign` calls to the orchestrator so the agent can mint additional URLs at runtime (screenshots, traces).

### `result.json` contract

The agent writes a Pydantic-validated JSON file at end of run. Top-level shape:

```python
class QAResult:
    schema_version: Literal[1]
    job_id: str
    attempt_n: int
    phase_reached: Literal["boot", "seed", "e2e", "exploratory", "report"]
    overall: Literal["passed", "failed", "inconclusive"]
    boot: QABootResult                                   # command, duration_ms, ready_checks
    seed: QASeedResult | None
    e2e: QAE2EResult | None
    acceptance_results: list[QAAcceptanceResult]         # criterion, status, evidence, console_errors, network_failures, log_excerpts
    anomalies: list[QAAnomaly]                           # console_error | network_error | unexpected_state | crash
```

When the agent ran but `result.json` is missing, malformed or fails validation, `collect_artifacts` synthesizes an `inconclusive` result for every criterion (an `infra_failure` when the agent never ran); the runtime prompt sent to the agent includes the schema verbatim to keep field shapes correct.

### Triage QA decision (PR-gated mode)

Triage emits two distinct decisions inline in its JSON output (parsed via `TriageDecisionModel`):

| Field | When | Shape |
|-------|------|-------|
| `set_qa_decision` | Initial pass | `{needs_qa, reason, acceptance_criteria}` |
| `qa_failure_action` | Re-invocation after `qa.final_status=failed` | `{kind: retry_developer\|rerun_qa\|ask_user, ...action-specific}` |

`route_after_qa_report` consumes `qa.final_status` + `qa.failure_rounds`:
- `passed` → END
- `exhausted` → END
- `failed` and `failure_rounds < max_qa_failure_rounds` (default 2) → `triage` (with failure context)
- `failed` and at cap → `qa_exhausted` → END with `ERR_QA_FAILURES_UNRESOLVED`

---

## Sandbox Container Architecture

Each job gets one Docker sandbox inside DinD. The sandbox clones the repo, agents execute inside it, and all git/GitHub operations happen within. When destroyed, its checkout is deleted; [Data retention](../SECURITY.md#data-retention) lists what outlives it.

```mermaid
graph LR
    subgraph Orchestrator["Orchestrator"]
        AR["agent_runner.py"]
        SM["sandbox_manager.py"]
        IM["image_manager.py"]
    end

    subgraph ProxyNet["sandbox-restricted network (proxies run in DinD)"]
        GP["git-proxy"]
        GHP["github-proxy"]
        AP["auth-proxy<br/>(optional API-key mode)"]
        XP["xai-proxy<br/>(grok bearer)"]
        CP["context-proxy<br/>(watcher log queries, opt-in)"]
    end

    subgraph Sandbox["Sandbox Container (embry0-sandbox)"]
        RN["runner.py"]
        SDK["Agent SDK<br/>query()"]
        SF["safety.py"]
        GIT["github/<br/>git_ops.py"]
    end

    SM -->|"docker run -d<br/>--cap-drop=ALL<br/>--security-opt=no-new-privileges"| Sandbox
    AR -->|"docker exec<br/>JSON lines stdout"| RN
    RN --> SDK
    SDK --> SF
    GIT -->|"git clone/fetch/push<br/>(smart HTTP, job's repo)"| GP
    Sandbox -.->|"read-only, job's repo<br/>(no caller today)"| GHP
    SDK -.->|"Claude API<br/>(credential in env)"| ANT["api.anthropic.com"]
    SDK -.->|"grok models"| XP

    style Sandbox fill:#1a1a2e,color:#fff
    style ProxyNet fill:#1b4332,stroke:#2d6a4f,color:#fff
```

### Container Security

| Control | Implementation |
|---------|---------------|
| Capability drop | `--cap-drop=ALL`, nothing added back. Not configurable: a sandbox profile's `cap_drop` must include `ALL` and its `cap_add` must be empty (#553) |
| Privilege escalation | `--security-opt=no-new-privileges`, Docker's default seccomp and AppArmor. A profile's `security_opt` may hold only `no-new-privileges` (#553) |
| Resource limits | `--memory`, `--cpus`, `--pids-limit` (all configurable) |
| Filesystem | Writable root (read-only disabled — Claude CLI requires writable fs), so `/tmp` and `/workspace` are on it; the `/tmp` tmpfs is mounted only for a read-only root |
| Network | `sandbox-restricted`, plus `sandbox-internet` (NAT egress with the private-range drop, see [Docker Network Segmentation](#docker-network-segmentation)) for the whole job when the profile lists it, as every builtin profile except `qa-jvm` does. A profile's `extra_networks` may name no other network (#553) |
| Image | A profile's `base_image` names an image in embry0's own registry, without a registry host; it is pulled by its digest pin when one is installed (#523, #553) |
| Credentials | Forge tokens are injected by the proxies (see Proxy Services) and never enter the sandbox. **The LLM credential does:** `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY`, and `XAI_API_KEY`, are in the sandbox env, because the Claude CLI reads its credential from there and subscription OAuth stays supported ([ADR 0008](adr/0008-llm-credential-in-sandbox-env.md)). Any code in the sandbox can read them. Only the xAI subscription token stays in `xai-proxy`. |
| Command blocking | Ring 3: 39 regex patterns on shell commands, Bash's and Monitor's (`embry0/safety/patterns.py`), after NFKC normalization, and two rules on the command's parse: a Docker client run, a file named `.env` read (`embry0/safety/command_checks.py`). Ring 2: path rules, applied by the CLI (from its command line) and by embry0's own check in the `PreToolUse` hook and the direct executors. embry0's check parses a shell command as bash does (`embry0/safety/bash_paths.py`), checks the commands an invoked skill runs as the session loaded it, normalizes paths lexically and does not resolve symlinks. Defence in depth: neither binds a program the agent writes and runs |
| Code retention | The checkout is deleted with the container. Job events, saved agent sessions, pre-built QA images and per-repo volumes keep copies until `JOB_LOG_RETENTION_DAYS`, `JOB_LOG_DELETE_AFTER_DAYS`, `AGENT_SESSION_RETENTION_DAYS` and `QA_IMAGE_RETENTION_DAYS` remove them; all four are unset by default ([Data retention](../SECURITY.md#data-retention)) |
| LLM credentials | Resolved by the credential registry for each job and passed to the sandbox env (see the Credentials row above) |
| Ring-3 enforcement | Asserted where the hook runs: the sandbox image builds fail, and `SdkAgentExecutor.run` returns an error before `query()`, if the sandbox's `claude_agent_sdk` does not declare `hooks` or the `PreToolUse` event (`embry0/agents/sdk_support.py`, #497). The orchestrator never runs an agent, so it no longer checks its own SDK. Per-run hook attachment is unconditional — no fall-back. The in-process executor fallback was removed in 2026-04 hardening. |

**Sandbox env surface:** The container env holds the LLM credential (see the Credentials row above), the global and repository environment variables, secrets included, and orchestrator config such as `EMBRY0_GIT_PROXY_URL`. No forge token. The per-sandbox proxy bearer is in files (git's config, the xAI and context-proxy token files), not the env. See [`SECURITY.md`](../SECURITY.md#what-does-not-hold) for what that exposes.

### Skills store and mounts

Skills reach a sandbox as Agent SDK plugins from a store the orchestrator fills ([API](api.md#skills)). The store is the `skills-store` compose volume, mounted at `/skills` in `orchestrator` (read-write) and in `dind` (`:ro`), because the bind mounts below are resolved in the sandbox daemon's namespace. Each source has `/skills/<source_id>/<resolved_sha>/`, a plugin root (`.claude-plugin/plugin.json`, `skills/<name>/SKILL.md`), and `/skills/<source_id>/current`, one line naming the tree sandboxes mount. A sync fills a staging directory beside the tree, renames it into place and rewrites `current`; a failed sync leaves the previous tree and `current` as they were. A sync requested while one of the same source runs is coalesced, not dropped: the running sync runs once more when it finishes, reading the row afresh, so the newest ref or inline content is what ends up published. Older trees stay while a sandbox may mount them: after each publish and at startup, `SandboxManager.gc_skill_trees` reads the mount sources of every container on the sandbox daemon (`docker ps -aq`, then one `docker inspect`), adds the trees of any create still inside `docker run`, and removes only the stale trees outside that set; when the daemon cannot be listed it removes nothing. `SKILLS_STORE_PATH` (default `/skills`) is the orchestrator's path and `SKILLS_STORE_DAEMON_PATH` (default: the same) the daemon's, which under the rootless overlay is the host directory that daemon sees ([configuration](configuration.md)).

**Mounts.** Every sandbox gets `-v /skills/<id>/<sha>:/opt/embry0/skills/<id>:ro` for each enabled source whose `current` tree exists, read at create time; `status` is informational, so a source whose latest re-sync failed keeps its previous tree mounted. A source with no tree on disk is skipped with `skill_source_mount_missing` rather than failing `docker run`, and startup re-syncs every enabled source whose `current` is missing, retrying the ones still missing after 60 s, 300 s and 900 s and then leaving them to an admin. A source that becomes ready after a sandbox was created is not visible to that job. `agent_started` events carry `skill_sources: [<source ids>]`, the sources that sandbox mounted; after an orchestrator restart they are read from the container's own mounts (`docker inspect`), and the current manifest stands in only when that inspect fails (`skill_mounts_inspect_failed`).

**SDK options.** `build_sdk_options` passes `plugins=[{"type": "local", "path": "/opt/embry0/skills/<id>"}]` for each mounted source whose plugin name prefixes at least one skill in the agent's effective list (`<plugin>:<skill>`; a bare name is one of the repository's own skills and selects no plugin), and `skills=<effective list>` as the allowlist. With an empty list it passes no plugins and `skills=None`, so only the target repository's own `.claude/skills` load, unfiltered. A mounted plugin's hooks run for the agents that list its skills, which is how the plugin behaves in Claude Code too. `setting_sources` stays `["project"]`, except for an invocation whose workspace is not its own to trust (`AgentInvocation.workspace_config`, a pull request review that runs nothing, #58), which gets `[]` and the Ring-2 rules as flag settings; it then loads neither the repository's skills nor any other project configuration. `embry0/agents/config_builder.py`, `embry0/agents/invocation.py` and `embry0/sandbox/runner.py` are baked into the sandbox images, so the sandbox images must be rebuilt ([recipe](ops/deploy.md#images-registry-pins-and-rebuilds)) before these options take effect; until then the trees are mounted and unused. The direct xAI executor does not load skills.

**What the orchestrator runs.** A git source is the one place the orchestrator runs git itself, on a public tree an admin pinned. It runs with hooks (`core.hooksPath=/dev/null`), every transport but https (`protocol.allow=never`), redirects, submodules, fsmonitor, and system and global config disabled, no terminal prompt, a throwaway `HOME`, and a 120 s timeout that kills git's whole process group. Before cloning it resolves the url's host and refuses it unless every address is global and not multicast. git is then pinned to the addresses that were checked (`-c http.curloptResolve=<host>:<port>:<address>[,<address>]`), so it never connects to a second DNS answer (rebinding). The checked-out tree loses its `.git`, must stay under 64 MiB and carry at least one `skills/*/SKILL.md`, and a symlink anywhere in it fails the sync. Skill names must match `^[a-z0-9][a-z0-9._-]{0,63}$` and the plugin name `^[a-z0-9][a-z0-9_-]{0,63}$` (the SDK refuses a colon, comma, parenthesis or whitespace), and a plugin name another source already uses as its id or plugin name fails the sync. A `path` source must resolve inside `SKILLS_PATH_ROOT` ([configuration](configuration.md)); with that unset every `path` source is refused. It is copied with links kept as links, so the same check refuses them, and regular files only (a FIFO, device or socket fails the sync), counted against the cap during the copy; files come out `0644` (`0755` when the owner could execute them) and directories `0755`. The copy, the checks, the hash and the publish run off the event loop. One gap remains: an IPv6 answer in the IPv4-compatible or IPv4-translated forms counts as global, so an internal IPv4 address behind one of those prefixes is not refused; NAT64 (`64:ff9b::/96`) is refused, and an IPv4-mapped (`::ffff:`) answer is judged by the IPv4 address it carries. For a git source the size cap is checked on the finished checkout, not during the transfer. Inside the sandbox a plugin's files are in the same trust domain as the target repository's `.claude/` directory: they run as the agent user under the same Ring 2 and Ring 3 enforcement.

### Sandbox Image Management

The `SandboxImageManager` handles image lifecycle inside DinD:

- **Auto-build on startup** — computes SHA256 hash of `Dockerfile.sandbox` and every build-context file it copies or bind-mounts (read from the Dockerfile itself, `embry0/execution/dockerfile_sources.py`), compares with image label `embry0.build-hash`, rebuilds if stale
- **Profile-specific images** — `embry0-sandbox:{profile_name}` extends the base image with additional packages/commands
- **QA sandbox variant** — `embry0-sandbox-qa:latest` is a separate image (built from `infra/Dockerfile.sandbox.qa`) with the superset needed by the QA agent: JDK 21 (Adoptium Temurin), Docker CLI + compose plugin (talks to DinD daemon over TCP+TLS), Chromium + headless-shell pre-installed at `/opt/playwright`, the `playwright-mcp` global binary, the `vibium` CLI pinned at 26.11.16 with Chrome for Testing pre-baked at `/opt/vibium` (the second browser backend — agent-owned cache dir because the vibium daemon chmods its socket dir), and the qa-compose / qa-ready-check helpers in `/usr/local/bin`. Selected by sandbox profile `qa-jvm` — whose `dind_enabled` only asks for the shared Docker daemon: `SandboxManager` mounts the DinD client certs and sets `DOCKER_HOST` only when the repo also holds an admin's Docker access grant (`repos.docker_access`, #522), and refuses the sandbox otherwise, because code holding those certs controls the daemon that runs the credential proxies and every other sandbox — and by `qa-external` — the deployed-target variant that pairs the same browser image with `sandbox-internet` egress and `dind_enabled: false`, for driving an app that runs *outside* the sandbox. DinD NAT egress is by-IP only, so deployments clone `qa-external` and set the profile's `extra_hosts` (hostname → IP, emitted as `--add-host`) to reach Host-header-routed vhosts by name; the `dind` alias stays orchestrator-owned. The Chromium revision is pinned to whatever `@playwright/mcp`'s bundled `playwright-core` expects — installing via the standalone `playwright` package's CLI gives a different revision and breaks MCP launches.
- **Which containers are sandboxes** — both the reaper and the start-up sweep select the `embry0.role=sandbox` label (#620), so a container on the daemon that embry0 did not create is never touched, whatever its name. A sandbox created before the label existed (#616) has none; it is still found when its name starts with `sandbox-` and it was created before 2026-10-10 (`embry0/execution/sandbox_listing.py`).
- **Container reaper** — background task destroys sandbox containers older than 24 hours, **unless the matching job is still active in the DB**. Active-status lookup failures fail closed (the reaper does nothing rather than risk killing live work). The reaper also sweeps DinD-side QA orphans — containers with `com.docker.compose.project=qa_*` OR `embry0.qa_job_id=*` whose owning job is no longer active. It tears a sandbox down through `SandboxManager.destroy`, the one teardown path the start-up sweep and every finished job use, so the proxy unenroll, the egress rules and the bearer release come with it: `destroy` first resolves the short ID `docker ps` prints, or a container name, to the full ID `create` enrolled the sandbox and kept its bearers under. A docker command that times out still reaches the forced `rm`. Each of its three steps (stale sandboxes, QA orphans, paused-job expiry) runs on its own, so one that fails costs only itself that tick.
- **Start-up sweep** — on start, after boot recovery has failed the jobs it could not take back (and left the ones it resumes `running`, #307), the orchestrator destroys the sandbox containers the previous process left behind, **except those of jobs still active in the DB** (the reaper's set: pending, running, awaiting input, paused). A paused or awaiting-input job's checkpoint names its container and the resume reuses it (#484). Without the active set it destroys nothing; the reaper removes true orphans later.

---

## Proxy Services

Six credential-injecting proxies (`git-proxy`, `github-proxy`, `gitlab-proxy`, `auth-proxy`, `xai-proxy`, `context-proxy`) run as **containers inside DinD** on the `sandbox-restricted` network, alongside the two network-plumbing proxies (`minio-proxy`, `presign-proxy`). They are launched by `ProxyManager` at orchestrator startup using the `embry0-proxy:latest` image. Sandboxes resolve them by Docker DNS (`http://git-proxy:9101`, etc.) — not via `host.docker.internal`. The `auth-proxy` only launches in API-key mode (`AUTH_PROXY_ENABLED`, off by default — the SDK normally reads the Claude OAuth token from env); the `xai-proxy` injects the rotating SuperGrok bearer for grok jobs (EMB-45); the `context-proxy` gives watcher analysis agents a mediated, quota'd read-only log-query path (RAV-1140, per-job opt-in enrollment). Every enrollment is **scoped**: `allowed_containers` on the enroll body narrows the sandbox to a list of containers (never wider than the proxy's allowlist; an empty scope refuses the enrollment; a proxy that does not echo the scope is treated as a stale image and the sandbox is unenrolled). A watcher analysis job is scoped to its stack's containers, as names: those the stack's own `context_proxy_container_allowlist` setting names (its exact entries, and each container the tick's lines came from that one of its patterns admits), or, for a stack that names none, the containers its own query returned in that tick; only those the deployment's allowlist admits, and the analysis prompt names exactly these. An analysis job with none gets no tool. Since SH-P4.4 a developer job whose ticket or linked healing case carries log evidence can be enrolled too, scoped to the services the evidence names that belong to **the job's own repository**: the containers its watched stack names in its own `context_proxy_container_allowlist` and the deployment allowlists. The deployment's allowlist alone says which containers an agent may read at all, not whose they are, so evidence naming another repository's container, or a repository whose stack names none, grants nothing. A scope a job carries is a ceiling, never a grant: init and every resume work it out again from the stored stack and the deployment's allowlist (`embry0/services/job_log_access.py`), so a job started again from an old analysis, or a checkpoint written before its stack's list changed, gets no more than its repository's containers then. Results are capped per line and redacted before they are returned — for every enrollment, the watcher's included (#294; `embry0/safety/redaction.py`, with the operator's `LOG_REDACTION_FIELDS`). The developer grant is **off by default** (`DEVELOPER_LOG_TOOL_ENABLED`, an operator opt-in — it lets a code-writing agent read production logs unattended) and the watcher's grant is independent of it. Even when enabled it needs evidence that both names one of the repository's containers AND describes a failure (a signature or sample lines): a case's `deploy_services` alone records which services a deploy touched and is not grounds for log access. A job that resolves no scope logs `developer_log_scope_empty` so an operator can tell "no evidence" from "evidence names a service that has since been renamed". The evidence in the developer and reviewer prompts does not depend on the flag.

Proxies that need outbound internet are also attached to `sandbox-internet`. Since #521 that includes `git-proxy`, which forwards git's smart HTTP to the forge itself.

An additional proxy — the **per-job embry0 API proxy** that exposes CreateIssue / RequestInput / UpdateStatus to agents — is **currently deferred**. `start_embry0_proxy_for_job()` raises `NotImplementedError`, and `WorkflowRegistry.register()` rejects any `pipeline_template` that declares `CreateIssue`, `RequestInput`, or `UpdateStatus` tools at registration time. Until this is implemented, those tools are unavailable to all workflows. Tracked as a follow-up.

**Credential injection via proxies** — git reaches the job's repository only through `git-proxy` (port 9101), which is the sandbox's git remote for it (#521, [ADR 0007](adr/0007-git-proxy-forwards-smart-http.md)). The sandbox's git config rewrites `<forge>/<repo>.git` to `http://git-proxy:9101/git/<repo>.git` and sends the per-sandbox bearer to the proxy in an `http.extraHeader`; `origin` keeps its forge URL. The proxy streams `info/refs`, `git-upload-pack` and `git-receive-pack` to the forge with the forge token in `Authorization` (Basic, as the enrolled username), so the token never enters the sandbox. Its enrollment grant is `allowed_repos` (the job's repository), `git_upstream` (the forge base URL the sandbox clones from) and `git_push`, which only the issue-to-pr sandbox gets, because its developer pushes a branch; QA, onboarding, the volume warmer and the QA image builder only read. With `git_push` comes `git_push_branches` (#559, [ADR 0009](adr/0009-git-proxy-scopes-push-to-the-jobs-branch.md)): the proxy reads each receive-pack command list before the pack (`embry0/execution/proxy/receive_pack.py`) and refuses the whole push, with a per-ref `ng` report git prints and a `git_proxy_push_refused` warning naming the job, when an update names a ref outside those branches or deletes one. `init_node` enrolls the push right with no branch; the first step whose agent holds the `coder` or `docs` role (triage, as seeded, or a later route step) opens `job_push_branch` (the branch state records, else a follow-up's `context.ref`, else the job's own `<shared>-<job id>` name, never the issue's shared name another job may hold) when it starts, for the rest of the job, and a job none of whose steps holds either never opens it (#395, `embry0/workflows/issue_to_pr/step_start.py`, which also stops every process earlier steps left in the sandbox before each step starts); when the developer finds the shared name free and chooses it, `ProxyManager.set_git_push_branches` swaps it in through `PUT /admin/git-push-branches/{sandbox_id}`, and a resume re-derives the branch from the checkpoint once the job opened it (`push_open`). An enrollment with `git_push` and an empty branch list is refused every push (logged at info, `git_proxy_enrollment_no_push_branch_yet`); one with no list at all (an older orchestrator) is refused every push with a warning, and a git-proxy that does not echo the branches (an older image) fails the sandbox's creation like a missing grant. Everything else (another repository, receive-pack without `git_push`, LFS, dumb HTTP, a dot segment or any percent-encoding in the path) is a 403 whose text git prints as `remote: ...`, with a `git_proxy_policy_denied` warning. Another repository's URL is not rewritten at all, so it reaches its forge without a credential. The credential goes only to the host it was enrolled for (`git_proxy_credential_host_mismatch` otherwise), and forge redirects are not followed (`git_proxy_upstream_redirect`). `/git-credentials`, which used to answer the sandbox's credential helper with the token, answers 410 and logs `git_proxy_credentials_refused`. An enrollment without `allowed_repos` (an older orchestrator) is refused every git request, and a git-proxy that does not echo the grant (an older image, which would hand out the token) is unenrolled by `ProxyManager`, which then fails the sandbox's creation (`git_proxy_grant_unconfirmed`). One proxy serves both forges — a job is tied to one repo, so the sandbox's forge is known at enrollment (#166): each sandbox is enrolled with the token the [credential registry](credentials.md) resolves for its repo (repo > owner > host > global > env, where env is the old `GITHUB_TOKEN__<OWNER>` / `GITHUB_TOKEN` and `GITLAB_TOKEN__<GROUP>` / `GITLAB_TOKEN` routing), and the forge payload goes to git-proxy and that forge's API proxy only. No forge token is ever present in the sandbox env. GitLab REST v4 API calls from the sandbox go through the dedicated `gitlab-proxy` (port 9105), which sends PATs as `PRIVATE-TOKEN` and OAuth2 tokens as `Authorization: Bearer` (a PAT presented as Bearer is rejected outright). At startup `git-proxy` launches when any forge credential exists, `github-proxy` when a GitHub one does and `gitlab-proxy` when a GitLab one does — in the registry or the environment; a proxy launched for a registry-only forge has no baked token and serves every request from the enrolled payload. **The forge API proxies are scoped per enrollment (#520):** the enroll body carries `allowed_repos`, the job's repository for the proxy of its forge and `[]` for the other one (and for both when a job has no repository). The proxy forwards only `GET`/`HEAD` on an allowlist of that repository's resources (issues, pull or merge requests with their comments, reviews and files, commits with their checks and statuses, contents, branches, compare, pipelines, labels; the table is in `embry0/execution/proxy/forge_scope.py`). It checks the raw path segment by segment, refuses dot segments, empty segments, backslashes, double encoding and misplaced encoded slashes, and forwards the path it rebuilt from the checked segments. Everything else is a 403 `policy_denied` with a `reason` (`repo_out_of_scope`, `path_not_allowed`, `method_not_allowed`, `malformed_path`, `project_id_not_a_path`, `unscoped_enrollment`) and a `<proxy>_policy_denied` warning. An enrollment without `allowed_repos` is refused everything. The proxy echoes the scope it stored; a proxy that does not (an image older than scoping) is unenrolled again by `ProxyManager` and logs `forge_api_proxy_scope_unconfirmed`. No sandbox-side code calls these proxies today: pull requests, comments and QA reports go through the orchestrator's own forge clients, so the allowlist is read-only by design and a write needs a deliberate rule together with its caller. The auth proxy (port 9100) for Anthropic API keys launches only with `AUTH_PROXY_ENABLED`, and no sandbox consumes it. **The LLM credential is not proxied:** `SandboxManager._inject_llm_env` puts `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY`, and `XAI_API_KEY`, into the sandbox env, because the Claude CLI reads its credential from its environment and subscription OAuth stays supported ([ADR 0008](adr/0008-llm-credential-in-sandbox-env.md)). Any code in the sandbox can read it. Only the xAI subscription token is held by a proxy (`xai-proxy`).

| Proxy | Port | Purpose | Credential Injected |
|-------|------|---------|-------------------|
| auth-proxy | 9100 | Claude API requests (optional API-key mode) | `x-api-key` header |
| git-proxy | 9101 | git smart HTTP (clone, fetch, push) for the job's repository only; push only with `git_push`, to `git_push_branches` only | `Authorization: Basic` on the upstream request (per-owner PAT routing) |
| github-proxy | 9103 | GitHub REST API — read calls on the job's repository only (per-enrollment scope), strict forward-header allowlist | `Authorization: Bearer` header |
| gitlab-proxy | 9105 | GitLab REST v4 API — read calls on the job's project only (per-enrollment scope), strict forward-header allowlist (#166) | `PRIVATE-TOKEN` (PAT) or `Authorization: Bearer` (OAuth2) |
| xai-proxy | 9106 | grok models on `api.x.ai` (EMB-45): reads, `/v1/messages` (and its `count_tokens`) and `/v1/chat/completions`, each call metered | Rotating SuperGrok access token (pushed via `/admin/token`) |
| context-proxy | 9107 | Watcher and developer log drill-down → orchestrator `GET /api/v1/logs/query` (allowlist of exact names or glob patterns for per-release names such as blue/green slots, a pattern admitting plain names only + per-sandbox scope + clamps + per-job quota; every result redacted, #294) | Orchestrator API key (service-scoped) |
| embry0 API Proxy | 9102 (deferred) | embry0 internal API (per-job) | Scoped to current issue/job |
| minio-proxy | 9100 (DinD-side) | QA agent → MinIO PUT/GET via DNS-resolvable name | None — only forwards to host MinIO |
| presign-proxy | 9104 (DinD-side) | QA agent → orchestrator `POST /api/v1/internal/qa/presign` to mint additional URLs at runtime | Per-sandbox bearer (same scheme as the credential proxies) |

> **Per-sandbox bearer authentication.** Each credential proxy validates an
> `Authorization: Bearer <token>` header on every request. Bearers are minted
> by `ProxyManager.enroll_sandbox()` at sandbox-create time (one per sandbox),
> stored in each proxy as `sha256(token)`, and looked up by that hash.
> The forge tokens are never exposed to a sandbox; only sandbox-scoped bearers
> are. (The LLM credential is in the sandbox env, as described above.) Bearers are revoked when
> the sandbox is destroyed (`unenroll_sandbox` — retried, with the TTL below as
> backstop). Enrollment is hardened (RAV-1070, shared
> `execution/proxy/enrollment.py`): every enrollment carries a TTL
> (`PROXY_ENROLL_TTL_SECONDS`, default 24 h), the registry is capacity-capped
> (429 → sandbox creation fails closed), and repeated failed admin-token
> presentations lock the `/admin/*` endpoints for a cooldown window. What a
> proxy keeps per sandbox beside the registry (a repository or container scope,
> the log-query quota, the xAI account) ends with its enrollment: the registry
> clears it when the enrollment is revoked, expires, or is replaced by a new
> enrollment of the same sandbox id or bearer, so it is bounded by the same cap
> (#536).
>
> **A proxy found stopped is recreated** (#626). Nothing restarts a proxy
> container that exits (a crash, an OOM kill), so every admin request to it
> failed until the next orchestrator start. When `docker exec` reports the
> proxy not running or missing, `ProxyManager` recreates it as startup launched
> it, replays the enrollments (each with the expiry it had) and xAI tokens it
> held, refreshes the rules that name proxy addresses
> (`SandboxManager.refresh_proxy_policy`), and sends the request again. Logged
> as `proxy_not_running_recreating` and `proxy_recreated`.
>
> **A resumed sandbox is enrolled again** (#476). The proxies keep enrollments
> in memory, so a paused job loses its bearer after the TTL and whenever the
> orchestrator restarts (the proxies are recreated on every start). Before a
> resume that runs an agent (answers, or `continue_retrying`; not `abandon` or
> `merge_as_is`), `SandboxManager.reenroll` checks the container still runs,
> enrolls it with every proxy under a fresh bearer (the forge account as at
> create, the xAI account the resume's precheck resolved), and rewrites the
> bearer in the sandbox: the xAI token file, git's proxy config, and the
> context-proxy token with the scope saved in the job's state. Nothing stores
> the bearer. A container that is gone or stopped fails the resume with
> `ERR_SANDBOX_GONE` (#475). One that exists but cannot be enrolled (a proxy
> restarting) leaves the job as it was, paused with its sandbox, to resume again.
> One whose env still carries the custom provider's key or a server's address
> (an older release reached the server directly, ADR 0032) has its egress
> closed to every private address and fails the resume with
> `ERR_SANDBOX_ROUTE_RETIRED`: dispatch the job again. Only the env's variable
> names are read.
>
> **Model calls are metered at the proxy.** The xai- and llm-proxy read
> each answer's usage as it streams through (`execution/proxy/metering.py`):
> Anthropic's Messages format, which xAI's compat endpoint also speaks, and
> OpenAI's chat completions, as JSON or as server-sent events. A chat
> completion that streams goes upstream with `stream_options` exactly
> `{"include_usage": true}`, without which its answer carries no usage; a
> stream's usage counts as the answer's only in a chunk that finishes it. The tokens count under the run
> the orchestrator declared for the sandbox (`POST /admin/runs`, ended by
> `DELETE /admin/runs/{run_id}`, which answers its tally); a sandbox never
> names its own run. The declaration names the run's provider and the ids its
> model goes by: the llm-proxy, which carries every chat-completions provider's
> calls (ADR 0033), refuses the sandbox's calls to any other provider while the
> run is current, the xai-proxy refuses them for a run on any provider but xAI,
> and both refuse a call naming another model (`model_not_declared`). `GET /admin/meter` answers every tally the proxy holds,
> cumulative, with the proxy's boot id and each call still in flight at its
> ceiling, so a reader that loses the proxy can still charge those. With the
> settings document's `budget.refuse_calls_outside_runs` (true by default, read
> when a sandbox is enrolled) a metered call from a sandbox with no declared run
> is refused (403, `run_not_declared`); with it false, the call counts in that
> sandbox's unattributed tally.
> Counting fails toward more, never less: an answer that ended whose usage
> cannot be read is charged an estimate from its bytes (two bytes a token,
> above what the providers count for ordinary text), one lost after the request
> may have gone upstream (a timeout, a connect timeout included, or a failure
> past the connect) is charged its ceiling (the request's size as input, its
> output limit, times the answers a chat completion asks for, as output; a request whose
> ceiling is above 10,000,000 tokens is refused), and so is one whose answer
> broke off before its usage was read (the upstream cut it, it could not be
> decoded, the sandbox went away mid-answer): its output is the ceiling's, its
> input what the answer said (else the request's size); a count reported again
> lower never lowers it, and only an error answer is charged nothing. Both
> proxies ask the
> upstream for uncompressed answers and refuse one in an encoding they do not
> decode (anything but gzip or deflate), charging a completion so refused its
> ceiling. The xai-proxy forwards
> no billed call it cannot meter: anything but a read, `/v1/messages`,
> `/v1/messages/count_tokens` and `/v1/chat/completions` is refused (404,
> `xai_proxy_path_refused`). The orchestrator declares each run to the metering proxies its sandbox is
> enrolled with, reads their tallies every 5 seconds into `run_meter` and charges an xAI or local model's run
> from them ([Metering at the proxies](providers.md#metering-at-the-proxies)); a recreated proxy is given
> its runs back after the enrollments. Every admin request (an enrollment, its end, a change of push branches,
> a run declared or ended, a token pushed) carries a number the orchestrator assigns when it decides it, and a
> proxy refuses (409, `stale_request`) one not newer than the last it took for that sandbox or credential, so
> a late or replayed older request never undoes a newer one (`execution/proxy/enrollment.py`). A run's ends are
> numbered when it ends and a token push when its token is fetched (`execution/admin_seq.py`). The numbers start at
> the wall clock; `start()` relaunches every proxy, so a clock that goes back across a restart cannot lock one out,
> and keeping a proxy across restarts would need the counter seeded from what the proxies last took.

**Where the forge tokens come from.** Accounts, bindings, the env fallback, the importer and the use ledger are described in [`docs/credentials.md`](credentials.md). The proxies never read the registry: `ProxyManager.enroll_sandbox(forge=…)` receives the token `CredentialResolver.resolve_forge` chose for the job's repo, so rotating or rebinding a credential takes effect for the next sandbox without restarting anything.

### embry0 API Proxy

> **Status:** Deferred. `start_embry0_proxy_for_job()` raises `NotImplementedError` and `WorkflowRegistry.register()` rejects any `pipeline_template` that declares `CreateIssue`/`RequestInput`/`UpdateStatus` tools. Until this is implemented, those tools are unavailable to all workflows. The table below describes the intended interface; tracked as a follow-up.

Gives sandbox agents controlled access to embry0's own API, scoped to the current job's issue:

| Tool | Endpoint | Used By |
|------|----------|---------|
| `CreateIssue` | `POST /create-issue` | Triage (split), Developer (scope expansion) |
| `RequestInput` | `POST /request-input` | Any agent — triggers `interrupt()` |
| `UpdateStatus` | `POST /update-status` | Any agent — activity feed update |

---

## Context Injection

Agents receive injectable context at two levels, configurable via API:

| Level | Purpose | Example |
|-------|---------|---------|
| System prompt | Coding standards, architecture guidelines, team conventions | "Use TypeScript strict mode. Follow hexagonal architecture." |
| Assistant prompt | Issue-specific instructions, prior context, exploration hints | "The auth module was refactored last week — see PR #142." |

Context scopes (merged in order, later overrides earlier):

| Scope | Config via | Applies to |
|-------|-----------|------------|
| Global | `PUT /api/v1/config/context` | All jobs |
| Per-repo | `PUT /api/v1/config/context/repos/{repo}` | All jobs for that repo |
| Per-job | `POST /api/v1/jobs` body | Single job |

---

## API Structure

Three-level API: issues (domain), jobs (execution), graph engine (low-level). Plus configuration, streaming, and webhooks.

```mermaid
graph TB
    subgraph Domain["Issues & Jobs"]
        ISS["/issues — CRUD, triage, sync, activity,<br/>inputs answer/skip"]
        JOB["/jobs — create/list/get/cancel/resume,<br/>inputs answer, events-token,<br/>logs/events, qa/services"]
        DLV["/deliverables — typed job outputs"]
        QUE["/queue"]
        STA["/stats"]
        TRC["/traces"]
        LOG["/logs/query — Loki log proxy"]
    end

    subgraph QA["QA"]
        QAD["/qa/runs — dashboard, SSE events<br/>(+ scoped events-token)"]
        QAA["/qa artifacts / images / config / admin"]
        IQA["/internal/qa/presign<br/>(per-sandbox bearer)"]
    end

    subgraph Auth["Auth & Identity (RAV-1056/1069)"]
        AS["/auth/* — Auth0 SSO session"]
        US["/users — admin: disable, force-logout"]
        AK["/api-keys — per-user + service keys<br/>(read < operate < admin)"]
        AUD["/audit — admins all rows;<br/>others own rows"]
    end

    subgraph Configuration
        BG["/config/settings · /config/context ·<br/>/config/provider · /config/integrations"]
        SP["/sandbox-profiles · /pipeline-templates ·<br/>/agents · /repos/{repo}/-/preferences ·<br/>/environments"]
    end

    subgraph Ingress["Webhooks & Callbacks (rate-limited per IP, HMAC/secret-verified)"]
        WH["POST /webhook — GitHub"]
        WL["POST /webhook/linear — Linear"]
        TC["POST /telegram/callback"]
        TM["POST /teams/messages — Bot Framework JWT"]
    end

    subgraph Streaming
        WSK["WS /ws/jobs/{id}/events<br/>(job-scoped token subprotocol,<br/>?event_types= filter, ?since_seq= replay)"]
    end
```

**Endpoint notes:**

- `GET /api/v1/sandboxes/active` — lists live sandbox containers (ops visibility).
- `POST /api/v1/jobs` — accepts `agent_models` (per-agent model override), `job_kind`, and an optional `context` object for repo-less jobs.
- `GET /api/v1/jobs/{id}` — response includes `cost_breakdown` (per-agent aggregated cost/duration/tools) and `current_stage`.
- `POST /api/v1/jobs/{id}/events-token` — mints the short-lived job-scoped WS token (RAV-1070); the raw API key never rides the WS handshake.
- `POST /api/v1/jobs/{id}/qa/log-stream-token` — mints the short-lived job-scoped token the dashboard's live QA log tail (an EventSource, which cannot send a header) passes as `?token=` to `GET /api/v1/jobs/{id}/artifacts/logs/{service}?follow=true` (#634).
- `GET /api/v1/jobs/{id}/logs/events` — one page of the persisted pipeline events, oldest first, each with its `event_seq`; `?since_seq=` and `?limit=` (default 500, at most 1000) page it, and the response's `next_since_seq` and `has_more` say where to continue (#203).
- `GET /api/v1/qa/runs/{job_id}` — a QA run is addressed by the id of the job that ran it (there is no `?job_id=` filter on `/qa/runs`); `GET /api/v1/qa/runs/{job_id}/apps/{app}` returns one app's result, and `GET /api/v1/qa/repos/{owner}/{repo}/runs` lists a repository's runs, newest first.
- `GET/PUT/DELETE /api/v1/repos/{owner}/{repo}/-/preferences` (Plan K) — per-repo preferences override triage (see Triage Decision note below).
- `CRUD /api/v1/environments` (Plan J) — global + per-repo environment variables with Fernet-encrypted secrets (see Environment Variable Storage below).
- Auth model: master `API_KEY` or scoped `emb_` keys (Bearer), Auth0 SSO session cookies on the public origin, per-principal rate limiting; see [sso.md](sso.md) and the audit/API-key routers.

---

## Observability

`GET /metrics` (port 8000) serves Prometheus metrics: generic HTTP metrics
from `prometheus-fastapi-instrumentator`, the process/platform/GC collectors,
and the self-healing-loop metrics (#285) — watcher tick outcomes and liveness,
healing-case funnel and bypass rate, job outcomes by pipeline and error
category, spend, reconciler decisions, and runner/infra bug counters. One
`CollectorRegistry` per app; `embry0/metrics/` holds the facade, and producers
take an injected `LoopMetrics` rather than importing `prometheus_client`.

DB-backed gauges are read on scrape behind a 30 s cache with a hard 2 s
deadline, so a slow or dead Postgres can neither fail nor stall a scrape.
Metrics are an optional subsystem: if they fail to install, the API still
starts without `/metrics`.

The endpoint is LAN-only by topology — nginx proxies no `/metrics` location
and the webhooks tunnel admits only the two webhook paths. Your Prometheus
scrapes `embry0-orchestrator:8000` over the `embry0_backend` network.

**Metric-name contract, exposure and PromQL conventions: [ops/metrics.md](ops/metrics.md).**

---

## Storage

PostgreSQL serves dual duty: application data and LangGraph checkpoints.

```mermaid
erDiagram
    issues {
        string id PK
        string title
        string body
        string status "open|triaging|in_progress|awaiting_input|paused|closed|cancelled"
        string priority "critical|high|medium|low"
        json labels
        string repo "owner/name"
        string parent_issue_id FK "self-referencing"
        string tracker "github|gitlab|linear — null for dashboard/API issues (#161)"
        string tracker_key "GitHub number / GitLab iid (digits), Linear ENG-123"
        string tracker_url
        string tracker_native_id "Linear UUID; null otherwise"
        bool github_sync_enabled "outbound push feature flag, not a tracker ref"
        json notification_channels
        string created_by "user|webhook|triage_agent"
        timestamp created_at
        timestamp updated_at
    }

    issue_inputs {
        string id PK
        string issue_id FK "nullable — issue-less jobs (EMB-43)"
        string job_id FK
        string asking_node "triage|developer|review"
        string question
        string importance "blocking|auto_answerable"
        string auto_answer
        string answer "overrides auto_answer when both set (RAV-1059)"
        string answered_by "session email | key:<name> | telegram:* | github:*"
        int telegram_message_id
        string status "pending|auto_answered|answered|skipped"
        string skipped_by
        timestamp skipped_at
        timestamp created_at
        timestamp answered_at
    }

    jobs {
        string job_id PK
        string status "pending|running|completed|failed|cancelled|awaiting_input|paused|expired|pr_merged|pr_closed"
        string delivery_state "none|pr_open|merged|closed — what became of the PR, independent of status (#280)"
        timestamp delivery_state_at "the forge's time of that state; NULL = derived from status, unconfirmed"
        string error_code "an ErrorCode value — see Failure Classification"
        string trace_id "trc-<12hex> — grep key for the full job timeline"
        string repo "nullable — repo-less jobs (RAV-599)"
        string task
        int issue_number
        string issue_id FK
        string job_kind "code|research|analysis|ops|... (RAV-601)"
        json context "workspace context for repo-less jobs (RAV-599)"
        string current_stage "live pipeline stage"
        string pipeline_template
        json pipeline_config
        float total_cost_usd
        float budget_overrun_usd
        string pr_url
        string error_message
        timestamp created_at
        timestamp started_at
        timestamp finished_at
        timestamp updated_at
    }

    traces {
        string trace_id PK
        string job_id FK
        string agent_type
        string model
        float cost_usd
        int duration_ms
        json tools_called
        string result_summary
    }

    pipeline_templates {
        string id PK
        string name
        string description
        json graph_definition
        string sandbox_profile
        timestamp created_at
        timestamp updated_at
    }

    agent_definitions {
        string type PK
        string description
        string model
        json tools
        json skills
        text system_prompt
        bool is_builtin
    }

    context_config {
        string id PK
        string scope "global|repo"
        string repo "nullable"
        text system_context
        text assistant_context
        timestamp updated_at
    }

    budget_config {
        string id PK
        float max_budget_per_job_usd
        float daily_cap_usd
        float monthly_cap_usd
        int rate_limit_per_author_per_hour
        string overrun_mode "soft|hard"
        timestamp updated_at
    }

    sandbox_profiles {
        string name PK
        string base_image
        json additional_packages
        json setup_commands
        string memory
        string cpus
        int pids_limit
        json cap_drop
        json cap_add
        json security_opt
        int agent_timeout_seconds
        int container_timeout_seconds
    }

    audit_log {
        bigint id PK
        string action
        string actor
        json details
        string issue_id "nullable"
        string trace_id "nullable — same trace_id stamped on jobs row"
        timestamp created_at
    }

    repo_preferences {
        string repo PK "owner/name"
        string sandbox_profile "override of triage decision"
        timestamp created_at
        timestamp updated_at
    }

    global_environment {
        string key PK
        string value "plaintext OR Fernet-encrypted (see type)"
        string type "plain|secret"
        timestamp updated_at
    }

    repo_environment {
        string repo PK "owner/name — composite with key"
        string key PK
        string value "plaintext OR Fernet-encrypted (see type)"
        string type "plain|secret"
        timestamp updated_at
    }

    users {
        string id PK
        string email
        string tier "read|operator|admin (login-time cache of Auth0 roles)"
        bool disabled
        int session_epoch "bump = force logout"
        timestamp created_at
    }

    api_keys {
        string id PK
        string user_id FK "nullable — unowned service keys"
        string name
        string prefix "emb_..."
        string token_hash "sha256 at rest, show-once"
        string scope "read|operate|admin"
        timestamp expires_at
        timestamp revoked_at
        timestamp last_used_at
    }

    deliverables {
        string id PK
        string job_id FK
        string kind "pr|report|analysis|... (RAV-603)"
        json payload
        timestamp created_at
    }

    agent_sessions {
        string job_id PK "composite with agent"
        string agent PK
        json session_state "conversation resume continuity"
    }

    job_logs {
        bigint id PK "BIGSERIAL — doubles as the WS event_seq"
        string job_id FK
        string agent_id
        string stream
        text text "JSON event payloads"
    }

    watcher_runs {
        string id PK
        string status
        json findings "log-watcher tick audit trail (RAV-657)"
        string repo "which watched stack this tick was for (#378)"
        string tracker "linear | github | gitlab — where its draft was filed"
        string tracker_key "the filed ticket: ENG-123, or a bare issue number"
        timestamp created_at
    }

    healing_cases {
        string id PK
        string repo
        string origin "watcher | human | webhook | alert | ci (validated in code)"
        string stage "detected → … → closed (services/healing/lifecycle.py)"
        string resolution_path "embry0 | out_of_band | cancelled | non_code | self_resolved | abandoned"
        string severity
        string fixability "code | configuration | access | external: what would fix it (#957)"
        string action_needed "the step a person takes when code would not"
        int occurrence_count "its own recurrences; an open watcher case reads log_signatures instead (#956)"
        string signature_id "FK-ready for log_signatures (#289)"
        string signature_source "evidence | named | fallback: how the watcher chose signature_id (#657, #975)"
        string watcher_run_id FK
        string tracker_key "with tracker + tracker_url; one OPEN case per ticket"
        string issue_id FK
        string merge_sha
        string deploy_sha "first deploy carrying the merge; with deploy_marker_at + deploy_services"
        string healed_verdict "pending | healed | not_healed | inconclusive | regressed"
        string parent_case_id FK "the closed case this one follows"
        string caused_regression_case_id FK
    }

    healing_case_jobs {
        string case_id PK
        string job_id PK
    }

    healing_case_prs {
        bigint id PK
        string case_id FK
        string url UK
        int number
        string head_sha "guarded by head_sha_at"
        string state "open | merged | closed"
        string merge_sha
        string job_id FK
    }

    healing_case_events {
        bigint id PK
        string case_id FK
        string event
        string event_key "idempotency key, unique per case"
        string from_stage
        string to_stage
        json detail "detail.updates = the exact column change"
    }

    watcher_known_patterns {
        string id PK
        string fingerprint
        text rationale "known-benign registry (RAV-1138)"
    }

    integration_config {
        string id PK
        string github_token_hint
        string webhook_notify_url "outbound events (RAV-1052)"
        string webhook_notify_secret
    }

    provider_config {
        string id PK
        string provider_mode
        string model_light
        string model_medium
        string model_heavy
    }

    qa_app_results {
        string id PK
        string job_id FK
        string app
        string status "passed|failed|inconclusive"
        json raw_result "acceptance_results per criterion"
        json boot_phase
    }

    qa_run_metadata {
        string job_id PK
        string head_sha
        json affected_set
        json conditional_groups
    }

    qa_image_tags {
        string repo PK
        string tag "pre-baked sandbox image registry"
    }

    qa_volume_state {
        string repo PK "composite with scope"
        string scope
        json warmth "shared-volume warmth tracking"
    }

    issues ||--o{ jobs : "spawns"
    issues ||--o{ issue_inputs : "has questions"
    issues ||--o{ issues : "parent/child"
    jobs ||--o{ traces : "has"
    jobs ||--o{ issue_inputs : "produced by"
    sandbox_profiles ||--o{ pipeline_templates : "referenced by"
    repo_preferences ||--o{ jobs : "may override triage for"
    jobs ||--o{ deliverables : "produces"
    jobs ||--o{ job_logs : "streams"
    jobs ||--o{ agent_sessions : "per-agent state"
    jobs ||--o{ qa_app_results : "per-app QA outcomes"
    users ||--o{ api_keys : "owns (nullable)"
    watcher_runs ||--o| healing_cases : "proposal opens"
    issues ||--o{ healing_cases : "accepted as"
    healing_cases ||--o{ healing_case_jobs : "fix attempts"
    jobs ||--o{ healing_case_jobs : "linked to"
    healing_cases ||--o{ healing_case_prs : "every PR it had"
    jobs ||--o{ healing_case_prs : "opened"
    healing_cases ||--o{ healing_case_events : "history"
    healing_cases ||--o{ healing_cases : "regression of"
```

LangGraph checkpoint tables (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`) are managed by `langgraph-checkpoint-postgres` and provide pause/resume, time-travel debugging, and state inspection.

### Skill Storage

Two tables, both from migration 101; the trees themselves live in the skills store ([Skills store and mounts](#skills-store-and-mounts)), not in Postgres.

| Table | Holds |
|---|---|
| `skill_sources` | One row per source (`git`, `path` or `inline`): url and requested `ref`, the `resolved_sha` the store holds, the `plugin_name` that prefixes its skill names, the `skills` catalog read at sync, `status` (`pending`, `ready`, `error`) with the redacted `error`, `enabled`, `is_builtin`, and `credential_id`, reserved and always null |
| `inline_skills` | SKILL.md documents written through the API (`name`, `description`, `body`), rendered into the builtin `local` source |

### Environment Variable Storage (Plan J)

Per-repo and global environment variables are stored in `global_environment` / `repo_environment`. Variables of type `secret` are Fernet-encrypted at rest using a key derived from `ENVIRONMENT_SECRET_KEY` via PBKDF2-HMAC-SHA256. Responses mask secret values (`****`); a separate `/reveal` endpoint returns plaintext and emits an `environment.secret_revealed` audit event.

Reserved keys (`EMBRY0_GIT_PROXY_URL`, `EMBRY0_CONTEXT_PROXY_URL`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `XAI_API_KEY`, `GITHUB_TOKEN`) — matched case-insensitively, plus reserved prefixes — are blocked at the API layer and again at sandbox injection time to prevent users from hijacking orchestrator-injected infrastructure variables. In production the orchestrator **refuses to start** without `ENVIRONMENT_SECRET_KEY`; only `auth_dev_mode` tolerates a missing key (ephemeral per-process key, CRITICAL log). The key is rotatable without orphaning stored secrets (RAV-1070): move the old key into `ENVIRONMENT_SECRET_KEYS_OLD` (comma-separated, newest first), set a fresh `ENVIRONMENT_SECRET_KEY`, and restart — decryption tries all listed keys (MultiFernet) while encryption always uses the current one. A ciphertext no listed key can open surfaces as `secret_decryption_failed` on the next job that needs it.

### ID Prefix Conventions

All primary keys and correlation IDs follow a `<type>-<12-char-hex>` format:

| Prefix | Column | Table | Notes |
|--------|--------|-------|-------|
| `job-` | `job_id` | `jobs` | Primary key; generated by `JobsRepository` |
| `issue-` | `id` | `issues` | Primary key; generated by `IssuesRepository` |
| `trc-` | `trace_id` | `traces` | Primary key; generated by `TracesRepository` |
| `trc-` | `trace_id` | `jobs`, `audit_log` | Cross-span correlation key; generated by `IssueExecutor` |

Note: `traces.trace_id` and `jobs.trace_id` / `audit_log.trace_id` share the `trc-` prefix but are distinct concepts. A `traces` row captures one agent's telemetry; the correlation `trace_id` groups all agents across a full issue execution. They are never joined on this column.

### Migrations Reference

The migration runner (`embry0/storage/migrations/runner.py`) applies these idempotently, in order, on orchestrator startup.

The whole pass is serialised across processes by a session-level Postgres advisory lock (`MIGRATIONS_ADVISORY_LOCK_KEY`, ASCII `embry0`), taken before the ledger table is even created and released in a `finally` (#249). A second orchestrator — rolling restart, a second stack on a shared Postgres, a multi-replica deployment — blocks on the lock, then re-reads the applied set and finds nothing to do. The lock is session- rather than transaction-scoped so each migration keeps its own transaction: a failure rolls back only that entry, and the next startup resumes from the ledger instead of replaying. Advisory-lock keys are database-wide, so any new advisory lock in embry0 must pick a different key and be registered in the runner's header.

| # | Description | Tables/Columns |
|---|---|---|
| 1 | Initial schema | `jobs`, `traces`, `audit_log`, `job_logs` |
| 2 | Agent definitions, integration config, provider config | `agent_definitions`, `integration_config`, `provider_config` |
| 3 | Pipeline templates description column | `pipeline_templates.description` |
| 4 | Issues table + issue_id FK on jobs | `issues`, `audit_log.issue_id` |
| 5 | Human-in-the-loop questions | `issue_inputs` |
| 6 | Remove validator/output agents, rename reviewer → review | `agent_definitions` seed |
| 7 | Add updated_at to jobs | `jobs.updated_at` + trigger |
| 8 | Add error_code to jobs | `jobs.error_code` |
| 9 | Add trace_id threading | `jobs.trace_id`, `audit_log.trace_id` |
| 10 | Environment variables with encryption | `global_environment`, `repo_environment` |
| 11 | Per-repo preferences | `repo_preferences` |
| 12 | Pluggable agent execution modes | `repo_preferences.execution_mode`, `agent_definitions.execution_mode` |
| 13 | Drop untouched seed rows for provider/integration config | `provider_config`, `integration_config` |
| 14 | Bump default developer agent model to claude-opus-4-7 | `agent_definitions` seed |
| 15 | FK ON DELETE policies — CASCADE / SET NULL | All FK constraints |
| 16 | Performance indexes — GIN + composite | `issues`, `job_logs`, `traces` |
| 17 | Unify trace_id prefix from `trace-` to `trc-` | `traces.trace_id` |
| 18 | Sandbox profile QA fields | `sandbox_profiles.{base_image, additional_packages, additional_commands, env_vars}` for Phase 0 QA foundation |
| 19 | Env var scope (app vs qa) | `global_environment.scope`, `repo_environment.scope` (`app`/`qa`); QA scope only injected when QA pipeline runs |
| 20 | Agent definitions MCP servers | `agent_definitions.mcp_servers` (JSONB) — lets the QA agent declare its browser-backend MCP server in the seed |
| 21 | notification_channels JSONB column (which channels get agent questions) | `issues` |
| 22 | add skipped_by/skipped_at audit columns for /skip directive | `issue_inputs` |
| 23 | per-(job, agent) conversation state for resume continuity | `agent_sessions` |
| 24 | per-app QA outcomes for multi-app monorepo runs | `qa_app_results` |
| 25 | extend status CHECK to include 'inconclusive' | `qa_app_results` |
| 26 | pre-baked sandbox image registry per repo | `qa_image_tags` |
| 27 | shared-volume warmth tracking per (repo, scope) | `qa_volume_state` |
| 28 | boot_phase JSONB for per-sub-task boot drilldown | `qa_app_results` |
| 29 | affected-set + diff snapshot per QA run | `qa_run_metadata` |
| 30 | recast legacy JSON-string-scalar JSONB rows to real JSONB objects | — |
| 31 | per-repo dashboard-set provider config | `qa_workspace_provider_overrides` |
| 32 | head_sha column for flake-heatmap aggregation | `qa_run_metadata` |
| 33 | is_builtin flag for canonical seed pipelines | `pipeline_templates` |
| 34 | make repo nullable + add context JSONB for non-code jobs | `jobs` |
| 35 | current_stage column for live pipeline-stage surfacing | `jobs` |
| 36 | extra_hosts for deployed-target QA (EMB-28) | `sandbox_profiles` |
| 37 | conditional_groups for relevance-gated criteria (EMB-39) | `qa_run_metadata` |
| 38 | per-run token usage columns (EMB-35) | `traces` |
| 39 | nullable issue_id for issue-less jobs (EMB-43) | `issue_inputs` |
| 40 | linear_identifier + linear_issue_id for the Linear trigger (EMB-47) | `issues` |
| 41 | per-repo git author identity override (EMB-51) | `repo_preferences` |
| 42 | jobs.job_kind + pipeline_templates.default_for_kind (RAV-601) | — |
| 43 | typed job outputs beyond the PR (RAV-603) | `deliverables` |
| 44 | audit trail for the log-watcher/proposer (RAV-657) | `watcher_runs` |
| 45 | outbound notification webhook url + secret (RAV-1052) | `integration_config` |
| 46 | audit trail for the post-merge auto-deployer (RAV-658) | `deploy_runs` |
| 47 | the RAV-658 auto-deployer is removed | `drop deploy_runs` |
| 48 | verdict rationale + known-benign pattern registry (RAV-1138) | `watcher briefing pack` |
| 49 | SSO identity mirror + session control (RAV-1056 Phase A) | `users table` |
| 50 | per-user + service API keys (RAV-1056 Phase B) | `api_keys table` |
| 51 | actor/action filters (RAV-1056 Phase C) | `audit_log read-path indexes` |
| 52 | repos registry + DB-native qa.yaml store (RAV-1251) | `repos`, `repo_qa_configs` |
| 53 | DB-native dev-check contract (RAV-1254) | `repo_preferences` |
| 54 | per-model enablement (RAV-1297) | `provider_config.disabled_models` |
| 55 | remove zombie agent rows resurrected by the ledger rename (RAV-1288) | `agent_definitions` |
| 56 | override channel retired (RAV-1300; supersedes 31) | `drop qa_workspace_provider_overrides` |
| 57 | bump builtin agent models to the Claude 5 family | `agent_definitions` |
| 58 | Linear credentials Settings-manageable (#157) | `integration_config` |
| 59 | forge discriminator on repos (#162) | `repos.forge` |
| 60 | generic tracker reference columns (#165) | `issues.tracker*` |
| 61 | fold github_*/linear_* refs onto the generic columns (#161) | `issues` backfill + drops |
| 62 | which GitHub comment rendered each question (#253) | `issue_inputs.github_comment_id`, `.github_comment_seq` |
| 63 | the actor that triggered a job (#246) | `jobs.dispatched_by` |
| 64 | the repo's integration branch (Spec 1A §3.7) | `repo_preferences.base_branch` |
| 65 | no-op since #527 (it once rewrote one deployment's stored URLs after a repo rename, #277; renames are now `REPO_RENAMES`) | none |
| 66 | watcher tick diagnostics: degraded briefing, analysis retry + cost, window gap, line cap (#288) | `watcher_runs.briefing_failures`, `.retried_job_id`, `.analysis_cost_usd`, `.unanalysed_seconds`, `.log_lines_truncated` |
| 67 | tracker dispatch ledgers: once-per-reason "not dispatched" ticket comments, and dispatch failures for the reconciler's backoff (#284) | `tracker_dispatch_notices`, `tracker_dispatch_failures` |
| 68 | release a watcher cap slot without erasing the ticket id (#278) | `watcher_runs.released_at` |
| 69 | healing-case lifecycle ledger (#278) | `healing_cases`, `healing_case_jobs`, `healing_case_prs`, `healing_case_events` |
| 70 | a watcher tick leaves a trace when it starts, so restarts schedule from it (#335) | `watcher_tick_attempts` |
| 71 | per-run failure record; data-only backfill of unambiguous historical `jobs.error_code` values, `updated_at` preserved (#281) | `traces.error_code`, `traces.stderr_tail` |
| 72 | verification: per-repo test-gate/tier config + one durable result per job (#298, #299) | `repo_preferences.verification`, `job_verifications` |
| 73 | what became of a job's pull request, apart from how the job ended (#279, #280) | `jobs.delivery_state` (`none`/`pr_open`/`merged`/`closed`, seeded from `status` + `pr_url`), `jobs.delivery_state_at` (the forge's time; `jobs.updated_at` preserved) |
| 74 | bound the analyses a full draft cap no longer bounds (#283) | `watcher_runs.analysed_under_full_cap` |
| 75 | pre-built QA image base digest; exactly one active image per repo — deactivates all but the newest active row per repo, deletes nothing (#334) | `qa_image_tags.base_image`, `.base_image_digest`, `ck_qa_image_tags_base_pair`, `uq_qa_image_tags_one_active_per_repo` |
| 76 | deterministic log clustering memory: one row per (signature, repo) behind "is this new?" and "is this getting worse?" (#289) | `log_signatures`, `idx_log_signatures_repo_last_seen`, `idx_log_signatures_repo_count` |
| 77 | the daily digest is sent once per UTC day: the sender claims the day before it sends and keeps what it sent | `digest_deliveries` |
| 78 | "merge this PR?" from the chat: one row per ask, pinned to the PR's head sha; the `merge` API key scope | `merge_approvals`, `uq_merge_approvals_one_pending_per_pr`, `idx_merge_approvals_job`, `api_keys_scope_check` (admits `merge`) |
| 79 | the ask is posted once the PR's CI settles and retires itself: `closed` when the PR is merged or closed on the forge, `expired` when left untouched | `merge_approvals.posted_at`, `merge_approvals_status_check` (adds `closed`, `expired`), `idx_merge_approvals_pending_posted` |
| 80 | data-only: unwrap the double-encoded JSON `ask` strings 78 and 79 wrote; idempotent | `merge_approvals.ask` |
| 81 | data-only: the same unwrap for the digest payload and the clustering sample lines (#382) | `digest_deliveries.payload`, `log_signatures.sample_lines` |
| 82 | watcher runs, known patterns and tick attempts are scoped to a stack, the ticket columns are tracker-neutral, and one open healing case per tracker ticket (#378, #317) | `watcher_runs.{repo, tracker, tracker_key, tracker_url}` (drops `linear_issue_identifier`), `idx_watcher_runs_repo_created`, `watcher_known_patterns` pkey `(fingerprint, repo)`, `watcher_tick_attempts.repo` as pkey (drops `id`), `idx_healing_cases_open_tracker` |
| 83 | what embry0 watches, one row per stack: its LogQL, where findings are filed, and the settings that differ from the global defaults (#378, #297) | `watcher_stacks` |
| 84 | a case accepted, attempted and given up closes as `abandoned` (#410) | `healing_cases_resolution_path_check` |
| 85 | data-only: stamp `released_at` from `accepted_at` on drafts a human already accepted (#415) | `watcher_runs.released_at` |
| 86 | credential registry: the accounts embry0 acts as, which one a repo, owner, host or the deployment uses per role, and the per-job ledger (spec 2026-09-29) | `credentials`, `credential_bindings`, `credential_bindings_single`, `credential_uses`, `credential_uses_job`, `credential_uses_cred` |
| 87 | the shared Docker daemon is an admin grant per repo; a repo already on a `dind_enabled` profile keeps it (#522) | `repos.docker_access` |
| 88 | per-key repository allowlist: NULL is any repository, an empty array is refused | `api_keys.allowed_repos`, `api_keys_allowed_repos_not_empty` |
| 89 | data-only: `finished_at` for terminal rows written without one, from `updated_at`, with the `updated_at` trigger disabled for the pass (#345) | `jobs.finished_at` |
| 90 | data-only: drop per-job volume rows whose job has ended or has no jobs row (#328) | `qa_volume_state` |
| 91 | drop the per-template model map nothing read (#468) | `pipeline_templates.agent_models` (dropped) |
| 92 | a restart recovers jobs instead of failing them (#307) | `jobs.interrupted_at`, `jobs.resume_attempts`, `jobs.launch` |
| 93 | drop the QA trace URL column nothing set (#644) | `qa_app_results.trace_url` (dropped) |
| 94 | how the watcher chose a case's signature: the proposal's own evidence, or the loudest cluster as the fallback (#657) | `healing_cases.signature_source` |
| 95 | job_logs correlation columns lifted out of the JSON; a trace row is written at run start as `running` (#36) | `job_logs.{run_id, node, event_type}` (drops `agent_id`), `idx_job_logs_job_event_type`, `idx_job_logs_run_id` |
| 96 | review a pull request when it is ready: one row per review a trigger asked for, deduped on `trigger_key` (#30) | `repo_preferences.pr_review`, `pr_reviews`, `idx_pr_reviews_trigger_key`, `idx_pr_reviews_repo_number` |
| 97 | the forge owners embry0 maintains as a whole: forge, the credential it acts with and the probed `access` (ADR 0010) | `organizations` |
| 98 | what discovery found under an owner: one fact row per repository, replaced on every run, plus the runs ledger (ADR 0010) | `org_repo_facts`, `idx_org_repo_facts_owner`, `org_discovery_runs`, `idx_org_discovery_runs_owner` |
| 99 | what embry0 still needs to maintain an owner, keyed by (owner, kind, signature) so an answer survives rediscovery (ADR 0011) | `org_needs`, `idx_org_needs_owner`, `org_needs_synced` |
| 100 | the machines that run the code, which repositories run on each, and the `tailnet_api_key` credential kind (ADR 0013) | `hosts`, `hosts_name_unique`, `repo_hosts`, `idx_repo_hosts_host`, `credentials.metadata`, `credentials_kind_check`, `credentials_provider_check`, `credential_bindings_role_check` |
| 101 | agent identity (`display_name`, `avatar`, `color`, `tagline`, with the builtins' values written for rows still at the defaults), skill sources and inline skills | `agent_definitions.{display_name, avatar, color, tagline}`, `skill_sources`, `inline_skills` |
| 102 | an owner's versioned standards and each repository's place under them: one active version per owner and kind, superseded versions as history (ADR 0014) | `standards`, `standards_one_active`, `repo_standard_state`, `idx_repo_standard_state_owner`, `idx_repo_standard_state_audit_job` |
| 103 | `credentials.provider` takes the OpenAI-compatible LLM providers (openai, openrouter, google, groq, deepseek, custom; ADR 0018) | `credentials_provider_check` |
| 104 | every change to a repository's stored test setup and preferences, newest 100 per repo and surface, outliving the repository (ADR 0019) | `repo_config_revisions`, `idx_repo_config_revisions_repo` |
| 105 | agent-proposed test setups a person applies, one running or pending proposal per repository (ADR 0019) | `repo_setup_proposals`, `idx_repo_setup_proposals_repo`, `uq_repo_setup_proposals_live` |
| 106 | the eight specialist agents' identity (`display_name`, `avatar`, `color`, `tagline`) written for rows still at the defaults, as 101 did for the core agents | `agent_definitions` rows |
| 107 | each run's tool calls by the skill they train, keyed `kind:skill`, for progression (spec 2026-10-24) | `traces.skill_actions` |
| 108 | owner proposals: each repository's owners, every answer an owner gives a proposal, and the `propose` key scope (spec 2026-10-24) | `repo_preferences.owners`, `proposal_decisions`, `idx_proposal_decisions_proposal`, `api_keys_scope_check` |
| 109 | the area of a monorepo a job's pull request changes, from the repository's areas (spec 2026-10-25) | `jobs.area` |
| 110 | leads: work embry0 finds by itself (backlog tickets, failing CI on the default branch, dependency and code-scanning alerts, flaky checks, unanswered review threads), upserted by the finders and marked gone, never deleted; the proposal answer kinds widen to match (spec 2026-10-25) | `leads`, `idx_leads_state_repo_kind`, `proposal_decisions_kind_check` |
| 111 | what the last analysis found in each log signature, for the watcher's novelty gate (spec 2026-10-25) | `log_signatures.analysed_at`, `analysed_verdict`, `analysed_count` |
| 112 | the player's evaluation of a finished quest: a rating, what they did with the work and the follow-up a send-back started (the world, spec 2026-10-25) | `job_ratings` |
| 113 | provider fallback: the models, in order, an agent runs on when its own model's provider has no usable account (`[]` is off), and on each run's trace what a fallback model stood in for (spec 2026-10-25) | `provider_config.fallback_models`, `traces.fallback` |
| 114 | provider_catalogs: OpenRouter's live model list, every model with tool calling at its own price; a failed refresh keeps the last good list (docs/providers.md) | `provider_catalogs` |
| 115 | local models: how many agent runs the operator's own model server takes at once, the model the watcher's analyses run on first while a slot is free (`''` is off), and a lease per run on one of its slots, expiring by itself ([providers](providers.md#local-models)) | `provider_config.local_max_runs`, `provider_config.watcher_local_model`, `local_model_leases` |
| 116 | spent account waits: what a paused job waits for when its LLM account is spent with nothing ready to move to (provider, reason, until, mode), read by the account-wait loop that goes on with it ([providers](providers.md#spent-account-waits)) | `jobs.account_wait`, `idx_jobs_account_wait` |
| 117 | proposal briefs: each owner proposal still asked, in plain words (title, problem, fix, size), written by a model from what embry0 holds about it; a changed proposal gets a new one ([spec](superpowers/specs/2026-10-25-proposal-briefs-design.md)) | `proposal_briefs` |
| 118 | slop is not a bug: the slopometer's verdict on a code job (nature bug, slop or noise, a slop score, kinds, evidence, and a cleanup's diff counts) and on a watcher finding ([spec](superpowers/specs/2026-10-25-slop-dungeon-design.md)) | `jobs.work_nature`, `healing_cases.work_nature` |
| 119 | job briefs: each job in plain words (title, what, why, done, size), written by a model from its task and what embry0 knows about it; a changed task or a new prompt gets a new one ([spec](superpowers/specs/2026-10-26-job-briefs-design.md)) | `job_briefs` |
| 120 | done when: the finish line a code job works to (conditions with how each is shown, out of scope, who set it, and the coding run's report on it), drafted by triage or taken from the ticket, replaceable by a person ([spec](superpowers/specs/2026-10-26-done-when-design.md)) | `jobs.done_when` |
| 121 | the slop-o-meter: each repository's history as read (commits with per-file line counts and trailers, forge events, login emails, outlier commit judgments), where reading stands, and the weekly series and current score per repository and area ([spec](superpowers/specs/2026-10-26-slop-o-meter-design.md)) | `slop_meter_repos`, `slop_meter_commits`, `slop_meter_events`, `slop_meter_logins`, `slop_meter_judgments`, `slop_meter_weeks`, `slop_meter_scores` |
| 122 | slop-o-meter: how each repository's history was read (`history_version`), so a better way of reading (renames found, version 2) reads it again ([spec](superpowers/specs/2026-10-26-slop-o-meter-design.md)) | `slop_meter_repos.history_version` |
| 123 | scout: the loop's runs, and its two lead kinds, `crack` (a kintsugi ledger row) and `weed` (a garden weed card), read from scouting jobs pinned to the local model ([leads.md](leads.md#the-scout-cracks-and-weeds)) | `scout_runs`; the `leads` and `proposal_decisions` kind checks |
| 124 | knowledge maps: the last upload of each map, each person's mark on a part, and every part sent to an agent ([maps.md](maps.md)) | `knowledge_maps`, `knowledge_map_marks`, `knowledge_map_sends` |
| 125 | decisions: a person's GitHub login (`users.github_login`), linking who signs in to the owners proposals name, and hand-offs, a decision one person sent another, at most one open per decision ([spec](superpowers/specs/2026-10-27-decisions-design.md)) | `users.github_login`; `handoffs` |
| 126 | decisions: asks, one message to one person about one decision tracked from queued to answered or expired, and each decision's code, never given to another decision ([spec](superpowers/specs/2026-10-27-decisions-design.md)) | `asks`; `decision_codes` |
| 127 | agent avatars: the adventurer presets renamed with the original progression theme (silver to obsidian and crimson warriors, the sorcerer, the artisan); a stored avatar keeps its look under its new name | `agent_definitions.avatar` |
| 128 | config revisions: every change to a settings document, before and after, with its actor, source and reason; the newest 100 per scope and surface ([ADR 0026](adr/0026-settings-document.md)) | `config_revisions` |
| 129 | settings documents: the deployment's operator policy as one YAML document, its validated values, its write counter (`generation`) and the keys whose environment values were imported (`bootstrapped_keys`) ([ADR 0026](adr/0026-settings-document.md)) | `settings_documents` |
| 130 | progression: the content pack an operator edits (#176), one active version and one draft at most, every activation a version (the newest 100 superseded kept); no row means the shipped default. `progression_pack_defaults` keeps the text of each shipped default a stored pack was based on | `progression_packs`, `progression_pack_defaults` |
| 131 | progression: the closed days folded once per content pack, so a read folds only the last few days' events (the XP per day, character and skill, every milestone at its exact time, what the fold carried past the boundary, and the version of the code that folded it), and two trace indexes for those reads ([progression.md](progression.md#how-experience-is-read)) | `progression_rollups`, `progression_daily`, `progression_milestones`, `idx_traces_created_at`, `idx_traces_success_agent` |
| 132 | jobs: a partial index on `pr_url` (rows that have one), so the `first_try` achievement fact finds a pull request's earlier jobs through indexes instead of scanning `jobs` once per merged job (#208) | `idx_jobs_pr_url` |
| 133 | knowledge maps: each map's owner (its repository's owner, lowercased; none for a map without one, an admin's alone), keyed by slug and owner with a unique index that treats no owner as one owner (`NULLS NOT DISTINCT`, so PostgreSQL 15 or later), so two owners can each have a map of a slug; marks, sends and the maps' weed leads carry their map's owner. The stored graph text is not read or rewritten ([maps.md](maps.md#who-owns-a-map)) | `knowledge_maps.owner`, `uq_knowledge_maps_slug_owner`, `knowledge_map_marks.map_owner`, `uq_knowledge_map_marks_part`, `knowledge_map_sends.map_owner` |
| 134 | settings documents: a layer per organization (`organization:<owner>`) and per repository (`repository:<owner>/<name>`) beside the deployment's document, each created by its first write; the deployment's row is unchanged (spec 2026-10-29, #161) | `settings_documents` (scope check widened) |
| 135 | background spend: one row per model call a background feature makes outside a job (the briefs, the Slop-O-Meter's judge), with the feature, the model, the repository, the tokens and their price; counted by the budget caps and `/stats` (#164) | `background_spend` |
| 136 | background scope exits: when a repository left a background feature's scope, so the Slop-O-Meter removes what it kept of it only `background.prune_after_days` later, and not at all if it comes back first (#165, [what the background features keep](ops/background-data.md)) | `background_scope_exits` |
| 137 | asks: when the feed first handed an ask out, set once in the statement that hands it out, so an ask never reported sent expires `expire_days` after it and keeps its person from being asked again for another `expire_days` only (#295) | `asks.handed_out_at` |
| 138 | the brief writer's voices (#166): `agent_definitions.runs_in_jobs`, false for a definition no job runs (the `proposal-brief` and `job-brief` voices: no template step, no job form override, no guild character), and `prompt_hash` on both brief tables, the system prompt each brief was written with, so a changed voice rewrites the old briefs a few a tick while readers keep matching on `input_hash` (NULL is the prompt each loop sent before, recorded in the code as a literal hash) | `agent_definitions`, `proposal_briefs`, `job_briefs` |
| 139 | the hand-out lease (#293): `asks.lease_until`, until when an ask `GET /asks/due` handed out is held for the poll that took it, counted toward its person's limit and handed to no other poll; NULL when never handed out or reported sent since. `handed_out_at` stays the first hand-out, which the expiry of an ask never reported sent counts from (#295) | `asks` |
| 140 | the API key that created a credential: `credentials.created_by_key_id`, so a credential nothing uses yet is the own of the key whose id it records, never of another key of the same name; NULL for one a session, the master key or the importer created, and for every credential created before it, none back-filled, so no restricted key owns one of those | `credentials.created_by_key_id` |
| 141 | the repository of a job posted with a git context alone: fills `jobs.repo` from `context->>'repo'` where `repo` is NULL and the context is git, so `GET /jobs?repo=`, the world view and the stats find it (`POST /jobs` stores it now); a row naming a repository and any other context are left alone, `updated_at` is kept, and a second run changes nothing | `jobs.repo` (data) |
| 142 | the skills triage may add to an agent: `agent_definitions.triage_may_add_skills`, a JSON array of `source:skill` names (NOT NULL, default `[]`); triage adds one only from a source the agent's skills already load. The built-in developer row gets `superpowers:brainstorming` and `superpowers:writing-plans`, the two the triage prompt always offered it, so an upgraded deployment keeps its behaviour; every other row, and a deployment without that row, gets none | `agent_definitions.triage_may_add_skills` |
| 143 | behaviour from agent and template rows, not built-in names (#167): `pipeline_templates.fixed_route` (NOT NULL, default false), `offered_to_triage` (NOT NULL, default true), `job_kind` (an override; NULL reads the route), `delivers` (NOT NULL, default `''`) and `leader_agent`; `agent_definitions.station` (NOT NULL, default `desk`) and `quest_template` (NULL none, `''` a task naming no template); `jobs.coding_agent` and `jobs.leader_agent`, which plan_route records and progression credits from. Every row gets what the code said of its name before: the ten specialist templates fixed and not offered, the leaders and deliverables of the old maps, the old stations and guild tasks; a slop-cleanup job coded by the Slopmaster and every job led by its template's old leader. A template named `qa`, `onboard` or `pr-review` is renamed `<name>-template` | `pipeline_templates`, `agent_definitions`, `jobs` |
| 144 | each Slop-O-Meter score's configuration version: `slop_meter_scores.config_version` (NOT NULL, default `''`), a digest of the `slop_meter` settings the score was computed from (#169). The meter compares it with the version each repository reads now and rescores the ones that differ. A score stored before it names none, which no digest equals; the first run after the upgrade, which scores every repository it reads, records one | `slop_meter_scores.config_version` |
| 145 | a repository's areas kept in embry0 (spec 2026-11-10, ADR 0030): `repo_areas`, each repository's document as written and its checked values, with a generation for `If-Match`, removed with its repository; `repo_areas_proposals`, the area mapper's documents waiting for a person, one running or waiting per repository; `repo_areas_imports`, the ledger of the one-time import of each repository's old file, listing the repositories registered when it ran. `repo_config_revisions` takes the surface `areas` and the sources `import` and `file`. The `map-areas` template's `delivers` and the `area-mapper`'s description and prompt take this release's text only where they still held the release before's | `repo_areas`, `repo_areas_proposals`, `repo_areas_imports`, `repo_config_revisions` |
| 146 | where each repository's Slop-O-Meter forge event read stopped, and each credential's turn: `slop_meter_repos.reader_place` (JSONB, NULL once a read finishes), the place a read the forge budget stopped goes on from the next run, and `slop_meter_turns` (a digest of the credential, never the token, and the repository its round-robin of calls starts at), so a restart neither starts a read over nor deals the budget from the same repository again (#396). A credential no run read with for 30 days is forgotten | `slop_meter_repos.reader_place`, `slop_meter_turns` |
| 147 | the credential resolver's failure text from before #445, rewritten in place to what it writes now: a resolution that found nothing loses its ` (trace: …)` (each credential's label, why it was skipped, the environment's variable names), read up to its closing `env:<name> -> none)` step, and in the two stores that cut their values at 500 characters (`watcher_runs.detail`, `slop_meter_repos.error`) a value of that length loses what is left of a cut trace; every credential pinned by its owner or the deployment that a value names reads `the owner's credential pinned for <repo> cannot be used` or `the deployment's …` (a repository's own pin as before), each by its scope as the bindings say now, wherever it stands in the value; each message then ends with the dry run that shows why, `; GET /credentials/resolve?repo=<repo> shows why` (with `&role=llm&provider=<provider>` for a model account, by its words or the pinned credential's kind), and a value that grows past 500 characters in those two stores is cut there again. In `jobs.error_message` (its `updated_at` kept), `job_logs.text` (event rows read as JSON), `repo_setup_proposals.failure`, `healing_cases.note`, `healing_case_events.detail`, `watcher_runs.detail` and `slop_meter_repos.error`; each table scanned once, a second run changes nothing. |
| 148 | each owner binding names one owner, on the forge its prefix names, whatever its role: a binding stored before with `-` and `.` read as `_` (`github:my_org` for `my-org`) whose owner part holds no `-` or `.` becomes, on GitHub, the one known GitHub owner (a registered repository's or an organization's) whose name reads as it, else GitHub's spelling (each `_` a `-`), and none is removed; on GitLab, a part with no `_` is kept and any other becomes the one known GitLab owner whose name reads as it. A GitLab one that several or no known owners read as, and one whose new scope already holds a binding of its role and provider, is removed, logged as a `migration_message` warning and audited as `credential.bound` by `embry0:migration` naming the binding, its old value and why | `credential_bindings.scope_value` |
| 149 | progression: the rollup kept per scope, every repository's work (`''`) or a set of repositories a key's allowlist covers (`repos:` and a digest of the set, with the set in `repos`), each folded as a deployment holding only them, in new tables keyed by scope and pack hash. Migration 131's tables stay as they were, so the release before, rolled back to, reads and writes its own rollup there; a later release drops them. The new tables start empty: the first read builds them ([progression.md](progression.md#how-experience-is-read)) | `progression_scope_rollups`, `progression_scope_daily`, `progression_scope_milestones` |
| 150 | jobs: an index on the repository a job works on, `lower(COALESCE(repo, context->>'repo'))`, the expression every read narrowed to a key's repositories compares, so a key's page of runs finds its jobs first | `idx_jobs_repository` |
| 151 | a binding is pinned only where the API pins one, a model account's binding at repo or owner scope (`pin_allowed`): any other binding stored pinned is unpinned, each logged as a warning with the count (`migration_message`), and a CHECK keeps the table to that rule, which the credential resolver relies on to go on to the environment after a registry error at a step that holds no pin | `credential_bindings_pinned_check` |
| 152 | the deployment's overlay of the shipped provider catalogue (ADR 0031): one row, its YAML as written, its values, a generation for `If-Match` and for every process to see a write, and the ledger of the one-time environment import; its changes are `config_revisions` rows with surface `provider_catalogue` | `provider_catalogue`, `config_revisions_surface_check` |
| 153 | knowledge maps: each stored graph gets a copy of its `areas` list as `groups`, and each part of its `area` as `group`, the names `embry0.map/1` reads now, by text alone, since a stored graph may be text JSONB refuses; a graph that has the new names already, or none of the old ones, is left as it is (#180) | `knowledge_maps.graph` |
| 154 | people and their identities (#179, spec 2026-11-23): a person (name, email, the user they sign in as, working hours, `disabled`) and their logins on a forge (`github`, `gitlab`) or handles in a chat (`telegram`, `slack`, `teams`, `discord`), one person's per kind whatever the case; each user becomes one person with their GitHub login as a `github` identity, audited as `person.created`. Nothing reads them yet: `users.github_login` is kept one of a linked person's `github` identities for a release | `people`, `person_identities` |
| 155 | each agent run's pricing on its trace (ADR 0031, #173): the rates its provider record carried, resolved from the deployment's catalogue at the run's start, the cache factors, when they were resolved and what the run is charged from (Anthropic's CLI, or the catalogue's rates); NULL for a run that predates it | `traces.pricing` |
| 156 | metering at the proxies: `run_meter`, each run's tally as a metering proxy process counted it (cumulative, the latest read or the final one at the run's end, per proxy and `boot_id`; a sandbox's calls under no run under `unattributed:<sandbox>:<started>`), and on `traces` how its charge was reached (`metering`) and what its sandbox reported (`sandbox_cost_usd`) |
| 157 | local models: each slot lease names the server it holds a slot of, a custom credential's id (`env` for the environment's, `env:LOCAL_LLM_UPSTREAM` for every agent run through the llm-proxy), and each server's leases are counted under a lock of their own, so each server has its own cap; a lease from before has `''` and frees itself by its expiry (#174, [providers](providers.md#local-models)) | `local_model_leases.server` |
| 158 | credentials: the LLM providers leave `credentials_provider_check`, which keeps the other kinds' four providers (`github`, `gitlab`, `ssh`, `tailscale`) and, for an `llm_*` credential, the provider catalogue's rule for a name and none of those four; the API checks an LLM credential's provider against the catalogue in force (#173, [credentials](credentials.md)) | `credentials_provider_check` |
| 159 | local models: `local_model_leases.server`'s comment says a lease's server is its custom credential's (`env` for the environment's) since every sandbox reaches its own credential's server through the llm-proxy; `env:LOCAL_LLM_UPSTREAM` is left only on a lease taken before, which frees itself by its expiry (#174, [ADR 0032](adr/0032-custom-provider-through-the-local-llm-proxy.md)) | `local_model_leases.server` |
| 160 | spent account waits: `jobs.account_waited_seconds`, the seconds a job has spent parked for LLM accounts over every wait, resume and relaunch, which the account-wait loop adds to when it takes the job back and `account_wait.max_total_wait_seconds` bounds (#173) | `jobs.account_waited_seconds` |
| 161 | local models: `provider_config.local_max_runs` leaves for the settings document's `local_models.max_runs` (#174). SQL cannot write the document's text, so a stored value other than 1 waits in `settings_carried` (as `section.key`) for the first start, which writes it through the settings store as an `upgrade` revision unless the document sets it already, and deletes the row (`embry0/settings/carried.py`); the column is dropped | `settings_carried`, `provider_config` |
| 162 | people (#179): `users.github_login` retired, with the sync that kept it one of a linked person's GitHub identities; owners, asks and deciders read the people's identities alone. Each login no person held is written to a `user.github_login_retired` audit row first, for an admin to add | `users.github_login` (dropped) |
| 163 | agent roles (#395): `agent_definitions.roles` (`TEXT[]`, NOT NULL, default `'{}'`, checked against `coder` and `docs`): `coder` runs an agent on the developer node in place of a list of names in the code, and `docs` lets a step that is no coder put files on the job's branch; the developer and the Slopmaster hold `coder`, written by name as the list named them, triage, the reviewer and the context auditor hold `docs`, every other row none | `agent_definitions` |
| 164 | scout lead expiry (#798): `leads.state` takes `expired`, beside `open` and `gone`: a crack or weed of the scout that nobody answered within `scout.lead_expiry_days` of being found. Unlike `gone`, a lead seen again stays expired unless graded worse, which offers it again from `leads.offered_at`, and it writes no row of `proposal_decisions`, so what people declined stays apart from what nobody answered ([leads.md](leads.md#the-scout-cracks-and-weeds)) | `leads_state_check`, `leads.offered_at` |
| 165 | verification runs (spec 2026-12-10, sections 6 and 10): `credential_bindings_role_check` names `verify`, the forge token embry0 dispatches and reads verification runs with, bound at a repository or its owner only (the repository's binding rules); `verification_runs`, one row per run of a repository's configured command on a head a job pushed, by `github_workflow` or `local_runner`; at most one active (`queued`, `dispatched`, `running`) per repository and branch (a partial unique index), `reason` set exactly on `error`, `finished_at` exactly on an ended run, the repository lowercased, rows deleted with their job. Nothing writes a row until the engine | `credential_bindings`, `verification_runs` |
| 166 | question cards (spec 2026-12-10): the Teams integration configuration (`teams_app_id`, `teams_tenant_id`, `teams_catalog_app_id`, `bot_public_base_url`, `teams_bot_name`, `teams_bot_short_description`, each `''` until set: an id a lowercase GUID, the hostname an HTTPS origin, the name and description within the Teams manifest's 30 and 80 characters), and the credential kinds `bot_app` (provider `teams`) and `signing_key` (provider `card_images`), neither an LLM provider's name | `integration_config`, `credentials` |
| 167 | question cards: `chat_conversations`, every chat a card may go to: a person's personal conversation (one per channel, `installing` until the install event names it; a deleted person's stays, unlinked) or a group the bot was added to, named by an admin (unique without regard to case) and only then `active` | `chat_conversations`, `uq_chat_conversations_conversation`, `uq_chat_conversations_person`, `uq_chat_conversations_name` |
| 168 | question cards: `question_cards`, the outbox and record of every card: its subject, its recipient (`recipient_key`, `person:<id>` or `chat:<ref>`, written once at enqueue; a personal chat's card is queued for its person), person or chat, approvers (at most 60), the card shown, what each button does (`options`), a digest's rows (`items`), its state, delivery, the attempt in flight (`attempt_id`), attempts and answer; one live card per subject and recipient (queued, sending, sent, answered, or stored by a dry run), keyed on `recipient_key` so a send or a delete that changes the card's person or chat never makes a second; each column referencing another row indexed | `question_cards`, `uq_question_cards_live`, `idx_question_cards_due`, `idx_question_cards_subject`, `idx_question_cards_job`, `idx_question_cards_recipient_person`, `idx_question_cards_conversation`, `idx_question_cards_answered_by`, `idx_question_cards_reminder_of` |
| 169 | scout lead lookup (#797): `idx_leads_state_lower_repo_kind` on `leads (state, lower(repo), kind)`. The scout reads the leads a new finding could repeat by the repository in any case, as a lead's id holds it lower-cased, so a run that spells the repository otherwise still finds the lead its insert would collide with; the plain `(state, repo, kind)` index cannot serve `lower(repo)` and stays for the lookups by the repository as stored. |
| 170 | recorded time (#841): `watcher_runs.recorded_from` and `recorded_to`, the time whose lines a tick wrote to the signature memory (its window, or the part after Loki's cut at the line cap, up to two minutes before the tick's clock), NULL on a tick that recorded nothing, both or neither and never backwards (`watcher_runs_recorded_span`); `watcher_live_spans`, per run and service, the buckets of a window with no matching line in which Loki saw that service log; `watcher_quiet_sightings`, per run and signature, what a quiet window fetched and did not write; both carry the stack and are kept for `KEPT_FOR`; `watcher_runs.lines_unrecorded`, a run that fetched lines it could not keep; confirm-healed counts only that time as observed since a deploy, live time only for a case whose lines came from that service ([self-watching.md](self-watching.md#what-confirm-healed-counts-as-observed)) | `watcher_runs.recorded_from`, `watcher_runs.recorded_to`, `watcher_runs_recorded_span`, `idx_watcher_runs_repo_recorded`, `watcher_live_spans`, `idx_watcher_live_spans_repo_to`, `watcher_quiet_sightings`, `idx_watcher_quiet_sightings_repo_seen`, `watcher_runs.lines_unrecorded`, `idx_watcher_runs_repo_unrecorded` |
| 171 | verification runs, stopping (spec 2026-12-10, section 17): `verification_runs.status` takes `stopping`, a run asked to stop that its backend has not shown ended; it has no finish time, leaves its branch to a newer run (the one-active-run index keeps the three active statuses) and stays in the active index, which the reconcile and the overdue gauge read | `verification_runs` |
| 172 | longest silence (#838): `log_signatures.longest_silence` and `longest_silence_before`, the longest a line went unseen between two ticks that recorded it, over time the stack's ticks read, in the current 15-day period of its sightings and the one before, kept by the store's upsert; NULL on a row older than them until its next recording. Confirm-healed caps a case's rate at once per the longer ([self-watching.md](self-watching.md#signature-masks)) | `log_signatures.longest_silence`, `log_signatures.longest_silence_before` |
| 173 | question cards step 3a: who a Teams account is, and why an install has not arrived. `account_email` and `account_name`, the email (else sign-in name) and display name the member lookup gave, so an account linked to no person can be listed for an admin to link; `account_role`, `user` (a member) or `guest`, as only a member's email links an account by itself; `chat_account_declines`, an admin's decision that an account is not a person's (its `teams` identity taken from them), which no email path undoes; `install_problem`, why the install embry0 last asked for has not arrived (Graph's refusal, `unavailable`, `no_address` or `installed_without_event`), checked against that list | `chat_conversations.account_email`, `account_name`, `account_role`, `install_problem`, `chat_conversations_account_role_known`, `chat_conversations_install_problem_known`, `chat_account_declines` |
| 174 | similar lines (#833): `log_signatures.outline`, a generated column, the template with every token that holds a digit or a placeholder, and every hyphenated token ending in five characters of Kubernetes' alphabet, written `<*>` (`embry0_signature_outline`, one SQL function for the column and for a case's templates at read time); confirm-healed reads a line of a case's outline seen since the deploy as a reason it cannot be sure, never as a sighting ([self-watching.md](self-watching.md#signature-masks)) | `embry0_signature_outline()`, `log_signatures.outline`, `idx_log_signatures_repo_outline` |
| 175 | verification runs, the verify repository's id (spec 2026-12-10, section 17): `verification_verify_repositories`, the GitHub id each verify repository's slug was first checked with before a dispatch, for every verify credential; the github_workflow backend reads and dispatches to that id from then on. Lowercase slugs, positive ids; never pruned | `verification_verify_repositories` |
| 176 | question cards step 3b: `merge_approvals.acknowledged_by` and `acknowledged_at`, who said they saw a pending merge approval (Hold on its card, plan decision 4) and when. It decides nothing; a later acknowledgement overwrites both, and the ask's next reminder is spared. NULL on a row nobody acknowledged. |
| 177 | question cards step 3b: `users` emails are unique without case while ASCII (`uq_users_email_ascii`, on `LOWER(email)`) and exactly otherwise (`uq_users_email_other`), and only when there is one, in place of `uq_users_email_lower`. `UsersRepository` matches an address the same way, so each sign-in with no email keeps a row of its own, and so does an address that only case folding past ASCII makes equal to another. |
| 178 | question cards step 3b: `users.email_verified`, whether the identity provider verified the address at the user's last sign-in; only a verified address names the person with it. A row from before the migration is taken as verified, keeping the matching it had until its next sign-in rewrites the flag, unless a person not linked to it holds its address: that row is left not verified and its sessions end (`session_epoch`), for an admin to review (`GET /api/v1/users?email_verified=false`). A new row is not verified until a sign-in says so. |
| 179 | learned ids (#832): `signature_parts`, per stack, frame (a line with its correlation-id tokens left out) and place, the lines and ticks that showed the token, up to K hashes of its values and the decision, `variable` or `name`, which only moves forward; `signature_shapes` and `signature_frames`, beside each signature row, every template the shape rule alone made of its lines where the decisions gave them another and those lines' frames, each at its latest line, going with its row; and a quiet sighting's own templates, for confirm-healed's similar lines ([self-watching.md](self-watching.md#learned-ids)) | `signature_parts`, `idx_signature_parts_repo_decided`, `idx_signature_parts_repo_last_seen`, `signature_shapes`, `idx_signature_shapes_repo_shape`, `signature_frames`, `idx_signature_frames_repo_frame`, `watcher_quiet_sightings.shape_ids` |
| 180 | analysis-default fixed route (#885): sets `pipeline_templates.fixed_route = true` on `analysis-default` for existing deployments without touching `offered_to_triage`, so pinned watcher and map analysis jobs skip triage directly | `pipeline_templates` |
| 181 | job_logs cleanup and redundant index removal (#894): backfills legacy `job_logs.event_type = ''` rows to `NULL` and drops redundant prefix indexes `idx_job_logs_job_id` (covered by `idx_job_logs_job_id_id`) and `ix_qa_app_results_job` (covered by `uq_qa_app_results_job_app`) | `job_logs`, `qa_app_results` |
| 182 | decision memory (#897): `repo_decision_memories` stores durable repo-scoped engineering rules distilled from human feedback (`decline_reason`, `send_back`, `ask_answer`, `job_rating`, `operator`) and injected into triage, developer, review, and scout prompts | `repo_decision_memories`, `idx_repo_decision_memories_repo_active` |
| 183 | two-stage watcher, decoupled alerts, and deploy events (#898): `alert_events` stores raw Alertmanager webhook payloads before promotion to `healing_cases`, and `deploy_events` records idempotent production/staging deploys for immediate healing anchoring and post-deploy verification | `alert_events`, `idx_alert_events_fingerprint_time`, `idx_alert_events_repo_status`, `deploy_events`, `idx_deploy_events_repo_time`, `idx_deploy_events_pending_verify` |
| 184 | what fixes a finding (#957): the step a person takes on a watcher finding no code change fixes; `healing_cases.fixability`, there since migration 69, is now written by the watcher | `healing_cases.action_needed` |
| 185 | a third way the watcher may have chosen a case's signature (#975): `named`, the line its analysis named and embry0 found nowhere | `healing_cases.signature_source` |

Note: LangGraph's checkpoint tables (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`) are created and mutated by `langgraph-checkpoint-postgres` / `orchestration/checkpoint.py`, outside `embry0_migrations` entirely — they're excluded from this ledger by design, not an oversight.

---

## Job Lifecycle & Executor

The `IssueExecutor` (`embry0/services/issue_executor.py`) owns the lifecycle of every background coroutine spawned to run a workflow.

**Task lifecycle.** `IssueExecutor._track_task(coro, *, kind, job_id, issue_id)` is the single entry point for creating background coroutines. It registers the task in both `_background_tasks` (set) and `_tasks_by_job` (dict) and attaches a done-callback that logs non-`CancelledError` failures and publishes a `job_failed` WS event. `IssueExecutor.cancel_job(job_id)` is the centralised cancellation flow: cancel the live task (with a 5s grace), destroy the sandbox, release the job's QA resources (fan-out sub-task sandboxes, `qa-net-*` networks, agent-started containers — `cleanup_cancelled_qa_job`) and its per-job volumes along with their `qa_volume_state` rows, update job+issue status, purge LangGraph checkpoints for the thread, and emit a `job.cancelled` audit event.

**Restarts: drain and recovery (#307).** Sandboxes outlive the orchestrator (they run on the agent runtime) and LangGraph checkpoints every node, so a restart stops jobs rather than losing them.

- *Drain.* The lifespan's shutdown first calls `IssueExecutor.drain(SHUTDOWN_DRAIN_SECONDS)`, before any background task is cancelled. From then on `_run_in_slot` starts nothing: a job dispatched during the drain, or one waiting for a run slot (cancelled at once), stays `pending`; `schedule_resume` raises `ExecutorDraining`. A running issue-to-PR job stops at its next node boundary: `_process_stream` raises `ShutdownInterrupt` (a `BaseException`, so no failure path sees it) once a node's update has streamed, and closes the stream so the next node is cancelled and the pending checkpoint writes are flushed. QA, onboard and pr-review jobs are let run to the deadline. Jobs still running then are cancelled. Each job stopped or held back gets `jobs.interrupted_at`, and `SandboxManager.stop_agent` kills the runner it left in its sandbox: killing the `docker exec` client does not.
- *Launch records.* Every dispatch entry point (`execute`, `submit_job`, `start_job`, `start_onboard_job`, `start_pr_review_job`) passes `_track_task` a `launch` dict — the runner kind and its arguments — which `_run_in_slot` stores in `jobs.launch` before the job waits for anything. `relaunch(job)` starts the job again from it.
- *Recovery.* At boot, `orchestration/restart.py`'s `take_back_jobs` reads every `running`/`pending` row and `plan_recovery` decides: a `running` job with a checkpoint, on a resumable pipeline (not `qa`/`onboard`/`pr-review`), is resumed; a `pending` job, or a `running` one whose graph never began, with a launch record, is launched again; anything else is left to `fail_orphaned`, which now stamps `finished_at` and words a drained job as `ERR_INTERRUPTED_BY_SHUTDOWN`. Recovered jobs are started at the end of startup, once the executor and the proxies exist: `resume_after_restart` runs `resume(..., after_restart=True)`, which streams `None` (go on from the checkpoint) after `_reclaim_sandbox_after_restart` kills the stale agent and re-enrolls the sandbox (or, with no sandbox in the checkpoint, removes a half-made `sandbox-<job_id>` so `init` creates it again). LangGraph re-runs only the node that had not finished.
- *Bound.* A recovery after an unclean stop (no `interrupted_at`) spends one `jobs.resume_attempts`; at `MAX_RESUME_ATTEMPTS` boot fails the job with `ERR_RESUME_LIMIT`. Recovery clears `interrupted_at`, so each stop is judged on its own. Migration 92 adds the three columns.

**Trace ID threading (Plan H).** Every job is assigned a `trace_id` (format `trc-<12hex>`) at creation; the id is bound to structlog contextvars for the duration of `_run_workflow` and persisted onto every `audit_log` row written in that span. Use it as a grep key to reconstruct an issue's full timeline across logs and audit events.

**Done when (the finish line, spec 2026-10-26).** Triage writes `done_when` for a code job, and `plan_route` keeps it on state and on `jobs.done_when`. When triage gives none, the ticket's own criteria serve (`## Acceptance criteria` by default), and a list a person set wins.
- **Its policy.** The ticket headings (`Acceptance criteria`), the number of retries (one) and what the job does once they are spent (`on_unmet`, a pause) are the settings document's `done_when` section (the first heading, in order, whose section lists bullets is read, by `done_when.ticket_criteria`, the one rule the ticket's list and review share), which an organization's or a repository's layer may override. `_run_workflow` reads it, with `salvage`, for the job's repository once, when the job starts, and keeps them on the checkpointed state (`job_settings`, `embry0.services.job_settings`). Triage's prompt, `plan_route`, the developer's contract, the check, the pause and review all read them from there, so a resumed job keeps what it started with and a change reaches the next job.
- **Before the run.** `developer_node` reads the job row at the start of every run, so an edit counts from the next run. It appends the list as the run's contract (`embry0.services.done_when.contract`), and `run_agent_node` adds pacing in turns to the coding step's turn-budget note.
- **After a run that pushed,** `nodes/_done_when.check_done_when` reads the report in the final JSON strictly:
  - all met → the route goes on;
  - an item unmet or unreported → `developer` again, with `done_when_followup` naming the unmet items, while `done_when_retries` is below the job's `done_when.retries`;
  - still unmet → the job's `done_when.on_unmet` (`unmet_action`):
    - `pause` (the default) → `max_retries` at stage `done_when_unmet`;
    - `review` → the route goes on as if met, and review judges the change against the list and the report, which names the items unmet and is marked `on_unmet: review`, so the pull request the job is delivered in lists them; a route with no review step left (`route_plan.review_ahead`) pauses as `pause` does, and the developer's contract says what will really happen;
    - `fail` → `END` at stage `done_when_unmet` with `ERR_DONE_WHEN_UNMET` (a run that ended in an error keeps its own failure). The branch is on origin, so `_open_fallback_pr` opens the pull request of a job that did not finish (`human-merge-only`), naming the unmet items, and a later job of the issue continues it (#349). A job that already has a pull request (a follow-up, or one continuing an earlier job's) gets `human-merge-only` and a sticky comment naming them there (`embry0.services.unfinished_note`); a later job that finishes cleanly on a pull request it had from its start edits that comment to say the work is finished (GitHub and GitLab alike), a job a person completed with "merge as is" (`merged_as_is`) does not, and a pull request with no such comment gets nothing. Any failed job's pull request lists the items its last done-when report left unmet.
- **Review and QA.** The review prompt's finish line is the list plus the report, in place of the ticket's criteria section. QA adds the items after each app's own criteria when triage named none.

**Verification runs (spec 2026-12-10).** A repository's check that a job's sandbox cannot run (a gate whose tests start containers) is run by embry0 on the head the job pushed. While the job's `verification_runs` section (read at its start, D13) has a `command` that says where it runs:
- **The developer** is told the command and that it runs after the push; the done-when items marked `checked_by: verification_run` (by triage's guide, a person, or the section's `covers` phrases) need no report, and the done-when check lists them `pending_verification` instead of unmet, as it does an item a person marks, or adds marked, while the coding run works. A coding run that pushed and whose check lets the route go on goes to the agent-free `verification_run` node, with the step it would have gone to in `verification_run_next`.
- **The node** reads the pushed commit and the branch's tip on the forge (`head_moved` when they differ) and asks the engine (`embry0.workflows.verification_runs.engine`, handed in `configurable["verification_runs"]`) for the run's verdict. The engine writes the `verification_runs` row before it asks the backend, re-attaches to an active run of the same job, head, command, round and attempt and reuses an ended one, supersedes the active run of the branch under any of the repository's slugs when it dispatches, polls with backoff to the run's deadline, and scrubs a run's output before trimming it. A run asked to stop is `stopping` (migration 171) while find-then-cancel goes on until it is seen ended or its deadline passes: its own waiter waits for that (unless its backend is down), a supersede or a cancel does not, and a start the backend refuses gives the runs it asked to stop back. A pass meets the pending items and goes on; a failure or timeout sends the developer a fix round with the run's output (`verification_followup`, at most 12 KiB) while `fix_rounds` remain, with no pause; a run with no verdict is run again `error_retries` times; after that the job's `done_when.on_unmet` decides (stages `verification_run_failed`, `verification_run_errored`; `ERR_VERIFICATION_RUN_FAILED` for `fail`). A continue from that pause runs one more fix round, or one more run.
- **Outside the job.** The engine posts the run's commit status under the section's `status_context` with the repository's own forge credential (`statuses.ForgeStatusPoster`): `pending` at dispatch, then `success`, `failure` or `error` at every end it records (a run's that ran nothing included), `error` naming the newer head on a superseded run's head; only the newest run of a head under a context posts, each post reading its row under a lock of the head's and context's, so a head's posts land in the order they were made and an older run's late end never shows; an end whose post failed is posted again by the reconcile's background pass, on a backoff, each try counted before it is made; `status_posted` and `report.status_post` say what was posted, and the readiness check's `status` reads the latest post. Merge approvals read the run of an ask's head as one more CI entry (`verification_runs.merges.MergeRuns`, a run being stopped pending), start a run for a head with no run and wait to its deadline, keep it from the engine's reconcile while the ask is open (and wait on it again after a restart), let a person run it again (`POST /merge-approvals/{id}/verification-run`), and refuse an approve until it passed. The pull request embry0 opens carries a "Verification run" block.
- **`github_workflow`** (`embry0.workflows.verification_runs.github_workflow`, [docs/verification-runs.md](verification-runs.md)) dispatches the verify repository's workflow with the `verify` credential and finds the run by the dispatch's answer, else by its run name, adopting only a run of the workflow file on `workflow_ref`, dispatched, by the credential's account. It reads the run with ETags; the GitHub receiver's `workflow_run` handler wakes the engine's waiter (`VerificationRunEngine.wake`) and opens no `ci` case for a verify repository's run. The result artifact is read within size limits, through GitHub's redirect without the token, and must name the run, the commit and the command's digest; the `run` job's conclusion must agree with its exit code. A 401 quarantines the verify credential (`CredentialHealth`). A verify repository is never a job's: readiness refuses one registered in `repos`, the binding path and the organization gate refuse to register one, and discovery skips tokens bound only as `verify`.
- **`local_runner`** (`embry0.workflows.verification_runs.local_runner`, [docs/verification-runs.md](verification-runs.md#local_runner)) runs the command in a container on the verify daemon, a rootless Docker daemon of its own (`VERIFY_RUNNER_DOCKER_HOST`), never the sandboxes' or the host's. Before each run, and every ten minutes, `health` recognises the daemon and tests its egress rules, and `sweep` removes everything a run left and lists the daemon again; a failure of either starts no run. `transport` checks at each connection that the socket is the one root made, and every answer has a deadline and a limit. The orchestrator reads the head with the repository's forge credential into a mirror (`embry0.services.git_mirror`, shared with the Slop-O-Meter) and hands the daemon a git bundle, so no credential reaches it. `payloads` builds every container from the request and two paths alone. The verdict is the exit code in the state of the container embry0 created. A task per run in this process drives it; after a restart the container is found by its label and followed.
- **Off is off.** A section with a command but no `workflow_repository` (or `runner_image`) is `not_configured`: verification off for that repository, no row, said once on the job. A job's cancel stops its active runs in the background; a reconcile every 10 minutes stops the runs of jobs that ended with nobody waiting on them. Job log retention blanks the output of an ended job's runs. Metrics and alerts: `docs/ops/metrics.md` ("Verification runs").

**Agent-initiated questions (Plan L — `ask_user`).** Agents can pause the pipeline mid-execution by calling `embry0.sandbox.ask_user(question, category, options)`. The sandbox runner emits `agent_ask_user` events; `developer_node` picks them up and the graph routes to `ask_user_interrupt`, which raises `interrupt(...)` with the pending questions. `_handle_needs_info` persists questions to `issue_inputs` and transitions status to `awaiting_input` (reusing the triage-question infrastructure). On resume via `Command(resume=answers)`, the developer re-runs with a Q&A block prepended to its prompt. Capped per job by the settings document's `agent_questions.rounds_cap` (default 10 rounds; an organization's or a repository's layer may set it, and a job keeps the value it started with); past that the job fails with `ERR_MAX_AGENT_QUESTIONS`. A question the agent answers itself (`ask_user(..., importance="auto_answerable", suggested_answer=...)`) does not pause anything and does not count toward the cap: as the asking node's update streams, the executor records it as an `issue_inputs` row with status `auto_answered` and the suggested answer in `auto_answer` (`_record_auto_answers`, #410), audited as `issue.input_created`. The node gives each such question the id of its row, so an update LangGraph streams again on a resume (a finished step's writes, replayed when its checkpoint was not committed: a drain, a crash) writes nothing new; one run records at most 20 of them. The job page lists them with an *Override*; a person's answer marks the row `answered` and keeps `auto_answer`. Stored answers reach the agent only through a resume an answer triggers: when an answer leaves no blocking question pending on a job, or an issue, that waits for input, the resume hands the agent the answered and auto-answered questions: the job's when the answer came through the job's route (`POST /jobs/{id}/inputs/{input_id}/answer`), and those of every job of the issue when it came through the issue's (`POST /issues/{id}/inputs/{input_id}/answer`, `_resume_pipeline`). A resume by hand (`{choice, guidance}`) and the recovery after a restart read none of them, and an override does not re-run work already done with the suggested answer.

### Failure Classification

Failures populate the `jobs.error_code` column (migration 8) with one of the canonical values in `embry0.safety.error_codes.ErrorCode`:

| Code | Meaning |
|------|---------|
| `ERR_AGENT_TIMEOUT` | Agent SDK call exceeded its configured timeout. The runner kills the agent inside the sandbox as well as its `docker exec` client, since the job pauses with its sandbox kept; `agent_runner_wall_clock_timeout` records whether that kill landed (`runner_stopped`). |
| `ERR_NO_RESULT` | Sandbox produced no final `ResultMessage`. |
| `ERR_BUDGET_OVERRUN` | The job ran and its per-job cap stopped it in-run (`overrun_mode=hard`). It spent money, so it counts toward its actor's rate limit and toward dispatch-attempt caps. Rows written before #331 also carry this code for gate refusals; readers tell those apart by evidence (no `traces` row and `budget_overrun_usd = 0`). |
| `ERR_RUN_NOT_DECLARED` | An agent run could not be declared, tried twice, at a metering proxy its calls go to that refuses the sandbox's calls outside a declared run (`budget.refuse_calls_outside_runs`). Every call of it there would have been refused, so the run was not started ([providers.md](providers.md#metering-at-the-proxies)). |
| `ERR_BUDGET_CALL_REFUSED` | A metering proxy refused a model call of the run (`budget_exceeded`): its ceiling, at the run's rates, would have taken the run past what its job, or the deployment's day or month, had left when the run was declared. The run fails with it, and for the job's cap in `hard` mode so does the job (its overrun 0); nothing of the call was sent or charged ([Budget Controls](#budget-controls)). |
| `ERR_BUDGET_REFUSED` | The dispatch gate refused the job before any agent ran — a daily/monthly cap or the per-actor rate limit (#331). The only outcome exempt from rate-limit and attempt counts; the one definition is `gate_refusal_sql` (`embry0/storage/repositories/gate_refusal.py`). |
| `ERR_MAX_RETRIES` | Reviewer rejected past `max_feedback_loops`. |
| `ERR_TRIAGE_MALFORMED` | Triage LLM output failed to parse or failed schema validation twice: the answer and the one repair retry that fed the error back (#455). Also used when the triage agent run itself errored. |
| `ERR_ORPHANED` | Orchestrator restarted with the job in-flight, and boot could not resume it. |
| `ERR_INTERRUPTED_BY_SHUTDOWN` | An orchestrator shutdown drained the job (`jobs.interrupted_at`) and boot could not resume it: a QA or onboard job that had begun its graph, or one without a checkpoint or launch record (#307). |
| `ERR_RUN_INTERRUPTED` | A trace's code, never a job's: the agent run stopped before it ended (the orchestrator stopped, or the run was cancelled), and its trace was closed with what is known of its spend, at start-up or at the cancel (`embry0/agents/run_close.py`, #694). `traces.metering.closed` says what it was charged from. |
| `ERR_RESUME_LIMIT` | Boot already recovered the job `MAX_RESUME_ATTEMPTS` times after unclean stops; it may be what stops the orchestrator, so it is not resumed again (#307). |
| `ERR_WORKFLOW_UNKNOWN` | Referenced workflow is not registered. |
| `ERR_SANDBOX_INIT` | Sandbox container creation failed. |
| `ERR_DOCKER_TIMEOUT` | An underlying Docker command timed out. |
| `ERR_DOCKER_OUTPUT_TOO_LARGE` | A Docker command printed more to stdout than its cap (4 MiB unless the caller names another) and was stopped. See `DockerClient.run_cmd`. |
| `ERR_MAX_AGENT_QUESTIONS` | Agent exceeded the `ask_user` rounds cap: the job's `agent_questions.rounds_cap` (default 10), or `brainstorming_floor` (default 15) for a developer run with the brainstorming skill when higher. |
| `ERR_MAX_TRIAGE_QUESTIONS` | Triage's needs_info pauses exceeded the job's `agent_questions.rounds_cap`, counted apart from the agents' rounds (Plan C / B6). |
| `ERR_QA_FAILURES_UNRESOLVED` | QA failure rounds hit the cap without a passing run. |
| `ERR_VERIFY_NEW_TEST_FAILURES` | The orchestrator-run test gate found a test (or a whole test target) that passes on the base commit and fails on the job's head, also when re-run. Failures that are red on base too, or pass on a re-run, never produce it. See `docs/verification.md`. |
| `ERR_TRIAGE_QA_ACTION_INVALID` | After a QA failure, triage's `qa_failure_action` failed schema validation twice (original answer + the one repair retry). |
| `ERR_SANDBOX_IMAGE_STALE` | The sandbox image was built before what this release runs agents with, which the error names: the runner's execute-only interpreter, its result mark (`--result-nonce`), the chat-completions providers' route through the llm-proxy (`--llm-proxy`, ADR 0033), or its config on stdin (`--config-stdin`). No agent ran. Rebuild the image named in the error (prebaked QA / profile images are not rebuilt by the standard deploy recipe). |
| `ERR_SANDBOX_ROUTE_RETIRED` | A paused job's sandbox was created with the custom provider's key or a model server's address in its env, the direct route [ADR 0032](adr/0032-custom-provider-through-the-local-llm-proxy.md) retired, or with another chat-completions provider's key, which [ADR 0033](adr/0033-chat-providers-through-the-llm-proxy.md) retired. A container's env cannot change, so it is not resumed: its egress is closed to every private address and the resume fails. Dispatch the job again. |
| `ERR_SANDBOX_RESULT_REFUSED` | The run's result was not taken: its runner's output held more than one final result, or one without the per-run mark the orchestrator handed the runner on stdin. The run is failed rather than either result trusted (spec 2026-11-23, an agent run's own result). |
| `ERR_SANDBOX_EXEC_STALLED` | `docker exec` never read the agent config from stdin; the exec was killed before any agent work. |
| `ERR_DISPATCH_FAILED` | **API responses only, never `jobs.error_code`.** `POST /issues` (with `auto_triage`) or `POST /issues/{id}/triage` asked for a job and `execute()` raised before a job row existed. Returned as `dispatch_error_code` beside a fixed safe `dispatch_error`; the exception is only logged (#284). |
| `ERR_DEV_BRANCH_NOT_PUSHED` | embry0 could not confirm the developer's branch on the forge: not pushed, at another commit than the sandbox's branch, or the forge could not be read (#435). |
| `ERR_DEV_RUN_UNFINISHED` | A coding run stopped (its turn cap, any error) before committing; embry0 committed and pushed what it left as `wip: unfinished — <agent> stopped (<reason>)` so it survives (salvage, `docs/superpowers/specs/2026-10-25-salvage-unfinished-work-design.md`); the subject is the settings document's `salvage.commit_subject` template, which an organization or a repository may set. The job pauses (stage `dev_run_unfinished`); `continue_retrying` tells the next run to finish that commit, not redo it. "Merge as is" at such a pause opens the job's pull request labelled `human-merge-only`, saying the branch ends in that unfinished commit. Where `salvage.enabled` is false, embry0 commits nothing: the job pauses at stage `dev_run_uncommitted` with the changes left in its sandbox (also where salvage on could not have made its commit), "merge as is" is not offered (`POST /jobs/{job_id}/resume` answers 409 for any choice a pause does not offer, and the node still reads one that reaches it as a stop), and the next run is told they are uncommitted in its working tree. |
| `ERR_VERIFICATION_RUN_FAILED` | The job's verification run failed or timed out after the section's `fix_rounds`, or gave no verdict after its `error_retries`, and the repository's `done_when.on_unmet` is `fail`. Its branch is on origin: the pull request opened for it says it did not finish and carries `human-merge-only`. |
| `ERR_DONE_WHEN_UNMET` | The coding runs left items of the job's done-when list unmet, or unreported, after its `done_when.retries`, and the repository's `done_when.on_unmet` is `fail`, so the job failed instead of pausing. Its branch is on origin: the pull request opened for it says it did not finish, names the unmet items and carries `human-merge-only`; a pull request the job already had gets that label and a comment saying so. A run that ended in an error keeps its own code instead. |
| `ERR_AGENT_MAX_TURNS` | An agent hit its `max_turns` cap without finishing (and the decide-now recovery, where one exists, did not rescue it). |
| `ERR_AGENT_ANSWER_CUT` | A chat-completions or direct xAI agent's answer stopped at its output limit (`finish_reason` `length`, `stop_reason` `max_tokens`) before it ended. The run fails rather than take a cut answer, or a half-written tool call, as done; raise the model's `max_output_tokens` in the provider catalogue ([providers.md](providers.md)). |
| `ERR_AGENT_PROCESS_FAILED` | The agent CLI subprocess exited non-zero ("Command failed with exit code N"). The cause is in the run's stored stderr tail — see below. |
| `ERR_AGENT_IDLE` | The runner's idle watchdog killed an agent that produced no events. |
| `ERR_AGENT_NO_RESULT` | The runner exited without a final result after the agent had started (it wrote at least one line to stdout, or exited 0). |
| `ERR_PR_LISTING_FAILED` | The forge could not list the repository's open pull requests before the job started, so the duplicate-PR check could not run. The job fails closed rather than risk a second PR for the same ticket (#305). |
| `ERR_SANDBOX_AGENT_START_FAILED` | The sandbox could not start the agent: the runner exited non-zero before writing a single stdout line, with a Python traceback or import failure on stderr — typically a sandbox image whose baked modules are missing or out of step with each other (rebuild it). The redacted stderr tail is stored on the run's trace row (#354). |
| `ERR_AGENT_OUTPUT_OVERFLOW` | One agent stdout line exceeded the stream reader's limit (`LimitOverrunError`; #266 raised the limit to 16 MiB). |
| `ERR_SANDBOX_ARGV_TOO_LONG` | An exec failed with `E2BIG` — a payload rode argv (#304 moved the agent config to stdin). |
| `ERR_STATE_CONCURRENT_UPDATE` | LangGraph `InvalidUpdateError`: two nodes wrote one un-annotated state key in a superstep. The structural channel test should make this impossible. |
| `ERR_GRAPH_RECURSION` | LangGraph recursion limit — the graph looped without reaching END. |
| `ERR_STORAGE` | A Postgres error escaped the workflow. |
| `ERR_UPSTREAM_HTTP` | An unhandled HTTP failure talking to a forge, tracker or provider. |
| `ERR_JOB_STATE_CONFLICT` | A job status transition lost a race. |
| `ERR_SANDBOX_LEFTOVERS` | A step that may push the job's branch (its agent holds `coder` or `docs`), or any step once the branch is open, was about to start and the processes earlier steps left running in the sandbox could not all be stopped: no run of the stop ended with a pass that found nothing left, or the stop was itself stopped (#395, `embry0/execution/sandbox_processes.py`). The step did not start. A step with no role, before the branch is open, still runs, and opens nothing. |
| `ERR_AGENT_ROLE_REVOKED` | A coder's step started and its agent was gone, or no longer held the `coder` role its step was planned with (#395): plan_route records each step's roles when it plans the job, and the developer node asks the agent's row again before it runs. A built-in agent with no row runs as its seed says. Give the agent the role again, or run the job on another template. |
| `ERR_ORGANIZATION_REMOVED` | **API responses only, never `jobs.error_code`.** A job was asked for on a repository whose organization was removed: none starts, whatever asked (#721). A paused organization's repositories still start jobs; making the organization active again lets its repositories start them as before. |
| `ERR_REGISTRATION_REFUSED` | A write would have registered a repository, or stored its QA config (which registers it), that this deployment never registers: a [verify repository](verification-runs.md) a settings layer names as `workflow_repository`. The registry and the QA-config store refuse it (`RegistrationRefused`) and write nothing; every API route answers 422 with the message and this code as `error_code`. An onboard job that would store the QA config fails with the message. |
| `ERR_ABANDONED` | A person chose "abandon" at the max-retries pause. |
| `ERR_AGENT_RUNNER_UNAVAILABLE` | A node ran without an agent runner — orchestrator wiring bug. |
| `ERR_MODEL_DISABLED` | The job asked for a model the operator has disabled. |
| `ERR_SANDBOX_GIT_REFUSED` | embry0 did not run one of its own git steps in the sandbox: the repository's own `.git/config` carries a key that can run a program or that embry0 does not know, `.git` is not a plain directory, or embry0's root-owned git configuration is missing. The message names the keys and how to clear them; see [sandbox-git.md](sandbox-git.md). |
| `ERR_SANDBOX_IMAGE_BUILD` / `ERR_WORKSPACE_PROVIDER` / `ERR_PROXY_ENROLLMENT` / `ERR_MCP_SERVER_FAILED` | The named piece of sandbox infrastructure failed. |
| `ERR_QA_FAILED` / `ERR_QA_INFRA` / `ERR_QA_INCONCLUSIVE` | Standalone QA job outcome: an app failed its criteria / could not be judged (boot, seed, sandbox) / ended with neither a pass nor a hard failure. Precedence when several apply: infra, failed, inconclusive. |
| `ERR_QA_CONFIG_INVALID` | The stored qa.yaml or the job's overrides were rejected before fan-out. |
| `ERR_QA_NO_APPS` | A QA run selected no app and had no change context: the diff was empty, or could not be computed (fetch or merge base failed), and no declared app is always on. Opt in with `qa_required: always`, `force_all_apps`, or an app without `prefixes`. |
| `ERR_QA_NO_VERDICT` / `ERR_QA_BUDGET_EXHAUSTED` / `ERR_QA_IDLE` / `ERR_QA_RESULT_INVALID` | The QA graph ended without a verdict / spent its retry budget on infra failures / idled out / never wrote a valid `result.json`. |
| `ERR_ONBOARD_FAILED` | The onboard pipeline ended without a valid qa.yaml in the config store. |
| `ERR_PR_REVIEW_INIT_FAILED` / `ERR_PR_REVIEW_NO_VERDICT` / `ERR_PR_REVIEW_PUBLISH_FAILED` | A pull request review could not set up its sandbox or check out the head (gone after a force-push) / ended without a readable verdict / was refused by the forge (after the GitHub 422 fallback; writes are not retried on 5xx or timeouts). Nothing is posted for the first two; for the third, GitLab inline comments posted before the failure stay, and the message counts them. |
| `ERR_UNEXPECTED_INTERRUPT` | A graph that never asks questions (QA, onboard, pr-review) paused on an interrupt. |
| `ERR_UNKNOWN` | The classifier's explicit last resort. Every occurrence logs `failure_unclassified` with the exception class and stage — alert on it, then add the mapping. |

This table lists the codes dashboards most commonly encounter; the authoritative, complete enum lives in `embry0/safety/error_codes.py`.

**One classifier decides the code (#281).** Call sites do not pick codes; they hand `classify_failure` the evidence they hold, and it reads, in order: a code the exception carries itself, the exception's type (`_EXCEPTION_CODES`), the terminal agent's error text and the node-collected `errors` (`_TEXT_CODES`, newest first), then the stage the run died at. A code a graph node set in state, or the runner's own diagnosis on the terminal agent output, still outranks it — except an account failure (`ERR_PROVIDER_RATE_LIMITED`, `ERR_PROVIDER_QUOTA_EXHAUSTED`, `ERR_AUTH_REJECTED`) on the errored terminal output, which outranks a node's code: when the account could not serve the run, what a node concluded afterwards is a symptom (#466). Standalone QA jobs go through `classify_qa_outcome`, where an app whose agent run ended on an account failure gives the job that code (each app's result carries its run's `error_code`). A structural test walks every exception class defined in the pipeline packages and fails when one has no specific code, so adding an exception means adding its mapping.

**Categories.** Every code belongs to exactly one `FailureCategory`, mapped next to the enum (`ERROR_CATEGORIES`), and `GET /stats` returns failed-job counts per category as `failure_categories`:

| Category | Whose problem | Examples |
|----------|---------------|----------|
| `infra` | embry0's own machinery | sandbox init, docker, storage, graph errors, orphaned, QA infra |
| `agent` | the model run | turn cap, timeout, CLI crash, malformed triage output, branch not pushed |
| `verification` | the work was done and did not pass | review retries exhausted, QA failed / unresolved |
| `budget` | a spend or dispatch limit | `ERR_BUDGET_OVERRUN` |
| `config` | an operator has to change something | invalid template / qa.yaml, missing credential, unregistered repo |
| `cancelled` | a person stopped it | `ERR_ABANDONED` |
| `unknown` | `ERR_UNKNOWN`, a NULL code, or a value this build does not know | the taxonomy's own health metric |

**Agent stderr.** An errored agent run keeps the last 8 KiB of the runner's stderr — the only place an agent CLI crash explains itself. `AgentRunner` redacts it first (`embry0/safety/redaction.py`: known token formats, auth headers, URL credentials, secret-named `KEY=value` pairs, PEM blocks, the `--config` payload, and the process's own secret env values), then caps it, and stores it with the run's code on the trace row (`traces.error_code`, `traces.stderr_tail`, migration 71). `GET /jobs/{id}` serves the five most recent errored runs as `agent_failures` (dashboard, MCP `job_get`). It is never put in graph state and never posted to a tracker.

---

## WebSocket Streaming

Live event fan-out to the dashboard is served by `WS /ws/jobs/{id}/events`. The handler lives in `embry0/api/ws/streaming.py`.

WebSocket fan-out is managed by `embry0.api.events.EventBus` — a concurrency-safe class that holds per-`job_id` `asyncio.Queue` subscribers under an `asyncio.Lock` and exposes `subscribe`, `unsubscribe`, and `publish`. Event producers (graph nodes, the executor, the sandbox manager) call `EventBus.publish(job_id, event)` and every currently-subscribed queue for that job receives a copy.

**Replay cursor (`since_seq`).** Every broadcast event carries an `event_seq` field — the monotonic `BIGSERIAL` `id` from the `job_logs` table stamped at persist time. When a WS client reconnects after a dropped connection, it passes `?since_seq=<last_seen>`; the handler replays only rows with `id > since_seq`, tracks the highest id as a watermark, and then drops live events with `event_seq <= watermark` to prevent duplicates during the subscribe→replay race.

**Authentication.** WS clients first mint a short-lived job-scoped token (`POST /api/v1/jobs/{job_id}/events-token`, normal Bearer auth) and present it via the `Sec-WebSocket-Protocol` subprotocol header: `embry0.token.<scoped_token>` (RAV-1070 — the raw API key never rides the handshake; SSO session cookies also authenticate operator+ browsers). The server validates the token's job scope + TTL + HMAC and echoes the matched subprotocol back on accept (RFC 6455). A token a key with a repository allowlist mints for a job outside its list is signed for a scope that reads nothing (`scoped_tokens.reads_nothing`): the handshake succeeds and the stream sends nothing, as for a job that does not exist (`embry0/api/job_allowlist.py`). Token-in-URL is no longer supported. Per-job event queues are bounded at 1000 events; on overflow, the publisher drops the event with a `ws_slow_consumer` warning.

---

## Budget Controls

Three layers of cost protection. Every limit is a key of the settings
document's `budget` section ([configuration.md](configuration.md#settings-document)),
edited on the General tab, the Policy tab or `PATCH /api/v1/config/settings/budget`,
admin only, and read again at every check: the dispatch gate reads the section
at each dispatch and a job at each check of its cap, from the store's snapshot,
which is read again whenever the document changed. Before #171 they were the
`budget_config` row and the variables `MAX_BUDGET_USD`, `BUDGET_OVERRUN_MODE`,
`DAILY_BUDGET_CAP_USD`, `MONTHLY_BUDGET_CAP_USD` and
`RATE_LIMIT_PER_AUTHOR_PER_HOUR`; neither is read any more:

| Control | `budget` key | Default | Enforced |
|---------|--------------|---------|----------|
| Per-job ceiling | `max_budget_per_job_usd` | $10.00 | Layer 1 — after every agent turn; each call of a metered run |
| Overrun mode | `overrun_mode` | `soft` | Layer 1 — how a crossing is handled |
| Daily cap | `daily_cap_usd` | $100.00 | Layer 2 — at dispatch; each call of a metered run |
| Monthly cap | `monthly_cap_usd` | $500.00 | Layer 2 — at dispatch; each call of a metered run |
| Rate limit | `rate_limit_per_author_per_hour` | 5 | Layer 3 — at dispatch, per actor |

For each of the four numbers, `0` is no limit; `null` is refused, so an empty
value never lifts one. The same section holds the unattended jobs' hard caps
(`context_audit_job_usd`, `area_map_job_usd`, `fix_job_usd`, each settable per
organization) and the continue policy below.

**Layer 1 — per-job cap (`embry0/orchestration/budget.py`).** `run_agent_node`
is where every agent turn ends, so the cap is evaluated there after each turn
(`evaluate_job_cap`). The spend it compares is the sum of the job's trace rows
(`resolve_job_total_cost`), with the parent state's `total_cost_usd` as a floor.

**Continuing past the cap.** A job that crossed its cap in `soft` mode pauses (`max_retries`), and the pause's summary carries `budget`: `{spent, cap, continue_adds}`. Answering it with `continue_retrying` is a person deciding to spend more. The job then gets `budget_allowance_usd`, so it may spend what it has spent plus one more cap (`budget.continue_default_extra_usd` when set), or plus `extra_budget_usd` from the resume body; whichever it is, at most `budget.continue_extra_max_usd` (1,000 by default). `resolve_job_cap` adds the allowance on top of the fleet ceiling, because the ceiling bounds what triage or a job-create field picks, not a person's continue: **a continue can take a job past `max_budget_per_job_usd`**, unless `budget.continue_may_exceed_ceiling` is false. Then the ceiling bounds the allowance too: a continue adds at most what is left under it, and a job at it is not offered one. A person may continue a job up to its `agent_questions.retry_rounds_cap` times; of those, at most `budget.continue_past_ceiling_max` (5 by default, the deployment's alone, read when the job starts) may take it past the ceiling, counted on the job as `continues_past_ceiling`. Once that many have, the ceiling bounds the job's next continues the same way, whatever amount a person names and whatever a layer sets `retry_rounds_cap` to. A pause that bounds a continue says the most it may add and why (`continue_max`, `continue_max_because` in its `budget`), and a resume naming more says it was capped: worked out when the resume comes in, through the node's own `continue_bound`, from the budget section then and the state the job saved at its pause (`IssueExecutor.paused_state`, which only reads: it never sets the saver's tables up, and before any job has saved one there is no saved state), on any pause. An allowance is never lowered, and a continue within budget grants none. Each raise writes a `job.budget_raised` audit row naming who continued the job, what it had spent, and its cap before and after; the settings document's revisions record changes to the caps themselves.

**The cap in force decides the soft-mode route (#283).** Every check of the per-job cap records the cap it enforced and the spend it counted on the job's state (`budget_cap_usd`, `budget_spent_usd`), and `check_budget` compares the two. A check that finds a call of its run refused for the cap records the cap then too (`budget_refused_cap_usd`, cleared by a run with none refused), which `check_budget` reads as a crossing until a continue raises the cap past it. So a continued job stops at the cap its pause promised even when triage picked more than the ceiling, and a lowered ceiling, or one a continue may no longer pass, holds for a job already continued, from its next agent turn. The two keys are optional and have no value until a check records one, so a job a release without them checkpointed resumes with no recorded cap and routes as before (its overrun verdict and allowance decide) until its next turn; a reducer over a plain number would have started them at 0, an over-budget cap that a continue would have raised.

**An organization's audit caps** are read from its own settings until its layer has them (`embry0/services/budget_policy.py`): the copy at a release's first start is tried again while the orchestrator runs.

**What layer 1 covers:** every agent turn of the job, the QA fan-out included.
QA sub-task agents run in sub-graphs whose cost never reaches the parent
state, but each of their turns writes a trace under the parent `job_id`, so
the trace sum counts them (#264). The QA agent's turn is held to the parent
job's cap and overrun mode, which the orchestrator hands each sub-task; a hard
crossing inside a sub-task ends that sub-task, and no further sub-task starts.
After the fan-out, `qa_orchestrator_node` evaluates the cap once more: a soft
crossing is recorded on `budget_overrun_usd`, a hard one fails the job with
`ERR_BUDGET_OVERRUN`. A turn already in progress is never interrupted, here or
anywhere else; a metered run's calls are checked as they go (below). Layers 2
and 3 roll up from the same trace rows.

**Each call of a metered run, at the metering proxies.** A run whose calls pass
the xai-proxy or the llm-proxy is declared there with the scopes it draws on
(`embry0/orchestration/run_budget.py`): its job's cap in force, and
`daily_cap_usd` and `monthly_cap_usd` where each is set, each with what it had
left once every settled run was charged, and with the run's rates. The run
meter's ledger turns each scope into a purse at the proxy serving the run, which
every run there drawing on it shares as it goes, and splits a scope between
proxies; a run settles, and leaves its purses, once its trace holds its charge.
The proxy refuses a call that would take a purse past what it has left, its
output ceiling priced in full and its input as the run's calls have cost it for
one call in flight at a time (uncached, a token a byte, past the largest request
read in full and for its other calls at once); a broken-off call is charged no
more input than was held for it: 402, `budget_exceeded`, in the wire's error
shape, and nothing is sent. A call carrying what its bytes do not bound (media
other than an image given inline, a document, web search, a provider's own
tools, another upstream or a server-side cache, audio, predicted output) is
refused whether or not the run has a budget:
400, `unmetered_content`. A refusal for the budget is routed as crossing its
limit is: for the job's cap, by the job's overrun mode (`soft` pauses the job for a person, as
a crossing does, saying a model call was refused, and a continue raises the cap;
`hard` fails the job with `ERR_BUDGET_CALL_REFUSED`, its overrun 0, wherever a
hard crossing would, a QA fan-out's apps included); for the day's or the
month's, by failing the run with `ERR_BUDGET_CALL_REFUSED`, since crossing those
caps stops no running job (the dispatch gate checks them only when a job
starts), and the job goes on as after any failed run. The run carries
`ERR_BUDGET_CALL_REFUSED` when it fails, and its trace's `metering` counts the
refusals (`budget_refused`). Not checked: a free run (an unpriced model, or
rates of 0), a run with no cap set, and a run declared by an older orchestrator
or at an older proxy image (`proxy_run_budget_not_held`). After a restart, what
the kept tallies count the runs the previous process left is taken off a run's
scopes until each is closed. A run's spend is added to the job and the day after
its turn, as before. Detail:
[providers.md](providers.md#metering-at-the-proxies).

The cap in force is triage's
`pipeline_config.budget_usd` (or a `POST /jobs` `max_budget_usd` override),
bounded by the fleet-wide `budget.max_budget_per_job_usd` — an operator lowering the
fleet cap is never outvoted by an LLM's pick. On a crossing:

- `overrun_mode=hard` raises `BudgetOverrunError` immediately, so the graph
  aborts at the ceiling and the job is persisted `failed` with
  `ERR_BUDGET_OVERRUN`.
- `overrun_mode=soft` records `budget_overrun_usd` on state and lets the
  current node finish; the `check_budget` routing condition then sends the run
  to `max_retries`, which pauses, says the job reached its budget, and asks the
  operator what to do. When the developer run that crossed the cap left work
  uncommitted, embry0 first commits and pushes it as unfinished (salvage,
  below), and the pause names the branch; where the repository's
  `salvage.enabled` is false it commits nothing, and the pause says the work
  is uncommitted in the job's sandbox.

**An issue→PR-path job can pin itself to `hard`.** `budget_overrun_mode:
"hard"` on the job row's `pipeline_config` wins over a `soft` fleet mode; any
other value is ignored, so a job can tighten the policy but never loosen it
(`effective_overrun_mode`). The pin is read from the graph started by
`_run_workflow`, and its QA fan-out inherits it with the cap (#264).
Standalone QA jobs and onboard jobs never surface the key, so it has no
effect on them.

Watcher analysis jobs pin themselves on every tick
(`embry0/services/watcher_budget.py`, #275): they run unattended, so their cap
— `WATCHER_JOB_BUDGET_USD`, default $2.00 — is a hard stop, and the tick is
recorded as `error` with `error_code=ERR_BUDGET_OVERRUN` in its detail
(`ERR_BUDGET_REFUSED` when the dispatch gate refused the job instead). The
guarantee is limited by where the check sits: it runs after a turn returns, so
a turn that crosses the cap is paid for in full before the job is failed.
Worst case is roughly the cap plus one full turn; a single runaway turn is not
cut short — in-turn enforcement is
#330. A metered run's calls are the exception: one whose ceiling would cross
what the run had left is refused at the proxy (above).

Either way the crossing is persisted on `jobs.budget_overrun_usd` alongside
`total_cost_usd`, on every terminal path — the completion path reads it off
state, the failure path off the `BudgetOverrunError` (whose node raised before
its state updates could be applied).

**Layers 2 and 3 — dispatch gate (`embry0/orchestration/budget_gate.py`).**
Every background runner — issue→PR, QA and onboard — starts with
`IssueExecutor._refuse_if_over_budget`, so one gate covers every entry point
(webhook label trigger, `POST /jobs`, the log watcher, PR-comment dispatch).
`BudgetSpendRepository` rolls today's and this month's spend up from `jobs`
joined to `traces` (the trace rollup keeps in-flight jobs visible, since
`jobs.total_cost_usd` is only written at terminal status), and counts the jobs
the same actor dispatched in the last hour — every job except the ones this
gate itself refused, so an in-run hard stop counts (#331). Reaching a cap fails the
job with `ERR_BUDGET_REFUSED`, writes a `job.budget_refused` audit row naming
the limit, returns the issue to `open` so a later trigger still works, and
posts the outcome to the originating tracker. A cap of `0` means unlimited.
The refused job goes from `pending` straight to `failed`, with no `started_at`.
So does a job whose runner fails for any other reason before it marks the job
running, such as a gate that raises or a job row it cannot read, with that
failure's own code (#588).

**Background calls outside a job (#164).** The proposal and job briefs and the
Slop-O-Meter's judgments ask their model directly, through
`embry0.services.background_models.BackgroundCalls`. A call to a hosted model
asks a gate built by the same factory as the executor's, over the same
budget policy (`build_budget_gate(app.state.budget_policy)`; `check()`
without an actor, so layer 3 does not apply)
and is not sent past a cap; the feature logs `background_model_refused` and
its loop goes on. Each call's usage is priced as a job's run is and stored in
`background_spend`, which the rollup adds to this month's spend, so the caps
count it, and `/stats` adds it to the lifetime, daily and monthly totals and
reports it per feature for today and this month. A
call whose row cannot be stored fails closed: the feature's hosted calls are
refused until it is ([providers.md](providers.md#background-models)).

The refusal stored on the job row is deliberately figure-free (`dispatch
refused: budget cap reached`). `jobs.error_message` is echoed verbatim onto the
originating issue by `TrackerCommentChannel.post_outcome`, and that issue is
often a public GitHub or GitLab ticket; fleet spend, the configured caps and
who dispatched what stay in the `job.budget_refused` audit row and the logs.

**Layer 3's bucket is `jobs.dispatched_by`** — the human a trigger names: the
GitHub/GitLab/Linear webhook sender (`trackers.actor_of`) or the API principal
(`request_actor`). It is deliberately NOT `issues.created_by`, which holds a
provenance constant (`webhook-label`, `linear-webhook`, `triage`) and would
make the limit one fleet-wide throttle that refused the sixth label-triggered
job of the hour and let triage's sub-issues throttle each other. Jobs the gate
already refused are excluded from the count, so a lockout cannot extend itself.

Every dispatch path records an actor (#281). A person where one is known: the
webhook sender, the API principal (issue, QA and onboard jobs, and an answer
given over the API), the author of a PR follow-up comment. Otherwise a fixed
service actor (`embry0/orchestration/dispatch_actors.py`):

| Actor | Path | Layer 3 |
|-------|------|---------|
| `embry0:watcher` | log-watcher analysis jobs | exempt |
| `embry0:auto-retriage` | triage re-run with auto-answered questions folded in | exempt |
| `embry0:answer-resume` | fresh run after the last blocking answer arrived on a channel that names nobody | exempt |
| `embry0:pr-comment` | PR follow-up whose comment named no author | limited |
| `embry0:context-audit` | the context audit schedule's jobs ([ADR 0020](adr/0020-context-audit-schedule.md)) | limited |
| `embry0:master-key` | an API request made with the master key (`API_KEY`) | limited |
| `embry0:anonymous` | an API request with no identity, which only `AUTH_DEV_MODE` lets in | limited |
| `linear-reconciler` | the Linear dispatch reconciler | limited |

The per-author limit throttles people. The three exempt actors skip layer 3
only — the daily and monthly caps still apply to every job. The watcher runs on
its own timer under its own hard per-job budget, and because the count includes
the job being checked, a limit of 1 would otherwise refuse every tick. The two
continuations carry on a job a person already spent a slot on and are bounded
by the question-round caps. An actor that acts without a person and is not a
continuation — the reconciler, the context audit schedule — stays limited on
purpose. `embry0:` is reserved: `actor_of` treats a human payload claiming it
as naming nobody. A path that still has no actor leaves `dispatched_by` NULL
and skips layer 3.

The gate fails **open** only on a *connection* error — a dropped or exhausted
pool, a socket failure, a timeout. The caps live in the same Postgres as the
jobs table, so refusing every dispatch on a transient failure would turn a cost
control into an outage. Everything else fails **loud**: an undefined column
after a schema change, a SQL syntax error or a coding mistake means the gate
itself is broken, and swallowing it would disable layers 2 and 3 behind one
warning line while spend ran unbounded. Those propagate and fail the job.

---

## Module Dependency Graph

```mermaid
graph TB
    subgraph API["api/"]
        APP["app.py<br/>(FastAPI factory)"]
        V1["v1/ routers<br/>(issues, jobs, qa*, users, api_keys,<br/>audit, webhooks, telegram, logs, ...)"]
        WSK["ws/ streaming"]
        SCT["scoped_tokens.py<br/>(SSE + WS short-lived tokens)"]
    end

    subgraph Services["services/"]
        IEX["issue_executor.py<br/>(public: submit_job / schedule_resume /<br/>resume_or_execute — RAV-1064)"]
        GHS["github_sync.py<br/>(two-way issue sync)"]
        LNS["linear_sync.py + linear_dispatch.py<br/>(label trigger, stamp-first repo routing, Q&A trail)"]
        CDS["comment_dispatch.py<br/>(@embry0 PR comments)"]
        GPR2["github_prs.py<br/>(open-PR dedup, branch parser)"]
        ANR["answer_recorder.py<br/>(single answer choke point)"]
        WTC["watcher.py<br/>(log-scan → proposals)"]
    end

    subgraph Orchestration["orchestration/"]
        ST["state.py<br/>(JobState + TriageDecision)"]
        ND["nodes/<br/>(agent, triage)"]
        RT["routing/<br/>(conditions)"]
        CK["checkpoint.py"]
    end

    subgraph Workflows["workflows/"]
        REG["registry.py"]
        ITP["issue_to_pr/<br/>(graph + nodes + routing)"]
    end

    subgraph Execution["execution/"]
        SM["sandbox_manager.py"]
        AR["agent_runner.py"]
        DC["docker_client.py"]
        IMG["image_manager.py"]
    end

    subgraph ProxySvc["execution/proxy/"]
        PM["manager.py"]
        ENR["enrollment.py<br/>(shared bearer registry:<br/>TTL + cap + backoff)"]
        APR["auth_proxy.py · git_proxy.py ·<br/>github_proxy.py · xai_proxy.py ·<br/>context_proxy.py"]
        NPP["minio_proxy.py · presign_proxy.py"]
    end

    subgraph Sandbox["sandbox/ (in container)"]
        RN["runner.py"]
        SF["safety.py"]
        GIT["github/<br/>git_ops + client"]
    end

    subgraph Storage["storage/"]
        DB["database.py"]
        RP["repositories/<br/>(issues, jobs, traces,<br/>issue_inputs, agents, ...)"]
        MG["migrations/"]
    end

    subgraph Agents["agents/"]
        SDK["sdk.py<br/>(Agent SDK wrapper)"]
        RES["resolver.py"]
    end

    NT["notifications/<br/>(telegram, github, dispatcher)"]
    AU["audit/<br/>(logger, db_logger, helpers)"]

    APP --> V1
    APP --> WSK
    V1 --> Services
    Services --> REG
    Services --> ND
    REG --> ITP
    ITP --> ST
    ITP --> RT
    ND --> AR
    AR -.->|docker exec| RN
    RN --> GIT
    GIT -.->|via proxy| APR
    Services --> DB
    SM --> DC
    DC --> ProxySvc
    Services --> NT
    Services --> AU
    ND --> SDK

    style Sandbox fill:#1a1a2e,color:#fff
    style ProxySvc fill:#1b4332,stroke:#2d6a4f,color:#fff
```

---

## External Integrations

### Cloudflare Tunnels (production ingress)

Two tunnels with disjoint jobs:

**Webhooks tunnel** — restricted to webhook paths only:

| Path | Service | Purpose |
|------|---------|---------|
| `/api/v1/webhook` | GitHub webhook | Issue events, PR events, comments |
| `/api/v1/webhook/linear` | Linear webhook | Label-trigger dispatch (EMB-47); repo from the project's `repo:` stamp, `LINEAR_REPO_MAP` fallback (RAV-1397) |
| `/api/v1/webhook/gitlab` | GitLab webhook | Issue Hook label-trigger dispatch (#165); `X-Gitlab-Token` shared-secret auth |
| `/api/v1/telegram/callback` | Telegram Bot API | Reply-to-message replies, each refused: a Telegram reply answers nothing |
| `/api/v1/teams/messages`, on the bot hostname alone (`expose_bot`) | Bot Connector service | Teams activities for question cards: the Bot Framework's JWT, every rule contract-tested ([teams.md](teams.md)) |
| Everything else | **Blocked** | Not routed by this tunnel |

**Dashboard tunnel** (`cloudflared-dashboard` compose service, RAV-1069) — fronts the full dashboard publicly behind Auth0 SSO (server-side OIDC; the login form is SSO-only on the public origin, Bearer-header API auth works everywhere). nginx on the public vhost 404s the webhook/telegram/teams/internal paths so the two ingress surfaces never overlap, and sends CSP and HSTS. That vhost exists only when `DASHBOARD_PUBLIC_HOSTNAME` (in `infra/.env`) names the public hostname; unset, every Host gets the LAN vhost. The tunnel's ingress is rendered from the same variable by the one-shot `cloudflared-dashboard-config` service, and the tunnel does not start without a valid one. See [sso.md](sso.md#ingress).

Verification is always on in production, but **each forge authenticates differently** (all three shapes handled by the shared ingress, `embry0/api/webhook_ingress.py`): GitHub sends a `sha256=`-prefixed HMAC-SHA256 in `X-Hub-Signature-256`, Linear a **bare hex** HMAC-SHA256 in `Linear-Signature`, and GitLab the shared secret **verbatim in plaintext** in `X-Gitlab-Token`. See [webhooks.md](webhooks.md) for setup per forge.

### smee.io Relay (local development webhook ingress)

For developer laptops without a public URL, embry0 supports the [smee.io](https://smee.io) relay pattern. The GitHub webhook is pointed at a smee channel URL, and `smee-client` forwards received events to `http://localhost:8200/api/v1/webhook`. Because smee re-serializes the JSON payload before forwarding, GitHub's HMAC signature is invalidated — so this flow requires `WEBHOOK_DEV_MODE=true` and an empty `GITHUB_WEBHOOK_SECRET`. `WEBHOOK_DEV_MODE` leaves API authentication on, so `API_KEY` must still be set. (`AUTH_DEV_MODE` is the unrelated separate flag for bypassing API key auth; do NOT enable it just for the webhook flow.) Startup refuses either flag while SSO is configured or the root `.env` carries a tunnel token.

The handler in `embry0/api/v1/webhooks.py` supports this flow in two ways:

1. `verify_webhook_signature(..., webhook_dev_mode=True)` skips HMAC verification when no secret is configured.
2. After JSON parsing, the handler detects and unwraps smee's `{"payload": "<json-string>"}` envelope so downstream code sees the real GitHub payload unchanged.

The same relay flow works for the Linear and GitLab endpoints — `WEBHOOK_DEV_MODE=true` applies one dev-mode policy across all three routes.

See [webhooks.md](webhooks.md#option-b--smeeio-relay-local-development) for the end-to-end setup. **Never enable this configuration in production** — any unsigned `POST` to `/api/v1/webhook` will be accepted and could trigger jobs.

### Telegram Bot

- Webhook registered on app startup via `setWebhook` API
- Secret token verification via `X-Telegram-Bot-Api-Secret-Token` header
- Per-question messages with inline "Answer in Dashboard" buttons
- Reply-to-message matching for free-text answers

---

## Future: Spring Boot SaaS Layer

Spring Boot manages a fleet of embry0 instances — one per tenant. embry0 remains single-tenant internally.

```mermaid
graph TB
    subgraph SaaS["Spring Boot SaaS Platform"]
        GW["API Gateway"]
        TM["Tenant Manager"]
        BL["Billing"]
    end

    subgraph Fleet["embry0 Fleet (K8s)"]
        L1["embry0<br/>Tenant A"]
        L2["embry0<br/>Tenant B"]
        L3["embry0<br/>Tenant C"]
    end

    GW --> L1
    GW --> L2
    GW --> L3
    TM -->|create/destroy| Fleet
    L1 -->|metrics| BL
    L2 -->|metrics| BL
    L3 -->|metrics| BL

    style SaaS fill:#264653,stroke:#2a9d8f,color:#fff
```
