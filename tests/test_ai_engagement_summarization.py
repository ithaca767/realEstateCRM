import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import app as app_module
from services import openai_client


class SummarizationServiceTests(unittest.TestCase):

    def test_configured_transcript_limit(self):
        self.assertEqual(
            openai_client.MAX_SUMMARIZE_TRANSCRIPT_CHARS,
            100_000,
        )

    @patch("services.openai_client._get_openai_client")
    @patch("services.openai_client.get_openai_config")
    def test_supported_transcripts_are_sent_without_truncation(
        self, get_config, get_client
    ):
        get_config.return_value = SimpleNamespace(
            api_key="synthetic-test-key",
            model_summarize="synthetic-test-model",
            timeout_seconds=30,
        )

        client = get_client.return_value
        client.responses.create.return_value = SimpleNamespace(
            output_text="Synthetic summary"
        )

        for length in (100, 25_001, 75_000, 100_000):
            with self.subTest(length=length):
                transcript = "x" * length

                result = openai_client.call_summarize_model(
                    system_prompt="Synthetic system prompt",
                    instruction_prompt="Synthetic instructions",
                    user_transcript=transcript,
                )

                self.assertEqual(result, "Synthetic summary")

                kwargs = client.responses.create.call_args.kwargs

                self.assertEqual(
                    kwargs["input"][-1]["content"],
                    "[BEGIN USER TRANSCRIPT]\n"
                    + transcript
                    + "\n[END USER TRANSCRIPT]",
                )

        self.assertEqual(client.responses.create.call_count, 4)

    @patch("services.openai_client._get_openai_client")
    @patch("services.openai_client.get_openai_config")
    def test_oversized_transcript_rejected_before_initialization(
        self, get_config, get_client
    ):
        with self.assertRaises(
            openai_client.AITranscriptTooLongError
        ) as raised:
            openai_client.call_summarize_model(
                system_prompt="Synthetic prompt",
                instruction_prompt="Synthetic instructions",
                user_transcript="x" * 100_001,
            )

        self.assertIn("100,000", str(raised.exception))
        get_config.assert_not_called()
        get_client.assert_not_called()

    @patch("services.openai_client._get_openai_client")
    @patch("services.openai_client.get_openai_config")
    def test_empty_transcript_rejected_before_initialization(
        self, get_config, get_client
    ):
        with self.assertRaises(ValueError):
            openai_client.call_summarize_model(
                system_prompt="Synthetic prompt",
                instruction_prompt="Synthetic instructions",
                user_transcript="   ",
            )

        get_config.assert_not_called()
        get_client.assert_not_called()


