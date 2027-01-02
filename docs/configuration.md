# configuration

setting it up from scratch, step by step:

- **[setup-cloud.md](setup-cloud.md)** — aws: the role, the cost and
  usage report, the first scan, helm or docker.
- **[setup-onprem.md](setup-onprem.md)** — vmware: the vcenter
  read-only account, the rate card, kubernetes as a source. also covers running
  both estates in one release.
- **[setup-proxmox.md](setup-proxmox.md)** — proxmox ve: the read-only token, the rate
  card, backups, a datacenter manager.

the reference below is the same keys, one by one.

one yaml file — see `clont.example.yaml` for the full thing. point `$CLONT_CONFIG`
at it, or drop a `clont.yaml` in the working directory; `clont run --config <path>`
beats both.

- the file is **validated on startup** (pydantic), so a typo fails fast with a
  clear message instead of silently doing nothing.
- if there's no config file, clont **writes one with defaults** and carries on. not when
  `CLONT_PVE_HOST` or `CLONT_VSPHERE_HOST` is set, then the env is the config.
- cloud access (`role_arn`) lives in the config, not on the command line. see
  [docs/iam.md](iam.md).

the yaml is the only source of truth — no field is overridable by an env var.
`CLONT_CONFIG` just points at the file.

a few more env vars are for a first look. a site from the env counts only while the yaml
has no `onprem:`, your current aws creds only while it names nothing at all:

| env var | what it does |
|---|---|
| `CLONT_VSPHERE_HOST`, `_USER`, `_PASSWORD` | one vcenter, as a site called `vcenter` |
| `CLONT_PVE_HOST`, `_USER`, `_PASSWORD` | one proxmox cluster, as a site called `proxmox` |
| `CLONT_VSPHERE_CA_BUNDLE`, `CLONT_PVE_CA_BUNDLE` | pem of a private ca |
| `CLONT_VSPHERE_INSECURE`, `CLONT_PVE_INSECURE` | `1` skips the certificate check |
| `CLONT_AWS_REGIONS` | regions to scan with your current aws creds, comma separated |
| `CLONT_AWS_CURRENT_CREDS` | `0` leaves your current aws creds alone |

a site from the env is priced off a default card per host, and the report says so.

## the settings

**top level**

- `interval_seconds` (int, default `300`) — how often the agent runs a cycle.
- `lookback_days` (int, default `1`) — window for cost / metric queries.
- `log_level` (enum, default `info`) — the daemon's own log volume:
  `debug` / `info` / `warning` / `error` / `critical`. not the same as
  `channels.log.min_severity`, which decides which *events* get logged.
  `debug` opens clont's own loggers only; boto/urllib3 stay at `info`, since
  at debug they print signed headers and live sts credentials.
- `aws` (map, default `{}`) — accounts to watch, keyed by alias.
- `onprem` (map, default `{}`) — your own sites, keyed by alias.
- `kubernetes` (map, default `{}`) — clusters to read, keyed by alias.
- `channels` (object, default log only) — where events go.
- `api` (object, default `null`) — optional uplink to a clont server, see
  `api` below.

**`aws.<alias>`** — one entry per account. the alias (`prod`, `staging`, whatever)
shows up in notifications and event keys, so two accounts never collide. add
another account by adding another key.

one alias = one aws account, not one environment. if prod, staging and dev all
live in the same account, keep a single entry and drop the rest: two aliases on
the same `role_arn` (or the same cur) read the same data twice, so every event,
spend line and notification comes out twice, once per alias. split environments
inside one account with tags (`finops.nonprod_tags`), not with aliases.

- `role_arn` (str, default `null`) — the read-only role clont assumes (via irsa on
  eks). left out, it uses the credentials it runs with as they are.
- `regions` (list of str, default `[]`) — regions to query.
- `external_id` (str, default `null`) — sts external id, if you use one.
- `cur` (map, default `null`) — your cost and usage report in s3, the free spend
  source: `bucket`, `report_name`, `prefix`, `region` (default `us-east-1`),
  `refresh_minutes` (default `60`) and `include_linked` (default `false` — keep
  only this account's rows out of a payer report; `true` reports every linked
  account under its own alias). three more decide what a day's spend *means*:
  `amortize` (default `true` — spread ri / savings-plan fees over their term, so
  an all-upfront commitment isn't a one-day spike), `include_credits` (default
  `true`; `false` gives gross spend, before credits and refunds) and
  `include_tax` (default `true`). cur 2.0 or legacy cur, gzip csv only;
  setup is in [docs/iam.md](iam.md). optional: left out, clont looks the
  export up itself at startup (`bcm-data-exports`), so set it only to override.
  no export found, no `cur`, and no `finops.allow_cost_explorer` means no spend
  data.
