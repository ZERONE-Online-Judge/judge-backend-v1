"""ZOJ inbox protocol v1. Canonical copy: core_services_v1/zoj_sso/inbox_protocol.py."""
import hashlib
import hmac
import json
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class InboxRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    account_id: str = Field(min_length=1, max_length=64)
    email: str = Field(default="", max_length=254)
    action: Literal["list", "read", "unread", "dismiss", "delete", "read-all", "stats"] = "list"
    notification_id: str = Field(default="", max_length=100)
    offset: int = Field(default=0, ge=0, le=2**31-1)
    limit: int = Field(default=20, ge=1, le=50)
    issued_at: int

    def signature(self, service, secret):
        payload = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":")).encode()
        return hmac.new(secret.get_secret_value().encode(),
                        b"zoj-inbox-v1\n" + service.encode() + b"\n" + payload, hashlib.sha256).hexdigest()

    def authenticated(self, service, secret, headers):
        proof = headers.get("x-zoj-inbox", "")
        return bool(secret and len(secret.get_secret_value()) >= 32
                    and proof.isascii() and abs(int(time.time()) - self.issued_at) <= 60
                    and hmac.compare_digest(self.signature(service, secret), proof))
