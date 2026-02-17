#!/usr/bin/env python3
"""
CherryTree Customer Monitor
Reads a CherryTree .ctb file, extracts customer data from the "Customers" node,
uses Claude API to generate summaries and extract action items, and posts to Slack.

Expected CherryTree structure:
    Customers/
    ├── Customer A/
    │   ├── Overview
    │   ├── Interaction Log
    │   └── Action Items
    ├── Customer B/
    │   ├── Overview
    │   ├── Interaction Log
    │   └── Action Items
    └── ...
"""

import sqlite3
import xml.etree.ElementTree as ET
import json
import os
import sys
import logging
from datetime import datetime, timedelta
from pathlib import Path
from dataclasses import dataclass, field

import anthropic
import requests

# ---------------------------------------------------------------------------
# Configuration (override via environment variables or config.json)
# ---------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "ctb_path": os.path.expanduser("~/notes/cherrytree.ctb"),
    "customers_node_name": "Customers",
    "slack_webhook_url": "",
    "anthropic_api_key": "",
    "claude_model": "claude-sonnet-4-20250514",
    "lookback_days": 7,
    "log_level": "INFO",
    "state_file": os.path.expanduser("~/.cherrytree-monitor-state.json"),
}

CONFIG_PATH = Path(__file__).parent / "config.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def load_config() -> dict:
    """Load configuration from config.json, with env var overrides."""
    config = DEFAULT_CONFIG.copy()

    if CONFIG_PATH.exists():
        with open(CONFIG_PATH) as f:
            file_config = json.load(f)
            config.update(file_config)

    # Environment variable overrides
    if os.environ.get("CTB_PATH"):
        config["ctb_path"] = os.environ["CTB_PATH"]
    if os.environ.get("SLACK_WEBHOOK_URL"):
        config["slack_webhook_url"] = os.environ["SLACK_WEBHOOK_URL"]
    if os.environ.get("ANTHROPIC_API_KEY"):
        config["anthropic_api_key"] = os.environ["ANTHROPIC_API_KEY"]

    logging.getLogger().setLevel(config["log_level"])
    return config


# ---------------------------------------------------------------------------
# CherryTree Parser
# ---------------------------------------------------------------------------
@dataclass
class CherryTreeNode:
    node_id: int
    name: str
    text: str = ""
    children: list = field(default_factory=list)


