# `saariuslystoned/osrs-player`

Live Old School RuneScape (OSRS) player actuator, survival guard, session supervisor, skills, and quest/skilling playbooks.

## Three-Repo Triad

| Repository | Responsibility | Boundary |
| --- | --- | --- |
| **`saariuslystoned/osrs-terminal`** | Read-only RuneLite RPC plugin, terminal TUI, pathing/UI planners, atlas | Strictly **read-only** telemetry & planning — zero input injection |
| **`saariuslystoned/osrs-player`** *(this repo)* | Live CUA actuator (`cua-driver`), 3-Tier execution loop (`fast-step`, `verified-click`, `decision_judge`), `combat_guard.py` (T3++), `session_supervisor.py` (`#16` + 5-block renewal), `pi-player` launcher, skills & playbooks | Owns live desktop input under `/tmp/osrs-cua-input.lock`; reads state via `osrs-terminal` RPC |
| **`saariuslystoned/osrs-twin`** | Offline digital twin, discrete-event & CRN simulators, roadmap/survival Monte Carlo models | Strictly offline simulation & optimization — zero live client control |

## Key Components

- **`pi-player` & `tools/pi-player.ts`**: `omp` / Pi session launcher with `HYBRID_A` model routing, programmatic compaction (`turn 115`), and hard turn-cap rotation (`turn 125`).
- **`rs` & `tools/`**:
  - `cua_backend.py`: Persistent `cua-driver` session, cross-process `fcntl.flock` (`/tmp/osrs-cua-input.lock`), and HTTP keep-alive RuneLite RPC client.
  - `fast_step.py`, `verified_click.py`, `use_object.py`: Tier-0 deterministic UI/walking/banking/GE/dialogue/equip/interaction loops with zero-screenshot RPC verification.
  - `decision_judge.py`: Tier-1 fail-closed ambiguity/recovery judge routed via `external-judge-cli` (no raw API keys in player env).
  - `combat_guard.py`: `<250ms` 24/7 survival daemon (HP eat, lowest-dose Prayer potion sip, T3++ Quick-Prayer policy with fail-closed `varbit 4102 == 0` guard).
  - `session_supervisor.py` + `com.smoky.osrs-session-supervisor.plist.example`: Single-host `~18h/24h` unpredictable 5-block session supervisor enforcing the 5h00m drain cap, 8-tick safe logout, and single-attempt zero-keystroke `#16` resume.
- **`.agents/skills/osrs-play/SKILL.md`**, **`AGENTS.md`**, **`ROADMAP.md`**, **`SHOPPING.md`**, **`playbooks/`**: Compact player instructions, progression roadmap, GE manifest, and on-demand playbooks.
- **`tools/contribute_dataset.py` & `tools/validate_shard.py`**: Privacy-first local scrubber, zero-leak validator, and 1-command Hugging Face PR contributor CLI.

## Open Dataset & Community Contributions (`182,676` Turns)

We maintain an open, Apache-2.0 action-selection & DPO trajectory corpus on Hugging Face: **[`freesilicon/osrs-agent-corpus`](https://huggingface.co/datasets/freesilicon/osrs-agent-corpus)** (`v8` modern runner/shortlist grammar + `v7` historical turns).

Contribute anonymized `osrs-player` sessions or zero-ban-risk [`osrs-twin`](https://github.com/saariuslystoned/osrs-twin) synthetic rollouts in one command (strips `--redact-name`, paths, IPs, emails, worlds, and wall-clock dates locally before upload):

```bash
pip install pyarrow huggingface_hub
python3 tools/contribute_dataset.py \
  --input ~/.osrs-player/daemon_dpo.jsonl \
  --handle your_handle \
  --engine osrs-player \
  --redact-name YourRSN \
  --push-pr
```

## Verification

```bash
python3 -m unittest discover -s tools/tests -p 'test_*.py' -v
```

Runtime checkpoints (`CHECKPOINT.md`), session logs (`*.jsonl`, `*.log`), and credentials are excluded via `.gitignore` and never committed.
