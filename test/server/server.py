import base64
import json

from fastapi import Depends, FastAPI, Header, status, HTTPException
from fastapi.logger import logger
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from starlette.responses import PlainTextResponse

app = FastAPI()

app.mount("/static", StaticFiles(directory="static"), name="static")

basic_auth_scheme = HTTPBasic()


@app.get("/", status_code=200)
def read_root():
    return 200


@app.get("/200", status_code=200)
def read_root():
    return 200


@app.get("/404", status_code=404)
async def read_item():
    return 404


@app.get("/500", status_code=500)
async def read_item():
    return 500


@app.post("/503", status_code=503)
async def read_item():
    return 503


@app.get("/secured", status_code=200, response_class=PlainTextResponse)
async def read_secure_data(auth: HTTPBasicCredentials = Depends(basic_auth_scheme)):
    if auth.username != 'user1' or auth.password != 'abcdefghijklmnopqrstuvwxyz':
        logger.warning("[WARN] wrong auth: %s : %s ", auth.username, auth.password)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Incorrect user (${auth.username}) or password (${auth.password})",
            headers={"WWW-Authenticate": "Basic"},
        )
    return 'allowed'


@app.get("/token", status_code=200, response_class=PlainTextResponse)
async def read_token(x_jwt_assertion: str = Header(default=""), authorization: str = Header(default=None)):
    # The signature is not checked, the audience is enough to recognize the projected token
    try:
        payload = x_jwt_assertion.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        claims = {}
    if claims.get("aud") != ["dummy-server"] or authorization is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unexpected authentication")
    return 'token accepted'
