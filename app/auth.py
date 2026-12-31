"""Key -> tenant, user and role. The caller never chooses the tenant."""

import hashlib

from fastapi import HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import db

bearer = HTTPBearer(auto_error=False)


def key_hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def require(*roles):
    def check(request: Request, credentials: HTTPAuthorizationCredentials | None = Security(bearer)):
        who = None
        if credentials:
            with db.connect() as conn:
                who = conn.execute("SELECT tenant_id, user_id, role FROM api_keys WHERE key_hash = %s",
                                   (key_hash(credentials.credentials),)).fetchone()
        if not who:
            raise HTTPException(401, "missing or wrong key")
        request.state.tenant = who["tenant_id"]
        if who["role"] not in roles:
            raise HTTPException(403, "this key's role cannot do that")
        return who

    return check
