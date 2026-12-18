"""Pre-decommission audit for a Google Cloud project.

Answers the question that resource listings do not: if I delete this, what
else breaks?

Written after a real teardown in which three resources named for one team
turned out to be load-bearing for three other teams. Every finding below
exists because something was nearly deleted that should not have been.

The script is strictly read-only. It issues no delete, no update, and
enables no API. It shells out to `gcloud`, so it needs no client libraries,
only an authenticated gcloud and read access to the project.

Usage:
    python decommission_audit.py --project my-project --region europe-west3
    python decommission_audit.py --project my-project --json > audit.json

Exit codes:
    0  audit completed
    1  audit completed and found at least one blocking shared dependency
    2  could not run (auth, missing gcloud, bad project)
"""

from __future__ import annotations

import argparse
import collections
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Iterable

# Paths that only an automated scanner requests. Seen in real traffic against
# an unmaintained deployment: credential files and framework debug endpoints.
SCANNER_PATH_MARKERS = (
    "/.aws/",
    "/.env",
    "/.git/",
    "/phpinfo",
    "/_profiler/",
    "/wp-admin",
    "/wp-login",
    "/vendor/phpunit",
    "/.ssh/",
    "/config.json",
    "/actuator/",
)

# "Mozlila" is a well known misspelling in scanning kits. The others are
# straightforwardly automated clients.
SCANNER_UA_MARKERS = (
    "mozlila",
    "zgrab",
    "masscan",
    "nmap",
    "curl/",
    "python-requests",
    "go-http-client",
    "censys",
    "paloaltonetworks",
)

REQUEST_LOG = "run.googleapis.com%2Frequests"


class GcloudError(RuntimeError):
    """A gcloud invocation failed in a way the audit cannot work around."""


@dataclass
class Service:
    """One Cloud Run service and the things it depends on."""

    name: str
    ready: bool = False
    service_account: str = ""
    image: str = ""
    max_scale: str = ""
    allows_unauthenticated: bool = False
    requests: int = 0
    last_request: str = ""
    traffic_verdict: str = "unknown"
    traffic_note: str = ""

    @property
    def image_repo(self) -> str:
        """The Artifact Registry repository the image is pulled from."""
        # host/PROJECT/REPO/IMAGE@sha256:... -> REPO is segment 2
        # e.g. europe-west3-docker.pkg.dev/my-project/finance/firebase@sha256:abc
        parts = self.image.split("/")
        return parts[2] if len(parts) >= 4 else ""

    @property
    def dormant(self) -> bool:
        return self.requests == 0


@dataclass
class LoadBalancerChain:
    """A forwarding rule and everything hanging off it, in delete order."""

    forwarding_rule: str = ""
    ip_address: str = ""
    static_ip_name: str = ""
    target_proxy: str = ""
    url_map: str = ""
    backend_service: str = ""
    neg: str = ""
    ssl_certificate: str = ""
    hostnames: list[str] = field(default_factory=list)
    iap_enabled: bool = False

    @property
    def iap_implied_by_name(self) -> bool:
        """True when something is named for IAP. Not the same as having it."""
        return "iap" in f"{self.target_proxy} {self.backend_service}".lower()


@dataclass
class SharedDependency:
    """A resource used by more than one service. The thing that breaks."""

    kind: str
    name: str
    used_by: list[str]
    blocking: bool = True


