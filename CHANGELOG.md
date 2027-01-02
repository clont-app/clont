# changelog

## unreleased

### features

- microsoft teams as a channel, shared or as a destination for routes: `channels.teams` with the
  url of a workflow (thanks @ggtom1)

### fixes

- aws, the dynamodb capacity mode check saw only the new month. on the 2nd to 4th that was too
  little, so its alert was called resolved and came back days later. it reads a week back now

## 0.7.4

### changes

- own iron, a site with one `rate_card` and several clusters: its total goes down to what
  the card says, see the first fix. one cluster, or a card per cluster, costs what it did
- a datastore several clusters or hosts mount: a GiB costs more there and the free space
  less, the total stays, see the second fix
- `--summary -` lists the findings under the savings, the ten biggest kinds with their
  biggest examples. it only said how much they add up to

### fixes

- the site's `rate_card` was charged in full to every cluster and to every host outside
  one, two clusters cost twice the card. it is charged once now: the clusters that don't
  name a line share it, a core, a GiB of ram and a GiB of disk cost the same in each of
  them. the clusters read through one proxmox datacenter manager share theirs the same way,
  and a bare `prod` under `clusters:` is one card for the `prod` of every datacenter
- a datastore several clusters mount counted in full in each of them, so a GiB cost half or
  a third of what it does and its free space showed up in each. it is counted once now: a
  cluster has what its own vms hold there and a part of the rest by its cores
- a name under `clusters:` that fits no cluster or host is logged. its card was left out of
  the total without a word

## 0.7.3

### features

- `--summary x.md` or `--format markdown`: the report as markdown, for a pr comment or a wiki
  page (thanks @dantebo3010)

## 0.7.2

### features

- the report lists what each vm and container costs a month, vmware and proxmox, biggest
  first, with its share of the backup server and its traffic. the free capacity under it,
  or the overcommit, makes the sum the whole card. all of them in `--summary x.json` as
  `guest_costs`
- `clont demo` runs in the docker image and without the `demo` extra: the two hypervisors,
  the extra adds the aws account
- a login that can do more than read is named in a warning: proxmox, backup server, vcenter

### changes

- `clont run --summary` prints the report and what went wrong, `-v` adds the log. the
  cloudwatch note only comes with an aws account
- a scan says on the screen that it started, a real cluster takes a minute or two
- a scan whose findings are all worth nothing says so instead of "you're wasting $0.00"
- a report with no cloud in it doesn't talk about cloud waste, on-demand prices and
  us-east-1 any more
- a site whose login failed says so in the report, as an aws account does
- no starter `clont.yaml` when a site comes from the env, and the one written otherwise has
  a proxmox example

### fixes

- a refused certificate says what to do: which file to copy off the server and where to
  name it, or that the name isn't in it. a `ca_bundle` that can't be read is named too
- a proxmox login without a role gets the command that gives it one
- the proxmox and backup readers refuse anything but a `GET` before it is sent, as the
  datacenter manager one did
- docs: the install steps work on a clean debian and ubuntu

## 0.7.1

### fixes

- proxmox with kubernetes on it: a disk the csi driver made (`vm-9999-pvc-…`) was
  reported as a leftover. only a name proxmox itself gives can be one now. a cluster's
  volume that no guest uses is named in `unaccounted-storage` as one to ask about, and
  not counted there. while such a cluster can't be read, nothing on the site is judged
- proxmox leftovers, more that isn't one: a volume a guest uses by its path or over iscsi,
  one its guest names under a second or a disabled storage id, one on a group nobody ticked
  shared, the only copy of a disk on another node, an `unusedN` another guest runs off
- proxmox node down: it lost its cores and ram after a few minutes, so every other guest
  got dearer, and its own guests read as powered off. now the node and its guests stay as
  last seen, the guests are `unknown` and never a `stopped-vm`, and their disks aren't
  read as space nobody holds
- proxmox: a day every node was off had no spend. the iron is paid for either way, so it is
  billed now, with every guest off
- proxmox: a storage or a node that doesn't answer for one pass stays as last seen, it made
  every gib dearer for that pass. a node whose api hangs is left alone after a few reads,
  one pass could take most of an hour
