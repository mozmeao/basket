from unittest.mock import MagicMock, patch

from django.contrib import messages
from django.contrib.admin.sites import site

import pytest

from basket.contact import intake_tasks
from basket.contact.admin import FormDeliveryInline, FormRouteAdmin, FormSubmissionAdmin
from basket.contact.backends import salesforce as sf
from basket.contact.intake_tasks import DELIVERY_TASKS
from basket.contact.models import FormDelivery, FormDestination, FormRoute, FormSubmission


def test_form_route_and_submission_are_registered():
    assert FormRoute in site._registry
    assert FormSubmission in site._registry


@pytest.fixture
def route(db):
    return FormRoute.objects.create(form_id="enterprise-contact", name="Enterprise Contact", active=True, created_by="dev@example.com")


@pytest.fixture
def admin_instance():
    return FormRouteAdmin(FormRoute, site)


@pytest.mark.django_db
class TestTestDeliveryAction:
    def test_no_active_destinations_warns(self, admin_instance, route, rf):
        request = rf.get("/admin/")
        with patch.object(admin_instance, "message_user") as message_user:
            admin_instance.test_delivery(request, FormRoute.objects.filter(pk=route.pk))

        message_user.assert_called_once()
        assert "no active destinations" in message_user.call_args.args[1]

    def test_successful_delivery_creates_submission_and_reports_success(self, admin_instance, route, rf):
        FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={}, field_map={}, active=True)
        request = rf.get("/admin/")

        mock_deliver = MagicMock()
        with (
            patch.dict(DELIVERY_TASKS, {"gsheet": mock_deliver}),
            patch.object(admin_instance, "message_user") as message_user,
        ):
            admin_instance.test_delivery(request, FormRoute.objects.filter(pk=route.pk))

        mock_deliver.assert_called_once()
        assert FormSubmission.objects.filter(route=route).exists()
        assert "delivered successfully" in message_user.call_args.args[1]

    def test_failed_delivery_reports_error(self, admin_instance, route, rf):
        FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={}, field_map={}, active=True)
        request = rf.get("/admin/")

        with (
            patch.dict(DELIVERY_TASKS, {"gsheet": MagicMock(side_effect=Exception("boom"))}),
            patch.object(admin_instance, "message_user") as message_user,
        ):
            admin_instance.test_delivery(request, FormRoute.objects.filter(pk=route.pk))

        assert "failed" in message_user.call_args.args[1]

    def test_permanent_salesforce_rejection_reports_the_recorded_error(self, admin_instance, route, rf):
        FormDestination.objects.create(
            route=route,
            dest_type="salesforce",
            label="Salesforce",
            config={},
            field_map={"email": "Email", "last_name": "LastName", "company": "Company"},
            active=True,
        )
        request = rf.get("/admin/")

        with (
            patch.object(intake_tasks, "create_lead_with_task") as create_lead_with_task,
            patch.object(
                intake_tasks,
                "describe_lead_fields",
                return_value={name: {"label": name, "type": "string", "values": []} for name in ("Email", "LastName", "Company")},
            ),
            patch("basket.contact.admin.sample_lead_values", return_value={}),
            patch.object(intake_tasks, "sentry_capture"),
            patch.object(admin_instance, "message_user") as message_user,
        ):
            create_lead_with_task.side_effect = sf.SalesforceError("Salesforce HTTP 400: DUPLICATES_DETECTED")
            admin_instance.test_delivery(request, FormRoute.objects.filter(pk=route.pk))

        message, level = message_user.call_args.args[1:3]
        assert "failed" in message
        assert "DUPLICATES_DETECTED" in message
        assert level == messages.ERROR

    def test_dummy_data_covers_every_mapped_field(self, admin_instance, route, rf):
        # Regression: dummy data used to cover only email/first_name.
        FormDestination.objects.create(
            route=route,
            dest_type="gsheet",
            label="Sheet",
            config={},
            field_map={"email": "Email", "first_name": "First Name", "Deployment Size": "Deployment Size"},
            active=True,
        )
        request = rf.get("/admin/")

        mock_deliver = MagicMock()
        with (
            patch.dict(DELIVERY_TASKS, {"gsheet": mock_deliver}),
            patch.object(admin_instance, "message_user"),
        ):
            admin_instance.test_delivery(request, FormRoute.objects.filter(pk=route.pk))

        submission = FormSubmission.objects.get(route=route)
        assert "Deployment Size" in submission.payload["data"]
        assert submission.payload["data"]["Deployment Size"].startswith("basket-admin-test_")
        mock_deliver.assert_called_once()

    def test_dummy_data_is_clearly_marked_as_test_data(self, admin_instance, route, rf):
        # This writes to real destinations, so values must be obviously synthetic.
        FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={}, field_map={"email": "Email"}, active=True)
        request = rf.get("/admin/")

        with (
            patch.dict(DELIVERY_TASKS, {"gsheet": MagicMock()}),
            patch.object(admin_instance, "message_user"),
        ):
            admin_instance.test_delivery(request, FormRoute.objects.filter(pk=route.pk))

        submission = FormSubmission.objects.get(route=route)
        assert submission.payload["data"]["email"].startswith("basket-admin-test_")
        assert submission.payload["data"]["email"].endswith("@example.invalid")

    def test_salesforce_destination_gets_values_salesforce_accepts(self, admin_instance, route, rf):
        FormDestination.objects.create(
            route=route,
            dest_type="salesforce",
            label="Salesforce",
            config={},
            field_map={"work_email": "Email", "last_name": "LastName", "company": "Company", "timeline": "Timeline__c"},
            active=True,
        )
        request = rf.get("/admin/")

        mock_deliver = MagicMock()
        with (
            patch.dict(DELIVERY_TASKS, {"salesforce": mock_deliver}),
            patch("basket.contact.admin.sample_lead_values", return_value={"timeline": "Now"}) as sample_lead_values,
            patch.object(admin_instance, "message_user") as message_user,
        ):
            admin_instance.test_delivery(request, FormRoute.objects.filter(pk=route.pk))

        mock_deliver.assert_called_once()
        sample_lead_values.assert_called_once_with(
            {"work_email": "Email", "last_name": "LastName", "company": "Company", "timeline": "Timeline__c"},
            "basket-admin-test_email@example.invalid",
        )
        data = FormSubmission.objects.get(route=route).payload["data"]
        assert data["timeline"] == "Now"
        assert data["last_name"] == "basket-admin-test_last_name"
        assert "delivered successfully" in message_user.call_args.args[1]

    def test_salesforce_timestamp_checkboxes_are_ticked(self, admin_instance, route, rf):
        FormDestination.objects.create(
            route=route,
            dest_type="salesforce",
            label="Salesforce",
            config={"timestamp_fields": {"opt_in": "Website_Terms_Accepted_Date__c"}},
            field_map={"last_name": "LastName", "company": "Company"},
            active=True,
        )
        with (
            patch.dict(DELIVERY_TASKS, {"salesforce": MagicMock()}),
            patch("basket.contact.admin.sample_lead_values", return_value={}),
            patch.object(admin_instance, "message_user"),
        ):
            admin_instance.test_delivery(rf.get("/admin/"), FormRoute.objects.filter(pk=route.pk))

        assert FormSubmission.objects.get(route=route).payload["data"]["opt_in"] is True

    def test_salesforce_lookup_failure_still_runs_the_delivery_to_report_it(self, admin_instance, route, rf):
        FormDestination.objects.create(
            route=route, dest_type="salesforce", label="Salesforce", config={}, field_map={"last_name": "LastName", "company": "Company"}, active=True
        )
        mock_deliver = MagicMock()
        with (
            patch.dict(DELIVERY_TASKS, {"salesforce": mock_deliver}),
            patch("basket.contact.admin.sample_lead_values", side_effect=sf.SalesforceError("Salesforce is not configured")),
            patch.object(admin_instance, "message_user"),
        ):
            admin_instance.test_delivery(rf.get("/admin/"), FormRoute.objects.filter(pk=route.pk))

        mock_deliver.assert_called_once()

    def test_unsupported_destination_type_is_skipped_with_a_warning(self, admin_instance, route, rf):
        FormDestination.objects.create(route=route, dest_type="webhook", label="Old", config={}, field_map={}, active=True)
        request = rf.get("/admin/")

        with patch.object(admin_instance, "message_user") as message_user:
            admin_instance.test_delivery(request, FormRoute.objects.filter(pk=route.pk))

        assert "unsupported dest_type" in message_user.call_args.args[1]

    def test_inactive_destinations_are_skipped(self, admin_instance, route, rf):
        FormDestination.objects.create(route=route, dest_type="gsheet", label="Sheet", config={}, field_map={}, active=False)
        request = rf.get("/admin/")

        with patch.object(admin_instance, "message_user") as message_user:
            admin_instance.test_delivery(request, FormRoute.objects.filter(pk=route.pk))

        assert "no active destinations" in message_user.call_args.args[1]


