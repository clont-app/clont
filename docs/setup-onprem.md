# quick start: your own iron

follow this top to bottom and you end up with an agent that watches your own
vmware (and the kubernetes clusters on it), tells you what it costs and where the
waste is. no aws anywhere. about 30 minutes.

**nothing here changes your infrastructure.** the vcenter account is read-only and
clont only ever reads.

the one difference from cloud: **there is no invoice to read.** you write down
what a pool of iron costs per month, clont measures the capacity in vcenter and
divides. that table is called the *rate card* and it is the only thing nobody can
work out for you. everything after it — daily digest, spikes, month-end forecast,
budgets, waste findings — works exactly like the aws side.

## before you start

- a vcenter (or a standalone esxi host), and someone who can create a user in it
- somewhere to run a small container: a linux box with docker, or a kubernetes
  cluster. step 1 only needs python 3.12+ on your laptop.
- rough monthly numbers for your hardware: power, rack/network, licenses, and
  what the servers cost to buy. estimates are fine — step 3 explains why.
- the pod/container must reach vcenter on port 443

## words used below

| word | means |
|---|---|
| site | one alias in the config, usually a datacenter or a floor (`dc1`). |
| rate card | the monthly cost of a pool of iron. you write it, clont divides it by capacity. |
| cluster card | the same lines, for one vsphere cluster, overriding the site's. |
| weights | how the pool's cost splits over cpu / ram / storage. must add up to 1.0. |
| priced_by | on a kubernetes cluster: which site's iron its nodes are, so pods can be priced. |

## 1. install it on your laptop first

you will run it on a server later. installing locally first means you can check
the vcenter access before any deploy.

```sh
python3 -m venv ~/clont-venv
~/clont-venv/bin/pip install 'clont[vsphere,k8s]'
~/clont-venv/bin/clont --version
```

note the `[vsphere,k8s]` — a plain `pip install clont` is aws-only and will fail
with `ModuleNotFoundError: pyvmomi`. the docker image already has both.

below, `clont` means `~/clont-venv/bin/clont`.

## 2. a read-only vcenter account

no custom role needed:

1. create a user, e.g. `clont-ro@vsphere.local` (an ad user works too)
2. in vcenter → permissions, assign it the built-in **Read-Only** role
3. assign it **at the vcenter root**, with "propagate to children" ticked

that's the whole requirement — it also covers the event log (`System.View`), which
is where `template-disk` reads when a template was last cloned. what it reads, and
why root rather than per-cluster:
[iam.md](iam.md#own-iron-a-vsphere-read-only-account).

the password never goes on a command line. you either put it in the yaml (file
mode 600) or name an env var with `password_env` — exactly one of the two.

### optional: `Datastore.Browse`, for the file list

Read-Only proves *how much* datastore space no vm accounts for
(`unaccounted-storage`), never *which files*. add one privilege and the daily
waste pass lists every `.vmdk` / `.vmx` and says which ones nothing owns:

1. vcenter → administration → roles → clone **Read-Only**, call it `clont-ro`
2. tick **Datastore → Browse datastore** (`Datastore.Browse`), nothing else
3. in permissions, swap the user's Read-Only for `clont-ro`, same place (the
   root, propagated). a standalone esxi: host client → host → permissions

the browse is `SearchDatastoreSubFolders_Task` — a task, but it only reads.
clont starts no other task and changes nothing. the one non-describe call is
`RefreshStorageInfo` on a running vm whose layout lags the disk: it restamps
vcenter's cached layout, Read-Only allows it, no disk is touched.

a datastore another `onprem:` site also mounts — a second vcenter, or a
standalone esxi host next to its vcenter — is judged against both sites' vms, so
give each one its own `inventory:` block. a peer that can't be read (or has no
`inventory:`) makes the findings `low confidence`.

| | with the grant | without |
|---|---|---|
| `old-vm-snapshot`, `consolidation-needed` | yes | yes |
| `unaccounted-storage` | the rest after gc | the whole gap, as a size |
| `orphaned-vmdk`, `unregistered-vm` | yes | no |
| `cns-leftover` (plus `Cns.Searchable`) | yes | no |
| file list in the findings | yes | no |

