import re
from unittest.mock import MagicMock, patch

import pytest

from basket.contact import intake_tasks
from basket.contact.backends import salesforce as sf
from basket.contact.intake_tasks import DELIVERY_TASKS, _build_row, _claim_row, deliver_to_email, deliver_to_gsheet, deliver_to_salesforce
from basket.contact.models import FormDelivery, FormDestination, FormRoute, FormSubmission


class TestBuildRow:
    def test_empty_field_map(self):
        assert _build_row({"email": "a@b.com"}, {}, ["Email"]) == []

    def test_simple_mapping(self):
        row = _build_row({"email": "a@b.com", "first_name": "Jane"}, {"email": "Email", "first_name": "First Name"}, ["Email", "First Name"])
        assert row == ["a@b.com", "Jane"]

    def test_fills_gaps_between_mapped_headers(self):
        row = _build_row({"email": "a@b.com", "country": "US"}, {"email": "Email", "country": "Country"}, ["Email", "Middle", "Country"])
        assert row == ["a@b.com", "", "US"]

    def test_unmapped_data_fields_are_dropped(self):
        row = _build_row({"email": "a@b.com", "secret": "shh"}, {"email": "Email"}, ["Email"])
        assert row == ["a@b.com"]

    def test_missing_data_field_becomes_empty_string(self):
        row = _build_row({"email": "a@b.com"}, {"email": "Email", "first_name": "First Name"}, ["Email", "First Name"])
        assert row == ["a@b.com", ""]

    def test_header_reordering_does_not_misalign_values(self):
        row = _build_row(
            {"email": "a@b.com", "first_name": "Jane"},
            {"email": "Email", "first_name": "First Name"},
            ["Extra", "First Name", "Email"],
        )
        assert row == ["", "Jane", "a@b.com"]

    def test_lists_become_one_cell(self):
        # Public multichoice fields are stored as lists, which Sheets rejects as a cell value.
        assert _build_row({"category": ["logo", "domain"]}, {"category": "Category"}, ["Category"]) == ["logo, domain"]

    def test_header_not_found_raises(self):
        with pytest.raises(ValueError, match="not found"):
            _build_row({"email": "a@b.com"}, {"email": "Business Email"}, ["Email"])


@pytest.fixture
def route(db):
    return FormRoute.objects.create(form_id="enterprise-contact", name="Enterprise Contact", active=True, created_by="dev@example.com")


@pytest.fixture
def destination(route):
    return FormDestination.objects.create(
        route=route,
        dest_type="gsheet",
        label="Sheet",
        config={"sheet_id": "sheet-id", "tab": "Responses"},
        field_map={"email": "Email", "first_name": "First Name"},
        active=True,
        next_row=2,
    )


@pytest.fixture
def second_destination(route):
    return FormDestination.objects.create(
        route=route,
        dest_type="gsheet",
        label="Other Sheet",
        config={"sheet_id": "other-sheet", "tab": "Responses"},
        field_map={"email": "Email", "first_name": "First Name"},
        active=True,
        next_row=2,
    )


@pytest.fixture
def submission(route):
    return FormSubmission.objects.create(route=route, payload={"data": {"email": "a@b.com", "first_name": "Jane"}})


@pytest.fixture
def mock_session(settings):
    settings.GOOGLE_SHEETS_CONTACT_CREDENTIALS_JSON = "{}"
    with (
        patch("basket.contact.intake_tasks.Credentials"),
        patch("basket.contact.intake_tasks.AuthorizedSession") as session_cls,
    ):
        session = session_cls.return_value
        # Remembers PUTs so row counts reflect earlier deliveries.
        sheet = {1: ["Email", "First Name"]}

        def fake_get(url, **kwargs):
            response = MagicMock()
            single_row = re.search(r"!(\d+):\1$", url)
            if single_row:
                row = sheet.get(int(single_row.group(1)))
                response.json.return_value = {"values": [row]} if row else {}
            else:
                values = [sheet.get(i, []) for i in range(1, max(sheet) + 1)]
                response.json.return_value = {"values": values}
            return response

        def fake_put(url, **kwargs):
            response = session.put.return_value
            try:
                response.raise_for_status()
            except Exception:
                return response  # a failed write doesn't land in the sheet
            sheet[int(url.rsplit("!A", 1)[1])] = kwargs["json"]["values"][0]
            return response

        session.get.side_effect = fake_get
        session.put.side_effect = fake_put
        session.sheet = sheet
        yield session


