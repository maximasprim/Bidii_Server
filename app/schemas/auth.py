from pydantic import BaseModel, Field


class AdminLoginRequest(BaseModel):
    username: str
    password: str


class AdminLoginResponse(BaseModel):
    success: bool = True
    access_token: str
    token_type: str = "bearer"
    expires_in_minutes: int
    role: str


class ForgotPasswordRequest(BaseModel):
    # Username or email address - the person may not remember which one the account uses.
    identifier: str = Field(min_length=1, max_length=320)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    new_password: str = Field(min_length=8, max_length=200)


class MessageResponse(BaseModel):
    success: bool = True
    message: str
