"""Make API keys. Keys and hashes go to private/keys.env, which Git ignores; nothing is printed."""

import hashlib
import pathlib
import secrets

USERS = [("magnolia-bay", "ops", "operator"), ("magnolia-bay", "care-manager", "care_manager"),
         ("magnolia-bay", "agent", "agent"), ("demo-tenant", "demo-care-manager", "care_manager"),
         ("demo-tenant", "demo-ops", "operator"),
         ("magnolia-bay", "reviewer-magnolia", "care_manager"), ("demo-tenant", "reviewer-demo", "care_manager")]

path = pathlib.Path(__file__).resolve().parent.parent / "private" / "keys.env"
if path.exists():
    raise SystemExit(f"{path} already exists; delete it first to make new keys")
keys = {user: secrets.token_urlsafe(32) for _, user, _ in USERS}
lines = [f"{user.upper().replace('-', '_')}_KEY={key}" for user, key in keys.items()]
hashes = ",".join(f"{hashlib.sha256(keys[u].encode()).hexdigest()}:{t}:{u}:{r}" for t, u, r in USERS)
path.parent.mkdir(exist_ok=True)
path.touch(mode=0o600)
path.write_text("\n".join([*lines, f"KEY_HASHES={hashes}"]) + "\n")
print(f"wrote {len(USERS)} keys to {path.name}")