@pytest.mark.django_db
class TestDeliverToGsheet:
    def test_writes_row_and_marks_delivered(self, submission, destination, mock_session):
        deliver_to_gsheet(submission.id, destination.id)

        assert any(call.args[0].endswith("/sheet-id/values/'Responses'!1:1") for call in mock_session.get.call_args_list)
        assert mock_session.put.call_args.kwargs["json"]["values"] == [["a@b.com", "Jane"]]
        assert mock_session.put.call_args.args[0].endswith("/sheet-id/values/'Responses'!A2")
        submission.refresh_from_db()
        assert submission.status == "delivered"

    def test_an_already_delivered_submission_is_not_written_again(self, submission, destination, mock_session):
        # A late RQ retry after a resend delivered it.
        FormDelivery.objects.create(submission=submission, destination=destination, status="delivered", row_number=2)

        deliver_to_gsheet(submission.id, destination.id)

        mock_session.put.assert_not_called()

    def test_quotes_tab_names_with_spaces_for_a1_notation(self, route, mock_session):
        # "Form Responses 1" is Google Sheets' default tab name.
        destination = FormDestination.objects.create(
            route=route,
            dest_type="gsheet",
            label="Sheet",
            config={"sheet_id": "sheet-id", "tab": "Form Responses 1"},
            field_map={"email": "Email", "first_name": "First Name"},
            active=True,
            next_row=2,
        )
        submission = FormSubmission.objects.create(route=route, payload={"data": {"email": "a@b.com", "first_name": "Jane"}})

        deliver_to_gsheet(submission.id, destination.id)

        assert any(call.args[0].endswith("/sheet-id/values/'Form Responses 1'!1:1") for call in mock_session.get.call_args_list)
        assert mock_session.put.call_args.args[0].endswith("/sheet-id/values/'Form Responses 1'!A2")

    def test_claims_rows_sequentially_across_deliveries(self, route, destination, mock_session):
        # Regression: values:append misplaced rows when the header row had gaps.
        first = FormSubmission.objects.create(route=route, payload={"data": {"email": "a@b.com", "first_name": "Jane"}})
        second = FormSubmission.objects.create(route=route, payload={"data": {"email": "c@d.com", "first_name": "Bob"}})

        deliver_to_gsheet(first.id, destination.id)
        deliver_to_gsheet(second.id, destination.id)

        first_write, second_write = mock_session.put.call_args_list
        assert first_write.args[0].endswith("!A2")
        assert second_write.args[0].endswith("!A3")
        destination.refresh_from_db()
        assert destination.next_row == 4

    def test_bootstraps_row_counter_from_sheet_when_unset(self, submission, destination, mock_session):
        destination.next_row = None
        destination.save(update_fields=["next_row"])
        mock_session.sheet[2] = ["existing@example.com", "Old"]

        deliver_to_gsheet(submission.id, destination.id)

        assert mock_session.put.call_args.args[0].endswith("!A3")
        destination.refresh_from_db()
        assert destination.next_row == 4

    def test_skips_rows_added_to_the_sheet_after_the_counter_was_set(self, submission, destination, mock_session):
        mock_session.sheet.update({i: ["x@example.com", "X"] for i in range(2, 102)})

        deliver_to_gsheet(submission.id, destination.id)

        assert mock_session.put.call_args.args[0].endswith("!A102")
        destination.refresh_from_db()
        assert destination.next_row == 103

    def test_fills_the_row_freed_by_a_deletion(self, submission, destination, mock_session):
        FormDestination.objects.filter(pk=destination.pk).update(next_row=102)
        mock_session.sheet.update({i: ["x@example.com", "X"] for i in range(2, 101)})

        deliver_to_gsheet(submission.id, destination.id)

        assert mock_session.put.call_args.args[0].endswith("!A101")

    @pytest.mark.parametrize("status", ["queued", "failed"])
    def test_skips_rows_claimed_by_deliveries_not_yet_written(self, route, submission, destination, mock_session, status):
        pending = FormSubmission.objects.create(route=route, payload={"data": {"email": "c@d.com", "first_name": "Bob"}})
        FormDelivery.objects.create(submission=pending, destination=destination, status=status, row_number=5)

        deliver_to_gsheet(submission.id, destination.id)

        assert mock_session.put.call_args.args[0].endswith("!A6")

    def test_ignores_rows_claimed_by_delivered_deliveries(self, route, submission, destination, mock_session):
        done = FormSubmission.objects.create(route=route, payload={"data": {"email": "c@d.com", "first_name": "Bob"}})
        FormDelivery.objects.create(submission=done, destination=destination, status="delivered", row_number=5)

        deliver_to_gsheet(submission.id, destination.id)

        assert mock_session.put.call_args.args[0].endswith("!A2")

    def test_marks_failed_and_reraises_on_error(self, submission, destination, mock_session):
        mock_session.put.return_value.raise_for_status.side_effect = Exception("boom")

        with pytest.raises(Exception, match="boom"):
            deliver_to_gsheet(submission.id, destination.id)

        submission.refresh_from_db()
        assert submission.status == "failed"
        assert FormDelivery.objects.get(submission=submission, destination=destination).error == "boom"

    def test_success_clears_the_error_from_an_earlier_attempt(self, submission, destination, mock_session):
        mock_session.put.return_value.raise_for_status.side_effect = Exception("boom")
        with pytest.raises(Exception, match="boom"):
            deliver_to_gsheet(submission.id, destination.id)

        mock_session.put.return_value.raise_for_status.side_effect = None
        deliver_to_gsheet(submission.id, destination.id)

        assert FormDelivery.objects.get(submission=submission, destination=destination).error == ""

    def test_retry_after_write_failure_reuses_the_same_claimed_row(self, submission, destination, mock_session):
        # Regression: RQ retries from scratch, which used to claim a fresh row each time.
        mock_session.put.return_value.raise_for_status.side_effect = Exception("boom")
        with pytest.raises(Exception, match="boom"):
            deliver_to_gsheet(submission.id, destination.id)

        mock_session.put.return_value.raise_for_status.side_effect = None
        deliver_to_gsheet(submission.id, destination.id)

        first_attempt, retry = mock_session.put.call_args_list
        assert first_attempt.args[0].endswith("!A2")
        assert retry.args[0].endswith("!A2")
        delivery = FormDelivery.objects.get(submission=submission, destination=destination)
        assert delivery.status == "delivered"
        destination.refresh_from_db()
        assert destination.next_row == 3
        submission.refresh_from_db()
        assert submission.status == "delivered"

    def test_retry_claims_a_fresh_row_if_the_claimed_one_was_filled_meanwhile(self, submission, destination, mock_session):
        mock_session.put.return_value.raise_for_status.side_effect = Exception("boom")
        with pytest.raises(Exception, match="boom"):
            deliver_to_gsheet(submission.id, destination.id)

        mock_session.sheet[2] = ["manual@example.com", "Manual"]
        mock_session.put.return_value.raise_for_status.side_effect = None
        deliver_to_gsheet(submission.id, destination.id)

        assert mock_session.put.call_args.args[0].endswith("!A3")
        assert mock_session.sheet[2] == ["manual@example.com", "Manual"]
        delivery = FormDelivery.objects.get(submission=submission, destination=destination)
        assert delivery.row_number == 3
        assert delivery.status == "delivered"

    def test_retry_fills_the_gap_left_by_a_deletion_while_it_waited(self, submission, destination, mock_session):
        mock_session.sheet.update({i: ["x@example.com", "X"] for i in range(2, 102)})
        mock_session.put.return_value.raise_for_status.side_effect = Exception("boom")
        with pytest.raises(Exception, match="boom"):
            deliver_to_gsheet(submission.id, destination.id)
        assert mock_session.put.call_args.args[0].endswith("!A102")

        del mock_session.sheet[101]
        mock_session.put.return_value.raise_for_status.side_effect = None
        deliver_to_gsheet(submission.id, destination.id)

        assert mock_session.put.call_args.args[0].endswith("!A101")
        assert FormDelivery.objects.get(submission=submission, destination=destination).row_number == 101

    def test_retry_keeps_its_empty_row_when_rows_were_appended_below_it(self, submission, destination, mock_session):
        mock_session.put.return_value.raise_for_status.side_effect = Exception("boom")
        with pytest.raises(Exception, match="boom"):
            deliver_to_gsheet(submission.id, destination.id)

        mock_session.sheet.update({i: ["x@example.com", "X"] for i in range(3, 11)})
        mock_session.put.return_value.raise_for_status.side_effect = None
        deliver_to_gsheet(submission.id, destination.id)

        assert mock_session.put.call_args.args[0].endswith("!A2")
        assert FormDelivery.objects.get(submission=submission, destination=destination).row_number == 2

    def test_retry_rewrites_its_own_row_if_the_earlier_write_landed(self, submission, destination, mock_session):
        mock_session.sheet[2] = ["a@b.com", "Jane"]
        FormDelivery.objects.create(submission=submission, destination=destination, status="failed", row_number=2)

        deliver_to_gsheet(submission.id, destination.id)

        assert mock_session.put.call_args.args[0].endswith("!A2")
        assert max(mock_session.sheet) == 2

    def test_retry_recognizes_its_own_row_when_sheets_dropped_trailing_blanks(self, route, destination, mock_session):
        submission = FormSubmission.objects.create(route=route, payload={"data": {"email": "a@b.com"}})
        mock_session.sheet[2] = ["a@b.com"]
        FormDelivery.objects.create(submission=submission, destination=destination, status="failed", row_number=2)

        deliver_to_gsheet(submission.id, destination.id)

        assert mock_session.put.call_args.args[0].endswith("!A2")
        assert mock_session.put.call_args.kwargs["json"]["values"] == [["a@b.com", ""]]
        assert max(mock_session.sheet) == 2

    def test_claim_row_reuses_a_row_claimed_while_waiting_for_the_lock(self, submission, destination, mock_session):
        # `stale` was loaded before a concurrent attempt claimed row 2, so next_row must not move.
        stale = FormDelivery.objects.create(submission=submission, destination=destination)
        FormDelivery.objects.filter(pk=stale.pk).update(row_number=2)
        FormDestination.objects.filter(pk=destination.pk).update(next_row=3)

        assert _claim_row(mock_session, stale, "sheet-id", "Responses") == 2

        destination.refresh_from_db()
        assert destination.next_row == 3
        mock_session.get.assert_not_called()

    def test_submission_fails_if_any_destination_fails(self, submission, destination, second_destination, mock_session):
        # Regression: a later success used to overwrite an earlier failure.
        def fake_put(url, **kwargs):
            response = MagicMock()
            if "other-sheet" in url:
                response.raise_for_status.side_effect = Exception("boom")
            return response

        mock_session.put.side_effect = fake_put

        with pytest.raises(Exception, match="boom"):
            deliver_to_gsheet(submission.id, second_destination.id)
        deliver_to_gsheet(submission.id, destination.id)

        submission.refresh_from_db()
        assert submission.status == "failed"
        assert FormDelivery.objects.get(submission=submission, destination=destination).status == "delivered"
        assert FormDelivery.objects.get(submission=submission, destination=second_destination).status == "failed"

    def test_submission_stays_queued_until_every_destination_delivers(self, submission, destination, second_destination, mock_session):
        FormDelivery.objects.create(submission=submission, destination=destination)
        FormDelivery.objects.create(submission=submission, destination=second_destination)

        deliver_to_gsheet(submission.id, destination.id)
        submission.refresh_from_db()
        assert submission.status == "queued"

        deliver_to_gsheet(submission.id, second_destination.id)
        submission.refresh_from_db()
        assert submission.status == "delivered"

    def test_marks_failed_when_header_not_found(self, route, mock_session):
        destination = FormDestination.objects.create(
            route=route,
            dest_type="gsheet",
            label="Sheet",
            config={"sheet_id": "sheet-id", "tab": "Responses"},
            field_map={"email": "Business Email"},  # not in the mocked header row
            active=True,
        )
        submission = FormSubmission.objects.create(route=route, payload={"data": {"email": "a@b.com"}})

        with pytest.raises(ValueError, match="not found"):
            deliver_to_gsheet(submission.id, destination.id)

        submission.refresh_from_db()
        assert submission.status == "failed"
        mock_session.put.assert_not_called()
        destination.refresh_from_db()
        assert destination.next_row is None
        delivery = FormDelivery.objects.get(submission=submission, destination=destination)
        assert delivery.status == "failed"
        assert delivery.row_number is None


