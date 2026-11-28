import jwt
from django.conf import settings
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed


class JWTUser:
    """Lightweight identity built from the JWT. No database user exists in this service."""

    is_authenticated = True
    is_anonymous = False

    def __init__(self, user_id: int):
        self.user_id = user_id
        self.id = user_id
        self.pk = user_id

    def __str__(self):
        return f"user:{self.user_id}"


class JWTAuthentication(BaseAuthentication):
    """Verifies an RS256 access token issued by the Auth Service, using the public key only."""

    keyword = b"bearer"

    def authenticate(self, request):
        parts = get_authorization_header(request).split()

        if not parts or parts[0].lower() != self.keyword:
            return None
        if len(parts) != 2:
            raise AuthenticationFailed("Invalid Authorization header.")

        if not settings.JWT_PUBLIC_KEY:
            raise AuthenticationFailed("Token verification is not configured.")

        try:
            token = parts[1].decode("utf-8")
            payload = jwt.decode(
                token,
                settings.JWT_PUBLIC_KEY,
                algorithms=[settings.JWT_ALGORITHM],
                issuer=settings.JWT_ISSUER,
                audience=settings.JWT_AUDIENCE,
                options={"require": ["exp", "iss", "aud"]},
            )
        except (UnicodeDecodeError, jwt.PyJWTError):
            raise AuthenticationFailed("Invalid or expired token.")

        if payload.get("token_type") != "access":
            raise AuthenticationFailed("Invalid token type.")

        raw_user_id = payload.get(settings.JWT_USER_ID_CLAIM)
        try:
            user_id = int(raw_user_id)
        except (TypeError, ValueError):
            raise AuthenticationFailed("Token does not contain a valid user id.")

        user = JWTUser(user_id)
        # Makes `request.user_id` work in views (DRF's Request proxies to the Django request).
        request._request.user_id = user_id
        return (user, payload)

    def authenticate_header(self, request):
        return "Bearer"