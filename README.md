# orca-host

Your own [Orca](https://github.com/stablyai/orca) server in the cloud. It runs on a Debian VM, on Google Cloud or on an OVH VPS, and you use it from the Orca desktop and mobile apps over your tailnet. Each person gets one host and puts all of their projects on it. If you want to know how it works and why, read [`.claude/knowledge/`](.claude/knowledge/).

<img src="docs/architecture.svg" alt="The Orca clients reach the VM over the tailnet; in the VM, a tailscale container carries the address and an orca-host container runs orca serve; project stacks are sibling containers on the VM's Docker; a data disk holds the home, the Tailscale identity, Docker's images and volumes, and the env file, rendered from 1Password at every boot">

## Install

You need these on your laptop: `terraform`, `gcloud`, `op` (the 1Password CLI), `jq`, `ssh`, `qrencode`, and the Orca desktop app with its `orca` command. Your provider may need one more tool: see [Providers](#providers).

1. **Tailscale** (once per tailnet). In the admin console, go to Access controls → Tags and create a tag called `orca-host`, owned by `autogroup:admin`.
2. **1Password** (once). Create a vault for the host. Put in it the tokens your agents need, and no passwords. Then create a read-only service account on that vault, and save its token in the same vault, in an item called `orca-host-op-token`.
3. **A bucket for Terraform's state** (once). Whatever the provider, Terraform keeps track of your hosts in a Google Cloud Storage bucket. Log in with `gcloud auth application-default login`, then run `make bootstrap`.
4. **Pick a provider**, Google Cloud or OVH, and do what [its section](#providers) says.
5. **Write your two config files.** Put them in a folder of yours, for instance `~/orca-config/`, and tell `make` where they are:

   ```sh
   export PROVIDER=gcp                             # or ovh
   export TFVARS=~/orca-config/orca-gcp.tfvars     # the machine: named after your host
   export ENV_TPL=~/orca-config/.env.tpl           # what runs on it
   ```

   **The tfvars file** describes the machine. Start from your provider's example (`terraform/gcp/terraform.tfvars.example` or `terraform/ovh/terraform.tfvars.example`). For Google Cloud:

   ```hcl
   name           = "orca-gcp"                      # your host's name, on the tailnet too
   project        = "my-gcp-project"
   zone           = "europe-west9-a"
   op_vault       = "AI Agents"                     # the vault from step 2
   ssh_public_key = "ssh-ed25519 AAAA... me@laptop"
   ```

   **`.env.tpl`** lists the variables your host starts with, one per line. A secret is never written there: you point to the 1Password item that holds it.

   ```sh
   # Tailscale → Settings → Keys: not reusable, not ephemeral, tag orca-host. A new key for each new host
   TS_AUTHKEY={{ op://AI Agents/tailscale/authkey }}
   # from `claude setup-token`
   CLAUDE_CODE_OAUTH_TOKEN={{ op://AI Agents/claude/token }}
   # a classic GitHub token, with the repo and read:org scopes
   GH_TOKEN={{ op://AI Agents/github/token }}
   GIT_AUTHOR_NAME=Ada Lovelace
   GIT_AUTHOR_EMAIL=ada@example.com
   ```

   Neither file holds a secret, so you can keep the folder in git.

6. **Bring the host up.**

   ```sh
   make apply     # creates the machine; type yes when asked
   make secret    # wait a minute first: gives the host its 1Password token
   make pair      # connects your desktop app, then your phone
   ```

   In the desktop app, open Settings → Remote Orca Servers → Advanced → Active Server and pick your host. If you can open a terminal, it works.

## Providers

|  | Google Cloud | OVH |
|---|---|---|
| Price, roughly | about $160 a month: 4 vCPU, 16 GB | about €10 a month excl. VAT for a VPS-3 (6 vCPU, 12 GB), €20 for a VPS-4 (8 vCPU, 24 GB), with a one-year commitment |
| The machine | a VM, created and deleted by `make` | a VPS, ordered by `make apply` and cancelled in OVH's control panel |
| Your data | a disk copied in two zones, plus a snapshot a day, 7 kept | the VPS's disk; OVH's backup is an option |
| Out of stock | switch to the disk's other zone | wait, or pick another datacenter |
| Extra tool | none | the [OVH CLI](https://github.com/ovh/ovhcloud-cli), `ovhcloud` |

### Google Cloud

The login from step 3 is all Terraform needs. `make destroy` deletes the host for good, with its disk, its snapshots and its state; it asks you to type the host's name first.

If the VM's zone runs out of machines, set `zone` to the other value of `data_disk_zones` in your tfvars and run `make apply`: the VM moves, the disk stays.

### OVH

- **API credentials.** Create them on [this page](https://eu.api.ovh.com/createToken/?GET=/vps/*&POST=/vps/*&PUT=/vps/*&POST=/order/cart*&GET=/me/payment/method&GET=/me/order*&POST=/me/order*) (the rights are already filled in), and save them in the vault as an item called `ovh-api`, with the fields `endpoint` (`ovh-eu`), `application_key`, `application_secret` and `consumer_key`.
- **The VPS.** `make apply` orders one and pays with your account's default payment method. If you already have one, put its `service_name` in your tfvars instead. Either way, the first `make apply` reinstalls it, so anything already on it is lost.
- **After `make pair`**, run `make lockdown`: from then on, SSH only answers over the tailnet.

## Your own tools

The host runs an image with Claude, `gh`, `git`, Docker, Node, Python and Ruby. For anything else, you build your own image on top of it. Nothing gets installed on the host by hand, so a rebuilt host comes back exactly the same.

Say you want Claude to read Notion and Slack. It takes three things:

1. **The servers, in your image.** Keep a `Dockerfile` in a repository of yours, for instance next to your config files:

   ```dockerfile
   # Notion's MCP server is an npm package: install it with npm, then copy it over
   FROM node:22-slim AS notion
   RUN npm install --global --omit=dev --prefix /opt/notion-mcp @notionhq/notion-mcp-server@2.5.2

   FROM ghcr.io/qrafttech/orca-host:main

   # Slack's MCP server is a single binary
   ARG TARGETARCH
   RUN curl -fsSL -o /usr/local/bin/slack-mcp-server \
         "https://github.com/korotovsky/slack-mcp-server/releases/download/v1.3.0/slack-mcp-server-linux-${TARGETARCH}" \
    && chmod +x /usr/local/bin/slack-mcp-server

   COPY --from=notion /opt/notion-mcp /opt/notion-mcp
   RUN ln -s /opt/notion-mcp/bin/notion-mcp-server /usr/local/bin/notion-mcp-server
   ```

   Have your CI build it and publish it as a public image, for instance `ghcr.io/me/orca-host:main`. Add `orca_image = "ghcr.io/me/orca-host:main"` to your tfvars and run `make rebuild`, once. From then on, the host picks up every new build of your image by itself.

2. **Their tokens, in `.env.tpl`:**

   ```sh
   NOTION_TOKEN={{ op://AI Agents/notion/token }}
   SLACK_TOKEN={{ op://AI Agents/slack/token }}
   ```

3. **Tell Claude about them**, in the `config/mcp.json` of your [Claude settings](#claude-settings) repository:

   ```json
   {
     "mcpServers": {
       "notion": { "command": "notion-mcp-server", "env": { "NOTION_TOKEN": "${NOTION_TOKEN}" } },
       "slack": { "command": "slack-mcp-server", "args": ["-t", "stdio"], "env": { "SLACK_MCP_XOXP_TOKEN": "${SLACK_TOKEN}" } }
     }
   }
   ```

   Push, then `make restart`.

To follow this base image without thinking about it, copy the two files of [`docs/your-image/`](docs/your-image/) into your image's repository: Dependabot opens a pull request each time the base moves, and `base-bump.yml` merges it once your CI has built and checked the image, then rebuilds `main`. Your host picks it up within five minutes.

## Claude settings

Two optional lines in `.env.tpl` set up Claude on the host:

```sh
CLAUDE_PERMISSION_MODE=auto              # or default, acceptEdits, plan
CLAUDE_SETTINGS_REPO=me/claude-settings  # a repository of yours
```

Every time the host starts, it takes from that repository whatever of these it finds:

```
claude-settings/
├── CLAUDE.md             # your instructions to Claude
├── settings.json         # your permissions, under "permissions"
├── .claude/skills/       # your skills
└── config/mcp.json       # your MCP servers
```

Change something, push, then `make restart`. More in [claude-settings.md](.claude/knowledge/claude-settings.md).

## Projects

In the app, click Add a project → Clone from URL, paste the https URL, and choose `/home/orca` as the parent folder.

Each project starts itself from its worktree setup hook (`docker compose`, `op inject -i .env.tpl -o .env`, and so on). Whatever it runs is at `http://<tailnet IP>:<port>`. When you delete a worktree, the host cleans up after it within five minutes.

## Day to day

| Command | What it does |
|---|---|
| `make restart` | restarts the host with your latest `.env.tpl`, tokens and Claude settings |
| `make rebuild` | rebuilds the machine, after you change `orca_image` or this repository's `compose.yaml` or `host/` |
| `make logs` | shows the host's logs |
| `make shell` | opens a terminal like the ones in Orca |
| `make ssh` | opens a terminal on the machine itself |
| `make secret` | gives the host a new 1Password token, once you've renewed it; then `make restart` |
| `make destroy` | deletes the host for good (Google Cloud) |

A new build of this image, or of your own, reaches the host by itself within five minutes. `restart` and `rebuild` close the terminals you have open, but your checkouts, your pairing and your Docker images and volumes stay.

If the host was offline when you ran `make destroy`, it is still listed in Tailscale. Remove it from the admin console (Machines), otherwise a new host with the same name will show up as `<name>-1`.

## When a command fails

| You see | Do this |
|---|---|
| `invalid_grant` … `invalid_rapt` | log in again with `gcloud auth application-default login`, then rerun the command |
| `Reauthentication required` | type your Google password at the prompt; if the command stopped, run it again |
| `Failed to lookup instance` (`make secret`) | the VM is still booting: wait a minute and try again |
| `no name in …` | `make` can't find your tfvars: `export TFVARS=<your file>` |

## Several 1Password accounts

A service account can only read one vault. If some of your secrets live in another 1Password account, create a service account there too, save its token in the host's vault, and add a second file next to `.env.tpl`:

```sh
# .env.tpl
OP_SERVICE_ACCOUNT_TOKEN_ACME={{ op://AI Agents/acme-op-token/credential }}

# .env.acme.tpl, read with that token
ACME_API_TOKEN={{ op://Acme Vault/api/credential }}
```

If one of these files can't be read, the host won't start. Every session can see these tokens, so keep those vaults for technical tokens only, and read-only.

## A second tailnet

Your host is on one tailnet. If a project's machines are on another one, the host can join that one too, as a second node, and your sessions reach it through a proxy. In that tailnet's admin console, create a tag, named as that tailnet's people will read it, and an auth key with that tag, as in [Install](#install), step 1. Then add its key to `.env.tpl` and run `make restart`:

```sh
TS2_AUTHKEY={{ op://AI Agents/tailscale-2/authkey }}
# optional: the host's name on that tailnet, else the same as on yours
TS2_HOSTNAME=my-agents
```

A tagged node is not a member of that tailnet: its access controls must let that tag reach the machines you need, and nothing more.

Only the commands you point at the proxy, `socks5h://127.0.0.1:1055`, go through that tailnet; everything else goes out as usual. The machines' names work as they do on your laptop:

```sh
curl -x socks5h://127.0.0.1:1055 http://my-machine:8080
ssh -o ProxyCommand='docker exec -i tailscale-2 tailscale nc %h %p' my-machine
docker exec tailscale-2 tailscale status
```

## Git over SSH

By default, `git` reaches GitHub over HTTPS with `GH_TOKEN`. github.com's HTTPS has no post-quantum key exchange yet; its SSH does. To have `git` use SSH to github.com instead:

1. **Rebuild every host that runs your image**, once, if it was installed before this option existed: `make rebuild`. The env file is rendered by a script installed with the VM, and an older one cuts the key to its first line: that host would no longer start.
2. **A key, in 1Password**, in the host's vault:

   ```sh
   op item create --category "SSH Key" --title github-ssh --vault "AI Agents" --ssh-generate-key ed25519
   ```

3. **On GitHub**, at [Settings → SSH keys → New](https://github.com/settings/ssh/new), type Authentication Key, paste the public key:

   ```sh
   op read "op://AI Agents/github-ssh/public key"
   ```

4. **In `.env.tpl`**, the private key in OpenSSH format, between double quotes since it spans several lines. Then `make restart`, or a push if the template is in your image:

   ```sh
   GITHUB_SSH_KEY="{{ op://AI Agents/github-ssh/private key?ssh-format=openssh }}"
   ```

5. **Check**, from an Orca terminal: `ssh -o BatchMode=yes git@github.com` answers `Hi <you>!`.

From then on, `git` sends every `https://github.com/` URL over SSH, with that key. `gh` keeps using `GH_TOKEN` for everything else. Remove the line and `make restart` to go back to HTTPS. More in [architecture.md](.claude/knowledge/architecture.md#7-details).

## Contribute

Something missing, or broken? Changes are welcome.

1. Make your change on a branch and push it. CI checks it and publishes an image tagged with your branch name, slashes turned into dashes.
2. Try it on your own host: set `orca_image = "ghcr.io/qrafttech/orca-host:<your-branch>"` in your tfvars, run `make rebuild`, and use the host as usual. Or try it on your Mac, with Docker Desktop: `make build`, then `make up`.
3. Open a pull request. [AGENTS.md](AGENTS.md) has the few rules the repository follows; Claude reads it too.

Once it's merged, every host on the base image gets it within five minutes. Set `orca_image` back afterwards.