class TestDeliveryTasks:
    def test_every_dest_type_maps_to_its_task(self):
        assert DELIVERY_TASKS == {"gsheet": deliver_to_gsheet, "salesforce": deliver_to_salesforce, "email": deliver_to_email}


@pytest.fixture
def salesforce_destination(route):
    return FormDestination.objects.create(
        route=route,
        dest_type="salesforce",
        label="Salesforce",
        config={"static_fields": {"Company": "[not provided]"}},
        field_map={"email": "Email", "last_name": "LastName"},
        active=True,
    )


@pytest.fixture
def salesforce_submission(route):
    payload = {"data": {"email": "a@b.com", "last_name": "Doe", "ignored": "x"}, "source_url": "https://example.com/form"}
    return FormSubmission.objects.create(route=route, payload=payload, source_url="https://example.com/form")


@pytest.fixture
def mock_salesforce():
    with (
        patch.object(intake_tasks, "create_lead_with_task") as mock,
        patch.object(
            intake_tasks,
            "describe_lead_fields",
            return_value={
                "Email": {"label": "Email", "type": "email", "values": []},
                "LastName": {"label": "Last Name", "type": "string", "values": []},
                "Website_Terms_Accepted__c": {"label": "Website Terms Accepted", "type": "boolean", "values": []},
                "Website_Terms_Accepted_Date__c": {"label": "Website Terms Accepted Date", "type": "datetime", "values": []},
            },
        ),
    ):
        mock.return_value = ("00Q1", "00T1")
        yield mock