without it clont checks once at start, logs one warning naming the grant and
doesn't try again that run. a role granted on some datastores only is browsed
there and nowhere else. to skip the browse on purpose: `inventory.browse: false`.

two knobs, both under `finops:` ([configuration.md](configuration.md)):
`onprem_gc_min_age_days` (7) — a file touched more recently is never garbage, it
may be a vmotion, clone or backup in flight; `onprem_gc_keep` — paths gc never
judges, e.g. `["[san-01] golden/", "isos/"]`.

### optional: `Cns.Searchable`, for csi volumes nobody owns

vcenter only, and only when a `kubernetes:` cluster is priced by this site. clont
lists cns container volumes (`CnsQueryVolume`, a read on the `/vsanHealth`
endpoint) and flags the ones whose pv is gone from a cluster it reads
(`cns-leftover`). add **Cloud Native Storage → Searchable** (`Cns.Searchable`) to
the same `clont-ro` role, on the vcenter root. the age comes off the browse, so
`Datastore.Browse` is needed too. without it: one warning, no verdict.

only mapped cluster ids get a verdict. an id clont only sees on the pvs goes in the
warning with a hint, since two clusters can run with the same id. map an id only
when no other cluster uses it (cluster id is the csi config's `cluster-id`, or what
vsphere client → cloud native storage shows):

```yaml
onprem:
  dc1:
    inventory:
      cns_clusters:
        prod-k8s-cluster-id: prod   # a `kubernetes:` name, not a context
```

## 3. write the rate card

**a pool is a cluster, not a site.** a 2016 box and a 2024 box don't cost the
same per core, and a site-wide average hides the comparison you were after. so
you give the site what's true for the whole floor, and override it per cluster
where it differs:

| line | what to put in |
|---|---|
| `hardware_capex` + `lifetime_months` | purchase price of the servers, and how long you amortize them (48 is common). or a monthly `hardware_amortization` if your finance team already has that number. |
| `power_and_cooling` | monthly, the whole pool |
| `rack_and_network` | monthly — colo space, switches, uplinks |
| `licenses` | monthly — vmware, rhel, windows |
| `support`, `staff` | optional. staff is off by default, it's arguable. |

`weights` splits that total over cpu / ram / storage and must sum to 1.0.
`{cpu: 0.5, ram: 0.3, storage: 0.2}` is a reasonable start. every number clont
reports prints the weights that produced it, so a figure someone disputes can be
traced back.

**start rough, refine later.** the card sets the *scale* of a finding, not whether
it fires — a card that's 20% off still ranks your waste in the right order.

## 4. write clont.yaml

one file, the whole configuration. save this, replace the marked values:

```yaml
interval_seconds: 300
onprem:
  dc1:                                 # <- your site alias
    inventory:
      kind: vsphere
      endpoint: vc1.dc1.local          # <- hostname only, no https://
      username: clont-ro@vsphere.local # <- step 2
      password_env: DC1_VSPHERE_PASSWORD
      verify_ssl: true
      usage_window_days: 14            # how far back it reads perf counters
    rate_card:                         # <- step 3, monthly, whole site
      power_and_cooling: 3400
      rack_and_network: 1500
      licenses: 2000
      lifetime_months: 48
    weights: {cpu: 0.5, ram: 0.3, storage: 0.2}
    clusters:                          # optional, only where it differs
      prod-gen11:
        rate_card: {hardware_capex: 480000, licenses: 6000}
      dev-gen9:
        rate_card: {hardware_capex: 120000, lifetime_months: 60}
channels:
  log:
    min_severity: info                 # print everything to stdout for now
```

two notes:

- `usage_window_days: 0` prices everything but advises nothing: a vm clont
  couldn't measure is never called idle, because a missing measurement isn't the
  same as zero usage.
- a self-signed vcenter certificate needs `ca_bundle: /path/to/ca.pem`, **not**
  `verify_ssl: false`.

every key that exists is in [../clont.example.yaml](../clont.example.yaml).