class CherryTreeReader:
    """Reads and parses a CherryTree .ctb (SQLite) file."""

    def __init__(self, ctb_path: str):
        self.ctb_path = ctb_path
        if not Path(ctb_path).exists():
            raise FileNotFoundError(f"CherryTree file not found: {ctb_path}")

    def _extract_text_from_xml(self, xml_content: str) -> str:
        """Extract plain text from CherryTree's XML rich text format."""
        if not xml_content:
            return ""
        try:
            if not xml_content.strip().startswith("<?xml"):
                xml_content = f'<?xml version="1.0" encoding="UTF-8"?>{xml_content}'
            root = ET.fromstring(xml_content)
            texts = []
            for elem in root.iter():
                if elem.text:
                    texts.append(elem.text)
                if elem.tail:
                    texts.append(elem.tail)
            return "\n".join(texts).strip()
        except ET.ParseError:
            return xml_content.strip()

    def _extract_text_from_blob(self, blob: bytes) -> str:
        """Handle both string and blob content from the database."""
        if blob is None:
            return ""
        if isinstance(blob, bytes):
            try:
                return self._extract_text_from_xml(blob.decode("utf-8"))
            except UnicodeDecodeError:
                return ""
        return self._extract_text_from_xml(str(blob))

    def read_all_nodes(self) -> dict[int, CherryTreeNode]:
        """Read all nodes from the database."""
        conn = sqlite3.connect(self.ctb_path)
        cursor = conn.cursor()

        nodes = {}

        # Read all nodes
        cursor.execute("SELECT node_id, name, txt, is_richtxt FROM node")
        for row in cursor.fetchall():
            node_id, name, txt, is_richtxt = row
            if is_richtxt:
                text = self._extract_text_from_blob(txt)
            else:
                text = txt if isinstance(txt, str) else (txt.decode("utf-8") if txt else "")
            nodes[node_id] = CherryTreeNode(node_id=node_id, name=name, text=text)

        # Build parent-child relationships
        cursor.execute("SELECT node_id, father_id FROM children ORDER BY sequence")
        for node_id, father_id in cursor.fetchall():
            if father_id in nodes and node_id in nodes:
                nodes[father_id].children.append(nodes[node_id])

        conn.close()
        return nodes

    def find_node_by_name(self, name: str) -> CherryTreeNode | None:
        """Find a top-level node by name."""
        nodes = self.read_all_nodes()
        for node in nodes.values():
            if node.name.lower() == name.lower():
                return node
        return None

    def get_customers(self, customers_node_name: str = "Customers") -> list[dict]:
        """
        Extract structured customer data from the Customers node.

        Returns a list of dicts:
        [
            {
                "name": "Acme Corp",
                "overview": "...",
                "interaction_log": "...",
                "action_items": "...",
                "raw_subnodes": {"SubnodeName": "content", ...}
            },
            ...
        ]
        """
        customers_node = self.find_node_by_name(customers_node_name)
        if not customers_node:
            logger.warning(f"Node '{customers_node_name}' not found in CherryTree file.")
            return []

        customers = []
        for customer_node in customers_node.children:
            customer = {
                "name": customer_node.name,
                "overview": "",
                "interaction_log": "",
                "action_items": "",
                "raw_subnodes": {},
            }

            # Map known subnode names to fields
            subnode_mapping = {
                "overview": "overview",
                "interaction log": "interaction_log",
                "interactions": "interaction_log",
                "log": "interaction_log",
                "action items": "action_items",
                "actions": "action_items",
                "todos": "action_items",
                "todo": "action_items",
                "follow-ups": "action_items",
                "followups": "action_items",
            }

            for child in customer_node.children:
                child_name_lower = child.name.lower().strip()
                if child_name_lower in subnode_mapping:
                    customer[subnode_mapping[child_name_lower]] = child.text
                customer["raw_subnodes"][child.name] = child.text

            # If customer node itself has text, include it as overview fallback
            if customer_node.text and not customer["overview"]:
                customer["overview"] = customer_node.text

            customers.append(customer)

        logger.info(f"Found {len(customers)} customers under '{customers_node_name}'")
        return customers


# ---------------------------------------------------------------------------
# Claude API — Summary & Action Item Extraction
# ---------------------------------------------------------------------------
class CustomerAnalyzer:
    """Uses Claude API to analyze customer data."""

    def __init__(self, api_key: str, model: str = "claude-sonnet-4-20250514"):
        self.client = anthropic.Anthropic(api_key=api_key)
        self.model = model

    def generate_weekly_summary(self, customers: list[dict], lookback_days: int = 7) -> str:
        """Generate a weekly summary of all customer activity."""
        if not customers:
            return "No customers found in the CherryTree file."

        customer_sections = []
        for c in customers:
            section = f"## Customer: {c['name']}\n"
            if c["overview"]:
                section += f"### Overview\n{c['overview']}\n"
            if c["interaction_log"]:
                section += f"### Interaction Log\n{c['interaction_log']}\n"
            if c["action_items"]:
                section += f"### Action Items\n{c['action_items']}\n"
            for name, text in c["raw_subnodes"].items():
                if name.lower().strip() not in ("overview", "interaction log", "action items"):
                    section += f"### {name}\n{text}\n"
            customer_sections.append(section)

        all_customer_data = "\n---\n".join(customer_sections)
        today = datetime.now().strftime("%Y-%m-%d")
        cutoff = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

        prompt = f"""You are a helpful assistant analyzing customer relationship notes.

Today's date is {today}. Analyze the following customer data and produce:

1. *Weekly Summary*: A concise summary of activity from the past {lookback_days} days (since {cutoff}). For each customer with recent activity, summarize key interactions and developments. If a customer has no recent activity, note that briefly.

2. *Due & Overdue Action Items*: Extract ALL open action items (marked with [ ] or similar). Flag items that are:
   - :red_circle: *Overdue*: due date has passed
   - :large_yellow_circle: *Due this week*: due within the next 7 days
   - :large_green_circle: *Upcoming*: due later

3. *Suggested Follow-ups*: Based on the interaction history, suggest any customers that may need attention even if no explicit action item exists (e.g., no contact in a long time).

Format the output for Slack (use Slack mrkdwn: *bold*, _italic_, bullet points with •).
Keep it concise and actionable. Skip customers with zero content.

<customer_data>
{all_customer_data}
</customer_data>"""

        logger.info("Calling Claude API for weekly summary...")
        message = self.client.messages.create(
            model=self.model,
            max_tokens=2000,
            messages=[{"role": "user", "content": prompt}],
        )

        return message.content[0].text