def run_gcloud(args: Iterable[str], configuration: str | None = None) -> Any:
    """Run a gcloud command and return parsed JSON, or [] when it has no output."""
    command = ["gcloud", *args, "--format=json", "--quiet"]
    if configuration:
        command.append(f"--configuration={configuration}")

    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=180, check=False
        )
    except FileNotFoundError as exc:
        raise GcloudError("gcloud is not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise GcloudError(f"timed out: {' '.join(args)}") from exc

    if completed.returncode != 0:
        stderr = completed.stderr.strip()
        if "does not have permission" in stderr or "SERVICE_DISABLED" in stderr:
            return []
        raise GcloudError(stderr or f"gcloud failed: {' '.join(args)}")

    if not completed.stdout.strip():
        return []
    return json.loads(completed.stdout)


def collect_services(project: str, region: str, configuration: str | None) -> list[Service]:
    """List Cloud Run services with the attributes that matter for teardown."""
    raw = run_gcloud(
        ["run", "services", "list", f"--region={region}", f"--project={project}"],
        configuration,
    )

    services: list[Service] = []
    for item in raw:
        spec = item.get("spec", {}).get("template", {}).get("spec", {})
        containers = spec.get("containers") or [{}]
        annotations = (
            item.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {})
        )
        conditions = item.get("status", {}).get("conditions") or [{}]

        services.append(
            Service(
                name=item.get("metadata", {}).get("name", ""),
                ready=conditions[0].get("status") == "True",
                service_account=spec.get("serviceAccountName", ""),
                image=containers[0].get("image", ""),
                max_scale=annotations.get("autoscaling.knative.dev/maxScale", ""),
            )
        )
    return services


def annotate_invoker(services: list[Service], project: str, region: str,
                     configuration: str | None) -> None:
    """Mark which services any anonymous caller can invoke."""
    for service in services:
        policy = run_gcloud(
            [
                "run", "services", "get-iam-policy", service.name,
                f"--region={region}", f"--project={project}",
            ],
            configuration,
        )
        bindings = (policy or {}).get("bindings", []) if isinstance(policy, dict) else []
        service.allows_unauthenticated = any(
            "allUsers" in binding.get("members", []) for binding in bindings
        )


def count_requests(service: Service, project: str, days: int,
                   configuration: str | None, limit: int = 5000) -> None:
    """Count real HTTP requests over the retention window.

    A service can sit at Ready=True with 100% traffic and have served nobody
    for a year. Readiness is a deployment fact, not a usage fact.
    """
    log_filter = (
        f'logName="projects/{project}/logs/{REQUEST_LOG}" '
        f'AND resource.labels.service_name="{service.name}"'
    )
    entries = run_gcloud(
        [
            "logging", "read", log_filter,
            f"--freshness={days}d", f"--limit={limit}", f"--project={project}",
        ],
        configuration,
    )
    service.requests = len(entries)
    if entries:
        service.last_request = entries[0].get("timestamp", "")
        classify_traffic(service, entries)
    else:
        service.traffic_verdict = "dormant"
        service.traffic_note = f"no requests in {days}d"


def classify_traffic(service: Service, entries: list[dict]) -> None:
    """Decide whether traffic is real use or background scanning.

    A loud service is not a used service. This is the check that stops a
    teardown stalling on an app whose only visitors are looking for
    `/.aws/config`.
    """
    user_agents: collections.Counter[str] = collections.Counter()
    client_ips: collections.Counter[str] = collections.Counter()
    statuses: collections.Counter[int] = collections.Counter()
    scanner_paths = 0

    for entry in entries:
        request = entry.get("httpRequest") or {}
        agent = (request.get("userAgent") or "").lower()
        user_agents[agent] += 1
        client_ips[request.get("remoteIp") or "unknown"] += 1
        statuses[request.get("status") or 0] += 1
        url = (request.get("requestUrl") or "").lower()
        if any(marker in url for marker in SCANNER_PATH_MARKERS):
            scanner_paths += 1

    total = max(len(entries), 1)
    not_found_ratio = statuses.get(404, 0) / total
    top_ip_share = (client_ips.most_common(1)[0][1] / total) if client_ips else 0.0
    scanner_path_ratio = scanner_paths / total
    scanner_agents = sum(
        count for agent, count in user_agents.items()
        if any(marker in agent for marker in SCANNER_UA_MARKERS)
    ) / total

    signals = []
    if scanner_path_ratio > 0.02:
        signals.append(f"{scanner_path_ratio:.0%} of paths are credential or debug probes")
    if not_found_ratio > 0.5:
        signals.append(f"{not_found_ratio:.0%} of responses are 404")
    if top_ip_share > 0.5:
        signals.append(f"{top_ip_share:.0%} of requests from a single IP")
    if scanner_agents > 0.05:
        signals.append(f"{scanner_agents:.0%} of requests from known scanner agents")

    if len(signals) >= 2:
        service.traffic_verdict = "scanned, not used"
    elif signals:
        service.traffic_verdict = "mixed, inspect manually"
    else:
        service.traffic_verdict = "genuine traffic"
    service.traffic_note = "; ".join(signals) or f"{len(entries)} requests, no scanner signals"


