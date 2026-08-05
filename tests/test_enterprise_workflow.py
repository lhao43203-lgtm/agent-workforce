from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_workforce.coordinator import Coordinator
from agent_workforce.service import Workforce, WorkforceError
from tests.test_organization_coordinator import ClaimingOrganizationPlatform


class EnterpriseWorkflowTests(unittest.TestCase):
    def test_fourteen_roles_route_contract_work_by_role_id_and_receiver_owns_its_task(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce = Workforce(project)
            try:
                workforce.initialize(mode="auto")
                workforce.set_auto_gate("READY", {"source": "enterprise-workflow-test"})
                workforce.organization_bootstrap(
                    template_id="enterprise-web-saas-14",
                    template_version=1,
                    command_id="bootstrap-enterprise-workflow",
                    session_id="enterprise-controller",
                )
                platform = ClaimingOrganizationPlatform(project)
                coordinated = Coordinator(
                    project, platform=platform, worker_id="enterprise-workflow-onboarder"
                ).run_until_idle(max_actions=100)
                self.assertEqual(coordinated["failed"], 0)
                sessions = {payload["alias"]: thread_id for thread_id, payload in platform.turns}
                self.assertEqual(len(sessions), 14)

                source_task = workforce.create_task(
                    session_id=sessions["solution-architect"],
                    objective="Define the frontend/backend employee contract",
                    acceptance_criteria=["Backend owns its implementation task and returns task_id"],
                    status="IN_PROGRESS",
                )
                backend_role_id = workforce.role_status("backend-engineer")["role_id"]
                request_id = "enterprise-contract-request-v1"
                body = {
                    "kind": "WORK_REQUEST",
                    "request_id": request_id,
                    "source_task_id": source_task["task_id"],
                    "objective": "Implement the server contract from the accepted ADR",
                    "acceptance_criteria": ["Contract integration test passes"],
                }
                sent = workforce.send_message(
                    session_id=sessions["solution-architect"],
                    recipient=backend_role_id,
                    body=json.dumps(body, ensure_ascii=False),
                    idempotency_key=request_id,
                    task_id=source_task["task_id"],
                )
                received = workforce.receive_messages(
                    session_id=sessions["backend-engineer"], message_id=sent["message_id"]
                )[0]
                backend_task = workforce.create_task(
                    session_id=sessions["backend-engineer"],
                    objective=body["objective"],
                    acceptance_criteria=body["acceptance_criteria"],
                    status="READY",
                )
                with self.assertRaises(WorkforceError) as missing_receiver_task:
                    workforce.ack_message(
                        session_id=sessions["backend-engineer"],
                        message_id=sent["message_id"],
                        attempt_token=received["attempt_token"],
                        handler="enterprise-work-request",
                        result={"request_id": request_id},
                    )
                self.assertEqual(
                    missing_receiver_task.exception.code, "WORK_REQUEST_TASK_REQUIRED"
                )
                with self.assertRaises(WorkforceError) as sender_owned_task:
                    workforce.ack_message(
                        session_id=sessions["backend-engineer"],
                        message_id=sent["message_id"],
                        attempt_token=received["attempt_token"],
                        handler="enterprise-work-request",
                        result={"request_id": request_id, "task_id": source_task["task_id"]},
                    )
                self.assertEqual(sender_owned_task.exception.code, "WORK_REQUEST_TASK_REQUIRED")
                acked = workforce.ack_message(
                    session_id=sessions["backend-engineer"],
                    message_id=sent["message_id"],
                    attempt_token=received["attempt_token"],
                    handler="enterprise-work-request",
                    result={"request_id": request_id, "task_id": backend_task["task_id"]},
                )

                self.assertEqual(sent["recipient_role_id"], backend_role_id)
                self.assertEqual(acked["status"], "ACKED")
                self.assertEqual(backend_task["owner_role_id"], backend_role_id)
                with self.assertRaises(WorkforceError) as cross_role_update:
                    workforce.update_task(
                        session_id=sessions["solution-architect"],
                        task_id=backend_task["task_id"],
                        expected_version=backend_task["version"],
                        status="IN_PROGRESS",
                    )
                self.assertEqual(cross_role_update.exception.code, "UNAUTHORIZED_ROLE")
                self.assertEqual(workforce.doctor()["database_status"], "PASS")
            finally:
                workforce.close()


if __name__ == "__main__":
    unittest.main()