class SummarizationRouteTests(unittest.TestCase):

    endpoint = "/api/ai/engagements/summarize"

    def setUp(self):
        self.original_config = {
            key: app_module.app.config[key]
            for key in ("TESTING", "SECRET_KEY")
        }

        self.original_user_callback = (
            app_module.login_manager._user_callback
        )

        self.addCleanup(self.restore_app_state)

        app_module.app.config.update(
            TESTING=True,
            SECRET_KEY="synthetic-summarization-test-secret",
        )

        self.client = app_module.app.test_client()

        self.conn = MagicMock()
        self.cur = self.conn.cursor.return_value

        self.get_db = self.start_patch(
            "app.get_db", return_value=self.conn
        )

        self.guard = self.start_patch(
            "app.ensure_ai_allowed_and_reset_if_needed",
            return_value=SimpleNamespace(
                daily_requests_used=2,
                daily_request_limit=20,
                monthly_spend_cents=0,
                monthly_cap_cents=1000,
            ),
        )

        self.increment = self.start_patch(
            "app.increment_ai_usage_on_success"
        )

        self.real_summarize_model = (
            openai_client.call_summarize_model
        )

        self.model = self.start_patch(
            "services.openai_client.call_summarize_model",
            return_value="Synthetic model response",
        )

        self.parse = self.start_patch(
            "app.parse_engagement_summary_output",
            return_value={
                "one_sentence_summary": "Synthetic recap",
                "crm_narrative_summary": "Synthetic narrative",
                "suggested_follow_up_items": [],
            },
        )

        self.login()

    def restore_app_state(self):
        app_module.app.config.update(self.original_config)
        app_module.login_manager._user_callback = (
            self.original_user_callback
        )

    def start_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def login(self, role="owner"):
        user = app_module.User({
            "id": 101,
            "email": "synthetic@example.com",
            "role": role,
            "is_active": True,
            "timezone_name": "America/New_York",
        })

        app_module.login_manager._user_callback = (
            lambda requested_id: (
                user if str(requested_id) == "101" else None
            )
        )

        with self.client.session_transaction() as session:
            session["_user_id"] = "101"
            session["_fresh"] = True

    def assert_no_ai_processing(self):
        self.model.assert_not_called()
        self.parse.assert_not_called()
        self.increment.assert_not_called()
        self.conn.commit.assert_not_called()

    def assert_owned_lookup(self, engagement_id):
        self.cur.execute.assert_called_once()

        sql, params = self.cur.execute.call_args.args

        self.assertIn(
            "WHERE id = %s AND user_id = %s",
            " ".join(sql.split()),
        )

        self.assertEqual(params, (engagement_id, 101))

    def test_valid_draft_summarization(self):
        response = self.client.post(
            self.endpoint,
            json={"transcript": "Synthetic draft"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["ok"])
        self.assertIsNone(response.json["data"]["engagement_id"])
        self.assertIsNone(response.json["data"]["contact_id"])

        self.cur.execute.assert_not_called()

        self.assertEqual(
            self.model.call_args.kwargs["user_transcript"],
            "Synthetic draft",
        )

        self.increment.assert_called_once_with(
            self.conn, 101, add_spend_cents=0
        )

        self.conn.commit.assert_called_once()

    def test_long_draft_preserves_entire_transcript(self):
        transcript = "x" * 75_000

        response = self.client.post(
            self.endpoint,
            json={"transcript": transcript},
        )

        self.assertEqual(response.status_code, 200)

        self.assertEqual(
            self.model.call_args.kwargs["user_transcript"],
            transcript,
        )

        self.increment.assert_called_once()

    def test_owned_engagement_uses_saved_transcript(self):
        self.cur.fetchone.return_value = {
            "id": 77,
            "contact_id": 55,
            "transcript_raw": "Synthetic saved transcript",
            "notes": "Synthetic notes",
        }

        response = self.client.post(
            self.endpoint,
            json={"engagement_id": 77},
        )

        self.assertEqual(response.status_code, 200)
        self.assert_owned_lookup(77)

        self.assertEqual(
            self.model.call_args.kwargs["user_transcript"],
            "Synthetic saved transcript",
        )

        self.assertEqual(
            response.json["data"]["contact_id"], 55
        )

    def test_owned_engagement_uses_draft_override(self):
        self.cur.fetchone.return_value = {
            "id": 77,
            "contact_id": 55,
            "transcript_raw": "Synthetic saved transcript",
            "notes": "Synthetic notes",
        }

        response = self.client.post(
            self.endpoint,
            json={
                "engagement_id": 77,
                "transcript": "Synthetic edited transcript",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assert_owned_lookup(77)

        self.assertEqual(
            self.model.call_args.kwargs["user_transcript"],
            "Synthetic edited transcript",
        )

        self.assertEqual(
            response.json["data"]["contact_id"], 55
        )

    def test_owned_engagement_falls_back_to_notes(self):
        self.cur.fetchone.return_value = {
            "id": 77,
            "contact_id": 55,
            "transcript_raw": "",
            "notes": "Synthetic saved notes",
        }

        response = self.client.post(
            self.endpoint,
            json={"engagement_id": 77},
        )

        self.assertEqual(response.status_code, 200)
        self.assert_owned_lookup(77)

        self.assertEqual(
            self.model.call_args.kwargs["user_transcript"],
            "Synthetic saved notes",
        )

    def test_owner_cannot_summarize_foreign_engagement(self):
        self.cur.fetchone.return_value = None

        response = self.client.post(
            self.endpoint,
            json={"engagement_id": 202},
        )

        self.assertEqual(response.status_code, 404)
        self.assert_owned_lookup(202)
        self.assert_no_ai_processing()

    def test_owner_cannot_bypass_ownership_with_override(self):
        self.cur.fetchone.return_value = None

        response = self.client.post(
            self.endpoint,
            json={
                "engagement_id": 202,
                "transcript": "Synthetic override",
            },
        )

        self.assertEqual(response.status_code, 404)
        self.assert_owned_lookup(202)
        self.assert_no_ai_processing()

    def test_regular_user_cannot_bypass_ownership(self):
        self.login(role="user")
        self.cur.fetchone.return_value = None

        response = self.client.post(
            self.endpoint,
            json={
                "engagement_id": 202,
                "transcript": "Synthetic override",
            },
        )

        self.assertEqual(response.status_code, 404)
        self.assert_owned_lookup(202)
        self.assert_no_ai_processing()

    def test_oversized_transcript_returns_descriptive_error(self):
        self.model.side_effect = (
            openai_client.AITranscriptTooLongError(
                "Transcript exceeds 100,000 characters."
            )
        )

        response = self.client.post(
            self.endpoint,
            json={"transcript": "x" * 100_001},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json["error"]["code"],
            "transcript_too_long",
        )

        self.assertIn(
            "100,000", response.json["error"]["message"]
        )

        self.parse.assert_not_called()
        self.increment.assert_not_called()
        self.conn.commit.assert_not_called()
        self.conn.rollback.assert_called_once()

    def test_non_text_transcript_is_rejected(self):
        for value in (123, [], {}, True):
            with self.subTest(value=value):
                response = self.client.post(
                    self.endpoint,
                    json={"transcript": value},
                )

                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json["error"]["code"],
                    "invalid_request",
                )

        self.get_db.assert_not_called()
        self.guard.assert_not_called()
        self.assert_no_ai_processing()

    def test_empty_draft_is_rejected(self):
        response = self.client.post(
            self.endpoint,
            json={"transcript": "   "},
        )

        self.assertEqual(response.status_code, 400)
        self.get_db.assert_not_called()
        self.assert_no_ai_processing()

    def test_empty_saved_engagement_is_rejected(self):
        self.cur.fetchone.return_value = {
            "id": 77,
            "contact_id": 55,
            "transcript_raw": "",
            "notes": "",
        }

        response = self.client.post(
            self.endpoint,
            json={"engagement_id": 77},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json["error"]["code"],
            "empty_transcript",
        )

        self.assert_no_ai_processing()

    def test_upstream_failure_does_not_increment_usage(self):
        self.model.side_effect = (
            openai_client.OpenAIUpstreamError(
                "Synthetic upstream failure"
            )
        )

        response = self.client.post(
            self.endpoint,
            json={"transcript": "Synthetic draft"},
        )

        self.assertEqual(response.status_code, 500)
        self.parse.assert_not_called()
        self.increment.assert_not_called()
        self.conn.commit.assert_not_called()
        self.conn.rollback.assert_called_once()


    def test_ai_guard_denial_stops_before_model(self):
        from services.ai_guard import AIGuardError

        self.guard.side_effect = AIGuardError(
            "ai_disabled",
            "AI access is disabled.",
        )

        response = self.client.post(
            self.endpoint,
            json={"transcript": "Synthetic draft"},
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(response.json["ok"])

        self.guard.assert_called_once_with(
            self.conn, 101
        )

        self.cur.execute.assert_not_called()
        self.assert_no_ai_processing()
        self.conn.rollback.assert_called_once()
        self.conn.close.assert_called_once()

    def test_actual_service_length_validation(self):
        self.model.side_effect = self.real_summarize_model

        with patch(
            "services.openai_client.get_openai_config"
        ) as get_config, patch(
            "services.openai_client._get_openai_client"
        ) as get_client:

            response = self.client.post(
                self.endpoint,
                json={"transcript": "x" * 100_001},
            )

        self.assertEqual(response.status_code, 400)

        self.assertEqual(
            response.json["error"]["code"],
            "transcript_too_long",
        )

        self.assertIn(
            "100,000", response.json["error"]["message"]
        )

        get_config.assert_not_called()
        get_client.assert_not_called()

        self.parse.assert_not_called()
        self.increment.assert_not_called()
        self.conn.commit.assert_not_called()
        self.conn.rollback.assert_called_once()


if __name__ == "__main__":
    unittest.main()
