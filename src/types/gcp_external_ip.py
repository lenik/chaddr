"""GCP external IP handler (diagnose + renew via Compute Engine REST)."""

from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from chaddr.proxy import normalize_proxy_mode, requests_proxies
from chaddr.types.base import (
    AddressTypeHandler,
    DiagnoseItem,
    DiagnoseResult,
    ReallocateResult,
    is_ipv4,
)

# Guest OS names (virtio) → Compute API NIC names. Profiles should prefer nic0/nic1.
_GUEST_NIC_ALIASES = {
    "ens4": "nic0",
    "ens5": "nic1",
    "ens6": "nic2",
    "eth0": "nic0",
    "eth1": "nic1",
}

# GCE zones are ``{region}-{letter}`` (e.g. asia-northeast1-b); region keeps the digit.
_ZONE_RE = re.compile(r"^(.+)-([a-z])$")
_COMPUTE_SCOPE = "https://www.googleapis.com/auth/compute"
_COMPUTE_BASE = "https://compute.googleapis.com/compute/v1"


def parse_gcp_zone(value: str) -> tuple[str, str]:
    """Return (zone, region) from a zone id or region id.

    ``asia-northeast1-b`` → (``asia-northeast1-b``, ``asia-northeast1``).
    A bare region (no trailing ``-a``/``-b`` zone letter) returns ``("", region)``.
    """
    text = (value or "").strip()
    if not text:
        return "", ""
    match = _ZONE_RE.fullmatch(text)
    if match:
        return text, match.group(1)
    return "", text


