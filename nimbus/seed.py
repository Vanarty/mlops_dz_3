import argparse

from nimbus.api.domain_app import copy_state
from nimbus.storage import db
from nimbus.storage.rag import rebuild


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--knowledge", default=None)
    parser.add_argument("--namespace", default="live")
    args = parser.parse_args()
    db.wait_database()
    db.init_schema()
    with db.connect() as conn:
        version = rebuild(conn, args.knowledge)
        copy_state(conn, args.namespace, replace=False)
        conn.commit()
    print(f"seed ok index={version} namespace={args.namespace}")


if __name__ == "__main__":
    main()
