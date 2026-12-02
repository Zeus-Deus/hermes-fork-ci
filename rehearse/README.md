# The rehearsal

`hq release` runs this twice: before a build is promoted (`candidate`) and right after
(`published`). It answers one question with real installs in throwaway containers: can a device
take this build, and can it go back to official without losing anything?

```
bash rehearse/run.sh <stage> <tag> <dist owner/repo> <upstream owner/repo> <base tag> <tip sha>
```

It runs on the lab machine itself (`hq` copies `rehearse/` and `device/` there). It needs bash,
git, curl, python3 and rootless podman, nothing else. Exit 0 means every check passed.

## What each stage proves

**candidate** (before promotion; never asks GitHub for the build's "latest release"). About 6
minutes, two containers side by side.

| Scenario | What happens | What it proves |
|---|---|---|
| `fork-then-official` | Fresh home. `device/install.sh --tag <tag>`. The build is used: a chat, the same chat continued, a one-shot chat, a rename, two named profiles, a chat in one of them, a custom skill. The build's own session list, transcripts and titles are recorded. Then `device/to-official.sh`. Official lists and exports everything, continues two of the chats, starts a new one; every Hermes process is stopped and everything is read again. | The build installs at the right commit with version `<base>+<patches>`, a saved `stable` channel and one remote. Data written by the build is read and continued by the unmodified official release: same sessions, same titles, transcripts equal message by message, profiles and skill still there. |
| `official-base` | A second fresh home with a plain official install of the base tag; the identical workload. | Gives the reference for the shape diff. |
| shape diff | The two homes are compared by shape: every SQLite schema (tables, columns, indexes, version markers), the key paths of every JSON/YAML state file, the file names (ids, hashes and times normalised), and the short enum-like strings stored in database rows. | Nothing the build writes has a shape official does not also write. |

**published** (after promotion; uses the real GitHub release). About 10 minutes.

| Scenario | What happens | What it proves |
|---|---|---|
| `official-to-fork` | Official installed with the official one-liner, the same workload, then `device/to-fork.sh`. | A real device with data can switch: `hermes update --check` says up to date on stable `<tag>`, right commit and version, one remote, no upstream-sync or push lines, and the build reads and continues chats official wrote. |
| `previous-build` | Only if an older build tag exists: install it, `hermes update --yes`. | The normal update button moves a device from the previous build to this one, including across a new official base. |
| `no-record` | The build installed by tag without the `stable` record, then `hermes update --check` and `hermes update --yes`. | A device that lost its channel record fails or holds: HEAD does not move, no remote is added, nothing is pushed. The report quotes what the updater printed. |

**Hosted shadow transport.** The server fetches complete histories for the selected release tags and the unrelated `tools` branch. This costs a full base-history download per runner, but local fixture copies hardlink the objects. Shallow servers can reject the manager ref during the installer's tag-pinned partial clone; disabling blob filters makes that retry much more expensive. The simulator instead honors the filter, queues Git requests and runs one pack worker at a time. `python3 -m unittest rehearse.test_transport` checks five concurrent HTTPS clones and lazy reads using only synthetic objects. That check does not replace a device scenario or its shape comparison.

## How the chats work without a model

`fake_model.py` is an OpenAI-compatible endpoint on 127.0.0.1 inside the container. It answers
`reply <N> to: <last user text>`, where N is the number of user messages in the request. So
"reply 3 to: …" from official on a chat the build wrote means official loaded two stored turns
and sent them. The request log is checked too: the history official sent must be exactly the
stored transcript. Chats go through the real command line (`hermes chat -q … -Q`,
`--resume <id>`, `-p <profile>`), so the real persistence code runs. No API key exists anywhere.

## Reading the report

One line per check, then the shape differences, then the result:

```
PASS  fork-then-official: fresh install: hermes --version reports 0.23.5+17 (…)
FAIL  fork-then-official: official lists the same sessions in both profiles, …
        default: local-2f13e75a0e868019bf0: message 3 differs: user: '…' -> user: '…'
INFO  …                      (a fact worth knowing; never fails the run)
Shape differences (home written by the build vs home written by official v0.23.5, same workload):
  FAIL: .hermes/state.db: column sessions.foo exists only in the fork home
  REVIEW: fork also writes .hermes/config.yaml:agent.new_key
  NOTE: only official creates .hermes/logs/…
RESULT: FAIL (2 of 58 checks failed) — candidate v0.0.7
Log: ~/.cache/hermes-fork-lab/rehearse-logs/<run id>.log
Homes kept for inspection (delete when done): ~/.cache/hermes-fork-lab/rehearse-homes/<run id>
```

- A `FAIL` line names what was expected; the indented lines under it are the evidence. The log
  has the complete output of every container, one section per scenario; search it for `[FAIL]`.
- `the scenario ran to its end` failing means a step broke (an install, a switch); the checks
  after it never ran. The lines above it show how far it got.
- Shape `FAIL`: a table, column or index only one side has, a differing schema/config version,
  or a top-level state file or directory only the build writes. This is a rule-1 stop: find the
  patch that introduced it.
- Shape `REVIEW`: the build writes a JSON/YAML key, a file below an existing state directory, or
  an enum-like value (`title_source`, `source`, `platform`, …) that official did not write in
  this run. It does not fail the run. Read each one: an unknown key official ignores is fine, a
  value official parses into an enum is not.
- Shape `NOTE`: only official wrote it. Usually timing; worth a glance.
- On failure the homes stay (about 3 GB each) so the state can be inspected:
  `<run dir>/<scenario>/home/.hermes` is the Hermes home, `<run dir>/<scenario>/home/rehearsal`
  holds the reports (`report-*.json`), the shape (`shape.json`), the model's request log and the
  logs of the install and the switch. Delete the run directory when done. On success it is
  deleted; the log always stays, and for `candidate` the two shape captures stay next to it
  (`<run id>.shape-build.json`, `<run id>.shape-official.json`).

## Limits worth knowing

- The switch to official ends on official's **latest** release. Normally that is the build's
  base; when official has already released something newer the report says so (`INFO`), and the
  read-back is against that newer release.
- GitHub's anonymous API allows 60 requests per hour per address, shared by every machine behind
  that address. The updater inside the containers needs it: `candidate` spends about 15
  requests, `published` about 30. `run.sh` checks the quota first and stops with a clear line
  when it is too low. To be independent of it, put a GitHub token with no scopes in `GH_TOKEN`
  or in `~/.cache/hermes-fork-lab/github-token` on the lab machine.
- The Desktop app, the browser tools and computer use are not installed in the containers
  (`--skip-setup --skip-browser --skip-computer-use`), and there is no systemd, so no gateway
  service: the gateway the chats start on demand is the one the updater restarts.
- A phone, Hermex and the Desktop app against the build are not covered here.

## Development

```
HQ_DIST_URL=file://$HOME/.cache/hermes-fork-lab/dist.git \
  bash rehearse/run.sh candidate v0.0.1 Zeus-Deus/hermes-fork NousResearch/hermes-agent v0.23.5 <tip sha>
```

`HQ_DIST_URL` replaces `https://github.com/<dist>.git` as the place the build is cloned from (a
`file://` repository is mounted read-only into the containers). `HQ_REHEARSE_ONLY=a,b` runs only
the named scenarios; `HQ_REHEARSE_STOP_BEFORE_SWITCH=1` ends `official-to-fork` before
`to-fork.sh`. Containers get 4 CPUs and 8 GB each (`HQ_REHEARSE_CPUS`, `HQ_REHEARSE_MEMORY`),
never run privileged, and see only their own fresh HOME and the scripts (read-only).

Files: `run.sh` (lab side: containers, report), `inside.sh` (one scenario, inside a container),
`state.py` (what a build reports, comparing reports, shape capture and diff), `fake_model.py`,
`Containerfile` (Debian slim plus what the official installer needs without sudo).
