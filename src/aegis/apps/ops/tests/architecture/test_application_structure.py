"""锁定第二阶段重构后的领域与服务公共接口。"""

from unittest import TestCase

from aegis.apps.ops import domain, service
from aegis.apps.ops.application import (
    backlog_service,
    diagnosis_service,
    errors,
    incident_service,
    recovery_service,
    skill_service,
    verification_service,
    multi_agent_service,
)
from aegis.apps.ops.domain import diagnosis, evidence, incident, metrics, recovery


class ApplicationStructureTest(TestCase):
    def test_domain_public_exports_preserve_identity(self):
        groups = (
            (incident, ("Incident",)),
            (evidence, ("Evidence",)),
            (diagnosis, ("BacklogDiagnosis", "WorkerSlowdownDiagnosis", "OrderPoolDiagnosis")),
            (metrics, ("MetricsBackend", "WORKER_SLOW_MEAN_DURATION_SECONDS", "WorkerProcessingSnapshot",
                       "ConnectionPoolSnapshot", "OrderRequestWindow", "ConnectionPoolWaitWindow")),
            (recovery, ("RecoveryPlan", "RecoveryPlanEvent", "RecoveryVerification", "RecoveryCase")),
        )
        for module, names in groups:
            for name in names:
                with self.subTest(name=name):
                    self.assertIs(getattr(domain, name), getattr(module, name))

    def test_service_public_exports_preserve_identity(self):
        modules = (
            errors,
            incident_service,
            backlog_service,
            diagnosis_service,
            recovery_service,
            verification_service,
            multi_agent_service,
        )
        for name in service.__all__:
            with self.subTest(name=name):
                implementations = [
                    getattr(module, name) for module in modules
                    if getattr(getattr(module, name, None), "__module__", None) == module.__name__
                ]
                self.assertEqual(len(implementations), 1)
                self.assertIs(getattr(service, name), implementations[0])

    def test_skill_definitions_resolve_from_new_module(self):
        self.assertIs(service._validate_order_skill, skill_service._validate_order_skill)
        for skill_id in ("f01", "f02", "f03"):
            with self.subTest(skill=skill_id):
                self.assertTrue((skill_service._SKILL_DIRECTORY / f"{skill_id}.toml").is_file())
