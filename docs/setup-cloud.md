# quick start: aws

follow this top to bottom and you end up with an agent that watches your aws
accounts and messages you when something breaks or costs too much. about 30
minutes, most of it waiting for aws.

**nothing here changes your infrastructure.** every call clont makes is a
`describe` / `get` / `list`.

## before you start

- an aws account, and permission to create an iam role in it (or someone who can
  do steps 1 and 2 for you)
- somewhere to run a small container later: a linux box with docker, or a
  kubernetes cluster. step 3 only needs python 3.12+ on your laptop.
- a slack / teams / discord / telegram webhook if you want pings, step 6

## words used below

| word | means |
|---|---|
| cur | cost and usage report — a csv of your daily spend that aws writes to s3 for you, for free. clont reads your spend from there. |
| role | the identity clont assumes in each account to look around. read-only. |
| trust policy | the part of the role that says *who* may assume it. forget it and clont sees 0 accounts. |
| irsa | on eks, a way to give a pod an iam role so you don't handle access keys. |
| alias | the short name you give an account in the config (`prod`, `dev`). it shows up in every message. one alias per account, not per environment. |

## the order, in short

do the aws part first, install second. clont can't see anything until the role
exists, and spend stays empty until aws writes the first report — which takes up
to a day, so start that clock early.

1. a bucket and a cost export in it — only if you want spend (step 1)
2. a read-only role in each account (step 2)
3. then `pip install`, docker or helm (step 3 and step 7)

## 1. make the bucket and the cost export

**aws only.** on-prem and kubernetes need no bucket and no export, see
[setup-onprem.md](setup-onprem.md).

skip this if you only want health and idle checks — clont runs fine without it,
just with no spend, budgets or forecast.

`my-billing-bucket`, `reports` and `clont-cur` below are examples, pick your
own. a general purpose bucket name is global across all of aws, so
`my-billing-bucket` is most likely taken — use something like
`<company>-billing-<account-id>`.

clont reads the export but never creates it — the role is read-only on purpose.
so this is a one-time click in the console.

in the payer (or single) account: billing → data exports → create → standard
data export (cur 2.0).

1. **export name** — e.g. `clont-cur`.
2. tick **include resource ids**, pick **csv + gzip** (not parquet), "overwrite
   existing report", daily.
3. **s3 bucket** — choose "create a bucket", e.g. `my-billing-bucket`. aws adds
   the bucket policy that lets it write there by itself. an existing bucket works
   too: let the console update its bucket policy when it asks, don't write it by
   hand.
4. **s3 path prefix** — e.g. `reports`.
5. create.

### or the same with the aws cli

run in the payer account, as a user or role that may create the bucket and the
export. not an admin? this is the least it needs — the `ce` and
`compute-optimizer` lines are only for the two optional commands below:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Sid": "Identity", "Effect": "Allow",
     "Action": "sts:GetCallerIdentity", "Resource": "*"},
    {"Sid": "CurBucket", "Effect": "Allow",
     "Action": ["s3:CreateBucket", "s3:ListBucket", "s3:GetBucketLocation",
                "s3:GetBucketPolicy", "s3:PutBucketPolicy"],
     "Resource": "arn:aws:s3:::my-billing-bucket"},
    {"Sid": "CurExport", "Effect": "Allow",
     "Action": ["bcm-data-exports:*", "cur:*"], "Resource": "*"},
    {"Sid": "Optional", "Effect": "Allow",
     "Action": ["ce:UpdateCostAllocationTagsStatus",
                "compute-optimizer:UpdateEnrollmentStatus",
                "iam:CreateServiceLinkedRole"], "Resource": "*"}
  ]
}
```

put your bucket name in `CurBucket`. this is for the one-off setup only — clont
itself never gets it, it runs with the read-only role from step 2.

`put-bucket-policy` **replaces** the
bucket's policy — on an existing bucket merge this statement into the one it has
(`aws s3api get-bucket-policy --bucket $BUCKET`) instead of overwriting it.

```sh
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
BUCKET=my-billing-bucket  PREFIX=reports  EXPORT=clont-cur  REGION=eu-west-1  # your own names

# the bucket, skip if it exists (us-east-1: drop --create-bucket-configuration)
aws s3api create-bucket --bucket $BUCKET --region $REGION \
  --create-bucket-configuration LocationConstraint=$REGION

