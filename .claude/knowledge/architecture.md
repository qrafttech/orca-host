# Architecture

A host is three layers, each usable without the one above it:

1. **The image**: Orca, Claude Code and the tools a session needs. Runs on any Docker host.
2. **The stack**, `compose.yaml`: the image plus Tailscale. Runs on any Linux Docker host with `/dev/net/tun`.
3. **The VM**: Debian, brought up by Terraform and turned into a machine running the stack by one script, `host/first-boot.sh.tftpl`. The script is the same on every provider; only the Terraform root differs, `terraform/gcp/` or `terraform/ovh/`.

```
laptop / phone ──tailnet──▶ VM (Debian)
                             ├─ data disk /var/lib/orca, kept across rebuilds
                             │    home/       /home/orca: checkouts, ~/.claude, Orca state; on OVH, a copy of it
                             │    tailscale/  the node identity: same tailnet IP after a rebuild
                             │    env         the env file, rendered from .env.tpl and 1Password
                             │    op-token    the 1Password service-account token
                             └─ the stack
                                  ├─ tailscale   host network, /dev/net/tun
                                  └─ orca-host   host network, `orca serve`, the VM's Docker socket
                                       └─ project stacks, started from Orca terminals, run next to it on the VM's Docker
```

## 1. The image

| Tool | Why it's there |
|---|---|
| `orca serve` | the server; unpacked from Orca's AppImage at build time (no FUSE in a container). Follows Orca's latest release: the apps update themselves and refuse an older server |
| `claude` | the native binary, checksum-verified, auto-updater off: the image is the version |
| `gh`, `git`, `ssh` | `git` authenticates through `gh`, so `GH_TOKEN` is the only GitHub credential, unless git goes over SSH (below) |
| Docker CLI, compose, buildx | a project's stack runs on the VM's Docker; buildx so compose labels the images it builds, which the worktree sweep relies on |
| `op` | the host's secrets are 1Password items |
| `ruby`, `python3`, `node` | a project's Claude Code hooks run next to `claude`, not in the project's containers |

