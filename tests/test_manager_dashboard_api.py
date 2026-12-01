"""HTTP contract tests for GET /api/manager/dashboard/overview.

These run without PostgreSQL: the DB session and the dashboard service are
replaced, so they check routing, auth, query validation and the response
contract the React dashboard relies on (see DineBook src/features/manager/
api/managerDashboardApi.js and tests/fixtures/manager-dashboard.json).
"""

import json
import unittest
import uuid
from datetime import date
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.core.config import settings
from app.db.database import get_db
from app.main import app
from app.routers.auth.manager_auth import current_manager
from app.routers.manager import manager_dashboard as dashboard_router
from app.schemas.manager_dashboard import DashboardQuery, DashboardResponse

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "manager_dashboard_response.json").read_text())
DASHBOARD_PATH = "/api/manager/dashboard/overview"


class FakeManager:
    def __init__(self):
        self.id = uuid.uuid4()


class ManagerDashboardApiTests(unittest.TestCase):
    def setUp(self):
        rate_limit = mock.patch.object(settings, "rate_limit_enabled", False)
        rate_limit.start()
        self.addCleanup(rate_limit.stop)

        self.db = object()
        app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)

        self.manager = FakeManager()
        self.restaurant = object()
        self.calls = []

        def fake_restaurant(manager, db):
            self.calls.append(("restaurant", manager, db))
            return self.restaurant

        def fake_dashboard(db, restaurant, manager, params):
            self.calls.append(("dashboard", restaurant, manager, params))
            return DashboardResponse.model_validate(FIXTURE)

        for name, fake in (("get_manager_restaurant", fake_restaurant), ("dashboard", fake_dashboard)):
            patcher = mock.patch.object(dashboard_router, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.client = TestClient(app)

    def sign_in(self):
        app.dependency_overrides[current_manager] = lambda: self.manager

    def test_route_is_registered_in_openapi(self):
        paths = app.openapi()["paths"]
        # The frontend must call this exact path; the bare prefix is not a route.
        self.assertIn("get", paths[DASHBOARD_PATH])

    def test_unauthenticated_request_is_rejected(self):
        response = self.client.get(DASHBOARD_PATH)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.calls, [])

    def test_invalid_session_cookie_is_rejected(self):
        self.client.cookies.set("dinebook_access_token", "not-a-jwt")
        response = self.client.get(DASHBOARD_PATH)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.calls, [])

    def test_authenticated_manager_gets_dashboard_for_own_restaurant(self):
        self.sign_in()
        response = self.client.get(DASHBOARD_PATH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), DashboardResponse.model_validate(FIXTURE).model_dump(mode="json"))
        # Restaurant is resolved from the signed-in manager, never from the request.
        self.assertEqual(self.calls[0], ("restaurant", self.manager, self.db))
        self.assertIs(self.calls[1][1], self.restaurant)
        self.assertIs(self.calls[1][2], self.manager)

    def test_response_has_fields_the_frontend_reads(self):
        self.sign_in()
        body = self.client.get(DASHBOARD_PATH).json()
        for key in (
            "period",
            "overview",
            "revenue",
            "revenue_chart",
            "popular_items",
            "operations",
            "customers",
            "reviews",
            "live",
            "payment_methods",
        ):
            self.assertIn(key, body)

    def test_filters_are_passed_to_the_service(self):
        self.sign_in()
        response = self.client.get(
            DASHBOARD_PATH,
            params={
                "start_date": "2026-11-01",
                "end_date": "2026-11-30",
                "group_by": "week",
                "popular_sort": "revenue",
            },
        )
        self.assertEqual(response.status_code, 200)
        params = self.calls[1][3]
        self.assertIsInstance(params, DashboardQuery)
        self.assertEqual((params.start_date, params.end_date), (date(2026, 11, 1), date(2026, 11, 30)))
        self.assertEqual((params.group_by, params.popular_sort), ("week", "revenue"))

    def test_invalid_filters_are_rejected(self):
        self.sign_in()
        cases = [
            {"start_date": "2026-11-01"},  # end_date missing
            {"start_date": "2026-11-30", "end_date": "2026-11-01"},  # reversed
            {"group_by": "hour"},
            {"popular_sort": "name"},
            {"restaurant_id": str(uuid.uuid4())},  # cannot pick another restaurant
        ]
        for params in cases:
            with self.subTest(params=params):
                self.assertEqual(self.client.get(DASHBOARD_PATH, params=params).status_code, 422)
        self.assertEqual(self.calls, [])

    def test_manager_without_restaurant_gets_404_detail(self):
        self.sign_in()
        from fastapi import HTTPException

        with mock.patch.object(
            dashboard_router,
            "get_manager_restaurant",
            side_effect=HTTPException(404, "No restaurant is linked to this manager account."),
        ):
            response = self.client.get(DASHBOARD_PATH)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "No restaurant is linked to this manager account.")


if __name__ == "__main__":
    unittest.main()
