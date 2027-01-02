# clont

[![ci](https://github.com/clont-app/clont/actions/workflows/ci.yml/badge.svg)](https://github.com/clont-app/clont/actions/workflows/ci.yml)
[![pypi](https://img.shields.io/pypi/v/clont)](https://pypi.org/project/clont/)

**what do your vmware, proxmox and aws cost, and what can you switch off?**

![clont demo: a fake vcenter, proxmox cluster and aws account, waste in dollars](docs/img/demo.gif)

find idle and wasted vmware, proxmox, aws and kubernetes resources. open source,
**read-only**, runs on your own box.

point clont at vcenter or a proxmox ve cluster and it lists what each vm and container
costs a month, and what you pay for and don't use: hosts powered on with no vms, hosts switched off but still in the cluster, idle and
oversized vms, powered-off vms still holding disk, disks nobody points at and old
snapshots — each with a monthly dollar figure from your own rate card. the zombie disk
hunt you do in rvtools or a shell today, every day, with a ping on slack / teams /
discord / telegram.

aws and kubernetes get the same treatment: unattached volumes, idle nat gateways
and load balancers, forgotten snapshots. every call clont makes is a `describe` /
`get` / `list` — it never changes anything.

try it with no vcenter, no proxmox and no cloud, python 3.12+:

```sh
python3 -m venv ~/clont-venv && . ~/clont-venv/bin/activate
pip install 'clont[demo]' && clont demo
```

or `docker run --rm ghcr.io/clont-app/clont demo`, the same without the aws account.

one scan of a sample vcenter, proxmox cluster and aws account (`clont demo`, the top of the
report, shortened):

```
  you're wasting
    $8,761.12 / month
    $105,133.38 / year

  $3,546.67/mo   x1    zombie-host (waste)
                   - esx-03 [prod]  esx-03 is powered on with no vm running on it — 32 cores / 512 GiB in prod

  $1,626.67/mo   x1    powered-off-host (waste)
                   - esx-dev-02 [dev]  esx-dev-02 is switched off but still in the cluster — still in the capex and still licensed

  $1,043.75/mo   x2    idle-vm (waste)
                   - reporting-01 [prod]  ran at 2.0% cpu and 9.0% ram (p95 over 168 samples)
                   - reporting-01 [pve-demo]  ran at 1.5% cpu and 7.3% ram (p95 over 671 samples)

    $979.57/mo   x7    rightsize-vm (waste)
                   - build-01 [pve-demo]  peaked at 2 vcpu and 16 GiB on 16 vcpu / 64 GiB

    $172.90/mo   x2    orphaned-vmdk (waste)
                   - [san-01] old-app-03/old-app-03.vmdk [prod]  no vm lists it, ~400 GiB, last written 140 days ago

  ... 15 more kinds, aws ones included, then every vm and container with its month:

    $843.97   vm 110   db-01           [pve-demo]  16 vcpu, 128 GiB ram, 900 GiB disk
    $803.54            reporting-01    [prod]  8 vcpu, 64 GiB ram, 250 GiB disk
     $27.65   ct 200   ct-dns          [pve-demo]  1 vcpu, 1 GiB ram, 4 GiB disk
```

the numbers are demo data, the format is the real one.

for the bigger picture (free local tier vs paid hosted one, how the pieces fit)
see [docs/architecture.md](docs/architecture.md).

## how clont compares

- **your own iron first, vmware and proxmox, with aws and kubernetes beside it.**
  rvtools shows the inventory, clont puts a price on the waste in it. kubecost mostly
  watches kubernetes, komiser mostly lists cloud resources.
- **read-only, on your own box.** vantage and cloudzero are hosted, your billing
  data goes to them.
- **runs on a schedule and pings you** on slack / teams / discord / telegram. cloud
  custodian is a policy engine, you write the rules yourself.
- **open source, `pip install clont`**, one scan in a minute.

where the others are stronger: kubecost goes deeper on per-namespace kubernetes
cost, vantage and cloudzero have richer dashboards and billing views, and cloud
custodian can fix things — clont only tells you.

## try it

everything goes into a venv, debian and ubuntu refuse a plain `pip install`. python 3.12+,
no 3.12 (debian 12 has 3.11) means [docker](#docker):

```sh
sudo apt install python3-venv      # debian and ubuntu, once
python3 -m venv ~/clont-venv && . ~/clont-venv/bin/activate
```

no cloud, no vcenter — a full report on fake vsphere, proxmox and aws data:

```sh
pip install 'clont[demo]' && clont demo
```

your own vcenter, no yaml (read-only user, default rate card until you write yours):

```sh
pip install 'clont[vsphere]'
CLONT_VSPHERE_HOST=vc.example.com CLONT_VSPHERE_USER=clont-ro@vsphere.local \
CLONT_VSPHERE_PASSWORD=... clont run --once --summary -
```

self-signed cert: add `CLONT_VSPHERE_INSECURE=1`, or `CLONT_VSPHERE_CA_BUNDLE=ca.pem`.

your own proxmox ve cluster, same way — a `PVEAuditor` token
([how](docs/setup-proxmox.md#1-a-read-only-token)), nothing extra to install:

```sh
pip install clont
CLONT_PVE_HOST=pve-1.example.com CLONT_PVE_USER='clont@pve!ro' \
CLONT_PVE_PASSWORD=... clont run --once --summary -
```

pve's own ca: `CLONT_PVE_CA_BUNDLE=pve-root-ca.pem` (from `/etc/pve/` on a node), or
`CLONT_PVE_INSECURE=1`. a port other than 8006: `CLONT_PVE_HOST=host:port`.

a scan prints the report and what went wrong, `-v` adds clont's own log.

your own aws account, no role and no yaml — whatever creds your shell already has
(profile, sso, env keys, instance role):

```sh
pip install clont
clont run --once --summary -
```

checks your creds can't read are listed in the summary, not failed. one region:
`CLONT_AWS_REGIONS=eu-west-1`. off: `CLONT_AWS_CURRENT_CREDS=0`. a role is still the way
to run it for real, see below.

## install

### before you install: own iron (vmware, proxmox)

no bucket, no aws role. instead:

1. **a read-only account.** vcenter: a user with the built-in **Read-Only** role at the
   root, "propagate to children" ticked. proxmox: an api token with the built-in
   **PVEAuditor** role on `/`.
2. **a rate card** — what your iron costs a month (servers, power, rack,
   licenses). there is no invoice on-prem, so this is the one thing you write
   yourself; estimates are fine.
3. **network** — the box or pod running clont must reach vcenter on 443, or a proxmox
   node on 8006.
4. optional, vcenter only: `Datastore.Browse` on top of Read-Only turns on datastore gc
   (orphaned disks, unregistered vms). without it clont warns once per run
   and the gap stays one `unaccounted-storage` number.
5. optional, kubernetes on that iron: a kubeconfig or in-cluster access with
   [get/list on six resources](docs/iam.md#kubernetes-get--list-nothing-else)
   (the helm chart creates that rbac for you).

vmware and kubernetes need extras, `pip install 'clont[vsphere,k8s]'`. plain `clont` does
aws and proxmox. step by step: [vmware](docs/setup-onprem.md),
[proxmox](docs/setup-proxmox.md).

### before you install: aws

![clont scanning a sample aws account](docs/img/demo-aws.gif)

clont sees nothing until aws lets it in, so do these two in the aws console
before `pip install` or `helm`:

1. **a bucket and a cost export** (aws only) — billing → data exports → cur 2.0, csv + gzip,
   "create a bucket" right there. only needed for spend; aws takes up to 24h to
   write the first report, so do it first.
2. **a read-only role** `clont-readonly` in each account, with
   [the policy](docs/iam.md#the-permissions-policy) (put your bucket into
   `ClontCUR`) and [a trust policy](docs/iam.md#trust-policy) for the identity
   clont runs as.

step by step: [docs/setup-cloud.md](docs/setup-cloud.md).

three ways to install, simplest first. all of them read one file, `clont.yaml` —
the minimal one is in [docs/setup-cloud.md](docs/setup-cloud.md#4-write-clontyaml).

### pip

python 3.12+, `sudo apt install python3-venv` first on debian and ubuntu:

```sh
python3 -m venv ~/clont-venv
~/clont-venv/bin/pip install clont                  # aws and proxmox
~/clont-venv/bin/pip install 'clont[vsphere,k8s]'   # + vmware and kubernetes
```

one scan, a summary to the screen, then it exits:

```sh
CLONT_CONFIG=./clont.yaml ~/clont-venv/bin/clont run --once --summary -
```

drop `--once --summary -` and it keeps running, a cycle every
`interval_seconds`.

### docker

for any linux box. the image reads `/etc/clont/clont.yaml`:

```sh
docker run -d --name clont --restart unless-stopped \
  -v $PWD/clont.yaml:/etc/clont/clont.yaml:ro \
  -e AWS_ACCESS_KEY_ID=... -e AWS_SECRET_ACCESS_KEY=... \
  ghcr.io/clont-app/clont:0.7.4
docker logs -f clont
```

a look at fake data first: `docker run --rm ghcr.io/clont-app/clont demo`.

### kubernetes (helm)

start from the [example values](charts/clont/examples) that fit: cloud, onprem, proxmox
or hybrid.

```sh
helm install clont oci://ghcr.io/clont-app/charts/clont -n clont --create-namespace \
  -f my-values.yaml
helm test clont -n clont       # checks the mounted config, no api calls
```

on eks give the pod an irsa role instead of keys. all chart values are in
[charts/clont/README.md](charts/clont/README.md).

## what it finds

- **health** — ec2, rds, eks, ecs, load balancers, expiring certs and more, plus
  anomaly alerts against a seasonal baseline instead of fixed thresholds.
- **spend** — a daily digest and spike alerts, read from the cost and usage
  report your account already writes. free, no cost explorer.
- **budgets and forecast** — a month-end projection that warns before you go
  over, not after.
- **savings** — rightsizing, idle resources, unattached ebs, gp2 → gp3,
  commitments to buy or about to lapse, graviton, s3 waste, data transfer, tag
  hygiene and showback, nat gateways paying for traffic a free endpoint would
  carry. each with a monthly dollar figure.
- **orphans with a reason** — amis nothing launches, the snapshots only they
  hold, and what a deleted eks cluster left behind. each finding says why it's
  an orphan: no instance, no launch template, no launch configuration uses it.
- **ai agent spend** — what each ai agent costs all in (bedrock, sagemaker,
  opensearch, kendra and the plumbing around them), split into tokens, cache and
  the floor you pay even when nobody calls it. flags idle agents and uncached
  input. read off the cur, tagged by an agent tag you name.
- **public ipv4** — every address counted ($3.65/month each since 2024), the
  unattached and secondary ones flagged.
- **own iron** — vmware and proxmox priced off a rate card you write: idle and stopped
  vms, zombie hosts, old snapshots, storage nobody claims — on vmware down to the
  orphaned disk or unregistered vm when the role can browse datastores.
- **proxmox ve** — containers too, disks no guest points at, what backups cost per guest,
  subscriptions about to lapse, thin pools that promise more than they have, and a
  month of history on the first run.
- **kubernetes** — namespace showback on priced nodes, workload rightsizing,
  oversized node pools, unmounted pvcs.

how each one works: [docs/findings.md](docs/findings.md).

## platform

- **many accounts** — as many as you like, keyed by an alias you choose. one
  alias per aws account, not per environment: if all environments live in one
  account, keep one alias, or every event comes twice. one
  account failing gets skipped, not fatal. on an org, point clont at the payer
  and set `members.role_name`: it lists the linked accounts itself and splits the
  payer's spend per account, so each one gets its own digest, spike and budget.
- **sites and clusters are aliases too** — `onprem.<site>` and
  `kubernetes.<cluster>` are keyed the same way as accounts, and the alias flows
  into every event key, so nothing collides.
- **read-only by construction** — every call is a `Describe*` / `Get*` (on
  vmware the built-in Read-Only role, plus `Datastore.Browse` if you want
  datastore gc, on proxmox `PVEAuditor`, on k8s `get`/`list`). see
  [docs/iam.md](docs/iam.md), which also lists the two billed calls and what
  each costs: `cloudwatch:GetMetricData` (in the policy, on in the example
  config, cents a month) and `ce:GetCostAndUsage` (left out on purpose). with the
  code defaults clont makes **no billed api call at all**.
- **credentials refresh themselves** — the agent survives expiry without a restart.
- **channels** — log (always on) plus slack, microsoft teams, discord and telegram,
  each with its own severity floor and repeat throttle. set `channels.state_file` and a
  restart doesn't re-alert everything still open. when a warn/critical alert
  clears, clont sends a "resolved" line that names it, its severity, when it
  fired and how long it lasted. `channels.routing` sends an alert to the team
  that owns it (by owner tag, vm folder, account, cloud or kind) instead of
  everyone, see [docs/configuration.md](docs/configuration.md).
- **heartbeat** — a "clont alive" line every 8h with cycles run and collectors
  failing, plus an optional `heartbeat.ping_url` hit after every good cycle, so a
  dead clont shows up as missing pings on a healthchecks.io style service.
- **api uplink** (optional, paid) — add an `api:` block and each cycle ships its
  batch to your clont server and dispatches whatever events come back. two-way on
  purpose: your channel tokens never leave the agent. leave the block out and
  everything stays local. see [docs/api.md](docs/api.md).

## one-shot scan

channels only tell you what's wrong. once the read-only role is in place, the
fastest way to see what clont found is a single cycle with a summary:

```
clont run --summary -                  # one cycle, print it, exit
clont run --summary scan.txt           # a report you can send someone
clont run --summary scan.md            # the same as markdown, for a pr comment
clont run --summary scan.json          # for scripts
clont run --summary out --format json  # extension picks the format; this wins
```

| format | from | for |
|---|---|---|
| `text` | `-`, any other extension | you, right after the run — counts, the biggest findings, what each vm costs |
| `report` | `.txt` | the person you're sending it to |
| `markdown` | `.md`, `.markdown` | a pr comment or wiki page |
| `json` | `.json` | scripts, dashboards |

the summary lists accounts scanned, how much was collected, events by severity
and domain, the non-`ok` health checks, estimated monthly savings per currency and
the findings behind them, top services by spend, and any collector that failed — so
"nothing found" can be told apart from "the role couldn't read anything".

`--summary` runs exactly one real cycle, so events still reach your channels. add
`--fail-on-critical` to exit `2` on a critical, which makes it usable as a ci gate.

### the shareable report

`.txt` gives you something meant for a person who wasn't there. big number first,
evidence under it — the sample at the top of this file is exactly this output.

findings are grouped by kind and sorted by money, biggest first. then top spend,
health, and any collector errors.

two things it won't do: add up different currencies, or claim an all-clear it
can't back. if collectors failed it says the number is a floor and lists what
broke; if nothing was configured it says that instead.

## docs

- [setup-cloud.md](docs/setup-cloud.md) — aws, step by step
- [setup-onprem.md](docs/setup-onprem.md) — vmware and kubernetes, step by step
- [setup-proxmox.md](docs/setup-proxmox.md) — proxmox ve, step by step
- [iam.md](docs/iam.md) — the read-only role
- [configuration.md](docs/configuration.md) — every `clont.yaml` key
- [findings.md](docs/findings.md) — what it watches and how
- [events.md](docs/events.md) — severities, keys, when a channel fires
- [pricing.md](docs/pricing.md) — where the dollar figures come from
- [architecture.md](docs/architecture.md) — free local tier vs hosted one
- [api.md](docs/api.md) — the optional api uplink

## status

- development status: active
- license: apache-2.0
