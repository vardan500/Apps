from __future__ import annotations

from typing import Dict, Iterable, Optional

from config import ModelInfoConfig
from schemas import ModelInfo


class ModelCatalog:
    def __init__(self, models: Iterable[ModelInfoConfig]):
        self._by_id: Dict[str, ModelInfo] = {}
        for m in models:
            info = ModelInfo(
                id=m.id,
                display_name=m.display_name,
                deployment_name=m.deployment_name,
                agent_name=m.agent_name,
                agent_version=m.agent_version,
                provider=m.provider,
            )
            self._by_id[m.id.lower()] = info

    def all(self) -> list[ModelInfo]:
        return list(self._by_id.values())

    def get(self, model_id: str) -> Optional[ModelInfo]:
        return self._by_id.get(model_id.lower())