@pytest.mark.django_db
class TestDeliverToSalesforce:
    def test_logs_the_submission_and_marks_delivered(self, salesforce_submission, salesforce_destination, mock_salesforce):
        deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)

        lead_fields, task_fields = mock_salesforce.call_args.args
        assert lead_fields == {"Company": "[not provided]", "Email": "a@b.com", "LastName": "Doe"}
        assert task_fields["Subject"] == "Form submission: Enterprise Contact"
        assert task_fields["Status"] == "Completed"
        assert task_fields["Description"].splitlines() == [
            "Email: a@b.com",
            "Last Name: Doe",
            "Source URL: https://example.com/form",
            f"Basket submission ID: {salesforce_submission.id}",
        ]
        delivery = FormDelivery.objects.get(submission=salesforce_submission, destination=salesforce_destination)
        assert (delivery.status, delivery.external_id, delivery.error) == ("delivered", "00Q1", "")
        salesforce_submission.refresh_from_db()
        assert salesforce_submission.status == "delivered"

    def test_a_ticked_terms_checkbox_sets_the_checkbox_and_the_acceptance_time(self, route, salesforce_destination, mock_salesforce):
        salesforce_destination.config = {**salesforce_destination.config, "timestamp_fields": {"opt_in": "Website_Terms_Accepted_Date__c"}}
        salesforce_destination.field_map = {**salesforce_destination.field_map, "opt_in": "Website_Terms_Accepted__c"}
        salesforce_destination.save()
        submission = FormSubmission.objects.create(route=route, payload={"data": {"last_name": "Doe", "opt_in": "on"}})

        deliver_to_salesforce(submission.id, salesforce_destination.id)

        lead_fields, task_fields = mock_salesforce.call_args.args
        accepted = submission.received_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        assert lead_fields["Website_Terms_Accepted__c"] is True
        assert lead_fields["Website_Terms_Accepted_Date__c"] == accepted
        assert lead_fields["LastName"] == "Doe"
        assert f"Website Terms Accepted Date: {accepted}" in task_fields["Description"]

    def test_task_subject_can_be_overridden_in_config(self, salesforce_submission, salesforce_destination, mock_salesforce):
        salesforce_destination.config = {**salesforce_destination.config, "task_subject": "Contact sales form"}
        salesforce_destination.save()

        deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)

        assert mock_salesforce.call_args.args[1]["Subject"] == "Contact sales form"

    def test_submission_without_an_email_is_still_delivered(self, route, salesforce_destination, mock_salesforce):
        submission = FormSubmission.objects.create(route=route, payload={"data": {"last_name": "Doe"}})

        deliver_to_salesforce(submission.id, salesforce_destination.id)

        assert "Email" not in mock_salesforce.call_args.args[0]
        assert FormDelivery.objects.get(submission=submission, destination=salesforce_destination).status == "delivered"

    def test_an_already_delivered_submission_is_not_sent_again(self, salesforce_submission, salesforce_destination, mock_salesforce):
        FormDelivery.objects.create(submission=salesforce_submission, destination=salesforce_destination, status="delivered", external_id="00Q1")

        deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)

        mock_salesforce.assert_not_called()

    @pytest.mark.parametrize(
        "exception",
        [sf.SalesforceError],
    )
    def test_permanent_errors_are_recorded_without_retrying(self, salesforce_submission, salesforce_destination, mock_salesforce, exception):
        error = exception('[{"errorCode": "DUPLICATES_DETECTED"}]')
        mock_salesforce.side_effect = error

        with patch.object(intake_tasks, "sentry_capture") as sentry_capture:
            deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)  # must not raise: a retry can't fix it

        sentry_capture.assert_called_once()
        delivery = FormDelivery.objects.get(submission=salesforce_submission, destination=salesforce_destination)
        assert delivery.status == "failed"
        assert delivery.error == str(error)
        assert delivery.external_id == ""
        salesforce_submission.refresh_from_db()
        assert salesforce_submission.status == "failed"

    @pytest.mark.parametrize(
        "exception",
        [sf.SalesforceRetryableError("down"), RuntimeError("bug")],
    )
    def test_transient_errors_mark_failed_and_reraise_for_a_retry(self, salesforce_submission, salesforce_destination, mock_salesforce, exception):
        mock_salesforce.side_effect = exception

        with pytest.raises(type(exception)):
            deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)

        delivery = FormDelivery.objects.get(submission=salesforce_submission, destination=salesforce_destination)
        assert delivery.status == "failed"
        assert delivery.error == str(exception)
        salesforce_submission.refresh_from_db()
        assert salesforce_submission.status == "failed"

    def test_an_unconfirmed_create_is_recorded_without_retrying(self, salesforce_submission, salesforce_destination, mock_salesforce):
        # Salesforce may have saved the Lead, so an automatic retry could log it twice.
        mock_salesforce.side_effect = sf.SalesforceUnconfirmedError("Lead may exist: check Salesforce before resending")

        with patch.object(intake_tasks, "sentry_capture") as sentry_capture:
            deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)  # must not raise

        sentry_capture.assert_called_once()
        delivery = FormDelivery.objects.get(submission=salesforce_submission, destination=salesforce_destination)
        assert delivery.status == "failed"
        assert "check Salesforce before resending" in delivery.error

    def test_a_field_missing_from_salesforce_is_a_permanent_config_error(self, salesforce_submission, salesforce_destination, mock_salesforce):
        salesforce_destination.field_map = {**salesforce_destination.field_map, "phone": "Phone__c"}
        salesforce_destination.save()

        with patch.object(intake_tasks, "sentry_capture"):
            deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)  # must not raise

        mock_salesforce.assert_not_called()
        delivery = FormDelivery.objects.get(submission=salesforce_submission, destination=salesforce_destination)
        assert delivery.status == "failed"
        assert delivery.error == "Lead fields not found, or hidden from the Salesforce integration user: Phone__c"

    def test_timestamps_replace_a_mapped_field_spelled_differently(self, route, salesforce_destination, mock_salesforce):
        salesforce_destination.config = {**salesforce_destination.config, "timestamp_fields": {"opt_in": "website_terms_accepted_date__c"}}
        salesforce_destination.field_map = {**salesforce_destination.field_map, "accepted_on": "Website_Terms_Accepted_Date__c"}
        salesforce_destination.save()
        submission = FormSubmission.objects.create(route=route, payload={"data": {"last_name": "Doe", "opt_in": "on", "accepted_on": "x"}})

        deliver_to_salesforce(submission.id, salesforce_destination.id)

        lead_fields = mock_salesforce.call_args.args[0]
        assert "Website_Terms_Accepted_Date__c" not in lead_fields
        assert lead_fields["website_terms_accepted_date__c"] == submission.received_at.strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_error_text_is_truncated(self, salesforce_submission, salesforce_destination, mock_salesforce):
        mock_salesforce.side_effect = sf.SalesforceRetryableError("x" * 5000)

        with pytest.raises(sf.SalesforceRetryableError):
            deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)

        assert len(FormDelivery.objects.get(submission=salesforce_submission, destination=salesforce_destination).error) == 2000

    def test_a_retry_that_succeeds_clears_the_failure(self, salesforce_submission, salesforce_destination, mock_salesforce):
        mock_salesforce.side_effect = [sf.SalesforceRetryableError("down"), ("00Q2", "00T2")]

        with pytest.raises(sf.SalesforceRetryableError):
            deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)
        deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)

        delivery = FormDelivery.objects.get(submission=salesforce_submission, destination=salesforce_destination)
        assert (delivery.status, delivery.error, delivery.external_id) == ("delivered", "", "00Q2")
        salesforce_submission.refresh_from_db()
        assert salesforce_submission.status == "delivered"

    def test_submission_waits_for_a_gsheet_destination_too(self, salesforce_submission, salesforce_destination, destination, mock_salesforce):
        FormDelivery.objects.create(submission=salesforce_submission, destination=destination)
        FormDelivery.objects.create(submission=salesforce_submission, destination=salesforce_destination)

        deliver_to_salesforce(salesforce_submission.id, salesforce_destination.id)

        salesforce_submission.refresh_from_db()
        assert salesforce_submission.status == "queued"