- `members` (map, default `null`) — payer only: discover the org's accounts with
  `organizations:ListAccounts` and assume `role_name` in each, with optional
  `include` / `exclude` account-id lists. members inherit these regions and get no
  cur of their own, so org spend still comes from the payer report once.

if one account's role can't be assumed at startup, clont warns and keeps going
with the rest. it only gives up if *no* account authenticates.

**`onprem.<site>`** — one entry per site of your own iron.

- `rate_card` (map) — what the site costs a month, all of its clusters together:
  `hardware_capex` + `lifetime_months` (or `hardware_amortization` directly),
  `power_and_cooling`, `rack_and_network`, `licenses`, `support`, `staff`. every
  line is optional, only the merge of site + cluster has to price something — and
  it's checked at startup, not at the first collection.
- `weights` (map, default `{cpu: 0.5, ram: 0.3, storage: 0.2}`) — how the pool
  cost splits. must sum to 1.0.
- `clusters` (map, default `{}`) — per-cluster `rate_card` / `weights` that
  override the site's, line by line. optional: clont finds the clusters itself,
  this only prices the ones that differ. the clusters that don't name a line share the
  site's: a core, a GiB of ram and a GiB of disk cost the same in each of them, and
  nothing is charged twice. two datacenters behind one vcenter can each hold a `prod`
  cluster: `DC0/prod` is that one alone, a bare `prod` one card for both. a name that
  fits nothing is logged and nobody pays its card. `nodes` under a cluster gives single
  nodes a card of their own, the rules are in
  [setup-onprem.md](setup-onprem.md#4-write-clontyaml).
- `inventory` (map, default `null`) — where to read the site, next block. leaving it
  out is fine: the site is priced and idle, which is the normal state while the
  read-only account is still being granted.
- `subscription`, `network`, `backup` (maps) — proxmox only, below.

every other `onprem:` site is read as a peer, so a datastore or storage two sites share
keeps both sides' disks live. a site with no `inventory` (or one that didn't come up) is
a peer clont can't read, then the findings on what it may share say low confidence.

`inventory`:

- `kind` (enum, default `vsphere`) — `vsphere` or `proxmox`.
- `endpoint` (str, **required**) — host, no scheme.
- `username` (str, **required**) and exactly one of `password` / `password_env`. on
  proxmox `user@realm!token` is an api token and the password is its secret.
- `port` (int, default `443`, on proxmox `8006`, through pdm `8443`).
- `verify_ssl` (bool, default `true`) and `ca_bundle` (str, default `null`) — the pem
  of a private ca, instead of turning tls off.
- `usage_window_days` (int, default `14`, max `30`) — `0` reads no usage, and then
  every vm is billed what it reserved with no idle / rightsize advice.
- `browse` (bool, default `true`) — on vsphere the daily waste pass lists vmdk/vmx files
  for datastore gc, which needs `Datastore.Browse`; without the grant it warns and the
  storage gap stays a size. on proxmox it is the leftover volume check. `false` skips
  either.
- `cns_clusters` (map, default `{}`) — vsphere: cns container cluster id ->
  `kubernetes:` cluster name, required for `cns-leftover`. map an id only if no other
  cluster runs with it, clont can't tell two clusters with one csi `cluster-id` apart.
- `tag_keys` (list, default `[owner, team, env, environment, cost-center, costcenter,
  app, project]`) — proxmox: the keys a flat guest tag is split on, `owner-alice` ->
  owner=alice.
- `shared_storages` (list, default `[]`) — proxmox: storage ids a cluster clont doesn't
  read also uses. no volume on them is called a leftover.
- `backfill` (bool, default `true`) — proxmox: the spend window's past days are put back
  off each node's and guest's month rrd, so the first run has a month to date. a day every
  node was off counts, the card is paid then too. `false` prices the pass's own day only.
- `via` (enum, default `direct`) — proxmox: `pdm` reads every pve remote of a proxmox
  datacenter manager, `endpoint` is the pdm then and each remote is a site called
  `<site>/<remote>`.
- `remotes` (list, default `[]`) — with `via: pdm`, only these.

