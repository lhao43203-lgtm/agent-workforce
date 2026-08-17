# Orchestration and recommendation contract

Read this contract before creating either representation of an orchestration packet or sending a recommendation.

## Orchestration packet

Write one logical packet in two equivalent representations:

- `capabilities/requests/<request_id>/orchestration.json`: authoritative machine-readable `DRAFT`.
- `capabilities/requests/<request_id>/orchestration.md`: human-readable view derived from the JSON.

Use this shape:

```json
{
  "schema_version": 1,
  "packet_type": "WORKFORCE_ORCHESTRATION",
  "status": "DRAFT",
  "request_id": "request_<uuid4>",
  "source_task_id": "task_<uuid4>",
  "intent_hash": "<sha256-of-canonical-intent>",
  "intent": {
    "summary": "...",
    "users": ["..."],
    "core_flows": ["..."],
    "scope": ["..."],
    "excluded": ["..."],
    "constraints": ["..."],
    "assumptions": ["..."],
    "tbd": ["..."]
  },
  "acceptance": ["..."],
  "workstreams": [
    {
      "workstream": "...",
      "target_role_id": "role_<uuid4>",
      "dependencies": ["..."],
      "deliverables": ["..."],
      "first_executable_slice": "...",
      "execution_class": "SOL_DIRECT | LUNA_DELEGATED",
      "acceptance": ["..."],
      "verification": ["..."],
      "recommended_skills": [
        {
          "namespace": "agent-workforce",
          "name": "manage-agent-workforce",
          "version": "0.5.16",
          "content_hash": "<sha256-of-raw-skill-bytes>",
          "availability_state": "AVAILABLE_NOW",
          "selection": "PRIMARY",
          "purpose": "...",
          "invocation_order": 1,
          "source": "current-catalog"
        }
      ],
      "candidate_risks": [
        {
          "candidate": "owner/repo/path@commit",
          "provider": "GITHUB",
          "query_hash": "<sha256-of-canonical-sanitized-query>",
          "observed_at": "2026-08-08T12:00:00Z",
          "provider_status": "OK",
          "result_status": "FOUND",
          "content_sha256": "<sha256>",
          "license_sha256": "<sha256>",
          "popularity_signals": [
            {
              "kind": "github_stars",
              "value": 1000,
              "source_url": "https://github.com/owner/repo"
            }
          ],
          "maintenance_signals": [
            {
              "kind": "last_commit_at",
              "value": "2026-08-01T00:00:00Z",
              "source_url": "https://github.com/owner/repo/commit/<commit>"
            }
          ],
          "risk": "REVIEW_REQUIRED",
          "evidence": ["..."]
        }
      ],
      "required_approvals": [
        {"gate": "...", "phase": "IMPLEMENTATION | RELEASE", "reason": "..."}
      ]
    }
  ],
  "graphify": {"state": "NOT_READY", "reason": "..."},
  "next_actions": ["..."]
}
```

## Intake gate

Before user confirmation, add an `intake` object to the packet and keep the packet
`DRAFT`:

```json
{
  "intake": {
    "snapshot_hash": "<sha256-of-canonical-fixed-snapshot>",
    "decision_tree": [
      {
        "decision_id": "decision-1",
        "question": "...",
        "prerequisites": [],
        "state": "SETTLED | BLOCKED | OPEN",
        "answer": null,
        "recommended_answer": "...",
        "rationale": "...",
        "evidence": []
      }
    ],
    "decision_log": [],
    "shared_understanding_confirmed": false
  }
}
```

Capture one fixed snapshot per user turn and ask exactly one highest-impact
currently-unblocked question with a recommended answer and rationale, for at
most three user turns per logical request. Use read-only tools to find facts;
never dispatch a subagent for facts. After that budget, unresolved high-risk or
irreversible decisions remain implementation-blocking, while other uncertainty
becomes explicit reversible assumptions and exclusions. The user may confirm
shared understanding for a reversible minimum P0 without settling unrelated
branches. At that confirmation, freeze the applicable decision log, set
`shared_understanding_confirmed` to `true`, and authorize the first executable slice.

