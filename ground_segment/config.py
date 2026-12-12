"""Environment & runtime configuration for the Space Race Ground Segment."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class GroundConfig:
    api_url: str
    api_token: str
    db_path: str
    dashboard_host: str = "0.0.0.0"
    dashboard_port: int = 8080
    source_header: str = "daemon"
    dry_run: bool = False
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-fable-5-2"
    durable_api_key: str = ""
    azure_resource_group: str = "hack-rg"
    azure_client_id: str = ""
    azure_storage_account: str = ""
    enable_site_overclock: bool = False
    fortress_reserve_usd: float = 1_000_000.0
    kelly_cap_frac: float = 0.15
    # Venture credit carried for growth while cashflow is below growth_repay_cashflow_usd (0 = debt-free mode)
    growth_debt_cap_usd: float = 2_400_000.0
    growth_repay_cashflow_usd: float = 25_000.0
    db_snapshot_url: str = ""  # full blob URL with a container SAS; anything not https:// disables snapshots

    @property
    def ws_url(self) -> str:
        if self.api_url.startswith("https://"):
            return "wss://" + self.api_url[len("https://"):]
        if self.api_url.startswith("http://"):
            return "ws://" + self.api_url[len("http://"):]
        return self.api_url

    @classmethod
    def from_env(cls) -> "GroundConfig":
        return cls(
            api_url=os.environ.get("SPACERACE_API_URL", "http://127.0.0.1:8787").rstrip("/"),
            api_token=os.environ.get("SPACERACE_API_TOKEN", "sr-local-dev-token"),
            db_path=os.environ.get("DB_PATH", str(ROOT_DIR / "ground_segment.db")),
            dashboard_host=os.environ.get("DASHBOARD_HOST", "0.0.0.0"),
            dashboard_port=int(os.environ.get("DASHBOARD_PORT", "8080")),
            dry_run=os.environ.get("DRY_RUN", "false").lower() in ("1", "true", "yes"),
            anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
            anthropic_model=os.environ.get("ANTHROPIC_MODEL", "claude-fable-5-2"),
            durable_api_key=os.environ.get("DURABLE_API_KEY", ""),
            azure_resource_group=os.environ.get("AZURE_RESOURCE_GROUP", "hack-rg"),
            azure_client_id=os.environ.get("AZURE_CLIENT_ID", ""),
            azure_storage_account=os.environ.get("AZURE_STORAGE_ACCOUNT", ""),
            enable_site_overclock=os.environ.get("ENABLE_SITE_OVERCLOCK", "false").lower() in ("1", "true", "yes"),
            fortress_reserve_usd=float(os.environ.get("FORTRESS_RESERVE_USD", "1000000")),
            kelly_cap_frac=float(os.environ.get("KELLY_CAP_FRAC", "0.15")),
            growth_debt_cap_usd=float(os.environ.get("GROWTH_DEBT_CAP_USD", "2400000")),
            growth_repay_cashflow_usd=float(os.environ.get("GROWTH_REPAY_CASHFLOW_USD", "25000")),
            db_snapshot_url=os.environ.get("DB_SNAPSHOT_URL", ""),
        )
