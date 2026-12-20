# Revenue survey, 2026-12-20 (first pass)

Gross revenue unless stated (electricity is treated as free). Every figure is a
dated snapshot from live lookups made 2026-12-20 between ~22:06 and ~22:20
UTC; Pearl's difficulty is climbing and its price fell ~21% in 30 days, so
re-pull everything before acting on it.

Method. A primary lookup and a second agent (an independent Claude subagent in
a fresh context, given the questions but none of the primary figures) each
looked the figures up. The project's rule calls a monetary figure
DUAL-VERIFIED only when the primary lookup used two independent sources AND
the second agent's own lookup agrees within 10%. Every monetary figure below
carries its status: DUAL-VERIFIED, SINGLE-SOURCE (one source, however many
readers), AGENT-ONLY (only the second agent found it), NOT CROSS-CHECKED (two
sources in the primary lookup, not re-checked by the second agent) or
UNVERIFIED. Figures derived by arithmetic inherit the weakest status of their
inputs.

Deployment requirements that shape the options: outbound-only networking (no
inbound ports); GPUs handed back to other workloads within seconds; GPUs
available only part of the time; Linux.

## GPU mining, one RTX 3090 (stock clocks and firmware)

| Source | Coin (algo) | Hashrate assumed | Yield/day | Gross USD/day | Notes |
|---|---|---|---|---|---|
| hashrate.no/gpus/3090 | Pearl PRL (pearl-pow) | 125.07 Th/s @ 326 W | 1.19 PRL | $1.81 (24h avg $1.76) | |
| whattomine.com/coins/469.json?hr=125&fee=0 | Pearl PRL | 125 Th/s | 1.1667 PRL | $1.77 | |
| whattomine.com/gpus | Pearl PRL | 125.00 Th/s @ 200 W | n/a | $1.78 | the page shows $1.69 after WTM's default 5% fee |

Status of the gross payout per card ($1.77-1.81): DUAL-VERIFIED (two sites
in the primary lookup; the second agent got $1.78 on whattomine and $1.81 on
hashrate.no). The power figures (326 W vs 200 W) disagree and are not
verified.

Runners-up per card, for context (each SINGLE-SOURCE: one site per figure,
the same values seen in both lookups): hashrate.no Conflux CFX $0.85, Zano
$0.80, Firo $0.57 (gross); whattomine Quantus QPoW $0.99 and ZCL EquihashZero
$0.77 as displayed after WTM's default fee, i.e. Quantus ~$1.04 gross (5%
fee) and ZCL $0.77 (0% fee). Where the two sites differ by more than 10% (CFX,
Zano, Firo) it is the assumed hashrate. On equal gross terms Pearl pays about
1.7x the next coin (Quantus) and 2x or more the rest, which makes it the
leading candidate; the final pick depends on measured hashrate on the actual
cards, the chosen miner's fees and confinement, and how fast it yields.

Pearl facts (primary sources):
- PoUW L1 by Pearl Research Labs; the proof is an INT8 matrix multiply
  (`miner/pearl-gemm`, CUTLASS kernels; `int8` throughout `csrc/gemm`).
  github.com/pearl-research-labs/pearl, latest release v1.6.3 (2026-12-16).
- The OFFICIAL miner (vLLM plugin) supports only sm90 (H100/H200) per its
  README. The 3090-capable miners Kryptex lists are closed-source third-party
  builds: SRBMiner-MULTI, BzMiner, PeakMiner, ForgeMiner (Docker images exist
  for PeakMiner and ForgeMiner) and lpminer. Two GitHub repositories present
  themselves as open Pearl miners: akoyapool/akoya-miner (no license file,
  last push 2026-06-08) and puneet-mehta/pearl-hashrate-miner (Apache-2.0,
  last push 2026-05-28). Neither is evaluated yet (3090 support, pool
  compatibility, hashrate).
- "The algorithm relies on tensor cores" (Kryptex guide). Under the current
  mainnet (INT8) rules, anything that only raises a GeForce card's
  FP16/BF16/TF32 tensor throughput may not help. Unverified inference from
  GA102 spec sheets: INT8 is not throttled on GeForce cards, so expect little
  or no gain. Only a benchmark on the actual cards settles it.
- MAJOR RISK, a planned hard fork to FP8. PIP-3 (draft, created 2026-07-30,
  github.com/pearl-research-labs/pips, PIPS/pip-0003.md) replaces the INT8
  certificates with a floating-point protocol: "quantization to FP8 (E4M3)
  followed by matrix multiplication"; outputs are hardware-dependent, so "the
  miner is required to declare the hardware it uses in advance". Release
  v1.6.2 (2026-12-10) says FP8 proof verification is live on testnet and
  testnet2 and "Mainnet FP8 activation remains unscheduled"; its fixtures
  name H100 and B200. The RTX 3090 (Ampere, sm_86) has no FP8 tensor cores.
  Whether a 3090 can mine at all after activation (as a declared hardware
  type, or by computing FP8 products on FP16 tensor cores) is UNKNOWN. Treat
  the GPU revenue below as lasting only until that fork, with no date set.