# let aws billing write into it
cat > cur-bucket-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "AllowDataExportsWrite",
    "Effect": "Allow",
    "Principal": {"Service": ["billingreports.amazonaws.com", "bcm-data-exports.amazonaws.com"]},
    "Action": ["s3:PutObject", "s3:GetBucketPolicy"],
    "Resource": ["arn:aws:s3:::$BUCKET", "arn:aws:s3:::$BUCKET/*"],
    "Condition": {"StringLike": {
      "aws:SourceAccount": "$ACCOUNT",
      "aws:SourceArn": ["arn:aws:cur:us-east-1:$ACCOUNT:definition/*",
                        "arn:aws:bcm-data-exports:us-east-1:$ACCOUNT:export/*"]
    }}
  }]
}
EOF
aws s3api put-bucket-policy --bucket $BUCKET --policy file://cur-bucket-policy.json

# the export itself, the api lives in us-east-1 whatever the bucket region
cat > cur-export.json <<EOF
{
  "Name": "$EXPORT",
  "DataQuery": {
    "QueryStatement": "SELECT bill_payer_account_id, line_item_usage_account_id, line_item_usage_start_date, line_item_line_item_type, line_item_product_code, line_item_usage_type, line_item_usage_amount, line_item_resource_id, line_item_unblended_cost, line_item_currency_code, product, resource_tags, reservation_reservation_a_r_n, reservation_effective_cost, reservation_unused_amortized_upfront_fee_for_billing_period, reservation_unused_recurring_fee, savings_plan_savings_plan_effective_cost, savings_plan_total_commitment_to_date, savings_plan_used_commitment FROM COST_AND_USAGE_REPORT",
    "TableConfigurations": {"COST_AND_USAGE_REPORT": {
      "TIME_GRANULARITY": "DAILY",
      "INCLUDE_RESOURCES": "TRUE",
      "INCLUDE_SPLIT_COST_ALLOCATION_DATA": "FALSE",
      "INCLUDE_MANUAL_DISCOUNT_COMPATIBILITY": "FALSE"
    }}
  },
  "DestinationConfigurations": {"S3Destination": {
    "S3Bucket": "$BUCKET", "S3Prefix": "$PREFIX", "S3Region": "$REGION",
    "S3OutputConfigurations": {"OutputType": "CUSTOM", "Format": "TEXT_OR_CSV",
                               "Compression": "GZIP", "Overwrite": "OVERWRITE_REPORT"}
  }},
  "RefreshCadence": {"Frequency": "SYNCHRONOUS"}
}
EOF
aws bcm-data-exports create-export --region us-east-1 --export file://cur-export.json
aws bcm-data-exports list-exports --region us-east-1   # it is there
```

the select is the columns clont reads; a wider one works too, it only makes the
files bigger. for showback, activate your tag keys (the tag has to be on some
resource already, else billing doesn't know it):

```sh
aws ce update-cost-allocation-tags-status --region us-east-1 \
  --cost-allocation-tags-status TagKey=Owner,Status=Active TagKey=Environment,Status=Active
```

rightsizing advice needs compute optimizer, which is opt-in per account:

```sh
aws compute-optimizer update-enrollment-status --status Active --region us-east-1
```

write down three things, the role needs them in step 2: bucket, prefix, export
name. the files land under `s3://<bucket>/<prefix>/<export-name>/`.

two things to know:

- aws takes **up to 24 hours** to write the first report. health checks work
  immediately; spend, spikes, forecast and budgets stay empty until the file
  exists.
- the `<prefix>/` folder doesn't exist before that. s3 has no real folders, it
  shows up with the first file — an empty bucket just means nothing was
  delivered yet, nobody has to create it.
- for per-team showback you also have to activate your tag keys as **cost
  allocation tags** in the billing console. until you do, the cur has no column
  for them and every dollar reads as unattributed.

## 2. make a read-only role in each account

one role per aws account you want watched. in the console, iam → roles → create
role:

