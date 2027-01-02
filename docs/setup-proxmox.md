# quick start: proxmox ve

follow this top to bottom and you end up with an agent that watches your proxmox
cluster, says what each guest costs and what you could clean up. about 20 minutes.

**nothing here changes your cluster.** the token is read-only and everything clont
does with it is a `GET`.

**there is no invoice to read.** you write down what the iron costs a month, clont
measures the cluster and divides. that table is the *rate card*. everything after it —
daily digest, spikes, month-end forecast, budgets, savings — works like the aws side.

tested on proxmox ve 9, backup server 4 and datacenter manager 1.2.

## before you start

- a cluster or a single node, and someone who can create a user in it
- somewhere to run a small container: a linux box with docker, or a kubernetes
  cluster. steps 1 to 5 only need python 3.12+ on your laptop
- the box running clont must reach one node on port 8006
- rough monthly numbers for the hardware: purchase price, power, rack. estimates are
  fine

## words used below

| word | means |
|---|---|
| site | one alias in the config, usually one cluster (`lab`). |
| guest | a vm (qemu) or a container (lxc). |
| rate card | what the cluster costs a month. you write it, clont divides it. |
| weights | how that cost splits over cpu / ram / storage. must add up to 1.0. |
| rrd | the history behind pve's graphs. clont reads usage and past days off it. |

## 1. a read-only token

on any node:

```sh
pveum user add clont@pve
pveum acl modify / -user clont@pve -role PVEAuditor
pveum user token add clont@pve ro --privsep 0   # prints the secret once
```

- `PVEAuditor` is built in and can only look. **it is all clont ever needs** — if
  something asks you for more, it isn't clont. a token that can do more works, and
  clont names what it holds and doesn't need.
- keep the grant on `/`. guests the token can't see leave disks that look like
  nobody's, so with a narrower grant clont judges no leftover volumes at all.
- `--privsep 0` lets the token use the user's grant. with `--privsep 1` it holds
  nothing until the token itself gets the role.