- Price $1.52: CoinGecko `pearl-2` 22:08 UTC and hashrate.no/coins/PRL $1.53
  (primary); the second agent read CoinGecko $1.52 and CoinMarketCap $1.521.
  DUAL-VERIFIED.
- Listed on Coinbase Exchange and Kraken (USD pairs), Gate, BigONE, LBank,
  MEXC and SafeTrade; 24h volume ~$5.9M; all-time high $2.48 on 2026-11-23;
  -20.6% over 30 days; market cap ~$630M (CoinGecko only: SINGLE-SOURCE).
- Network emission ~848k PRL/day: block time 212 s, reward 2081.5 PRL
  (whattomine). At $1.52 that is ~$1.29M/day; hashrate.no shows $1,281,636
  (NOT CROSS-CHECKED).
- Pool fees: Kryptex PPS+ 3%, SOLO 1% (the pool's own page, a primary source,
  read in both lookups). PearlFortune 5% (stated on Kryptex's comparison
  article, a competitor's page: SINGLE-SOURCE).

Four cards, 100% of the time: gross 4 x $1.77-1.81 = $7.08-7.24/day
(DUAL-VERIFIED inputs). After Kryptex PPS+ 3% and a 0-2% miner fee:
$6.73-7.02/day, about $205-213 per 30.4-day month at this snapshot's price and
difficulty (AGENT-ONLY, because the miner fees are AGENT-ONLY, see below).
The hashrate.no 24h average ($1.76) is SINGLE-SOURCE.

## CPU mining, Threadripper 7970X

- RandomX hashrate (xmrig.com/benchmark, 7970X, 64 threads): best 43.5 kH/s
  (v6.25.0), most results 35-43.5 kH/s, some much lower (tuning, hugepages).
  A host without hugepages configured would start at the low end.
- whattomine Monero at 43.5 kH/s: $1.17/day (0.00304 XMR), no fee.
- hashrate.no: 7950X at 21.89 kH/s earns $0.61/day, i.e. $0.028 per kH/s;
  scaled to 43.5 kH/s, $1.21/day. (No 7970X page on hashrate.no.)
- XMR $385.97 (CoinGecko, 22:09 UTC); whattomine's own rate implies ~$384.5
  (0.0082888 BTC at its BTC conversion). The second agent read CoinGecko
  $385.88 and CoinMarketCap $387.26. DUAL-VERIFIED.
- Merge-mining Tari alongside Monero adds about $0.01/day per whattomine
  (AGENT-ONLY).
- So, gross: $0.94-1.21/day across the 35-43.5 kH/s range, about $29-37 per
  30.4-day month, before the share of the CPU the machine's own work takes.
  Status: SINGLE-SOURCE by the weakest-input rule. The per-kH/s revenue
  rates are DUAL-VERIFIED (both sites, both lookups: $1.17 and $1.21 at
  43.5 kH/s), but the 35-43.5 kH/s hashrate range comes only from xmrig.com's
  benchmark list (read in both lookups); the low end is a linear
  extrapolation.
  A 0% pool (e.g. P2Pool) plus XMRig's default 1% donation (AGENT-ONLY)
  would take about 1% off.

## GPU rental marketplaces

Excluded by a hard constraint documented on the platform's own pages. The
primary lookup re-read only Vast.ai's hosting overview; every other row is the
second agent's quote (AGENT-ONLY), so those exclusions are as strong as that
one reading.

| Platform | Blocking constraint |
|---|---|
| Vast.ai | setup includes "opening network ports on the router"; "Clients require open ports to directly connect to the machine for most jobs"; hosts must "honor the terms of each rental contract until its rental end date" (docs.vast.ai hosting overview, primary). Per the agent: >= 3 direct open ports, "Machines behind CGNAT or a shared ISP IP cannot be used", "Dedicated machines only... personal workloads will automatically fail verification", "You cannot take the machine offline until every active rental contract has ended". |
| Clore.ai | ports 22, 8080, 3000-4000 "must be accessible from the internet" |
| Akash | inbound 80/443/8443/8444/30000-32767, public IP or DDNS |
| Salad | Windows 10/11 only, and the deployment is Linux; "Linux is a closed beta for large fleet operators only"; "Only one GPU is used" |
| RunPod Community | no longer accepting hosts |

Unresolved (not shown to be excluded):

| Platform | Status |
|---|---|
| io.net | while online, a 3090 must stay <= 20% GPU / 30% CPU busy with the owner's own work or be blocked and have rewards slashed; its docs say to pause the worker before using the GPU yourself; 200 IO stake per card. Whether a fast pause satisfies the take-back requirement, and whether it needs inbound ports: UNVERIFIED. |
| TensorDock | host page now reads "TensorDock is now Lightning AI"; whether hosting continues is UNVERIFIED |
| Nosana | 1 GPU per PC (so at most one card), Linux supported; whether it works without inbound ports, its host rates and its take-back rules are UNVERIFIED; paid in NOS |

Rates, for scale only:
- Vast.ai renter price per 3090-hour: the second agent's median $0.203 (64
  live offers) and the primary lookup's median $0.214 (same API, ~22:20 UTC,
  normalised per GPU, range $0.069-0.379) agree within 10%, but both read one
  source, so SINGLE-SOURCE. What a host keeps (~75-80% per Vast's own article
  as quoted by the agent, AGENT-ONLY), the derived host earnings
  ($0.203-0.214 x 0.75-0.80 = ~$0.15-0.17/h) and 3090 occupancy (no platform
  publishes it) are UNVERIFIED.
