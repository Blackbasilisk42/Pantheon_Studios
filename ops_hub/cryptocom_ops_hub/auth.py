from datetime import timedelta
from typing import Any
import hmac
import hashlib
import secrets

from flask import jsonify, request, session

from .db import Database


HIGH_RISK_ACTIONS = {
    "approve-vault",
    "reject-vault",
    "arm-paper",
    "disarm-paper",
    "cancel-all",
    "flatten",
    "lock-conservative",
    "reset-autobalance",
    "activate-live",
    "drop-observe",
    "start-strategy",
    "stop-strategy",
    "pause-stream",
    "resume-stream",
    "submit-order",
}


class RemoteAuth:
    def __init__(
        self,
        database: Database,
        *,
        enabled: bool,
        read_token: str,
        operator_token: str,
        session_secret: str,
        session_ttl_seconds: int,
    ) -> None:
        self.database = database
        self.enabled = enabled
        self.read_token = read_token
        self.operator_token = operator_token
        self.session_secret = session_secret
        self.session_ttl_seconds = session_ttl_seconds

    def configure_flask(self, app: Any) -> None:
        app.secret_key = self.session_secret
        app.config["SESSION_COOKIE_HTTPONLY"] = True
        app.config["SESSION_COOKIE_SAMESITE"] = "Strict"
        app.config["SESSION_COOKIE_SECURE"] = False
        app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(
            seconds=self.session_ttl_seconds
        )

    def before_request(self) -> tuple[Any, int] | None:
        if not self.enabled:
            request.environ["remote_role"] = "operator"
            request.environ["remote_actor"] = "local"
            return None
        if (
            request.path == "/api/auth/session"
            and request.method == "POST"
        ):
            return None
        role = self._request_role()
        if role is None:
            self._audit_failure("authentication required")
            return jsonify({
                "status": "error",
                "message": "authentication required",
            }), 401
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if role != "operator":
                self._audit_failure("operator role required")
                return jsonify({
                    "status": "error",
                    "message": "operator role required",
                }), 403
            if not self._csrf_valid():
                self._audit_failure("CSRF token required")
                return jsonify({
                    "status": "error",
                    "message": "CSRF token required",
                }), 403
        request.environ["remote_role"] = role
        request.environ["remote_actor"] = (
            "remote-session" if session.get("role") else "remote-token"
        )
        return None

    def login(self) -> tuple[Any, int]:
        if not self.enabled:
            return jsonify({
                "status": "error",
                "message": "remote auth is disabled",
            }), 409
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({
                "status": "error",
                "message": "a JSON object is required",
            }), 400
        token = str(payload.get("token", ""))
        role = self._role_for_token(token)
        if role is None:
            self._audit_failure("invalid remote token")
            return jsonify({
                "status": "error",
                "message": "invalid remote token",
            }), 401
        session.clear()
        session["role"] = role
        session["csrf"] = secrets.token_urlsafe(32)
        session.permanent = True
        self.database.audit(
            "remote_session_login",
            "remote-session",
            "remote auth session created",
            {"role": role},
        )
        return jsonify({
            "status": "ok",
            "role": role,
            "csrf_token": session["csrf"],
        }), 200

    def session_status(self) -> tuple[Any, int]:
        if not self.enabled:
            return jsonify({
                "status": "ok",
                "role": "operator",
                "csrf_token": "",
            }), 200
        role = self._request_role()
        if role is None:
            return jsonify({
                "status": "error",
                "message": "authentication required",
            }), 401
        return jsonify({
            "status": "ok",
            "role": role,
            "csrf_token": session.get("csrf", ""),
        }), 200

    def logout(self) -> tuple[Any, int]:
        session.clear()
        return jsonify({"status": "ok"}), 200

    def actor(self) -> str:
        return str(request.environ.get("remote_actor", "local"))

    def role(self) -> str:
        return str(request.environ.get("remote_role", "operator"))

    def require_confirmation(self, action: str, payload: dict[str, object]) -> bool:
        if not self.enabled:
            return True
        if action not in HIGH_RISK_ACTIONS:
            return True
        return payload.get("confirmation") == "CONFIRM"

    def _request_role(self) -> str | None:
        session_role = session.get("role")
        if session_role in {"read_only", "operator"}:
            return str(session_role)
        token = request.headers.get("X-Remote-Token", "")
        if not token:
            authorization = request.headers.get("Authorization", "")
            if authorization.lower().startswith("bearer "):
                token = authorization[7:].strip()
        return self._role_for_token(token)

    def _role_for_token(self, token: str) -> str | None:
        if self.operator_token and hmac.compare_digest(
            token, self.operator_token
        ):
            return "operator"
        if self.read_token and hmac.compare_digest(token, self.read_token):
            return "read_only"
        return None

    def _csrf_valid(self) -> bool:
        if session.get("role") == "operator":
            expected = str(session.get("csrf", ""))
            supplied = request.headers.get("X-CSRF-Token", "")
            return bool(expected) and hmac.compare_digest(
                supplied, expected
            )
        token = self._operator_token_from_request()
        if token:
            expected = hmac.new(
                self.session_secret.encode("utf-8"),
                token.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            supplied = request.headers.get("X-CSRF-Token", "")
            return bool(supplied) and hmac.compare_digest(
                supplied,
                expected,
            )
        return False

    def _operator_token_from_request(self) -> str:
        token = request.headers.get("X-Remote-Token", "")
        if not token:
            authorization = request.headers.get("Authorization", "")
            if authorization.lower().startswith("bearer "):
                token = authorization[7:].strip()
        if (
            self.operator_token
            and hmac.compare_digest(token, self.operator_token)
        ):
            return token
        return ""

    def _audit_failure(self, reason: str) -> None:
        self.database.audit(
            "remote_auth_failure",
            "remote",
            reason,
            {
                "path": request.path,
                "method": request.method,
                "remote_addr": request.remote_addr,
            },
        )
