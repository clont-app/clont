"""aws owner tags for routing: the tagging api index, arn parsing, runner enrichment"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from clont.agent.bootstrap import _owners
from clont.agent.runner import Agent
from clont.channels.routing import Route, Router
from clont.core.config import ChannelsConfig
from clont.core.models import Cloud, CloudResource
from clont.events.models import Event, EventSeverity
from clont.providers.aws.owners import OwnerIndex, OwnerLookup, arn_id, build_index

ACCT = "123456789012"


def _arn(service, resource, region="eu-west-1"):
    return f"arn:aws:{service}:{region}:{ACCT}:{resource}"


def _item(arn, **tags):
    return {"ResourceARN": arn, "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}


def _denied(op):
    return ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, op)


class _Tagging:
    """get_resources over a fixed list, two items a page, filtered by tag key like aws"""

    def __init__(self, items, page=2):
        self.items = items
        self.page = page
        self.calls = []

    def get_resources(self, TagFilters, ResourcesPerPage=100, PaginationToken=""):
        self.calls.append((TagFilters[0]["Key"], PaginationToken))
        key = TagFilters[0]["Key"]
        hits = [i for i in self.items if any(t["Key"] == key for t in i["Tags"])]
        start = int(PaginationToken or 0)
        out = {"ResourceTagMappingList": hits[start : start + self.page]}
        if start + self.page < len(hits):
            out["PaginationToken"] = str(start + self.page)
        else:
            out["PaginationToken"] = ""
        return out


class _Raises:
    def get_resources(self, **_):
        raise _denied("GetResources")


class _Provider:
    cloud = Cloud.AWS

    def __init__(self, tagging, alias="prod", regions=("eu-west-1",)):
        self.alias = alias
        self.tagging = tagging
        self._regions = list(regions)
        self.region_calls = 0

    def client(self, service, region=None):
        assert service == "resourcegroupstaggingapi"
        return self.tagging

    def regions(self):
        self.region_calls += 1
        return self._regions


# arn tails


@pytest.mark.parametrize(
    "arn, want",
    [
        (_arn("ec2", "instance/i-0abc"), ("ec2", "i-0abc")),
        (_arn("ec2", "volume/vol-1"), ("ec2", "vol-1")),
        (_arn("ec2", "snapshot/snap-1"), ("ec2", "snap-1")),
        (_arn("ec2", "image/ami-1"), ("ec2", "ami-1")),
        (_arn("ec2", "natgateway/nat-1"), ("ec2", "nat-1")),
        (_arn("ec2", "elastic-ip/eipalloc-1"), ("ec2", "eipalloc-1")),
        (_arn("ec2", "network-interface/eni-1"), ("ec2", "eni-1")),
        ("arn:aws:s3:::my-bucket", ("s3", "my-bucket")),
        (_arn("rds", "db:orders-db"), ("rds", "orders-db")),
        (_arn("rds", "cluster:orders"), ("rds", "orders")),
        (_arn("elasticache", "cluster:cache-001"), ("elasticache", "cache-001")),
        (_arn("elasticache", "replicationgroup:cache"), ("elasticache", "cache")),
        (_arn("dynamodb", "table/orders"), ("dynamodb", "orders")),
        (_arn("elasticloadbalancing", "loadbalancer/app/web/50dc6c495c0c9188"),
         ("elasticloadbalancing", "web")),
        (_arn("elasticloadbalancing", "loadbalancer/net/edge/50dc6c495c0c9188"),
         ("elasticloadbalancing", "edge")),
        (_arn("elasticloadbalancing", "loadbalancer/classic-lb"),
         ("elasticloadbalancing", "classic-lb")),
        (_arn("elasticloadbalancing", "targetgroup/web-tg/73e2d6bc24d8a067"),
         ("elasticloadbalancing", "web-tg")),
        (_arn("lambda", "function:resize"), ("lambda", "resize")),
        (_arn("lambda", "function:resize:prod"), ("lambda", "resize")),
        (_arn("eks", "cluster/main"), ("eks", "main")),
        (_arn("ecs", "service/main/api"), ("ecs", "api")),
        (_arn("redshift", "cluster:dw"), ("redshift", "dw")),
    ],
)
def test_arn_tail(arn, want):
    service, _, rid = arn_id(arn)
    assert (service, rid) == want


def test_not_an_arn():
    assert arn_id("i-0abc") is None
    assert arn_id("arn:aws:s3:::") is None


# index


def _res(service, rid, region="eu-west-1", alias="prod", tags=()):
    return CloudResource(Cloud.AWS, service, rid, region=region, alias=alias, tags=tuple(tags))


def test_index_matches_what_collectors_emit():
    index = OwnerIndex()
    team = (("team", "payments"),)
    for arn in (
        _arn("ec2", "instance/i-1"),
        _arn("ec2", "volume/vol-1"),
        _arn("elasticloadbalancing", "loadbalancer/app/web/abc"),
        "arn:aws:s3:::bucket-1",
        _arn("rds", "db:orders"),
        _arn("lambda", "function:resize"),
        _arn("acm", "certificate/1234"),
    ):
        index.add(arn, team)
    assert index.tags_for(_res("ec2", "i-1")) == team
    assert index.tags_for(_res("ebs", "vol-1")) == team
    assert index.tags_for(_res("elb", "web")) == team
    assert index.tags_for(_res("elbv2", "web")) == team
    # buckets carry no region in their arn
    assert index.tags_for(_res("s3", "bucket-1", region="us-east-1")) == team
    assert index.tags_for(_res("rds", "orders")) == team
    assert index.tags_for(_res("lambda", "resize")) == team
    # acm keys on the full arn
    assert index.tags_for(_res("acm", _arn("acm", "certificate/1234"))) == team
    assert index.tags_for(_res("ec2", "i-2")) == ()


def test_same_name_in_two_services_stays_apart():
    index = OwnerIndex()
    index.add(_arn("rds", "db:api"), (("team", "data"),))
    index.add(_arn("lambda", "function:api"), (("team", "web"),))
    assert index.tags_for(_res("rds", "api")) == (("team", "data"),)
    assert index.tags_for(_res("lambda", "api")) == (("team", "web"),)
    # an unknown service only gets a name nobody else shares
    assert index.tags_for(_res("mystery", "api")) == ()


def test_same_name_in_two_regions_picks_the_resource_region():
    index = OwnerIndex()
    index.add(_arn("lambda", "function:job", "eu-west-1"), (("team", "eu"),))
    index.add(_arn("lambda", "function:job", "us-east-1"), (("team", "us"),))
    assert index.tags_for(_res("lambda", "job", region="us-east-1")) == (("team", "us"),)
    assert index.tags_for(_res("lambda", "job", region="eu-west-1")) == (("team", "eu"),)


def test_untagged_twin_in_another_region_gets_no_owner():
    index = OwnerIndex()
    index.add(_arn("lambda", "function:etl", "eu-west-1"), (("team", "payments"),))
    index.add(_arn("ecs", "cluster/etl", "eu-west-1"), (("team", "payments"),))
    assert index.tags_for(_res("lambda", "etl", region="us-east-1")) == ()
    assert index.tags_for(_res("ecs", "etl", region="us-east-1")) == ()


def test_s3_bucket_matches_whatever_region_the_collector_says():
    index = OwnerIndex()
    index.add("arn:aws:s3:::logs", (("team", "ops"),))
    assert index.tags_for(_res("s3", "logs", region="us-east-1")) == (("team", "ops"),)


def test_build_index_pages_and_keeps_only_owner_keys():
    tagging = _Tagging(
        [
            _item(_arn("ec2", "instance/i-1"), team="payments", env="prod"),
            _item(_arn("ec2", "instance/i-2"), Team="search"),
            _item(_arn("ec2", "instance/i-3"), owner="bob"),
            _item(_arn("ec2", "volume/vol-1"), team="payments", owner="alice"),
            _item(_arn("ec2", "instance/i-4"), env="dev"),
            _item(_arn("ec2", "instance/i-5"), team="search"),
        ]
    )
    index = build_index(_Provider(tagging), ["team", "owner"], warn=pytest.fail)
    assert index.tags_for(_res("ec2", "i-1")) == (("team", "payments"),)
    # key case on aws differs from the config, still found
    assert index.tags_for(_res("ec2", "i-2")) == (("Team", "search"),)
    assert index.tags_for(_res("ec2", "i-3")) == (("owner", "bob"),)
    assert index.tags_for(_res("ebs", "vol-1")) == (("owner", "alice"), ("team", "payments"))
    assert index.tags_for(_res("ec2", "i-4")) == ()
    assert index.tags_for(_res("ec2", "i-5")) == (("team", "search"),)
    # three `team` hits at two a page: the second page was asked for
    assert ("team", "2") in tagging.calls
    # one query per key spelling, never two keys in one filter
    assert {k for k, _ in tagging.calls} == {"team", "Team", "TEAM", "owner", "Owner", "OWNER"}


# lookup + runner


class _Channel:
    def __init__(self, name):
        self.name = name
        self.sent = []

    def send(self, event):
        self.sent.append(event)
        return True


def _event(resource, key="finops:rec:prod:aws:ec2:idle:i-1"):
    return Event(key=key, severity=EventSeverity.WARN, domain="finops", cloud=Cloud.AWS,
                 title="t", message="m", resource=resource)


def _router():
    shared, payments = _Channel("shared"), _Channel("payments")
    router = Router([shared], routes=[Route({"owner": "payments"}, (payments,))],
                    owner_tags=["team", "owner"])
    return router, shared, payments


def test_runner_tags_events_before_dispatch():
    tagging = _Tagging([_item(_arn("ec2", "instance/i-1"), team="payments")])
    lookup = OwnerLookup([_Provider(tagging)], ["team", "owner"])
    router, shared, payments = _router()
    agent = Agent([], router, owners=lookup,
                  notices=[_event(_res("ec2", "i-1")), _event(_res("ec2", "i-9"), key="k2")])
    agent.run_once()
    assert [e.key for e in payments.sent] == ["finops:rec:prod:aws:ec2:idle:i-1"]
    assert payments.sent[0].resource.tags == (("team", "payments"),)
    assert [e.key for e in shared.sent] == ["k2"]


def test_lookup_is_cached_until_the_ttl():
    now = [0.0]
    provider = _Provider(_Tagging([_item(_arn("ec2", "instance/i-1"), team="payments")]))
    lookup = OwnerLookup([provider], ["team"], ttl_seconds=3600, clock=lambda: now[0])
    lookup.enrich([_event(_res("ec2", "i-1"))])
    lookup.enrich([_event(_res("ec2", "i-1"))])
    assert provider.region_calls == 1
    now[0] = 3601
    lookup.enrich([_event(_res("ec2", "i-1"))])
    assert provider.region_calls == 2


def test_lookup_leaves_tagged_foreign_and_onprem_alone():
    provider = _Provider(_Tagging([_item(_arn("ec2", "instance/i-1"), team="payments")]))
    lookup = OwnerLookup([provider], ["team"])
    own = _res("ec2", "i-1", tags=[("team", "x")])
    other = _res("ec2", "i-1", alias="stage")
    onprem = CloudResource(Cloud.ONPREM, "waste", "vm-1", alias="prod")
    events = [_event(own), _event(other), _event(onprem), _event(None)]
    assert lookup.enrich(events) == events
    assert provider.region_calls == 0


def test_denied_tagging_api_costs_only_routing(caplog):
    lookup = OwnerLookup([_Provider(_Raises(), regions=("eu-west-1", "us-east-1"))], ["team"])
    router, shared, payments = _router()
    agent = Agent([], router, owners=lookup, notices=[_event(_res("ec2", "i-1"))])
    with caplog.at_level("DEBUG", logger="clont.providers.aws.owners"):
        agent.run_once()
    assert [e.key for e in shared.sent] == ["finops:rec:prod:aws:ec2:idle:i-1"]
    assert payments.sent == []
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "tag:GetResources" in warnings[0].getMessage()


def test_failed_region_list_costs_only_routing():
    class _NoRegions(_Provider):
        def regions(self):
            raise _denied("DescribeRegions")

    lookup = OwnerLookup([_NoRegions(_Tagging([]))], ["team"])
    events = [_event(_res("ec2", "i-1"))]
    assert lookup.enrich(events) == events


def test_runner_survives_a_lookup_that_raises():
    class _Broken:
        def enrich(self, events):
            raise RuntimeError("boom")

    channel = _Channel("shared")
    agent = Agent([], [channel], owners=_Broken(), notices=[_event(_res("ec2", "i-1"))])
    assert agent.run_once() == 1


# bootstrap


def _config(routes):
    channels = ChannelsConfig.model_validate(
        {
            "destinations": {"payments": {"slack": {"webhook_url": "https://p"}}},
            "routing": {"routes": routes},
        }
    )
    return SimpleNamespace(channels=channels)


def test_no_owner_route_means_no_lookup_and_no_api_call():
    provider = _Provider(_Tagging([]))
    config = _config([{"match": {"account": "prod"}, "to": ["payments"]}])
    assert _owners(config, [provider]) is None
    assert _owners(_config([]), [provider]) is None
    assert provider.region_calls == 0 and provider.tagging.calls == []


def test_owner_route_builds_a_lookup_for_aws_only():
    config = _config([{"match": {"owner": "payments"}, "to": ["payments"]}])
    assert isinstance(_owners(config, [_Provider(_Tagging([]))]), OwnerLookup)
    onprem = SimpleNamespace(cloud=Cloud.ONPREM, alias="dc1")
    assert _owners(config, [onprem]) is None
