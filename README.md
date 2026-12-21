# ReleaseSynth: Scaling Data from Software Evolution for Long-Horizon Coding Agents

![ReleaseSynth overview](Overview.png)

## 🧠 Introduction

ReleaseSynth is a pipeline that turns the version transitions of real repositories into executable
feature-implementation tasks for training long-horizon coding agents. A version transition is a pair of releases
A → B of one repository. ReleaseSynth splits the release notes of a transition into individual changes, matches the
changed files to the changes they implement, and builds a Docker environment at B that holds the toolchain and the
dependencies only. It then masks one feature at a time in B: the removed implementation becomes the reference
solution, and hidden tests that fail on the masked code and pass with the solution become the test oracle.

The file-level matching adapts DecompSynth from [SWE-Chain](https://github.com/CUHK-ARISE/SWE-Chain), which aligns
release notes with diff hunks.

In the paper, ReleaseSynth synthesizes 45,262 tasks from 8,604 transitions in 6,062 repositories across 10
programming languages. With DeepSeek-V4.1-Flash-1017 and Claude Code as the teacher, 19,461 of these tasks are rolled
out successfully, and fine-tuning Qwen3.6-27B, Qwen3.6-35B-A3B and Qwen3.8-27B on the rollouts improves all three
models on DeepSWE v1.1, with Qwen3.6-27B rising from 13.3% to 33.3%.

This repository implements the first three of the four stages in the figure: mining version transitions, preparing
seeds (change extraction, file matching, environment build) and synthesizing verified tasks. The distillation stage,
which runs the exported tasks with a teacher agent and fine-tunes on its successful trajectories, is described in
the paper and is not part of this repository.

## 🚀 Quickstart

```bash
# 1. Install (Python >= 3.11, uv) and set a GitHub API token
uv sync
export GITHUB_TOKEN=<token>

# 2. Build the agent container image and install the docker wrapper - see "Agent setup" below
docker/agent_image/build.sh
bash docker/install_docker_shim.sh

# 3. Discover repositories and mine their version transitions (no model)
uv run ingest chain discover --repos <owner>/<name>,<owner>/<name>
uv run ingest chain collect --bumps major,minor

# 4. Prepare seeds on your model endpoint: extract changes, match files, build the environment at B
#    (Codex by default: BASE_URL is the root that serves the Responses API)
BASE_URL=http://127.0.0.1:8000/v1 MODEL=<model> bash scripts/extract.sh --once
BASE_URL=http://127.0.0.1:8000/v1 MODEL=<model> bash scripts/match.sh --once
BASE_URL=http://127.0.0.1:8000/v1 MODEL=<model> bash scripts/build.sh --once

# 5. Synthesize and verify one task per feature seed, then export the accepted tasks
#    (Claude Code by default: BASE_URL is the root that serves the Anthropic Messages API, without /v1)
BASE_URL=http://127.0.0.1:8000 MODEL=<model> BATCH=demo bash scripts/synth.sh
uv run ingest chain synth-export --batch demo --out tasks/
```

The host needs `git`, Docker, `zstd` and bubblewrap (`bwrap`), plus the CLI of the scaffold in use. Generated data
goes to `data/` and agent workspaces to `outputs/`; both are gitignored. Every stage is resumable: a record changes
only when a unit of work finishes, and a rerun skips what already succeeded.

## 🛠️ Agent setup

Steps 4 and 5 run one coding agent per unit of work, through the CLI of a scaffold and against one model endpoint: a
base URL and an API key, typically a locally deployed model.

| Scaffold | Default for | Install | Endpoint |
|---|---|---|---|
| `codex` | extract, match, build | [Codex CLI](https://github.com/openai/codex) on the host; `docker/agent_image/build.sh` installs the host's version into the agent image | serves the OpenAI Responses API; `BASE_URL` is its root, with `/v1` |
| `claudecode` | synth | [Claude Code CLI](https://github.com/anthropics/claude-code) on the host; the runner mounts the binary into the agent container | serves the Anthropic Messages API; `BASE_URL` is its root, without `/v1` |

Each `scripts/<stage>.sh` takes the endpoint and the agent settings as environment variables and passes everything
after its name on to the stage command, so `bash scripts/build.sh --check-config` prints the resolved settings
without calling a model.

| Input | Meaning |
|---|---|
| `BASE_URL` | the model API (required) |
| `API_KEY` | its key (default `EMPTY`, for a local server that checks none) |
| `MODEL` | the model name the endpoint serves (required) |
| `SCAFFOLD` | the agent CLI: `codex` or `claudecode` |
| `CONCURRENCY` | agent sessions at once |
| `EFFORT` | reasoning effort: `low`, `medium`, `high`, `xhigh` |
| `TIMEOUT` | seconds per agent session |
| `BATCH` | `scripts/synth.sh` only: the label of the records this run writes (required) |

Extract and match agents only read a checkout: they run on the host under bubblewrap. Build and synth agents build
images and start containers: they run inside the agent container (`ingest-runtime:v1`), reach the host's Docker
daemon through its socket, and every `docker` call they make goes through a wrapper (`docker/docker_shim.py`). The
wrapper limits the image and container names an agent may use to those of its own task, labels its images for
cleanup, caps the CPUs and memory of the containers it starts, and refuses `prune` and mass removals. The daemon's
socket is taken from `DOCKER_HOST` (a `unix://` address) or, when that is unset, the rootless socket
`/run/user/<uid>/docker.sock`; with a rootful daemon, export `DOCKER_HOST=unix:///var/run/docker.sock`.

## ⚙️ Pipeline

| Module | Role | Entry points |
|---|---|---|
| **Discover & Mine** | Records each repository's tags and build files, then mines its major and minor version transitions with their release notes and code differences, and filters them. No model is called. | `ingest chain discover`, `ingest chain collect` |
| **Extract + Match** | One agent splits the release notes of a transition into typed changes with their issues and PRs; another assigns every changed file to the changes it implements, or to none, batch by batch. | `scripts/extract.sh`, `scripts/match.sh` |
| **Environment Build** | An agent builds one Docker image per transition at B that holds the dependencies only, with scripts that rebuild the project offline and run its tests. The harness replays both before it accepts the image. | `scripts/build.sh` |
| **Task Synthesis** | An agent masks one feature in B, writes the task instruction and the hidden tests. The harness cuts the mask, test and solution patches, verifies the task end to end and exports it. | `scripts/synth.sh`, `ingest chain synth-export` |

A seed is one feature change of a transition together with the files that implement it, on a transition whose
environment was built; every seed becomes at most one task. [`ingest/chain/README.md`](ingest/chain/README.md) is the
reference for every stage: inputs, outputs, filters, record fields and the acceptance gates.

## ✅ Task verification

A task is recorded only when it passes six gates, which run it the way it will be used: the solver works without
network access, and a separate container grades the result.

| Gate | Checks |
|---|---|
| **G1 Environment** | The task's `setup.sh` runs in the environment image without changing tracked files or building the project, and the paths on the cleanup list are deleted. |
| **G2 Mask** | The mask patch applies, the masked project builds, the hidden tests apply, and the existing tests that the mask left alone still pass. |
| **G3 Leak** | The file system of the task image is scanned for the removed code. Every finding has to be deleted or justified, and the instruction may not quote removed lines. |
| **G4 Masked code** | The original tests that the mask edited or deleted are restored, then the hidden and the restored tests run on the masked code. |
| **G5 Reference solution** | With the solution patch applied, every hidden test passes. Tests that fail on the masked code and pass with the solution are fail-to-pass (F2P); tests that pass on both are pass-to-pass (P2P). A task needs at least 10 F2P tests. |
| **G6 Shipped task** | The task package is built exactly as it is exported, the reference solution is submitted the way a solver submits its work, and the package's own verifier has to grade it as solved. |

A rejected delivery goes back to the same agent session for one correction.

## 📦 Task package

`ingest chain synth-export` writes each accepted task as one directory in the task layout of DeepSWE:

```
<instance_id>__<change_id>/
├── instruction.md           # the task: required behavior and public interfaces, no implementation details
├── task.toml                # resources, time limits and network modes of the solver and the verifier
├── environment/
│   ├── Dockerfile           # FROM the environment image of release B, then build_task_image.sh
│   ├── build_task_image.sh  # setup, cleanup, mask, git history cut to a single commit
│   ├── setup.sh             # dependencies the task needs beyond the environment image
│   ├── clean.txt, clean.py  # the cleanup list and the script that applies it
│   └── mask.patch           # removes the feature from release B
├── tests/
│   ├── test.patch           # the hidden tests and the restored original tests
│   ├── test.sh, grader.py   # the verifier
│   ├── rebuild.sh           # builds the project from source, offline
│   └── config.json          # the F2P and P2P test ids
└── solution/
    ├── solution.patch       # the reference solution
    └── solve.sh
```

## 🧪 Run it on your own repositories

- **Repository lists.** Besides `--repos`, `ingest chain discover --pool <files>` reads JSONL files with one
  `{"repo": "<owner>/<name>"}` object per line; `language`, `stars` and `topics` are used when present and fetched
  from GitHub otherwise.
- **Transitions.** `ingest chain collect` keeps one transition per major version by default and `--bumps major,minor`
  adds the minor ones, at most two per repository and kind. It requires 1,500 characters of release notes, 300 changed
  code lines and 5 changed code files; dropped transitions are written with their reason.
- **Scale.** `CONCURRENCY` sets the agent sessions of a stage; `--limit` and `--only` bound a run. Extract, match and
  build keep watching for new transitions unless `--once` is given.
- **Seeds.** `ingest chain synth` takes feature changes by default (`--types feature`); `--seeds <jsonl>` narrows a
  run to a list of `{"instance_id", "change"}` rows.

Runtime configuration read from the environment:

| Variable | Use |
|---|---|
| `INGEST_GIT_MIRRORS` | pool of bare git mirrors (default `data/mirrors`); `--mirrors` overrides it per command |
| `INGEST_AGENT_SANDBOX` | host-side agents run under bubblewrap (the default); `off` runs them bare |
| `INGEST_AGENT_CONTAINER_IMAGE` | the image that build and synth agents run in (default `ingest-runtime:v1`) |
| `INGEST_DOCKER_SHIM` | the docker wrapper mounted into agent containers (default `~/bin/docker`) |

## 🧩 Repository layout

```
ReleaseSynth/
├── README.md
├── pyproject.toml, uv.lock        # Python >= 3.11, managed with uv
│
├── scripts/                       # one script per agent stage: endpoint and agent settings as KEY=value inputs
│   └── extract.sh, match.sh, build.sh, synth.sh
│
├── docker/
│   ├── agent_image/               # image of the container that build and synth agents run in
│   ├── docker_shim.py             # the docker wrapper those agents work through
│   └── install_docker_shim.sh     # installs the wrapper as ~/bin/docker
│
├── ingest/
│   ├── cli.py                     # entry point: `ingest chain <command>`
│   ├── chain/
│   │   ├── README.md              # reference for every stage
│   │   ├── collect/               # Discover & Mine: repositories, versions, transitions, diff sizes
│   │   ├── extract.py             # change extraction
│   │   ├── matching.py            # file-level matching (batching.py, sizes.py)
│   │   ├── build.py               # environment build and its harness check
│   │   ├── synthesis.py           # task synthesis, gates G1-G6, export
│   │   ├── grader.py              # cuts the patches, settles F2P/P2P, grades a run; shipped in every task
│   │   ├── stages.py              # scheduling of extract, match and build
│   │   ├── store.py, synthdb.py   # the data layers: JSONL files, chain_seed.db, chain_synth.db
│   │   └── prompts/               # agent prompts and the scripts the harness runs in containers
│   ├── scaffolds/                 # Codex and Claude Code wrappers, and the runner that starts them
│   └── utils/                     # Docker naming, GitHub client, git mirrors, JSONL
│
└── tests/                         # pytest suite: needs neither a model endpoint nor a Docker daemon
```

## Citation

If you use ReleaseSynth in your research, please cite:

```bibtex
@article{lam2026releasesynth,
  title={{ReleaseSynth}: Scaling Data from Software Evolution for Long-Horizon Coding Agents},
  author = {Man Ho Lam and Chaozheng Wang and Zongjie Li and Ting Peng and Yulun Wu and Hange Liu and Jen{-}tse Huang and Terry Yue Zhuo and Michael R. Lyu},
  journal={arXiv preprint arXiv:2612.01824},
  year={2026}
}
```

<a href="https://www.star-history.com/?repos=donaldlamnl%2Freleasesynth&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=donaldlamnl/releasesynth&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=donaldlamnl/releasesynth&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=donaldlamnl/releasesynth&type=date&legend=top-left" />
 </picture>
</a>
