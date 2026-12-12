"""Pulse on Sayr's Air adds a deterministic diary contract to emotions."""

from pathlib import Path

from pulse.src.integrations.default import DefaultIntegration as _DefaultIntegration
from pulse.src.integrations.sayr.health_diary import SayrHealthDiaryIntegration as _Diary


class SayrAirDiaryIntegration(_DefaultIntegration):
    name = "sayr-air-diary"

    def __init__(self):
        self._diary = _Diary()

    def build_trigger_message(self, decision, config) -> str:
        if not decision.top_drive or decision.top_drive.name != "emotions":
            return super().build_trigger_message(decision, config)

        workspace = Path(config.workspace.root).expanduser()
        verdict = self._diary._emotions_preflight(workspace)
        contract = self._diary._build_emotions_block(verdict, air_contract=True)
        return "\n".join([
            f"{config.openclaw.message_prefix} Self-initiated turn.",
            f"Top drive: emotions (pressure: {decision.top_drive_pressure_snapshot:.2f})",
            "",
            "EMOTIONAL LANDSCAPE",
            contract,
        ])
