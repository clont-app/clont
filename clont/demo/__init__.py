"""`clont demo`: one scan of a fake aws account and a fake vcenter, no creds, offline"""

from clont.demo.scan import INSTALL_HINT, DemoUnavailable, scan

MARK = "demo data - not your account"

__all__ = ["INSTALL_HINT", "MARK", "DemoUnavailable", "scan"]
