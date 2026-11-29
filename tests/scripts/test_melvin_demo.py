"""Safety boundaries for helpers that mutate the shared demonstration cluster."""
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "demos/melvin-confidential"


@pytest.fixture
def demo(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(DEMO))
    spec = importlib.util.spec_from_file_location("melvin_demo_test", DEMO / "demo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "STATE", tmp_path)
    return module


@pytest.mark.parametrize("command", ["bootstrap-platform", "bootstrap-confidential", "repair-osc", "clean-stale", "deploy-inference", "deploy-users", "cleanup", "rotate-keys", "finish-rotation"])
def test_every_mutation_checks_exact_server_first(demo, monkeypatch, command):
    calls = []
    monkeypatch.setattr(sys, "argv", ["demo.py", command])
    monkeypatch.setattr(demo, "oc", lambda *args, **kw: calls.append(args) or SimpleNamespace(stdout="https://another-cluster:6443"))
    with pytest.raises(RuntimeError, match="active API"):
        demo.main()
    assert calls == [("whoami", "--show-server")]


def test_guard_rejects_replacement_cluster_at_same_api(demo, monkeypatch):
    monkeypatch.setattr(demo, "oc", lambda *a, **kw: SimpleNamespace(stdout=demo.API))
    monkeypatch.setattr(demo, "get", lambda *a: {"spec": {"clusterID": "different-cluster"}})
    with pytest.raises(RuntimeError, match="cluster identity"):
        demo.guard()
    assert not (demo.STATE / "target.json").exists()


def test_guard_rejects_state_bound_to_another_target(demo, monkeypatch):
    monkeypatch.setattr(demo, "oc", lambda *a, **kw: SimpleNamespace(stdout=demo.API))
    objects = {
        "clusterversion": {"spec": {"clusterID": demo.TARGET["clusterID"]}},
        "ingress.config.openshift.io": {"spec": {"domain": "apps." + demo.DOMAIN}},
        "infrastructure": {"status": {"platformStatus": {"type": "Azure", "azure": {
            "resourceGroupName": demo.AZURE_RESOURCE_GROUP}}}},
    }
    monkeypatch.setattr(demo, "get", lambda kind, name: objects[kind])
    demo.save("target.json", {**demo.TARGET, "azureSubscriptionID": "old-subscription"})
    with pytest.raises(RuntimeError, match="state belongs"):
        demo.guard()


def test_fresh_network_is_bounded_idempotent_and_refuses_foreign_resources(demo, monkeypatch):
    import copy
    ids = demo.confidential.network_ids(demo)
    objects = {ids["clusterVnet"]: {"id": ids["clusterVnet"], "properties": {
        "addressSpace": {"addressPrefixes": ["10.0.0.0/22"]}}}}
    writes = []
    monkeypatch.setattr(demo, "get", lambda *a: {"spec": {
        "clusterNetwork": [{"cidr": "10.128.0.0/14"}], "serviceNetwork": ["172.30.0.0/16"]}})
    def request(resource_id, method="GET", data=None):
        if method == "PUT":
            assert resource_id in set(ids.values()) - {ids["clusterVnet"]}
            writes.append(resource_id)
            objects[resource_id] = {"id": resource_id, **copy.deepcopy(data)}
            objects[resource_id]["properties"]["provisioningState"] = "Succeeded"
            if "virtualNetworkPeerings/" in resource_id:
                objects[resource_id]["properties"]["peeringState"] = "Connected"
        return copy.deepcopy(objects.get(resource_id))
    demo.confidential.network(demo, request)
    assert len(writes) == 7
    writes.clear()
    demo.confidential.network(demo, request)
    assert not writes
    objects[ids["ip"]]["tags"] = {}
    with pytest.raises(RuntimeError, match="unowned Azure"):
        demo.confidential.network(demo, request)
    assert not writes


@pytest.mark.parametrize("kind,name,namespace", [
    ("Namespace", "saw-hacohen", None), ("RuntimeClass", "kata-remote", None),
    ("Secret", "unrelated", "saw-demo-inference"), ("Deployment", "qwen", "saw-demo-inference"),
    ("ConfigMap", "peer-pods-cm", "openshift-sandboxed-containers-operator"),
])
def test_direct_apply_rejects_non_enumerated_resources(demo, monkeypatch, kind, name, namespace):
    def unexpected(*args, **kwargs):
        pytest.fail("Cluster access before allowlist check")
    monkeypatch.setattr(demo, "get", unexpected)
    with pytest.raises(RuntimeError, match="enumerated"):
        demo.apply({"kind": kind, "metadata": {"name": name, **({"namespace": namespace} if namespace else {})}})


def test_apply_refuses_adoption_of_existing_unowned_secret(demo, monkeypatch):
    monkeypatch.setattr(demo, "get", lambda *args: {"metadata": {"labels": {}}})
    monkeypatch.setattr(demo, "oc", lambda *args, **kw: pytest.fail("Must not mutate unowned resources"))
    with pytest.raises(RuntimeError, match="Refusing to adopt"):
        demo.apply({"kind": "Secret", "metadata": {"name": "inference-auth", "namespace": "saw-demo-inference"}})


def test_secret_value_is_sent_only_on_stdin(demo, monkeypatch):
    calls = []
    monkeypatch.setattr(demo, "get", lambda *args: None)
    monkeypatch.setattr(demo, "oc", lambda *args, **kwargs: calls.append((args, kwargs)))
    demo.inference.secret(demo, "inference-auth", {"keys": "sensitive-test-fixture"})
    args, kwargs = calls[0]
    assert args == ("apply", "-f", "-")
    assert "sensitive-test-fixture" not in repr(args)
    assert json.loads(kwargs["data"])["stringData"]["keys"] == "sensitive-test-fixture"


def test_credential_evidence_detects_leak_without_disclosing_value(demo, monkeypatch):
    import base64
    key = "private-inference-fixture"
    fixtures = {"accounts.json": {"confidential": {"registration": "a" * 16}},
                "inference-keys.json": {"confidential": key}}
    monkeypatch.setattr(demo, "load", fixtures.__getitem__)
    leaked = {"metadata": {"name": "disguised"}, "data": {"config": base64.b64encode(key.encode()).decode()}}
    monkeypatch.setattr(demo, "get", lambda *args, **kwargs: {"items": [leaked]})
    with pytest.raises(RuntimeError, match="agent namespace") as failure:
        demo.verify.credential_locations(demo, "confidential")
    assert key not in str(failure.value)


def test_cleanup_rejects_account_names_outside_the_demo(demo):
    demo.save("accounts.json", {"hacohen": {"registration": "a" * 16}})
    with pytest.raises(RuntimeError, match="allowlist"):
        demo.lifecycle.cleanup(demo)


def test_initdata_includes_guest_service_activation_without_trustee(demo):
    import base64
    import gzip
    import tomllib
    encoded = demo.inference.initdata(demo)
    assert encoded == demo.inference.initdata(demo)
    contents = tomllib.loads(gzip.decompress(base64.b64decode(encoded)).decode())["data"]
    assert set(contents) == {"aa.toml", "cdh.toml", "policy.rego"}
    assert tomllib.loads(contents["aa.toml"])["token_configs"] == {}
    cdh = tomllib.loads(contents["cdh.toml"])
    assert cdh["credentials"] == [] and cdh["kbc"]["url"] == "" and cdh["image"] == {}
    assert "default ExecProcessRequest := false" in contents["policy.rego"]
    assert "default SetPolicyRequest := false" in contents["policy.rego"]


def test_generated_site_passes_configuration_preflight(demo, monkeypatch):
    monkeypatch.setattr(demo, "get", lambda *args: {"data": {"ca-bundle.crt": "public-ca"}})
    spec = importlib.util.spec_from_file_location("demo_preflight", ROOT / "charts/saw-portal-container/files/preflight.py")
    preflight = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(preflight)
    pins = json.loads((DEMO / "pins.json").read_text())
    config = demo.users.values(demo, "baseline", {"subject": "subject", "registration": "a" * 16,
        "installationID": "installation"}, pins, "b" * 40)
    assert all(preflight.configuration_facts(config["containerDefaults"]).values())
    assert config["containerDefaults"]["credentialBindings"] == [
        {"secret": "inference", "key": "api_key", "type": "custom-inference"}]


def test_existing_keycloak_username_without_saved_subject_is_not_adopted(demo, monkeypatch):
    def request(method, path, data=None):
        assert method == "GET"
        return {"name": "openshell-user"} if path.startswith("/roles/") else [{"id": "unrelated", "username": "baseline"}]
    monkeypatch.setattr(demo.users, "keycloak", lambda d: request)
    with pytest.raises(RuntimeError, match="not demo-owned"):
        demo.users.accounts(demo)


def test_demo_inference_route_pass_preserves_boundary_and_scopes_router_https(demo, monkeypatch):
    import yaml
    monkeypatch.setattr(demo, "get", lambda *args: {"data": {"ca-bundle.crt": "public-ca"}})
    pins = json.loads((DEMO / "pins.json").read_text())
    config = demo.users.values(demo, "baseline", {"subject": "subject", "registration": "a" * 16,
        "installationID": "installation"}, pins, "b" * 40)
    network = config["containerDefaults"]["stack"]["policy"]["values"]["network"]
    original = yaml.safe_load((ROOT / "charts/saw-portal-container/values.yaml").read_text())[
        "siteDefaults"]["stack"]["policy"]["values"]["network"]
    assert network["priority"] == original["priority"]
    assert network["publicHTTPS"] is True
    assert network["egress"][:-1] == original["egress"]
    assert network["egress"][-1] == {"name": "demo-inference-ingress", "to": [{"pods": {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "openshift-ingress"}},
        "podSelector": {"matchLabels": {"ingresscontroller.operator.openshift.io/deployment-ingresscontroller": "default"}}}}],
        "ports": [{"portNumber": {"protocol": "TCP", "port": 443}}]}
    assert config["users"][0]["customInferenceURL"] == "https://" + demo.HOST + "/v1"


