"""Bounded fresh-cluster Azure networking and OSC peer-pod configuration."""
import base64
import ipaddress
import json
import time
import urllib.error
import urllib.parse
import urllib.request

RELEASE = "melvin-confidential-foundation"


def network_ids(d):
    prefix = "/subscriptions/" + d.AZURE_SUBSCRIPTION_ID + "/resourceGroups/"
    group = prefix + d.AZURE_RESOURCE_GROUP + "/providers/Microsoft.Network/"
    cluster_vnet = prefix + d.TARGET["azureNetworkResourceGroup"] + "/providers/Microsoft.Network/virtualNetworks/" + d.TARGET["azureVnetName"]
    vnet = group + "virtualNetworks/saw-demo-peerpods"
    return {"ip": group + "publicIPAddresses/saw-demo-peerpods-ip",
            "nat": group + "natGateways/saw-demo-peerpods-nat", "vnet": vnet,
            "subnet": vnet + "/subnets/peerpods", "clusterVnet": cluster_vnet,
            "toCluster": vnet + "/virtualNetworkPeerings/saw-demo-to-cluster",
            "toPeerpods": cluster_vnet + "/virtualNetworkPeerings/saw-demo-to-peerpods",
            "nsg": group + "networkSecurityGroups/saw-demo-peerpods-nsg"}


