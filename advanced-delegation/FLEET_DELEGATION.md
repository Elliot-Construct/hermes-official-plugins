# Unified Fleet Routes (experimental)

This fork adds an opt-in **fleet_map** backend to Advanced Delegation. The existing
Default, Model routes, Profile routes, and model-route presets keep their existing
configuration. The new backend exposes one existing delegate_task parameter:
option, with a deterministic enum of configured names and short capability
descriptions. It registers no additional model-facing tools.

## Architecture and provenance

Related work: NousResearch/hermes-official-plugins#260, #273, #289, #295 and
[bgodlin/hermes-official-plugins#1](https://github.com/bgodlin/hermes-official-plugins/pull/1).
The mixed-profile routing and editor-preservation fixes are adapted from
bgodlin's #289 proposal and sealca's incremental editor follow-up. Those PRs
targeted an older tree; the fork implements the same behaviour in a separate
backend so current legacy modes and preset/Daybreak behavior remain intact.

A native Hermes child still owns the local request, concurrency slot and parent
result. A remote destination is compiled at dispatch into a temporary,
authenticated OpenAI-compatible loopback endpoint. The plugin runs this adapter
in-process/on the gateway host; it is not a new remote daemon and performs no
LLM inference. The adapter calls the target's native Runs API using its own
profile-specific credential, makes a fresh API session and sends only the
explicit task goal and context (not the local system prompt, tool definitions,
worktree notes or attachment paths). A changed child brief is refused.
The returned text and usage become a normal completion. No Hermes core source
changes, registry overrides or monkey-patches are needed for this prototype.

## Configure a test fleet

Use a dedicated restricted remote worker profile. This version is experimental,
not a security-equivalent implementation of distributed native children.
Do not use a general-purpose or privileged remote profile.

1. On the target gateway, serve the named profile's API server over an
   authenticated HTTPS connection. Restrict its API platform toolsets to the
   tools that the parent is allowed to delegate. Disable nested delegation,
   unlisted MCP/default MCP servers, and automatic approval of dangerous work.
   Use the remote profile's API key, not the default profile's credential.
2. In the coordinator profile, register a named native peer with hermes peer add.
   A peer alias is bound to one target profile key. For several profiles on the
   same host, register separate aliases with their own keys. Never put these
   keys in the delegation options. Only HTTPS and loopback HTTP are accepted.
3. Run hermes delegation config and choose Unified Fleet Routes. Add a model,
   local profile, or remote profile. For remote routes the operator picks a
   registered peer and enters its canonical profile name, then explicitly
   confirms the restricted worker. The editor does not enumerate untrusted
   networks or copy remote credentials.
4. Start a new conversation or use /delegation fleet_map --now.

Example (descriptions and aliases are illustrative):

    delegation:
      backend: fleet_map
      backends:
        fleet_map:
          default: fast
          remote_timeout_seconds: 300
          options:
            - name: fast
              description: Quick lookups
              provider: openrouter
              model: configured-model
            - name: code
              description: Repository review
              profile: local-coder
            - name: research
              description: Evidence verification
              peer: norfolk-research
              profile: research
              trusted_leaf: true

The coordinator can use a mixed batch of delegate_task options. Peer and profile
identities never become separate arguments. Do not combine a profile destination
with model, provider, base_url, api_key, fallback or other model overrides.
Unrecognised/stale aliases, invalid defaults, conflicting entries, and refused
remote runs must not fall back to a different destination.

## What this prototype supports

- Mixed routes and editor preservation/cancellation, with legacy mode isolation.
- Per-task native child proxy, text-only remote leaf runs, authenticated
  profile-prefixed endpoints, dedicated API sessions.
- Native durable idempotency capability preflight, one exact admission replay
  after a lost connection, no replay using a different key or payload.
- A comparison of the remote API's advertised enabled tools against the
  native child's requested tools; refuse nested delegation.
- Loopback-only authenticated endpoint, no credential-bearing redirects,
  no inherited HTTP proxy settings for peer requests, no remote credentials
  in tool schemas or local proxy tickets.
- Remote status polling, bounded execution timeout (1–600 seconds),
  best-effort stop after local disconnect/timeout and receipt state.
- Basic usage and final text returned through the local native child.

## Limits and release gates

**Not ready for production.** Offline socket tests are not a real gateway E2E
test. The ordinary Runs API executes with the destination's configured policy,
not a parent-owned distributed delegation policy. Its read-only tool catalog
does not prove absence of all implicit, dynamic or MCP tools. The operator must
restrict the dedicated worker independently. Catalog preflight is a secondary
check, not a security boundary. Parent/destination dynamic policy intersection,
delegation depth/budgets, human approval relaying, remote progress/steering,
multimodal input, structured output/continuation, exact billing attribution,
and distributed restart/recovery are not implemented. No model overrides are
sent to the remote run. Remote approval or unknown statuses are refused, never
auto-approved. A socket close requests stop; it does not guarantee termination.

Each task has a local receipt in HERMES_HOME/fleet-delegation-receipts containing
a task identity, target peer/profile, admission key, remote run ID (if known),
state, endpoint fingerprint and payload digest. No remote key or task text is
persisted by this receipt. Operator-only recovery commands:

    hermes delegation fleet list
    hermes delegation fleet status TICKET
    hermes delegation fleet stop TICKET

These use the registered peer and verify the original endpoint fingerprint and
run ID. They do not register model tools or replay uncertain admissions. A stop
request is not a confirmed termination; inspect remote_status and
termination_confirmed. Receipts without a run ID or endpoint fingerprint require
manual reconciliation. If admission is uncertain or the proxy process is lost, reconcile
with the target gateway and its logs; do not spawn a replacement automatically.
A stop request and a confirmed terminal state are distinguished. A retry of a
changed prompt on the same ticket is refused.

Use the CLI or configuration file for now. The built-in Desktop delegation
editor hard-codes the legacy modes. A plugin-owned dashboard/Desktop settings
page and real multi-host discovery are follow-up work. The proxy should first
be tested with in-process plugin isolation; hosted plugin network restrictions
are not yet verified.

Before an upstream PR, run the entire plugin suite and plugin validator against
the pinned Hermes core, then test a real mixed batch across isolated gateways.
Verify that the native custom-endpoint client receives a correct completion,
that a remote terminal action runs in the intended workspace, that no fallback
or local tool execution occurs on failure, and that parent stop really requests
remote stop. Test the actual target's policy and credential isolation.
