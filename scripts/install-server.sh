#!/bin/bash
# Install or update the health server and its relay agent on this Mac, and (re)start both.
#
# They run from ~/health-mcp, not from this repo: launchd jobs can't read ~/Documents, and the
# live SQLite file must stay out of synced folders. Two LaunchAgents keep them running while
# you are logged in:
#   com.healthmcp.server   server.py on 127.0.0.1 (the database and the MCP tools)
#   com.healthmcp.relay    relay_agent.py, the outbound WebSocket to AWS
#
# Usage: scripts/install-server.sh      (after: terraform -chdir=infra apply)
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
dest="$HOME/health-mcp"
agents="$HOME/Library/LaunchAgents"
uid="$(id -u)"

mkdir -p "$dest" "$agents"
cp "$repo/server/server.py" "$repo/server/relay_agent.py" "$repo/server/requirements.txt" "$dest/"

# The config comes from Terraform's state, which holds the generated secrets.
umask 077
terraform -chdir="$repo/infra" output -raw env | sed -e 's/^ *//' -e "s|\$HOME|$HOME|" > "$dest/.env"
umask 022

cd "$dest"
[ -d .venv ] || uv venv --python 3.13
uv pip install -q --python .venv/bin/python -r requirements.txt

cat > "$dest/run.sh" <<'EOF'
#!/bin/bash
# Usage: run.sh server.py | relay_agent.py
set -euo pipefail
cd "$(dirname "$0")"
set -a; source .env; set +a
exec .venv/bin/python "$1"
EOF
chmod +x "$dest/run.sh"

for job in server relay; do
  label="com.healthmcp.$job"
  script="server.py"; [ "$job" = relay ] && script="relay_agent.py"
  cat > "$agents/$label.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array><string>$dest/run.sh</string><string>$script</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>$dest/$job.log</string>
  <key>StandardErrorPath</key><string>$dest/$job.log</string>
</dict>
</plist>
EOF
  # bootout returns before the job is gone, and bootstrap fails while it still exists.
  launchctl bootout "gui/$uid/$label" 2>/dev/null || true
  for _ in $(seq 1 50); do
    launchctl print "gui/$uid/$label" >/dev/null 2>&1 || break
    sleep 0.2
  done
  launchctl bootstrap "gui/$uid" "$agents/$label.plist"
done

set -a; source "$dest/.env"; set +a
host="${PUBLIC_URL#https://}"
echo "Installed in $dest. Waiting for it to come up…"
for _ in $(seq 1 20); do
  curl -fs --max-time 2 -H "Host: $host" "http://127.0.0.1:$PORT/healthz" >/dev/null && break
  sleep 1
done
sleep 3
echo "local:   $(curl -s --max-time 5 -H "Host: $host" "http://127.0.0.1:$PORT/healthz" || echo 'not answering, see ~/health-mcp/server.log')"
echo "public:  $(curl -s --max-time 20 "$PUBLIC_URL/healthz" || echo 'not answering, see ~/health-mcp/relay.log')"
echo "mcp without login: $(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -X POST "$PUBLIC_URL/mcp") (must be 401)"