@pytest.mark.django_db
class TestFormSubmissionAdmin:
    def test_cannot_be_added_changed_or_deleted_via_admin(self):
        admin_instance = FormSubmissionAdmin(FormSubmission, site)
        assert admin_instance.has_add_permission(None) is False
        assert admin_instance.has_change_permission(None) is False
        assert admin_instance.has_delete_permission(None) is False

    def test_shows_per_destination_deliveries_read_only(self):
        inline = FormDeliveryInline(FormSubmission, site)
        assert FormDeliveryInline in FormSubmissionAdmin.inlines
        assert inline.has_add_permission(None) is False
        assert inline.can_delete is False
        assert set(inline.readonly_fields) == {"destination", "status", "row_number", "external_id", "error"}


@pytest.mark.django_db
class TestResendFailedDeliveriesAction:
    @pytest.fixture
    def admin_instance(self):
        return FormSubmissionAdmin(FormSubmission, site)

    @pytest.fixture
    def submission(self, route):
        return FormSubmission.objects.create(route=route, payload={"data": {}}, status="failed")

    def destination(self, route, dest_type="gsheet", active=True):
        return FormDestination.objects.create(route=route, dest_type=dest_type, label=dest_type, config={}, field_map={}, active=active)

    def resend(self, admin_instance, rf, submission, gsheet_task, salesforce_task):
        with (
            patch.dict(DELIVERY_TASKS, {"gsheet": gsheet_task, "salesforce": salesforce_task}),
            patch.object(admin_instance, "message_user") as message_user,
        ):
            admin_instance.resend_failed_deliveries(rf.get("/admin/"), FormSubmission.objects.filter(pk=submission.pk))
        return message_user

    def test_requeues_each_failed_delivery_on_its_own_task(self, admin_instance, rf, route, submission):
        sheet = self.destination(route, "gsheet")
        salesforce = self.destination(route, "salesforce")
        FormDelivery.objects.create(submission=submission, destination=sheet, status="failed")
        FormDelivery.objects.create(submission=submission, destination=salesforce, status="failed")
        gsheet_task, salesforce_task = MagicMock(), MagicMock()

        message_user = self.resend(admin_instance, rf, submission, gsheet_task, salesforce_task)

        gsheet_task.delay.assert_called_once_with(submission.id, sheet.id)
        salesforce_task.delay.assert_called_once_with(submission.id, salesforce.id)
        assert "Queued 2 failed deliveries" in message_user.call_args.args[1]

    def test_delivered_and_queued_deliveries_are_left_alone(self, admin_instance, rf, route, submission):
        FormDelivery.objects.create(submission=submission, destination=self.destination(route, "gsheet"), status="delivered")
        FormDelivery.objects.create(submission=submission, destination=self.destination(route, "salesforce"), status="queued")
        gsheet_task, salesforce_task = MagicMock(), MagicMock()

        message_user = self.resend(admin_instance, rf, submission, gsheet_task, salesforce_task)

        gsheet_task.delay.assert_not_called()
        salesforce_task.delay.assert_not_called()
        assert "No failed deliveries" in message_user.call_args.args[1]

    def test_inactive_destinations_are_skipped(self, admin_instance, rf, route, submission):
        FormDelivery.objects.create(submission=submission, destination=self.destination(route, "gsheet", active=False), status="failed")
        gsheet_task = MagicMock()

        self.resend(admin_instance, rf, submission, gsheet_task, MagicMock())

        gsheet_task.delay.assert_not_called()

    def test_unknown_destination_types_are_skipped(self, admin_instance, rf, route, submission):
        FormDelivery.objects.create(submission=submission, destination=self.destination(route, "webhook"), status="failed")

        message_user = self.resend(admin_instance, rf, submission, MagicMock(), MagicMock())

        assert "No failed deliveries" in message_user.call_args.args[1]

    def test_only_selected_submissions_are_resent(self, admin_instance, rf, route, submission):
        other = FormSubmission.objects.create(route=route, payload={"data": {}}, status="failed")
        sheet = self.destination(route, "gsheet")
        FormDelivery.objects.create(submission=submission, destination=sheet, status="failed")
        FormDelivery.objects.create(submission=other, destination=sheet, status="failed")
        gsheet_task = MagicMock()

        message_user = self.resend(admin_instance, rf, submission, gsheet_task, MagicMock())

        gsheet_task.delay.assert_called_once_with(submission.id, sheet.id)
        assert "Queued 1 failed delivery " in message_user.call_args.args[1]

    def test_action_is_registered(self, admin_instance):
        assert "resend_failed_deliveries" in FormSubmissionAdmin.actions

    def test_a_delivery_is_claimed_once_so_a_double_click_enqueues_it_once(self, admin_instance, rf, route, submission):
        FormDelivery.objects.create(submission=submission, destination=self.destination(route, "gsheet"), status="failed")
        gsheet_task = MagicMock()

        self.resend(admin_instance, rf, submission, gsheet_task, MagicMock())
        self.resend(admin_instance, rf, submission, gsheet_task, MagicMock())

        gsheet_task.delay.assert_called_once()
        assert FormDelivery.objects.get(submission=submission).status == "queued"

    def test_a_failed_enqueue_puts_the_delivery_back_to_failed(self, admin_instance, rf, route, submission):
        # Otherwise it would sit in queued with no job, where resend can't find it.
        FormDelivery.objects.create(submission=submission, destination=self.destination(route, "gsheet"), status="failed")
        gsheet_task = MagicMock()
        gsheet_task.delay.side_effect = ConnectionError("redis down")

        message_user = self.resend(admin_instance, rf, submission, gsheet_task, MagicMock())

        assert FormDelivery.objects.get(submission=submission).status == "failed"
        message, level = message_user.call_args.args[1:3]
        assert message_user.call_count == 1
        assert "Could not queue gsheet for resend: redis down" in message
        assert level == messages.ERROR

    @pytest.mark.parametrize(("perms", "allowed"), [(set(), False), ({"contact.change_formdelivery"}, True)])
    def test_resend_needs_change_permission_on_deliveries(self, admin_instance, rf, perms, allowed):
        request = rf.get("/admin/")
        request.user = MagicMock(has_perm=lambda perm: perm in perms)
        assert admin_instance.has_resend_permission(request) is allowed


def test_test_delivery_action_needs_change_permission():
    assert FormRouteAdmin.test_delivery.allowed_permissions == ["change"]


@pytest.mark.django_db
def test_route_change_page_renders_public_intake_fieldset(admin_client, route):
    response = admin_client.get(f"/admin/contact/formroute/{route.pk}/change/")
    assert response.status_code == 200
    content = response.content.decode()
    assert "Public intake" in content
    assert 'name="allowed_origins"' in content
