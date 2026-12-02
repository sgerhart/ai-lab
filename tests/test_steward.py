"""FEAT-022 / IWO-107 — Steward access manifest and standing goals."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "platform" / "src"))

from ai_lab_platform.agent_definitions import AgentDefinitionStore
from ai_lab_platform.agent_scheduler import tick
from ai_lab_platform.policy import load_policy
from ai_lab_platform.steward import (
    StewardError,
    access_manifest,
    background_tools,
    classify_tool,
    close_goal,
    create_goal,
    get_email_policy,
    get_goal,
    list_activity,
    list_goals,
    note_wake_finished,
    pause_goal,
    save_email_policy,
    update_goal,
    wake_due,
)


class ManifestTests(unittest.TestCase):
    def test_personal_tools_are_classified(self) -> None:
        policy = load_policy("personal")
        classes = access_manifest(policy)
        named = [name for names in classes.values() for name in names]
        self.assertCountEqual(named, list(policy.allowed_tools))
        self.assertIn("vault_read", classes["see"])
        self.assertIn("vault_write", classes["draft"])
        self.assertIn("schedule_create", classes["approval"])
        self.assertIn("consult_frontier", classes["approval"])
        self.assertNotIn("vault_write", classes["see"])

    def test_unknown_tool_is_never(self) -> None:
        self.assertEqual(classify_tool("send_mail"), "never")
        self.assertEqual(classify_tool("home_read"), "never")


class GoalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "steward" / "goals.json"
        self.when = datetime(2026, 10, 18, 9, 0, tzinfo=ZoneInfo("America/New_York"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _goal(self, **kwargs):
        body = {
            "title": "Classroom notes",
            "intent": "Keep the classroom notes current.",
            "wake_cron": "0 9 * * *",
            "see_tools": ["vault_read", "files_read"],
            "path": self.path,
        }
        body.update(kwargs)
        return create_goal(**body)

    def test_create_and_list(self) -> None:
        created = self._goal()
        listed = list_goals(path=self.path)
        self.assertEqual(len(listed), 1)
        goal = listed[0]
        self.assertEqual(goal["id"], created["id"])
        self.assertEqual(goal["title"], "Classroom notes")
        self.assertEqual(goal["intent"], "Keep the classroom notes current.")
        self.assertEqual(goal["status"], "active")
        self.assertEqual(goal["see_tools"], ["vault_read", "files_read"])
        fetched = get_goal(goal["id"], path=self.path)
        self.assertEqual(fetched["id"], goal["id"])
        with self.assertRaises(StewardError):
            get_goal("0" * 32, path=self.path)
        mode = self.path.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_update_goal(self) -> None:
        goal = self._goal()
        updated = update_goal(
            goal["id"],
            title="Updated Title",
            intent="Updated Intent",
            wake_cron="0 10 * * *",
            see_tools=["vault_read", "files_list"],
            path=self.path,
        )
        self.assertEqual(updated["title"], "Updated Title")
        self.assertEqual(updated["intent"], "Updated Intent")
        self.assertEqual(updated["wake_cron"], "0 10 * * *")
        self.assertEqual(updated["see_tools"], ["vault_read", "files_list"])

        # Refuses bad cron
        with self.assertRaises(StewardError):
            update_goal(goal["id"], wake_cron="bad cron", path=self.path)

        # Refuses draft/approval tool
        with self.assertRaises(StewardError):
            update_goal(goal["id"], see_tools=["vault_write"], path=self.path)

        # Closed goal cannot be modified
        close_goal(goal["id"], path=self.path)
        with self.assertRaises(StewardError):
            update_goal(goal["id"], title="Attempt After Close", path=self.path)

    def test_email_policy_round_trip(self) -> None:
        vault = Path(self.tmp.name) / "vault"
        policy = get_email_policy(vault_root=vault)
        self.assertTrue(policy["ok"])
        self.assertIn("Humble Bundle", policy["whitelist"])
        self.assertIn("TUMI", policy["direct_trash"])

        # Add to whitelist
        saved = save_email_policy(action="add_whitelist", item="Custom VIP", vault_root=vault)
        self.assertIn("Custom VIP", saved["whitelist"])

        # Add to direct trash via add_direct_trash alias
        saved_trash = save_email_policy(action="add_direct_trash", item="Word Daily", vault_root=vault)
        self.assertIn("Word Daily", saved_trash["direct_trash"])

        # Add to auto archive via add_auto_archive alias
        saved_archive = save_email_policy(action="add_auto_archive", item="Threads", vault_root=vault)
        self.assertIn("Threads", saved_archive["auto_archive"])

        # Remove from whitelist
        removed = save_email_policy(action="remove_whitelist", item="Custom VIP", vault_root=vault)
        self.assertNotIn("Custom VIP", removed["whitelist"])

    def test_refuses_draft_approval_and_unknown_tools(self) -> None:
        with self.assertRaises(StewardError) as caught:
            self._goal(
                see_tools=["vault_read", "vault_write", "schedule_create", "consult_frontier", "send_mail"]
            )
        message = str(caught.exception)
        self.assertIn("refused", message)
        for name in ("vault_write", "schedule_create", "consult_frontier", "send_mail"):
            self.assertIn(name, message)
        self.assertEqual(list_goals(path=self.path), [])

    def test_background_tools_stay_on_the_see_list(self) -> None:
        goal = self._goal(see_tools=["files_read", "nexus_search", "vault_read"])
        allowed = background_tools(goal)
        see = set(access_manifest()["see"])
        draft = set(access_manifest()["draft"])
        approval = set(access_manifest()["approval"])
        self.assertTrue(set(allowed) <= see)
        self.assertTrue(set(allowed).isdisjoint(draft))
        self.assertTrue(set(allowed).isdisjoint(approval))
        widened = dict(goal)
        widened["see_tools"] = ["vault_read", "vault_write", "schedule_create", "send_mail"]
        self.assertEqual(background_tools(widened), ["vault_read"])

    def test_tick_marks_due_goal_once_without_a_model_run(self) -> None:
        from ai_lab_platform.steward import mark_due

        goal = self._goal()
        calls: list[str] = []

        def runner(definition) -> dict:
            calls.append(definition.id)
            return {"id": "run-1", "status": "queued"}

        def mark(when: datetime) -> list[dict]:
            return mark_due(when, path=self.path)

        store = AgentDefinitionStore(Path(self.tmp.name) / "defs.sqlite")
        first = tick(
            store,
            run_definition=runner,
            now=self.when,
            state_path=Path(self.tmp.name) / "schedule-state.json",
            mark_goals=mark,
        )
        self.assertEqual(calls, [])
        self.assertEqual(len(first["steward_marked"]), 1)
        self.assertEqual(first["steward_marked"][0]["id"], goal["id"])
        marked_at = list_goals(path=self.path)[0]["last_due_at"]
        self.assertTrue(marked_at)

        second = tick(
            store,
            run_definition=runner,
            now=self.when,
            state_path=Path(self.tmp.name) / "schedule-state.json",
            mark_goals=mark,
        )
        self.assertEqual(second["steward_marked"], [])
        self.assertEqual(list_goals(path=self.path)[0]["last_due_at"], marked_at)
        self.assertEqual(calls, [])

    def test_paused_and_closed_goals_are_not_marked(self) -> None:
        from ai_lab_platform.steward import mark_due

        paused = self._goal(title="Paused")
        closed = self._goal(title="Closed", see_tools=["report_read"])
        pause_goal(paused["id"], path=self.path)
        close_goal(closed["id"], path=self.path)
        listed = list_goals(path=self.path)
        self.assertEqual(sorted(item["status"] for item in listed), ["done", "paused"])
        self.assertEqual(mark_due(self.when, path=self.path), [])
        self.assertTrue(all(item["last_due_at"] is None for item in list_goals(path=self.path)))


class WakeTests(unittest.TestCase):
    def setUp(self) -> None:
        from ai_lab_platform.store import SqliteStore

        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "steward" / "goals.json"
        self.store = SqliteStore(Path(self.tmp.name) / "wo.sqlite")
        self.when = datetime(2026, 10, 18, 9, 0, tzinfo=ZoneInfo("America/New_York"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _goal(self) -> dict:
        return create_goal(
            title="Classroom notes",
            intent="Keep the classroom notes current.",
            wake_cron="0 9 * * *",
            see_tools=["files_read", "vault_read"],
            path=self.path,
        )

    def test_due_goal_enqueues_one_read_only_run_and_activity(self) -> None:
        goal = self._goal()
        first = wake_due(
            self.when,
            store=self.store,
            path=self.path,
            model="fake-instruct",
            backend="fake",
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["activity_status"], "queued")
        runs = self.store.list_agent_runs(None)
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual(run.status.value, "queued")
        self.assertEqual(run.agent, "personal")
        self.assertEqual(run.billing_class.value, "local")
        self.assertEqual(run.steward_goal_id, goal["id"])
        self.assertEqual(run.mcp_server_ids, [])
        self.assertEqual(run.tool_ceiling, ["files_read", "vault_read"])
        for forbidden in ("vault_write", "schedule_create", "consult_frontier", "research"):
            self.assertNotIn(forbidden, run.tool_ceiling)
        activity = list_activity(path=self.path)
        self.assertEqual(activity[0]["run_id"], run.id)
        self.assertEqual(activity[0]["status"], "queued")
        mode = (self.path.with_name("activity.json")).stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

        second = wake_due(
            self.when,
            store=self.store,
            path=self.path,
            model="fake-instruct",
            backend="fake",
        )
        self.assertEqual(second, [])
        self.assertEqual(len(self.store.list_agent_runs(None)), 1)

    def test_wake_denies_a_draft_tool_and_records_the_result(self) -> None:
        from ai_lab_platform.agent_loop import step_agent_run
        from ai_lab_platform.model_router import CompletionResponse, ModelRouter
        from ai_lab_platform.model_router import BillingClass
        from ai_lab_platform.tool_runtime import ToolContext

        goal = self._goal()
        wake_due(
            self.when,
            store=self.store,
            path=self.path,
            model="fake-instruct",
            backend="capture",
        )
        run = self.store.list_agent_runs(None)[0]
        run.tool_ceiling = ["vault_read", "vault_write", "consult_frontier"]
        captured: dict = {}

        class CaptureBackend:
            billing_class = BillingClass.LOCAL

            def complete(self, request):
                captured["system"] = request.system
                return CompletionResponse(
                    model=request.model,
                    backend="capture",
                    text='TOOL vault_write {"category": "facts", "slug": "no", "body": "no"}',
                    billing_class=BillingClass.LOCAL,
                )

            def health(self) -> dict:
                return {"ok": True, "backend": "capture"}

        ctx = ToolContext(
            workspace_root=Path(self.tmp.name) / "work",
            artifact_root=Path(self.tmp.name) / "work" / "artifacts",
            vault_root=Path(self.tmp.name) / "vault",
        )
        finished = step_agent_run(
            run,
            router=ModelRouter(backends={"capture": CaptureBackend()}, default_backend="capture"),
            store_put=self.store.put_agent_run,
            ctx=ctx,
        )
        self.assertEqual(finished.status.value, "failed")
        self.assertEqual(finished.error, "tool_denied:vault_write")
        self.assertNotIn("vault_write", captured["system"])
        self.assertIn("vault_read", captured["system"])
        noted = note_wake_finished(finished, path=self.path)
        self.assertIsNotNone(noted)
        self.assertEqual(noted["status"], "failed")
        self.assertIn("vault_write", noted["note"])


try:
    from fastapi.testclient import TestClient
    from langgraph.checkpoint.memory import MemorySaver

    from ai_lab_platform.control_app import create_control_app
    from ai_lab_platform.model_router import ModelRouter
    from ai_lab_platform.settings import Settings
    from ai_lab_platform.store import SqliteStore

    _HAS_FASTAPI = True
except ImportError:  # pragma: no cover
    _HAS_FASTAPI = False


@unittest.skipUnless(_HAS_FASTAPI, "fastapi not installed")
class StewardApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        app = create_control_app(
            store=SqliteStore(Path(self.tmp.name) / "wo.sqlite"),
            checkpointer=MemorySaver(),
            token="lab-token",
            settings=Settings(auth_mode="token", agent_worker=False),
            dispatch=lambda _payload: {"ok": True, "detail": "unused"},
            model_router=ModelRouter(backends={}),
        )
        app.state.steward_goals_path = Path(self.tmp.name) / "steward" / "goals.json"
        self.client = TestClient(app)
        self.headers = {"Authorization": "Bearer lab-token"}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_page_links_goals_and_activity(self) -> None:
        page = self.client.get("/steward")
        self.assertEqual(page.status_code, 200)
        for needle in (
            'id="goal-form"',
            'id="goal-title"',
            'id="presence"',
            'id="see-tools"',
            'id="goals"',
            'id="activity"',
            "Keep watch",
            "/static/steward.js",
        ):
            self.assertIn(needle, page.text)
        script = self.client.get("/static/steward.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("/v1/steward/goals/", script.text)
        self.assertIn('"pause"', script.text)
        self.assertIn('"close"', script.text)
        self.assertIn("/v1/steward/activity", script.text)
        self.assertIn("textContent", script.text)
        self.assertNotIn("innerHTML", script.text)
        self.assertIn("updatePillsState", script.text)
        home = self.client.get("/")
        self.assertIn('id="nav-steward"', home.text)
        self.assertIn('href="/steward"', home.text)
        chrome = self.client.get("/static/chrome.js")
        self.assertIn('href: "/steward"', chrome.text)

    def test_policy_api_persists_items_and_sets_no_cache_headers(self) -> None:
        # GET returns default policy and no-store headers
        res = self.client.get("/v1/steward/policy", headers=self.headers)
        self.assertEqual(res.status_code, 200)
        self.assertIn("no-store", res.headers.get("Cache-Control", ""))
        body = res.json()
        self.assertTrue(body["ok"])

        # POST add_direct_trash persists Word Daily
        post_res = self.client.post(
            "/v1/steward/policy",
            json={"action": "add_direct_trash", "item": "Word Daily"},
            headers=self.headers,
        )
        self.assertEqual(post_res.status_code, 200)
        self.assertIn("no-store", post_res.headers.get("Cache-Control", ""))
        self.assertIn("Word Daily", post_res.json()["direct_trash"])

        # POST add_auto_archive persists Threads
        post_arch = self.client.post(
            "/v1/steward/policy",
            json={"action": "add_auto_archive", "item": "Threads"},
            headers=self.headers,
        )
        self.assertEqual(post_arch.status_code, 200)
        self.assertIn("Threads", post_arch.json()["auto_archive"])

        # Subsequent GET retains both items across calls
        get_after = self.client.get("/v1/steward/policy", headers=self.headers)
        self.assertEqual(get_after.status_code, 200)
        data = get_after.json()
        self.assertIn("Word Daily", data["direct_trash"])
        self.assertIn("Threads", data["auto_archive"])

    def test_routes_require_auth_and_round_trip_a_goal(self) -> None:
        denied = self.client.get("/v1/steward/goals")
        self.assertEqual(denied.status_code, 401)
        activity = self.client.get("/v1/steward/activity", headers=self.headers)
        self.assertEqual(activity.status_code, 200)
        self.assertEqual(activity.json()["activity"], [])
        access = self.client.get("/v1/steward/access", headers=self.headers)
        self.assertEqual(access.status_code, 200)
        self.assertIn("vault_read", access.json()["classes"]["see"])
        self.assertNotIn("vault_write", access.json()["classes"]["see"])

        created = self.client.post(
            "/v1/steward/goals",
            headers=self.headers,
            json={
                "title": "Watch the notes",
                "intent": "Notice when the notes change.",
                "wake_cron": "15 8 * * *",
                "see_tools": ["files_read"],
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        body = created.json()
        self.assertEqual(body["status"], "active")
        self.assertEqual(body["see_tools"], ["files_read"])
        listed = self.client.get("/v1/steward/goals", headers=self.headers)
        self.assertEqual(listed.json()["goals"][0]["title"], "Watch the notes")

        refused = self.client.post(
            "/v1/steward/goals",
            headers=self.headers,
            json={
                "title": "Too wide",
                "intent": "no",
                "wake_cron": "15 8 * * *",
                "see_tools": ["vault_write"],
            },
        )
        self.assertEqual(refused.status_code, 400)

        paused = self.client.post(f"/v1/steward/goals/{body['id']}/pause", headers=self.headers)
        self.assertEqual(paused.status_code, 200)
        self.assertEqual(paused.json()["status"], "paused")
        resumed = self.client.post(f"/v1/steward/goals/{body['id']}/resume", headers=self.headers)
        self.assertEqual(resumed.status_code, 200)
        self.assertEqual(resumed.json()["status"], "active")
        woken = self.client.post(f"/v1/steward/goals/{body['id']}/wake", headers=self.headers)
        self.assertEqual(woken.status_code, 200)
        self.assertTrue(woken.json()["ok"])
        self.assertEqual(woken.json()["entry"]["status"], "queued")
        closed = self.client.post(f"/v1/steward/goals/{body['id']}/close", headers=self.headers)
        self.assertEqual(closed.status_code, 200)
        self.assertEqual(closed.json()["status"], "done")
        refused_wake = self.client.post(f"/v1/steward/goals/{body['id']}/wake", headers=self.headers)
        self.assertEqual(refused_wake.status_code, 409)
        refused_resume = self.client.post(f"/v1/steward/goals/{body['id']}/resume", headers=self.headers)
        self.assertEqual(refused_resume.status_code, 409)
        again = self.client.get("/v1/steward/goals", headers=self.headers)
        self.assertEqual(len(again.json()["goals"]), 1)

        # Autonomy mode endpoints
        auto_get = self.client.get("/v1/steward/autonomy", headers=self.headers)
        self.assertEqual(auto_get.status_code, 200)
        self.assertEqual(auto_get.json()["mode"], "copilot")

        auto_set = self.client.post("/v1/steward/autonomy", headers=self.headers, json={"mode": "guardian"})
        self.assertEqual(auto_set.status_code, 200)
        self.assertEqual(auto_set.json()["mode"], "guardian")

        auto_get2 = self.client.get("/v1/steward/autonomy", headers=self.headers)
        self.assertEqual(auto_get2.json()["mode"], "guardian")

        auto_bad = self.client.post("/v1/steward/autonomy", headers=self.headers, json={"mode": "invalid_mode"})
        self.assertEqual(auto_bad.status_code, 400)

        # Goal update endpoint (PATCH)
        goal_to_patch = self.client.post(
            "/v1/steward/goals",
            headers=self.headers,
            json={
                "title": "Initial Goal",
                "intent": "Initial intent",
                "wake_cron": "0 8 * * *",
                "see_tools": ["vault_read"],
            },
        ).json()
        patched = self.client.patch(
            f"/v1/steward/goals/{goal_to_patch['id']}",
            headers=self.headers,
            json={"title": "Patched Goal", "wake_cron": "0 11 * * *"},
        )
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()["title"], "Patched Goal")
        self.assertEqual(patched.json()["wake_cron"], "0 11 * * *")

        # Policy endpoints (GET and POST)
        pol_get = self.client.get("/v1/steward/policy", headers=self.headers)
        self.assertEqual(pol_get.status_code, 200)
        self.assertTrue(pol_get.json()["ok"])
        self.assertIn("Humble Bundle", pol_get.json()["whitelist"])

        pol_post = self.client.post(
            "/v1/steward/policy",
            headers=self.headers,
            json={"action": "add_whitelist", "item": "Delta Airlines"},
        )
        self.assertEqual(pol_post.status_code, 200)
        self.assertIn("Delta Airlines", pol_post.json()["whitelist"])

        # Gmail sweep endpoint
        with patch("ai_lab_platform.gmail.GmailClient.has_token", return_value=True), \
             patch("ai_lab_platform.gmail.GmailClient.batch_trash_threads", return_value={"ok": True, "trashed_count": 5, "sample_snippets": ["Test"]}), \
             patch("ai_lab_platform.gmail.GmailClient.get_mailbox_stats", return_value={"messages_total": 100}):
            sweep_res = self.client.post("/v1/gmail/sweep", headers=self.headers, json={"query": "category:promotions", "limit": 50})
            self.assertEqual(sweep_res.status_code, 200)
            self.assertTrue(sweep_res.json()["ok"])
            self.assertEqual(sweep_res.json()["trashed_count"], 5)

        # Gmail sweep archive endpoint
        with patch("ai_lab_platform.gmail.GmailClient.has_token", return_value=True), \
             patch("ai_lab_platform.gmail.GmailClient.batch_archive_threads", return_value={"ok": True, "archived_count": 100, "sample_snippets": ["LinkedIn"]}), \
             patch("ai_lab_platform.gmail.GmailClient.get_mailbox_stats", return_value={"messages_total": 100}):
            sweep_arc = self.client.post("/v1/gmail/sweep", headers=self.headers, json={"query": "from:linkedin.com", "limit": 100, "action": "archive"})
            self.assertEqual(sweep_arc.status_code, 200)
            self.assertTrue(sweep_arc.json()["ok"])
            self.assertEqual(sweep_arc.json()["archived_count"], 100)
            self.assertEqual(sweep_arc.json()["action"], "archive")

        # Gmail sweep dry-run
        with patch("ai_lab_platform.gmail.GmailClient.has_token", return_value=True), \
             patch("ai_lab_platform.gmail.GmailClient.search_threads", return_value=[{"id": "t1", "subject": "Promo"}]):
            sweep_dry = self.client.post("/v1/gmail/sweep", headers=self.headers, json={"query": "category:promotions", "dry_run": True})
            self.assertEqual(sweep_dry.status_code, 200)
            self.assertTrue(sweep_dry.json()["dry_run"])
            self.assertEqual(sweep_dry.json()["match_count"], 1)

        # Gmail burndown endpoint
        mock_burndown = {
            "ok": True,
            "starting_unread": 26900,
            "ending_unread": 450,
            "target_unread": 500,
            "total_swept": 26450,
            "total_trashed": 21000,
            "total_archived": 5450,
            "batches_run": 3,
            "target_reached": True,
            "breakdown": [],
            "note": "Autonomous burndown complete",
        }
        with patch("ai_lab_platform.gmail.GmailClient.has_token", return_value=True), \
             patch("ai_lab_platform.gmail.GmailClient.burndown_sweep", return_value=mock_burndown), \
             patch("ai_lab_platform.gmail.GmailClient.get_mailbox_stats", return_value={"messages_total": 100}):
            bd_res = self.client.post("/v1/gmail/burndown", headers=self.headers, json={"target_unread": 500, "max_batches": 3, "batch_size": 500})
            self.assertEqual(bd_res.status_code, 200)
            self.assertTrue(bd_res.json()["ok"])
            self.assertEqual(bd_res.json()["result"]["total_swept"], 26450)
            self.assertTrue(bd_res.json()["result"]["target_reached"])


class McpStewardTests(unittest.TestCase):
    def setUp(self) -> None:
        import json
        from ai_lab_platform.store import SqliteStore

        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "steward" / "goals.json"
        self.store = SqliteStore(Path(self.tmp.name) / "wo.sqlite")
        self.mcp_path = Path(self.tmp.name) / "mcp-servers.json"
        self.when = datetime(2026, 10, 18, 9, 0, tzinfo=ZoneInfo("America/New_York"))

        server = {
            "id": "mock-mcp",
            "label": "Mock MCP Service",
            "origin": "third-party",
            "transport": "stdio",
            "command": "true",
            "args": [],
            "network_policy": "none",
            "credential_ref": "",
            "capabilities": [
                {"name": "search_data", "permission_class": "read"},
                {"name": "delete_data", "permission_class": "privileged"},
            ],
            "bindings": [
                {"agent_id": "personal", "capabilities": ["search_data", "delete_data"]},
            ],
            "listed": True,
            "enabled": True,
        }
        self.mcp_path.write_text(json.dumps({"servers": [server]}), encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {"AI_LAB_MCP_SERVERS": str(self.mcp_path)})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_mcp_read_tools_join_manifest_see(self) -> None:
        manifest = access_manifest()
        self.assertIn("mcp/mock-mcp/search_data", manifest["see"])
        self.assertIn("mcp/mock-mcp/delete_data", manifest["approval"])
        self.assertNotIn("mcp/mock-mcp/delete_data", manifest["see"])

    def test_goal_with_mcp_read_tool(self) -> None:
        goal = create_goal(
            title="Watch MCP search",
            intent="Inspect mock service",
            wake_cron="0 9 * * *",
            see_tools=["files_read", "mcp/mock-mcp/search_data"],
            path=self.path,
        )
        self.assertEqual(goal["see_tools"], ["files_read", "mcp/mock-mcp/search_data"])
        self.assertEqual(goal["mcp_server_ids"], ["mock-mcp"])

        with self.assertRaises(StewardError) as caught:
            create_goal(
                title="Privileged MCP",
                intent="no",
                wake_cron="0 9 * * *",
                see_tools=["mcp/mock-mcp/delete_data"],
                path=self.path,
            )
        self.assertIn("refused", str(caught.exception))

    def test_wake_with_mcp_read_tool(self) -> None:
        from unittest.mock import patch
        from ai_lab_platform.agent_loop import step_agent_run
        from ai_lab_platform.model_router import BillingClass, CompletionResponse, ModelRouter
        from ai_lab_platform.tool_runtime import ToolContext

        goal = create_goal(
            title="Watch MCP search",
            intent="Inspect mock service",
            wake_cron="0 9 * * *",
            see_tools=["files_read", "mcp/mock-mcp/search_data"],
            path=self.path,
        )
        woken = wake_due(
            self.when,
            store=self.store,
            path=self.path,
            model="fake-instruct",
            backend="capture",
        )
        self.assertEqual(len(woken), 1)
        run = self.store.list_agent_runs(None)[0]
        self.assertEqual(run.mcp_server_ids, ["mock-mcp"])
        self.assertEqual(run.tool_ceiling, ["files_read", "mcp/mock-mcp/search_data"])

        captured = {}

        class CaptureBackend:
            billing_class = BillingClass.LOCAL

            def complete(self, request):
                captured["system"] = request.system
                if "Observations from tools" in request.prompt:
                    return CompletionResponse(
                        model=request.model,
                        backend="capture",
                        text="FINAL Found 2 items from MCP.",
                        billing_class=BillingClass.LOCAL,
                    )
                return CompletionResponse(
                    model=request.model,
                    backend="capture",
                    text='TOOL mcp/mock-mcp/search_data {"query": "test"}',
                    billing_class=BillingClass.LOCAL,
                )

            def health(self) -> dict:
                return {"ok": True, "backend": "capture"}

        ctx = ToolContext(
            workspace_root=Path(self.tmp.name) / "work",
            artifact_root=Path(self.tmp.name) / "work" / "artifacts",
            vault_root=Path(self.tmp.name) / "vault",
        )
        router = ModelRouter(backends={"capture": CaptureBackend()}, default_backend="capture")
        with patch("ai_lab_platform.tool_runtime.call_mcp_tool", return_value={"ok": True, "observation": "search results"}):
            step_1 = step_agent_run(run, router=router, store_put=self.store.put_agent_run, ctx=ctx)
            self.assertEqual(step_1.traces[-1]["kind"], "tool_result")
            self.assertEqual(step_1.traces[-1]["tool"], "mcp/mock-mcp/search_data")
            step_2 = step_agent_run(step_1, router=router, store_put=self.store.put_agent_run, ctx=ctx)
            self.assertEqual(step_2.status.value, "completed")
            self.assertIn("Found 2 items from MCP", step_2.final_result)


class StewardIntelligenceTests(unittest.TestCase):
    def setUp(self) -> None:
        from ai_lab_platform.store import SqliteStore

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.goals_path = Path(self.tmp.name) / "goals.json"
        self.store = SqliteStore(Path(self.tmp.name) / "wo.sqlite")

    def test_feedback_roundtrip(self) -> None:
        from ai_lab_platform.steward import list_feedback, record_feedback

        record_feedback({"sender": "Promo@Spam.com", "action": "dismiss", "category": "promotions"}, path=self.goals_path)
        record_feedback({"sender": "Good@Vip.com", "action": "whitelist", "category": "updates"}, path=self.goals_path)
        entries = list_feedback(path=self.goals_path)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["sender"], "good@vip.com")
        self.assertEqual(entries[0]["action"], "whitelist")
        self.assertEqual(entries[1]["sender"], "promo@spam.com")

    def test_autonomy_wake_modes(self) -> None:
        from ai_lab_platform.steward import create_goal, enqueue_wake, set_autonomy_mode

        goal = create_goal(
            title="Morning Inbox",
            intent="Check inbox",
            wake_cron="0 8 * * *",
            see_tools=["gmail_mailbox_stats", "gmail_search"],
            path=self.goals_path,
        )

        set_autonomy_mode("observer", path=self.goals_path)
        obs_entry = enqueue_wake(goal, store=self.store, model="fake", backend="local", path=self.goals_path)
        obs_run = self.store.get_agent_run(obs_entry["run_id"])
        self.assertEqual(obs_run.tool_ceiling, ["gmail_mailbox_stats", "gmail_search"])
        self.assertIn("OBSERVER (strictly read-only)", obs_run.objective)

        set_autonomy_mode("guardian", path=self.goals_path)
        grd_entry = enqueue_wake(goal, store=self.store, model="fake", backend="local", path=self.goals_path)
        grd_run = self.store.get_agent_run(grd_entry["run_id"])
        self.assertIn("gmail_burndown_sweep", grd_run.tool_ceiling)
        self.assertIn("GUARDIAN", grd_run.objective)

    def test_observer_mode_blocks_mutating_gmail_tools(self) -> None:
        from ai_lab_platform.tool_runtime import ToolContext, _gmail_batch_trash, _gmail_burndown_sweep

        ctx = ToolContext(
            workspace_root=Path(self.tmp.name),
            artifact_root=Path(self.tmp.name),
            vault_root=Path(self.tmp.name),
        )
        with patch("ai_lab_platform.steward.get_autonomy_mode", return_value="observer"):
            res1 = _gmail_batch_trash(ctx, {"query": "category:promotions"})
            res2 = _gmail_burndown_sweep(ctx, {})
        self.assertIn("Blocked:", res1)
        self.assertIn("Observer (read-only) mode", res1)
        self.assertIn("Blocked:", res2)
        self.assertIn("Observer (read-only) mode", res2)

    def test_burndown_sweep_reads_email_policy(self) -> None:
        from ai_lab_platform.gmail import GmailClient

        client = GmailClient()
        captured_queries: list[str] = []

        def fake_batch(query: str, limit: int = 25):
            captured_queries.append(query)
            return {"trashed_count": 0, "archived_count": 0, "sample_snippets": []}

        stats_seq = [
            {"inbox_messages": 600, "inbox_unread": 600},
            {"inbox_messages": 600, "inbox_unread": 600},
        ]
        policy_data = {
            "whitelist": ["vipvendor.com"],
            "direct_trash": ["annoyingpromo.com"],
            "auto_archive": ["noisysocial.net"],
            "misaddressed": [],
        }
        with (
            patch("ai_lab_platform.steward.get_email_policy", return_value=policy_data),
            patch.object(client, "get_mailbox_stats", side_effect=stats_seq),
            patch.object(client, "batch_trash_threads", side_effect=fake_batch),
            patch.object(client, "batch_archive_threads", side_effect=fake_batch),
        ):
            client.burndown_sweep(target_unread=500, max_batches=1, exclude_github=True)

        joined = "\n".join(captured_queries)
        self.assertIn("-from:vipvendor.com", joined)
        self.assertIn("from:annoyingpromo.com", joined)
        self.assertIn("from:noisysocial.net", joined)
        self.assertIn("-from:notifications@github.com", joined)


if __name__ == "__main__":
    unittest.main()
