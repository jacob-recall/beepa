# Private conversation research from the master Mac

Beepa owns the people, shared conversation evidence, follow-up deadlines and reviewed stages. ChatGPT desktop on the master runs three read-only MCP tools over standard input/output. The adapter calls the master enrollment service on loopback port 8019. That service pins the request to one list and asks the existing control worker to verify the source. Tailscale continues to connect the devices. The adapter opens no listening port.

## Questions the connector should answer

| Operator question | Evidence to retrieve | Answer contract |
|---|---|---|
| “What is Maya building, and what has changed since our last conversation?” | Find the exact roster entry, inspect the latest turn, search for the product name and read earlier pages around the milestone. | State what shipped, what is still planned and when each was reported. Identify whether Maya or the operator made each statement. |
| “Which people mentioned moving from prototype to beta?” | Page through the authorized roster. Search each relevant binding with concrete terms such as “prototype”, “beta” and the product name. Read neighboring turns to resolve negation and dates. | Cite the statement for each person. Report how many people and rooms were checked, including stale or unlinked contacts. A search hit does not establish that a release happened. |
| “How are they feeling about adoption?” | Retrieve messages around onboarding, usage and customer feedback. Inspect the speaker’s exact words and later corrections. | Quote expressed sentiment about the product with a date. Label interpretation and mixed or insufficient evidence. Keep guesses about personal traits or hiring suitability out of the record. |
| “What should I follow up on?” | Compare the last incoming and outgoing turns, explicit commitments and the recorded deadline. | Separate what the person promised, what we promised and what the operator might ask next. Give one question and its supporting message. |
| “Move Maya to following up.” | In Telegram, select the bound account, list and a recent message. | Show the current and proposed stage and the cited text before confirmation. A read by ChatGPT produces no pipeline operation. |

For example, suppose the only two incoming messages are “We have five beta teams” on Monday and “I’m excited about the feedback but onboarding is painful” on Friday. A grounded answer says the speaker reported five beta teams on Monday and on Friday expressed enthusiasm about feedback and frustration with onboarding. It cites both messages. It leaves revenue, growth, hiring interest and pipeline stage open.

## What counts as an update

The uplink already appends each eligible source message to the durable mirror. The reader joins those events to the current canonical Beepa membership when called. Subsequent reads see new evidence once the master receives it. Edits, redactions, backfilled timestamps and revocations use the same history and authorization path as the operator. One person can have distinct account bindings. A phone call, private thread, disconnected device or conversation the master cannot link does not supply evidence. ChatGPT reads snapshots on demand and can synthesize product/project facts from them. No separate store persists inferred product facts or a sentiment score.

Each conversation supplies the room ID, history version, source freshness, available count and coverage. Each message carries event ID, content version, source timestamp in milliseconds, direction and text. The caller should cite the room and event together. “Incoming” identifies the direction relative to the source account. In a group it does not by itself identify an individual speaker. Preserve that uncertainty. A lexical query scans accessible history and returns the strongest matches plus neighboring turns. Use unfiltered pages for ambiguous wording, chronology and older context. Coverage can be incomplete while new events are arriving.

## Central Messenger attribution

A conversation currently shared with Central Messenger counts toward the owning
source account. All observable messages in that conversation inherit this
attribution, including earlier native messages backfilled after sharing and
incoming replies. A message with an outgoing Central Messenger proposal
reference has `attribution_basis: "proposal_reference"`. Other messages use
`"shared_conversation"`. These fields describe the accounting rule. They do
not identify the human at the keyboard or establish which app composed a
message. The original network stays in `source`.

For “whose conversations were these?”, call `central_messenger_usage` and
continue with its `after` cursor until null. Sum the `page_accounts` counters
by owner. `total_shared_conversations` covers the whole selected scope on
each page. The default scope is `all_shared`, including currently shared rooms
without any CRM membership. `conversations_by_owner` returns the complete room
counts on the first page. Each page also identifies its rooms by a stable
`conversation_ref`, which can be matched to candidate evidence when authorized. Select `candidate_list` to restrict the same report
to current candidate bindings. Each room counts once even when multiple bindings match. Counts
cover visible mirror events, with edits folded and redactions excluded. Each
page reflects its read time. A scope change invalidates the cursor. A revoked
room disappears from future reports. The report is a current view and does
not retain an all-time tally after consent is withdrawn.

For “who started this conversation?”, `candidate_evidence` provides
`attribution.first_observed` and `attribution.start`. The former identifies
the earliest visible mirrored message by source timestamp. The latter gives a
direction, a source-ordered event citation and its attribution basis only when
fresh, complete native history establishes the opener. Unknown starts have a
separate count. A group incoming message identifies the other side of the
conversation. The direction alone cannot identify a particular group member.

## Scope, enrollment and review

Use the dedicated **Candidate conversations** monitoring list. In the paired Telegram chat, ask “Link [specific shared contact] from [account and channel] to Candidate conversations for research.” The bot prepares an evidence-only membership review. Confirmation links current and future already-shared conversations for that identity and source. Removal and archiving use the canonical list model. An unlinked contact returns no messages. An explicit watch disable also excludes that room. Access relies on an exact source/network contact binding, matching contact version, current generation and account permissions. Profile-only bindings alone do not authorize this reader.

