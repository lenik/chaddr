# chaddr

Change or reallocate IP addresses defined in profile files. chaddr coordinates
AWS/Aliyun Elastic IPs, GCP external IPs, Namecheap registered nameservers,
`/etc/hosts` (and similar files), BIND zone databases, and OpenWrt Shadowsocks
remote servers from a single profile.

Homepage: https://github.com/lenik/chaddr

## Features

- **GUI** — unified Addresses panel with multi-select apply, progressive address
  loading, stop control, per-profile logging/diagnostics tabs
- **CLI** — `--diagnose`, `--renew`, `--apply`, and `-A`/`--addresses` to list
  candidate addresses with source labels
- **Profiles** — declarative multi-resource definitions under `~/.config/chaddr/profile/`
- **Config** — JSON file for API keys, proxy, and cached client IP
- **Elevation** — GUI prompts via `pkexec`, `gksudo`, or `kdesudo` when writing
  protected files

## Requirements

- Python 3.11+
- wxPython 4.2+ (GUI)
- boto3, requests, PySocks, paramiko (for `type: router`); google-auth only if using GCP ADC

On Debian/Ubuntu you can install dependencies with:

```bash
sudo apt install python3 python3-wxgtk4.0 python3-boto3 python3-requests python3-socks python3-paramiko
```

For privileged writes, install at least one of: `policykit-1` (`pkexec`),
`gksudo`, or `kde-cli-tools` (`kdesudo`).

## Quick start

```bash
mkdir -p ~/.config/chaddr
cp chaddr.conf.template ~/.config/chaddr/chaddr.conf
# edit ~/.config/chaddr/chaddr.conf with your API credentials

mkdir -p ~/.config/chaddr/profile
cp profile/example ~/.config/chaddr/profile/   # example profile

python3 -m chaddr --diagnose -v example   # needs PYTHONPATH=build/pythonpath
# after meson setup + ninja:
./build/chaddr -h
LANG=zh_CN.UTF-8 ./build/chaddr -h
```

For a git checkout, profiles in `./profile/` are copied into `~/.config/chaddr/profile/` on first run when that directory is empty. Override the location with `CHADDR_PROFILE_DIR`.

Or after installation:

```bash
chaddr --diagnose example
chaddr
```

The Debian package installs `/usr/bin/chaddr` and example profiles under `/usr/share/chaddr/profile/`. On first run, empty `~/.config/chaddr/profile/` is seeded from those examples.

## Configuration

Copy `chaddr.conf.template` to `chaddr.conf` in the project directory or to
`~/.config/chaddr/chaddr.conf`.

| Key | Purpose |
|-----|---------|
| `proxy` | HTTP/SOCKS proxy URL |
| `proxy_mode` | `auto` (default: only blocked hosts like Google) or `always` |
| `aws_access_key_id`, `aws_secret_access_key` | AWS credentials |
| `namecheap_api_key`, `namecheap_username`, `namecheap_password` | Namecheap API and portal |
| `namecheap_whitelist` | `disabled` (default) or `portal` |
| `client_ip`, `client_ip_expire` | Cached public IP (auto-detected, 1h TTL) |
| `aliyun_access_key_id`, `aliyun_access_key_secret` | Aliyun credentials |
| `gcp_project`, `gcp_credentials` | GCP project id; optional SA JSON (else ADC / `gcloud auth login`) |
| `last_profile` | Last GUI profile selection (restored on restart) |

Pass `-c /path/to/chaddr.conf` or set credentials via profile `# option --key`
comments.

## Profiles

Profiles are plain-text files in `~/.config/chaddr/profile/` by default. Example profiles ship in the git `profile/` directory and, when packaged, in `/usr/share/chaddr/profile/`. Example `~/.config/chaddr/profile/example`:

```
description: Example relay
version: 1
history-addr: 198.51.100.4 "2026-06-24 12:00:00"
history-addr: 2001:db8::1 "2026-06-24 12:00:00"

from: resolve
resolve: relay.example.com

type: aws elastic ip
region: us-east-1

type: aliyun elastic ip
region: cn-hangzhou

type: gcp external ip
region: asia-northeast1-b

type: registered nameserver
api: namecheap
ns: ns1.example.com, ns2.example.com

type: hosts file
path: /etc/hosts

type: zone file
path: /var/cache/bind/db.example.com

type: file
path: /etc/apt/sources.list.d/example.sources

type: router
optional: true
system: openwrt
user: root
password: secret
config: shadowsocks remote server
```

Supported `type` values:

| Type | Action |
|------|--------|
| `aws elastic ip` | Diagnose, renew (reallocate EIP) |
| `aliyun elastic ip` | Diagnose, renew |
| `gcp external ip` | Diagnose, renew (replace GCE external IP) |
| `registered nameserver` | Diagnose, apply (Namecheap glue NS by `ns:` name) |
| `hosts file` | Diagnose, apply (replace old IP in file) |
| `zone file` | Diagnose, apply (replace A record IP) |
| `file` | Diagnose, apply (replace IP literals in plain text) |
| `router` | Diagnose, apply (OpenWrt Shadowsocks remote server via SSH) |

Add `optional: true` on any `type:` block to list it in the GUI Instructions tab
deselected by default (CLI still runs it unless filtered).