**mixed hardware in one cluster.** one rate per core bills a vm on an old 16-core box
the same as one on a new 128-core box. name the nodes, each with the lines that are its
own, and the cluster card becomes what they share (the switch, the san, staff):

```yaml
    clusters:
      lab-pve:
        rate_card: {rack_and_network: 300}
        nodes:
          pve-1: {hardware_capex: 24000, power_and_cooling: 120}
          pve-2: {hardware_capex: 9000, power_and_cooling: 60}
```

- a vm pays its node's rate: that node's card over that node's cores and GiB, plus
  the cluster card spread over every core and GiB. storage stays cluster-wide.
- a node with no card pays the shared part only. a card for a node clont doesn't
  find (a typo, a node it couldn't read) is still paid, spread over the cluster, and
  logged as a warning.
- a line a node names is the nodes' alone, so the site's copy of it drops (the
  cluster's own copy stays). a node's capex takes the cluster's or the site's
  `lifetime_months`.
- the pool record says what each node costs of its own (`node_monthly`), its rates
  and its vcpu overcommit; a vm record says the rates it was billed at. idle, rightsize
  and empty-host findings use the node's rates.
- on proxmox with `subscription.eur_rate` set, each node's subscription goes on its
  own card, unless that card has a `licenses` line.

## 5. optional: add your kubernetes clusters

skip this if you only want vm-level numbers.

a cluster is a *source*, not a provider — it has no cost of its own, its nodes
are vms you already pay for. so `priced_by` names the site, and it is required:

```yaml
kubernetes:
  lab:
    priced_by: dc1              # the site whose vms these nodes are
    in_cluster: true            # clont runs inside it; else kubeconfig: /etc/clont/kubeconfig
    match_by_name: true         # match nodes to vms by name when ids don't line up
    usage: metrics-server       # metrics-server | prometheus | off
```

a node clont can't place on priced iron is reported as **unmapped**, never priced
at zero, and the startup log says how many mapped and why the rest didn't. the
rbac it needs is `get`/`list` on six resources:
[iam.md](iam.md#kubernetes-get--list-nothing-else).

## 6. check it works, before deploying anything

first make sure the file parses, no api calls:

```sh
clont config check -c ./clont.yaml
```

then one real cycle:

```sh
export DC1_VSPHERE_PASSWORD='...'
CLONT_CONFIG=./clont.yaml clont run --once --summary -
```

one cycle, a summary to the screen, then it exits:

```
clont scan summary (2026-11-09T10:21:04+00:00, clont 0.6.3)
accounts:   dc1
duration:   22.7s

collected:
  metrics=0 costs=168 recommendations=4 health=12
...
estimated monthly savings:
  940.00 USD
```

read it in this order:

1. **is there an `errors:` block at the bottom?** that's the first thing to look
   at. wrong endpoint, bad credentials and tls problems all name themselves here.
2. **`costs=`** above 0 means vcenter was read and the card applied.
3. **the startup log lines about node mapping** (if you did step 5): `mapped 4/5
   nodes` and the reason for the one that didn't.
4. **do the monthly totals look like your real spend?** if the site total is far
   off, that's the rate card, not the agent — go back to step 3.

`--summary report.txt` writes the shareable report instead (dollar figure first),
`--summary out.json` the machine-readable one.

## 7. run it for real

**docker, on any linux box:**

```sh
docker run -d --name clont --restart unless-stopped \
  -v $PWD/clont.yaml:/etc/clont/clont.yaml:ro \
  -e DC1_VSPHERE_PASSWORD='...' \
  ghcr.io/clont-app/clont:0.6.3
docker logs -f clont
```

**kubernetes, with helm** — the chart isn't published to a registry yet, so
install from a checkout:

```sh
git clone https://github.com/clont-app/clont && cd clont
cp charts/clont/examples/values-onprem.yaml my-values.yaml
# edit my-values.yaml: the site alias, the rate card, the vcenter endpoint

kubectl create ns clont
kubectl -n clont create secret generic clont-vsphere --from-literal=password='...'
helm install clont ./charts/clont -n clont -f my-values.yaml
helm test clont -n clont       # checks the config the pod mounted, no api calls
kubectl -n clont logs deploy/clont -f
```

the password reaches the pod as an env var, and `rbac.create: true` is what lets
it read the cluster it runs in:

```yaml
rbac: {create: true}
env:
  - name: DC1_VSPHERE_PASSWORD
    valueFrom:
      secretKeyRef: {name: clont-vsphere, key: password}
```

all the chart values are in
[../charts/clont/README.md](../charts/clont/README.md).

## 8. notifications

the log channel only prints. add what you use — each channel has its own severity
floor:

```yaml
channels:
  slack:
    webhook_url: https://hooks.slack.com/services/XXX/YYY/ZZZ
    min_severity: warn
    repeat_hours: 24
```

a webhook comes from a slack app → incoming webhooks. **a config with a webhook
in it is a secret** — on kubernetes put the whole yaml in a Secret and point
`existingSecret` at it.

## 9. what to tune once it runs

- **`finops.onprem_min_savings_usd`** (1) — below this, a finding is noise.
- **`finops.onprem_idle_ram_pct`** (20) with **`idle_cpu_pct`** (5) — a vm must be
  quiet on *both* to be called idle.
- **`finops.onprem_rightsize_target_pct`** (70) — how much headroom to leave over
  the p95 when it suggests shrinking something.
- **`finops.k8s_unrequested_pct`** (50) — warn when that share of a cluster's
  priced iron isn't requested by any pod.
- **`finops.budgets`** — monthly ceilings work here too; `account:` takes a site
  alias.

## proxmox ve instead of vcenter

same steps, a different `inventory:` block. nothing extra to install — the
proxmox reader is plain https, `pip install clont` is enough (add `[k8s]` for
clusters).

a read-only api token, on any node:

```sh
pveum user add clont@pve
pveum acl modify / -user clont@pve -role PVEAuditor
pveum user token add clont@pve ro --privsep 0   # prints the secret once
```

`--privsep 0` lets the token use the user's `PVEAuditor` grant. with
`--privsep 1` it holds nothing until you grant the token itself the role.

```yaml
onprem:
  lab:
    inventory:
      kind: proxmox
      endpoint: pve-1.lab.local        # any node of the cluster, no https://
      username: clont@pve!ro           # user@realm!tokenid, the `!` makes it a token
      password_env: LAB_PVE_TOKEN      # the token secret
      ca_bundle: /path/to/pve-ca.pem   # /etc/pve/pve-root-ca.pem on a node
      usage_window_days: 14
    rate_card: {hardware_amortization: 1200, power_and_cooling: 150}
```

- port defaults to 8006. a plain user (`clont@pve`, no `!`) works too, with its
  password — clont then logs in for a ticket, the only non-get it makes.
- a first look needs no yaml at all: `CLONT_PVE_HOST` (a node, `host:port` if not
  8006), `CLONT_PVE_USER` (the token id) and `CLONT_PVE_PASSWORD` (its secret) make
  one site called `proxmox`, priced off a default per-node card with no licence
  line, and the report says so. `CLONT_PVE_CA_BUNDLE=/etc/pve/pve-root-ca.pem` for
  pve's own ca, or `CLONT_PVE_INSECURE=1`. ignored once the yaml has `onprem:`.
- the cluster is one pool, a node on its own is its own. an offline node still
  counts, as a powered-off host.
- a shared storage (ceph, nfs) is one datastore, `local-lvm` is one per node.
  storages that can't hold guest disks (iso/backup only) aren't counted.
- usage comes from each guest's rrd (week or month series), so idle/rightsize
  work.
- a thin lvm or zfs disk is billed on what it holds, off the node report (data% of
  the lv, a zvol's refer), not its size; an inactive thin lv prints no data% and bills
  its size, so does ceph rbd. the report is seconds of work on a node, so a pass that
  only bills reuses one up to 6 hours old; the waste pass reads it fresh.
- a storage replication job's copy on another node is its guest's space, in its disk
  figure, and the record says `replicated_to`.
- `thin-overcommit` works on proxmox: what every disk on a storage may grow to comes
  off the guest configs. a hyperconverged ceph says its copies and raw size; pve reports
  rbd after replication, and two pools on one crush root count their free space once.
- snapshots are sized where the storage says: a ram state's volume (lvm, zfs) and a
  disk's snapshots on a sparse zfs pool or a container subvol (`zfs list` used minus
  refer, off the node report). lvm-thin, ceph rbd and qcow2 don't say, so the
  `old-vm-snapshot` finding names them and prices nothing there.
- the first run already has a month to date: the spend window's past days are put
  back off the same rrd (who existed, what ran, at what size), one read per node and
  guest a day. `inventory.backfill: false` turns it off.
- the same rrd meters each guest's traffic a day: `net_in_gib` and `net_out_gib` on
  its cost record, its nics' bytes summed over the day's slots. pve counts every byte,
  the guests on the same bridge too, so it is a meter of what a guest moved and not an
  internet egress bill. a price per GiB makes it a `network` spend line per guest a
  day, on top of the card, so set one only for what the card doesn't already pay (a
  metered transit bill). `network.meter: false` turns the meter off:

  ```yaml
  onprem:
    lab:
      network:
        price_out_gib: 0.02     # in the card's currency
        price_in_gib: 0
  ```
- a proxmox backup server is read with its own read-only token: every datastore's
  size and every backup group in it, what each guest keeps there (`backup_snapshots`,
  `backup_logical_gib`, `backup_newest` on its cost record). give the box a card and
  it is split over the guests: each datastore's share of the capacity, its used part
  over its groups by logical size (every snapshot's size, summed, what it would take
  without dedup), its free part a `headroom` line. no chunk is any one backup's, so
  that split is the one a dedup store has. a group no guest here or at a peer `onprem:`
  site has is `orphan-backup` once its newest snapshot is a week old
  (`onprem_backup_orphan_days`); a vmid pve gave a new guest after the old one's last
  backup is one too, the backups' notes name the old guest. its price is the most
  removing it gives back: pbs's gc frees only the chunks no other backup shares.

  the token: `DatastoreAudit` on `/datastore`, for the user and for its token (a pbs
  token can do only what both have). it lists snapshots and sizes and can't read a
  backup or remove one:

  ```bash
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
        password_env: CLONT_PBS_TOKEN
        rate_card:                  # optional: no card, the sizes are metered only
          hardware_capex: 24000
          lifetime_months: 60
          power_and_cooling: 80
        # namespaces: [lab]         # a pbs several clusters share, this site's part
  ```

  a pbs that several clusters back up to keeps each in its own namespace: name this
  site's, and its groups are its own while the split still counts every group. the
  free space is then the line of the site that names none. a pbs that can't be read is
  a warning, the pass bills without it.
- an lxc is billed on its `cores`. one with only a `cpulimit` is billed on that
  fraction (1.5 cores). one with neither may use every core of its node and holds
  none, so it is billed on its p95 cores once measured, and on ram and disk only
  before that (two days of rrd). its cost record says which (`cpu_rule`: `cpulimit`,
  `p95`, `ram+disk`, and `billed_vcpu`), and idle is judged on the share of one core
  it used, not of the node.
- not on proxmox yet: template clone history, cns.

**subscriptions.** each node's support subscription is read with PVEAuditor
(`/nodes/<node>/subscription`): its level, how many sockets the key covers, and its
due date. pve hands the key itself to an auditor too; clont reads the socket count off
it and keeps nothing of it. the pool's cost record says what it found
(`subscription: standard=2,notfound=1`, sockets, the earliest due date) and what it
costs a year at proxmox's list price, in eur. findings: a cluster that mixes levels
(proxmox supports a cluster only when every node has the same one), a node whose
subscription lapsed, and one due within 30 days.

the list price is eur and the card isn't, so the subscriptions go on a pool's card only
when you say what a euro is in it. then they are its `licenses` line, unless the card
has one of its own:

```yaml
onprem:
  lab:
    subscription:
      eur_rate: 1.17          # one eur in the card's currency
      standard: 550           # eur per socket per year, defaults are the 2026 list:
                              # community 120, basic 370, standard 550, premium 1100
      renew_days: 30
```

**leftover volumes.** pve names every guest volume for its guest
(`vm-101-disk-0`), so the waste pass checks each listed volume against what
every guest points at — its disks, `unusedN`, cloud-init, saved vm state, every
snapshot's config and its pending changes:

- `unused-disk` — a guest's `unusedN`: detached, kept, still holding space.
  read off the config.
- `orphan-volume` — named for a vmid no guest in the cluster has.
- `stray-volume` — named for a guest that exists and points at it from nowhere:
  a failed disk move, the copy a migration left on the old node, an import never
  attached.

all of it works with PVEAuditor, and clont asks for nothing more. pve's content
list hides guest volumes from a read-only token, so clont reads the node report
instead (`/nodes/<node>/report`, Sys.Audit): its `lvs` and `zfs list` name every
volume on **lvm, lvm-thin and zfs** storage, with what it holds. a thin volume
that isn't active prints no fill level, only its full size: that leftover says
"up to" that size and counts $0. two storage ids on one thin pool, volume group or
zfs pool list each other's volumes, and a guest names only one of them, so neither
is judged. **ceph rbd and other storages aren't
judged**: only a token that may change disks gets their guest volumes, and clont
stays read-only, so it says which storages it skipped and `unaccounted-storage`
keeps their size. a token that already holds more (an admin token) gets the
whole content list and those storages too; clont still only reads.

clont judges volumes and backups only with `VM.Audit` on `/vms` (every guest
visible) and on each vmid it would call an orphan, which PVEAuditor on `/` gives. a storage whose
list misses a disk some guest names is not judged either: the list is short, so
it may be short a leftover too.

what is never a leftover: a volume younger than `onprem_gc_min_age_days`, any
volume of a guest that is locked, named by a running task, on an offline node
or whose config or snapshot list didn't read, a linked clone's base, a replication job's copy on
its target node. the report keeps no create time (nor do ceph rbd and zfs), so
the age is how long clont has seen nothing point at a volume: the daemon
remembers, a one-shot run (or the first week after a restart) judges nothing.
an `unusedN` a snapshot still names says which snapshot: pve frees it only once
that snapshot is gone. no finding says delete; each says what to check first.

**shared storage and other clusters.** a pve cluster only knows its own guests,
so a lun, nfs export or ceph pool a second cluster also uses shows that cluster's
disks as orphans. clont handles it three ways:

- configure the other cluster as another `onprem:` site. its guests' disks on a
  storage both reach count as live. the storages are matched by what they point at,
  not by name: server and export for nfs/cifs/glusterfs, portal and target for
  iscsi, the lun's wwid and vg for lvm on it, monitors and pool for an external
  ceph. a peer site that can't be read puts `low confidence: site X wasn't read`
  on every finding on shared storage.
- a cluster clont doesn't read: list the storage, and it isn't judged at all —
  its volumes count as live.

  ```yaml
  inventory:
    kind: proxmox
    shared_storages: [san]   # storage ids as in storage.cfg
  ```
- otherwise every leftover on shared storage carries the doubt that a guest of
  another cluster may use it.

a vmid can be reused: delete guest 195, keep its disk on a storage the delete
didn't reach, and a new guest 195 seems to own it. qemu writes a guest's create
time into its config (`meta: ctime`), so a volume clont saw before its guest was
made says the vmid was likely reused (lxc keeps no create time, so no doubt there).
pve keeps a destroyed guest's rrd too, so the days before a qemu guest was made
are not billed to it, whatever its vmid's rrd holds.

**owners from tags and pools.** proxmox tags have no key, so clont splits each
on a known key and a `-_.+:=` separator: `owner-alice` is owner=alice,
`cost-center-42` is cost-center=42 (the longest key wins). a tag with no known
key (`web`) stays on the resource but is no showback dimension. the guest's pool
is `pool=<name>` and its tenant: routing takes the owner tag, then the pool, then
the cluster. the keys are `inventory.tag_keys`, default `[owner, team, env,
environment, cost-center, costcenter, app, project]`; set your own when your
tags say `squad-x`:

```yaml
    inventory:
      kind: proxmox
      tag_keys: [squad, env, cost-center]
finops:
  required_tags: [squad, pool]    # showback per squad and per pool, untagged named
```

**several clusters, or a datacenter manager.** every cluster can be its own
`onprem:` site, with its own token. a proxmox datacenter manager (1.2 or later)
does it with one: clont reads every pve remote it manages through it, still only
gets. on the pdm, in its access control: a user `clont@pdm`, an api token `ro` for
it, and the `ResourceAuditor` role on `/resource` (propagate) for the user and for
the token. pdm reads each cluster with the token its remote was added with, clont
needs nothing more of that one than `PVEAuditor`.

```yaml
onprem:
  lab:
    inventory:
      kind: proxmox
      via: pdm
      endpoint: pdm.lab.local          # port 8443
      username: clont@pdm!ro           # a token, pdm takes no password login here
      password_env: LAB_PDM_TOKEN
      ca_bundle: /path/to/pdm-ca.pem
      # remotes: [lab-pve]             # unset, every pve remote pdm has
    rate_card: {hardware_amortization: 1200, power_and_cooling: 150}
```

- each remote is a site of its own, `lab/<remote>`: vmid 100 is in every cluster.
  it has the same pool, id and prices as reading that cluster directly, and the
  site's `clusters.<name>` cards go by cluster name as before. a remote added to pdm
  later is read from the next start. a kubernetes cluster says `priced_by: lab/<remote>`.
- the rrd is pdm's own: usage, the past days and the traffic meter reach back to when
  the remote was added to pdm.
- pdm doesn't pass a node's report, a storage's volume list or the storage config
  through: a thin disk bills its size, ceph says no copies, a shared storage isn't
  matched with a peer's, and no leftover volume is judged (each storage says why).
  `unused-disk` and the rest work.
- a `backup:` block needs `remotes:` with the one cluster that pbs backs up: a pbs
  group names a vmid, not a cluster.

## both aws and your own iron

one release handles both. `aws:`, `onprem:` and `kubernetes:` are independent
blocks in the same file: one cycle collects all of them, every message carries
its alias, and you get one digest and one set of budgets over the lot. a ready
example: [values-hybrid.yaml](../charts/clont/examples/values-hybrid.yaml).

each cluster's `priced_by` picks who pays for its nodes — a site under `onprem:`
for the lab, an account under `aws:` for eks.

you only need a second release when one pod can't reach both sides (vcenter not
routable from a cloud cluster), or the two estates belong to different teams. same
chart, another namespace, one config each.

## when it looks wrong

| what you see | usually |
|---|---|
| `ModuleNotFoundError: pyvmomi` | installed plain `clont`; use `clont[vsphere]` |
| tls error on connect | self-signed vcenter — point `ca_bundle` at the ca, don't disable verification |
| no onprem data at all | the site has a `rate_card` but no `inventory:` block — it's priced and idle, which is normal while the vcenter account is still being granted |
| no idle / rightsize findings | `usage_window_days: 0`, or vcenter doesn't retain perf counters that far back |
| site total under your real bill | the card is missing a cluster — you pay for the whole pool whether it's full or not, so every cluster needs covering |
| cluster priced, nodes unmapped | node names don't match the vm names: set `match_by_name: true` or fix the naming |
| storage counted twice | pvs/pvcs missing from the rbac — a cluster's own volumes are what nets off the site's storage gap |
| `no Datastore.Browse` warning | expected under plain Read-Only — gc is off, snapshots still work. grant it as in step 2 for the file list |
| no `orphaned-vmdk` on a shared san | on purpose: a datastore mounted by a host clont can't see may carry another vcenter's disks, so all of it counts as live |
| a datastore skipped, "hidden from this login" | the account can't see every vm with disks there (vcenter: thin space over 1 GiB nobody visible claims). grant Read-Only at the root, propagated |
| `templates get no clone verdict` warning | the event log couldn't be read (or holds over 50k clone events) — `template-disk` still shows, just without "last cloned" / "never cloned" |
| a datastore skipped with `no layoutEx for <vm>` | that vm's host answered without its file layout (often disconnected), so any file there may be its. fix the host, the next run judges it |
| pod restarting right after start | a config error, fatal on purpose — the log names the key |