- proxmox: two storage ids on one pool (an lvm-thin pool, a zfs pool, a ceph pool) counted
  its space twice, in the storage rate and in the gaps. a disk on a disabled id is found
  on the other one
- proxmox: a disk pve gives no fill level for is billed at what its storage has in use at
  most, and a stopped guest with one says "up to". a disk two guests share is billed once,
  a physical disk or a raw lun is no storage of the pool
- proxmox: a template linked clones live on and a node with ceph disks or replicas on it
  are no findings any more
- proxmox `unaccounted-storage`: it grew while a guest was locked by its backup, and when
  the node with the replicas went down. it says whose snapshots may be part of it
- proxmox: a plain lvm storage next to a thin pool in one volume group read the whole thin
  pool as space no guest accounts for
- proxmox ceph: an erasure-coded pool is sized by its `data-pool`. a ceph storage missing
  from the storage list no longer stops the pass
- proxmox 9.2: volumes the node report lists under their new types are read again
- proxmox snapshots on an lvm volume chain are priced, they were $0
- proxmox tls: a cluster set up before april 2026 has a ca python 3.13 and up refuse, so
  the docker image couldn't connect even with the right `ca_bundle`. a ca you name is
  accepted now, the chain and the host name are still checked
- **a token could end up in the log.** one stored with a line break after it (`echo token |
  base64` in a kubernetes secret) was refused with an error that quoted it: the line break
  is dropped now. and a config or yaml error no longer quotes what you typed, it could be a
  token or a webhook. if your log has either, make a new token
- proxmox, pbs and pdm: a redirect is refused instead of followed with the token, and a
  proxy's html page is a one-line error
- `clont run` with a wrong token or a typo in the yaml says what is wrong and exits 1, no
  traceback. `clont config check` counts on-prem sites and clusters too
- pbs: a datastore in maintenance, or a list that times out, keeps its share of the card.
  a namespace another site names is that site's, and billed once
- `backup.password: ""` reads as not set. a pbs that won't list its namespaces is a warning

### docs

- [docs/setup-proxmox.md](docs/setup-proxmox.md): from a read-only token to the first
  report, and how clont reads a cluster. a ready `values-proxmox.yaml` for the chart
- the token's role and every call it is used for in [docs/iam.md](docs/iam.md)
- the chart installs from `oci://ghcr.io/clont-app/charts/clont`, no checkout

## 0.7.0

### features

- proxmox owners: guest tags (`owner-alice;env-prod`) are split into key/value on a
  key list (`inventory.tag_keys`), the pool becomes `pool`, and both ride on every cost
  record and finding. alerts route by owner tag, then pool, then cluster. showback by
  `required_tags` now covers proxmox spend, with the untagged share named — so with
  `required_tags` set, an untagged proxmox site can raise the showback warn
- proxmox leftover volumes: `unused-disk` (a guest's `unusedN`), `orphan-volume`
  (named for a vmid no guest has) and `stray-volume` (its guest points at it from
  nowhere), priced and taken off `unaccounted-storage`. read-only: lvm, lvm-thin and
  zfs are listed off the node report with PVEAuditor, ceph rbd isn't judged (pve lists
  its guest volumes only to a token that may change them) and clont says so. an
  `unusedN` a snapshot still holds names that snapshot. a thin volume that isn't active
  prints no fill level, so it says "up to" its size and counts $0; two storage ids on one
  thin pool, vg or zfs pool aren't judged, each would list the other's disks
