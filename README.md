# WangCoin

Mining cryptocurrency on a workstation's spare compute, always yielding to
everything else that runs on it. Electricity is treated as free; the goal is the most revenue per month. The
current plan mines on the GPUs (4x RTX 3090) only; CPU mining was evaluated
and set aside for now.

- `research/`: dated surveys. Prices and payouts in them are snapshots that go
  stale within days: re-check them before acting.
- `src/`: the programs: the controller that decides when a card may be mined on,
  the job that watches prices and payouts, the installer, a GPU test program.
- `units/`: the systemd units that confine the miners.
- `profiles/`: one file per coin, miner and pool that may be run.
- `tests/`: unit tests, and the live tests for an installed host.

This repository is public. Host-specific details (hostnames, GPU UUIDs, paths,
network layout), wallet addresses, pool credentials and keys live only on the
host: populated configuration goes in `local/` (ignored by git). `.gitignore`
ignores every top-level path that is not explicitly allowed, so a new
directory, or a placeholder template (`*.example`), is published only after
an allow rule is added for it on purpose.
