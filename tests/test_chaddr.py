# SPDX-FileCopyrightText: 2026 Lenik <lenik@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Unit tests for chaddr (unittest + meson test).

from __future__ import annotations

import sys
import unittest
from unittest.mock import patch

from chaddr.address import is_ipv4, is_ipv6, parse_address_set
from chaddr.i18n import TEXT_DOMAIN, init_i18n
from chaddr.profile import (
    AddrHistoryRecord,
    parse_addr_history_arg,
    parse_history_addr_args,
)
from chaddr.profile_lexer import parse_shell_words
from chaddr.config import get_last_profile, persist_last_profile
from chaddr.proxy import (
    ensure_boto_importable,
    host_needs_proxy,
    normalize_proxy_mode,
    requests_proxies,
)
from chaddr.public_ip import _pick_majority, fetch_public_ip
from chaddr.types.gcp_external_ip import (
    GcpExternalIpHandler,
    normalize_gcp_nic,
    parse_gcp_zone,
)


class AddressTests(unittest.TestCase):
    def test_is_ipv4(self) -> None:
        self.assertTrue(is_ipv4("203.0.113.10"))
        self.assertFalse(is_ipv4("2001:db8::1"))

    def test_is_ipv6(self) -> None:
        self.assertTrue(is_ipv6("2001:db8::1"))
        self.assertFalse(is_ipv6("203.0.113.10"))

    def test_parse_address_set(self) -> None:
        addrs = parse_address_set("203.0.113.10", "2001:db8::1")
        self.assertEqual(addrs.ipv4, "203.0.113.10")
        self.assertEqual(addrs.ipv6, "2001:db8::1")


class HistoryAddrTests(unittest.TestCase):
    def test_parse_history_addr_args(self) -> None:
        raw = '203.0.113.10 "2026-06-24 12:00:00" "2026-06-25 09:15:00"'
        records = parse_history_addr_args(parse_shell_words(raw))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].address, "203.0.113.10")
        self.assertEqual(records[0].insert_time, "2026-06-24 12:00:00")
        self.assertEqual(records[0].event_time, "2026-06-25 09:15:00")

    def test_format_line_quotes(self) -> None:
        record = AddrHistoryRecord(
            "198.51.100.4",
            insert_time="2026-06-24 12:00:00",
            event_time="2026-06-20 09:00:00",
        )
        self.assertEqual(
            record.format_line(),
            'history-addr: 198.51.100.4 "2026-06-24 12:00:00" "2026-06-20 09:00:00"',
        )

    def test_legacy_addr_history(self) -> None:
        records = parse_addr_history_arg("198.51.100.4 2026-06-24 12:00:00")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].insert_time, "2026-06-24 12:00:00")
        self.assertEqual(records[0].event_time, "")


class I18nTests(unittest.TestCase):
    def test_init_i18n_fallback(self) -> None:
        trans = init_i18n("")
        self.assertEqual(TEXT_DOMAIN, "chaddr")
        self.assertEqual(trans.gettext("Increase logging verbosity"), "Increase logging verbosity")


class PublicIpTests(unittest.TestCase):
    def test_pick_majority_unique(self) -> None:
        picked = _pick_majority(
            [
                ("a", "203.0.113.1"),
                ("b", "203.0.113.1"),
                ("c", "198.51.100.1"),
            ]
        )
        self.assertEqual(picked, ("203.0.113.1", "a+b"))

    def test_pick_majority_tie(self) -> None:
        self.assertIsNone(
            _pick_majority(
                [
                    ("a", "203.0.113.1"),
                    ("b", "198.51.100.1"),
                ]
            )
        )

    def test_pick_majority_empty(self) -> None:
        self.assertIsNone(_pick_majority([]))

    def test_fetch_majority_and_progress(self) -> None:
        progress_calls: list[tuple[int, int]] = []

        def fake_fetch(name: str, url: str, proxy, timeout: float, proxy_mode=None):
            mapping = {
                "aws-checkip": "203.0.113.10",
                "ipify": "203.0.113.10",
                "icanhazip": "203.0.113.10",
                "ident.me": "198.51.100.1",
            }
            if name not in mapping:
                raise RuntimeError("slow/fail")
            return name, mapping[name]

        with patch("chaddr.public_ip._fetch_from_provider", side_effect=fake_fetch):
            ip, source = fetch_public_ip(
                total_timeout=2.0,
                stagger=0.0,
                progress=lambda done, total: progress_calls.append((done, total)),
            )
        self.assertEqual(ip, "203.0.113.10")
        self.assertIn("aws-checkip", source)
        self.assertTrue(progress_calls)
        self.assertEqual(progress_calls[0][0], 0)
        self.assertEqual(progress_calls[-1][0], progress_calls[-1][1])

    def test_fetch_tie_raises(self) -> None:
        def fake_fetch(name: str, url: str, proxy, timeout: float, proxy_mode=None):
            if name in ("aws-checkip", "ipify"):
                return name, "203.0.113.1"
            if name in ("icanhazip", "ident.me"):
                return name, "198.51.100.1"
            raise RuntimeError("fail")

        with patch("chaddr.public_ip._fetch_from_provider", side_effect=fake_fetch):
            with self.assertRaises(RuntimeError) as ctx:
                fetch_public_ip(total_timeout=2.0, stagger=0.0)
        self.assertIn("consensus", str(ctx.exception).lower())