- proxmox clean-up cautions: a storage two clusters reach is matched across `onprem:`
  sites by what it points at (nfs export, iscsi target, the lun's wwid), so the other
  cluster's disks count as live; a peer that isn't read lowers confidence on shared
  storage. `inventory.shared_storages` takes a storage clont can't see the other side of
  out of judging. a volume older than its qemu guest's create time says the vmid was
  likely reused
- proxmox lxc cpu rule: a container with no core limit was billed on its node's every
  core. now it is billed on its p95 cores once measured and on ram and disk only before
  that, a `cpulimit` on its fraction, and the cost record says which (`cpu_rule`)
- proxmox subscriptions: each node's level, sockets and due date, read with PVEAuditor
  (the key itself is never kept), priced at the eur list on the pool record. a cluster
  that mixes levels, a lapsed node and a renewal within 30 days are findings.
  `subscription.eur_rate` puts them on the card as its `licenses` line
- proxmox first run with no yaml: `CLONT_PVE_HOST` / `_USER` / `_PASSWORD` (a
  PVEAuditor token), priced off a default per-node card with no licence line. sets
  next to `CLONT_VSPHERE_*`, both make a site. `host:port` works for either
- proxmox day-one statement: the spend window's past days are priced off each node's
  and guest's month rrd (`source: rrd`), so month to date, the forecast, spikes and
  budgets have a month of days on the first run, not one. stopped, made-since and
  resized guests show on the days they were (a reused vmid's old rrd days aren't the new
  guest's); `inventory.backfill: false` turns it off
- proxmox snapshots: count and age as before, plus which ones kept the guest's ram and
  how big that volume is. a disk's snapshot space is read on a sparse zfs pool or a
  subvol (used minus refer); lvm-thin, rbd and qcow2 are named instead of priced. the
  finding speaks pve (the guest's snapshots tab), keeps its price next
  to a stopped-vm line, and those GiB come off `unaccounted-storage`
- proxmox storage awareness: a thin lvm or zfs disk bills what it holds (off the node
  report, reused for up to 6 hours by a pass that only bills), not its size. a
  replication job's copy on another node is its guest's space (`replicated_to`).
  `thin-overcommit` now fires on proxmox, off the guest configs' sizes. a hyperconverged
  ceph says its copies and raw size (`storage_copies`, `storage_raw_gib`), and two
  pools on one crush root count their shared free space once
- mixed hardware: a cluster may name its nodes (`clusters.<name>.nodes`), each with the
  lines that are its own. a vm is billed at its node's rate (its own card over its own
  cores and GiB, plus the cluster card spread over all of them), storage stays
  cluster-wide, and the pool still bills the whole card. a line a node names drops the
  site's copy of it. on proxmox each node's subscription goes on its own card. the pool
  record carries `node_monthly` and each node's rates, a vm record the rates it paid
- proxmox network metering: each guest's traffic in and out a day (`net_in_gib`,
  `net_out_gib` on its record), off the same month rrd the backfill reads, so no extra
  call. pve counts every byte on the guest's nics, the bridge neighbours too: a meter,
  not an egress bill. `network.price_in_gib` / `price_out_gib` make it a `network` spend
  line per guest a day, on top of the card. `network.meter: false` turns it off
- proxmox datacenter manager as the source: `inventory.via: pdm` reads every pve
  remote a pdm 1.2 manages with one pdm token (`ResourceAuditor` on `/resource`), each
  remote a site of its own (`<site>/<remote>`, `inventory.remotes` picks some) with the
  same pool, id and prices as read directly. pdm's own rrd (rows stamped with their
  slot's start, the open slot listed, renamed fields) and its flags (json bools) are put
  back the way pve hands them out. what pdm doesn't pass through (node report, volume
  lists, storage config) leaves thin fill and leftover volumes out, and says so
- proxmox backup server: `backup:` on a proxmox site reads a pbs with its own
  `DatastoreAudit` token. each guest's backups ride on its cost record (count, logical
  size, newest); with `backup.rate_card` the box is split over them, a datastore's used
  part by logical size and its free part a `headroom` line, so a day's backup lines add
  up to the card. `orphan-backup`: a group whose guest is in no site clont reads, or
  whose vmid went to a newer guest, once a week old (`onprem_backup_orphan_days`), and
  only with `VM.Audit` on `/vms` and that vmid, so a hidden guest isn't read as gone.
  `backup.namespaces` for a pbs several clusters share
- `clont demo` has a fake proxmox cluster too: canned pve api replies read by the real
  reader, so idle and rightsize, an lxc with no core limit, leftover volumes, mixed
  subscriptions and a pbs with a gone guest's backups show up in the report

### other

- every proxmox, pbs and pdm call is a read (a pve password login is the one post, it
  mints a read session), and the docs ask only for the read-only roles (`PVEAuditor`,
  `DatastoreAudit`, `ResourceAuditor`). the node report clont reads is cut to its `lvs`
  and `zfs list` parts as it arrives: the rest prints the subscription key, and clont
  keeps no copy of it
- a proxmox finding says what to check and where in the ui, never a command that
  deletes