Every required approval carries `phase: IMPLEMENTATION | RELEASE`. An
`IMPLEMENTATION` gate may stop the current slice because proceeding would cross
an ownership, security, data, external-write, or irreversible boundary. A
`RELEASE` gate never blocks local reversible implementation and verification; it
blocks integration or release. If Luna capability or Luna worktree isolation is
unavailable while the project has a valid baseline, classify the owning
implementation `SOL_DIRECT` rather than leaving it pending. If a v3 code project
has no clean committed named-branch baseline, leave read-only analysis runnable,
mark implementation `BLOCKED`, and route the exact checkpoint recovery to
`release-manager` instead of repeatedly sending Sol into the Hook fence.

Use `PRIMARY` once and `SUPPORTING` at most twice in each workstream. Use one of the four availability statuses defined by the Skill. Include `candidate_risks` only for external discovery evidence; never turn a candidate into `AVAILABLE_NOW` before a fresh catalog proves it is installed and callable.

### Skill identity checklist

Keep all five identity fields—`namespace`, `name`, `version`, `content_hash`, and `availability_state`—in every local Skill recommendation in both the packet and the message:

- Set `namespace` to the catalog prefix before `:`; use an empty string for an unnamespaced Skill. Do not invent a namespace.
- Set `name` to the exact Skill name after the namespace and verify it against frontmatter.
- Set `version` to the proven plugin or Skill package version. Use JSON `null` when the current catalog and local provenance expose no version; never guess.
- Set `content_hash` to SHA-256 of the raw local `SKILL.md` bytes, encoded as 64 lowercase hexadecimal characters. Omit the recommendation if the file cannot be read and verified.
- Set `availability_state` to exactly `AVAILABLE_NOW`, `LOCAL_RELOAD_REQUIRED`, or `GITHUB_CANDIDATE`. Represent `NO_SKILL_NEEDED` with an empty `recommended_skills` array, not a fabricated Skill row.

### External observation checklist

Keep every external candidate observation machine-readable:

- Set `provider` to the provider enum and bind `provider_status` plus `result_status` to the same attempt.
- Set `query_hash` to SHA-256 of the canonical sanitized query: normalize Unicode to NFC, trim leading and trailing whitespace, collapse internal whitespace to one ASCII space, then hash its UTF-8 bytes. Store no query text in the packet or message.
- Set `observed_at` to the collection time in RFC 3339 UTC with a `Z` suffix.
- Record `popularity_signals` and `maintenance_signals` as arrays of `{kind, value, source_url}` objects. Use an empty array when a provider exposes no signal; never synthesize a score.
- Pin `candidate`, content hash, license hash, inventory evidence, risk, and evidence URLs to the same commit and observation.

Canonicalize the intent deterministically before hashing: preserve array order, sort object keys, encode UTF-8, and omit volatile timestamps. Reuse the same `request_id` and `intent_hash` for an exact logical retry. Create a new request when material intent changes.

## Skill recommendation message

Send one database-backed message per receiving role with message type `SKILL_RECOMMENDATION`. Include every field below:

```json
{
  "schema_version": 1,
  "message_type": "SKILL_RECOMMENDATION",
  "request_id": "request_<uuid4>",
  "source_task_id": "task_<uuid4>",
  "intent_hash": "<sha256>",
  "target_role_id": "role_<uuid4>",
  "workstream": "...",
  "dependencies": ["..."],
  "deliverables": ["..."],
  "acceptance": ["..."],
  "verification": ["..."],
  "recommended_skills": ["<same complete objects as the packet workstream>"],
  "candidate_risks": ["<same complete observations as the packet workstream>"],
  "required_approvals": [],
  "idempotency_key": "skill-recommendation:<request_id>:<target_role_id>:<intent_hash>"
}
```

Address the message to a canonical `role_id`, never an employee ID or alias. Use `$agent-workforce:manage-agent-workforce` to send and persist it.

Require the receiving role to create its own durable task before ACK, independently accept or reject each Skill recommendation, and return its canonical `task_id` plus its decision. The sender must not update the receiving role's task. Treat an ACK without an explicit decision and evidence as delivery acknowledgement only, not approval.

## Ownership and approval

- Let `product-manager` approve product scope and acceptance.
- Let `solution-architect` approve ADRs, module boundaries, and technical choices.
- Let implementation roles own their code and tests.
- Let QA, security, platform, reliability, compliance, documentation, and release owners issue their own evidence and decisions.
- Keep orchestrator output a draft and never allow self-approval.
