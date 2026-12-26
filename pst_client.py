import threading
import time

import requests

# Every PST call has a time limit. Without one, a stalled connection would freeze the
# whole bot (it handles one message at a time) until someone restarted it.
TIMEOUT = 30


class PstApiError(Exception):
    pass


class PstUncertainError(PstApiError):
    """An update was sent but PST's answer never came back, so it may or may not be saved."""


class PstClient:
    def __init__(self, api_username, api_password, dbs_code, base_url="https://pstapi.dbsinfo.com"):
        self.api_username = api_username
        self.api_password = api_password
        self.dbs_code = dbs_code
        self.base_url = base_url.rstrip("/")
        self._token = None
        self._token_expires_at = 0
        self._sign_in = threading.Lock()  # jobs are looked up a few at a time; sign in only once

    def _get_token(self):
        with self._sign_in:
            return self._token_or_sign_in()

    def _token_or_sign_in(self):
        if self._token and time.time() < self._token_expires_at - 30:
            return self._token

        response = requests.post(
            f"{self.base_url}/token",
            data={
                "grant_type": "password",
                "apiusername": self.api_username,
                "apipassword": self.api_password,
                "dbscode": self.dbs_code,
            },
            timeout=TIMEOUT,
        )
        if not response.ok:
            raise PstApiError(f"Token request failed ({response.status_code}): {response.text[:200]}")

        payload = response.json()
        token = payload.get("token") or payload.get("access_token")
        if not token:
            raise PstApiError("Token request succeeded but no token was in the response.")

        self._token = token
        self._token_expires_at = time.time() + float(payload.get("expires_in", 1200))
        return self._token

    def _headers(self):
        return {"Authorization": f"Bearer {self._get_token()}"}

    def _request(self, method, path, **kwargs):
        """One PST call, returning the decoded body.

        If PST says the sign-in is no longer valid (401), sign in again and retry once.
        Network trouble and bad answers become PstApiError, so Nick always gets a
        message that says PST was the problem.
        """
        response = self._send(method, path, **kwargs)
        if response.status_code == 401:
            self._token = None
            response = self._send(method, path, **kwargs)
        # A change that ends in a server error or an unreadable answer may still be saved.
        unclear = PstUncertainError if method != "GET" and (response.ok or response.status_code >= 500) else PstApiError
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise unclear(f"PST gave no usable answer (HTTP {response.status_code})")
        if not response.ok or not data.get("IsSuccess", True):
            raise (unclear if response.status_code >= 500 else PstApiError)(data.get("TransactionErrors") or f"HTTP {response.status_code}")
        return data

    def _send(self, method, path, **kwargs):
        try:
            headers = self._headers()
        except requests.RequestException as exc:
            raise PstApiError(f"could not reach PST ({type(exc).__name__})") from exc
        try:
            return requests.request(method, f"{self.base_url}{path}", headers=headers, timeout=TIMEOUT, **kwargs)
        except requests.ConnectTimeout as exc:  # never connected, so nothing was sent
            raise PstApiError(f"could not reach PST ({type(exc).__name__})") from exc
        except requests.RequestException as exc:
            error = PstApiError if method == "GET" else PstUncertainError
            raise error(f"could not reach PST ({type(exc).__name__})") from exc

    def search_jobs(self, **params):
        return self._request("GET", "/jobs", params=params).get("Jobs", [])

    def search_entities(self, **params):
        return self._request("GET", "/entities", params=params).get("Entities", [])

    def get_comments(self, job_number):
        return self._request("GET", f"/jobs/{job_number}/comments").get("Comments", [])

    # The seven boxes on a WebPST comment (Aff, FS, SR, Inv, Dil, Att, Rev).
    # Nick wants all of them checked on every service comment the bot adds.
    ALL_COMMENT_BOXES = ("IsAffidavit", "IsFieldSheet", "IsStatusReport", "IsInvoice", "IsDiligence", "IsAttempt", "IsReviewed")

    @classmethod
    def comment_body(cls, job_number, comment_text, comment_datetime):
        comment = {"CommentDateTime": comment_datetime, "CommentText": comment_text}
        comment.update({box: True for box in cls.ALL_COMMENT_BOXES})
        return {"Job": {"JobNumber": job_number, "CreateComments": [comment]}}

    def get_servees(self, job_number):
        """Every servee entry on a job (Party to be Served first), with service details."""
        data = self._request("GET", f"/jobs/{job_number}/ServeeDetails")
        return data.get("ServeeDetails") or data.get("Servees") or []

    def add_comment(self, job_number, comment_text, comment_datetime, **_ignored):
        body = self.comment_body(job_number, comment_text, comment_datetime)
        return self.update_job(body)

    def update_job(self, body):
        """PUT /jobs with an UpdateJobModel body ({"Job": {...}})."""
        return self._request("PUT", "/jobs", json=body)
