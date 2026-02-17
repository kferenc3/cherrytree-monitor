# CherryTree Customer Monitor

My first attempt at building something entirely with AI.
Automatically reads your CherryTree notes, uses Claude to generate a weekly customer summary, and posts it to Slack every Monday morning.

## Setup

### 1. Place the files

```bash
mkdir -p ~/scripts/cherrytree-monitor
cp customer_monitor.py config.json requirements.txt ~/scripts/cherrytree-monitor/
```

### 2. Create a virtual environment & install dependencies

```bash
python3 -m venv ~/.venv/cherrytree-monitor
source ~/.venv/cherrytree-monitor/bin/activate
pip install -r ~/scripts/cherrytree-monitor/requirements.txt
```

### 3. Create a Slack Webhook

1. Go to https://api.slack.com/apps → **Create New App** → **From scratch**
2. Name it something like "Customer Monitor", pick your workspace
3. Go to **Incoming Webhooks** → Toggle **ON**
4. Click **Add New Webhook to Workspace** → pick a channel
5. Copy the webhook URL

### 4. Configure

Edit `~/scripts/cherrytree-monitor/config.json`:

```json
{
    "ctb_path": "path/to/ctb_file/cherrytree.ctb",
    "slack_webhook_url": "https://hooks.slack.com/services/YOUR/WEBHOOK/URL",
    "anthropic_api_key": "sk-ant-..."
}
```

Or use environment variables instead:
```bash
export ANTHROPIC_API_KEY="sk-ant-..."
export SLACK_WEBHOOK_URL="https://hooks.slack.com/services/..."
```

### 5. Test it

```bash
source ~/.venv/cherrytree-monitor/bin/activate
python3 ~/scripts/cherrytree-monitor/customer_monitor.py
```

You should see a summary posted to your Slack channel.

### 6. Schedule with launchd (runs every Monday at 9 AM)

Edit the plist file to add your API key, then:

```bash
# Copy the plist
cp com.cherrytree.customer-monitor.plist ~/Library/LaunchAgents/

# Load it
launchctl load ~/Library/LaunchAgents/com.cherrytree.customer-monitor.plist

# Verify it's loaded
launchctl list | grep cherrytree
```

To unload:
```bash
launchctl unload ~/Library/LaunchAgents/com.cherrytree.customer-monitor.plist
```

To test it runs immediately:
```bash
launchctl start com.cherrytree.customer-monitor
```

Check logs at:
- `~/.cherrytree-monitor.log`
- `~/.cherrytree-monitor-error.log`

## CherryTree Note Structure

For best results, structure your Customers node like this:

```
Customers/
├── Acme Corp/
│   ├── Overview          → Contact info, contract details, key people
│   ├── Interaction Log   → Dated entries (newest first)
│   └── Action Items      → Checkbox-style tasks with dates
├── Globex Inc/
│   ├── Overview
│   ├── Interaction Log
│   └── Action Items
└── ...
```

### Interaction Log format

Use date headers so Claude can identify recent activity:

```
### 2026-02-17
Call with John about Q2 renewal. They want a 15% discount.
Agreed to send updated proposal by Friday.

### 2026-02-10
Email from Sarah — onboarding going well, 3 users active.
```

### Action Items format

Use checkboxes with dates:

```
[ ] 2026-02-20 — Send updated proposal to John (Acme Corp)
[ ] 2026-02-25 — Schedule onboarding review with Globex
[x] 2026-02-15 — Follow up on contract renewal
```

The script flexibly matches subnode names — "Action Items", "Actions", "TODOs", "Follow-ups" all work.

## Configuration Options

| Key | Default | Description |
|-----|---------|-------------|
| `ctb_path` | `~/notes/cherrytree.ctb` | Path to your CherryTree file |
| `customers_node_name` | `Customers` | Name of the parent node |
| `slack_webhook_url` | — | Slack incoming webhook URL |
| `anthropic_api_key` | — | Your Anthropic API key |
| `claude_model` | `claude-sonnet-4-20250514` | Claude model to use |
| `lookback_days` | `7` | Days to look back for recent activity |
| `log_level` | `INFO` | Logging level |
| `state_file` | `~/.cherrytree-monitor-state.json` | State tracking file |