`node` (with `npm`) is the official build of the Active LTS line, not Debian's `nodejs`: Debian 13 ships node 20, out of upstream support since April 2026 and frozen there until Debian 14, while the official build follows the LTS lines, bumped by Renovate. Not for TLS: Debian's node links the system OpenSSL 3.5 and would offer the same groups. Everything that does TLS here offers the hybrid post-quantum group `X25519MLKEM768` first, and gets it from servers that support it: `node` (its bundled OpenSSL 3.5), `curl`, `python3` and `ruby` (Debian 13's OpenSSL 3.5), `claude` (BoringSSL) and `gh` (Go). One exception: `git` over HTTPS goes through Debian's GnuTLS, built without ML-KEM, so it offers X25519 and P-256 only.

Versions are build args at the top of the `Dockerfile`, bumped by Renovate in three pull requests: Orca alone, other minor and patch releases, GitHub Actions. A new Debian major is done by hand, since it renames packages.

At start, the entrypoint gives `orca` the Docker socket and its home, then, as `orca`: seeds Claude's first-run answers, applies the [Claude settings](claude-settings.md), starts the worktree sweep, waits for `tailscale0`, and runs `orca serve`.

CI, on every push: lint, build, a smoke test (the server comes up, Docker works from inside, the sweep works), then the multi-arch image tagged `<branch>` and `sha-<sha>`, plus `main` on `main`.

### Your own image

What is personal goes in one of three places, never in this repository:

- **software** (binaries, MCP servers): the person's own image, `FROM` this one, named in `orca_image`. An image is reproducible, says what is in it, and handles any release format with `RUN`; installing at boot would give none of that. The image must be public: the host does no registry login. To follow the base, Dependabot opens a pull request per base build and `docs/your-image/base-bump.yml` merges it once the image's CI passes; left to a hand, a bump goes stale, since Dependabot never refreshes a waiting one (both digests are the tag `main`).
- **text** (permissions, `CLAUDE.md`, skills, `config/mcp.json`): the settings repository, pulled at every start.
- **configuration**: `.env.tpl`, with secrets as references to 1Password items.

## 2. The stack

`compose.yaml` lists every variable a host takes at the top, all read from one env file. The `orca-host` container also gets the whole file, so a new variable needs no change to compose.

- `tailscale` uses `TS_AUTHKEY` once, on its first start, for a node tagged `orca-host` that never expires.
- `tailscale-2` joins a second tailnet with `TS2_AUTHKEY`, named `TS2_HOSTNAME` there if set. It sits in the `tailnet2` profile, which `host/up` (and `make up` on a laptop) turns on when the env file sets `TS2_AUTHKEY`: compose cannot start a service on a variable alone, and without the profile every host would run an idle node with a proxy to nowhere. The tag is the key's: that tailnet names it. A node belongs to one tailnet, and every tailnet uses `fd7a:115c:a1e0::/48`, so the second one cannot be an interface: it runs in userspace, with a SOCKS5 proxy on `127.0.0.1:1055` that a session points a tool at, never a global `ALL_PROXY` (GitHub and Anthropic would then depend on that tailnet). `--accept-routes` takes that tailnet's subnet routes, 4via6 included. `--port=0` leaves 41641 to the first node; the firewall does not open the random port, so the second node connects through replies and DERP, like any node behind a NAT.
- `orca-host` mounts the VM's `/home/orca` (`ORCA_HOME`) at the same path, so a project's bind mounts point at the same files, and gets the VM's Docker socket, so project stacks run next to it.

`compose.laptop.yaml` adapts the stack to Docker Desktop on a Mac, for development.

## 3. The VM

**The first-boot script** is everything the VM is, and it is idempotent:

- the user `core` with its SSH key, no password login;
- the data disk mounted at `/var/lib/orca`, formatted only if empty;
- Docker, pinned;
- a firewall: only the tailnet, Tailscale's UDP port and SSH (until `make lockdown`) come in, and nothing from the internet reaches a container;
- three units: `orca-env` renders the env file, `orca` pulls the image and starts the stack, `orca-update.timer` restarts `orca` every five minutes;
- where `/home/orca` is on the boot disk, two more: `orca-home-restore` puts back its copy after a reinstall, before `orca` starts, and `orca-home-copy.timer` refreshes that copy every five minutes.

**The disks.** The boot disk (Debian, Docker, `/opt/orca`) goes with the VM. The data disk stays: checkouts, Orca and Claude state, the Tailscale identity.

`/home/orca` is a link to the data disk's `home/`, except on OVH with an additional disk: that disk is network storage, a hundred times slower per operation, and every `git`, typecheck and lint of an agent waits on it. There `/home/orca` is a directory of the boot disk, copied to the data disk's `home/` every five minutes, and once more by `make rebuild` before it reinstalls. The copy leaves out what a command rebuilds, dependencies (`node_modules`, `.venv`) and caches (`.cache`, `.npm`), and only writes what changed. After a reinstall, `orca-home-restore` copies it back before the stack starts, once; the copy timer waits for that, or a copy of an empty home would wipe it. What this costs: a VPS that dies loses up to five minutes of what was not pushed, and a worktree installs its dependencies again after a reinstall.

**Terraform state.** One per host, in a Google Cloud Storage bucket whatever the provider, under `orca-host/<name>`. `plan`, `apply` and `rebuild` run `make init` first, so they always act on the host `TFVARS` names.

## 4. Secrets

One file, one token, one vault. `make secret` writes a 1Password service-account token to `/var/lib/orca/op-token` over SSH, so no secret goes through Terraform. The token reads one vault, read-only.

At every start, `orca-env` renders the env file from the templates (the image's `/etc/orca-host/env*.tpl`, then the laptop's), resolving every `{{ op://… }}`. If one fails, the stack stays down rather than start on part of its environment.

- **Several accounts**: another account's token is a line `OP_SERVICE_ACCOUNT_TOKEN_<NAME>` of `.env.tpl`, and its secrets go in `.env.<name>.tpl`.
- **Rotation**: a token changed in 1Password reaches the host with `make restart`. When the service-account token expires: a new one in its item, `make secret`, `make restart`.
- **Sessions** get `OP_SERVICE_ACCOUNT_TOKEN` too, so a project's setup hook can run `op inject`. That's why the vault holds technical tokens only, no passwords. In `auto` mode, Claude needs an allow rule for `op` in the settings repository.

## 5. Providers

| | Google Cloud | OVH |
|---|---|---|
| The machine | a VM; the script runs as its `startup-script`, at every boot, and stops early once applied | a VPS, ordered or imported by `ovh_vps`; the script runs once after a reinstall (`postInstallScript`), gzipped because OVH refuses it raw, sent by `ovhcloud` since the provider can't |
| The data disk | regional, in two zones: a zone out of stock is a new `zone` and a `make apply`. A snapshot a day, 7 kept | the VPS's additional disk if there is one (`data_device`), `/home/orca` copied to it; without one, a reinstall wipes everything |
| Getting in | its own VPC, nothing open; SSH over the tailnet, or IAP as a break-glass | SSH on the public address until `make lockdown`; OVH's KVM console as a break-glass |
| Deleting it | `make destroy`: VM, disk, snapshots and state | cancelled in OVH's control panel; Terraform never cancels a VPS |
| Size and cost | `e2-standard-4` by default (4 vCPU, 16 GB, about three project stacks): about $135 a month, $160 with `n2d-standard-4` | about €10 (VPS-3) to €20 (VPS-4) a month excl. VAT, one-year commitment |

## 6. How a change reaches the host

- **By itself**: every five minutes the host pulls the image tag it follows; compose recreates the container only if the image changed. This closes open terminals. A host pinned to a `sha-` tag never moves.
- **`make restart`**: copies the laptop's templates, renders the env file again, restarts the container (which pulls the settings repository again).
- **`make rebuild`**: a last copy of `/home/orca` where it is on the boot disk, then a new Debian from the first-boot script, the data disk kept. Needed after a change to `compose.yaml` or `host/`.

## 7. Details

- **Deleted worktrees.** Every five minutes, `prune-stacks` takes down every compose project whose directory under `/home/orca` is gone, with its volumes and the images it built, removes stopped containers and unused images (pulled ones included) created more than a week ago, then caps the build cache at 10 GB. Volumes are never pruned outside a deleted worktree's stack. A stack brought down without `-v` before its worktree is deleted can't be found, so its volumes stay. A project's containers must not write into the worktree as root, or Orca can't delete it.
- **Machine id.** orcad's lock records `/etc/machine-id`, and every image build has a new one: after an update, orcad took its own lock for another machine's and would not start. The entrypoint puts back the id the lock holds at every start.
- **Pairing.** `orca serve` prints one pairing link per run. `make pair-desktop` hands it to `orca environment add` on the laptop; `make pair-mobile` restarts the server in mobile mode, shows its link as a QR code, then restarts it back. Pairings survive rebuilds.
- **GitHub token.** A classic token with `repo` and `read:org`: fine-grained ones can't read GHCR, and the mobile app needs `read:org` to list repositories.
- **Git over SSH.** Is git's traffic with GitHub post-quantum? Over HTTPS, no: github.com's HTTPS only does X25519, whatever the client. Over SSH, yes: GitHub's SSH does `mlkem768x25519-sha256`. So:
  - without `GITHUB_SSH_KEY`, git goes over HTTPS with `GH_TOKEN`: not post-quantum;
  - with it, git goes over SSH: post-quantum, and only that, since `ssh/github.conf` allows no other key exchange.
  - `gh` is never post-quantum: the GitHub API is HTTPS only, and GitHub picks X25519 although `gh` offers ML-KEM. PRs, issues, comments, CI logs and `GH_TOKEN` itself go that way. Nothing to do here: `gh` picks ML-KEM up once GitHub turns it on.

  How: the entrypoint writes the key to `~/.ssh/github` and tells git, through the environment of `orca serve`, to turn every `https://github.com/` URL into `git@github.com:`. Remove the variable and both go away. Orca terminals and agents get it; a `docker exec` shell (`make shell`) does not. `gh repo clone` runs git, so goes over SSH. github.com's host keys are pinned in `ssh/github_known_hosts`, from `https://api.github.com/meta`. The key spans lines, so it is double-quoted in `.env.tpl`.
- **Host keys.** Each rebuild brings a new one; the Makefile skips the check, since the tailnet already authenticates the machine.
- **Workspace trust.** Claude asks once per project, as on a laptop; it can't be granted from a parent folder.