def cloud(d):
    raw = d.get("secret", "azure-credentials", "kube-system")["data"]
    credentials = {k: base64.b64decode(v).decode() for k, v in raw.items()}
    if credentials["azure_subscription_id"] != d.AZURE_SUBSCRIPTION_ID:
        raise RuntimeError("Cluster cloud credential is outside the pinned subscription")
    form = urllib.parse.urlencode({"grant_type": "client_credentials", "scope": "https://management.azure.com/.default",
        "client_id": credentials["azure_client_id"], "client_secret": credentials["azure_client_secret"]}).encode()
    with urllib.request.urlopen(urllib.request.Request("https://login.microsoftonline.com/" +
            credentials["azure_tenant_id"] + "/oauth2/v2.0/token", data=form), timeout=30) as response:
        token = json.load(response)["access_token"]
    allowed = set(network_ids(d).values()) - {network_ids(d)["clusterVnet"]}

    def request(resource_id, method="GET", data=None):
        if method not in {"GET", "PUT"} or (method == "PUT" and resource_id not in allowed):
            raise RuntimeError("Azure mutation is outside the enumerated foundation network")
        if not resource_id.startswith("/subscriptions/" + d.AZURE_SUBSCRIPTION_ID + "/"):
            raise RuntimeError("Azure resource is outside the pinned subscription")
        req = urllib.request.Request("https://management.azure.com" + resource_id + "?api-version=2024-05-01",
            method=method, data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                body = response.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as error:
            if method == "GET" and error.code == 404:
                return None
            # Error bodies can contain request context. Keep credentials private.
            details = json.loads(error.read()).get("error", {})
            raise RuntimeError("Azure " + method + " failed: " + str(error.code) + " " + details.get("code", "unknown")) from None
    return credentials, request


def network(d, request):
    ids = network_ids(d)
    tags = {"sawDemo": d.DEMO, "sawClusterID": d.TARGET["clusterID"], "sawFoundation": "true"}
    existing = d.load("foundation-network.json") if (d.STATE / "foundation-network.json").exists() else {}
    cidr = ipaddress.ip_network("192.168.240.0/24")
    cluster = request(ids["clusterVnet"])
    networks = cluster["properties"]["addressSpace"]["addressPrefixes"]
    config = d.get("network.config.openshift.io", "cluster")["spec"]
    networks += [v["cidr"] for v in config["clusterNetwork"]] + config["serviceNetwork"]
    if any(cidr.overlaps(ipaddress.ip_network(n)) for n in networks if ipaddress.ip_network(n).version == 4):
        raise RuntimeError("The dedicated peer-pod network overlaps cluster networking")

    def ensure(key, properties, extra=None, child=False):
        before = request(ids[key])
        if before:
            if child:
                record = existing.get(key)
                if not record or record["id"].lower() != before["id"].lower():
                    raise RuntimeError("Refusing to adopt an existing network child: " + key)
            elif any(before.get("tags", {}).get(k) != v for k, v in tags.items()):
                raise RuntimeError("Refusing to adopt an unowned Azure resource: " + key)
        else:
            body = {"properties": properties}
            if not child:
                body.update({"location": d.TARGET["azureRegion"], "tags": tags})
            body.update(extra or {})
            # Write intent first, so a retry can correlate child resources after interruption.
            existing[key] = {"id": ids[key], "properties": properties}
            d.save("foundation-network.json", existing)
            request(ids[key], "PUT", body)
        for _ in range(90):
            observed = request(ids[key])
            state = (observed or {}).get("properties", {}).get("provisioningState")
            if state == "Succeeded":
                break
            if state in {"Failed", "Canceled"}:
                raise RuntimeError("Azure resource provisioning failed: " + key)
            time.sleep(5)
        else:
            raise RuntimeError("Azure resource is still provisioning: " + key)
        if child:
            for name, expected in properties.items():
                if observed["properties"].get(name) != expected:
                    raise RuntimeError("Network child configuration changed: " + key)
        existing[key] = {"id": observed["id"], "properties": properties}
        d.save("foundation-network.json", existing)
        print("Foundation network ready: " + key, flush=True)

    ensure("ip", {"publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4"}, {"sku": {"name": "Standard"}})
    ensure("nat", {"publicIpAddresses": [{"id": ids["ip"]}], "idleTimeoutInMinutes": 10}, {"sku": {"name": "Standard"}})
    ensure("nsg", {"securityRules": [{"name": "saw-peerpod-internal", "properties": {
        "priority": 200, "direction": "Inbound", "access": "Allow", "protocol": "*",
        "sourceAddressPrefix": "VirtualNetwork", "destinationAddressPrefix": "VirtualNetwork",
        "sourcePortRange": "*", "destinationPortRanges": ["15150", "9000"]}}]})
    ensure("vnet", {"addressSpace": {"addressPrefixes": [str(cidr)]}})
    ensure("subnet", {"addressPrefix": str(cidr), "natGateway": {"id": ids["nat"]},
                      "networkSecurityGroup": {"id": ids["nsg"]}}, child=True)
    for key, remote in (("toCluster", ids["clusterVnet"]), ("toPeerpods", ids["vnet"])):
        ensure(key, {"remoteVirtualNetwork": {"id": remote}, "allowVirtualNetworkAccess": True,
                     "allowForwardedTraffic": True}, child=True)
    if any(request(ids[key])["properties"]["peeringState"] != "Connected" for key in ("toCluster", "toPeerpods")):
        raise RuntimeError("Foundation VNet peering has not reached Connected")
    return ids


def deploy(d):
    csv = d.get("csv", "sandboxed-containers-operator.v1.13.1", d.OSC)
    if not csv or csv.get("status", {}).get("phase") != "Succeeded":
        raise RuntimeError("Wait for the foundation OSC 1.13.1 CSV to reach Succeeded")
    for kind, name, ns in (("configmap", "osc-feature-gates", d.OSC), ("configmap", "peer-pods-cm", d.OSC),
                           ("secret", "peer-pods-secret", d.OSC), ("kataconfig", "saw-confidential-kata", None)):
        obj = d.get(kind, name, ns)
        if obj and obj["metadata"].get("annotations", {}).get("meta.helm.sh/release-name") != RELEASE:
            raise RuntimeError("Refusing to adopt existing confidential infrastructure: " + name)
    credentials, request = cloud(d)
    ids = network(d, request)
    old = d.get("configmap", "peer-pods-cm", d.OSC)
    values = {"imageID": (old or {}).get("data", {}).get("AZURE_IMAGE_ID", ""),
        "region": d.TARGET["azureRegion"], "resourceGroup": d.AZURE_RESOURCE_GROUP,
        "subnetID": ids["subnet"], "nsgID": ids["nsg"], "initdata": d.inference.initdata(d),
        "clusterID": d.TARGET["clusterID"],
        "credentials": {k.upper(): credentials[k] for k in
            ("azure_subscription_id", "azure_tenant_id", "azure_client_id", "azure_client_secret")}}
    path = d.save("confidential-foundation-values.json", values)
    d.run("helm", "upgrade", "--install", RELEASE, str(d.HERE / "confidential-foundation"),
          "-n", d.OSC, "-f", str(path), timeout=180)
    d.save("confidential-foundation.json", {"release": RELEASE, "api": d.API, "clusterID": d.TARGET["clusterID"],
        "network": ids, "credentialsSource": "kube-system/azure-credentials (values omitted)",
        "status": "Submitted; worker runtime installation and image import still require verification"})
    print("Confidential foundation submitted; workers will roll through the Kata machine-config update", flush=True)
