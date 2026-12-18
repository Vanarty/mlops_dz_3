import os


def identities():
    return {
        os.environ.get("TOKEN_ALICE", "alice-token"): {"user_id": "alice", "tenant_id": "aurora", "role": "user"},
        os.environ.get("TOKEN_ANTON", "anton-token"): {"user_id": "anton", "tenant_id": "aurora", "role": "user"},
        os.environ.get("TOKEN_OLGA", "olga-token"): {"user_id": "olga", "tenant_id": "aurora", "role": "operator"},
        os.environ.get("TOKEN_BORIS", "boris-token"): {"user_id": "boris", "tenant_id": "borealis", "role": "user"},
    }


def user_from_token(token):
    if not token:
        return None
    return identities().get(token)


def hooks_enabled():
    return os.environ.get("ENABLE_TEST_HOOKS", "1") == "1"


def admin_token():
    return os.environ.get("ADMIN_TOKEN", "dev-admin")


def internal_token():
    return os.environ.get("DOMAIN_INTERNAL_TOKEN", "dev-internal")