## 0.6.3

### features

- aws first run with no yaml and no role: an empty `clont.yaml` scans the account your
  current creds belong to, says so next to the account, and lists the checks those creds
  were denied. `CLONT_AWS_REGIONS` narrows it, `CLONT_AWS_CURRENT_CREDS=0` turns it off.
  `role_arn` is optional in the yaml too
- proxmox ve as an on-prem backend: `inventory.kind: proxmox`, read over the rest api
  with a `PVEAuditor` token, priced and checked for waste like a vcenter site

### other

- pypi summary leads with vmware, same as the readme
- ci runs the tests on python 3.12, 3.13 and 3.14

## 0.6.2

### features

- `clont demo`: a full report on fake aws + vsphere data, offline, no creds.
  `pip install 'clont[demo]'`
- vcenter first run with no yaml: `CLONT_VSPHERE_HOST` / `_USER` / `_PASSWORD`, priced
  off a default per-host rate card, and the report says so
- reports end with a link to the repo

## 0.6.1

### install

- runs on python 3.12 and 3.13 too, not only 3.14. before this, `pip install clont`
  on 3.12/3.13 quietly picked the empty 0.0.1 placeholder with no `clont` command

### features

- alert routing: `channels.destinations` names extra slack/discord/telegram
  targets, `channels.routing.routes` sends a matching alert (by `kind`, `account`,
  `cloud`, `owner` tag or vm folder, `place`) only there, first match wins.
  no match goes to the shared channels as before, the log still gets everything
- routing owners: aws owner tags come from the tagging api (`tag:GetResources`),
  once per account per hour, only when a route matches on `owner`. vsphere
  findings carry the vm's folder and cluster as `place`

## 0.6.0

### features

- heartbeat: clont posts "clont alive, N cycles, M collectors failing" to every
  channel, the first one at start, then every 8h by default
  (`heartbeat.every_hours`, 0 turns it off)
- `heartbeat.ping_url` (https only) is hit after every good cycle, so a
  healthchecks.io style check alerts when clont goes silent
- resolved alerts: a warn/critical alert missing for
  `channels.resolve_after_cycles` clean cycles in a row (default 2, 0 = off)
  gets a "RESOLVED" message on slack, discord, telegram and the log. it repeats
  the alert title, severity, when it fired, how long it lasted and the original
  text. a cycle with a failed collector never resolves anything
- the alert state file now keeps title, text, severity and first-seen time per
  alert, so a restart still resolves what was open. old files load as before

## 0.5.9

### docs

- readme, setup guides, chart and pypi descriptions refreshed to match the
  features: aws (incl. ai agent spend), vmware and kubernetes, alerts to slack,
  discord or telegram
- setup guides start with `clont config check`, a parse-only check before
  the first real cycle
- pypi keywords: finops, cloud-cost, cost-optimization, aws, vmware, kubernetes

## 0.5.8

### fixes

- discord alerts work again: webhook posts now send a `clont/<version>`
  user-agent. discord's cloudflare blocked python's default one with
  `403 forbidden` (error 1010), so every discord send failed

## 0.5.7

### fixes

- `log_level: debug` no longer writes aws credentials to the log: boto3,
  botocore, urllib3 and s3transfer stay at `info`. before, botocore printed the
  sts session token on every request and the assumed-role secret key once per run
- the public ipv4 estimate no longer makes a spend digest, forecast or budget on
  its own. with no cur and no cost explorer you got "daily spend 0.48 usd" and a
  month-end forecast built only from the address count; with a cur its digest
  shared the real digest's event key and could replace it
- `clont --version`

## 0.5.6

### docs

- docs checked against the code, stale bits fixed: `repeat_hours` (not
  `repeat_after`), `clont --help` (there is no `--version`), the spike baseline is
  a median of past same weekdays, preflight probes a few grants not the whole policy
- added what was missing: the `api` block, ami gc keys, agent spend keys and a
  findings section for it, `channels.state_file`, chart `persistence.*`, the event
  collector and `RefreshStorageInfo` in the vsphere call list
- 0.5.5 hidden-vm guard and esxi peers explained, with the known limit: a thick
  hidden vm is still not seen, only the age gate and `onprem_gc_keep` protect it
