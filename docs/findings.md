# what clont finds

## health

per-cycle checks, each tagged with the account alias and region it came from:

- **ec2** — instance reachability, plus cpu / network metrics if you turn on
  `monitoring.metrics.enabled` (that one is billed, so it's off by default).
- **rds** — db instance status (storage full, failed, incompatible).
- **elasticache** — cache cluster status.
- **eks** — cluster status and whatever `health.issues` reports.
- **ebs** — volume status (impaired, insufficient-data).
- **redshift** — cluster availability.
- **auto scaling** — in-service instances vs what you asked for.
- **load balancers** — alb / nlb target group health.
- **ecs** — running vs desired count, failed deployments.
- **acm** — certs about to expire (warn at 30 days, critical at 7 or already gone).
- **aws health** — open and upcoming account events. works fine without a
  business support plan, it just gets skipped.
- **metric anomalies** — instead of fixed thresholds, clont compares the newest
  sample against its own baseline and warns when it drifts too far. with enough
  history the baseline is *seasonal*: 9am is compared to other 9ams, so your
  normal daily traffic curve doesn't page you.
- **capacity rules** — a few opinionated defaults on top of native cloudwatch
  metrics:
  - **disk filling up** — a trend line over rds free storage / redshift disk used,
    warns if it's going to hit the wall in the next n days.
  - **low free storage** (rds, under 10%) and **high disk used** (redshift, over 90%).
  - **cpu credits running out** on burstable ec2 / rds. unlimited mode is
    skipped (ec2 t3/t4g set unlimited, every rds db.t3/db.t4g): a zero balance
    there never throttles.
  - **swap pressure** on elasticache.

  heads up: "disk full" only covers what aws exposes itself (rds, redshift).
  filesystem usage inside an ec2 box needs the cloudwatch agent, and clont only
  reads what's there without one.

## spend

daily account spend comes from the **cost and usage report** your account already
writes to s3. that's free — cost explorer charges $0.01 a request, so it's
opt-in (`finops.allow_cost_explorer`).

you get a daily spend digest (`info`) plus a spike alert (`warn`) when a service
jumps past its baseline by more than you allow. the baseline is the median of
previous **same-weekday** spend, so quiet weekends and busy mondays don't look
like spikes.

your own iron has no invoice to read, so its spend comes from a rate card you
write — see [own iron](#own-iron-vmware-and-proxmox) below. same records, same
digest, spike, forecast and budgets.

## budgets and forecast

a month-end **forecast** (`info`) from month-to-date plus the days still to come,
each priced at a weighted daily rate times its **weekday** factor — a remainder
full of weekends forecasts lower than one full of mondays. the event carries a
range, and says "too early to be precise" while that range is wide, instead of
quoting the same confident figure on the 2nd as on the 25th.

**budget alerts** against ceilings you set run off the same projection (two
different month-end numbers in one digest would only cost you trust): `warn` when
the forecast gets close or is heading over, `critical` once you've actually blown
through it. plain arithmetic — no model, no extra api calls.

## savings findings

read-only recommendations, each with a rough monthly dollar figure, sent through
the same event pipeline:

- **rightsizing** via compute optimizer — ec2, ebs, auto scaling groups, lambda,
  ecs and rds, picking the best savings option. each resource type degrades on
  its own if you haven't opted it in.
- **commitments to buy** — compute savings plans and ec2 reserved instances, at
  the conservative one-year no-upfront terms.
- **commitments you already own** that are under-used (paying for headroom you
  don't touch) or under-covering (on-demand a commitment would discount).

  both come from what the account actually runs right now (`DescribeInstances`,
  `DescribeReservedInstances`, `DescribeSavingsPlans` — all free) instead of cost
  explorer's billed recommendation apis, which would be 10 requests a cycle. the
  trade: it's a snapshot, not a 30-day average, so the numbers won't match the
  console. and only 70% of uncovered spend ever gets advised as a commitment, so
  one busy afternoon can't talk you into a year-long contract.
- **commitments about to lapse** — reserved instances and savings plans in their
  last 60 / 30 / 7 days. when one ends, the usage under it goes back to on-demand
  overnight and the bill only tells you days later; the end date rides along on
  the same free describes. the tiers are separate findings on purpose, so an alert
  at 60 days doesn't silence the one at 7. sagemaker and database plans are
  watched too — they cover no ec2, but they still expire.
- **graviton candidates** — x86 instances compute optimizer would move to arm64,
  with the migration effort it reports. these need an explicit arm64 preference on
  the call, so without it they look absent rather than unasked-for. it's a
  separate finding from rightsizing: same instance can have both.
- **unattached ebs volumes** — `available` volumes you're still paying for.
- **public ipv4 addresses** — see below, it's the newest one.
- **gp2 → gp3** — in-use gp2 volumes, with the storage-rate saving.
- **idle resources** — ec2, auto scaling groups, ebs, ecs services, rds and nat
  gateways that compute optimizer calls idle, each with its monthly saving. free,
  and it replaced the metric-based detectors that could only show you the
  evidence. those are still around as an opt-in fallback
  (`finops.allow_cloudwatch_metrics`) if an account isn't enrolled.
- **idle load balancers** — alb / nlb with nothing registered behind them.
- **stale ebs snapshots** — orphaned (source volume gone) or just old.
- **orphaned amis** — amis no instance, launch template version or launch
  configuration points at, unlaunched for `ami_unlaunched_days` (120) and older
  than `ami_min_age_days` (30), folded into one finding with the snapshots only
  they hold. the finding spells out the path: what was checked and found
  nothing. dlm, aws backup, shared amis, ami ids in ssm parameters, `clont:keep`
  and `ami_keep` are roots, never orphans. a snapshot that is shared, public or
  used by a launch template is named as kept, not put on the delete list. one
  unreadable required source and the region reports none, not a wrong one.
- **eks leftovers** — volumes, csi snapshots, addresses and load balancers
  tagged `owned` by a cluster that no longer exists, one finding per dead
  cluster. a running instance with the tag keeps the cluster alive. a snapshot
  already in the stale snapshot report isn't counted twice.
- **s3 storage waste** — buckets with no lifecycle rule, versioning that keeps
  every overwrite forever, and incomplete multipart uploads: parts that never
  finished, billed as storage and invisible in the console. a rule scoped to one
  prefix does not count as covering the bucket. with
  `finops.allow_cloudwatch_metrics` it also sizes what sits in Standard with
  nothing moving it anywhere cheaper — a candidate, not a finding, because read
  frequency needs s3 request metrics and those are billed.
- **off-hours scheduling** — always-on non-prod instances (you pick the tag
  convention) that could sleep at night and on weekends.
- **tag hygiene** — ec2, ebs, rds, load balancers, lambda and s3 buckets missing
  tags you require, which is where unattributable spend comes from.
- **showback by tag** — the same keys turned into spend per team / cost centre,
  with the unattributed share reported as its own line. that share is the number
  that justifies fixing the tags. grouping is cloud-agnostic: whatever fills a
  cost record's tags gets the report.
- **data transfer** — network spend split into cross-az, inter-region, internet
  egress, nat processing, cdn and privatelink, with the top talking service in
  each. it is normally 5-15% of a bill and has no api of its own; the usage type
  in cur is the only free place that says which transfer you bought.
- **nat paying for free traffic** — a vpc with a nat gateway and no s3/dynamodb
  gateway endpoint pays per gigabyte for traffic the endpoint carries for
  nothing. the classic transfer finding, and two free describes to catch.

- **agent spend** — what an ai agent costs all in, read off the cur and never
  priced per token. see [agent spend](#agent-spend) below.

- **own iron and kubernetes** — another 22 kinds of finding on your own hardware
  and 7 that only a cluster can see. both have their own sections below.

thresholds, the non-prod tag convention and the required-tag list are all
configurable under `finops.*`.

## public ipv4 — every address is a bill now

since february 2024 aws charges **$0.005/hr for every public ipv4 address**,
attached or not. that's about $3.65 a month each, and nobody notices because it
never shows up as its own line item on anything you look at.

so clont counts them. all of them.

**how it finds them.** every billable address in a vpc hangs off a network
interface, so one paginated `DescribeNetworkInterfaces` per region sees nat
gateways, load balancers, instances, rds and fargate in one shot. a second call,
`DescribeAddresses`, picks up elastic ips that aren't attached to anything and so
have no interface. two free describes per region — no cost explorer, no
cloudwatch, no price lookup at runtime. **running this collector costs you $0.**

**what it reports.** a daily cost record per region with how many addresses you
have and what they're costing, stamped per-day. it goes into the report and the
api uplink, but **not** into the spend digest, forecast or budgets: it's a count
times a list price, not a bill, and with no cur it would pass for real spend.
the cur already carries the billed ipv4 line anyway. addresses
are deduped by ip (an attached elastic ip shows up in both calls) and byoip
addresses are dropped, since aws doesn't charge you for those.

**what it recommends.** counting is not blaming. a public ip on your production
load balancer is a cost, not a mistake, and telling you to "save $3.65" on it
would just teach you to ignore clont. so only the clear waste turns into a
recommendation:

| finding | why it's waste |
|---|---|
| unassociated elastic ip | allocated, attached to nothing, billed anyway |
| address on a detached interface | the thing behind it is gone, the ip isn't |
| secondary public ip | billed on top of the primary on the same interface |

each one is its own event, so two secondaries on one interface don't collapse
into a single alert.

the extra iam you need is one action: `ec2:DescribeNetworkInterfaces`.

## agent spend

off until `finops.agent_tag_keys` names the tag that says which agent a row
belongs to. needs a cur, every number is a bill line. each cur row lands in a
bucket by its usage type: tokens in / out, cache read / write, **floor** (an
opensearch collection, an endpoint, provisioned throughput, nat hours — runs
whether anyone calls it or not), plumbing (lambda, step functions, logs, data
processing) and index (indexing ocus, index storage). bedrock,
sagemaker, opensearch and kendra rows always count; the shared services only
when the row carries an agent tag.

- **per-agent report** — one event per agent and account with the split and the
  floor as a monthly run-rate. `warn` once the floor is `agent_floor_pct` (40) of
  the bill, `info` below. under `agent_min_dollars` (1) it's skipped. agent spend
  with no tag is its own `(unattributed)` line, never spread over the others.
- **uncached input** — input tokens worth at least `agent_min_dollars` with under
  `agent_cache_min_share_pct` (10) of input-side spend served from cache: the
  same context resent on every call.
- **`idle-agent`** — a floor billed on the first and last day of the last
  `agent_idle_days` (14) with no token row in between. the saving is its own
  floor run-rate, so it's exact. an agent tagged non-prod (`nonprod_tags`) gets
  off-hours advice instead, and unattributed spend is never called idle.

with agents around (an agent tag, a bedrock agent, an opensearch serverless
collection) and no cur found, startup says so instead of reporting nothing.

## own iron (vmware and proxmox)

a datacenter sends you no invoice, so there is nothing to read. clont doesn't
guess a price either: **you write down what a pool costs per month, clont
measures that pool's capacity and divides.** out comes a $/vcpu-hour,
$/gb-month and $/gib-month in your own money, and from there the same cost
records aws produces.

**a pool is a cluster**, not a site. a gen9 box and a gen11 box don't cost the
same per core, and a site average hides exactly the comparison you built the
report for. so the card has two levels: the site card is the bill for the whole
floor, a cluster card names the lines that are its own. every amount is charged
once: the clusters that don't name a line share the site's, and a core or a GiB
costs the same in each of them. so is every datastore: of one that several clusters
mount, each counts what its own vms hold there and a part of the rest by its cores.

the lines are `hardware_capex` + `lifetime_months` (or a monthly
`hardware_amortization`), `power_and_cooling`, `rack_and_network`, `licenses`,
`support` and `staff` — staff is off by default because it's arguable.
`weights` split the pool over cpu / ram / storage, must add up to 1.0, and get
printed next to every number they produced. for a cluster on a shared card those are the
weights of its own part.

**how it reads the site.** one pass over vcenter (or a standalone esxi host)
under the built-in **Read-Only** role, or over a proxmox cluster's api with a
**PVEAuditor** token — clusters, hosts, vms and datastores, no agent inside a guest.
with `usage_window_days` above zero it also reads perf counters (proxmox: each guest's
rrd) and keeps a **p95 per vm**, which is the only reason idle and rightsize advice is
possible. a vm it couldn't measure is simply not advised about: an absent measurement
is not zero usage.

**what the money looks like.** a daily cost record per vm — so showback, the
digest, spikes, forecast and budgets all work with no changes — plus a
`headroom` line for the slice of the cluster nobody is using. you pay for the
whole cluster whether it's full or not, and without that line the site total
would come out under the real bill. a vm is billed what it **reserved** and for
the disk it **occupies**, never the thin promise. what that means for a proxmox
container and for each kind of storage: [setup-proxmox.md](setup-proxmox.md#what-a-guest-costs).

a pass sees the site as it is now, so on vsphere the spend window has one day in it.
proxmox keeps a month of rrd per node and guest, so there the window's earlier days
are put back off it (records with `source: rrd`): a guest made since is left out of
the days before it, one shut down is billed its disk only from the day it mostly ran
no more, a qemu guest has the cpu and ram it had that day. the card, the disks and an
lxc's cpu rule are today's. a day every node was off costs the same, with every guest off.
days before the first rrd have no spend, and a guest deleted since is in nobody's line, its
share stays in `headroom`.

**both**

| finding | what it is |
|---|---|
| `stopped-vm` | powered off, still holding its disk blocks. on proxmox it says "up to" where pve doesn't say how full a disk is, and a guest on a node that is down is `unknown` and not one of these |
| `template-disk` | same, for a golden image nobody is going to boot. not a proxmox template linked clones live on. on a vcenter it adds `last cloned <date>` or `never cloned in the last N days of event history` (N = how far back vcenter still holds events) — none for a template younger than that, or on a standalone esxi |
| `idle-vm` | powered on, ran at nothing all window — on cpu **and** ram. a proxmox lxc with no core limit is idle on the share of one core it used |
| `rightsize-vm` | busy enough to keep, more vcpu / ram than its p95 ever needed. an lxc with no core limit is billed on its p95 already, so only its ram moves |
| `zombie-host` | powered on, in the cluster, carrying no load. not a proxmox node with ceph disks or replicas on it, and there it says to check for quorum, storage and backups first |
| `powered-off-host` | still in the capex and still licensed, so still billed |
| `unaccounted-storage` | datastore space no vm claims — isos, orphaned vmdks, dead folders. on proxmox it names the volumes that are most likely a kubernetes cluster's and doesn't count them, says whose snapshots may be part of it, and leaves out a storage nobody answered for and every one a guest on a node that is down may have disks on |
| `thin-overcommit` | a risk, not a saving: reports $0 and what the promises add up to. proxmox: the promises are every guest disk's size on the storage, or its used space plus each thin disk's unwritten part when that is more; ceph rbd says it is usable after its copies. two storage ids on one pool are judged once |
| `old-vm-snapshot` | snapshots older than `onprem_snapshot_max_days` (3), priced on their deltas. names backup leftovers; fix is the snapshot manager, never the delta files. on a powered-off vm or a template it's $0, the disk line already holds those GiB. proxmox: says which snapshots kept the ram and prices only what the storage reports: the ram state's volume, the volumes an lvm volume chain keeps per snapshot, and a sparse zfs disk's snapshot space (that one only once every snapshot is old, newer ones share it); lvm-thin, rbd and qcow2 are named, not priced. those GiB are in no disk line, so they stay priced next to `stopped-vm` and come off `unaccounted-storage`. fix is the guest's snapshots tab |

**vmware only**

| finding | what it is |
|---|---|
| `unmounted-datastore` | an array no host in this vcenter mounts, likely unused. check no host outside it does first |
| `orphan-vm` | vcenter lists it on no host, usually a failed migration |
| `consolidation-needed` | a risk, $0: a snapshot delete left deltas behind, they grow and slow writes |
| `orphaned-vmdk` | a disk no vm clont can see lists in its layout or devices, older than `onprem_gc_min_age_days` (7), likely unused. descriptor and extents as one finding. small ones under the savings floor fold into one `small-orphans` row per datastore. needs `Datastore.Browse` |
| `unregistered-vm` | a `.vmx` no vm clont can see points at, plus the disks next to it, likely an unregistered vm. lists the files it checked and never the folder: the browse sees only `.vmx` / `.vmdk`, so isos, logs and nvram there were not checked. re-register it if it's needed, or check it isn't another vcenter's. needs `Datastore.Browse` |
| `cns-leftover` | a vsphere csi volume (cns container volume, under `fcd/`) of a cluster id mapped in `inventory.cns_clusters`, whose cluster holds no pv for it any more, likely unused — the on-prem `eks-leftover`. names the volume id, name, datastore, cluster id and the pv / pvc cns still records. priced off its on-disk size, comes off `unaccounted-storage`. check no other cluster runs with the same csi cluster-id, then remove it through the cluster or vsphere client → cloud native storage → container volumes, never the vmdk. needs `Cns.Searchable` and `Datastore.Browse` (its age) |

**proxmox only**

| finding | what it is |
|---|---|
| `unused-disk` | a guest's `unusedN` — detached from it, kept by it, likely unused. not one another guest or a cluster's pv uses, `qm disk rescan` adds those too. priced at the pool's storage rate off what the volume holds; $0 on a stopped guest or template, whose disk line already holds it, and $0 on a storage a read-only token can't list (ceph rbd), and $0, "up to" its size, on a thin volume that isn't active (no fill level is printed for it). a snapshot that still names it is named: pve frees it only after that snapshot |
| `orphan-volume` | a guest volume named for a vmid no guest in the cluster (or a peer `onprem:` site on the same storage) has, older than `onprem_gc_min_age_days`. on shared storage it says another cluster may use it; `inventory.shared_storages` takes a storage out. only a name pve itself gives, so never a kubernetes driver's `vm-9999-pvc-…`. lvm, lvm-thin and zfs only, read off the node report with PVEAuditor ([why](setup-proxmox.md#leftover-volumes)); `VM.Audit` on `/vms` and on that vmid, so a hidden guest isn't read as a missing one. the report keeps no create time, so the age is how long the daemon has seen it unreferenced. comes off `unaccounted-storage`; small ones fold into one `small-leftovers` row per storage (a `stray-volume` keeps its own, it has a guest to go to); one that isn't active says "up to" its size and counts $0 |
| `stray-volume` | a volume named for a guest that exists, which none of its disks, `unusedN`, snapshots or pending changes points at — a failed move, a migration's copy on the old node, an import never attached. same list, same age gate, routed like its guest. a volume clont saw before its qemu guest was made (`meta: ctime`) says the vmid was likely reused |
| `orphan-backup` | a backup group on the proxmox backup server (`vm/150`, `ct/200`) no guest in the site or a peer `onprem:` site has, its newest snapshot older than `onprem_backup_orphan_days` (7), and only with `VM.Audit` on `/vms` and on its vmid, so a guest hidden from the token isn't read as gone. also a vmid pve handed to a new guest after the group's newest backup: the backup's notes name the old guest and the new one was made later. priced at its share of the backup server's card (`backup.rate_card`), its logical size over the store's, so approximate: pbs's gc frees only the chunks no other backup shares. protected snapshots are counted and named. fix is the datastore's content tab in pbs, then gc. read with a `DatastoreAudit` token, which can't remove anything |
| `subscription-mixed` | nodes of one cluster on different subscription levels, or some on none. proxmox supports a cluster only on one level for every node; says what bringing the rest up costs a year at list. $0, a risk |
| `subscription-lapsed` | a node whose subscription is expired, invalid (pve's reason, e.g. a key for fewer sockets than the host has) or suspended: no enterprise updates, no support. $0 |
| `subscription-renewal` | an active subscription due within `subscription.renew_days` (30), with its list price, so the renewal is in the budget. $0 |

every leftover's summary says the resource is likely unused, what was checked and
what to verify before removing it. none of them ever says delete.

gc on vmware stays conservative: a datastore mounted by a host outside the pass, one that
names vms clont's login can't read (a folder outside the role), vsan / vvol,
`.fcd` / `catalog` / `kubevols` (csi owns those), isos and `onprem_gc_keep`
paths are all live. so is any file a vm's device backs onto (a mounted iso, a
disk the layout skipped), and its folder.

a real vcenter drops a vm the login can't read from every list, so on a vcenter
clont also sums the datastore's `summary.uncommitted` against what the visible
vms claim there: a gap over 1 GiB is thin space of hidden vms, and that
datastore is all-live with the reason in the summary. a standalone esxi host
gets no such check, its total counts loose files too. **known limit:** a
thick-provisioned hidden vm has nothing uncommitted, so this check can't see
it. only the age gate (`onprem_gc_min_age_days`) and `onprem_gc_keep` stand
between its files and an `orphaned-vmdk` / `unregistered-vm`, so give the
login read on every folder before acting on gc.

a vcenter only lists its own hosts as a datastore's mounts, so a second vcenter
on the same array is invisible from here. configure it as another `onprem:`
site and its vms keep their files live on the shared array (matched by
datastore url, the names may differ; a standalone esxi peer matches too, its
`/vmfs/volumes/<id>` against vcenter's `ds:///vmfs/volumes/<id>/`). what gc
still can't rule out — vms on a host the login can't read, a peer site that
didn't answer, an unregistered vmx that could name a loose disk — is spelled
out in the finding as `low confidence: …`. whatever gc lists comes off
`unaccounted-storage`, so a GiB is never priced twice, and if gc ever lists more than the gap on a datastore its
rows are dropped as a clont bug. a running vm's layout can fall behind what it
holds, and then its new blocks would read as space nobody holds. the layout time
alone can't tell: esxi stamps it at power-on and leaves it there. so a layout
more than `onprem_layout_max_lag_minutes` (10) behind the free-space reading is
checked against the disk, and is stale when it was taken before the vm booted, a
disk it names is over 1 GiB bigger on disk, or the vm's folder holds a file newer
than the layout that nobody names. a vm that fails the check gets one
`RefreshStorageInfo` (allowed under Read-Only, it only restamps the layout) and
is read again, so a layout that was just old stops counting. with no browse
there's nothing to check, so an old layout is stale. a datastore still stale
after the refresh is all-live for gc and left out of `unaccounted-storage`, and
the summary says so. rerun after a few minutes.

`cns-leftover` is just as careful. a cluster id belongs to a cluster clont reads
only when `inventory.cns_clusters` maps it: two clusters with the same csi
`cluster-id` look exactly alike from cns, so the other one's live volumes would
read as leftovers. an id whose pvs point at most of its volumes is only named in
the warning as a hint to map it. a mapped id is still skipped when pvs of a
second cluster hold some of its volumes, or a volume was written by a vsphere
user the cluster's own volumes never were. live, no verdict: any pv of any cluster points at the
volume (handle, in-tree path or the pv name cns recorded), a cluster id nobody
owns (one warning with the count, GiB and ids), no cluster recorded, supervisor /
guest cluster flavors, a cluster whose pv list wasn't read, file volumes,
anything attached to a vm, a disk the browse didn't date or touched inside
`onprem_gc_min_age_days`, and datastores gc wouldn't judge or dropped either.

two things that keep the numbers honest. **per-cluster findings are priced on
your own card, so they're exact** (`approximate=False`, which no aws finding
gets) — site-wide leftovers have no cluster, so they get the site's mean
$/gib-month and say they're approximate. and **what a vm hands back is divided
by the pool's oversubscription**: at an ordinary 4:1 ratio, switching off a
4-vcpu vm frees one physical core, not four. without that, 1250 test vms advised
$142k/month of savings on a cluster that costs $108k.

## kubernetes

a cluster is **not a provider here, it's a source**. `priced_by` names a site
under `onprem:` or an account under `aws:`, and it's required: clont's k8s number
is the continuation of a pool it already priced.

```
pool card → the node vm's cost record → the node → the namespace's requests
```

so nothing is invented. a node clont can't place on priced iron is reported
**unmapped**, never priced at zero, and the startup log says how many nodes of
each cluster were mapped and why the rest weren't.

**namespace showback** splits a node's cost four ways, and the four add back up:
each namespace gets its requests' share of the node's **capacity**, `(kubelet)`
is the reservation nobody can schedule into, `(unrequested)` is schedulable iron
no pod asked for, `(node-storage)` is the vm's disk. the cpu/ram split comes off
your own card, not a 50/50 guess. `warn` when more than
`k8s_unrequested_pct` of a cluster's priced iron no pod requested.

access is whatever the kubeconfig or the pod's service account already has:
`get`/`list` on nodes, pods, namespaces, pvcs, pvs and `pods.metrics.k8s.io`.
only nodes and pods are needed to price the cluster.

| finding | what it is |
|---|---|
| `oversized-node-pool` | the pods still fit after dropping whole node vms — worth those vms |
| `double-overcommit` | nothing can be dropped, but the hypervisor oversubscribes *and* the nodes are half empty. $0, a risk line |
| `rightsize-workload` | requests above the busiest replica's p95, per node pool |
| `underrequested-workload` | ram working set over the request — $0, the pod first in line to be killed |
| `unmounted-pvc` | a bound claim no pod references |
| `abandoned-namespace` | no pod at all, live or pending, still holding claims |
| `released-pv` | the claim is gone and `reclaimPolicy: Retain` kept the volume, likely unused. check it isn't a restore you're keeping |

two notes worth having. a `rightsize-workload` offers back **capacity, not
cash** — shrinking a request moves money into `(unrequested)`, the invoice only
moves when the cluster can drop a node, so the finding says it's approximate.
and pvcs are what keeps the hypervisor side honest: from vcenter those blocks
look like `unaccounted-storage`, so whatever a cluster owns up to is netted off
the site's gap instead of being counted twice.