def find_shared_dependencies(services: list[Service]) -> list[SharedDependency]:
    """Find resources whose name suggests one owner but serve several.

    This is the whole point of the script. A service account named for one
    application, running three others, is invisible in any per-resource view
    and fatal to delete.
    """
    by_account: dict[str, list[str]] = collections.defaultdict(list)
    by_repo: dict[str, list[str]] = collections.defaultdict(list)

    for service in services:
        if service.service_account:
            by_account[service.service_account].append(service.name)
        if service.image_repo:
            by_repo[service.image_repo].append(service.name)

    shared: list[SharedDependency] = []
    for account, users in sorted(by_account.items()):
        if len(users) > 1:
            shared.append(SharedDependency("service account", account, sorted(users)))
    for repo, users in sorted(by_repo.items()):
        if len(users) > 1:
            shared.append(SharedDependency("artifact repository", repo, sorted(users)))
    return shared


def collect_lb_chains(project: str, configuration: str | None) -> list[LoadBalancerChain]:
    """Walk every global forwarding rule down to its backend and certificate."""
    rules = run_gcloud(
        ["compute", "forwarding-rules", "list", "--global", f"--project={project}"],
        configuration,
    )
    proxies = {
        proxy["name"]: proxy
        for proxy in run_gcloud(
            ["compute", "target-https-proxies", "list", f"--project={project}"], configuration
        )
    }
    url_maps = {
        url_map["name"]: url_map
        for url_map in run_gcloud(
            ["compute", "url-maps", "list", f"--project={project}"], configuration
        )
    }
    backends = {
        backend["name"]: backend
        for backend in run_gcloud(
            ["compute", "backend-services", "list", f"--project={project}"], configuration
        )
    }
    certificates = {
        cert["name"]: cert
        for cert in run_gcloud(
            ["compute", "ssl-certificates", "list", f"--project={project}"], configuration
        )
    }
    addresses = {
        address.get("address"): address.get("name", "")
        for address in run_gcloud(
            ["compute", "addresses", "list", "--global", f"--project={project}"], configuration
        )
    }

    chains: list[LoadBalancerChain] = []
    for rule in rules:
        chain = LoadBalancerChain(
            forwarding_rule=rule.get("name", ""),
            ip_address=rule.get("IPAddress", ""),
        )
        chain.static_ip_name = addresses.get(chain.ip_address, "")

        proxy = proxies.get(basename(rule.get("target", "")), {})
        chain.target_proxy = proxy.get("name", "")

        url_map = url_maps.get(basename(proxy.get("urlMap", "")), {})
        chain.url_map = url_map.get("name", "")

        backend = backends.get(basename(url_map.get("defaultService", "")), {})
        chain.backend_service = backend.get("name", "")
        chain.iap_enabled = bool((backend.get("iap") or {}).get("enabled"))
        groups = backend.get("backends") or []
        chain.neg = basename(groups[0].get("group", "")) if groups else ""

        for cert_ref in proxy.get("sslCertificates", []):
            cert = certificates.get(basename(cert_ref), {})
            chain.ssl_certificate = cert.get("name", "")
            chain.hostnames.extend((cert.get("managed") or {}).get("domains", []))

        chains.append(chain)
    return chains


def basename(resource_url: str) -> str:
    """Last path segment of a GCP self-link."""
    return resource_url.rstrip("/").split("/")[-1] if resource_url else ""