- Salad host-side mean $0.0881 per running hour (salad.com/earning-rates JSON,
  Dec 13-19): AGENT-ONLY. Salad renter prices for a 3090, $0.090-0.200/h by
  priority tier (salad.com/pricing): SINGLE-SOURCE.
- Security notes (AGENT-ONLY): a Vast host-file-read symlink exploit (fixed
  2025-06-30); CVE-2025-23266 "NVIDIAScape", a container escape in NVIDIA
  Container Toolkit fixed in 1.17.8 (affected versions and configurations as
  listed in NVIDIA's security bulletin, not re-checked here).

Conclusion: Vast's renter price ($0.203-0.214 per GPU-hour, before Vast's
cut; SINGLE-SOURCE) is about 2.7-2.9x Pearl's gross mining revenue per
GPU-hour ($1.77-1.81/day = ~$0.074-0.075/h), but what a host would actually
keep is UNVERIFIED. Five platforms are excluded by the deployment
requirements: Vast.ai (confirmed in both lookups), Clore.ai, Akash, Salad and
RunPod Community (AGENT-ONLY). io.net, TensorDock and Nosana are
unresolved (Nosana could use one card at most). Relaxing a requirement (e.g. a
paid relay with public ports, or giving up fast take-back) would be a
different security bargain and is the owner's call.

## Added by the second agent only (AGENT-ONLY unless noted)

- Pearl miner fees: Kryptex KRig 0% (the primary lookup also saw "Made by
  Kryptex - 0% dev fee" on pool.kryptex.com/prl); SRBMiner 2% (its GitHub);
  OPMiner 0.5%, OneZeroMiner 1%, BzMiner 2%, PeakMiner 2% (hashrate.no test
  2026-11-28, which also found PeakMiner over-reports hashrate by ~1.5%).
  LuckyPool 1%.
- minerstat lists a "Pearl" at $0.05: a ticker collision with another token,
  so minerstat's Pearl data (including its price history) is not used here.
- CPU alternatives at 40 kH/s are all ~$0.8-1.15/day (QRL, EPIC-RandomX,
  VRSC, XDAG, XTM); none beats Monero by enough to justify a thin market.
- Qubic no longer mines on CPUs for Monero (retired at Epoch 210); no figure.
- Monero RandomX v2 has been on a test network since 2026-10-05; mainnet date
  unconfirmed (secondary sources). CPU hashrates will change when it ships.

## Bottom line (first pass)

- Theoretical ceiling at 100% availability and this snapshot's prices: GPUs
  ~$205-213 per month after pool and miner fees (Pearl; AGENT-ONLY because of
  the miner fees, gross inputs DUAL-VERIFIED); CPU ~$29-37 per month gross
  (Monero; SINGLE-SOURCE because of the benchmark hashrates). Neither is measured on the
  actual machine yet, and real revenue scales with how much of the time the
  cards and cores are free.
- Pearl's planned FP8 hard fork (unscheduled) may end or sharply cut 3090
  mining; see "MAJOR RISK" above.
- The owner chose GPU mining only for now; CPU mining is skipped.
- Pearl is the leading GPU candidate (~1.7x the runner-up on gross terms
  today), pending an on-host benchmark. The established 3090-capable Pearl
  miners are closed source (two lesser-known public source repositories, one
  Apache-2.0 and one with no license file, are not yet evaluated), and its
  per-card payout is falling as difficulty rises.
- GPU rental: Vast.ai, Clore.ai, Akash, Salad and RunPod Community are
  excluded (Vast in both lookups, the others AGENT-ONLY); io.net, TensorDock
  and Nosana are unresolved.