def test_demo_storage_refuses_a_class_owned_by_another_release(demo, monkeypatch):
    monkeypatch.setattr(demo, "get", lambda *args: {"metadata": {"labels": {demo.LABEL: demo.DEMO},
        "annotations": {"meta.helm.sh/release-name": "shared-storage", "meta.helm.sh/release-namespace": "other"}}})
    monkeypatch.setattr(demo, "run", lambda *args, **kw: pytest.fail("Must not mutate another release"))
    with pytest.raises(RuntimeError, match="outside the demo release"):
        demo.users.storage.deploy(demo)


def test_generated_demo_uses_posix_shares_and_block_databases(demo, monkeypatch):
    monkeypatch.setattr(demo, "get", lambda *args: {"data": {"ca-bundle.crt": "public-ca"}})
    pins = json.loads((DEMO / "pins.json").read_text())
    config = demo.users.values(demo, "baseline", {"subject": "subject", "registration": "a" * 16,
        "installationID": "installation"}, pins, "b" * 40)
    stack = config["containerDefaults"]["stack"]
    assert stack["gateway"]["values"]["kubernetes"]["storage"]["className"] == "saw-demo-nfs"
    assert stack["gateway"]["values"]["kubernetes"]["storage"]["gatewayClassName"] == "managed-csi"
    assert stack["audit"]["values"]["exchangeStorageClass"] == "saw-demo-nfs"
    assert stack["audit"]["values"]["historyStorageClass"] == "managed-csi"
    assert stack["audit"]["values"]["workspaceStorageClass"] == "managed-csi"