- one alias per aws account, not per environment, or every event comes twice
- `clont.example.yaml` now lists every finops key, plus `inventory.cns_clusters`
- contributing: `uv sync`, dev is a dependency group, not an extra

## 0.5.5

### fixes

- vsphere gc no longer calls a vm the login can't see garbage. a real vcenter drops
  such a vm from every list (`host.vm`, `datastore.vm`, even the permission read), so
  the old check never fired; now the datastore's `summary.uncommitted` is summed
  against the visible vms, and a gap over 1 GiB makes that datastore all-live with a
  reason. vcenter only, a host agent's total counts loose files too. a thick hidden
  vm is still not seen
- a standalone esxi host as a peer of a vcenter now matches shared datastores. the
  host says `/vmfs/volumes/<id>`, vcenter `ds:///vmfs/volumes/<id>/`, so the peer's
  vms never kept anything live

## 0.5.4

### fixes

- oauthlib 4.0.0 -> 4.0.1 in `uv.lock` (CVE-2026-49272, pulled in by the `k8s` extra)

## 0.5.3

### fixes

- vsphere gc no longer steps back on every datastore with a long-running vm. esxi
  stamps `layoutEx` at power-on and leaves it, so an old layout time alone isn't
  stale any more: it is checked against the browse (taken before boot, a disk
  over 1 GiB bigger on disk, an unnamed newer file in the vm's folder)
- vms that fail that check get one `RefreshStorageInfo` (allowed under Read-Only)
  and are read again before gc gives up on their datastore

## 0.5.2

### fixes

- "compute optimizer not enabled" and "aws health unavailable" are logged once
  per account per process, not on every daemon cycle

## 0.5.1

### upgrading

- optional: `ec2:DescribeInstanceCreditSpecifications`. with it clont skips the
  credit balance on unlimited instances, without it they are still read

### fixes

- `gp2-gp3` on small disks: gp2's 128 MiBps now counts as parity with gp3's free
  125, so disks under ~6 GiB get the advice again and the rest save the full
  storage delta. the 250 MiBps tier is still billed
- no more `CPUCreditBalance` alarm on unlimited burstables (ec2 t3/t4g in unlimited
  mode, every rds db.t3/db.t4g). a zero balance there never throttles, and a fresh
  instance starts at zero, so each new one alarmed

## 0.5.0

### upgrading

- optional: `Datastore.Browse` on the vsphere role turns on datastore gc. without
  it clont warns once per run and `unaccounted-storage` stays a size, see
  [docs/setup-onprem.md](docs/setup-onprem.md)

### finops

- k8s: `rightsize-workload` no longer prices replicas on nodes that take no pods
  (tainted masters, cordoned). control-plane static pods stop showing up as savings
- on-prem: `old-vm-snapshot` (snapshots older than `onprem_snapshot_max_days`,
  default 3, sized off `layoutEx`, backup leftovers named) and
  `consolidation-needed` ($0, a risk). still under the Read-Only role
- on-prem datastore gc: `orphaned-vmdk` and `unregistered-vm`, from
  `layoutEx` edges against the datastore file list. fresh files
  (`onprem_gc_min_age_days`, 7), `onprem_gc_keep` paths, `.fcd` / csi dirs,
  isos and datastores mounted outside the pass are live. what gc lists comes off
  `unaccounted-storage`, and a datastore that fails the parity check drops its rows
- a vm with no `layoutEx` makes only its own datastores all-live, not the whole site
- a datastore whose free space lags its vms (hostd after a power-on) is all-live with
  a refresh hint, not a parity failure
- two or more orphaned disks under the savings floor on one datastore fold into one
  `small-orphans` row
- `inventory.browse` (default `true`) turns the browse off per site
- preflight checks `Datastore.Browse` with `HasPrivilegeOnEntities` once per run;
  a datastore refused once is not browsed again that run
- datastore browse paths come out in the `layoutEx` form whatever the host
  answers (`[ds]/vm` from vcsim, `[ds] vm/` from esxi)
- on-prem `cns-leftover` (vcenter only, `Cns.Searchable`): csi volumes whose cluster
  clont reads and holds no pv for them. only cluster ids mapped in
  `inventory.cns_clusters` get a verdict, a learned id goes in the warning
- gc findings say a resource is likely unused and what to check before removing it,
  never "delete". `unregistered-vm` lists the files it checked, never the folder
- files of vms on other configured `onprem:` sites and files a live vm's devices
  point at (mounted isos) are live. vms the login can't read make a datastore
  all-live or the findings `low confidence`. a site with no `inventory:` block
  counts as one that could not be read
- `template-disk` on a vcenter says when the template was last cloned, or that it
  wasn't over the event history vcenter still holds. no verdict on esxi or a failed read

### fixes

- an `old-vm-snapshot` on a vm already priced as stopped, template or orphan is a
  $0 risk, not counted twice
- rightsize findings with $0 savings are dropped
- cns skips datastores gc refused or called stale
- a running vm with no layout time is an unknown lag, not never-stale

- on-prem: a running vm whose `layoutEx` is over `onprem_layout_max_lag_minutes` (10)
  older than its datastore's free space no longer reads as `unaccounted-storage`, and
  gc treats that datastore as all-live
- k8s: a static pod (owned by its `Node` on a real kubelet) is its own workload, no
  longer one per-node "workload" holding the whole control plane
- k8s: `usage: off` unquoted in yaml is read as `off`, not rejected as a bool
- spend digest, spike, forecast and budget events carry the records' cloud, not
  always `aws`
- k8s pool findings count only the nodes that take pods, the ones the % is over
- k8s: `pass_ttl_seconds` per cluster, so a faster loop can take more usage samples

### tests

- `tests/test_vsphere_vcsim.py`, opt-in (`CLONT_VCSIM=1`): the real vsphere code
  against vcsim — snapshot tree, `layoutEx`, the browse, gc end to end and the
  read-only call list, which now includes `SearchDatastoreSubFolders_Task`

## 0.4.1

### finops

- aws backup snapshots (`aws:backup:source-resource`) are no longer reported as
  stale or orphaned, in `snapshots` and eks leftovers. the vault owns them, same
  as dlm

## 0.4.0

### upgrading

- widen the read-only role first: `ec2:DescribeImages`,
  `ec2:DescribeImageAttribute`, `ec2:DescribeSnapshotAttribute`,
  `ec2:DescribeLaunchTemplates`, `ec2:DescribeLaunchTemplateVersions`,
  `autoscaling:DescribeLaunchConfigurations`, optional `backup:ListBackupVaults`
  + `backup:ListRecoveryPointsByBackupVault`, and `ssm:DescribeParameters` +
  `ssm:GetParameters` (`ClontAmiAliases`). see [docs/iam.md](docs/iam.md).
  preflight probes `ec2:DescribeImages`, `ec2:DescribeLaunchTemplates` and
  `autoscaling:DescribeLaunchConfigurations`; any other missing grant shows up
  as a WARNING in the run log naming it. a missing required grant makes the
  region report no orphans, it never guesses

### finops

- orphaned amis: mark and sweep from instances, launch templates and launch
  configurations. an orphan ami and the snapshots only it holds are one
  finding, and the finding says why it's an orphan
- dlm, aws backup, shared amis, ami ids in ssm parameters, `clont:keep` and
  `finops.ami_keep` are roots. a snapshot that is shared, public or used by a
  launch template is kept, never on the delete list.
  `ami_unlaunched_days` (120) and `ami_min_age_days` (30) set the window
- eks leftovers: volumes, csi snapshots, addresses, and load balancers a
  deleted cluster tagged `owned`, one finding per cluster. a running instance
  that still carries the tag keeps the cluster alive. clusters are listed in
  every enabled region, so an explicit `regions:` list can't make a live one
  look gone
- stale snapshots: one that backs an ami or is dlm-owned is no longer
  reported. behind an orphan ami it is part of that ami's finding

### helm chart

- chart and appVersion move to 0.4.0

## 0.3.8

### alerts

- `channels.state_file` keeps last-sent times on disk, so a restart no longer
  re-alerts every open condition. unset = memory only, as before
- helm chart sets it to `/var/lib/clont/alert-state.json`; `persistence.enabled`
  adds a pvc so it survives a pod reschedule too, `fsGroup: 10001` lets the pod
  write to it

### docs

- python 3.14 in the install docs
- `SECURITY.md` and `CONTRIBUTING.md`

### helm chart

- chart and appVersion move to 0.3.8

## 0.3.7

### finops

- forecast no longer dips on a half-loaded cur day: the last day is left out of
  the average and counted as max(billed so far, usual cost for that weekday)
- the same cur warning is logged once, not on every pass

### docs

- `cloudwatch:GetMetricData` moves into the main iam policy
- `clont.example.yaml` marks `allow_cloudwatch_metrics` as paid, with the price

### helm chart

- chart and appVersion move to 0.3.7

## 0.3.6

### finops

- idle elasticache: a cache or replication group that served no get/set commands
  over the window (redis, valkey, memcached)
- idle dynamodb: a table with no consumed reads or writes, gsi reads included;
  tables younger than the window are skipped
- both ride `finops.allow_cloudwatch_metrics`, like idle rds
- `clont.example.yaml` turns `allow_cloudwatch_metrics` on

### docs

- iam the cur setup script needs: `cur:*`, `bcm-data-exports:*`, s3 bucket rights

### helm chart

- chart and appVersion move to 0.3.6

## 0.3.5

### cur

- the role needs `s3:ListBucket` beside `s3:GetObject`, else a missing manifest reads
  as AccessDenied; the setup notice and `docs/iam.md` say so

### docs

- `docs/setup-cloud.md`: cur 2.0 export and bucket policy via aws cli, marked aws only
- clont never creates the export, it is made once by hand; bucket names are examples
- irsa trust policy for eks

### helm chart

- chart and appVersion move to 0.3.5

## 0.3.4

### docs

- "before you install" steps in the readme: cur bucket and `clont-readonly` role for
  aws, vcenter user and rate card for on-prem
- `docs/setup-cloud.md` reordered: bucket and export first, then the role

### helm chart

- chart and appVersion move to 0.3.4, so the default image tag exists in ghcr
  (0.3.2 had no image)

## 0.3.3

### agent spend

- per-agent spend report off cur — tokens, cache and fixed floors per agent, named by
  `finops.agent_tag_keys`; empty list = off
- agent spend detector — one event per agent and account, WARN when fixed floors eat
  `agent_floor_pct` of the bill, plus a finding for uncached input tokens
- idle agent stack — a floor that kept billing with no token traffic for
  `agent_idle_days`
- tested on real cur 2.0 rows from a bedrock nova micro run

### cur

- reads cur 2.0 exports
- finds the cur export by itself, no bucket/prefix in the config needed

## 0.3.2

### helm chart

- `charts/clont` — deployment, configmap, serviceaccount, optional rbac for the
  in-cluster kubernetes source, and a `helm test` hook that validates the config
- three example values files: `values-cloud.yaml`, `values-onprem.yaml`,
  `values-hybrid.yaml` (aws and your own iron in one release)

### docs

- `docs/setup-cloud.md` and `docs/setup-onprem.md` — step-by-step setup from an
  empty account to a running deployment, written for a first-time install

### fixes

- `clont run --once --summary` counted accounts from `aws` only, so an on-prem-only
  scan reported "no accounts"; sites are counted too now

## 0.3.1

### compute optimizer

- an access denial is no longer reported as "not enrolled" — `AccessDenied*` logs a
  WARNING naming the missing grant, `OptInRequiredException` stays INFO
- lambda and rds recommendations need a grant on the underlying service:
  `lambda:ListProvisionedConcurrencyConfigs`, `rds:DescribeDBClusters`, both added to
  the read-only policy in `docs/iam.md`
- preflight probes the lambda and rds recommendation calls, so a missing grant shows
  up before a run instead of silently returning nothing

## 0.3.0

### vsphere / on-prem

- vsphere provider — one inventory and capacity pass over vCenter or a standalone ESXi host
- on-prem rate card, allocated per site and per cluster to cpu, memory and disk
- cost records and 8 kinds of priced waste finding from that same pass
- measured usage from vCenter perf counters, so idle and rightsize use p95, not configured size

### kubernetes on-prem

- nodes mapped onto the priced node pools they run on
- namespace showback over the priced pool
- workload rightsizing against measured usage
- node-pool and pvc findings, with pvc capacity netted against the datastore it occupies

Earlier releases: see the git history.
