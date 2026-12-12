# Automatic publication

Every green gate ends by dispatching `.github/workflows/publish.yml` with its own run ID (job
`handoff`). When the gate tested a new official release, that publishes the next `v0.0.N` on
`Zeus-Deus/hermes-fork` with `hqlib/publish.py`, the code behind `hq release`: same checks, tag
message, title, notes, prerelease, candidate drill, promotion and update drill. The gate starts the
publisher itself because a gate the poll dispatched (repository token) raises no `workflow_run`
event; `publish.yml` no longer listens for one. The run ID is all it takes from the caller: it waits
until that gate run has finished and verifies it itself (`hqlib/hosted_verdict.py`): first attempt,
the controller revision the publisher runs from, every required job, the handoff done, the failure
jobs skipped, the exact shard union. One publication runs at a time (lock `publish-distribution`).
A gate an earlier publish run already handled green is a no-op, without a message.

It publishes only when all of this still holds at that moment: the gate's official tag is the latest
official release and the same tag object; the build it replayed is still the latest published build,
on an older official release; `tools` has not moved. Otherwise it ends green, publishes nothing and
says why on the phone ("Fork tests for Hermes ... passed, but nothing was published: ...").
An interrupted run is continued from what the distribution shows; a commit never gets a second
number. If the update drill fails after promotion, the previous build is made latest again and the
build is left to the owner.

The owner's `add` gate (patches added to the latest build, `../README.md`) has no `handoff`. Only
the owner's own `publish.yml -f run=<id>` publishes it, any other dispatcher is refused, and the
same conditions hold except that the build it adds to is on that same official release and the
candidate must extend that build's commit. It becomes the next number on the same official version.

Until the App below exists, the job says so and stops. Actions stay disabled on the distribution.

## The publisher App

A GitHub App of its own, installed on `Zeus-Deus/hermes-fork` only. Repository permissions:
Contents read and write, Workflows read and write (official tags carry workflow files), Metadata
read. Nothing else: the job refuses an App with any other permission set, more than one
installation, or any other repository. Settings as a manifest: `app-manifest.json`.

1. Create it (prefilled): <https://github.com/settings/apps/new?name=hermes-fork-publisher&description=Publishes%20tested%20builds%20of%20Zeus-Deus%2Fhermes-fork%20from%20its%20CI%20controller.&url=https%3A%2F%2Fgithub.com%2FZeus-Deus%2Fhermes-fork&public=false&webhook_active=false&contents=write&workflows=write&metadata=read>
2. On its page: note the **App ID**, then **Generate a private key** (a `.pem` downloads).
3. Install it: <https://github.com/apps/hermes-fork-publisher/installations/new>, **Only select
   repositories**, `hermes-fork` alone.
4. Store both in the `publish` environment (restricted to `tools`), then remove the download:

   ```
   gh secret set PUBLISHER_APP_ID --env publish -R Zeus-Deus/hermes-fork-ci --body <App ID>
   gh secret set PUBLISHER_APP_PRIVATE_KEY --env publish -R Zeus-Deus/hermes-fork-ci < ~/Downloads/hermes-fork-publisher.*.private-key.pem
   shred -u ~/Downloads/hermes-fork-publisher.*.private-key.pem
   ```
5. Check it without publishing: `gh workflow run publish.yml -R Zeus-Deus/hermes-fork-ci`
   (no input). The run's notice reads "Publisher App: ready".

To repeat an interrupted (failed or cancelled) publication: `gh workflow run publish.yml -R Zeus-Deus/hermes-fork-ci -f run=<gate run ID>`.

## Rules on the two repositories

| File | Where | Effect | State |
|---|---|---|---|
| `ci-branch-ruleset.json` | controller, `tools` | no force push, no deletion, no bypass | applied |
| `dist-tags-immutable.json` | distribution, `refs/tags/v*` | a tag is never moved or deleted, no bypass | applied |
| `dist-tags-creation.json` | distribution, `refs/tags/v*` | only the publisher App creates tags | **not applied** |

The last one also stops `hq release` on the maintainer's machine, which pushes tags as the owner.
Apply it when releases are to come from the App alone (`actor_id` is the App ID):

```
gh api repos/Zeus-Deus/hermes-fork-ci/contents/ci/publisher/dist-tags-creation.json -H 'Accept: application/vnd.github.raw' \
  | jq '.bypass_actors[0].actor_id = <App ID>' | gh api -X POST repos/Zeus-Deus/hermes-fork/rulesets --input -
```

## Notifications

Jobs in the `notify` environment post one message per outcome of an incident (official release +
the build it replays): first gate dispatched, first red gate, published, publication failed, and
green but not published (one per gate run: from the gate when it could not start the publisher,
job `handoff-alert`; otherwise from the publisher, also when its job was displaced or died).
`gh workflow run notify.yml -R Zeus-Deus/hermes-fork-ci` sends a test.

The red-gate message comes from the gate run itself (`shadow.yml`, jobs `incident` then `alert`),
not from a workflow that waits for the gate: a gate dispatched by the poll's token completes
without a `workflow_run` event. To prove that path without a release, dispatch the negative
control: `gh workflow run shadow.yml -R Zeus-Deus/hermes-fork-ci -f mode=broken`. It fails by
design, can publish nothing, and its `alert` job sends the same test message.