@pytest.mark.parametrize("pod_retained,owned", [(False, True), (True, True), (False, False)])
def test_pruned_storage_probe_reruns_only_its_owned_job_and_keeps_storage(demo, monkeypatch, pod_retained, owned):
    storage = demo.users.storage
    job = {"metadata": {"uid": "probe-uid", "annotations": {
        "meta.helm.sh/release-name": storage.RELEASE if owned else "other-release",
        "meta.helm.sh/release-namespace": storage.NAMESPACE}}, "status": {"succeeded": 1}}
    def get(kind, name=None, namespace=None):
        if kind == "job":
            assert (name, namespace) == ("melvin-storage-probe", storage.NAMESPACE)
            return job
        assert (kind, namespace) == ("pods", storage.NAMESPACE)
        return {"items": [{"metadata": {"ownerReferences": [{"uid": "probe-uid"}]}}] if pod_retained else []}
    calls = []
    monkeypatch.setattr(demo, "get", get)
    monkeypatch.setattr(demo, "oc", lambda *args, **kwargs: calls.append(args))
    if not owned:
        with pytest.raises(RuntimeError, match="outside the demo release"):
            storage.reset_pruned_probe(demo)
        assert not calls
    else:
        storage.reset_pruned_probe(demo)
        assert calls == ([] if pod_retained else [("delete", "job", "melvin-storage-probe", "-n", storage.NAMESPACE,
                                                   "--wait=true", "--timeout=60s")])


