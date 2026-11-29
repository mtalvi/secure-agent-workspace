"""Fresh-cluster foundation; the demo workspaces remain standalone releases."""
import json
import os


def platform(d):
    revision = d.run("git", "-C", str(d.ROOT), "rev-parse", "HEAD").stdout.strip()
    if d.run("git", "-C", str(d.ROOT), "status", "--porcelain").stdout.strip():
        raise RuntimeError("Commit the reviewed foundation changes before deploying")
    remote = d.run("git", "-C", str(d.ROOT), "ls-remote", "origin",
                   "refs/heads/codex/melvin-confidential-demo").stdout.split()
    if not remote or remote[0] != revision:
        raise RuntimeError("The exact foundation commit must be published first")
    resources = set(d.oc("api-resources", "-o", "name").stdout.splitlines())
    if "patterns.gitops.hybrid-cloud-patterns.io" in resources:
        existing = d.get("pattern", "secure-agent-workspace", "openshift-operators")
        # Newer framework versions place the Pattern beside its operator.
        existing = existing or d.get("pattern", "secure-agent-workspace", "patterns-operator")
        if existing and (existing["spec"]["gitSpec"]["targetRepo"].removesuffix(".git") !=
                         "https://github.com/mtalvi/secure-agent-workspace" or
                         existing["spec"].get("clusterGroupName") != d.TARGET["clusterGroup"]):
            raise RuntimeError("Refusing to replace another platform Pattern")
    env = os.environ.copy()
    env.update({"TARGET_ORIGIN": "origin", "TARGET_BRANCH": revision,
                "TARGET_CLUSTERGROUP": d.TARGET["clusterGroup"],
                "EXTRA_HELM_OPTS": "--version 0.0.20 --set main.multiSourceConfig.clusterGroupChartVersion=0.9.58 --set main.analytics.enabled=false"})
    log = d.STATE / "bootstrap-platform.log"
    log.touch(mode=0o600, exist_ok=True)
    log.chmod(0o600)
    print("Installing the minimal foundation; private log: " + str(log), flush=True)
    import subprocess
    with log.open("a") as output:
        result = subprocess.run([str(d.ROOT / "pattern.sh"), "make", "operator-deploy"],
                                env=env, cwd=d.ROOT, stdout=output, stderr=subprocess.STDOUT)
    d.save("foundation-deployment.json", {"api": d.API, "clusterID": d.TARGET["clusterID"],
        "revision": revision, "clusterGroup": d.TARGET["clusterGroup"], "exitCode": result.returncode,
        "installerChart": "0.0.20", "clusterGroupChart": "0.9.58"})
    if result.returncode:
        raise RuntimeError("Foundation bootstrap failed; inspect the private log")
    print("Foundation Pattern submitted; wait for its applications and operators to become healthy", flush=True)