`subscription`, what proxmox support costs:

- `community` / `basic` / `standard` / `premium` (default `120` / `370` / `550` /
  `1100`) — eur per cpu socket per year.
- `eur_rate` (default `null`) — one euro in the card's currency. set, the subscriptions
  are the card's `licenses` line unless it has one. unset, they are reported only.
- `renew_days` (int, default `30`) — how early a due date is a finding.

`network`, each guest's traffic a day:

- `meter` (bool, default `true`) — put it on the guest's cost record.
- `price_in_gib` / `price_out_gib` (default `0`) — set, a `network` spend line per guest
  a day on top of the card. pve counts all traffic on a guest's nics, so price only a
  transit bill the card doesn't have.

`backup`, a proxmox backup server:

- `endpoint` (str, **required**), `username` (str, **required**), `password` /
  `password_env`, `port` (default `8007`), `verify_ssl`, `ca_bundle` — as in `inventory`.
- `datastores` (list, default `[]`) — only these, all of them when empty.
- `namespaces` (list, default `[]`) — a backup server several sites share: the namespaces
  that are this one's. the split still counts every group. let one site name none: it has
  every namespace no other site names, and bills the free space and the part of a site that
  has no `rate_card`.
- `rate_card` (map, default `null`) — what the box costs a month, same lines as above,
  split over the guests by the size of their backups. left out, sizes are reported only.

**`kubernetes.<cluster>`** — one entry per cluster.

- `priced_by` (str, **required**) — the alias under `onprem:` or `aws:` whose
  pool pays for these nodes. it has to be configured, or startup fails.
