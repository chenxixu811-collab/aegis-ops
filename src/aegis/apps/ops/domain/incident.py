"""事故领域对象。"""

from uuid import UUID


class Incident:
    """记录 Agies Ops 登记的一次运维事故"""
    
    def __init__(
        self,
        incident_id:UUID,
        affected_service:str,
        summary:str,
    ) -> None:
        self.incident_id = incident_id
        self.affected_service = affected_service
        self.summary = summary
        self.status = "open"
