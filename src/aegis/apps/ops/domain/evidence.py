"""调查过程中采集的证据。"""

from datetime import datetime
from uuid import UUID


class Evidence:
    """记录某次调查执行采集到的一条观测证据"""
    def __init__(
        self,
        evidence_id:UUID,
        run_id:UUID,
        source:str,
        summary:str,
        collected_at:datetime,
    ) -> None:
        self.evidence_id = evidence_id
        self.run_id = run_id
        self.source = source
        self.summary = summary
        self.collected_at = collected_at
