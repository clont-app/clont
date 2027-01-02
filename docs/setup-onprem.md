# quick start: vmware

follow this top to bottom and you end up with an agent that watches your own
vmware (and the kubernetes clusters on it), tells you what it costs and where the
waste is. no aws anywhere. about 30 minutes.

on proxmox? take [setup-proxmox.md](setup-proxmox.md) instead.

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
| rate card | what a site costs a month. you write it, clont divides it by capacity. |
| cluster card | the lines that are one vsphere cluster's own, in place of the site's. |
| weights | how the pool's cost splits over cpu / ram / storage. must add up to 1.0. |
| priced_by | on a kubernetes cluster: which site's iron its nodes are, so pods can be priced. |

## 1. install it on your laptop first

you will run it on a server later. installing locally first means you can check
the vcenter access before any deploy.

```sh
sudo apt install python3-venv      # debian and ubuntu, once
python3 -m venv ~/clont-venv && . ~/clont-venv/bin/activate
pip install 'clont[vsphere,k8s]'
clont --version
```

note the `[vsphere,k8s]` — a plain `pip install clont` does aws and proxmox only and
will fail with `ModuleNotFoundError: pyvmomi`. the docker image already has both.

below, `clont` is the one in the venv, a new shell needs `. ~/clont-venv/bin/activate`
again.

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

what your iron costs a month, in one currency. one card for the site is enough to
start with. it is the whole bill, for everything this vcenter holds:

| line | what to put in |
|---|---|
| `hardware_capex` + `lifetime_months` | purchase price of the servers, and how long you amortize them (48 is common). or a monthly `hardware_amortization` if your finance team already has that number. |
| `power_and_cooling` | monthly, all of it |
| `rack_and_network` | monthly — colo space, switches, uplinks |
| `licenses` | monthly — vmware, rhel, windows |
| `support`, `staff` | optional. staff is off by default, it's arguable. |

`weights` splits that total over cpu / ram / storage and must sum to 1.0.
`{cpu: 0.5, ram: 0.3, storage: 0.2}` is a reasonable start. every number clont
reports prints the weights that produced it, so a figure someone disputes can be
traced back.

**the site card is charged once.** two clusters don't pay it twice, they share it: a
core, a GiB of ram and a GiB of disk cost the same in both. a host outside every cluster
takes its part too. the weights printed for a cluster are those of its part: one with
little disk pays little for disk, so they can differ from the ones you wrote.

a datastore both mount is counted once too: each has what its own vms hold on it, and the
rest goes by cores.

**a 2016 box and a 2024 box don't cost the same per core**, and one card for both hides
the comparison you were after. so give a cluster its own lines where it differs. it pays
a line it names itself, and the site's line is then for the other clusters alone: leave
this one out of that number.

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

so the two clusters share the 3400 and the 1500, `prod-gen11` pays its 6000 of licenses,
`dev-gen9` the site's 2000, and each its own servers. 24,900 a month together.

three notes:

- a name under `clusters:` is the cluster's (or the host's) as vcenter shows it, upper and
  lower case too. one that fits nothing is logged, nobody pays its card.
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
clont scan summary (2026-11-09T10:21:04+00:00, clont 0.7.4)
accounts:   dc1
duration:   22.7s

collected:
  metrics=0 costs=168 recommendations=4 health=12
...
estimated monthly savings:
  940.00 USD

findings, what each kind is worth a month:
  $612.40/mo   x1    idle-vm (waste)
                 - reporting-01 [prod-gen11]  $612.40/mo  reporting-01 ran at 2.0% cpu and …
  $327.60/mo   x3    stopped-vm (waste)
                 - erp-legacy [prod-gen11]  $178.10/mo  erp-legacy is powered off, still …
  ...

each vm and container, a month:
  ...
  $24,900.00   all together
```

read it in this order:

1. **is there an `errors:` block at the bottom?** that's the first thing to look
   at. wrong endpoint, bad credentials and tls problems all name themselves here.
2. **`costs=`** above 0 means vcenter was read and the card applied.
3. **the startup log lines about node mapping** (if you did step 5), add `-v` to see
   them: `mapped 4/5 nodes` and the reason for the one that didn't.
4. **does `all together` look like your real spend?** if it's far off, that's the rate
   card, not the agent — go back to step 3.

`--summary report.txt` writes the shareable report instead (dollar figure first, then the
waste, then every vm with what it costs a month),
`--summary out.json` the machine-readable one.

## 7. run it for real

**docker, on any linux box:**

```sh
docker run -d --name clont --restart unless-stopped \
  -v $PWD/clont.yaml:/etc/clont/clont.yaml:ro \
  -e DC1_VSPHERE_PASSWORD='...' \
  ghcr.io/clont-app/clont:0.7.4
docker logs -f clont
```

**kubernetes, with helm** — start from
[values-onprem.yaml](../charts/clont/examples/values-onprem.yaml), change the site alias,
the rate card and the vcenter endpoint:

```sh
kubectl create ns clont
kubectl -n clont create secret generic clont-vsphere --from-literal=password='...'
helm install clont oci://ghcr.io/clont-app/charts/clont -n clont -f values-onprem.yaml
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

microsoft teams takes the same fields under `teams:`. its url comes from a workflow: `...` next
to the channel → workflows → `Send webhook alerts to a channel` → save, copy the url.

- the workflow has to take calls from anyone, clont can't sign in to microsoft. so the url is
  all it takes to post there
- an old `webhook.office.com` or `logic.azure.com` url is dead, make a new one
- teams answers ok before it posts. if clont logs no error and nothing shows up, look at the
  workflow's run history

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

it has its own page: [setup-proxmox.md](setup-proxmox.md). the rate card, kubernetes and
notifications work as described here.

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
| `holds more than clont needs: Datastore.FileManagement, …` | the login can change the site. clont never does, but give it a Read-Only user of its own |
| no onprem data at all | the site has a `rate_card` but no `inventory:` block — it's priced and idle, which is normal while the vcenter account is still being granted |
| no idle / rightsize findings | `usage_window_days: 0`, or vcenter doesn't retain perf counters that far back |
| site total under your real bill | the card misses a line, or a cluster is spelled differently under `clusters:` than in vcenter. the log names it |
| site total over your real bill | a line is on the site card and a cluster's too: what a cluster pays itself doesn't belong in the site's |
| cluster priced, nodes unmapped | node names don't match the vm names: set `match_by_name: true` or fix the naming |
| storage counted twice | pvs/pvcs missing from the rbac — a cluster's own volumes are what nets off the site's storage gap |
| `no Datastore.Browse` warning | expected under plain Read-Only — gc is off, snapshots still work. grant it as in step 2 for the file list |
| no `orphaned-vmdk` on a shared san | on purpose: a datastore mounted by a host clont can't see may carry another vcenter's disks, so all of it counts as live |
| a datastore skipped, "hidden from this login" | the account can't see every vm with disks there (vcenter: thin space over 1 GiB nobody visible claims). grant Read-Only at the root, propagated |
| `templates get no clone verdict` warning | the event log couldn't be read (or holds over 50k clone events) — `template-disk` still shows, just without "last cloned" / "never cloned" |
| a datastore skipped with `no layoutEx for <vm>` | that vm's host answered without its file layout (often disconnected), so any file there may be its. fix the host, the next run judges it |
| pod restarting right after start | a config error, fatal on purpose — the log names the key |