The manager can ask for a stage change separately in Telegram. The draft cites one event on the current most-recent 15-message page. Confirmation checks that the evidence still exists at the reviewed version, the list membership still matches and no competing stage change has won. The stage survives a worker restart through the canonical CRM journal. Recreating a membership starts a new stage history. The researcher tools cannot call the stage, messaging or permission APIs.

## Connector and HTTP contract

| Request to the local reader | Result |
|---|---|
| `{}` or `{"after":"<binding cursor>"}` | Up to 50 visible roster rows. Continue with the returned `after` until null. Includes person, binding, source account, channel and reviewed stage. |
| `{"view":"central_messenger_usage","after":"<optional cursor>"}` | Account-level activity across five verified rooms per page. Omit `after` for the first page. |
| `{"binding_id":"<id>"}` | Current candidate, source state, deadline, stage, permitted room IDs and up to ten recent conversation pages of 15 messages each. |
| `{"binding_id":"<id>","query":"prototype"}` | Topic matches and neighboring turns in the returned rooms, with scan and truncation counts. |
| `{"binding_id":"<id>","room_id":"<room>","cursor":"<earlier>"}` | An earlier page from that bound room. Omit cursor for its latest page. Supply `query` in place of `cursor` to search one room. |

Candidate and list-scoped requests use `POST /admin/recruiting/read`.
For all-shared accounting use `POST /admin/recruiting/usage` with a separate
aggregate-only bearer, an empty JSON object or an `after` cursor. That endpoint
returns counts for currently permitted accounts. It returns no message bodies,
contact labels, or room IDs. Each bearer is valid only on its own route. The connector reads a dedicated bearer from a mode-0600 local file and accepts no URL or credential through a tool argument. The master holds a SHA-256 digest and the single list ID. It verifies them again before returning the response. Disabling hosted model context disables this reader. The server applies the same credential masking as the Telegram model path. Removing the list binding or excluding its account removes it from subsequent reads. Returned information can enter the selected ChatGPT conversation and is subject to its retention settings. Revocation cannot remove information already delivered there.

The checkout includes the [desktop MCP server](../master/recruiting_mcp.py), the [HTTP facade](../master/enroll.py) and a [synthetic client qualification](../tests/qualification/recruiting_mcp.py). On another master with these versions deployed, create a monitoring list via a reviewed list change, read its canonical ID, then run the commands below in the checkout as the desktop operator. The configuration command creates a private credential and refuses to replace an existing reader with a different scope. The master process and the configuration command must use the same `BEEPA_MASTER_STATE_DIR`. The default plaintext token belongs in the operator’s own `~/.config/beepa` directory. Remove `recruiting-reader.local.json` or `central-usage.local.json` from the master state directory to revoke the corresponding capability immediately.

```sh
uv run master/recruiting_mcp.py --configure "$list_id" --configure-usage
codex mcp add beepa-conversations -- "$(command -v uv)" run "$PWD/master/recruiting_mcp.py"
```

For repeatable verification, run `uv run tests/qualification/recruiting_mcp.py` from the checkout. It starts the Python connector directly with a temporary reader, a synthetic roster and a loopback test service. Its subprocess check rejects unexpected child commands before execution. On this master, running the Codex registration lookup as a Python subprocess during verification triggered a Santa signing-ID block. Registration is a one-time desktop setup step.

In the desktop app, start or reload a local Work session and inspect its MCP tools. Ask “Which people can you see in Candidate conversations?” A valid empty roster confirms the route without disclosing private conversations. Then review one intended link and ask a product question. The connector is for the local desktop workflow the operator selected. A shared ChatGPT transcript URL is a reference. Hosted web chats have a distinct connector path. If hosted support becomes necessary, use a workspace-authorized Secure MCP Tunnel with an HTTP MCP server inside the private network. [Desktop MCP configuration](https://learn.chatgpt.com/docs/extend/mcp) · [OpenAI private MCP tunnels](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)

## Failure and verification

If results look old, compare the source heartbeat with the newest source message, inspect queue ages via `/ping`, then inspect room coverage. Do not treat an empty or offline history as absence of a product update. If a binding is missing, check the canonical list and the owner's current contact version and source generation. If access fails across the roster, verify the credential scope, model-context setting and control **domain** readiness. Telegram can be disconnected while the reader is operational. For a worker upgrade, run the MCP qualification, the full unit suite and the disposable notification integration. The qualification exercises real MCP discovery, real HTTP authentication, synthetic topic data and revocation. The disposable notification integration also exercises the real HTTP reader and Synapse worker. It confirms that reviewed enrollment exposes only the selected binding, a topic query finds a message after it leaves the latest page, credential text is masked, and redaction, room revocation and disabling model access take effect on subsequent reads. Tests under `contact_obligations` and `crm_members` exercise roster page boundaries, account isolation, stale review, idempotence and zero source permission writes.