- `kubeconfig` (str, default `null` = the usual search) and `context` (default
  the kubeconfig's current one), or `in_cluster` (bool, default `false`) for the
  pod's own service account. not both.
- `match_by_name` (bool, default `true`) — last-resort match, node name == vm
  name. `false` means an unidentifiable node is reported, not guessed.
- `usage` (enum, default `metrics-server`) — `metrics-server`, `prometheus` or
  `off`. it only buys sizing advice; the cluster is fully priced either way.
- `usage_min_samples` (int, default `24`) — metrics-server keeps no history, so
  this many passes have to pile up before a workload is advised about.
- `pass_ttl_seconds` (int, default `300`) — one cluster read is reused this
  long, and metrics-server gives one sample per read. a daemon looping faster
  gets no extra samples until this is lowered to `interval_seconds`.
- `prometheus_url` (**required** for `usage: prometheus`),
  `prometheus_window_days` (default `14`) and `prometheus_step_minutes`
  (default `5` — widen it on a big cluster rather than shortening the window).
- `timeout_seconds` (int, default `30`).

**`finops`**

- `allow_cost_explorer` (bool, default `false`) — read spend from
  `ce:GetCostAndUsage` instead of the cur. billed: $0.01 a request, ~$0.30/mo per
  account at the default daily cadence. off means zero paid cost explorer calls.
- `collect_interval_seconds` (int, default `86400`) — how often spend is really
  fetched, no matter how fast `interval_seconds` ticks. cached records still reach
  the detectors every cycle, so lowering this buys freshness, not coverage.
  `clont run --summary` always forces a full refresh.
- `recommend_interval_seconds` (int, default `3600`) — same, for recommendations.
- `spend_baseline_days` (int, default `28`) — how far back the spike baseline
  looks. ~4 weeks gives you several same-weekday samples; short windows fall back
  to a flat mean.
- `spend_spike_pct` (float, default `50`) — `warn` when a service's latest day
  beats its baseline by more than this percent.
- `spend_min_dollars` (float, default `1`) — ignore services spending less than
  this, so pocket change doesn't page you.
- `budgets` (list, default `[]`) — monthly ceilings. each entry has
  `monthly_limit` (required), `account` (an alias, or `"*"` for all, default
  `"*"`), optional `service` (spelled as the spend source spells it — cur
  `product/ProductName`; leave it out for a whole-account budget) and `currency`
  (default `USD`).
- `budget_warn_pct` (float, default `80`) — `warn` when the forecast reaches this
  much of a budget. `critical` fires once you've actually gone over.
- `forecast_alpha` (float, default `0.5`) — how much the forecast leans on recent
  days (higher = more recent).
- `allow_cloudwatch_metrics` (bool, default `false`, **`true` in
  `clont.example.yaml`**) — the cloudwatch idle detectors: ec2 / rds / nat /
  elasticache / dynamodb and s3 cold data. elasticache and dynamodb have no
  compute optimizer answer at all, so they need this. billed: `GetMetricData` is
  $0.01 per thousand *metrics*, one per resource, refreshed once a day, so the
  bill grows with your fleet (~300 resources ≈ $0.09/mo). on aws the next three
  settings only apply to these detectors.
- `idle_cpu_pct` (float, default `5`) — average cpu % below which ec2/rds counts
  as idle. on-prem `idle-vm` reuses it too.
- `idle_lookback_days` (int, default `14`) — window the idle averages are taken over.
- `idle_rds_max_connections` (float, default `1`) — average connections below
  which an rds instance counts as idle.
- `snapshot_max_age_days` (int, default `90`) — snapshots older than this are "old".
- `ami_unlaunched_days` (int, default `120`, min `1`) — an ami nothing points at
  and nobody launched this long can be an orphan. generous on purpose, it stands
  in for quarterly batch and fleets scaled to zero.
- `ami_min_age_days` (int, default `30`) — an ami younger than this is never an
  orphan.
- `ami_keep` (list of ami ids, default `[]`) — never an orphan, same as a
  `clont:keep` tag on the ami.
- `s3_multipart_min_age_days` (int, default `7`) — incomplete multipart uploads
  older than this count as abandoned.
- `s3_cold_min_gb` (float, default `100`) — don't suggest a storage-class
  transition for a bucket with less than this in Standard.
- `ri_sp_min_utilization` (float, default `90`) — flag a savings plan / ri used
  below this percent.
- `ri_sp_min_coverage` (float, default `70`) — flag when eligible usage is covered
  below this percent.
- `nonprod_tags` (map of tag key → values, default `{}`) — the tags that mark
  something as non-prod, e.g. `Environment: [dev, staging, test, qa]`. empty turns
  the off-hours collector off entirely — it never guesses which boxes are non-prod.
- `required_tags` (list of str, default `[]`) — tag keys every cost-bearing
  resource must have. empty turns tag hygiene *and* showback off.
- `showback_unattributed_pct` (float, default `20`) — showback groups spend by
  `required_tags` and warns when this much of it carries no value for a key.
- `transfer_spend_pct` (float, default `15`) — warn when data transfer takes this
  share of an account's spend. 5-15% is normal, past that it's a finding.

agent spend (off the cur, never priced per token):

- `agent_tag_keys` (list of str, default `[]`) — tag keys that name an agent.
  empty turns agent spend off.
- `agent_floor_pct` (float, default `40`, 0-100) — `warn` when fixed floors
  (collections, endpoints, provisioned throughput) eat this share of an agent's
  bill.
- `agent_min_dollars` (float, default `1`) — an agent spending less is noise.
- `agent_idle_days` (int, default `14`, above `0`) — a floor billing this long
  with no token traffic is an `idle-agent`.
- `agent_cache_min_share_pct` (float, default `10`, 0-100) — input-side token
  spend served from cache below this share is a finding.

own iron:

- `onprem_min_savings_usd` (float, default `1`) — per finding per month, below it
  is noise.
- `onprem_unaccounted_min_gib` (float, default `100`) and
  `onprem_unaccounted_min_pct` (float, default `10`) — datastore space no vm
  claims. both have to pass, so a big busy site doesn't flag on rounding.
- `onprem_layout_max_lag_minutes` (float, default `10`) — a running vm whose
  `layoutEx` is this much older than its datastore's free-space reading gets
  checked against the browse. if it doesn't match, gc treats that datastore as
  all-live and the storage gap leaves it out.
- `onprem_thin_overcommit_ratio` (float, default `1.5`) — thin promises over
  capacity before it's a risk line.
- `onprem_idle_ram_pct` (float, default `20`) — p95 ram below which a running vm
  is idle. cpu reuses `idle_cpu_pct`, and a vm has to be quiet on both.
- `onprem_rightsize_target_pct` (float, default `70`, above `0`, max `100`) —
  headroom left over the p95 when shrinking. a vm already near that target yields nothing and emits no
  finding.
- `onprem_snapshot_max_days` (float, default `3`) — a vm snapshot older than this
  is `old-vm-snapshot`. vmware's own advice is 72h. `0` flags every snapshot.
- `onprem_gc_min_age_days` (float, default `7`) — a datastore file modified more
  recently than this is live, never `orphaned-vmdk` or `unregistered-vm`. covers
  vmotion, clones and backup hot-add in flight. on proxmox it is how long clont has to
  see a volume unused before it is an `orphan-volume` or `stray-volume`.
- `onprem_backup_orphan_days` (float, default `7`) — an `orphan-backup` is one whose
  guest is gone and whose newest snapshot is older than this.
- `onprem_gc_keep` (list, default `[]`) — datastore paths gc never calls garbage,
  the on-prem `clont:keep`. `[san-01] golden/` pins one folder on one datastore,
  `golden/` the same folder on any of them, globs work in the path (`tmpl-*/`).

kubernetes:

- `k8s_unrequested_pct` (float, default `50`) — `warn` when this share of a
  cluster's priced iron no pod requested. higher than the tag threshold on
  purpose: a cluster with no headroom is one node failure from pending pods.
- `k8s_pool_unrequested_pct` (float, default `25`) — the floor a node-pool
  finding needs before it fires. a different number from the one above.
- `k8s_overcommit_ratio` (float, default `1.25`) — hypervisor vcpu overcommit
  that turns a half-empty pool into a `double-overcommit`.
- `k8s_claim_min_gib` (float, default `10`) — a pvc smaller than this is noise.
- `k8s_claim_min_age_days` (float, default `7`) — a younger unmounted pvc is a
  deploy in progress.

**`monitoring`**

- `metrics` (map) — the cloudwatch collection everything here runs on, and the
  only paid call left: `enabled` (bool, default `false`), `services` (list,
  default `[]` = every collector that has metrics), `metrics` (list, default `[]`
  = whatever the collectors ask for), `period_seconds` (int, default `null` = the
  collectors' own granularity), `max_metrics_per_cycle` (int, default `1000`,
  ≈$0.01 a cycle) and `collect_every_seconds` (int, default `null` = every cycle).
  `max_metrics_per_cycle` caps one cycle's spend, `collect_every_seconds` caps the
  day's. with this off the detectors below have nothing to chew on and say so once
  at startup.
- `anomaly_sigma` (float, default `3`) — how many standard deviations from the
  baseline before it's an anomaly.
- `anomaly_min_points` (int, default `6`) — minimum baseline samples before a
  series is allowed to flag anything.
- `free_storage_min_pct` (float, default `10`) — `warn` under this much rds free
  storage.
- `disk_used_max_pct` (float, default `90`) — `warn` over this much redshift disk used.
- `cpu_credit_min_balance` (float, default `20`) — `warn` under this many cpu credits.
- `swap_usage_max_mb` (float, default `50`) — `warn` over this much elasticache swap.
- `disk_full_forecast_days` (float, default `14`) — `warn` when storage is
  projected to hit full within this many days.

**`channels.log`** — always on

- `repeat_hours` (float, default `3.0`) — re-log a standing problem at most this often.
- `min_severity` (enum, default `info`) — drop anything below this.

**`channels.slack` / `channels.discord` / `channels.telegram` / `channels.teams`** — all optional

- `webhook_url` (str, **required** for slack, discord & teams) — incoming webhook url. For Microsoft Teams, use the HTTP POST URL from the Workflows trigger **When a Teams webhook request is received**. Alerts and resolutions arrive as Adaptive Cards.
- `bot_token` (str, **required** for telegram) — from @BotFather.
- `chat_id` (str, **required** for telegram) — target chat / channel / group.
- `min_severity` (enum, default `warn`) — drop anything below this.
- `repeat_hours` (float, default `null`) — `null` notifies once per condition; a
  number re-notifies a still-open one that often.

`min_severity` takes `info`, `warn` or `critical`.

**`channels.state_file`** (str, default `null`) — a json file with the last time
each condition was sent, so a restart doesn't re-alert every open one. unset keeps
it in memory. the helm chart sets `/var/lib/clont/alert-state.json`; turn on
`persistence.enabled` to keep it across pod reschedules too.

**`channels.resolve_after_cycles`** (int, default `2`, `0` = off) — a warn or
critical alert missing from this many cycles in a row gets a "resolved" message on
every channel that sent it. a cycle with a failed collector or a failed api uplink
doesn't count, since it can't tell a fix from a gap.

**`channels.destinations`** (map, default empty) — named extra channels, each with
exactly one of `slack`, `discord`, `telegram` or `teams` (same fields as above, including
`min_severity` and `repeat_hours`). a destination is only reached through a route,
and keeps its own sent state under `<type>:<name>`, e.g. `slack:payments`.

**`channels.routing`** — who gets which alert. the log always gets everything. an
event matching a route goes **only** to that route's destinations, the first
matching route wins. an event no route matches goes to the shared
`slack`/`discord`/`telegram`/`teams` above, so no routes = the old behaviour.

- `owner_tags` (list, default `[team, owner]`) — tag keys read in order, key match
  is case-insensitive, the first non-blank value is the owner.
- `routes` (list) — each is `{match: {...}, to: [destination, ...]}`. every key in
  `match` must hold. a value is a string or a list (any of), case-insensitive,
  globs allowed (`"/dc1/vm/pay*"`). a key the event has no value for never matches.

match keys:

- `kind` — what the event is: `heartbeat`, the recommendation kind for a
  recommendation (`idle`, `rightsize`, `idle-vm`, `orphaned-ami`, ... the 6th field of a
  `finops:rec:` key), otherwise the second field of the key: `spend` (digest,
  spike, forecast), `budget`, `showback`, `k8s`, `transfer`, `agent`,
  `agent-cache`, `anomaly`, `rule`, `forecast` (disk full), `health`. the cur
  setup notice is `cur-setup`. see [events.md](events.md) for the keys.
- `account` — the account or site alias, off the resource or else out of the
  key. k8s namespace showback and the heartbeat have none.
- `cloud` — `aws`, `onprem`, ... the heartbeat has none.
- `owner` — the owner tag value, else on own iron the last path segment of the
  resource's first place (its vm folder or cluster), so `/dc1/vm/payments` is
  owner `payments`.
- `place` — vm folder path, `pool/<name>` (proxmox) or cluster name, holds if any
  of them matches.

where the owner comes from:

- **aws** — the resource's own tags, read once per account with the tagging api
  (`tag:GetResources`, free, read-only, already in the [iam policy](iam.md)) and
  refreshed at most hourly. only done when a route matches on `owner`. covers
  ec2 instances, ebs volumes and snapshots, amis, nat gateways, elastic ips,
  enis, s3 buckets, rds, elasticache, dynamodb, load balancers and target groups,
  lambda, eks, ecs, redshift, auto scaling groups, and anything keyed by its arn.
  a denied call is logged once and the alert just goes out untagged.
- **vsphere** — `place` is the vm's folder (`/dc1/vm/payments`, the datacenter's
  root vm folder is left out) and its cluster. host and datastore findings get
  the cluster only, site-wide ones nothing. vsphere tags and custom attributes
  are not read.