Use `from: resolve` with `resolve: hostname` to discover current addresses.
Optional `from: ec2 nic` / `from: aliyun nic` (with `nic:` ENI id),
`from: gcp nic` (with `nic:` `nic0`/`nic1` — Compute API name, not guest `ens4`),
or `from: ec2` / `from: aliyun` / `from: gcp` (aliases: `… instance`, with
`instance:` ID) read public IPv4 from the matching cloud resource block.
Prefer NIC scope when an instance has multiple NICs. Instance-scope renew only
updates public IPs that also appear in `history-addr` / `addr-history` (or GUI spare/old-ip).
Renew keeps each EIP on the same private address slot (primary or secondary).
GUI address sources are labeled `ec2`, `ec2 nic`, `aliyun`, `aliyun nic`, `gcp`, `gcp nic`.
A profile may contain multiple `from:` blocks; each contributes candidate
addresses.

Optional header fields before the first `from:` / `type:` block include `description:`,
`version:`, and `history-addr:` (one address per line with quoted insert/event times).
Legacy `addr-history:` is still read and rewritten as `history-addr:` on save.
Lines may continue on the next line with a trailing `\`.
`history-addr` works like `--old-ip` when matching old IPs in hosts files, zone
files, and plain `file` entries.
The GUI History tab edits this list; CLI/GUI spare “from” addresses also help
locate old IPs in editable files.

## CLI usage

```
chaddr [OPTIONS] [PROFILE...]
```

| Option | Description |
|--------|-------------|
| `-c`, `--config FILE` | JSON config file |
| `--proxy URL` | Proxy for API calls |
| `--diagnose` | Run checks only |
| `-A`, `--addresses` | List candidate addresses with source labels (history, resolve, ec2 nic, …) |
| `--renew` | Reallocate elastic IPs |
| `--apply IP` | Manual apply (IPv4 or IPv6) |
| `--apply-ipv4`, `--apply-ipv6` | Manual apply by family |
| `--old-ip IP` | Old IP when auto-detection fails |
| `-v`, `--verbose` | More logging (repeat for debug) |
| `--no-gui` | Force CLI mode |

Examples:

```bash
chaddr --diagnose -v example
chaddr -A example
chaddr --apply 203.0.113.10 --old-ip 198.51.100.4 example
chaddr --renew example
```

## GUI usage

- **Addresses** — single list with sources (`history`, `resolve`, `ec2`,
  `ec2 nic`, `manual`, …); multi-select at most one IPv4 and one IPv6 for Apply; loads
  progressively when a profile is selected (status-bar progress and stop)
- **Diagnose** — check all resources; when an address is selected in the
  Addresses list it is the diagnose target (“address to be used”); opens the
  right pane on the Diagnostics tab
- **History** — edit profile `history-addr` entries (insert/event times); Save
  rewrites the profile header (migrates legacy `addr-history`)
- **Renew** — reallocate elastic IPs where supported; appends new IPs to profile
  `history-addr`
- **Apply** — write selected addresses to manual resource types (single profile);
  opens the Logging tab for the profile; verbose per-handler logging
- **File → Browse…** — switch to another profile directory
- **View → Right Pane** (`Ctrl+H`) — toggle logging/diagnostics notebook

The profile list title shows the active directory, for example `Profile: ~/.config/chaddr/profile/`.

## Shell completion

After installation, bash completion is registered automatically. For a git
checkout:

```bash
source completion/chaddr
```

Set `CHADDR_PROFILE_DIR` to override the profile directory (default:
`~/.config/chaddr/profile/`).

## Building and installing

Meson configures install paths and writes `src/buildconfig.py` at build time
(installed as `chaddr/buildconfig.py`). Sources live in flat `src/`; the
uninstalled launcher uses `build/pythonpath/chaddr` → `src`.
(`PROFILE_DIR`, `DOC_DIR`, `SYSCONFDIR`, `VERSION`, etc.).

```bash
meson setup build
meson compile -C build
sudo meson install -C build

# Live debug: symlink /usr/bin/chaddr and the Python package at this build tree
sudo ninja -C build install-debug
```

Useful options (see `meson configure build/`):

| Option | Default |
|--------|---------|
| `--prefix` | `/usr/local` |
| (computed) `pkgdatadir` | `datadir/chaddr` |
| `-Dprofile_dir=` | `pkgdatadir/profile` |
| `-Ddoc_dir=` | `datadir/doc/chaddr/examples` |
| `-Dbashcompletiondir=` | `datadir/bash-completion/completions` |

Version comes from `scripts/git-version` (same rules as `git describe`).

## Building a Debian package

```bash
sudo apt install debhelper meson ninja-build python3-all bash-completion
dpkg-buildpackage -us -uc -b
```

Install the resulting `.deb` with `sudo dpkg -i ../chaddr_*.deb`. This installs
the `chaddr` command to `/usr/bin/chaddr`, bash completion, the man page, and
example profiles under `/usr/share/chaddr/profile/`.

## Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
CHADDR_PROFILE_DIR=./profile ./build/chaddr   # optional: use checkout profiles
./build/chaddr
```

Or install from a Meson build tree:

```bash
meson setup build --prefix=$HOME/.local
meson install -C build
```

## License

Copyright (C) 2026 Lenik <chaddr@bodz.net>

This program is free software: you can redistribute it and/or modify it under
the terms of the **GNU Affero General Public License v3.0 or later** (AGPL-3.0).
See [LICENSE](LICENSE) for the full license text.

The upstream `LICENSE` file also includes a **supplemental anti-AI-training
restriction** for this project. If that supplement is held unenforceable, it is
severed and the AGPL continues to apply.
