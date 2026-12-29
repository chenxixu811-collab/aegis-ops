import json

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from httpx import Request
from openai import APITimeoutError

from aegis.apps.ops.agent.prompts.order_api import (
    F02_DIAGNOSIS_PROMPT,
)
from aegis.apps.ops.agent.prompts.inventory_worker import (
    INVENTORY_DIAGNOSIS_PROMPT,
)
from aegis.apps.ops.agent.model_factory import (
    create_inventory_model_client,
    create_order_model_client,
    create_order_config_model_client,
)

from aegis.harness.deepseek_client import (
    DeepSeekModelClient,
)

from aegis.harness.model_client import (
    ModelRequest,
    ModelTimeoutError,
    ModelUnavailableError,
    FinalDiagnosis,
)


class F02DeepSeekClientTest(TestCase):

    def setUp(self):

        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "DEEPSEEK_API_KEY": "test-key",
                    "DEEPSEEK_BASE_URL": "http://example.invalid",
                    "DEEPSEEK_MODEL": "test-model",
                    "DEEPSEEK_TIMEOUT_SECONDS": "10",
                    "DEEPSEEK_MAX_RETRIES": "0",
                },
            )
        )

        openai_class = self.enterContext(
            patch("aegis.harness.deepseek_client.OpenAI")
        )

        self.client = (
            openai_class.return_value.__enter__.return_value
        )

        self.request = ModelRequest(
            incident_summary="Order requests are failing",
            affected_service="order-api",
            tools=(),
        )

        self.model = create_order_model_client()

    def set_response(self, action=None, evidence_ids=()):

        content = json.dumps({
            "summary": "Incident evidence is insufficient.",
            "evidence_call_ids": list(evidence_ids),
            "suggested_action": action,
        })

        self.client.chat.completions.create.return_value = (
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=content,
                            tool_calls=None,
                        )
                    )
                ]
            )
        )

    def test_f02_prompt_is_used(self):

        self.set_response()

        result = self.model.decide(self.request)

        kwargs = (
            self.client.chat.completions.create.call_args.kwargs
        )

        messages = kwargs["messages"]

        self.assertEqual(
            messages[0]["content"],
            F02_DIAGNOSIS_PROMPT,
        )

        self.assertIsInstance(result, FinalDiagnosis)
        self.assertIsNone(result.suggested_action)

    def test_reject_disallowed_recovery_action(self):

        self.set_response(action="resume_worker")

        with self.assertRaises(ValueError):
            self.model.decide(self.request)

    def test_reject_fabricated_evidence(self):

        self.set_response(
            evidence_ids=("fabricated-call-id",),
        )

        with self.assertRaises(ValueError):
            self.model.decide(self.request)

    def test_sdk_timeout_has_distinct_compatible_exception(self):
        self.client.chat.completions.create.side_effect = APITimeoutError(request=Request("POST", "https://example.invalid"))
        with self.assertRaises(ModelTimeoutError) as error:
            self.model.decide(self.request)
        self.assertIsInstance(error.exception, ModelUnavailableError)

    def test_inventory_factory_preserves_prompt(self):

        self.set_response()

        model = create_inventory_model_client()

        request = ModelRequest(
            incident_summary="Inventory backlog",
            affected_service="inventory-worker",
            tools=(),
        )

        model.decide(request)

        messages = (
            self.client.chat.completions.create
            .call_args.kwargs["messages"]
        )

        self.assertEqual(messages[0]["content"], INVENTORY_DIAGNOSIS_PROMPT)

    def test_inventory_factory_preserves_allowed_actions(self):
        model = create_inventory_model_client()
        request = ModelRequest(
            incident_summary="Inventory backlog",
            affected_service="inventory-worker",
            tools=(),
        )

        for action in ("resume_worker", "restore_worker_processing_config"):
            with self.subTest(action=action):
                self.set_response(action=action)
                self.assertEqual(model.decide(request).suggested_action, action)

        self.set_response(action="unknown_action")
        with self.assertRaises(ValueError):
            model.decide(request)

    def test_all_ops_model_factories_request_json_explicitly(self):
        # DeepSeek rejects json_object mode when messages omit the word JSON.
        for factory in (
            create_inventory_model_client,
            create_order_model_client,
            create_order_config_model_client,
        ):
            with self.subTest(factory=factory.__name__):
                self.set_response()
                factory().decide(self.request)
                kwargs = self.client.chat.completions.create.call_args.kwargs
                self.assertEqual(kwargs["response_format"], {"type": "json_object"})
                self.assertIn("json", kwargs["messages"][0]["content"].lower())

    def test_generic_client_has_no_default_business_actions(self):
        model = DeepSeekModelClient(system_prompt="Investigate using read-only tools.")
        self.set_response(action="resume_worker")
        with self.assertRaises(ValueError):
            model.decide(self.request)
