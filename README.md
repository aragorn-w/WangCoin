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
- `profiles/`: one file per coin, miner and pool that may be run. A coin has one
  pool at a time: all installed profiles of a coin name the same pool, and
  installing the profiles of another pool changes it. The job that watches
  payouts reads LuckyPool and Kryptex, and does not yet judge the work that
  Kryptex credits. Kryptex starts a new address with a payout threshold of 1
  coin, too low for the exchange: raise it to 5 coins or more on the pool's site
  right after the first share, or the job stops mining there once an eighth of
  that threshold is at the pool; the job counts what the pool shows as confirmed
  and unconfirmed together. The job can measure no rate at Kryptex, so a profile
  there gets its entry in the controller's `rates.json` by hand, from the rate
  of the same miner at a pool whose work the job does count.
- `tests/`: unit tests, and the live tests for an installed host.

This repository is public. Host-specific details (hostnames, GPU UUIDs, paths,
network layout), wallet addresses, pool credentials and keys live only on the
host: populated configuration goes in `local/` (ignored by git). `.gitignore`
ignores every top-level path that is not explicitly allowed, so a new
directory, or a placeholder template (`*.example`), is published only after
an allow rule is added for it on purpose.
