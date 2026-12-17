"""seed a moto account with the leftovers clont's aws checks look for"""

from __future__ import annotations

import boto3

ALIAS = "aws-demo"
ACCOUNT = "123456789012"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/clont-readonly"
REGIONS = ("us-east-1", "eu-west-1")


def seed(regions: tuple[str, ...] = REGIONS) -> None:
    """call inside an active moto mock, never against a real account"""
    for region in regions:
        ec2 = boto3.client("ec2", region_name=region)
        az = f"{region}a"
        # released by nobody
        for _ in range(2):
            ec2.allocate_address(Domain="vpc")
        # unattached volumes, the classic
        for size, kind in ((500, "gp2"), (200, "io1"), (1000, "st1")):
            args = {"AvailabilityZone": az, "Size": size, "VolumeType": kind}
            if kind == "io1":
                args["Iops"] = 3000
            ec2.create_volume(**args)
        # snapshots whose volume is long gone
        for size in (100, 250, 50):
            vol = ec2.create_volume(AvailabilityZone=az, Size=size, VolumeType="gp3")
            ec2.create_snapshot(VolumeId=vol["VolumeId"], Description="pre-migration backup")
            ec2.delete_volume(VolumeId=vol["VolumeId"])
    _empty_load_balancer(regions[0])


def _empty_load_balancer(region: str) -> None:
    """an alb with a target group and nothing registered in it"""
    ec2 = boto3.client("ec2", region_name=region)
    vpc = ec2.create_vpc(CidrBlock="10.40.0.0/16")["Vpc"]["VpcId"]
    subnets = [
        ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.40.{i}.0/24",
                          AvailabilityZone=f"{region}{az}")["Subnet"]["SubnetId"]
        for i, az in enumerate("ab")
    ]
    elb = boto3.client("elbv2", region_name=region)
    lb = elb.create_load_balancer(Name="old-campaign-alb", Subnets=subnets)
    arn = lb["LoadBalancers"][0]["LoadBalancerArn"]
    tg = elb.create_target_group(Name="old-campaign", Protocol="HTTP", Port=80, VpcId=vpc)
    elb.create_listener(
        LoadBalancerArn=arn,
        Protocol="HTTP",
        Port=80,
        DefaultActions=[{"Type": "forward",
                         "TargetGroupArn": tg["TargetGroups"][0]["TargetGroupArn"]}],
    )