def normalize_gcp_nic(name: str) -> str:
    """Map guest OS NIC names to Compute API names when needed."""
    raw = (name or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    return _GUEST_NIC_ALIASES.get(lower, raw)


class GcpExternalIpHandler(AddressTypeHandler):
    type_name = "gcp external ip"
    supports_manual_edit = False
    supports_reallocate = True

    def _project(self) -> str:
        return (
            self.config.get("project")
            or self.config.get("gcp_project")
            or self.options.get("gcp_project")
            or ""
        ).strip()

    def _zone_raw(self) -> str:
        return (
            self.config.get("zone")
            or self.config.get("region")
            or ""
        ).strip()

    def _resolve_zone_region(self) -> tuple[str, str]:
        return parse_gcp_zone(self._zone_raw())

    def _nic_name(self) -> str:
        raw = (
            self.config.get("nic")
            or self.config.get("eni")
            or self.config.get("network_interface")
            or self.config.get("network_interface_id")
            or ""
        ).strip()
        normalized = normalize_gcp_nic(raw)
        if raw and normalized != raw:
            self.logger.info(
                "GCP nic %r is a guest OS name; using Compute API name %r",
                raw,
                normalized,
            )
        return normalized

    def _instance_id(self) -> str:
        return (self.config.get("instance") or self.config.get("instance_id") or "").strip()

    def _scope_label(self) -> str:
        from chaddr.profile import canonical_from_type_label

        explicit = (self.config.get("from_type") or "").strip()
        if explicit:
            return canonical_from_type_label(explicit)
        if self._nic_name():
            return "gcp nic"
        return "gcp"

    def _is_nic_scope(self) -> bool:
        label = self._scope_label()
        return label.endswith(" nic") or bool(self._nic_name())

    def _credentials_path(self) -> str:
        return (
            self.options.get("gcp_credentials")
            or self.config.get("gcp_credentials")
            or ""
        ).strip()

    def _api_key(self) -> str:
        return (self.options.get("gcp_api_key") or self.config.get("gcp_api_key") or "").strip()

    def _proxy_mode(self) -> str:
        return normalize_proxy_mode(self.options.get("proxy_mode"))

    def _gcloud_cli_credentials(self, _scopes: list[str]):
        """Reuse ``gcloud auth login`` via ``gcloud auth print-access-token``."""
        import shutil
        import subprocess

        from google.auth.credentials import Credentials as _BaseCredentials
        from google.oauth2.credentials import Credentials

        if not shutil.which("gcloud"):
            raise RuntimeError("gcloud not found on PATH")

        env = os.environ.copy()
        proxies = requests_proxies(
            self.proxy,
            self._proxy_mode(),
            host="oauth2.googleapis.com",
        )
        if proxies:
            env.setdefault("https_proxy", proxies["https"])
            env.setdefault("HTTPS_PROXY", proxies["https"])
            env.setdefault("http_proxy", proxies["http"])
            env.setdefault("HTTP_PROXY", proxies["http"])

        def _print_token() -> str:
            try:
                return subprocess.check_output(
                    ["gcloud", "auth", "print-access-token"],
                    text=True,
                    stderr=subprocess.PIPE,
                    env=env,
                    timeout=60,
                ).strip()
            except subprocess.CalledProcessError as exc:
                err = (exc.stderr or exc.stdout or str(exc)).strip()
                raise RuntimeError(
                    "gcloud auth print-access-token failed "
                    f"(run: gcloud auth login): {err}"
                ) from exc

        class _GcloudCliCredentials(Credentials):
            def refresh(self, request):  # noqa: ARG002 — match google-auth API
                self.token = _print_token()
                self.expiry = None

        token = _print_token()
        credentials: _BaseCredentials = _GcloudCliCredentials(token=token)
        project = self._project()
        if not project:
            try:
                project = subprocess.check_output(
                    ["gcloud", "config", "get-value", "project"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    timeout=30,
                ).strip()
            except Exception:
                project = ""
            if project and project != "(unset)":
                self.config["project"] = project
        if self._project() and hasattr(credentials, "with_quota_project"):
            credentials = credentials.with_quota_project(self._project())
        return credentials

    def _session(self) -> requests.Session:
        """OAuth session: optional SA JSON, else ADC, else ``gcloud auth login``.

        Compute Engine does not accept Google API keys (AIza…); those cannot
        assert a principal. ``gcp_credentials`` is optional when gcloud/ADC works.
        """
        try:
            import google.auth as google_auth
            from google.auth.transport.requests import AuthorizedSession, Request
            from google.oauth2 import service_account
        except ImportError as exc:
            raise RuntimeError(
                "python3-google-auth is required for GCP "
                "(apt install python3-google-auth)"
            ) from exc

        scopes = [_COMPUTE_SCOPE]
        creds_path = self._credentials_path()
        credentials = None
        errors: list[str] = []

        if creds_path:
            path = Path(creds_path).expanduser()
            if not path.is_file():
                raise RuntimeError(f"GCP credentials file not found: {path}")
            credentials = service_account.Credentials.from_service_account_file(
                str(path),
                scopes=scopes,
            )
            project = None
            try:
                import json as _json

                project = (_json.loads(path.read_text(encoding="utf-8")) or {}).get("project_id")
            except Exception:
                project = None
            if not self._project() and project:
                self.config["project"] = str(project)
        else:
            try:
                credentials, project = google_auth.default(scopes=scopes)
                if not self._project() and project:
                    self.config["project"] = project
            except Exception as exc:
                errors.append(f"ADC: {exc}")
                try:
                    credentials = self._gcloud_cli_credentials(scopes)
                except Exception as gcloud_exc:
                    errors.append(f"gcloud: {gcloud_exc}")
                    hint = (
                        "Set gcp_credentials to a service-account JSON, or run "
                        "`gcloud auth login` (and optionally "
                        "`gcloud auth application-default login`)."
                    )
                    if self._api_key():
                        hint += " Note: gcp_api_key alone is not accepted by Compute Engine."
                    raise RuntimeError(
                        "GCP credentials not available (" + "; ".join(errors) + "). " + hint
                    ) from gcloud_exc

        if not credentials.valid:
            credentials.refresh(Request())
        session = AuthorizedSession(credentials)
        proxies = requests_proxies(
            self.proxy,
            self._proxy_mode(),
            host="compute.googleapis.com",
        )
        if proxies:
            session.proxies.update(proxies)
        return session

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        session: requests.Session | None = None,
    ) -> dict[str, Any]:
        sess = session or self._session()
        url = f"{_COMPUTE_BASE}/{path.lstrip('/')}"
        response = sess.request(
            method,
            url,
            params=params,
            json=body,
            timeout=60,
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code >= 400:
            message = ""
            if isinstance(payload, dict):
                err = payload.get("error") or {}
                message = err.get("message") or str(payload)
            raise RuntimeError(message or f"GCP API HTTP {response.status_code}")
        if not isinstance(payload, dict):
            raise RuntimeError(f"GCP API returned non-JSON for {method} {path}")
        return payload

    def _wait_operation(
        self,
        project: str,
        operation: dict[str, Any],
        *,
        session: requests.Session,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        name = operation.get("name") or ""
        if not name:
            return operation
        zone_url = operation.get("zone") or ""
        region_url = operation.get("region") or ""
        if zone_url:
            zone = zone_url.rstrip("/").split("/")[-1]
            path = f"projects/{quote(project, safe='')}/zones/{quote(zone, safe='')}/operations/{quote(name, safe='')}"
        elif region_url:
            region = region_url.rstrip("/").split("/")[-1]
            path = f"projects/{quote(project, safe='')}/regions/{quote(region, safe='')}/operations/{quote(name, safe='')}"
        else:
            path = f"projects/{quote(project, safe='')}/global/operations/{quote(name, safe='')}"

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            payload = self._request("GET", path, session=session)
            status = (payload.get("status") or "").upper()
            if status == "DONE":
                errors = (payload.get("error") or {}).get("errors") or []
                if errors:
                    detail = "; ".join(
                        err.get("message") or err.get("code") or str(err) for err in errors
                    )
                    raise RuntimeError(f"GCP operation failed: {detail}")
                return payload
            time.sleep(1.5)
        raise RuntimeError(f"GCP operation timed out: {name}")

    @staticmethod
    def _instance_name(instance: dict) -> str:
        return instance.get("name") or (instance.get("id") and str(instance["id"])) or ""

    def _bindings_from_iface(
        self,
        iface: dict,
        *,
        instance_name: str,
        zone: str,
    ) -> list[dict]:
        nic = iface.get("name") or ""
        private_ip = iface.get("networkIP") or ""
        bindings: list[dict] = []
        for access in iface.get("accessConfigs") or []:
            pub = access.get("natIP") or ""
            if not is_ipv4(pub):
                continue
            bindings.append(
                {
                    "instance_id": instance_name,
                    "zone": zone,
                    "network_interface_id": nic,
                    "private_ip": private_ip,
                    "public_ip": pub,
                    "access_config_name": access.get("name") or "External NAT",
                    "primary_private": True,
                }
            )
        return bindings

    def _bindings_from_instance(self, instance: dict, *, zone: str, nic_filter: str = "") -> list[dict]:
        name = self._instance_name(instance)
        bindings: list[dict] = []
        for iface in instance.get("networkInterfaces") or []:
            if nic_filter and (iface.get("name") or "") != nic_filter:
                continue
            bindings.extend(self._bindings_from_iface(iface, instance_name=name, zone=zone))
        return bindings

    def _get_instance(
        self,
        project: str,
        zone: str,
        instance: str,
        *,
        session: requests.Session,
    ) -> dict:
        path = (
            f"projects/{quote(project, safe='')}/zones/{quote(zone, safe='')}"
            f"/instances/{quote(instance, safe='')}"
        )
        return self._request("GET", path, session=session)

    def _list_running_instances(
        self,
        project: str,
        zone: str,
        *,
        session: requests.Session,
    ) -> list[dict]:
        path = f"projects/{quote(project, safe='')}/zones/{quote(zone, safe='')}/instances"
        payload = self._request(
            "GET",
            path,
            params={"filter": '(status = "RUNNING")'},
            session=session,
        )
        return list(payload.get("items") or [])

    def _find_bindings(self, *, session: requests.Session) -> list[dict]:
        project = self._project()
        zone, _region = self._resolve_zone_region()
        if not project:
            raise RuntimeError("GCP project not configured (gcp_project / project:)")
        if not zone:
            raise RuntimeError(
                'GCP zone missing; set region: to a zone id like "asia-northeast1-b"'
            )

        nic = self._nic_name()
        instance_id = self._instance_id()
        if instance_id:
            instance = self._get_instance(project, zone, instance_id, session=session)
            return self._bindings_from_instance(instance, zone=zone, nic_filter=nic)

        self.logger.info("Searching running instances in zone %s", zone)
        for instance in self._list_running_instances(project, zone, session=session):
            found = self._bindings_from_instance(instance, zone=zone, nic_filter=nic)
            if found:
                return found
        return []

    def diagnose(self) -> DiagnoseResult:
        items: list[DiagnoseItem] = []
        addresses: list[str] = []

        project = self._project()
        zone, region = self._resolve_zone_region()
        if not zone and not region:
            items.append(
                DiagnoseItem(
                    "region",
                    False,
                    "missing zone/region in profile",
                    'Add a line like "region: asia-northeast1-b" (GCE zone id).',
                )
            )
            return DiagnoseResult(self.type_name, "zone not configured", False, items, addresses)

        if not zone:
            items.append(
                DiagnoseItem(
                    "region",
                    False,
                    f"{region} looks like a region; GCE needs a zone (e.g. {region}-b)",
                    'Set region: to a full zone id such as "asia-northeast1-b".',
                )
            )
            return DiagnoseResult(self.type_name, "zone not configured", False, items, addresses)

        items.append(DiagnoseItem("region", True, f"{zone} (region {region})"))

        if not project:
            try:
                self._session()
                project = self._project()
            except Exception:
                pass
        if not project:
            items.append(
                DiagnoseItem(
                    "project",
                    False,
                    "missing GCP project",
                    "Set gcp_project in chaddr.conf or project: in the profile.",
                )
            )
            return DiagnoseResult(self.type_name, "project not configured", False, items, addresses)
        items.append(DiagnoseItem("project", True, project))

        try:
            session = self._session()
            # Lightweight API probe: get the zone resource.
            self._request(
                "GET",
                f"projects/{quote(project, safe='')}/zones/{quote(zone, safe='')}",
                session=session,
            )
            items.append(DiagnoseItem("gcp api", True, f"connected to {zone}"))
        except Exception as exc:
            detail = str(exc)
            guidance = (
                "Use gcloud auth login, or set gcp_credentials to a service-account JSON; "
                "check project/zone/proxy."
            )
            if "google-auth" in detail.lower() or "google.auth" in detail.lower():
                guidance = "Install python3-google-auth, then run gcloud auth login or set gcp_credentials."
            items.append(DiagnoseItem("gcp api", False, detail, guidance))
            return DiagnoseResult(self.type_name, "GCP API unavailable", False, items, addresses)

        nic = self._nic_name()
        instance_id = self._instance_id()
        scope_label = self._scope_label()
        try:
            bindings = self._find_bindings(session=session)
            if bindings:
                for binding in bindings:
                    addresses.append(binding["public_ip"])
                summary_ips = ", ".join(binding["public_ip"] for binding in bindings)
                if self._is_nic_scope() and nic:
                    detail = f"{nic} public IP {summary_ips}"
                    if bindings[0].get("instance_id"):
                        detail = f"{bindings[0]['instance_id']} {detail}"
                else:
                    detail = f"{bindings[0]['instance_id']} public IP {summary_ips}"
                items.append(DiagnoseItem(scope_label, True, detail))
            else:
                if nic:
                    guidance = "Attach an external IP access config to this network interface."
                    detail = f"no public IPv4 on NIC {nic}"
                elif instance_id:
                    guidance = "Attach an external IP to the instance network interface."
                    detail = f"no public IPv4 on instance {instance_id}"
                else:
                    guidance = "Start a GCE instance in this zone with an external IP."
                    detail = "no running instance with public IPv4 found"
                items.append(DiagnoseItem(scope_label, False, detail, guidance))
        except Exception as exc:
            items.append(
                DiagnoseItem(
                    f"{scope_label} lookup",
                    False,
                    str(exc),
                    "Verify Compute permissions: compute.instances.get/list, "
                    "compute.instances.deleteAccessConfig, compute.instances.addAccessConfig.",
                )
            )

        ok = all(item.ok for item in items)
        return DiagnoseResult(self.type_name, "ready" if ok else "issues found", ok, items, addresses)

    def _effective_spare(self):
        from chaddr.address import SpareFromAddresses

        if self._spare_from_addresses and not self._spare_from_addresses.is_empty():
            return self._spare_from_addresses
        if self._source_addresses and not self._source_addresses.is_empty():
            return SpareFromAddresses.from_address_sets(self._source_addresses)
        return SpareFromAddresses()

    def _bindings_for_reallocate(self, bindings: list[dict]) -> list[dict]:
        if self._is_nic_scope():
            return bindings
        spare = self._effective_spare()
        history_ips = {ip for ip in spare.ipv4 if is_ipv4(ip)}
        if not history_ips:
            self.logger.warning(
                "gcp instance renew: no addr-history/spare IPs; refusing to touch all public IPs"
            )
            return []
        matched = [binding for binding in bindings if binding.get("public_ip") in history_ips]
        skipped = [
            binding["public_ip"]
            for binding in bindings
            if binding.get("public_ip") not in history_ips
        ]
        if skipped:
            self.logger.info(
                "gcp instance renew: skipping public IP(s) not in history: %s",
                ", ".join(skipped),
            )
        if matched:
            self.logger.info(
                "gcp instance renew: history-matched public IP(s): %s",
                ", ".join(binding["public_ip"] for binding in matched),
            )
        return matched

    def _find_address_by_ip(
        self,
        project: str,
        region: str,
        public_ip: str,
        *,
        session: requests.Session,
    ) -> dict | None:
        path = f"projects/{quote(project, safe='')}/regions/{quote(region, safe='')}/addresses"
        payload = self._request(
            "GET",
            path,
            params={"filter": f'(address = "{public_ip}")'},
            session=session,
        )
        items = payload.get("items") or []
        return items[0] if items else None

    def _insert_address(
        self,
        project: str,
        region: str,
        *,
        session: requests.Session,
    ) -> tuple[str, str]:
        name = f"chaddr-{uuid.uuid4().hex[:12]}"
        path = f"projects/{quote(project, safe='')}/regions/{quote(region, safe='')}/addresses"
        op = self._request(
            "POST",
            path,
            body={"name": name, "addressType": "EXTERNAL"},
            session=session,
        )
        self._wait_operation(project, op, session=session)
        addr = self._request(
            "GET",
            f"{path}/{quote(name, safe='')}",
            session=session,
        )
        ip = addr.get("address") or ""
        if not is_ipv4(ip):
            raise RuntimeError("addresses.insert returned invalid IP")
        return name, ip

    def _delete_address(
        self,
        project: str,
        region: str,
        address_name: str,
        *,
        session: requests.Session,
    ) -> None:
        path = (
            f"projects/{quote(project, safe='')}/regions/{quote(region, safe='')}"
            f"/addresses/{quote(address_name, safe='')}"
        )
        op = self._request("DELETE", path, session=session)
        self._wait_operation(project, op, session=session)

    def _delete_access_config(
        self,
        project: str,
        zone: str,
        instance: str,
        *,
        nic: str,
        access_config_name: str,
        session: requests.Session,
    ) -> None:
        path = (
            f"projects/{quote(project, safe='')}/zones/{quote(zone, safe='')}"
            f"/instances/{quote(instance, safe='')}/deleteAccessConfig"
        )
        op = self._request(
            "POST",
            path,
            params={
                "networkInterface": nic,
                "accessConfigName": access_config_name,
            },
            session=session,
        )
        self._wait_operation(project, op, session=session)

    def _add_access_config(
        self,
        project: str,
        zone: str,
        instance: str,
        *,
        nic: str,
        access_config_name: str,
        nat_ip: str | None,
        session: requests.Session,
    ) -> str:
        path = (
            f"projects/{quote(project, safe='')}/zones/{quote(zone, safe='')}"
            f"/instances/{quote(instance, safe='')}/addAccessConfig"
        )
        body: dict[str, Any] = {
            "type": "ONE_TO_ONE_NAT",
            "name": access_config_name or "External NAT",
        }
        if nat_ip:
            body["natIP"] = nat_ip
        op = self._request(
            "POST",
            path,
            params={"networkInterface": nic},
            body=body,
            session=session,
        )
        self._wait_operation(project, op, session=session)
        refreshed = self._get_instance(project, zone, instance, session=session)
        for iface in refreshed.get("networkInterfaces") or []:
            if (iface.get("name") or "") != nic:
                continue
            for access in iface.get("accessConfigs") or []:
                pub = access.get("natIP") or ""
                if is_ipv4(pub):
                    return pub
        raise RuntimeError("addAccessConfig succeeded but no external IP found")

    def _reallocate_binding(
        self,
        binding: dict,
        *,
        project: str,
        region: str,
        session: requests.Session,
        fraction: float,
    ) -> str:
        instance = binding["instance_id"]
        zone = binding["zone"]
        nic = binding["network_interface_id"]
        old_ip = binding["public_ip"]
        access_name = binding.get("access_config_name") or "External NAT"

        static = self._find_address_by_ip(project, region, old_ip, session=session)
        if static:
            old_name = static.get("name") or ""
            self.report_progress(fraction, f"Reserving new static external IP in {region}")
            new_name, new_ip = self._insert_address(project, region, session=session)
            self.report_progress(
                min(fraction + 0.05, 0.9),
                f"Replacing access config on {instance}/{nic}",
            )
            self._delete_access_config(
                project,
                zone,
                instance,
                nic=nic,
                access_config_name=access_name,
                session=session,
            )
            assigned = self._add_access_config(
                project,
                zone,
                instance,
                nic=nic,
                access_config_name=access_name,
                nat_ip=new_ip,
                session=session,
            )
            if old_name:
                try:
                    self.report_progress(min(fraction + 0.08, 0.95), f"Releasing static address {old_name}")
                    self._delete_address(project, region, old_name, session=session)
                except Exception as exc:
                    self.logger.warning("Release static address %s failed: %s", old_name, exc)
            return assigned

        self.report_progress(
            fraction,
            f"Rotating ephemeral external IP on {instance}/{nic}",
        )
        self._delete_access_config(
            project,
            zone,
            instance,
            nic=nic,
            access_config_name=access_name,
            session=session,
        )
        return self._add_access_config(
            project,
            zone,
            instance,
            nic=nic,
            access_config_name=access_name,
            nat_ip=None,
            session=session,
        )

    def reallocate(self) -> ReallocateResult:
        project = self._project()
        zone, region = self._resolve_zone_region()
        if not zone:
            return ReallocateResult(
                False,
                message='zone not configured; set region: to a zone like "asia-northeast1-b"',
            )
        if not project:
            try:
                self._session()
                project = self._project()
            except Exception as exc:
                return ReallocateResult(False, message=str(exc))
        if not project:
            return ReallocateResult(False, message="GCP project not configured")

        session = self._session()
        bindings = self._find_bindings(session=session)
        if not bindings:
            nic = self._nic_name()
            if nic:
                return ReallocateResult(False, message=f"no public IPv4 on NIC {nic}")
            instance_id = self._instance_id()
            if instance_id:
                return ReallocateResult(False, message=f"no public IPv4 on instance {instance_id}")
            return ReallocateResult(False, message="no running instance with public IPv4 found")

        bindings = self._bindings_for_reallocate(bindings)
        if not bindings:
            return ReallocateResult(
                False,
                message=(
                    "no public IPs match addr-history/spare; "
                    "add the IP to addr-history or use from: gcp nic"
                ),
            )

        old_ips = [binding["public_ip"] for binding in bindings]
        new_ips: list[str] = []
        total = len(bindings)
        for index, binding in enumerate(bindings):
            fraction = 0.2 + 0.7 * (index / max(total, 1))
            new_ip = self._reallocate_binding(
                binding,
                project=project,
                region=region,
                session=session,
                fraction=fraction,
            )
            new_ips.append(new_ip)

        old_ip = old_ips[0]
        new_ip = new_ips[0]
        message = ", ".join(f"{old} -> {new}" for old, new in zip(old_ips, new_ips))
        self.report_progress(1.0, f"Reallocated {message}")
        return ReallocateResult(True, old_ip=old_ip, new_ip=new_ip, message=message)