def test_ingress_trust_uses_public_configmap_without_reading_router_keys(demo, monkeypatch):
    def get(kind, name, ns):
        assert (kind, name, ns) == ("configmap", "default-ingress-cert", "openshift-config-managed")
        return {"data": {"ca-bundle.crt": "public-ca"}}
    monkeypatch.setattr(demo, "get", get)
    assert demo.users.ingress_ca(demo) == "public-ca"


def test_ingress_trust_rejects_a_private_key(demo, monkeypatch):
    monkeypatch.setattr(demo, "get", lambda *a: {"data": {"ca-bundle.crt": "-----BEGIN PRIVATE KEY-----"}})
    with pytest.raises(RuntimeError, match="missing or invalid"):
        demo.users.ingress_ca(demo)


@pytest.mark.parametrize("policy_denial", [False, True])
def test_admission_evidence_requires_specific_policy_denial_and_only_dry_runs(demo, monkeypatch, policy_denial):
    prefix = "io.katacontainers.config.hypervisor."
    expected = {role: {prefix + "cc_init_data": "approved-policy", prefix + "machine_type": size}
        for role, size in (("workload", "Standard_DC4as_v5"), ("supervisor", "Standard_DC2as_v5"))}
    pods = {role: {"metadata": {"name": role, "uid": role + "-uid", "annotations": annotations,
            "ownerReferences": [{"kind": "Sandbox", "name": "sandbox", "uid": "sandbox-uid"}]}}
        for role, annotations in expected.items()}
    monkeypatch.setattr(demo.verify, "pod", lambda d, owner, role: pods[role])
    monkeypatch.setattr(demo, "load", lambda name: expected)
    monkeypatch.setattr(demo, "get", lambda *args: {"metadata": {"name": "sandbox", "uid": "sandbox-uid"}})
    calls = []
    def oc(*args, **kwargs):
        calls.append(args)
        assert "--dry-run=server" in args and args[args.index("-n") + 1] == "saw-confidential"
        patch = json.loads(args[args.index("-p") + 1])
        negative = patch[-1]["value"] in {"invalid-rehearsal-initdata", "Standard_DC8as_v5", "kata-remote"}
        reason = ("The Sandbox workload template must use the approved Kata RuntimeClass" if args[1] == "sandbox"
                  else "The confidential Pod must retain its approved guest configuration")
        message = "ValidatingAdmissionPolicy denied request: " + reason if policy_denial else "RBAC cannot patch this resource"
        return SimpleNamespace(returncode=int(negative), stdout="", stderr=message if negative else "")
    monkeypatch.setattr(demo, "oc", oc)
    if policy_denial:
        evidence = demo.verify.admission(demo)
        assert len(evidence) == 5 and len(calls) == 10
        assert all(e["unchangedAccepted"] and e["rejected"] for e in evidence)
    else:
        with pytest.raises(RuntimeError, match="specific forbidden change"):
            demo.verify.admission(demo)
        assert len(calls) == 2


def test_created_account_retry_uses_saved_subject_when_realm_strips_attributes(demo, monkeypatch):
    import uuid
    saved = {owner: {"registration": str(i) * 16, "subject": str(uuid.UUID(int=i))}
             for i, owner in enumerate(demo.users.OWNERS, 1)}
    demo.save("accounts.json", saved)
    def request(method, path, data=None):
        if path == "/roles/openshell-user":
            return {"name": "openshell-user"}
        if method == "GET":
            owner = path.split("username=")[1]
            return [{"id": saved[owner]["subject"], "username": owner}]
        assert method == "POST" and path.endswith("/role-mappings/realm")
    monkeypatch.setattr(demo.users, "keycloak", lambda d: request)
    assert set(demo.users.accounts(demo)) == set(demo.users.OWNERS)