def teardown_order(chain: LoadBalancerChain, services: list[str]) -> list[str]:
    """Emit the delete order that avoids a dangling DNS record.

    Releasing a static IP while a DNS record still points at it hands the
    hostname to whoever claims that address next. DNS goes first and the
    address is released last, every time.
    """
    steps = [f"DNS record for {host}" for host in chain.hostnames]
    steps += [
        f"forwarding rule {chain.forwarding_rule}",
        f"target proxy {chain.target_proxy}",
        f"url map {chain.url_map}",
        f"backend service {chain.backend_service}",
        f"network endpoint group {chain.neg}",
        f"ssl certificate {chain.ssl_certificate}",
    ]
    steps += [f"cloud run service {name}" for name in services]
    steps.append(f"release static IP {chain.static_ip_name or chain.ip_address} (last)")
    return [step for step in steps if not step.endswith(" ")]


def report(services: list[Service], chains: list[LoadBalancerChain],
           shared: list[SharedDependency], days: int) -> None:
    """Print the audit in the order a human needs to read it."""
    print("=" * 78)
    print("DO NOT DELETE - shared dependencies")
    print("=" * 78)
    if not shared:
        print("  none found\n")
    for item in shared:
        print(f"\n  {item.kind}: {item.name}")
        print(f"  used by {len(item.used_by)} services:")
        for user in item.used_by:
            print(f"    - {user}")
        print("  deleting this breaks every service listed above")
    print()

    print("=" * 78)
    print(f"SERVICE USAGE (request logs, {days}d)")
    print("=" * 78)
    print(f"{'service':<38}{'requests':>10}  verdict")
    for service in sorted(services, key=lambda s: (s.requests, s.name)):
        print(f"{service.name:<38}{service.requests:>10}  {service.traffic_verdict}")
        if service.traffic_note and service.traffic_verdict != "dormant":
            print(f"{'':<38}{'':>10}  ({service.traffic_note})")
    print()

    print("=" * 78)
    print("PUBLIC SURFACE")
    print("=" * 78)
    for chain in chains:
        if not chain.hostnames:
            continue
        for host in chain.hostnames:
            print(f"  {host}  ->  {chain.ip_address}")
        state = "ENABLED" if chain.iap_enabled else "NOT enabled"
        warning = ""
        if chain.iap_implied_by_name and not chain.iap_enabled:
            warning = "  <-- named for IAP but IAP is off"
        print(f"      backend {chain.backend_service}, IAP {state}{warning}")
    print()

    print("=" * 78)
    print("TEARDOWN ORDER")
    print("=" * 78)
    dormant = [s.name for s in services if s.dormant]
    for chain in chains:
        if not chain.hostnames:
            continue
        print(f"\n  chain {chain.forwarding_rule}:")
        for position, step in enumerate(teardown_order(chain, []), start=1):
            print(f"    {position:>2}. {step}")
    if dormant:
        print(f"\n  dormant services, no caller in {days}d, safe once chains are clear:")
        for name in dormant:
            print(f"      - {name}")
    print()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only pre-decommission audit for a GCP project.",
    )
    parser.add_argument("--project", required=True, help="GCP project id")
    parser.add_argument("--region", default="europe-west3", help="Cloud Run region")
    parser.add_argument(
        "--days", type=int, default=400,
        help="request-log window; 400 is the maximum Cloud Logging retains",
    )
    parser.add_argument(
        "--gcloud-configuration", default=None,
        help="named gcloud configuration, for multi-org setups",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON instead of a report")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if shutil.which("gcloud") is None:
        print("gcloud not found on PATH", file=sys.stderr)
        return 2

    try:
        services = collect_services(args.project, args.region, args.gcloud_configuration)
        annotate_invoker(services, args.project, args.region, args.gcloud_configuration)
        for service in services:
            count_requests(service, args.project, args.days, args.gcloud_configuration)
        chains = collect_lb_chains(args.project, args.gcloud_configuration)
    except GcloudError as exc:
        print(f"audit could not run: {exc}", file=sys.stderr)
        return 2

    shared = find_shared_dependencies(services)

    if args.json:
        print(json.dumps(
            {
                "project": args.project,
                "services": [vars(s) for s in services],
                "load_balancer_chains": [vars(c) for c in chains],
                "shared_dependencies": [vars(d) for d in shared],
            },
            indent=2,
        ))
    else:
        report(services, chains, shared, args.days)

    return 1 if any(d.blocking for d in shared) else 0


if __name__ == "__main__":
    sys.exit(main())