what it reads, call by call: [iam.md](iam.md#own-iron-a-proxmox-ve-token).

## 2. a first look, no yaml

```sh
sudo apt install python3-venv                # debian and ubuntu, once
python3 -m venv ~/clont-venv && . ~/clont-venv/bin/activate
pip install clont

scp root@pve-1.lab.local:/etc/pve/pve-root-ca.pem .   # the ca pve signs its nodes with

export CLONT_PVE_HOST=pve-1.lab.local        # any node, host:port if it isn't 8006
export CLONT_PVE_USER='clont@pve!ro'         # user@realm!token, keep the single quotes
export CLONT_PVE_PASSWORD='...'              # the token secret
export CLONT_PVE_CA_BUNDLE=pve-root-ca.pem   # leave it out if a public ca signed your nodes
clont run --once --summary report.txt
```

the venv because debian and ubuntu refuse a plain `pip install`. a new shell needs the
`. ~/clont-venv/bin/activate` again.

one cycle, then it exits. a real cluster takes a minute or two, most of it is the nodes
putting their report together. the report of a three-node lab with little to find, long
lines cut:

```
  no recoverable waste found in this scan

  2 finding(s) across 1 account(s): proxmox (default rate-card prices, not your real costs)

  $0.00/mo   x1    old-vm-snapshot (waste)
               - old-build [lab-pve]  $0.00/mo  old-build has 1 of 1 snapshot(s) older than 3 days …
  $0.00/mo   x1    thin-overcommit (waste)
               - pve-2/local-lvm [lab-pve]  $0.00/mo  pve-2/local-lvm is thin-provisioned 1.53x: …

     $86.65   vm 100  web-small  1 vcpu, 1 GiB ram
     $79.85   ct 200  ct-dns     1 vcpu, 0.5 GiB ram, 1 GiB disk
     $48.75   ct 201  ct-free    0.6 vcpu, 0.2 GiB ram, 1 GiB disk
      $0.00   vm 102  big-idle   4 vcpu, 4 GiB ram, stopped
      $0.00   vm 101  old-build  2 vcpu, 2 GiB ram, stopped
  $1,509.75   free capacity, paid for all the same
  $1,725.00   all together
```

the list is every guest's share of what the cluster costs a month, how it is split is
[below](#what-a-guest-costs). for a report with more in it, off a made-up cluster:
`clont demo`.

the screen stays quiet unless something is wrong, `-v` shows what clont does.

the prices come off a default card, 575 a month per node, and the report says so. they
rank the waste, they aren't your costs yet.

no python 3.12 (debian 12 has 3.11)? the image does the same, with the variables above exported:

```sh
chmod 644 pve-root-ca.pem      # the container is not root
docker run --rm -e CLONT_PVE_HOST -e CLONT_PVE_USER -e CLONT_PVE_PASSWORD \
  -e CLONT_PVE_CA_BUNDLE=/ca.pem -v $PWD/pve-root-ca.pem:/ca.pem:ro \
  ghcr.io/clont-app/clont:0.7.5 run --once --summary -
```

below, `clont` is the one in the venv.

## 3. write the rate card

monthly numbers for the whole cluster, in one currency:

| line | what to put in |
|---|---|
| `hardware_capex` + `lifetime_months` | what the nodes cost to buy, and how long you write them off (60 is common). or a monthly `hardware_amortization` if you already have that number. |
| `power_and_cooling` | monthly, all nodes |
| `rack_and_network` | monthly — colo space, switches, uplinks |
| `licenses` | monthly — proxmox subscriptions, windows |
| `support`, `staff` | optional |

clont prints `USD` whatever you write. nodes that differ a lot get a card each, see
[one card per node](#one-card-per-node).

**start rough, refine later.** a card that's 20% off still ranks your waste in the
right order.

## 4. write clont.yaml

one file, the whole configuration. replace the marked values:

```yaml
interval_seconds: 300
onprem:
  lab:                                 # <- your site alias
    inventory:
      kind: proxmox
      endpoint: pve-1.lab.local        # <- any node, no https://
      username: clont@pve!ro           # <- step 1
      password_env: LAB_PVE_TOKEN      # the variable that holds the token secret
      ca_bundle: pve-root-ca.pem       # <- /etc/pve/pve-root-ca.pem off a node
    rate_card:                         # <- step 3, the whole cluster
      hardware_capex: 36000
      lifetime_months: 60
      power_and_cooling: 240
      rack_and_network: 150
    weights: {cpu: 0.5, ram: 0.3, storage: 0.2}
channels:
  log:
    min_severity: info                 # print everything to stdout for now
```

with `onprem:` in the file the `CLONT_PVE_*` variables are ignored. every key is in
[configuration.md](configuration.md).

## 5. check it, then one real cycle

```sh
clont config check -c ./clont.yaml     # parses the file, no api calls

export LAB_PVE_TOKEN='...'
CLONT_CONFIG=./clont.yaml clont run --once --summary -
```

`costs=` above 0 means the cluster was read and the card applied. an `errors:` block at
the bottom says what couldn't be read, and `can't start` means nothing was: the line
above it says why.

two things that look odd on the first run and aren't:

- **the month is already there.** clont puts the past days back off the rrd, so month
  to date, the forecast and the budgets work on day one.
- **`orphan-volume` and `stray-volume` come a week later.** pve doesn't say how old a
  volume on lvm or zfs is, so the daemon watches one stay unused for 7 days before it
  says so. a one-shot run never lists them.

## 6. run it for real

**docker, on any linux box** — with `ca_bundle: /etc/clont/pve-root-ca.pem`:

```sh
chmod 644 clont.yaml pve-root-ca.pem     # the container is not root
docker run -d --name clont --restart unless-stopped \
  -v $PWD/clont.yaml:/etc/clont/clont.yaml:ro \
  -v $PWD/pve-root-ca.pem:/etc/clont/pve-root-ca.pem:ro \
  -e LAB_PVE_TOKEN='...' \
  ghcr.io/clont-app/clont:0.7.5
docker logs -f clont
```

**kubernetes, with helm** — start from
[values-proxmox.yaml](../charts/clont/examples/values-proxmox.yaml):

```sh
kubectl create ns clont
kubectl -n clont create secret generic clont-pve --from-literal=token='...'
kubectl -n clont create configmap clont-pve-ca --from-file=pve-root-ca.pem
helm install clont oci://ghcr.io/clont-app/charts/clont -n clont -f values-proxmox.yaml
helm test clont -n clont       # checks the config the pod mounted, no api calls
```

slack, teams, discord and telegram are the same as everywhere:
[setup-onprem.md](setup-onprem.md#8-notifications).

that's the whole setup. the rest of this page is how clont reads a cluster and what
you can add.

## what a guest costs

| guest | billed on |
|---|---|
| running vm | its vcpus, its ram, what its disks hold |
| stopped vm, template | its disks |
| container with `cores` | its cores, its ram, what its disks hold |
| container with only a `cpulimit` | that fraction, 1.5 cores say |
| container with neither | its p95 cores once there are two days of rrd, before that ram and disks only |

- the part of the cluster no guest uses is a `headroom` line, so the total is always
  your card. guests that reserve more than the cluster has, vcpus mostly, are more than the
  card together, so there the line is negative and the report calls it `overcommit`.
- the days come off each node's and guest's rrd, the last month of them. a day every node
  was off is in it too, with every guest off: the iron is paid for either way.
  `inventory.backfill: false` starts with today instead.
- `idle-vm` and `rightsize-vm` use the p95 over `usage_window_days` (14, 30 at most).
- a storage replication job's copy is its guest's space too, and the cost record names
  the node it's on (`replicated_to`).
- a disk two guests have is billed to one of them, a running one first. a physical disk or
  a raw lun handed to a guest isn't the pool's storage and isn't billed as such.

### one card per node

an old 16-core node and a new 128-core one shouldn't cost the same per core. name the
nodes, each with its own lines, and the cluster card is what they share:

```yaml
    clusters:
      lab-pve:                                    # the cluster's name in pve
        rate_card: {rack_and_network: 300}
        nodes:
          pve-1: {hardware_capex: 24000, power_and_cooling: 120}
          pve-2: {hardware_capex: 9000, power_and_cooling: 60}
```

a guest pays its node's rate, storage stays cluster-wide. the exact rules:
[setup-onprem.md](setup-onprem.md#4-write-clontyaml).

## storage

| storage | a disk is billed | its snapshots | leftover volumes |
|---|---|---|---|
| lvm-thin | what it holds, while it isn't active its size* | named, only a saved ram state is sized | found |
| lvm | its size | saved ram states and volume chains are sized | found |
| zfs | what it holds | sized on a sparse pool or a container's subvol | found |
| ceph rbd | its size*, the pool says its copies and raw size | named | not judged |
| dir, nfs, cifs and the rest | its size* | named | not judged |

\* pve doesn't say how full it is. so it's the size, but never more than the storage has in
use, and a `stopped-vm` with such a disk says "up to".

- a shared storage counts once, `local-lvm` is one per node. storages for isos and
  backups only aren't counted.
- two storage ids on one ceph pool, thin pool, zfs pool, lun or export are one space
  and count once. two `dir` storages on one filesystem count twice: pve doesn't say
  they share it. a disk on a disabled id is billed off the other id of its space.
- two shared `lvm` ids with no `base` lun, on groups of one name and one size, count once
  too. two arrays set up alike look the same to pve: name the lun, or give the groups
  names of their own.
- ceph's capacity is after its copies, erasure coded pools too. pools on one crush root
  share their free space.
- `thin-overcommit` adds up what every disk on a storage may still grow to.
- a plain lvm storage on the volume group pve itself lives on shows root and swap as
  space no guest accounts for.

## leftover volumes

pve names a guest's volumes for the guest (`vm-101-disk-0`). clont checks each one
against what every guest points at: disks, `unusedN`, cloud-init, saved ram, every
snapshot and every pending change.

| finding | what it is |
|---|---|
| `unused-disk` | a guest's `unusedN`: detached, kept, still holding space |
| `orphan-volume` | named for a vmid no guest has |
| `stray-volume` | its guest exists and points at it from nowhere: a failed move, a migration's copy on the old node, an import never attached |

no finding says delete. each says what clont checked and what you should check first.

**never called a leftover:**

- anything younger than `finops.onprem_gc_min_age_days` (7). clont remembers since when,
  so a restart starts the week again
- volumes of a guest that is locked, busy in a task, on a node that is down, or whose
  config didn't come back
- a linked clone's base, a replication job's copy
- a volume a guest uses by its path: a bind mount of a zfs subvol, `/dev/pve/…` as a disk
- the only copy of a disk a guest names, on whatever node it is
- a name pve didn't give, like a kubernetes driver's `vm-9999-pvc-…`

**why ceph, nfs and dir aren't judged:** pve lists guest volumes there only to a token
that may change disks. clont stays read-only, so it says which storages it skipped and
`unaccounted-storage` keeps their size. on lvm, lvm-thin and zfs the node report names
every volume and `PVEAuditor` may read it.

two storage ids on one pool aren't judged either, a disabled one included: each lists the
other's volumes, and a guest names only one of the two. the same for a volume group every
node sees and nobody ticked `shared`. that one also counts once per node, so a GiB looks
cheaper than it is: tick it.

### shared with a cluster clont can't see

a cluster only knows its own guests, so on a lun or an nfs export another cluster also
uses, that cluster's disks look like orphans. two ways out:

- add the other cluster as its own `onprem:` site. its guests' disks count as live,
  matched by what the storage points at (export, iscsi target, lun, ceph pool), not by
  its name.
- or name the storage, and nothing on it is judged:

```yaml
    inventory:
      kind: proxmox
      shared_storages: [san]   # storage ids as in storage.cfg
```

without either, a leftover on shared storage says another cluster may use it.

## a node that is down

- it stays in the card and is a `powered-off-host`.
- its guests are `unknown` and pay for their disks only. none of them is a
  `stopped-vm`, nobody knows whether they ran.
- its disks and its own storages stay as clont last saw them. a clont started while the
  node is down never saw them, so they are missing until it's back.
- `unaccounted-storage` leaves out its storages and the ones its guests may have disks on.

a node or a storage that is there and doesn't answer for one pass is handled the same way.

a node that runs no guest is a `zombie-host`, unless it has ceph disks or somebody's
replica on it.

## snapshots

`old-vm-snapshot` names every snapshot older than `finops.onprem_snapshot_max_days` (3)
and which of them kept the ram. it's priced only where the storage says what a snapshot
holds, see the table above. on a sparse zfs pool that is only once all of a guest's
snapshots are old, a newer one shares their blocks. where it doesn't,
`unaccounted-storage` names the guests whose snapshots may be part of it.

## owners from tags and pools

proxmox tags have no key, so clont splits them on the keys it knows: `owner-alice` is
owner=alice, `cost-center-42` is cost-center=42. the separator is any of `-_.+:=`. the
guest's pool is `pool=<name>`.

```yaml
    inventory:
      kind: proxmox
      tag_keys: [squad, env, cost-center]   # default: owner, team, env, app, project…
finops:
  required_tags: [squad, pool]              # spend per squad and per pool
```

`channels.routing` sends an alert to the team it belongs to, by owner tag, then by pool,
then by cluster: [configuration.md](configuration.md).

## kubernetes on proxmox

```yaml
kubernetes:
  apps:
    priced_by: lab                       # the site its node vms are in
    kubeconfig: /etc/clont/kubeconfig    # or in_cluster: true
```

- `pip install 'clont[k8s]'`, the docker image has it. the access it needs is
  [get/list on six resources](iam.md#kubernetes-get--list-nothing-else).
- nodes are matched to vms by bios uuid, then by name.
- a volume of the [proxmox csi driver](https://github.com/sergelogvinov/proxmox-csi-plugin)
  is never called a leftover. one no node has attached is named in
  `unaccounted-storage` as most likely a cluster's and taken out of its number. on ceph
  and nfs clont can't list it, there it stays in the number.
- while clont can't read the cluster or its pvs, no volume on the site is called a
  leftover: it could be one of the cluster's.
- a volume whose claim is gone is the cluster's own finding, `released-pv`.

## backups

a proxmox backup server is read with its own token, `DatastoreAudit` for the user and
for the token:

```sh
proxmox-backup-manager user create clont@pbs
proxmox-backup-manager user generate-token clont@pbs ro
proxmox-backup-manager acl update /datastore DatastoreAudit --auth-id clont@pbs
proxmox-backup-manager acl update /datastore DatastoreAudit --auth-id 'clont@pbs!ro'
```

```yaml
onprem:
  lab:
    backup:
      endpoint: pbs.lab.local     # port 8007
      username: clont@pbs!ro
      password_env: LAB_PBS_TOKEN
      ca_bundle: pbs.pem          # /etc/proxmox-backup/proxy.pem on it, it signs itself
      rate_card:                  # optional, what the backup box costs a month
        hardware_capex: 24000
        lifetime_months: 60
        power_and_cooling: 80
      # namespaces: [lab]         # a pbs several sites share: this one's part
```

- each guest's cost record gets how many backups it has, how big they are and the
  newest one. with a card, the box is split over the guests by the size of their
  backups. that is before dedup: no chunk belongs to one backup alone.
- `orphan-backup` is a group no guest has any more, its newest backup older than
  `finops.onprem_backup_orphan_days` (7). its price is the most removing it can give
  back.
- several sites on one pbs: give all but one their `namespaces`, and every site the same
  card. each bills its own part. the one that names none, say the box's owner, has the
  rest: every namespace nobody named, and the free space. leave the card out on a site and
  its part is billed there too, on no guest, and its orphans show $0. two sites that name
  none both bill all of it.
- a pbs that doesn't answer is a warning, the guests are billed without it. a datastore in
  maintenance stays as it was last read.

## subscriptions

each node's subscription level, sockets and due date are read and put on the pool's cost
record, never the key. three findings, all $0: `subscription-mixed` (proxmox supports a
cluster only when every node has the same level), `subscription-lapsed`, and
`subscription-renewal` within 30 days.

the list price is in euro and your card may not be, so it goes on the card only when you
say what a euro is in it:

```yaml
onprem:
  lab:
    subscription:
      eur_rate: 1.17      # one euro in the card's currency
      standard: 550       # eur per socket and year, set yours if it isn't the 2026 list
```

a card with its own `licenses` line keeps it.

## traffic

each guest's traffic a day is on its cost record (`net_in_gib`, `net_out_gib`). pve
counts every byte on its nics, neighbours on the same bridge included, so it is a meter
and not an internet bill. set a price only when you pay for transit on top of the card:

```yaml
onprem:
  lab:
    network:
      price_out_gib: 0.02     # adds a `network` line per guest a day
```

`network.meter: false` turns it off.

## several clusters

give each cluster its own `onprem:` site, with its own token and card.

or read them all through a **proxmox datacenter manager** (1.2 or later) with one token.
in its access control: a user `clont@pdm`, an api token `ro` for it, and the
`ResourceAuditor` role on `/resource` for both.

```yaml
onprem:
  lab:
    inventory:
      kind: proxmox
      via: pdm
      endpoint: pdm.lab.local          # port 8443
      username: clont@pdm!ro
      password_env: LAB_PDM_TOKEN
      ca_bundle: pdm.pem               # /etc/proxmox-datacenter-manager/auth/api.pem on it
      # remotes: [lab-pve]             # unset, every pve remote it has
    rate_card: {hardware_amortization: 1200, power_and_cooling: 150}   # all of them together
```

- each remote is a site of its own, `lab/lab-pve`. that is also what a kubernetes
  cluster writes in `priced_by`.
- the card is charged once and the clusters share it, a core or a GiB costs the same in
  each. one that differs gets its own lines under `clusters:`, as in
  [setup-onprem.md](setup-onprem.md#3-write-the-rate-card). a remote that didn't answer
  when clont started takes no part. one that is gone later keeps its part until clont
  starts again, the others don't get dearer for it.
- pdm passes on less than a node does: no node report, no storage config. so every disk
  is billed its size, at most what its storage has in use, no leftover volume is judged
  except `unused-disk`, and two ids on one pool count twice, as does a storage two of the
  clusters share. read the cluster directly when that matters.
- history starts when the remote was added to pdm.
- a `backup:` block needs `remotes:` with the one cluster that pbs backs up.

## what to tune

all under `finops:`, the rest is in [configuration.md](configuration.md).

| key | default | what it does |
|---|---|---|
| `onprem_min_savings_usd` | 1 | a finding worth less a month is left out |
| `idle_cpu_pct`, `onprem_idle_ram_pct` | 5, 20 | a guest has to be under both to be idle |
| `onprem_rightsize_target_pct` | 70 | how full a guest may be after shrinking it |
| `onprem_gc_min_age_days` | 7 | how long a volume has to sit unused |
| `onprem_thin_overcommit_ratio` | 1.5 | promises over capacity before it's a risk |
| `budgets` | none | monthly ceilings, `account:` takes the site alias |

## when it looks wrong

| what you see | usually |
|---|---|
| `login refused for clont@pve!ro` | the secret or the token id. the shell may have eaten the `!`, put it in single quotes |
| `holds more than clont needs: VM.Allocate, …` | the login can change the cluster. clont only sends `GET`s, but give it a `PVEAuditor` token of its own |
| `Permission check failed (/, Sys.Audit)` | the token has no role: `--privsep 1` without a grant of its own, or the grant isn't on `/` |
| `unable to get local issuer certificate` | pve signs its own certificates, point `ca_bundle` (or `CLONT_PVE_CA_BUNDLE`) at a copy of `/etc/pve/pve-root-ca.pem`. don't turn `verify_ssl` off |
| `Hostname mismatch` | the certificate doesn't have the name in `endpoint`. a node's has its name and its ip, pbs and pdm have the name only |
| `redirect to …, not followed with the token` | `endpoint` is a proxy that sends you on, name the node itself |
| `no json came back` | something else answers on that port |
| nothing at all when one node is down | that node is your `endpoint`. a dns name that follows a live node helps |
| no idle / rightsize findings | under two days of rrd, or `usage_window_days: 0` |
| `not valid yaml` | a token or password that starts with `!`, `*`, `&`, `%` or `@`, or has a colon and a space in it, needs quotes |
| `leftover volumes not judged` | the token doesn't have `VM.Audit` on `/vms`, a task list didn't come back, or a kubernetes cluster on the site couldn't be read. the log says which |
| a storage named as not judged | ceph, nfs, dir, or two ids on one pool, see [leftover volumes](#leftover-volumes) |
| `N volume(s) no guest points at are a csi driver's` | a kubernetes cluster's disks, clont leaves them alone |
| `sized off its last known N cpus` | the node was down when clont started. threads, not cores, until it's back |
| `left 3 reads in a row unanswered` | the node is up and its api hangs. the rest of this pass goes on without it, the next one asks again |
| `priced without it` | a storage list didn't come back and clont never had it, so every gib is a bit too dear until it does |
| site total under your real bill | the card misses something, a node was left out, or a name under `clusters:` fits no cluster. the log names it |