class ProxyModeTests(unittest.TestCase):
    def test_normalize_and_blocked_hosts(self) -> None:
        self.assertEqual(normalize_proxy_mode(None), "auto")
        self.assertEqual(normalize_proxy_mode("ALWAYS"), "always")
        self.assertTrue(host_needs_proxy("compute.googleapis.com", "auto"))
        self.assertTrue(host_needs_proxy("www.youtube.com", "auto"))
        self.assertFalse(host_needs_proxy("ecs.cn-hangzhou.aliyuncs.com", "auto"))
        self.assertTrue(host_needs_proxy("ecs.cn-hangzhou.aliyuncs.com", "always"))

    def test_requests_proxies_auto(self) -> None:
        proxy = "http://127.0.0.1:8118"
        self.assertIsNotNone(
            requests_proxies(proxy, "auto", host="compute.googleapis.com")
        )
        self.assertIsNone(requests_proxies(proxy, "auto", host="api.aliyun.com"))
        self.assertIsNotNone(requests_proxies(proxy, "always", host="api.aliyun.com"))


class LastProfileConfigTests(unittest.TestCase):
    def test_persist_and_read_last_profile(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chaddr.conf"
            path.write_text("{}\n", encoding="utf-8")
            self.assertIsNone(get_last_profile(path))
            persist_last_profile(path, "jp1")
            self.assertEqual(get_last_profile(path), "jp1")
            persist_last_profile(path, "")
            self.assertIsNone(get_last_profile(path))


class GcpExternalIpTests(unittest.TestCase):
    def test_parse_gcp_zone(self) -> None:
        self.assertEqual(parse_gcp_zone("asia-northeast1-b"), ("asia-northeast1-b", "asia-northeast1"))
        self.assertEqual(parse_gcp_zone("us-central1-a"), ("us-central1-a", "us-central1"))
        self.assertEqual(parse_gcp_zone("asia-northeast1"), ("", "asia-northeast1"))
        self.assertEqual(parse_gcp_zone(""), ("", ""))

    def test_normalize_gcp_nic(self) -> None:
        self.assertEqual(normalize_gcp_nic("nic0"), "nic0")
        self.assertEqual(normalize_gcp_nic("ens4"), "nic0")
        self.assertEqual(normalize_gcp_nic("ens5"), "nic1")
        self.assertEqual(normalize_gcp_nic(""), "")

    def test_bindings_for_reallocate_nic_vs_instance(self) -> None:
        import logging

        handler = GcpExternalIpHandler(
            config={"from_type": "gcp nic", "nic": "nic0"},
            options={},
            proxy=None,
            logger=logging.getLogger("test"),
        )
        bindings = [
            {"public_ip": "203.0.113.10", "network_interface_id": "nic0"},
            {"public_ip": "198.51.100.4", "network_interface_id": "nic0"},
        ]
        self.assertEqual(handler._bindings_for_reallocate(bindings), bindings)

        handler.config["from_type"] = "gcp"
        handler.config.pop("nic", None)
        from chaddr.address import SpareFromAddresses

        handler.set_spare_from_addresses(SpareFromAddresses(ipv4=["203.0.113.10"]))
        matched = handler._bindings_for_reallocate(bindings)
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["public_ip"], "203.0.113.10")

        handler.set_spare_from_addresses(SpareFromAddresses())
        self.assertEqual(handler._bindings_for_reallocate(bindings), [])

    def test_handler_registered(self) -> None:
        from chaddr.types import get_handler_class

        self.assertIs(get_handler_class("gcp external ip"), GcpExternalIpHandler)
        self.assertIs(get_handler_class("GCP External IP"), GcpExternalIpHandler)


class BotoImportShieldTests(unittest.TestCase):
    def test_stubs_broken_pyopenssl(self) -> None:
        key = "urllib3.contrib.pyopenssl"
        saved = sys.modules.get(key)
        sys.modules.pop(key, None)
        real_import = __import__

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "OpenSSL" or name.startswith("OpenSSL."):
                raise AttributeError("module 'lib' has no attribute 'GEN_EMAIL'")
            return real_import(name, globals, locals, fromlist, level)

        try:
            with patch("builtins.__import__", side_effect=fake_import):
                ensure_boto_importable()
            self.assertIn(key, sys.modules)
            self.assertFalse(hasattr(sys.modules[key], "orig_util_SSLContext"))
        finally:
            if saved is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = saved


if __name__ == "__main__":
    unittest.main()
