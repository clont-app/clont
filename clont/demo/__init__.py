"""`clont demo`: one scan of a fake vcenter, proxmox cluster and aws account, no creds, offline"""

from clont.demo.scan import has_aws, scan

MARK = "demo data - not your account"

__all__ = ["MARK", "has_aws", "scan"]