# ---------------------------------------------------------------------------
# Slack Integration
# ---------------------------------------------------------------------------
class SlackNotifier:
    """Posts messages to Slack via webhook."""

    def __init__(self, webhook_url: str):
        self.webhook_url = webhook_url

    def post(self, text: str, title: str = "Weekly Customer Summary") -> bool:
        """Post a message to Slack."""
        payload = {
            "blocks": [
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": title,
                        "emoji": True,
                    },
                },
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": text[:3000],
                    },
                },
            ]
        }

        remaining = text[3000:]
        while remaining:
            payload["blocks"].append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": remaining[:3000],
                    },
                }
            )
            remaining = remaining[3000:]

        try:
            resp = requests.post(self.webhook_url, json=payload, timeout=10)
            if resp.status_code == 200:
                logger.info("Slack message posted successfully.")
                return True
            else:
                logger.error(f"Slack webhook failed: {resp.status_code} {resp.text}")
                return False
        except requests.RequestException as e:
            logger.error(f"Slack webhook error: {e}")
            return False


# ---------------------------------------------------------------------------
# State Management
# ---------------------------------------------------------------------------
class StateManager:
    """Simple JSON-based state to avoid duplicate notifications."""

    def __init__(self, state_file: str):
        self.state_file = Path(state_file)
        self.state = self._load()

    def _load(self) -> dict:
        if self.state_file.exists():
            with open(self.state_file) as f:
                return json.load(f)
        return {"last_run": None, "last_summary_hash": None}

    def save(self):
        with open(self.state_file, "w") as f:
            json.dump(self.state, f, indent=2)

    def record_run(self, summary_hash: str):
        self.state["last_run"] = datetime.now().isoformat()
        self.state["last_summary_hash"] = summary_hash
        self.save()

    @property
    def last_run(self) -> datetime | None:
        if self.state["last_run"]:
            return datetime.fromisoformat(self.state["last_run"])
        return None


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    config = load_config()

    # Validate required config
    if not config["slack_webhook_url"]:
        logger.error("SLACK_WEBHOOK_URL not set. Set it in config.json or as an env var.")
        sys.exit(1)

    api_key = config["anthropic_api_key"] or os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        logger.error("ANTHROPIC_API_KEY not set. Set it in config.json or as an env var.")
        sys.exit(1)

    # Parse CherryTree
    logger.info(f"Reading CherryTree file: {config['ctb_path']}")
    reader = CherryTreeReader(config["ctb_path"])
    customers = reader.get_customers(config["customers_node_name"])

    if not customers:
        logger.warning("No customers found. Check your CherryTree structure.")
        slack = SlackNotifier(config["slack_webhook_url"])
        slack.post("⚠️ No customers found in CherryTree file. Check your note structure.")
        return

    # Analyze with Claude
    analyzer = CustomerAnalyzer(api_key=api_key, model=config["claude_model"])
    summary = analyzer.generate_weekly_summary(customers, config["lookback_days"])

    # Post to Slack
    slack = SlackNotifier(config["slack_webhook_url"])
    today = datetime.now().strftime("%A, %B %d, %Y")
    slack.post(summary, title=f"📋 Customer Summary — {today}")

    # Record state
    state = StateManager(config["state_file"])
    state.record_run(summary_hash=str(hash(summary)))

    logger.info("Done!")


if __name__ == "__main__":
    main()