- **proxmox** — the guest's tags, split on `inventory.tag_keys` (`owner-alice` is
  owner=alice), and its pool: `place` is `pool/<name>` then the cluster, so with
  no owner tag the pool is the owner. read off the same api row, no extra call.

```yaml
channels:
  slack: {webhook_url: https://hooks.slack.com/services/XXX}   # shared
  destinations:
    payments:
      slack: {webhook_url: https://hooks.slack.com/services/YYY}
    ops-tg:
      telegram: {bot_token: "123:ABC", chat_id: "-100123"}
  routing:
    owner_tags: [team, owner]
    routes:
      - match: {kind: heartbeat}
        to: [ops-tg]
      - match: {owner: payments}
        to: [payments]
      - match: {account: prod, cloud: aws}
        to: [payments, ops-tg]
```

**`heartbeat`** — clont's own pulse, on by default. only the daemon beats,
`clont run --once` does not.

- `every_hours` (float, default `8`, `0` = off) — posts "clont alive" with the cycles run,
  failed cycles and failing collectors since the last one, to every shared channel (or a `kind: heartbeat` route). it
  skips `min_severity` and `repeat_hours`, the cadence is this number. the first
  one goes out at start, so a restart shows up too. fractions work, `0.0167` is
  about a minute — handy for a test, with a short `interval_seconds` too.
- `ping_url` (str, default `null`) — `https://` only, hit after every good cycle.
  point it at a healthchecks.io style check: if clont dies, the pings stop and
  that service alerts you. a failed cycle does not ping.

**`api`** — optional, leave it out to stay fully local. each cycle ships the
batch to a clont server and dispatches the events it sends back through the
channels above. wire format in [docs/api.md](api.md).

- `url` (str, **required**) — must be `https://`, the key rides along as a bearer
  token.
- `api_key` (str, **required**).
- `timeout_seconds` (float, default `10`).
