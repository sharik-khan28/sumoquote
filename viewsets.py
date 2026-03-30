import logging
from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpResponseRedirect
from rest_framework import viewsets
from rest_framework.response import Response
from rest_framework.decorators import action

from buildlink.core.db import with_replica
from buildlink.api.permissions import IsEmployee
from buildlink.apps.functions import now, time_hours_after, request_is_token_based
from rest_framework.permissions import AllowAny, IsAuthenticated
from buildlink.apps.models import Job
from buildlink.apps.sumoquotes.api.services import (
    check_if_project_exist_in_SQ,
    epoch_time_from_utc,
    process_sumoquote_webhook,
    validate_sumoquote_webhook_data,
)
from buildlink.apps.sumoquotes.api.services import (
    create_inspection_template,
    create_sumoquote_batch_webhook,
)
from ...sumoquotes.api.forms import SumoQuoteOauth2CallbackForm
import requests
import urllib.parse

logger = logging.getLogger("django")


User = get_user_model()


class SumoQuoteViewSet(viewsets.ViewSet):
    queryset = User.objects.all()
    permission_classes = (IsEmployee,)

    queryset = User.objects.all()
    permission_classes = (IsAuthenticated,)

    @action(detail=False, methods=["POST"])
    def enable(self, request):
        """
        Initiates the OAuth2 authorization flow for SumoQuote integration.

        This function sets up the OAuth2 session and redirects the user to SumoQuote to
        grant authorization to the application. The OAuth2 state parameter is stored in
        the user's session for validation during the callback.
        """
        params = {
            "client_id": settings.SUMO_QUOTE_CLIENT_ID,
            "audience": settings.SUMO_QUOTE_AUDIENCE,
            "redirect_uri": settings.SUMO_QUOTE_REDIRECT_URI,
            "response_type": "code",
            "protocol": "oauth2",
            "scope": "offline_access",
        }
        encoded_params = urllib.parse.urlencode(params)
        authorization_url = f"https://sumo-quote.auth0.com/authorize?{encoded_params}"
        return Response({"redirect_uri": authorization_url})

    @action(detail=False)
    def oauth2callback(self, request):
        """
        Handles the OAuth2 callback from SumoQuote.

        This function receives the OAuth2 authorization code from SumoQuote and exchanges it for an access token,
        which is then stored in the user's company profile.
        """
        serializer = SumoQuoteOauth2CallbackForm(data=request.GET)
        serializer.is_valid(raise_exception=True)
        code = serializer.validated_data.get("code", None)
        if not code:
            if not request_is_token_based(request):
                return Response({"redirect_url": "state"})
            return HttpResponseRedirect("state")
        try:
            data = {
                "audience": settings.SUMO_QUOTE_AUDIENCE,
                "grant_type": "authorization_code",
                "client_id": settings.SUMO_QUOTE_CLIENT_ID,
                "client_secret": settings.SUMO_QUOTE_CLIENT_SECRET,
                "code": code,
                "redirect_uri": settings.SUMO_QUOTE_REDIRECT_URI,
            }
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
            }
            token_response = requests.post(
                settings.SUMO_QUOTE_TOKEN_URL, headers=headers, data=data
            )
            token = token_response.json()
            if token:
                create_sumoquote_batch_webhook(token)
                token["created_at"] = epoch_time_from_utc(now())
                token["expires_in"] = epoch_time_from_utc(time_hours_after(now(), 24))
                token["user"] = request.user.id
                request.user.sumo_quote_creds = token
                request.user.save()
                create_inspection_template(request.user.company)
        except Exception as e:
            pass
        if request_is_token_based(request):
            return Response({"redirect_url": "/profile?activeTab=integrateSumoQuotes"})
        return HttpResponseRedirect("/profile?activeTab=integrateSumoQuotes")

    @action(detail=False, methods=["POST"])
    def revoke(self, request):
        """
        Revokes the SumoQuote integration for the user's company.

        This function deletes the access token from the user's company profile,
        effectively revoking access to the SumoQuote API.
        """
        request.user.sumo_quote_creds = {}
        request.user.save()
        return Response(status=200)

    @action(detail=False, methods=["POST"], permission_classes=(AllowAny,))
    def webhook(self, request):
        """
        Handles SumoQuote webhook request and creates an estimate from the received data.
        """
        print("<<<---- SumoQuote Webhook Payload ---->>> ", request.data)

        # Log the exception with the received webhook payload
        logger.exception("<<<---- SumoQuote Webhook Payload ---->>> ", request.data)
        webhook_data = request.data
        signed_sumo_report_data = webhook_data.get("SignedSumoReportDetail")
        project_id = webhook_data.get("ProjectId")

        # Find the corresponding Job object based on the project_id
        job = Job.objects.filter(
            sumo_quote_project_details__contains={"sumo_quote_project_id": project_id}
        ).first()
        logger.exception(
            f"<<<---- SumoQuote Exception ---->>> {repr(job)}, {repr(project_id)}, {repr(signed_sumo_report_data)}"
        )
        if not job:
            return Response(status=200)

        if job and job.sumo_quote_project_details.get("user_id"):
            requested_user_id = job.sumo_quote_project_details.get("user_id")
            user = User.objects.filter(id=requested_user_id).first()
        if not user or not signed_sumo_report_data:
            job.sumo_quote_status = "failed"
            return Response(status=200)

        validated_data = validate_sumoquote_webhook_data(
            user, signed_sumo_report_data, webhook_data
        )
        process_sumoquote_webhook(user, job, validated_data, project_id)
        return Response(status=200)

    @with_replica
    @action(detail=False, methods=["GET"])
    def unlink_project(self, request):
        """
        Deletes the SumoQuote project from portal as well as from SQ.
        """
        job_id = request.query_params.get("job_id")
        check_if_project_exist_in_SQ(job_id, request.user)
        job = Job.objects.filter(id=job_id).first()
        try:
            if job:
                job.sumo_quote_status = "inactive"
                job.sumo_quote_project_details = {}
                job.save()
        except:
            logger.exception(
                f"---->>> Sumoquote Error in deleting Project {repr(job_id)}"
            )
        return Response(status=200)

    @action(detail=False, methods=["POST"], permission_classes=(AllowAny,))
    def delete_project_webhook(self, request):
        """
        Handles SumoQuote webhook request and deletes the project from SumoQuote.
        """
        print("<<<---- SumoQuote Webhook Payload ---->>> ", request.data)
        data = request.data
        job_id = data.get("ProjectId", None)
        if job_id:
            job = Job.objects.filter(id=job_id).first()
            try:
                if job:
                    job.sumo_quote_status = "inactive"
                    job.sumo_quote_project_details = {}
                    job.save()
            except:
                logger.exception(
                    f"---->>> Error in deleting Project from Sumoquote {repr(job_id)}"
                )
        return Response(status=200)

