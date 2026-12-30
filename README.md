# Force Push health server

Ask Claude about your own Apple Health data: *"How did I sleep this week?"*, *"What's my best squat this year?"*

This is the optional server for the [Force Push](https://sidpremkumar.com/force-push/support/) iPhone app. You host it: the
data sits in one SQLite file on your Mac, and AWS only passes requests through. The app works fine without it.

```
iPhone (Force Push)                                 Claude (web, mobile, desktop, Claude Code)
   │  POST /ingest   bearer token                     │  /mcp   OAuth (a one-user AWS Cognito pool)
   ▼                                                  ▼
https://health.example.com ──► API Gateway ──► Lambda relay
                                                  ▲
                                                  │  WebSocket, opened from the Mac
                                           relay_agent.py ──► server.py ──► health.db (SQLite)
                                           └──────────────── your Mac ─────────────────┘
```

A Mac behind a home router can't accept connections, so it dials out, and requests come back down that connection.

## What you need

- A Mac that stays on, awake and logged in. When it isn't, requests get `503 The host is offline` and the phone tries again later.
- An AWS account, and a domain with a hosted zone in Route 53 (about $0.50 a month; the rest is pay per request, normally cents).
- The AWS command line, signed in (`aws login`), [Terraform](https://developer.hashicorp.com/terraform/install) and
  [uv](https://docs.astral.sh/uv/). With Homebrew: `brew install awscli uv hashicorp/tap/terraform`.
- The Force Push app, and a Claude plan that allows custom connectors.

## Set it up

About half an hour, most of it waiting. Everything here happens on the Mac.

**0. Get the code.** Press **Use this template** above to start your own copy (keep it private if you change anything in it), or:

```bash
git clone https://github.com/sidpremkumar/force-push-server.git && cd force-push-server
```

**1. Create the AWS side.** Put your domain in `infra/terraform.tfvars`, then:

```bash
cp infra/terraform.tfvars.example infra/terraform.tfvars   # edit it
eval "$(aws configure export-credentials --format env)"    # Terraform can't read an `aws login` session by itself
terraform -chdir=infra init
terraform -chdir=infra apply
```

`infra/terraform.tfstate` now holds your secrets. It is git-ignored: keep it, back it up, never publish it.

**2. Start the server on your Mac.**

```bash
scripts/install-server.sh
```

It installs to `~/health-mcp`, starts at login, and ends with three checks. The last one must say `401`: nobody gets in without
signing in. If it says anything else, stop and fix that before sending real data.

**3. Connect the app.** In Force Push: **Train → gear → Your own health server → Connect a server**. The address is
`https://health.<your domain>/ingest`; the token is:

```bash
terraform -chdir=infra output -raw ingest_token | pbcopy
```

Then **Allow access and sync**, **Turn On All**, and keep the app open until the first sync finishes.

**4. Connect Claude.** **Customize → Connectors → Add custom connector**, with `https://health.<your domain>/mcp`. Sign in as `me`
with this temporary password and choose your own:

```bash
terraform -chdir=infra output -raw temporary_password
```

Then ask: *"Call data_status and tell me what health data you have."* For Claude Code:
`claude mcp add --transport http health https://health.<your domain>/mcp`, then `/mcp`.

## Looking after it

```bash
git pull && scripts/install-server.sh                      # update
tail -f ~/health-mcp/server.log ~/health-mcp/relay.log     # logs
mkdir -p ~/health-mcp/backups && sqlite3 ~/health-mcp/data/health.db ".backup '$HOME/health-mcp/backups/health-$(date +%F).db'"
```

- New phone token: `terraform -chdir=infra apply -replace=random_id.ingest_token`, run the install script, save the token in the app.
- **503** means the Mac isn't connected: check `relay.log`. **502** means `server.py` isn't answering: check `server.log`.
- Data arrives after you unlock the phone, because Health can't be read while it is locked. Don't swipe the app away.
- To stop: Disconnect in the app, then `launchctl bootout gui/$(id -u)/com.healthmcp.server` and the same for `.relay`, delete
  `~/health-mcp` and the two `com.healthmcp.*` files in `~/Library/LaunchAgents`. `terraform destroy` removes the AWS side; the
  sign-in pool is protected, so first set its `deletion_protection` to `"INACTIVE"` and apply.

## Security

- Two separate credentials: the phone's token can only write, Claude's sign-in can only read.
- The tools are read-only and open the database read-only.
- Only the one user named in the configuration gets in, and only you can add users to the pool.
- Requests pass through your AWS account unencrypted between API Gateway and the relay. Health data isn't kept there: replies sit
  in DynamoDB for the moment a request takes.
- Whatever a tool returns goes to Claude and becomes part of that chat.
- Keep `~/health-mcp` out of Desktop, Documents and iCloud Drive.

## Licence

[MIT](LICENSE)
