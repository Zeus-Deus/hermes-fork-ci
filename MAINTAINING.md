# Maintaining the fork

Everything below is for the one machine that cuts releases. Clone only this branch:

```
git clone --single-branch --branch tools git@github.com:Zeus-Deus/hermes-fork.git ~/Projects/hermes-fork
```

`hq` keeps the patch queue: a local branch that is exactly an official release tag plus one
commit per patch. Nothing is public until `hq release`.

```
hq status              what is in the queue
hq doctor              read-only check: new official release? would the queue still apply?
                       are sources closed or moved? ends with what needs attention
hq add 104380          add an upstream PR (its own change, squashed to one commit)
hq add me:my-branch    add a branch from a fork
hq add --commit REV    add a finished commit (a hand port)
hq remove NAME --reason "official 0.23.6 has it"
hq sync                replay the queue onto the newest official release
hq test                release gate: patch checks + full suites (reuse exact results)
hq test --full         same gate, bypass and refresh full-suite evidence
hq test --quick        patch checks only, does not authorize a release
hq release             publish the tested queue as the next build
hq rehearse            repeat the install / update / back-to-official drill for a build
```

A command that stops (exit 2: a patch does not apply; 3: a decision is needed; 4: tests fail;
5: a check refuses) leaves everything where it stopped. Fix what it names and run the same
command again, or run it with `--abort`.

## When official ships a new release

The CI controller does this by itself when every patch still applies and the gate is green:
it replays the published queue, tests it, publishes the next build and notifies the owner
(`ci/publisher/README.md`). The steps below are for when it reports a failure, and for
releases on the same official version.

```
hq doctor      # how big is the job
hq sync        # replay; stops at each patch that needs a hand
hq test
hq release
```

When `hq sync` stops on a patch, first find out whether the official release now fixes that bug.
If it does, the patch goes (`hq remove … --reason …`). If not, resolve the conflict in the queue
worktree so the patch still does what it did, `git add`, and run `hq sync` again. Devices stay on
the previous build until a new one is released, so there is never a reason to rush a resolution.

## Adding a patch between official releases

When the latest build is already on the newest official release, the hosted gate can still test
and publish new patches, started by the owner: the `add` gate. Nothing about it is automatic.

```
hq add …                       # the queue must be the latest build plus the new commits
python3 -m hqlib.add_gate <work clone> <latest build tag> hq/queue      # in the CI controller checkout
git add ci/add && git commit && git push                                 # to tools
gh workflow run shadow.yml --repo Zeus-Deus/hermes-fork-ci --ref tools \
  -f mode=add -f pin=<official tag>/<its tag object>/<latest build tag>/<its tag object>
gh workflow run publish.yml --repo Zeus-Deus/hermes-fork-ci --ref tools -f run=<green gate run ID>
```

`hqlib.add_gate` writes `ci/add/<build tag object>/` (each new commit as diff and message, and an
index pinning the official base, the build and the resulting tip), replays it with the gate's own
code in scratch clones and prints that tip. It never changes the work clone. The gate runs every
check a `latest` gate runs and then stops: no publication, no phone push, no incident issue, no
repair request. Read the run. Only the owner's `publish.yml` dispatch publishes it, while the
controller, the official release and the latest build are unchanged; the build is the next number
on the same official version (`<version>-fork.<n+1>`), with both live drills and one phone push.
Afterwards put the queue on the published commit (the gate commits as the controller, with the
author date as committer date, so it differs from the local commit; the tree is the same):
`git fetch --no-tags git@github.com:Zeus-Deus/hermes-fork.git '+refs/tags/v0.0.*:refs/tags/v0.0.*'`
in the work clone, then `git reset --hard <new build tag>` in the queue worktree.

## A patch must earn its place, and leave when upstream has it

- A patch gets in after it has run in the experimental build (`hp`) for a while.
- Each patch carries tests that fail on the plain official release. `hq test` runs them there on
  every new release; when they start passing without the patch, it stops and says so.
- A patch stays until an official **release** contains the fix. A merged PR is not enough.

## What `hq release` does

1. Rechecks the queue: linear, every patch named and sourced, nothing personal in any commit,
   config and database schema versions identical to official, wire contract only grown.
2. Pushes the official base tag (unchanged) and the new build tag `v0.0.N`, and creates the
   GitHub release as a prerelease. No device sees a prerelease.
3. Rehearses that exact tag in throwaway containers: install; chats written by the build are
   read, continued and saved by plain official after switching back; everything the build stores
   is compared with what official stores for the same actions.
4. Marks the release as latest. From this moment devices are offered it.
5. Runs the update drill against the published release.

It can be interrupted at any point and run again. A tag is never moved and a number never reused.

## Test lab

Tests never run on the maintainer's own Hermes. `lab/setup-lab.sh` creates isolated containers
(rootless podman, own home, own toolchain) on this machine or another one; `lab/rt` runs a
command there against one exact commit. Set `lab_host` in `local.toml` (`"local"` or an ssh
target).

### What can be reused

For a release, run `hq test`, then `hq release`. Even a one-line change runs the full Python
suite and all three vitest roots on the **new** commit. A path or import filter is not a
release gate: for example a Desktop test reads the Python source of the web preview directly.
The patch-specific red/green and type checks still run first. `hq test --quick` is for working
on a patch; it clears any previous release receipt. A failed gate does not authorize release.

Full-suite evidence is private to `.work/suite-cache/`. The key includes the peeled commit,
command, runner, actual lab slot/container/image and the installed toolchain fingerprint. A
missing probe or an install that changes during the run cannot seed the cache. Corrupt or old
records are misses. Deleting the directory costs time, not coverage. An old `tested.json` from
before this gate does not count. Use `--full` for a periodic fresh comparison, after changing
external services the tests depend on, or when investigating a flaky result: wall clock,
network and concurrent load cannot be frozen by a cache key.

A clean queue Python run needs no base failure comparison. Otherwise counts in the upstream
summary must match the complete failure table. A previously observed base failure only waives
a current failure if that file still fails in a fresh check on the bare base. Files new to the
queue still get the two isolated retries. A red vitest root is compared by failing file, not
waived just because **some** test also fails on the base. Release rehearsals always use the
actual candidate and then the published release; they are never served from the test cache.

## Files

| | |
|---|---|
| `hq`, `hqlib/` | the tool (Python, standard library only); `python3 -m unittest discover -s tests` |
| `config.toml` | upstream, this repository, commit identity, the checks |
| `local.toml` | this machine only, not tracked: lab host, work clone, personal strings to refuse |
| `device/` | the three scripts above |
| `rehearse/` | the container drill |
| `lab/` | the test lab |
| `.work/` | not tracked: work clone, queue worktree, state of an unfinished command |

Agent rules for this repository are in the `hermes-fork` skill.
