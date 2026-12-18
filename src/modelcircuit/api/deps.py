from fastapi import Header, Request

from modelcircuit.auth.api_keys import AuthContext, invalid_key_error


async def require_api_key(
    request: Request, authorization: str | None = Header(default=None)
) -> AuthContext:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise invalid_key_error()
    ctx: AuthContext = await request.app.state.authenticator.authenticate(authorization[7:].strip())
    return ctx
