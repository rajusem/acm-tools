"""Fake oc for ClusterPool tests. All resources and template values are synthetic."""

import json
import os
import sys
from pathlib import Path

POOL = "clusterpools.hive.openshift.io"
IMAGE_SET = "clusterimagesets.hive.openshift.io"
SOURCE_SECRET = "source-template"
TARGET_SECRET = "target-install-config"
TEMPLATE_DATA = "SYNTHETIC_INSTALL_TEMPLATE"
TEST_DIR = Path(os.environ["CLUSTERPOOL_TEST_DIR"])
SCENARIO = os.environ["CLUSTERPOOL_TEST_SCENARIO"]


def record(operation, name):
    with (TEST_DIR / "operations").open("a") as operations:
        operations.write(f"{operation} {name}\n")


def show_pool(name, output):
    if name == "target" and SCENARIO not in {"matching-pool", "stale-existing"}:
        return
    if output.startswith("jsonpath="):
        print("new-image" if (TEST_DIR / name).exists() else "old-image")
        return

    spec = {
        "platform": {"aws": {}},
        "baseDomain": "example.invalid",
        "imageSetRef": {"name": "new-image" if (TEST_DIR / name).exists() else "old-image"},
        "installConfigSecretTemplateRef": {"name": SOURCE_SECRET},
        "size": 2,
        "runningCount": 1,
        "maxSize": 2,
    }
    metadata = {"name": name, "namespace": "test-namespace", "uid": f"{name}-uid"}
    if name == "target":
        spec["imageSetRef"]["name"] = "new-image"
        spec["installConfigSecretTemplateRef"]["name"] = TARGET_SECRET
        spec["size"] = 0
        del spec["runningCount"]
    if SCENARIO == "missing-image":
        del spec["imageSetRef"]
    if SCENARIO == "missing-uid":
        del metadata["uid"]
    if SCENARIO == "unlimited":
        del spec["maxSize"]
    print(json.dumps({"apiVersion": "hive.openshift.io/v1", "metadata": metadata, "spec": spec}))


def template(name):
    value = TEMPLATE_DATA
    if name == TARGET_SECRET and SCENARIO in {"stale-pending", "stale-existing"}:
        value = "DIFFERENT_SYNTHETIC_TEMPLATE"
    return {
        "metadata": {
            "name": name,
            "annotations": {"acm-tools/source-install-config": "source-uid/source-template"},
        },
        "data": {"install-config.yaml": value},
    }


def show_secrets(names):
    for name in names:
        record("read", name)
    if len(names) == 2:
        print(json.dumps({"items": [template(name) for name in names]}))
    elif names == [SOURCE_SECRET] or SCENARIO in {"matching-pool", "stale-existing", "stale-pending"}:
        print(json.dumps(template(names[0])))


def patch_pool(name, args):
    if "--dry-run=server" in args:
        record("preflight", name)
        if SCENARIO == "denied" and name == "second":
            sys.exit("mock admission denied")
    else:
        record("patch", name)
        (TEST_DIR / name).touch()
        if SCENARIO == "timeout" and name == "first":
            sys.exit("mock timeout after persisting patch")
    print(f"{POOL}/{name}")


def create_resource():
    manifest = json.load(sys.stdin)
    kind = manifest["kind"]
    record("create", kind)
    if kind == "Secret":
        assert manifest["data"]["install-config.yaml"] == TEMPLATE_DATA
        if SCENARIO == "copy-error":
            # Model an API error that includes the submitted value.
            print(f"mock API response: {TEMPLATE_DATA}")
            sys.exit(f"mock API error: {TEMPLATE_DATA}")
    if kind == "ClusterPool":
        spec = manifest["spec"]
        assert spec["size"] == spec["maxSize"] == 2
        assert "runningCount" not in spec
    print(f"{kind}/{manifest['metadata']['name']}")


def main(args):
    if args[:2] == ["config", "view"]:
        print("https://mock.invalid")
        return
    assert args[:2] == ["--context=mock", "--request-timeout=20s"], args
    verb, resource, *rest = args[2:]
    if verb == "get" and resource == POOL:
        show_pool(rest[0], rest[rest.index("-o") + 1])
    elif verb == "get" and resource == IMAGE_SET:
        print(f"{IMAGE_SET}/{rest[0]}")
    elif verb == "get" and resource == "secret":
        show_secrets(rest[:rest.index("-n")])
    elif verb == "patch" and resource == POOL:
        patch_pool(rest[0], rest[1:])
    elif verb == "create" and "-f" in rest:
        create_resource()
    else:
        sys.exit(f"unexpected mock operation: {args}")


if __name__ == "__main__":
    main(sys.argv[1:])