1. trusted entity — the identity clont will run as. on eks that's the irsa role
   of its service account; on a vm, the user whose access keys it uses. the exact
   json is in [iam.md](iam.md#trust-policy).
2. permissions — paste the policy from
   [iam.md](iam.md#the-permissions-policy). it is read-only. the one line to edit
   is the `Resource` in `ClontCUR`, built from step 1:
   `arn:aws:s3:::<bucket>/<prefix>/<export-name>/*`, and the bucket name in
   `ClontCURList`. no export? leave the example lines, they do no harm.
3. name it `clont-readonly` and copy the role arn
   (`arn:aws:iam::111111111111:role/clont-readonly`) — you need it in step 4.

have an aws organization? make the role once per member account with the **same
name**, point clont at the payer and let it find the rest:
[iam.md](iam.md#several-accounts-the-payer-fan-out).

clont finds the export by itself through `bcm-data-exports`, so nothing from
step 1 goes into the yaml.

## 3. install it on your laptop first

you will run it on a server later. installing locally first means you can check
your aws access before any deploy.

```sh
sudo apt install python3-venv      # debian and ubuntu, once
python3 -m venv ~/clont-venv
~/clont-venv/bin/pip install clont
~/clont-venv/bin/clont --version
```

the rest of this page writes `clont` — use `~/clont-venv/bin/clont`, or activate
the venv (`source ~/clont-venv/bin/activate`).

## 4. write clont.yaml

one file, and it is the whole configuration — there are no env vars that
override it. save this as `clont.yaml` and replace the marked values:

```yaml
interval_seconds: 300          # how often it looks around
aws:
  prod:                        # <- your alias, anything short
    role_arn: arn:aws:iam::111111111111:role/clont-readonly   # <- step 2
    regions: [us-east-1, eu-west-1]                           # <- yours
    # cur: found by itself (step 1); a cur: block here overrides it
channels:
  log:
    min_severity: info         # print everything to stdout for now
```

a second account is another key under `aws:` with its own alias and role arn.
one alias = one aws account. if prod, staging and dev share one account, keep
one alias for it — a second alias on the same account reads the same data again
and every message comes out twice. split environments by tags
(`finops.nonprod_tags`), see [configuration.md](configuration.md).
every key there is is listed in
[../clont.example.yaml](../clont.example.yaml).

## 5. check it works, before deploying anything

first make sure the file parses, no api calls:

```sh
clont config check -c ./clont.yaml
# OK: 1 AWS account(s) [prod]; channels: log; interval=300s; log_level=info
```

then one real cycle:

```sh
export AWS_PROFILE=...     # whatever gets you into aws from your laptop
CLONT_CONFIG=./clont.yaml clont run --once --summary -
```

one cycle, a summary to the screen, then it exits. you should see something like:

```
clont scan summary (2026-11-09T10:21:04+00:00, clont 0.7.5)
accounts:   prod
duration:   38.2s

collected:
  metrics=0 costs=412 recommendations=7 health=96

events:     5
  by severity: info=4, warn=1
  ...
estimated monthly savings:
  128.40 USD

findings, what each kind is worth a month:
  $55.00/mo   x1    unattached-ebs (ebs)
                - vol-0c3b22610ca71137d [eu-west-1]  $55.00/mo  Unattached gp2 (500 GiB) — delete
  ...
```

read it in this order:

1. **`accounts:`** — your alias is there. `none` means the config never loaded.
2. **is there an `errors:` block at the bottom?** that is the one that matters.
   it names each collector that failed and why — a missing grant shows up here,
   not as an empty report.
3. **`costs=`** — a number above 0 means the cur was found and read. `costs=0` on
   a fresh export is normal for the first day (see step 1).
4. `health=` and `recommendations=` — what it checked and what it wants to tell
   you.

no errors and your alias listed? access is good. if not, jump to [when it looks
wrong](#when-it-looks-wrong).

`--summary report.txt` instead of `-` writes the shareable report (dollar figure
first), `--summary out.json` the machine-readable one.

## 6. add notifications

the `log` channel just prints. add the channels you want — each has its own
severity floor, so slack can stay quiet while the log keeps everything:

```yaml
channels:
  slack:
    webhook_url: https://hooks.slack.com/services/XXX/YYY/ZZZ
    min_severity: warn
    repeat_hours: 24        # re-notify a still-broken thing once a day
  telegram:                 # optional, same idea
    bot_token: "123456:ABC-DEF"
    chat_id: "-1001234567890"
    min_severity: critical
```

a slack webhook comes from a slack app → incoming webhooks → add to a channel.
for telegram, talk to `@BotFather` for the token and add the bot to the chat.
microsoft teams: [where its url comes from](setup-onprem.md#8-notifications).

re-run step 5 after editing — a message should land in the channel.

**a config with a webhook in it is a secret.** on kubernetes put the whole yaml
in a Secret (step 7), not in `values.yaml`, and keep the local copy `chmod 600`.

## 7. run it for real

pick one.

**docker, on any linux box** — simplest:

```sh
docker run -d --name clont --restart unless-stopped \
  -v $PWD/clont.yaml:/etc/clont/clont.yaml:ro \
  -e AWS_ACCESS_KEY_ID=... -e AWS_SECRET_ACCESS_KEY=... \
  ghcr.io/clont-app/clont:0.7.5
docker logs -f clont
```

**kubernetes, with helm** — copy
[values-cloud.yaml](../charts/clont/examples/values-cloud.yaml), set the aliases,
role arns, cur and regions, install:

```sh
helm install clont oci://ghcr.io/clont-app/charts/clont -n clont --create-namespace \
  -f values-cloud.yaml
helm test clont -n clont        # checks the config the pod mounted, no api calls
kubectl -n clont logs deploy/clont -f
```

on eks, give the pod an identity instead of keys:

```yaml
serviceAccount:
  annotations:
    eks.amazonaws.com/role-arn: arn:aws:iam::111111111111:role/clont
rbac: {create: false}     # aws-only, nothing reads the cluster
```

off eks, `envFrom` a secret holding `AWS_ACCESS_KEY_ID` /
`AWS_SECRET_ACCESS_KEY`. every chart value is listed in
[../charts/clont/README.md](../charts/clont/README.md).

that's it — it now runs a cycle every `interval_seconds` and notifies you.

## 8. what to tune once it runs

no rush, the defaults work. in rough order of value:

- **`finops.budgets`** — monthly ceilings per account or per service. no budget,
  no budget alerts (you still get the month-end forecast).
- **`finops.spend_spike_pct`** (50) and **`spend_min_dollars`** (1) — how loud
  spike alerts are. the baseline is the median of past same weekdays (a plain
  average until there are two of them), so mondays aren't spikes.
- **`finops.required_tags` / `nonprod_tags`** — empty by default, which switches
  off tag hygiene and showback. fill them once your tags are real.
- **`monitoring.metrics.enabled`** and **`finops.allow_cloudwatch_metrics`** —
  **the two settings that cost money** (cloudwatch api calls).
  `monitoring.metrics.enabled` is off, which is why you see no cpu anomalies or
  disk-full warnings. `allow_cloudwatch_metrics` is **on in the example yaml**:
  without it idle rds / nat / elasticache / dynamodb and s3 cold data are never
  checked. it is one metric per resource per refresh, cents on a normal fleet —
  set it `false` if you want no billed call at all.

## when it looks wrong

| what you see | usually |
|---|---|
| `accounts: none` | the config wasn't loaded — check `CLONT_CONFIG` points at the file |
| 0 accounts scanned, or an assume-role error | the trust policy: the identity clont runs as isn't allowed to assume the role |
| `not authorized to perform sts:AssumeRoleWithWebIdentity` | the irsa role doesn't trust the cluster's oidc provider, or `sub` names the wrong namespace / service account — [iam.md](iam.md#irsa-the-pods-own-role) |
| `GetObject` fails with `not authorized to perform: s3:ListBucket` | the report file isn't where the `cur:` block points. add `ClontCURList` to see the real error |
| `no cur export found; create one or set aws.<alias>.cur` | no data export in that account — make one (step 1) |
| `no CUR manifest for <period> in s3://…` | the role can read the bucket, but the report isn't there: the export was never created, the first one hasn't landed (24h), or `prefix` / `report_name` don't match the export |
| every finding shows up twice | two aliases point at the same account (same id in the `authenticated … as` log line). keep one |
| `costs=0`, health fine | no export found (see the startup log for a missing grant), the first export hasn't landed yet (24h), or a `cur:` override doesn't match s3 |
| spend a day or two behind | normal — aws rewrites the report a few times a day |
| every cost line unattributed | the tag keys were never activated as cost allocation tags |
| no anomaly or disk-full events | `monitoring.metrics.enabled` is false, the default |
| pod restarting right after start | a config error, fatal on purpose — the log names the key |
