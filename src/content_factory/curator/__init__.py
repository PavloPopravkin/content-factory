"""AI curator: turns a batch of raw material into proposed slots (PLAN-PLATFORM section 11, F3)."""
import json
from pathlib import Path

CONTRACT_PATH = Path(__file__).with_name("contract.json")
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
BOT_BATCH_MEDIA_LIMIT = CONTRACT["properties"]["slots"]["items"]["properties"]["media"]["maxItems"]
