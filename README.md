# honcho-clean

[![Tests](https://github.com/dlgrv/honcho-clean/actions/workflows/tests.yml/badge.svg)](https://github.com/dlgrv/honcho-clean/actions/workflows/tests.yml) · [MIT license](LICENSE)

A manual [DeepSeek Harness](https://github.com/deepseek-ai/DeepSeek-Harness) skill for reviewing [Honcho](https://github.com/plastic-labs/honcho) memory. It helps you decide which conclusions to keep, which to delete, and which need a closer look. It does not delete conversations.

**Start with `/honcho-clean sample`** for a one-page check. The helper counts repeated strings locally and returns only two numbers. Here is the output from a live, read-only run:

```json
{"sampled": 50, "exact_repeats": 0}
```

No texts matched exactly on that page. This says nothing about semantic duplicates or the rest of the store. For large or active stores, start with the sample.

**For a full read-only review:**

```text
/honcho-clean audit only
```

The agent reviews conclusions about your configured peer. It flags exact duplicates, expired tasks, and outdated facts, and lists ambiguous cases separately. For example, two identical conclusions from different sessions may be independent evidence. The skill asks the agent to keep both for review.

## Install

Requires Python 3.10+ (standard library only), a POSIX shell, and DeepSeek Harness with user-invocable skills. Review [the instructions](SKILL.md) and [the helper](clean.py) before installing.

```sh
mkdir -p "$HOME/.agents/skills"
git clone https://github.com/dlgrv/honcho-clean.git "$HOME/.agents/skills/honcho-clean"
```

DSH hides the skill from the model's regular catalog via `disable-model-invocation: true`. You invoke it explicitly. It registers no tools, schedules no jobs and does not change Honcho's existing memory injection settings.

The helper reads `~/.honcho/config.json`. Check these fields in your existing configuration; do not replace the whole file:

```json
{
  "baseUrl": "http://127.0.0.1:8000",
  "peerName": "example-user",
  "hosts": { "dsh": { "workspace": "example-workspace" } }
}
```

Use the base URL of your trusted Honcho v3 server. Remote servers require HTTPS. If present, `apiKey` is sent as a bearer token. Set `"apiKey": "${HONCHO_API_KEY}"` to use the environment instead of storing the token in JSON. On macOS, if the variable is absent, the helper checks `launchctl getenv HONCHO_API_KEY`. Never commit your configuration.

## What's new in v0.4.0

- **Bounded reviews.** `/honcho-clean recheck R --limit 500` queues up to 500 randomly selected R records without replacement. Resume keeps this selection. A new run draws a new sample.
- **Fewer positional mistakes.** `resume --compact` shows stable, one-based snapshot references. `decide BATCH 7:preference 9:uncertain` handles a batch with two manual decisions and any number of flagged rows. Order does not matter. Missing, repeated, protected or foreign references reject the whole batch. Flagged rows get S automatically at commit. The old `save` syntax still works.
- **Less exposure.** Previews suppress the entire text of flagged rows and previous S decisions. New English and Russian checks cover common bank balances, currency amounts and crypto holdings. An S is a precaution, not proof. Rules can miss secrets or hide benign records. Only use a trusted model.
- **Compare before deciding.** `/honcho-clean related 7` scans the local snapshot and returns up to ten visible matches, without changing labels. It separates exact same-scope matches from identical text in another scope and similar wording (at least three shared words and Jaccard overlap of 0.65 or more on case-folded word sets). This is lexical, not semantic: a negation can reverse the meaning. Only exact matches with a retained original qualify as duplicates. Planning and applying recheck that the original is still present and matches.
- **Correct one decision.** `/honcho-clean reopen 7` queues one reference on a completed snapshot. Verify the snapshot first: numbers are local to it. The old decision remains until commit. A previously sensitive row without current flags stays hidden and can only remain S or move to R for a later review. Moving it to R makes its text eligible for future previews; require explicit approval first.

No new dependency or schema migration from v0.3. Replace the helper and skill instructions together. Fetch a fresh batch after upgrading. Existing labels and queues are preserved; stronger checks do not automatically relabel old records. Never run two writers on the same snapshot.

## Compatibility with v0.3.0

The helper masks common tokens, contact details and addresses before returning previews. Some credential and financial patterns hide the entire text. Flagged records require **S** (potentially sensitive), separate from **R** (uncertain). Masking is heuristic: false positives and missed secrets are possible. It does not encrypt or rewrite the original snapshot. Do not send previews to an untrusted model.

Each new decision requires one [reason code](SKILL.md#audit). The CLI now expects `save BATCH "LABELS" "REASONS"`, for example `save BATCH "K D S" "preference transient sensitive"` for a three-item batch. Resume an interrupted v0.2 review with a fresh batch token. The first snapshot access adds local columns; existing decisions remain marked `legacy` until reviewed again. Do not switch back to the older helper on a migrated snapshot.

- `/honcho-clean recheck D` revisits only deletion candidates. Legacy candidates cannot be planned or applied without a new reason.
- `/honcho-clean recheck R` revisits only uncertain records. `K` and `S` are also supported.
- `progress` shows **pending** separately from reviewed. A recheck freezes group membership and replaces decisions as batches are saved. It is not an undo log. Finish the queue before planning or starting another pass. No Honcho requests are needed to review a saved snapshot.

## Pause and resume

Full reviews require cursor pagination. The helper follows `next_page` once per page, then freezes the results locally. This is not a server-side transaction. New writes do not invalidate saved work; changes during capture may not be reflected. Exact matches within the same observer, session and level are hints, not automatic deletions.

- `/honcho-clean progress` shows counters without printing memory text.
- `/honcho-clean resume` continues after the last saved batch of 25. Ask for a limited number of batches to bound a session.
- `/honcho-clean cleanup` clears the local snapshot and decisions after confirmation. This does not remove exports or change Honcho. A subsequent audit builds a new snapshot.

The unencrypted SQLite database in `~/.honcho/honcho-clean/` (directory mode `0700`, file `0600`) holds conclusion text and labels until cleared. Use a trusted local account. A failed capture must restart; only completed batches on a finished snapshot can be resumed.

## Review and delete

1. Run `/honcho-clean` in a dedicated chat. The agent shows candidates by ID and explains each recommendation. It replies in your language.
2. Review the list. Ask to exclude any items you want to keep. Each revised plan gets a code derived from the endpoint, peer and selected records.
3. To proceed, reply `DELETE <code>` using the code shown for that plan. Otherwise, stop here.

The helper fetches the selection again and rejects a mismatched code. It exports the selected records before sending individual DELETE requests, then checks the remaining IDs. A failure can leave a partially applied plan. Re-audit before deciding what to do next.

**Privacy and limits**

- Memory text enters the audit chat and may reach your model provider or logs. The helper does not call an LLM itself.
- Human approval is an instruction to the agent. The code checks for changes, not identity or consent. Anyone with shell access and the same credentials can generate a plan and apply it.
- Exports are unencrypted JSON files under `~/.honcho/honcho-clean/` (mode `0600`). They are not a database backup. There is no automatic undo.
- The helper filters on `observed_id`, not `observer_id`. It reads all matching conclusions once per snapshot. Planning, applying and verifying still use separate live reads. A concurrent change can trigger a verification error even after a successful deletion. Other Honcho data is outside the scope of this skill.

## Tests

From the repository root, run `python3 -m unittest -v`. Tests use a temporary home directory and a loopback HTTP server with synthetic records. They do not establish compatibility with every deployed Honcho version.

Independent community project. Design references: [Honcho Lens](https://github.com/gweber/honcho-lens) and [DSH Honcho Memory Viz](https://github.com/leixlabs/dsh-honcho-memory-viz).
